"""Breeze TTS 2 runtime, wrapped to match this stack's lifecycle contract.

The upstream package (vendored under server/vendor/) ships its own FastAPI app,
but it exposes exactly one route and no way to release the GPU. Every other
service in this stack answers /v1/unload and unloads itself after an idle
timeout, because the pipeline runs one model family at a time on a single card
and needs to be able to ask for it back. That capability lives here.

Three deliberate choices:

  LAZY LOAD. The model is not touched at import. `/health` therefore answers
  before any weights are read, which is what lets the container be up-but-idle
  -- the state the other two services spend most of their life in. Loading
  happens on the first synthesis request.

  attn_implementation="eager". Upstream's own api.py and infer.py both pin this,
  and it propagates through _resolve_text_encoder_attn_implementation to the
  text encoder as well. Consequence: flash-attn is never imported, so it is not
  installed in this image at all. That drops ~22 minutes from the build, removes
  both CUDA arch build variables, and is the single thing that makes a ROCm
  build of this service plausible for the incoming R9700. flash-attn is CUDA-only
  and was the only hard CUDA dependency in the serving path.

  IDLE UNLOAD. Same mechanism and default as TTS_IDLE_UNLOAD_SECONDS and
  SEEDVC_IDLE_UNLOAD_SECONDS. Note the lesson already learned with qwen3-tts:
  an idle timer is defeated by any request that touches the server, including
  health polls, so it is a backstop and NOT a substitute for an explicit unload.
"""
from __future__ import annotations

import gc
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))

from breeze_infer.runtime import (  # noqa: E402
    load_runtime,
    resolve_device,
    set_all_seeds,
    update_generation_config_for_breeze,
)
from breeze_infer.templates import (  # noqa: E402
    get_template,
    prepare_inputs,
    select_template_name,
)
from models.fast_streaming import (  # noqa: E402
    FastBreezeStreamingRuntime,
    FastStreamingConfig,
)

MODEL_DIR = Path(os.environ.get("BREEZE_MODEL_DIR", "/models/breeze-tts"))
IDLE_UNLOAD_SECONDS = int(os.environ.get("BREEZE_IDLE_UNLOAD_SECONDS", "600"))

MAX_NEW_TOKENS = int(os.environ.get("BREEZE_MAX_NEW_TOKENS", "3000"))
MAX_SEQ_LEN = int(os.environ.get("BREEZE_MAX_SEQ_LEN", "4096"))
REPETITION_PENALTY = float(os.environ.get("BREEZE_REPETITION_PENALTY", "1.0"))
# Upstream's own default (update_generation_config_for_breeze). Fixed per
# runtime, not per request: FastStreamingConfig takes it at construction.
TEMPERATURE = float(os.environ.get("BREEZE_TEMPERATURE", "0.9"))

# Classifier-free guidance for the templates that HAVE a negative prompt --
# design (tts_instruction) and direction (ref_edit_tata, whose negative is the
# plain clone). Upstream's README uses 4 for both. A plain clone
# (ref_clone_tata) and plain TTS have no negative branch, so guidance there is
# not "weak", it is undefined: prepare_inputs raises on any cfg != 1.0. That
# was the first-generation failure of 2026-09-10 (a request default of 2.0
# reaching a plain clone).
DEFAULT_CFG = float(os.environ.get("BREEZE_DEFAULT_CFG", "4.0"))
FRAMES_PER_SECOND = 12   # the vendored Qwen3-TTS 12 Hz codec

# Largest batch handed to the non-streaming generate() path. Measured
# 2026-10-02 (clone + direction, cfg 4, ~4.5 s lines):
#     4070   batch 1  0.65x realtime   8  3.10x   16  5.23x   32  7.75x  (10.3 GiB peak)
#     R9700  batch 1  0.45x            8  2.66x   32  6.39x   64  7.61x  (13.5 GiB peak)
# Generation is launch-bound, not compute-bound, so a batch costs little more
# than its longest member. Two PROCESSES on one card were slower than one
# (ROCm time-slices them), so batching is the only parallelism that pays.
MAX_BATCH = int(os.environ.get("BREEZE_MAX_BATCH", "32"))
# ...but memory grows with batch x LENGTH (the KV cache of every member lives
# until the longest finishes), so a count alone OOMs on real narration: 32
# lines of ~250 chars took the 4070 past 15 GiB where 32 short ones peaked at
# 10.3. A batch closes at whichever limit it reaches first. 0 = no char limit.
BATCH_CHARS = int(os.environ.get("BREEZE_BATCH_CHARS", "0"))

# Granular fast paths. Upstream exposes these individually and they are the VRAM
# dial: eager is ~7.7GB, --fast-all ~14.4GB. Defaulting to OFF keeps the service
# co-resident-friendly on a 16GB card; flip individually once measured.
_FAST_FLAGS = ("fast_all", "fast_text_encoder", "fast_backbone_prefill",
               "fast_backbone_decode", "fast_depth_decoder", "fast_codec")


def _flag(name: str) -> bool:
    return os.environ.get(f"BREEZE_{name.upper()}", "").strip().lower() in {"1", "true", "yes", "on"}


@contextmanager
def _heads_in_model_dtype(model):
    """Run the HF generate() path with the output heads in the model's dtype.

    The streaming runtime upcasts two heads it SHARES with the model, in place,
    the first time it runs (vendor models/cudagraph/backbone_graph.py:
    `self.lm_head = self.lm_head.float()`; depth_decoder_graph.py: the codebooks
    head's weight `.float()`) -- for its own numerics, and it feeds them fp32.
    generate() feeds them the bf16 backbone output, so every batch after the
    first single-item request (a voice design, a lone line) failed with
    "expected scalar type BFloat16 but found Float" -- the plain-clone batch bug
    first seen on the R9700 (2026-10-02). A fresh process batched fine, which is
    why it looked card- and template-specific.

    Set back for the batch and restored after, under the engine lock. Lossless
    both ways: the fp32 values were bf16 to begin with. The target is the
    BACKBONE's dtype, not `model.dtype`: once a head is upcast, transformers
    reports the whole model as fp32, and the first version of this guard
    compared fp32 with fp32 and changed nothing.
    """
    dtype = next(model.backbone_model.parameters()).dtype
    heads = [model.lm_head, getattr(getattr(model, "depth_decoder", None), "codebooks_head", None)]
    changed = []
    for head in heads:
        weight = getattr(head, "weight", None)
        if weight is not None and weight.dtype != dtype:
            changed.append((head, weight.dtype))
            head.weight.data = weight.data.to(dtype)
    try:
        yield
    finally:
        for head, original in changed:
            head.weight.data = head.weight.data.to(original)


class Engine:
    """Holds the runtime, or holds nothing. Both are valid resting states."""

    def __init__(self) -> None:
        self._lock = threading.Lock()          # serialises load/unload against use
        self._runtime = None
        self._tokenizer = None
        self._audio_tokenizer = None
        self._model = None
        self._sample_rate = 24000
        self._last_used = time.monotonic()
        self._watchdog: Optional[threading.Thread] = None

    # -- state ---------------------------------------------------------------

    def loaded(self) -> bool:
        return self._runtime is not None

    def sample_rate(self) -> int:
        return self._sample_rate

    # -- lifecycle -----------------------------------------------------------

    def _load_locked(self) -> None:
        if self._runtime is not None:
            return
        if not MODEL_DIR.is_dir():
            raise RuntimeError(f"model directory not found: {MODEL_DIR}")

        tokenizer, model, audio_tokenizer = load_runtime(
            MODEL_DIR, device=resolve_device(), attn_implementation="eager",
        )
        update_generation_config_for_breeze(model)

        config = FastStreamingConfig(
            max_new_tokens=MAX_NEW_TOKENS,
            max_seq_len=MAX_SEQ_LEN,
            repetition_penalty=REPETITION_PENALTY,
            temperature=TEMPERATURE,
            **{name: _flag(name) for name in _FAST_FLAGS},
        )
        runtime = FastBreezeStreamingRuntime(model, audio_tokenizer, config, tokenizer=tokenizer)

        # Warmup only matters when a fast path is on -- it captures CUDA graphs.
        # Skipped entirely in the default eager configuration, which is why the
        # first request is not unusually slow here.
        if getattr(runtime, "fast_enabled", False):
            from dataclasses import replace
            from models.warmup_profile import load_warmup_profile
            profile = load_warmup_profile(Path(__file__).resolve().parent / "vendor" / "configs" / "fast.json")
            runtime.warmup_from_profile(replace(profile, codec_chunk_frames=runtime.codec_chunk_frames))

        self._tokenizer, self._model, self._audio_tokenizer = tokenizer, model, audio_tokenizer
        self._runtime = runtime
        self._sample_rate = int(getattr(runtime, "sample_rate", 24000))
        self._start_watchdog()

    def unload(self) -> bool:
        """Release the GPU. True if something was actually freed.

        This is the endpoint the rest of the stack assumes exists -- see
        resource_monitor.ensure_tts_not_loaded() and jobs._release_gpu_when_idle()
        on the client side. Upstream has no equivalent.
        """
        with self._lock:
            if self._runtime is None:
                return False
            self._runtime = None
            self._model = None
            self._tokenizer = None
            self._audio_tokenizer = None
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.ipc_collect()
            return True

    def _start_watchdog(self) -> None:
        if self._watchdog is not None or IDLE_UNLOAD_SECONDS <= 0:
            return

        def loop() -> None:
            while True:
                time.sleep(min(30, IDLE_UNLOAD_SECONDS))
                if self._runtime is None:
                    continue
                if time.monotonic() - self._last_used >= IDLE_UNLOAD_SECONDS:
                    self.unload()

        self._watchdog = threading.Thread(target=loop, daemon=True, name="breeze-idle-unload")
        self._watchdog.start()

    # -- synthesis -----------------------------------------------------------

    def synthesize(
        self,
        text: str,
        *,
        ref_audio_path: Optional[Path] = None,
        ref_text: str = "",
        instruction: Optional[str] = None,
        seed: int = 42,
        cfg_scale: Optional[float] = None,
        max_seconds: Optional[float] = None,
    ) -> tuple:
        """One utterance -> (s16le mono PCM, info).

        Mode is decided by what is supplied, mirroring upstream: a reference
        pair clones, a reference plus an instruction directs the cloned voice,
        no reference plus an instruction designs a new identity.

        cfg follows the TEMPLATE, not the request: a template without a negative
        prompt always runs at 1.0, whatever was asked, and one with a negative
        prompt takes the request's value or DEFAULT_CFG. `info` reports what was
        actually used, so a caller can record it next to the clip.

        `max_seconds` stops generation once that much audio exists and marks the
        result truncated -- the runaway guard. The runtime's own cap
        (BREEZE_MAX_NEW_TOKENS) is one global number sized for the longest
        legitimate line, so without this a runaway on a short line would run for
        minutes before ending as audio nobody can use.
        """
        request = {"text": text, "speaker": "S0"}
        if instruction and instruction.strip():
            request["instruction"] = instruction.strip()
        if ref_audio_path is not None:
            request["ref_audio_path"] = str(ref_audio_path)
            request["ref_text"] = ref_text
        template_name = select_template_name(request)
        template = get_template(template_name)
        if template.build_negative_segments is None:
            cfg = 1.0
        else:
            cfg = DEFAULT_CFG if cfg_scale is None else float(cfg_scale)

        with self._lock:
            self._load_locked()
            set_all_seeds(seed)
            inputs = prepare_inputs(
                self._tokenizer,
                self._audio_tokenizer,
                self._model,
                [request],
                template,
                guidance_scale=cfg,
                guidance_scale_ref=None,
                guidance_scale_ins=None,
            )

            limit = None if not max_seconds else int(max_seconds * self._sample_rate) * 2
            out = bytearray()
            truncated = False
            started = time.monotonic()
            for chunk in self._runtime.iter_audio_chunks(inputs, seed=seed):
                out += _pcm16(chunk.audio)
                if limit is not None and len(out) >= limit:
                    del out[limit:]
                    truncated = True
                    break
            self._last_used = time.monotonic()
            return bytes(out), {
                "template": template_name, "cfg_scale": cfg, "truncated": truncated,
                "generate_seconds": round(self._last_used - started, 3),
            }


    def synthesize_batch(
        self,
        requests: list,
        *,
        seed: int = 42,
        cfg_scale: Optional[float] = None,
        max_seconds: Optional[float] = None,
    ) -> list:
        """Several utterances in ONE non-streaming generate() -> [(pcm, info)].

        `requests` are dicts with text and, optionally, ref_audio_path/ref_text
        and instruction. They must all select the same template: cfg is one
        scalar per batch, and a template without a negative prompt cannot share
        a batch with one that has it. The caller groups; this raises otherwise.

        One seed per batch -- generate() samples the whole batch from one RNG
        stream, so a line's audio depends on what it was batched with. Same
        trade qwen3-tts's batches already make.

        `max_seconds` caps the batch: the runtime generates until every member
        has finished, so a runaway would otherwise hold the whole batch to
        BREEZE_MAX_NEW_TOKENS. A member that reaches the cap comes back marked
        truncated.
        """
        built = []
        for r in requests:
            one = {"text": r["text"], "speaker": "S0"}
            if r.get("instruction") and r["instruction"].strip():
                one["instruction"] = r["instruction"].strip()
            if r.get("ref_audio_path") is not None:
                one["ref_audio_path"] = str(r["ref_audio_path"])
                one["ref_text"] = r.get("ref_text", "")
            built.append(one)
        names = {select_template_name(r) for r in built}
        if len(names) != 1:
            raise ValueError(f"a batch must share one template, got {sorted(names)}")
        template_name = names.pop()
        template = get_template(template_name)
        cfg = 1.0 if template.build_negative_segments is None else (
            DEFAULT_CFG if cfg_scale is None else float(cfg_scale))
        max_new = MAX_NEW_TOKENS if not max_seconds else max(1, int(max_seconds * FRAMES_PER_SECOND))

        with self._lock:
            self._load_locked()
            set_all_seeds(seed)
            if torch.cuda.is_available():
                torch.cuda.reset_peak_memory_stats()
            inputs = prepare_inputs(
                self._tokenizer, self._audio_tokenizer, self._model, built, template,
                guidance_scale=cfg, guidance_scale_ref=None, guidance_scale_ins=None,
            )
            started = time.monotonic()
            with torch.inference_mode(), _heads_in_model_dtype(self._model):
                audio = self._model.generate(
                    **inputs, output_audio=True, audio_tokenizer=self._audio_tokenizer,
                    max_new_tokens=max_new,
                )
            self._last_used = time.monotonic()
            elapsed = round(self._last_used - started, 3)
            peak_mib = (round(torch.cuda.max_memory_allocated() / 2**20)
                        if torch.cuda.is_available() else None)
            cap_samples = max_new * self._sample_rate // FRAMES_PER_SECOND
            out = []
            for a in audio:
                pcm = _pcm16(a)
                out.append((pcm, {
                    "template": template_name, "cfg_scale": cfg, "batch": len(built),
                    # Within a frame of the cap = it was still talking when stopped.
                    "truncated": bool(max_seconds) and len(pcm) // 2 >= cap_samples - self._sample_rate // FRAMES_PER_SECOND,
                    "generate_seconds": elapsed, "peak_mib": peak_mib,
                    "batch_chars": sum(len(r["text"]) for r in built),
                }))
            return out


def _pcm16(audio) -> bytes:
    """Float waveform in [-1, 1] -> s16le bytes.

    Clipped before scaling, not after: a value outside the range would wrap to
    the opposite sign as an int16 and land in the output as a click.
    """
    if audio is None:
        return b""
    if isinstance(audio, torch.Tensor):
        audio = audio.detach().to("cpu", torch.float32).numpy()
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        return b""
    return (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


ENGINE = Engine()

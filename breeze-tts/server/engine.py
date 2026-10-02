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

# Granular fast paths. Upstream exposes these individually and they are the VRAM
# dial: eager is ~7.7GB, --fast-all ~14.4GB. Defaulting to OFF keeps the service
# co-resident-friendly on a 16GB card; flip individually once measured.
_FAST_FLAGS = ("fast_all", "fast_text_encoder", "fast_backbone_prefill",
               "fast_backbone_decode", "fast_depth_decoder", "fast_codec")


def _flag(name: str) -> bool:
    return os.environ.get(f"BREEZE_{name.upper()}", "").strip().lower() in {"1", "true", "yes", "on"}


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
        cfg_scale: float = 2.0,
    ) -> bytes:
        """One utterance -> signed 16-bit little-endian mono PCM.

        Mode is decided by what is supplied, mirroring upstream: a reference
        pair clones, no reference plus an instruction designs a new identity.
        The caller is responsible for enforcing the all-or-nothing pairing --
        prepare_inputs raises on a half-supplied reference, but the error is
        much clearer from the route.
        """
        with self._lock:
            self._load_locked()

            request = {"text": text, "speaker": "S0"}
            if instruction:
                request["instruction"] = instruction
            if ref_audio_path is not None:
                request["ref_audio_path"] = str(ref_audio_path)
                request["ref_text"] = ref_text

            set_all_seeds(seed)
            inputs = prepare_inputs(
                self._tokenizer,
                self._audio_tokenizer,
                self._model,
                [request],
                get_template(select_template_name(request)),
                guidance_scale=cfg_scale,
                guidance_scale_ref=None,
                guidance_scale_ins=None,
            )

            out = bytearray()
            for chunk in self._runtime.iter_audio_chunks(inputs, seed=seed):
                out += _pcm16(chunk.audio)
            self._last_used = time.monotonic()
            return bytes(out)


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

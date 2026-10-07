"""HTTP front end for seed-vc voice conversion.

Deliberately the same shape as the qwen3-tts service next door: a long-running
container that owns the model, a /v1 namespace, an explicit /v1/unload, and
`output_path` semantics that write into /output instead of base64-ing audio
through JSON.

What this is for, in pipeline terms: Qwen3-TTS's VoiceDesign re-draws the voice
on every call, so sixteen emotional reference clips come back as sixteen
different people. This service fixes that -- take one emotional *performance*
and one neutral clip carrying the character's *identity*, and produce the
performance in that identity.

    source  -> content, timing, pitch contour, energy   (the acting)
    target  -> timbre                                    (who it sounds like)

So the whole cast can share one set of emotional performances, with each
character's identity stamped onto them.
"""

# MUST come first: forces torch.load(weights_only=True) process-wide before any
# seed-vc module imports torch. See safe_torch_load.py for why.
import safe_torch_load  # noqa: F401  (imported for side effect)

import itertools
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import librosa
import numpy as np
import soundfile as sf
import torch
import torchaudio
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

VENDOR = Path(__file__).parent / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

import hf_utils  # noqa: E402


def _load_from_hf(repo_id, model_filename="pytorch_model.bin", config_filename=None):
    """Drop-in for hf_utils.load_custom_model_from_hf without its hardcoded cache_dir.

    Upstream pins `cache_dir="./checkpoints"`, which would ignore HF_HOME and try
    to populate a directory inside the image. Routing through the default cache
    instead means the mounted, pre-audited /models/hf cache is the single source
    of weights -- and with HF_HUB_OFFLINE=1 a missing file fails loudly rather
    than being fetched unvetted at runtime.
    """
    from huggingface_hub import hf_hub_download

    model_path = hf_hub_download(repo_id=repo_id, filename=model_filename)
    if config_filename is None:
        return model_path
    return model_path, hf_hub_download(repo_id=repo_id, filename=config_filename)


hf_utils.load_custom_model_from_hf = _load_from_hf

from seed_vc_wrapper import SeedVCWrapper  # noqa: E402
from modules.bigvgan import bigvgan  # noqa: E402
from modules.campplus.DTDNN import CAMPPlus  # noqa: E402

import project_roots  # noqa: E402

VOICES_DIR = Path(os.environ.get("SEEDVC_VOICES_DIR", "/voices"))
OUTPUT_DIR = Path(os.environ.get("SEEDVC_OUTPUT_DIR", "/output"))
IDLE_UNLOAD = int(os.environ.get("SEEDVC_IDLE_UNLOAD_SECONDS", "600"))

# Scenema Audio ships seed-vc as its identity-transfer stage and defaults to 25
# steps / 0.5 CFG in production, which is a better starting point than seed-vc's
# own 10 / 0.7 demo defaults. Kept as module constants so they're easy to sweep.
DEFAULT_DIFFUSION_STEPS = 25
DEFAULT_CFG_RATE = 0.5


# Whether to load upstream's full stack (821MB F0 DiT + 44kHz BigVGAN + rmvpe,
# ~5GB of weights and VRAM) instead of the speech-only subclass below. Read
# once at import: it decides which class gets built and which request
# parameters are accepted, and both need the same answer.
ENABLE_F0 = os.environ.get("SEEDVC_ENABLE_F0", "").strip().lower() in {"1", "true", "yes", "on"}


class SpeechOnlyVC(SeedVCWrapper):
    """SeedVCWrapper minus the F0/singing path.

    Upstream's __init__ eagerly loads a second 821MB DiT, a second BigVGAN and
    the rmvpe F0 extractor -- all of which only serve `f0_condition=True`, i.e.
    singing conversion. For speech that is ~3GB of download and VRAM bought for
    nothing, so both loads are overridden away.

    Consequence: `f0_condition=True` and `pitch_shift` are unavailable on this
    subclass. The /v1/convert endpoint rejects them explicitly rather than
    letting the call fail somewhere deep in the base class.
    """

    def _load_f0_model(self):
        self.model_f0 = None
        self.to_mel_f0 = None
        self.hop_length_f0 = None
        self.sr_f0 = None

    def _load_additional_modules(self):
        # Faithful copy of upstream's method with the 44kHz BigVGAN and rmvpe
        # loads removed. Kept explicit rather than clever so it stays easy to
        # diff against upstream if the vendored commit is ever bumped.
        campplus_ckpt_path = hf_utils.load_custom_model_from_hf(
            "funasr/campplus", "campplus_cn_common.bin", config_filename=None
        )
        self.campplus_model = CAMPPlus(feat_dim=80, embedding_size=192)
        self.campplus_model.load_state_dict(torch.load(campplus_ckpt_path, map_location="cpu"))
        self.campplus_model.eval()
        self.campplus_model.to(self.device)

        self.bigvgan_model = bigvgan.BigVGAN.from_pretrained(
            "nvidia/bigvgan_v2_22khz_80band_256x", use_cuda_kernel=False
        )
        self.bigvgan_model.remove_weight_norm()
        self.bigvgan_model = self.bigvgan_model.eval().to(self.device)

        self.bigvgan_44k_model = None
        self.rmvpe = None


class V2Engine:
    """seed-vc v2 -- a different model family, not a newer checkpoint of v1.

    v1 is a DiT conditioned on whisper content features. v2 is a CFM plus an
    autoregressive transformer over ASTRAL-quantized content tokens, with a
    HuBERT SSL encoder. Different weights, different inputs, different
    parameters -- notably v1's single `inference_cfg_rate` splits into
    `intelligebility_cfg_rate` and `similarity_cfg_rate` (upstream's spelling).

    Unlike v1's SeedVCWrapper, v2 does not construct itself: it takes
    pre-built submodules, which the upstream demo assembles with hydra from
    configs/v2/vc_wrapper.yaml. Same approach here.

    The AR path only runs when convert_style=True. With it off -- which is what
    this pipeline wants, since the reference is a *neutral* anchor and style
    transfer would flatten the emotion being preserved -- top_p, temperature and
    repetition_penalty are passed but never consulted.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._model = None
        self._last_used = time.monotonic()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def ensure(self):
        with self._lock:
            if self._model is None:
                import yaml as _yaml
                from hydra.utils import instantiate
                from omegaconf import DictConfig

                device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
                print("[engine] loading seed-vc v2", flush=True)
                started = time.monotonic()
                cfg_path = VENDOR / "configs" / "v2" / "vc_wrapper.yaml"
                model = instantiate(DictConfig(_yaml.safe_load(open(cfg_path))))
                model.load_checkpoints()          # resolves via the patched hf_utils
                model.to(device)
                model.eval()
                model.setup_ar_caches(max_batch_size=1, max_seq_len=4096,
                                      dtype=torch.float16, device=device)
                self._model = model
                self._device = device
                print(f"[engine] v2 loaded in {time.monotonic()-started:.1f}s", flush=True)
            self._last_used = time.monotonic()
            return self._model

    def unload(self) -> bool:
        with self._lock:
            if self._model is None:
                return False
            self._model = None
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            return True

    def convert(self, source: str, target: str, diffusion_steps: int,
                intelligibility_cfg_rate: float, similarity_cfg_rate: float,
                length_adjust: float, convert_style: bool) -> tuple:
        with self._lock:
            model = self.ensure()
            gen = model.convert_voice_with_streaming(
                source_audio_path=source,
                target_audio_path=target,
                diffusion_steps=diffusion_steps,
                length_adjust=length_adjust,
                intelligebility_cfg_rate=intelligibility_cfg_rate,   # upstream's spelling
                similarity_cfg_rate=similarity_cfg_rate,
                convert_style=convert_style,
                anonymization_only=False,
                device=self._device,
                dtype=torch.float16,
                # Deliberately True. v2 differs from v1 here: its generator ends
                # on a bare `break` with no `return full_audio`, so driving it
                # with stream_output=False yields StopIteration.value == None and
                # the audio is computed then discarded. Streaming mode instead
                # yields (mp3_bytes, full_audio) per chunk, and the final chunk's
                # full_audio is (sample_rate, complete_waveform). Costs a little
                # per-chunk mp3 encoding we then throw away.
                stream_output=True,
            )
            last = None
            for chunk in gen:
                if chunk is not None and chunk[1] is not None:
                    last = chunk[1]
            self._last_used = time.monotonic()

        if last is None:
            raise HTTPException(500, "v2 conversion produced no audio")
        sr, wav = last if isinstance(last, tuple) else (model.sr, last)
        return np.asarray(wav, dtype=np.float32).squeeze(), int(sr)


class Engine:
    """Owns the single model instance, and releases it on demand.

    Mirrors the qwen3-tts engine's discipline: one model resident, an explicit
    unload, and an idle watchdog as a backstop. The pipeline runs stages
    sequentially on one 16GB card, so holding VRAM after a conversion batch
    would block whatever runs next.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._model: Optional[SpeechOnlyVC] = None
        self._last_used = time.monotonic()
        self._load_seconds: Optional[float] = None
        if IDLE_UNLOAD > 0:
            threading.Thread(target=self._idle_watchdog, daemon=True).start()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def ensure(self) -> SeedVCWrapper:
        with self._lock:
            if self._model is None:
                device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
                # SEEDVC_ENABLE_F0 restores upstream's full __init__ -- the 821MB
                # F0 DiT, the 44kHz BigVGAN and rmvpe -- which SpeechOnlyVC
                # overrides away (see its docstring). Only that path can honour
                # `f0_condition`/`pitch_shift`; without it those parameters are
                # silently ignored, which is exactly how an experiment gets
                # mistaken for a negative result.
                #
                # Off by default: ~5GB of extra weights and VRAM that speech
                # conversion never uses. Turn it on for singing, or to test
                # whether F0 conditioning preserves emotional pitch contour
                # (ai-audiobook seed_VC.md 9.10, where conversion was measured
                # to retain 7% of between-emotion pitch separation).
                cls = SeedVCWrapper if ENABLE_F0 else SpeechOnlyVC
                mode = "full/F0" if ENABLE_F0 else "speech-only"
                print(f"[engine] loading seed-vc ({mode}) on {device}", flush=True)
                started = time.monotonic()
                self._model = cls(device=device)
                self._load_seconds = time.monotonic() - started
                print(f"[engine] loaded in {self._load_seconds:.1f}s", flush=True)
            self._last_used = time.monotonic()
            return self._model

    def unload(self) -> bool:
        with self._lock:
            if self._model is None:
                return False
            print("[engine] unloading", flush=True)
            self._model = None
            self._load_seconds = None
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            return True

    def _idle_watchdog(self) -> None:
        while True:
            time.sleep(30)
            with self._lock:
                if self._model is not None and (time.monotonic() - self._last_used) > IDLE_UNLOAD:
                    print(f"[engine] idle {IDLE_UNLOAD}s, unloading", flush=True)
                    self._model = None
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()

    def convert(self, source: str, target: str, **kwargs) -> tuple:
        """Run one conversion and return (waveform, sample_rate).

        `convert_voice` contains a `yield`, so it is a *generator function* even
        when called with stream_output=False -- calling it just builds a
        generator, and its `return full_audio` surfaces as StopIteration.value
        rather than as a return value. So it has to be driven to exhaustion and
        the payload taken off the exception. Upstream's own non-streaming path
        has the same shape.
        """
        with self._lock:
            model = self.ensure()
            gen = model.convert_voice(source=source, target=target, stream_output=False, **kwargs)
            wav = None
            try:
                while True:
                    next(gen)
            except StopIteration as stop:
                wav = stop.value
            self._last_used = time.monotonic()

        if wav is None:
            raise HTTPException(500, "conversion produced no audio")
        # convert_voice picks its rate from f0_condition -- `sr = 22050 if not
        # f0_condition else 44100`, matching which BigVGAN vocoder it runs. This
        # used to return a hardcoded 22050, which was correct only while the F0
        # path was unreachable; once it was enabled, 44.1kHz audio got written
        # into files labelled 22050, so everything downstream read it an octave
        # low and twice as long.
        sr = 44100 if kwargs.get("f0_condition") else 22050
        return np.asarray(wav, dtype=np.float32).squeeze(), sr


class SimilarityEncoder:
    """Standalone CAMPPlus speaker-embedding encoder, independent of the v1/v2
    conversion engines above -- this is the same identity-verification model
    `SpeechOnlyVC._load_additional_modules()` loads as a *component* of the
    821MB v1 engine, but a similarity check has no need for the rest of that
    engine (DiT, BigVGAN) or its VRAM. Ported from spkcheck.py (previously a
    one-off script run by hand via `podman cp` + `podman exec`, see
    PROJECT_PLAN.md item 33 / cast_neutral_similarity.py) so a client can get
    the same measurement over HTTP instead.

    Small and cheap enough (~192-dim embedding model) to just stay resident
    once loaded -- no idle-unload watchdog, unlike Engine/V2Engine.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._model = None
        self._device = None

    def _ensure(self):
        with self._lock:
            if self._model is None:
                self._device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
                print("[engine] loading CAMPPlus (speaker similarity)", flush=True)
                ckpt_path = hf_utils.load_custom_model_from_hf(
                    "funasr/campplus", "campplus_cn_common.bin", config_filename=None
                )
                model = CAMPPlus(feat_dim=80, embedding_size=192)
                model.load_state_dict(torch.load(ckpt_path, map_location="cpu"))
                self._model = model.eval().to(self._device)
            return self._model, self._device

    def embed(self, path: str) -> torch.Tensor:
        model, device = self._ensure()
        wav, _ = librosa.load(path, sr=16000)
        t = torch.from_numpy(wav).unsqueeze(0).float().to(device)
        feat = torchaudio.compliance.kaldi.fbank(t, num_mel_bins=80, dither=0, sample_frequency=16000)
        feat = feat - feat.mean(dim=0, keepdim=True)
        with torch.no_grad():
            e = model(feat.unsqueeze(0))
        return torch.nn.functional.normalize(e.squeeze(0), dim=-1).cpu()


app = FastAPI(title="seed-vc", version="1.0")
engine = Engine()
engine_v2 = V2Engine()
similarity_encoder = SimilarityEncoder()


# --------------------------------------------------------------------------


class ConvertRequest(BaseModel):
    source: Union[str, List[str]] = Field(
        ..., description="Clip(s) supplying the performance. Path under /voices, or absolute."
    )
    target: str = Field(..., description="Clip supplying the voice identity. Path under /voices.")
    output_path: Optional[str] = Field(
        None, description="Write result under /output and return the path. Required for batches."
    )
    version: str = Field("v1", description="v1 (DiT+whisper) or v2 (CFM+AR+ASTRAL)")
    diffusion_steps: int = DEFAULT_DIFFUSION_STEPS
    # v1 only
    inference_cfg_rate: float = DEFAULT_CFG_RATE
    # v2 only -- v1's single CFG rate splits in two here.
    # 0.7 matches upstream's code default (the Gradio demo ships 0.0, which is
    # worse). Measured across 15 clips: 0.0 -> 0.7 cuts WER 3.1% -> 2.4%, fixing
    # the worst offenders outright (amused 14.3% -> 9.5%, tender 7.3% -> 2.4%),
    # while F0 spread *rises* 3.21 -> 3.50 and identity gives up only 0.013.
    # There is no reason to run 0.0.
    intelligibility_cfg_rate: float = 0.7
    similarity_cfg_rate: float = 0.7
    # v2 only. MUST stay False for this pipeline: it transfers style from the
    # *reference*, which is a neutral anchor, so enabling it flattens the very
    # emotion the source clip exists to carry. Measured: F0 spread 3.38 -> 2.89
    # semitones, dynamic range 21.2 -> 19.0 dB.
    convert_style: bool = False
    length_adjust: float = 1.0
    subtype: str = "PCM_16"
    # v1 only, and only meaningful when the container runs with
    # SEEDVC_ENABLE_F0=1 -- the speech-only wrapper never loads the F0 DiT, so
    # these would otherwise be accepted and quietly ignored. They were, for a
    # while: the fields simply did not exist here, pydantic dropped them, and a
    # test of `f0_condition` looked like it ran and returned a clean negative.
    # Rejected explicitly below rather than ignored, so that can't recur.
    f0_condition: bool = False
    auto_f0_adjust: bool = False   # upstream defaults True; it pulls source F0
                                   # toward the target, which is the flattening
                                   # this pipeline is trying to avoid
    pitch_shift: float = 0.0
    # The project whose folders this request reads and writes, under
    # PROJECTS_DIR (project_roots.py). None = the fixed /voices and /output.
    project: Optional[str] = None


def _roots(project: Optional[str]) -> tuple:
    """(voices root, output root) for a request -- seed-vc is Qwen's, so the
    project's Qwen folders. 400 for a project this server cannot serve."""
    try:
        return project_roots.roots(project, "Qwen", VOICES_DIR, OUTPUT_DIR)
    except project_roots.ProjectError as e:
        raise HTTPException(400, str(e))


def _resolve_input(path: str, voices: Path = VOICES_DIR, output: Path = OUTPUT_DIR) -> str:
    """Resolve a caller-supplied input path, confined to the voices and output roots."""
    candidate = Path(path)
    roots = [voices.resolve(), output.resolve()]
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (voices / path).resolve()
        if not resolved.is_file():
            alt = (output / path).resolve()
            if alt.is_file():
                resolved = alt
    if not any(r == resolved or r in resolved.parents for r in roots):
        raise HTTPException(400, f"input path must be inside {voices} or {output}")
    if not resolved.is_file():
        raise HTTPException(404, f"no audio at {resolved}")
    return str(resolved)


def _resolve_output(path: str, index: int, count: int, output: Path = OUTPUT_DIR) -> Path:
    root = output.resolve()
    resolved = (root / path.lstrip("/")).resolve()
    if resolved != root and root not in resolved.parents:
        raise HTTPException(400, f"output_path must stay inside {output}")
    if count > 1:
        resolved = resolved.with_name(f"{resolved.stem}_{index:04d}{resolved.suffix or '.wav'}")
    elif not resolved.suffix:
        resolved = resolved.with_suffix(".wav")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved


@app.get("/health")
def health():
    # f0_enabled tells a client which mode this container is in *before* it
    # offers f0_condition/auto_f0_adjust/pitch_shift as options -- those are
    # rejected outright when the F0 stack wasn't loaded, and a UI that can't
    # see the difference either hides a working feature or offers one that
    # 400s.
    return {"status": "ok", "loaded_v1": engine.loaded, "loaded_v2": engine_v2.loaded,
            "f0_enabled": ENABLE_F0,
            # Whether a request may name its project (project_roots.py).
            "projects": project_roots.PROJECTS_DIR is not None}


@app.post("/v1/unload")
def unload():
    """Release VRAM now. Call at a stage boundary so the TTS model can load."""
    return {"unloaded_v1": engine.unload(), "unloaded_v2": engine_v2.unload()}


@app.get("/v1/voices")
def list_voices(project: Optional[str] = None):
    voices = _roots(project)[0]
    # Recursive: callers may organize /voices into subfolders (e.g.
    # "<book>/main_characters/<character>.wav") -- the relative path
    # (not just the trailing filename) is what a caller needs back to
    # round-trip against _resolve_input, which already supports nested
    # relative paths.
    return {
        "voices": sorted(p.relative_to(voices).as_posix() for p in voices.rglob("*.wav")),
        "voices_dir": str(voices),
    }


class SimilarityRequest(BaseModel):
    names: List[str] = Field(
        ..., description="Voice clip filenames (or paths) under /voices to compare pairwise, min 2."
    )
    project: Optional[str] = None


@app.post("/v1/similarity")
def similarity(request: SimilarityRequest):
    """Pairwise CAMPPlus speaker-embedding cosine similarity across the given
    clips -- the same encoder seed-vc itself uses for identity, so a score
    reflects speaker-verification space rather than generic audio similarity
    (see seed_VC.md: ~0.7 is the conventional same-speaker threshold).

    Returns raw scores only -- threshold flagging is left to the caller, so
    a client can adjust its threshold without recomputing embeddings.
    """
    if len(request.names) < 2:
        raise HTTPException(400, "need at least two names to compare")
    voices, output = _roots(request.project)
    resolved = {name: _resolve_input(name, voices, output) for name in request.names}
    embeddings = {name: similarity_encoder.embed(path) for name, path in resolved.items()}
    pairs = [
        {"a": a, "b": b, "score": round(float(embeddings[a] @ embeddings[b]), 4)}
        for a, b in itertools.combinations(request.names, 2)
    ]
    return {"pairs": pairs}


@app.post("/v1/convert")
def convert(request: ConvertRequest):
    """Stamp `target`'s voice identity onto `source`'s performance.

    `source` accepts a list -- that's the natural batch for this workload, since
    one character's whole emotional reference set is N performances against a
    single identity. The model is loaded once for the batch.
    """
    sources = request.source if isinstance(request.source, list) else [request.source]
    if not sources:
        # Otherwise the loop below never runs and the response fails on an
        # unset sample rate -- a 500 for what is a bad request.
        raise HTTPException(400, "source is empty -- nothing to convert")
    if len(sources) > 1 and not request.output_path:
        raise HTTPException(400, "output_path is required when converting a batch")

    # Fail loudly rather than ignoring an F0 parameter that cannot take effect.
    # Silently dropping these is how a test of `f0_condition` produced a clean
    # negative result from a request that never engaged the F0 model at all.
    f0_requested = request.f0_condition or request.auto_f0_adjust or request.pitch_shift
    if f0_requested and request.version == "v2":
        raise HTTPException(400, "f0_condition/auto_f0_adjust/pitch_shift are v1-only parameters")
    if f0_requested and not ENABLE_F0:
        raise HTTPException(
            400,
            "f0_condition/auto_f0_adjust/pitch_shift need the F0 model, which this "
            "container did not load. Restart it with SEEDVC_ENABLE_F0=1 (~5GB of "
            "extra weights and VRAM).",
        )

    voices, output = _roots(request.project)
    target = _resolve_input(request.target, voices, output)
    resolved_sources = [_resolve_input(s, voices, output) for s in sources]

    started = time.monotonic()
    clips: List[Dict[str, Any]] = []
    try:
        for index, src in enumerate(resolved_sources):
            if request.version == "v2":
                wav, sr = engine_v2.convert(
                    source=src, target=target,
                    diffusion_steps=request.diffusion_steps,
                    intelligibility_cfg_rate=request.intelligibility_cfg_rate,
                    similarity_cfg_rate=request.similarity_cfg_rate,
                    length_adjust=request.length_adjust,
                    convert_style=request.convert_style,
                )
            else:
                wav, sr = engine.convert(
                    source=src, target=target,
                    diffusion_steps=request.diffusion_steps,
                    inference_cfg_rate=request.inference_cfg_rate,
                    length_adjust=request.length_adjust,
                    f0_condition=request.f0_condition,
                    auto_f0_adjust=request.auto_f0_adjust,
                    pitch_shift=request.pitch_shift,
                )
            entry: Dict[str, Any] = {
                "source": src,
                "duration": round(len(wav) / sr, 3),
            }
            if request.output_path:
                out = _resolve_output(request.output_path, index, len(resolved_sources), output)
                sf.write(str(out), wav, sr, subtype=request.subtype)
                entry["path"] = str(out)
                # Relative to the output root: what a client joins onto its
                # own view of that folder, whichever mount this container used.
                entry["rel"] = project_roots.relative(out, output)
            clips.append(entry)
    except torch.cuda.OutOfMemoryError as e:
        raise HTTPException(507, f"Out of GPU memory: {e}")

    elapsed = time.monotonic() - started
    total_audio = sum(c["duration"] for c in clips)
    return {
        "target": target,
        "sample_rate": sr,
        "clips": clips,
        "version": request.version,
        "diffusion_steps": request.diffusion_steps,
        "inference_cfg_rate": request.inference_cfg_rate,
        "elapsed": round(elapsed, 2),
        "realtime_factor": round(total_audio / elapsed, 2) if elapsed > 0 else None,
    }


@app.exception_handler(Exception)
def unhandled(request, exc):
    return JSONResponse(status_code=500, content={"error": f"{type(exc).__name__}: {exc}"})

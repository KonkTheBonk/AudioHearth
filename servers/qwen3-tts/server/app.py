"""HTTP front end for the Qwen3-TTS sidecar.

Deliberately shaped like the llama.cpp server in ai-stack: a long-running
container that owns the model, an OpenAI-ish /v1 namespace, and /v1/models
reporting which preset is resident. A client stays a thin HTTP wrapper with no
torch dependency of its own.

Audio comes back one of two ways, chosen per request:

  * default -- base64 WAV in the JSON response. Convenient, self-contained,
    fine for the handful of calls that generate voice samples.
  * `output_path` set -- the server writes the WAV under /output and returns
    its path. This is the one to use for bulk line-by-line synthesis, where
    base64-ing thousands of clips through JSON is pure overhead and the files
    need to land on disk regardless.
"""

import base64
import io
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

import project_roots
from engine import TTSEngine

CONFIG_PATH = os.environ.get("TTS_CONFIG", "/config.ini")
VOICES_DIR = os.environ.get("TTS_VOICES_DIR", "/voices")
OUTPUT_DIR = Path(os.environ.get("TTS_OUTPUT_DIR", "/output"))
IDLE_UNLOAD = int(os.environ.get("TTS_IDLE_UNLOAD_SECONDS", "600"))
# Exit after answering an out-of-memory 507, so the container's restart policy
# brings back a clean process. Found 2026-10-01: after a CUDA OOM the 4070's
# server held ~13 GB while /health said no model was loaded, and /v1/unload
# freed none of it -- only a new process did. Every retry the client made in
# that state failed the same way.
RESTART_ON_OOM = os.environ.get("TTS_RESTART_ON_OOM", "1") != "0"
OOM_EXIT_CODE = 75
# Lets a client tell the process that answered its 507 from the one that
# replaced it (tts.wait_for_restart in ai-audiobook).
STARTED = time.time()

app = FastAPI(title="Qwen3-TTS", version="1.0")
engine = TTSEngine(CONFIG_PATH, VOICES_DIR, idle_unload_seconds=IDLE_UNLOAD)


# --------------------------------------------------------------------------
# request models
# --------------------------------------------------------------------------


class GenerationParams(BaseModel):
    """Sampling knobs common to all three generation modes.

    Left as None by default so the model's own generate_config.json defaults
    apply -- Qwen ships tuned values per variant and overriding them blindly
    tends to make output worse, not better.
    """

    language: str = "English"
    model: Optional[str] = Field(None, description="Preset name from config.ini; auto-selected by type if omitted")
    max_new_tokens: Optional[int] = None
    do_sample: Optional[bool] = None
    top_k: Optional[int] = None
    top_p: Optional[float] = None
    temperature: Optional[float] = None
    repetition_penalty: Optional[float] = None
    seed: Optional[int] = None

    # Write to /output/<output_path> and return the path instead of base64.
    output_path: Optional[str] = None
    # The project whose folders this request reads and writes, under
    # PROJECTS_DIR (project_roots.py). None = the fixed /voices and /output.
    project: Optional[str] = None
    # PCM_16 keeps clips a third the size of float32 at no audible cost for
    # speech; override to FLOAT if something downstream wants full precision.
    subtype: str = "PCM_16"

    def generate_kwargs(self) -> Dict[str, Any]:
        keys = (
            "max_new_tokens",
            "do_sample",
            "top_k",
            "top_p",
            "temperature",
            "repetition_penalty",
        )
        return {k: getattr(self, k) for k in keys if getattr(self, k) is not None}


class VoiceDesignRequest(GenerationParams):
    text: Union[str, List[str]]
    instruct: Union[str, List[str]] = Field(..., description="Natural-language description of the voice to design -- a list when `text` is a batch, aligned 1:1 (the underlying model supports a distinct instruct per batch item, see qwen_tts_model.py's generate_voice_design)")


class CustomVoiceRequest(GenerationParams):
    text: Union[str, List[str]]
    speaker: str
    instruct: Optional[str] = None


class VoiceCloneRequest(GenerationParams):
    text: Union[str, List[str]]
    voice: Optional[str] = Field(None, description="Registered voice name; its clone prompt is cached")
    ref_audio: Optional[str] = Field(None, description="Path to a reference wav, if not using `voice`")
    ref_text: Optional[str] = Field(None, description="Transcript of ref_audio (required for ICL mode)")
    x_vector_only_mode: bool = False
    instruct: Optional[str] = Field(
        None, description="Per-line delivery direction layered on top of the cloned voice, e.g. "
        "'Screaming with rage, voice breaking'. Unsupported combination per the model's own public "
        "API, but the underlying model.generate() accepts it -- see engine.py's generate_voice_clone."
    )


class RegisterVoiceRequest(BaseModel):
    name: str
    project: Optional[str] = None
    reference_text: str = Field(..., description="Exact transcript of the reference audio")
    audio_b64: Optional[str] = None
    audio_path: Optional[str] = Field(None, description="Path to an existing wav, as an alternative to audio_b64")


class DesignAndRegisterRequest(VoiceDesignRequest):
    """Design a voice and keep it as a reusable reference in one call.

    This is the natural stage-5 operation: the text being synthesised doubles
    as the reference transcript, so the clip and its transcript are guaranteed
    to match -- which matters because ICL cloning conditions on both.

    `name`/`text`/`instruct` may all be batched together (lists of equal
    length, one design+register per position) -- each item still gets its
    own instruct AND registers under its own name, unlike a bare /v1/
    voice_clone batch (which shares one voice across every item). Safe
    specifically because every caller of the batched form today shares one
    seed across the whole batch on purpose (see _seed -- one torch.manual_
    seed call per request, not per item): the generic emotion pool's 15
    clips per identity already use one fixed seed regardless of emotion, so
    batching doesn't change that. A caller needing a genuinely distinct
    seed per item (e.g. different characters' neutral voices) still needs
    one request per item -- this endpoint has no per-item seed control.
    """

    name: Union[str, List[str]]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _as_list(value: Union[str, List[str]]) -> List[str]:
    return value if isinstance(value, list) else [value]


def _encode_wav(wav: np.ndarray, sample_rate: int, subtype: str) -> str:
    buffer = io.BytesIO()
    sf.write(buffer, wav, sample_rate, format="WAV", subtype=subtype)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _roots(project: Optional[str]) -> tuple:
    """(voices root, output root) for a request; 400 for a project this
    server cannot serve."""
    try:
        return project_roots.roots(project, "Qwen", Path(VOICES_DIR), OUTPUT_DIR)
    except project_roots.ProjectError as e:
        raise HTTPException(400, str(e))


def _resolve_output_path(output_path: str, index: int, count: int, output_root: Path = OUTPUT_DIR) -> Path:
    """Map a client-supplied output path into /output, refusing escapes.

    The client names files; it does not get to choose where on the container
    filesystem they land. Always interpreted relative to /output, and the
    resolved result is re-checked so `../` can't climb out. For a batch, an
    index is appended so one request can't have every clip overwrite the same
    file.
    """
    root = output_root.resolve()
    resolved = (root / output_path.lstrip("/")).resolve()

    if resolved != root and root not in resolved.parents:
        raise HTTPException(400, f"output_path must stay inside {output_root}")

    if count > 1:
        resolved = resolved.with_name(f"{resolved.stem}_{index:04d}{resolved.suffix or '.wav'}")
    elif not resolved.suffix:
        resolved = resolved.with_suffix(".wav")

    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved


def _build_response(
    wavs: List[np.ndarray],
    sample_rate: int,
    params: GenerationParams,
    model_name: str,
    elapsed: float,
) -> Dict[str, Any]:
    clips: List[Dict[str, Any]] = []
    output_root = _roots(params.project)[1]
    for index, wav in enumerate(wavs):
        entry: Dict[str, Any] = {"duration": round(len(wav) / sample_rate, 3)}
        if params.output_path:
            path = _resolve_output_path(params.output_path, index, len(wavs), output_root)
            sf.write(str(path), wav, sample_rate, subtype=params.subtype)
            entry["path"] = str(path)
            # Relative to the output root: what a client joins onto its own
            # view of that folder, whichever mount this container used.
            entry["rel"] = project_roots.relative(path, output_root)
        else:
            entry["audio_b64"] = _encode_wav(wav, sample_rate, params.subtype)
        clips.append(entry)

    total_audio = sum(clip["duration"] for clip in clips)
    return {
        "model": model_name,
        "sample_rate": sample_rate,
        "clips": clips,
        "elapsed": round(elapsed, 2),
        # Ratio of audio produced to wall time spent. >1 means faster than
        # real time; it's the number that tells you whether synthesising a
        # whole book is an afternoon or a weekend.
        "realtime_factor": round(total_audio / elapsed, 2) if elapsed > 0 else None,
    }


def _seed(params: GenerationParams) -> None:
    """Make one request reproducible when asked.

    Voice *design* is sampled, so the same description yields a different
    voice each call. Pinning the seed is what lets a designed voice be
    regenerated exactly if its wav is ever lost.
    """
    if params.seed is not None:
        torch.manual_seed(params.seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(params.seed)


class _OutOfMemory(Exception):
    pass


def _handle(fn, *args, **kwargs):
    """Translate engine-level errors into useful HTTP status codes."""
    try:
        return fn(*args, **kwargs)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))
    except torch.cuda.OutOfMemoryError as e:
        # Same class on ROCm, worded "HIP out of memory".
        raise _OutOfMemory(str(e))


def _exit_for_restart():
    print(f"Out of GPU memory -- exiting ({OOM_EXIT_CODE}) so the container restarts with a clean process", flush=True)
    os._exit(OOM_EXIT_CODE)


@app.exception_handler(_OutOfMemory)
def out_of_memory(request, exc):
    """507, then exit once it has been sent.

    The exit runs as the response's background task, i.e. after the body went
    out, so the client gets the reason rather than a dropped connection. os._exit
    rather than a graceful shutdown: a request queued behind the engine lock
    would otherwise run on the very memory this is getting rid of.
    """
    detail = f"Out of GPU memory: {exc}"
    if RESTART_ON_OOM:
        detail += " -- the TTS server is restarting to release it"
    return JSONResponse(
        status_code=507,
        content={"detail": detail, "restarting": RESTART_ON_OOM},
        background=BackgroundTask(_exit_for_restart) if RESTART_ON_OOM else None,
    )


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------


@app.get("/health")
def health():
    return {"status": "ok", "loaded_model": engine.loaded_model, "started": STARTED,
            # Whether a request may name its project (project_roots.py).
            "projects": project_roots.PROJECTS_DIR is not None}


@app.get("/v1/models")
def list_models():
    return {"object": "list", "data": engine.status()}


@app.post("/v1/unload")
def unload():
    """Release VRAM now, rather than waiting out the idle timer.

    The pipeline calls this at a stage boundary so the next stage's model has
    the whole card to load into.
    """
    return {"unloaded": engine.unload(), "loaded_model": engine.loaded_model}


@app.post("/v1/voice_design")
def voice_design(request: VoiceDesignRequest):
    _seed(request)
    started = time.monotonic()
    wavs, sample_rate, model_name = _handle(
        engine.generate_voice_design,
        request.model,
        text=_as_list(request.text),
        instruct=request.instruct,
        language=request.language,
        **request.generate_kwargs(),
    )
    return _build_response(wavs, sample_rate, request, model_name, time.monotonic() - started)


@app.post("/v1/custom_voice")
def custom_voice(request: CustomVoiceRequest):
    _seed(request)
    started = time.monotonic()
    wavs, sample_rate, model_name = _handle(
        engine.generate_custom_voice,
        request.model,
        text=_as_list(request.text),
        speaker=request.speaker,
        instruct=request.instruct,
        language=request.language,
        **request.generate_kwargs(),
    )
    return _build_response(wavs, sample_rate, request, model_name, time.monotonic() - started)


@app.post("/v1/voice_clone")
def voice_clone(request: VoiceCloneRequest):
    voices_root = _roots(request.project)[0]
    _seed(request)
    started = time.monotonic()
    wavs, sample_rate, model_name = _handle(
        engine.generate_voice_clone,
        request.model,
        voice=request.voice,
        voices_root=voices_root,
        ref_audio=request.ref_audio,
        ref_text=request.ref_text,
        x_vector_only_mode=request.x_vector_only_mode,
        instruct=request.instruct,
        text=_as_list(request.text),
        language=request.language,
        **request.generate_kwargs(),
    )
    return _build_response(wavs, sample_rate, request, model_name, time.monotonic() - started)


@app.get("/v1/voices")
def list_voices(project: Optional[str] = None):
    voices_root = _roots(project)[0]
    return {
        "voices": engine.registry(voices_root).list(),
        "cached_prompts": engine.cached_voice_prompts(voices_root),
    }


@app.post("/v1/voices")
def register_voice(request: RegisterVoiceRequest):
    if not request.audio_b64 and not request.audio_path:
        raise HTTPException(400, "One of audio_b64 or audio_path is required")

    if request.audio_b64:
        buffer = io.BytesIO(base64.b64decode(request.audio_b64))
        wav, sample_rate = sf.read(buffer, dtype="float32")
    else:
        source = Path(request.audio_path)
        if not source.is_file():
            raise HTTPException(404, f"No audio at {source}")
        wav, sample_rate = sf.read(str(source), dtype="float32")

    # Mono: the speaker encoder expects a single channel, and a stereo
    # reference would otherwise fail deep inside the tokenizer.
    if wav.ndim > 1:
        wav = wav.mean(axis=1)

    voices_root = _roots(request.project)[0]
    path = engine.registry(voices_root).save(request.name, wav, sample_rate, request.reference_text)
    # A re-registered voice must not keep serving the old clip's prompt.
    engine.drop_cached_prompt(request.name, voices_root)
    return {"name": request.name, "path": str(path), "duration": round(len(wav) / sample_rate, 2)}


@app.post("/v1/voices/design")
def design_and_register(request: DesignAndRegisterRequest):
    is_batch = isinstance(request.text, list)
    texts = _as_list(request.text)
    names = _as_list(request.name) if is_batch else [request.name]
    instructs = _as_list(request.instruct) if is_batch else [request.instruct]

    if is_batch and not (len(texts) == len(names) == len(instructs)):
        raise HTTPException(400, f"Batch size mismatch: text={len(texts)}, name={len(names)}, instruct={len(instructs)}")

    voices_root = _roots(request.project)[0]
    _seed(request)
    started = time.monotonic()
    wavs, sample_rate, model_name = _handle(
        engine.generate_voice_design,
        request.model,
        text=texts,
        instruct=instructs if is_batch else request.instruct,
        language=request.language,
        **request.generate_kwargs(),
    )

    items = []
    for name, wav, text in zip(names, wavs, texts):
        path = engine.registry(voices_root).save(name, wav, sample_rate, text)
        engine.drop_cached_prompt(name, voices_root)
        items.append({"name": name, "path": str(path), "duration": round(len(wav) / sample_rate, 2)})

    elapsed = round(time.monotonic() - started, 2)
    if not is_batch:
        # Exact original flat single-item response shape, preserved for
        # every existing caller (voice_generation.py, generic_pool.py) --
        # only a genuinely batched request (list text) gets the new
        # list-shaped response below.
        item = items[0]
        return {
            "name": item["name"], "path": item["path"], "model": model_name,
            "sample_rate": sample_rate, "duration": item["duration"],
            "elapsed": elapsed, "instruct": request.instruct,
        }
    return {"items": items, "model": model_name, "sample_rate": sample_rate, "elapsed": elapsed}


@app.delete("/v1/voices/{name:path}")
def delete_voice(name: str, project: Optional[str] = None):
    voices_root = _roots(project)[0]
    engine.drop_cached_prompt(name, voices_root)
    if not engine.registry(voices_root).delete(name):
        raise HTTPException(404, f"No registered voice named {name!r}")
    return {"deleted": name}


@app.exception_handler(Exception)
def unhandled(request, exc):
    """Return the failure instead of dropping the connection.

    A client mid-way through thousands of lines needs to know *which* line
    failed and why, not just that the socket closed.
    """
    return JSONResponse(status_code=500, content={"error": f"{type(exc).__name__}: {exc}"})

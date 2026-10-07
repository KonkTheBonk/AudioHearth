"""HTTP surface for Breeze TTS 2, shaped like the other services in this stack.

Route names and payload shapes deliberately mirror qwen3-tts/server so that the
client side (ai-audiobook/lib/breeze_tts.py) can be as thin as lib/tts.py is.
Everything engine-specific is absorbed here rather than at the call site:

  * the voice REGISTRY is the /voices tree, resolved server-side. Upstream takes
    a multipart reference upload on every request; the pipeline thinks in
    registry names like "<book>/<category>/<name>/<slug>". Resolving here means
    the wav never crosses the wire, which matters because a book is ~17k
    requests against the same handful of clips.
  * the TRANSCRIPT comes from the "<slug>.reference.txt" sidecar the pipeline
    already writes beside every clip. Breeze conditions cloning on it and
    refuses a mismatched pair, so it cannot be defaulted.
  * output is written under /output using the pipeline's own naming, so
    narration's manifest layer sees the same files it would from qwen3-tts.
  * raw PCM is wrapped into a wav here. Everything downstream (audio_mastering,
    the ffmpeg concat, the duration model calibrated on 3,130 clips) expects one.

Single concurrency is real: the model is one runtime and requests are serialised
by the engine lock. Unlike upstream, a queued request WAITS rather than being
rejected with 409 -- the pipeline's existing thread pools would otherwise turn
routine contention into hard failures.
"""
from __future__ import annotations

import io
import itertools
import os
import threading
import time
import wave
from pathlib import Path
from typing import Optional

import torch
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask

import project_roots
from engine import BATCH_CHARS, ENGINE, MAX_BATCH

VOICES_ROOT = Path(os.environ.get("BREEZE_VOICES_ROOT", "/voices"))
OUTPUT_ROOT = Path(os.environ.get("BREEZE_OUTPUT_ROOT", "/output"))

# Same contract as qwen3-tts's TTS_RESTART_ON_OOM: after an out-of-memory error
# the process answers 507 and exits, and the restart policy brings back a clean
# one. Freeing a CUDA/HIP OOM in place is not reliable -- qwen3-tts kept ~13 GB
# after one that no unload released.
RESTART_ON_OOM = os.environ.get("BREEZE_RESTART_ON_OOM", "1") != "0"
OOM_EXIT_CODE = 75
# Lets a client tell the process that answered its 507 from the one that
# replaced it (tts.wait_for_restart in ai-audiobook).
STARTED = time.time()

app = FastAPI(title="Breeze TTS 2", version="1.0")


def _wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _roots(project: Optional[str]) -> tuple:
    """(voices root, output root) for a request; 400 for a project this
    server cannot serve (project_roots.py)."""
    try:
        return project_roots.roots(project, "Breeze2", VOICES_ROOT, OUTPUT_ROOT)
    except project_roots.ProjectError as e:
        raise HTTPException(400, str(e))


def _resolve_voice(voice: str, voices_root: Path = VOICES_ROOT) -> tuple:
    """Registry name -> (wav path, transcript). 400s with a usable message.

    Path-traversal guarded: `voice` arrives from a client and is joined onto
    VOICES_ROOT, so the resolved path is checked to still be inside it. Same
    posture as voice_paths.resolve_clip_path on the pipeline side.
    """
    wav = (voices_root / f"{voice}.wav").resolve()
    if not wav.is_relative_to(voices_root.resolve()):
        raise HTTPException(400, f"voice {voice!r} resolves outside the voices root")
    if not wav.is_file():
        raise HTTPException(404, f"no clip for voice {voice!r}")
    sidecar = wav.parent / f"{wav.stem}.reference.txt"
    if not sidecar.is_file():
        raise HTTPException(
            400,
            f"voice {voice!r} has no transcript sidecar ({sidecar.name}). Breeze "
            "conditions cloning on the reference transcript, so this cannot be defaulted.",
        )
    return wav, sidecar.read_text(encoding="utf-8").strip()


def _emit(pcm: bytes, output_path: Optional[str], suffix: str = "", info: Optional[dict] = None,
          output_root: Path = OUTPUT_ROOT) -> dict:
    rate = ENGINE.sample_rate()
    entry = {"seconds": round(len(pcm) / 2 / rate, 3), "sample_rate": rate, **(info or {})}
    if output_path:
        dest = (output_root / f"{output_path}{suffix}.wav").resolve()
        if not dest.is_relative_to(output_root.resolve()):
            raise HTTPException(400, "output_path escapes the output root")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_wav_bytes(pcm, rate))
        entry["path"] = str(dest)
        # Relative to the output root: what a client joins onto its own view
        # of that folder, whichever mount this container used.
        entry["rel"] = project_roots.relative(dest, output_root)
    return entry


class _OutOfMemory(Exception):
    pass


def _synthesize(text: str, **kwargs) -> tuple:
    """ENGINE.synthesize with engine errors turned into HTTP answers."""
    try:
        return ENGINE.synthesize(text, **kwargs)
    except ValueError as e:      # prepare_inputs: bad pairing, missing field
        raise HTTPException(400, str(e))
    except torch.cuda.OutOfMemoryError as e:
        # Same class on ROCm, worded "HIP out of memory".
        raise _OutOfMemory(str(e))


def _synthesize_batch(requests: list, **kwargs) -> list:
    try:
        return ENGINE.synthesize_batch(requests, **kwargs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except torch.cuda.OutOfMemoryError as e:
        raise _OutOfMemory(str(e))


def _exit_for_restart():
    print(f"Out of GPU memory -- exiting ({OOM_EXIT_CODE}) so the container restarts with a clean process", flush=True)
    os._exit(OOM_EXIT_CODE)


@app.exception_handler(_OutOfMemory)
def out_of_memory(request, exc):
    """507, then exit once it has been sent -- see qwen3-tts/server/app.py,
    whose wording ("...the TTS server is restarting...") the client matches."""
    detail = f"Out of GPU memory: {exc}"
    if RESTART_ON_OOM:
        detail += " -- the TTS server is restarting to release it"
    return JSONResponse(
        status_code=507,
        content={"detail": detail, "restarting": RESTART_ON_OOM},
        background=BackgroundTask(_exit_for_restart) if RESTART_ON_OOM else None,
    )


# -- lifecycle ---------------------------------------------------------------


@app.get("/health")
def health() -> dict:
    """Answers before the model is loaded, deliberately -- the container spends
    most of its life up and idle, and a health check must not force a load."""
    return {"status": "ok", "loaded": ENGINE.loaded(), "sample_rate": ENGINE.sample_rate(),
            "started": STARTED,
            # Whether a request may name its project (project_roots.py).
            "projects": project_roots.PROJECTS_DIR is not None}


@app.get("/v1/models")
def models() -> dict:
    return {"models": [{"type": "base", "name": "breeze-tts-2", "downloaded": True,
                        "loaded": ENGINE.loaded()}]}


@app.post("/v1/unload")
def unload() -> dict:
    """Release the GPU now. The stack's one-model-at-a-time rule depends on this
    existing; upstream provides no equivalent."""
    return {"unloaded": ENGINE.unload()}


# -- registry (derived from the voices tree, not held in memory) --------------


@app.get("/v1/voices")
def list_voices(project: Optional[str] = None) -> dict:
    voices_root = _roots(project)[0]
    if not voices_root.is_dir():
        return {"voices": []}
    return {"voices": [
        {"name": str(p.relative_to(voices_root).with_suffix("")),
         "has_reference_text": (p.parent / f"{p.stem}.reference.txt").is_file()}
        for p in sorted(voices_root.rglob("*.wav"))
    ]}


# -- speaker similarity ------------------------------------------------------

CAMPPLUS_WEIGHTS = Path(os.environ.get("CAMPPLUS_WEIGHTS", "/models/campplus/campplus_cn_common.bin"))


class SimilarityEncoder:
    """CAMPPlus speaker embeddings -- the same model, weights and features as
    seed-vc's SimilarityEncoder (seed-vc/server/app.py), so a score here equals
    the score there and the app's thresholds (~0.7 = same speaker) carry over.

    Moved here so a Breeze project needs no seed-vc service: its checks (cast
    similarity, and whether a directed clip drifted from its anchor) need an
    embedding, never a conversion. ~30 MB resident once loaded, so it stays --
    /v1/unload releases the TTS model, which is what the VRAM rule is about.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._model = None
        self._device = None

    def _ensure(self):
        with self._lock:
            if self._model is None:
                from campplus.DTDNN import CAMPPlus
                if not CAMPPLUS_WEIGHTS.is_file():
                    raise HTTPException(503, f"CAMPPlus weights not found at {CAMPPLUS_WEIGHTS}")
                self._device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
                model = CAMPPlus(feat_dim=80, embedding_size=192)
                model.load_state_dict(torch.load(CAMPPLUS_WEIGHTS, map_location="cpu", weights_only=True))
                self._model = model.eval().to(self._device)
            return self._model, self._device

    def embed(self, path: Path) -> torch.Tensor:
        import librosa
        import torchaudio
        model, device = self._ensure()
        wav, _ = librosa.load(str(path), sr=16000)
        t = torch.from_numpy(wav).unsqueeze(0).float().to(device)
        feat = torchaudio.compliance.kaldi.fbank(t, num_mel_bins=80, dither=0, sample_frequency=16000)
        feat = feat - feat.mean(dim=0, keepdim=True)
        with torch.no_grad():
            e = model(feat.unsqueeze(0))
        return torch.nn.functional.normalize(e.squeeze(0), dim=-1).cpu()


SIMILARITY = SimilarityEncoder()


class SimilarityRequest(BaseModel):
    # Clips under /voices, with or without ".wav" -- seed-vc's callers pass the
    # filename, the registry name is the same string without it.
    names: list[str]
    project: Optional[str] = None


def _resolve_clip(name: str, voices_root: Path = VOICES_ROOT, output_root: Path = OUTPUT_ROOT) -> Path:
    """Same rules as seed-vc's _resolve_input: an absolute path must lie inside
    /voices or /output; a relative one is tried under /voices, then /output --
    the drift check compares a rendered clip (output) with its anchor (voices)."""
    if not name.endswith(".wav"):
        name = f"{name}.wav"
    roots = [voices_root.resolve(), output_root.resolve()]
    if Path(name).is_absolute():
        path = Path(name).resolve()
    else:
        path = (voices_root / name).resolve()
        if not path.is_file() and (output_root / name).resolve().is_file():
            path = (output_root / name).resolve()
    if not any(path.is_relative_to(r) for r in roots):
        raise HTTPException(400, f"{name!r} resolves outside {voices_root} and {output_root}")
    if not path.is_file():
        raise HTTPException(404, f"no clip {name!r}")
    return path


@app.post("/v1/similarity")
def similarity(req: SimilarityRequest) -> dict:
    """Pairwise CAMPPlus cosine similarity -- same contract as seed-vc's route:
    raw scores only, thresholding is the caller's (so a threshold can change
    without recomputing embeddings)."""
    if len(req.names) < 2:
        raise HTTPException(400, "need at least two names to compare")
    voices_root, output_root = _roots(req.project)
    paths = {name: _resolve_clip(name, voices_root, output_root) for name in req.names}
    embeddings = {name: SIMILARITY.embed(path) for name, path in paths.items()}
    return {"pairs": [
        {"a": a, "b": b, "score": round(float(embeddings[a] @ embeddings[b]), 4)}
        for a, b in itertools.combinations(req.names, 2)
    ]}


# -- synthesis ---------------------------------------------------------------


class CloneRequest(BaseModel):
    text: str | list[str]
    voice: str
    output_path: Optional[str] = None
    instruction: Optional[str] = None
    seed: int = 42
    # None = the template decides (engine.DEFAULT_CFG with an instruction, 1.0
    # without -- a plain clone has no negative prompt to guide against).
    cfg_scale: Optional[float] = None
    max_seconds: Optional[float] = None
    language: Optional[str] = None  # accepted and ignored; single bilingual model
    project: Optional[str] = None   # project_roots.py; None = the fixed /voices and /output


@app.post("/v1/voice_clone")
def voice_clone(req: CloneRequest) -> dict:
    """Synthesize in an existing voice. `instruction` steers delivery without
    changing identity -- the mode that could replace seed-vc emotion packs.

    A list of texts is looped, not batched: Breeze takes one utterance per
    generate. That is the real throughput difference against qwen3-tts and it is
    not hidden here.
    """
    voices_root, output_root = _roots(req.project)
    wav, ref_text = _resolve_voice(req.voice, voices_root)
    texts = [req.text] if isinstance(req.text, str) else list(req.text)
    clips = []
    for i, one in enumerate(texts):
        pcm, info = _synthesize(
            one, ref_audio_path=wav, ref_text=ref_text, instruction=req.instruction,
            seed=req.seed, cfg_scale=req.cfg_scale, max_seconds=req.max_seconds,
        )
        clips.append(_emit(pcm, req.output_path, "" if len(texts) == 1 else f"_{i:03d}", info, output_root))
    return {"clips": clips}


class DesignRequest(BaseModel):
    description: str
    text: str = "The quick brown fox jumps over the lazy dog."
    output_path: Optional[str] = None
    seed: int = 42
    # Design leans on instruction adherence far harder than cloning does, and
    # cfg_scale is the dial for exactly that. Upstream's guidance is 4; it trades
    # adherence against naturalness past some point, so sweep it. None = default.
    cfg_scale: Optional[float] = None
    project: Optional[str] = None


@app.post("/v1/voice_design")
def voice_design(req: DesignRequest) -> dict:
    """Create a NEW identity from a description, with no reference audio.

    This is the capability Qwen3-TTS calls VoiceDesign, and the reason Breeze can
    stand in for the whole anchor-generation stage rather than only for cloning.
    The result is not a persistent voice -- there is no id to call back. Save the
    wav and clone from it, which is exactly how the pipeline already treats a
    Qwen-designed anchor.
    """
    if not req.description.strip():
        raise HTTPException(400, "description is empty -- design needs one")
    output_root = _roots(req.project)[1]
    pcm, info = _synthesize(
        req.text, instruction=req.description, seed=req.seed, cfg_scale=req.cfg_scale,
    )
    return {"clips": [_emit(pcm, req.output_path, info=info, output_root=output_root)]}


class Item(BaseModel):
    text: str
    # A registry name clones (and, with an instruction, directs) that voice; no
    # voice plus an instruction designs one.
    voice: Optional[str] = None
    instruction: Optional[str] = None
    seed: int = 42
    cfg_scale: Optional[float] = None
    max_seconds: Optional[float] = None
    output_path: Optional[str] = None


class ItemsRequest(BaseModel):
    items: list[Item]
    project: Optional[str] = None   # one project per request, for every item


@app.post("/v1/synthesize_items")
def synthesize_items(req: ItemsRequest) -> dict:
    """Narration's batch shape: every item carries its own voice, direction,
    seed and output path.

    Unlike qwen3-tts's batch (one voice, many texts), members here may differ in
    voice and direction: generate() takes a reference and instruction per
    request. What they must share is the template and cfg, so items are grouped
    on those and batched up to BREEZE_MAX_BATCH (see engine.MAX_BATCH for the
    measurements). A group of one takes the streaming runtime, which is faster
    than generate() at batch 1.

    Every voice is resolved before anything is generated, so a typo in item 9
    fails the call in milliseconds instead of after eight clips.
    """
    if not req.items:
        raise HTTPException(400, "items is empty -- nothing to synthesize")
    voices_root, output_root = _roots(req.project)
    refs = {}
    for item in req.items:
        if not item.text.strip():
            raise HTTPException(400, "an item has empty text")
        if item.voice is None:
            if not (item.instruction and item.instruction.strip()):
                raise HTTPException(400, "an item has neither a voice nor an instruction")
        elif item.voice not in refs:
            refs[item.voice] = _resolve_voice(item.voice, voices_root)
    # Group by what must be shared within one generate(): the template (plain
    # clone, direction, design) and the cfg it runs at. Then length-sort each
    # group so a batch's members finish near together -- a batch runs as long
    # as its longest member. Results go back in request order.
    def template_key(item):
        has_ref, has_ins = item.voice is not None, bool(item.instruction and item.instruction.strip())
        return (has_ref, has_ins, item.cfg_scale if has_ins else None)
    groups = {}
    for i, item in enumerate(req.items):
        groups.setdefault(template_key(item), []).append(i)
    clips = [None] * len(req.items)
    for indices in groups.values():
        indices.sort(key=lambda i: len(req.items[i].text))
        batches, current, chars = [], [], 0
        for i in indices:
            n = len(req.items[i].text)
            if current and (len(current) >= MAX_BATCH or (BATCH_CHARS and chars + n > BATCH_CHARS)):
                batches.append(current)
                current, chars = [], 0
            current.append(i)
            chars += n
        if current:
            batches.append(current)
        for chunk in batches:
            first = req.items[chunk[0]]
            if len(chunk) == 1:
                wav, ref_text = refs.get(first.voice, (None, ""))
                pcm, info = _synthesize(
                    first.text, ref_audio_path=wav, ref_text=ref_text, instruction=first.instruction,
                    seed=first.seed, cfg_scale=first.cfg_scale, max_seconds=first.max_seconds,
                )
                clips[chunk[0]] = _emit(pcm, first.output_path, info=info, output_root=output_root)
                continue
            requests = []
            for i in chunk:
                wav, ref_text = refs.get(req.items[i].voice, (None, ""))
                requests.append({"text": req.items[i].text, "instruction": req.items[i].instruction,
                                 "ref_audio_path": wav, "ref_text": ref_text})
            caps = [req.items[i].max_seconds for i in chunk]
            results = _synthesize_batch(
                requests, seed=first.seed, cfg_scale=first.cfg_scale,
                max_seconds=None if None in caps else max(caps),
            )
            for i, (pcm, info) in zip(chunk, results):
                clips[i] = _emit(pcm, req.items[i].output_path, info=info, output_root=output_root)
    return {"clips": clips}


@app.post("/v1/audio/speech")
def speech_compat() -> Response:
    """Upstream's route, intentionally not reimplemented.

    It takes a multipart reference upload per request. This service resolves
    references from the mounted /voices tree instead, so the two cannot share a
    contract. Kept as an explicit 410 so anything still pointed at the old shape
    fails with an explanation rather than a bare 404.
    """
    raise HTTPException(
        410, "This service exposes /v1/voice_clone and /v1/voice_design. "
             "References resolve from the mounted /voices tree by registry name, "
             "not by multipart upload.",
    )

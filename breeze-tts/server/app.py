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
import os
import wave
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from engine import ENGINE

VOICES_ROOT = Path(os.environ.get("BREEZE_VOICES_ROOT", "/voices"))
OUTPUT_ROOT = Path(os.environ.get("BREEZE_OUTPUT_ROOT", "/output"))

app = FastAPI(title="Breeze TTS 2", version="1.0")


def _wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _resolve_voice(voice: str) -> tuple:
    """Registry name -> (wav path, transcript). 400s with a usable message.

    Path-traversal guarded: `voice` arrives from a client and is joined onto
    VOICES_ROOT, so the resolved path is checked to still be inside it. Same
    posture as voice_paths.resolve_clip_path on the pipeline side.
    """
    wav = (VOICES_ROOT / f"{voice}.wav").resolve()
    if not wav.is_relative_to(VOICES_ROOT.resolve()):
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


def _emit(pcm: bytes, output_path: Optional[str], suffix: str = "") -> dict:
    rate = ENGINE.sample_rate()
    entry = {"seconds": round(len(pcm) / 2 / rate, 3), "sample_rate": rate}
    if output_path:
        dest = (OUTPUT_ROOT / f"{output_path}{suffix}.wav").resolve()
        if not dest.is_relative_to(OUTPUT_ROOT.resolve()):
            raise HTTPException(400, "output_path escapes the output root")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_wav_bytes(pcm, rate))
        entry["path"] = str(dest)
    return entry


# -- lifecycle ---------------------------------------------------------------


@app.get("/health")
def health() -> dict:
    """Answers before the model is loaded, deliberately -- the container spends
    most of its life up and idle, and a health check must not force a load."""
    return {"status": "ok", "loaded": ENGINE.loaded(), "sample_rate": ENGINE.sample_rate()}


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
def list_voices() -> dict:
    if not VOICES_ROOT.is_dir():
        return {"voices": []}
    return {"voices": [
        {"name": str(p.relative_to(VOICES_ROOT).with_suffix("")),
         "has_reference_text": (p.parent / f"{p.stem}.reference.txt").is_file()}
        for p in sorted(VOICES_ROOT.rglob("*.wav"))
    ]}


# -- synthesis ---------------------------------------------------------------


class CloneRequest(BaseModel):
    text: str | list[str]
    voice: str
    output_path: Optional[str] = None
    instruction: Optional[str] = None
    seed: int = 42
    cfg_scale: float = 2.0
    language: Optional[str] = None  # accepted and ignored; single bilingual model


@app.post("/v1/voice_clone")
def voice_clone(req: CloneRequest) -> dict:
    """Synthesize in an existing voice. `instruction` steers delivery without
    changing identity -- the mode that could replace seed-vc emotion packs.

    A list of texts is looped, not batched: Breeze takes one utterance per
    generate. That is the real throughput difference against qwen3-tts and it is
    not hidden here.
    """
    wav, ref_text = _resolve_voice(req.voice)
    texts = [req.text] if isinstance(req.text, str) else list(req.text)
    clips = []
    for i, one in enumerate(texts):
        pcm = ENGINE.synthesize(
            one, ref_audio_path=wav, ref_text=ref_text, instruction=req.instruction,
            seed=req.seed, cfg_scale=req.cfg_scale,
        )
        clips.append(_emit(pcm, req.output_path, "" if len(texts) == 1 else f"_{i:03d}"))
    return {"clips": clips}


class DesignRequest(BaseModel):
    description: str
    text: str = "The quick brown fox jumps over the lazy dog."
    output_path: Optional[str] = None
    seed: int = 42
    # Design leans on instruction adherence far harder than cloning does, and
    # cfg_scale is the dial for exactly that. Upstream's guidance is to raise it
    # here; it trades adherence against naturalness past some point, so sweep it.
    cfg_scale: float = 4.0


@app.post("/v1/voice_design")
def voice_design(req: DesignRequest) -> dict:
    """Create a NEW identity from a description, with no reference audio.

    This is the capability Qwen3-TTS calls VoiceDesign, and the reason Breeze can
    stand in for the whole anchor-generation stage rather than only for cloning.
    The result is not a persistent voice -- there is no id to call back. Save the
    wav and clone from it, which is exactly how the pipeline already treats a
    Qwen-designed anchor.
    """
    pcm = ENGINE.synthesize(
        req.text, instruction=req.description, seed=req.seed, cfg_scale=req.cfg_scale,
    )
    return {"clips": [_emit(pcm, req.output_path)]}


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

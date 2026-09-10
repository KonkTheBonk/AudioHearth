"""Breeze TTS 2 backend, presenting the same surface as tts.py (Qwen3-TTS).

Deliberately interface-compatible with `tts.py` so a caller can be pointed at
either engine without touching call sites. The two servers are not remotely
alike underneath, and every difference is absorbed here:

  registry     qwen3-tts keeps a server-side voice registry (/v1/voices), and
               registration is a real HTTP call. Breeze has NO registry -- the
               reference wav and its transcript are sent with EVERY request.
               That sounds like a problem and is actually the opposite: both
               engines' "registry" was already just the contents of the shared
               voices tree (see voice_paths.py), so list_voices()/voice_exists()
               here read that tree directly and return the same names qwen3-tts
               would. register_voice() is therefore a no-op: the file the
               caller is "registering" is the file this backend already reads.

  transport    qwen3-tts takes JSON and (with output_path) writes the wav
               itself into its /output mount. Breeze takes multipart form data
               and STREAMS RAW PCM BACK, so the wav does not exist until this
               module writes it. output_path is honoured with the same meaning
               and the same on-disk result, so narration's manifest layer sees
               no difference.

  batching     qwen3-tts accepts text=[...] and synthesizes a batch in one
               call. Breeze takes exactly one `text` per request, so a list is
               looped. This is the real throughput cost of the swap and it is
               not hidden -- see BATCH note in synthesize().

  concurrency  Breeze's server takes a non-blocking lock and returns HTTP 409
               ("An inference request is already running") rather than queueing.
               Confirmed in its api.py, not inferred. A process-wide lock here
               keeps OUR OWN threads from generating 409s against each other;
               the retry loop covers anything else on the box that beats us to
               it. Without both, the existing ThreadPoolExecutor call sites
               would fail immediately rather than serialize.

  unload       there is no unload endpoint and no idle timer. unload() reports
               False rather than pretending; see its docstring, because the
               pipeline's one-model-at-a-time rule depends on the answer.

Modes, decided by what is passed (the server enforces this pairing and 400s on
a mismatch, so it is mirrored here rather than discovered at runtime):

    ref_audio + ref_text  -> voice cloning   (the pipeline's normal path)
    neither, + instruction -> voice design   (a new identity from a description)
"""
import io
import threading
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import httpx

import endpoints
import vault
import voice_paths

OUTPUT_ROOT = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output")

DEFAULT_TIMEOUT = 600.0
DEFAULT_CFG_SCALE = 2.0
DEFAULT_SEED = 42

# The server rejects a concurrent request outright (409) instead of queueing.
# Serializing our own callers here turns that from an error into a wait, which
# is what every existing call site already assumes.
_request_lock = threading.Lock()

_CONFLICT_RETRIES = 20
_CONFLICT_BACKOFF = 3.0


class BreezeTTSError(RuntimeError):
    """Mirrors tts.TTSError so callers can catch one shape for either engine."""


def _resolve(base_url: Optional[str]) -> str:
    return base_url or endpoints.base_url("breeze")


def _reference_for(voice: str) -> tuple:
    """(wav path, transcript) for a registry-style voice name.

    `voice` is voice_paths.registry_name() output --
    "<book>/<category>/<name>/<slug>" -- which is by construction also its path
    under VOICES_ROOT. The transcript lives in the "<slug>.reference.txt"
    sidecar that voice_generation writes next to every clip.

    Raises rather than falling back to design mode: silently synthesizing a
    character in some *other* voice because a sidecar was missing is exactly
    the class of failure that only shows up by ear, hours later.
    """
    wav = (voice_paths.VOICES_ROOT / f"{voice}.wav").resolve()
    root = voice_paths.VOICES_ROOT.resolve()
    if not wav.is_relative_to(root):
        raise BreezeTTSError(f"voice {voice!r} resolves outside the voices root")
    if not wav.is_file():
        raise BreezeTTSError(f"no clip for voice {voice!r} at {wav}")
    sidecar = wav.with_suffix("").with_suffix(".reference.txt")
    if not sidecar.is_file():
        sidecar = wav.parent / f"{wav.stem}.reference.txt"
    if not sidecar.is_file():
        raise BreezeTTSError(
            f"voice {voice!r} has a clip but no transcript sidecar ({sidecar.name}). "
            "Breeze conditions cloning on the reference transcript and refuses a "
            "mismatched pair, so this cannot be defaulted."
        )
    return wav, sidecar.read_text(encoding="utf-8").strip()


def _pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap raw signed 16-bit little-endian mono PCM in a WAV container.

    Breeze streams bare PCM with the rate in an X-Sample-Rate header; qwen3-tts
    hands back a finished wav. Everything downstream (audio_mastering, the
    ffmpeg concat, the duration model calibrated on 3,130 real clips) expects a
    wav, so the container is added here rather than teaching them a new format.
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _speech(client: httpx.Client, url: str, fields: dict, wav_path: Optional[Path],
            ref_text: str) -> tuple:
    """One POST /v1/audio/speech, retrying past the server's 409 busy lock."""
    for attempt in range(_CONFLICT_RETRIES):
        files = {}
        if wav_path is not None:
            files["ref_audio"] = (wav_path.name, wav_path.read_bytes(), "audio/wav")
        data = dict(fields)
        if wav_path is not None:
            data["ref_text"] = ref_text
        try:
            response = client.post(f"{url}/v1/audio/speech", data=data, files=files or None)
        except httpx.HTTPError as e:
            raise BreezeTTSError(f"Cannot reach Breeze at {url}: {e}") from e
        if response.status_code == 409:
            # Something else on the box holds the inference lock. Ours is held
            # by the caller, so this is an external collision, not self-inflicted.
            time.sleep(_CONFLICT_BACKOFF)
            continue
        if response.status_code >= 400:
            raise BreezeTTSError(
                f"Breeze returned HTTP {response.status_code}: {response.text[:300]}"
            )
        rate = int(response.headers.get("X-Sample-Rate") or 24000)
        return response.content, rate
    raise BreezeTTSError(
        f"Breeze stayed busy for {_CONFLICT_RETRIES * _CONFLICT_BACKOFF:.0f}s "
        "(HTTP 409). Its server handles one request at a time -- check nothing "
        "else is driving it."
    )


def synthesize(
    text: Union[str, List[str]],
    voice: str,
    output_path: Optional[str] = None,
    language: str = "English",
    base_url: str = None,
    **params,
) -> Dict[str, Any]:
    """Synthesize one line (or a list) in `voice`. Shape-compatible with
    tts.synthesize(): returns {"clips": [{"path": ..., "seconds": ...}, ...]}.

    `output_path` keeps qwen3-tts's meaning -- relative to the TTS output root,
    ai-tts/output/ on the host -- and produces the same files in the same
    places. It just gets written here instead of server-side. Naming matches
    too: "<output_path>.wav" for a single item, "<output_path>_000.wav",
    "_001.wav" ... for a list, which is what narration's readers expect.

    `language` is accepted and ignored: Breeze is a single bilingual EN/ZH
    checkpoint with no language parameter on its API. Kept in the signature so
    this stays swappable with tts.synthesize().

    BATCH: qwen3-tts synthesizes a whole list in one call; Breeze's API takes
    one `text` per request, so a list is a sequential loop here. That is the
    real throughput cost of this backend and the reason narration's batching
    layer (_plan_batches, BATCH_SIZE, the char-budget costing) buys nothing
    against it. Measure before assuming the per-clip speed makes up for it.

    Recognised params: seed, cfg_scale, instruction. Anything else is dropped
    rather than forwarded, since the server 422s on unknown form fields.
    """
    url = _resolve(base_url)
    texts = [text] if isinstance(text, str) else list(text)
    wav_path, ref_text = _reference_for(voice)

    fields = {
        "seed": str(int(params.get("seed", DEFAULT_SEED))),
        "cfg_scale": str(float(params.get("cfg_scale", DEFAULT_CFG_SCALE))),
    }
    instruction = params.get("instruction")
    if instruction:
        fields["instruction"] = str(instruction)

    clips = []
    with _request_lock:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            for i, one in enumerate(texts):
                pcm, rate = _speech(client, url, {**fields, "text": one}, wav_path, ref_text)
                entry = {"seconds": len(pcm) / 2.0 / rate, "sample_rate": rate}
                if output_path:
                    suffix = "" if len(texts) == 1 else f"_{i:03d}"
                    dest = OUTPUT_ROOT / f"{output_path}{suffix}.wav"
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(_pcm_to_wav(pcm, rate))
                    entry["path"] = str(dest)
                else:
                    entry["pcm"] = pcm
                clips.append(entry)
    return {"clips": clips}


def design_voice(
    description: str,
    output_path: Optional[str] = None,
    text: str = None,
    base_url: str = None,
    **params,
) -> Dict[str, Any]:
    """Create a NEW identity from a natural-language description, no reference.

    This is the mode qwen3-tts calls VoiceDesign, and the reason Breeze can
    stand in for it rather than only for cloning. The server distinguishes the
    two modes purely by whether ref_audio/ref_text are present, so this is the
    same endpoint with the reference omitted.

    `text` is what the candidate says; it only has to be long enough to judge
    the voice by. The result is NOT a persistent voice -- there is no voice id
    to call back. Save the wav and clone from it, which is exactly how the
    pipeline already treats a qwen3-tts-designed anchor.
    """
    url = _resolve(base_url)
    fields = {
        "text": text or "The quick brown fox jumps over the lazy dog.",
        "instruction": description,
        "seed": str(int(params.get("seed", DEFAULT_SEED))),
        # Design leans on instruction adherence far harder than cloning does,
        # and cfg_scale is the dial for exactly that -- upstream's own guidance
        # is to raise it here. Sweep it rather than trusting one value: CFG
        # trades adherence against naturalness past some point.
        "cfg_scale": str(float(params.get("cfg_scale", 4.0))),
    }
    with _request_lock:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            pcm, rate = _speech(client, url, fields, None, "")
    entry = {"seconds": len(pcm) / 2.0 / rate, "sample_rate": rate}
    if output_path:
        dest = OUTPUT_ROOT / f"{output_path}.wav"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_pcm_to_wav(pcm, rate))
        entry["path"] = str(dest)
    else:
        entry["pcm"] = pcm
    return {"clips": [entry]}


# -- registry shims: derived from the voices tree, not from server state ------


def list_voices(base_url: str = None) -> List[Dict[str, Any]]:
    """Every clip in the voices tree, named the way registry_name() names it.

    Reads the same directory qwen3-tts serves its own registry from, so the
    names returned here are the names that engine would return. Callers that
    build a set of "registered voices" (narration._registered_voices) keep
    working unchanged.
    """
    root = voice_paths.VOICES_ROOT
    if not root.is_dir():
        return []
    return [
        {"name": str(p.relative_to(root).with_suffix("")), "path": str(p)}
        for p in sorted(root.rglob("*.wav"))
    ]


def voice_exists(name: str, base_url: str = None) -> bool:
    return (voice_paths.VOICES_ROOT / f"{name}.wav").is_file()


def register_voice(name: str, audio_path, reference_text: str, base_url: str = None) -> Dict[str, Any]:
    """No-op. Breeze has no registry -- the reference travels with each request.

    Kept so the stage-5 call sites work against either backend. It does write
    the transcript sidecar if it is missing, because that sidecar IS this
    backend's half of a registration: without it, _reference_for() refuses.
    """
    wav = Path(audio_path)
    sidecar = wav.parent / f"{wav.stem}.reference.txt"
    if reference_text and not sidecar.is_file():
        sidecar.write_text(reference_text.strip(), encoding="utf-8")
    return {"name": name, "registered": False, "reason": "breeze passes references per request"}


def delete_voice(name: str, base_url: str = None) -> None:
    """No-op, and deliberately does NOT delete the wav.

    On qwen3-tts this unregisters a server-side entry while the caller deletes
    the file separately. Deleting the clip here would destroy the caller's own
    artifact as a side effect of an unregister.
    """
    return None


# -- lifecycle ---------------------------------------------------------------


def is_available(base_url: str = None) -> bool:
    try:
        r = httpx.get(f"{_resolve(base_url)}/health", timeout=5.0)
        return r.status_code == 200
    except httpx.HTTPError:
        return False


def loaded_model(base_url: str = None) -> Optional[str]:
    """Breeze serves exactly one checkpoint, chosen at process start. If it
    answers /health at all, that model is loaded."""
    return "breeze-tts-2" if is_available(base_url) else None


def require_model(model_type: str, base_url: str = None) -> None:
    """Breeze has no model presets to select between, so the only failure this
    can report is an unreachable server -- which is worth reporting early, for
    the same reason tts.require_model exists."""
    if not is_available(base_url):
        raise BreezeTTSError(
            f"Cannot reach Breeze at {_resolve(base_url)}. Start it with:\n"
            "  COMPOSE_PROFILES=breeze podman-compose up -d breeze-tts"
        )


def unload(base_url: str = None) -> bool:
    """Always False: Breeze exposes no unload endpoint and runs no idle timer.

    This is not a stub to be filled in later -- the capability does not exist
    server-side (confirmed against its api.py, which serves exactly one route
    plus /health). Reported honestly because the pipeline's one-model-at-a-time
    rule is built on this answer: resource_monitor.ensure_tts_not_loaded() and
    jobs._release_gpu_when_idle() both assume a backend can be asked to give
    the card back, and this one cannot.

    Until an unload route is added to the local fork, the only lifecycle
    control is the container itself:
        COMPOSE_PROFILES=breeze podman-compose down
    """
    return False

"""Client for the local Qwen3-TTS server (see /mnt/SteamSSD/ai-tts).

Deliberately the same shape as llm.py: a thin HTTP wrapper around a
containerized model server, no torch in this venv. The server owns model
loading, swapping between presets, and VRAM release; callers here just name a
voice and ask for audio.

The two-stage flow this exists for:

  1. `design_voice()` -- once per character, turn that character's
     `voice_description` from characters.json into a reference clip, saved
     server-side under its name. This is stage 5 of the pipeline.
  2. `synthesize()` -- once per script line, generate that line in a
     registered character's voice. This is stage 6.

Those are two different models (VoiceDesign and Base), and the server swaps
between them on demand -- so doing all of stage 5 before starting stage 6
costs one model swap, while interleaving them costs one per call. Batch by
stage, not by character.
"""

import base64
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import httpx

import endpoints

# Kept as a name because it reads better in docs and error text than the
# lookup does; the address itself now lives in endpoints.py so the settings
# panel and this module can't drift apart. Every `base_url` parameter below
# defaults to None rather than to this: None means "ask endpoints.py at call
# time", which is what makes a changed address take effect without a restart.
# Passing base_url= explicitly still bypasses all of it.
DEFAULT_BASE_URL = endpoints.SERVICES["tts"]["default"]


def _resolve(base_url: str = None) -> str:
    return base_url or endpoints.base_url("tts")

# Preset names from ai-tts/config.ini. Left as None in most calls -- the server
# picks the only downloaded preset of the type an endpoint needs, so these are
# here for the case where several of one type exist.
VOICE_DESIGN_MODEL = "VoiceDesign"
BASE_MODEL = "Base"
CUSTOM_VOICE_MODEL = "CustomVoice"

# Generation is slow relative to any sane HTTP default: a long line can run
# tens of seconds, and the first call after an idle period also pays the
# model load. Read timeout is generous for that reason; connect stays short so
# a server that isn't running fails immediately instead of hanging.
TIMEOUT = httpx.Timeout(connect=5.0, read=900.0, write=60.0, pool=900.0)

# `synthesize()`'s `text` param accepts a list -- batching is the real
# throughput lever here, not concurrent requests (the server holds one GPU
# lock across every generate call, confirmed directly: firing 2 requests
# concurrently took the same wall-clock time as running them sequentially).
# Measured directly against Base, single character voice, varying batch size,
# on SHORT SYNTHETIC LINES with the card otherwise idle:
#   batch=1:  0.60x realtime,  5,638 MiB peak VRAM
#   batch=2:  1.08x realtime,  5,674 MiB
#   batch=4:  2.09x realtime,  6,108 MiB
#   batch=8:  3.40x realtime,  9,214 MiB
#   batch=12: 5.21x realtime, 11,055 MiB
#   batch=16: 6.88x realtime, 13,534 MiB
#
# Both of those conditions are false in production, and taking this table as
# a sizing rule caused real OOM failures: on a real chapter's own text, a
# 12-item batch of 299-char lines costs 12,030 MiB, not 11,055, and the
# desktop plus other services are already holding ~2.2GB of the 16GB card.
# Cost tracks count * LONGEST line (batched generation pads every sequence
# to the longest), so no flat item count is right for both short and long
# text. Production sizing therefore lives in narration._plan_batches, which
# budgets on count * longest -- see BATCH_CHAR_BUDGET there, and TTS_SETUP.md
# "Batched narration OOM on a 16GB card" for the full measurements.
#
# Kept as documentation of the throughput curve (which is real, and the
# reason batching is worth doing at all), not as a number to size against.
# Deliberately not referenced anywhere: narration.py and generic_pool.py each
# carry their own limit.
RECOMMENDED_SYNTHESIZE_BATCH_SIZE = 12


class TTSError(RuntimeError):
    """A TTS request failed. Carries the server's own message where there is one."""


def _post(path: str, payload: Dict[str, Any], base_url: str = None) -> Dict[str, Any]:
    base_url = _resolve(base_url)
    try:
        response = httpx.post(f"{base_url}{path}", json=payload, timeout=TIMEOUT)
    except httpx.TimeoutException as e:
        # Distinct from the "unreachable" message below on purpose: a
        # timeout means the server accepted the connection and was still
        # working when the client gave up -- confirmed live, under VRAM
        # pressure, a /v1/voice_clone call can run long enough to blow
        # through the 900s read timeout while /health kept answering fine
        # the whole time. Callers (narration.py's OOM backoff) need to tell
        # this apart from a genuinely dead container to retry instead of
        # giving up immediately.
        raise TTSError(f"{path} timed out waiting for the TTS server at {base_url} ({e})")
    except httpx.HTTPError as e:
        raise TTSError(f"Cannot reach the TTS server at {base_url} -- is the ai-tts container up? ({e})")
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail") or response.json().get("error")
        except Exception:
            detail = response.text
        raise TTSError(f"{path} failed ({response.status_code}): {detail}")
    return response.json()


def _get(path: str, base_url: str = None) -> Dict[str, Any]:
    base_url = _resolve(base_url)
    try:
        response = httpx.get(f"{base_url}{path}", timeout=30)
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise TTSError(f"Cannot reach the TTS server at {base_url} ({e})")
    return response.json()


# -- server state ----------------------------------------------------------


def is_available(base_url: str = None) -> bool:
    """Whether the server is up, without raising -- for a preflight check."""
    try:
        _get("/health", base_url)
        return True
    except TTSError:
        return False


def list_models(base_url: str = None) -> List[Dict[str, Any]]:
    """Configured presets, each with whether it's downloaded and whether it's resident."""
    return _get("/v1/models", base_url)["data"]


def loaded_model(base_url: str = None) -> Optional[str]:
    return _get("/health", base_url)["loaded_model"]


def unload(base_url: str = None) -> bool:
    """Release the server's VRAM now.

    Call this at a stage boundary -- the pipeline's rule is one model family
    resident at a time, and the LLM stages need the card back.
    """
    result = _post("/v1/unload", {}, base_url)
    if result["unloaded"]:
        print("  [tts] model unloaded, VRAM released")
    return result["unloaded"]


def require_model(model_type: str, base_url: str = None) -> None:
    """Fail early and clearly if the model a stage needs isn't downloaded.

    Better here than several hundred lines into a run: the Base model in
    particular is a separate ~4.3GB download, and stage 6 is useless without
    it.
    """
    for preset in list_models(base_url):
        if preset["type"] == model_type and preset["downloaded"]:
            return
    raise TTSError(
        f"No {model_type} model is downloaded on the TTS server. "
        f"See /mnt/SteamSSD/ai-tts/README.md for the download command."
    )


# -- stage 5: voice sample generation --------------------------------------


def design_voice(
    name: Union[str, List[str]],
    text: Union[str, List[str]],
    instruct: Union[str, List[str]],
    language: str = "English",
    seed: Optional[int] = None,
    base_url: str = None,
    **params,
) -> Dict[str, Any]:
    """Design a character's voice from a description and register it by name.

    `instruct` is the character's `voice_description` from characters.json.
    `text` is the passage read in the sample -- it becomes the reference
    transcript, so it should be a natural line of prose 10-20 seconds long.
    Reference clips that are too short give the cloner little to work with;
    a couple of sentences is the right size.

    A seed makes the design reproducible: the same description sampled twice
    gives two different voices, so pin the seed if the sample may need
    regenerating identically later.

    `name`/`text`/`instruct` may all be given as equal-length lists to
    design+register several voices in one batched call -- but they all
    share this one `seed` (the server sets it once per request, not per
    item -- see qwen3-tts's DesignAndRegisterRequest docstring), so only
    batch items that are already meant to share a seed (e.g. one generic
    emotion pool identity's several emotion clips, all using that
    identity's one fixed seed). Never batch different characters that each
    need their own independently-tracked seed -- one call per item for
    those, same as before.

    Returns the server's flat single-item dict for a single call, or
    {"items": [{"name","path","duration"}, ...], "model", "sample_rate",
    "elapsed"} for a batch.
    """
    payload = {"name": name, "text": text, "instruct": instruct, "language": language, **params}
    if seed is not None:
        payload["seed"] = seed

    started = time.monotonic()
    result = _post("/v1/voices/design", payload, base_url)
    elapsed = time.monotonic() - started
    if "items" in result:
        for item in result["items"]:
            print(f"  [tts] designed voice {item['name']!r}: {item['duration']}s sample")
        print(f"  [tts] batch of {len(result['items'])} voice(s) in {elapsed:.1f}s")
    else:
        print(
            f"  [tts] designed voice {result['name']!r}: {result['duration']}s sample "
            f"in {elapsed:.1f}s"
        )
    return result


def generate_voice_design(
    text: Union[str, List[str]],
    instruct: str,
    language: str = "English",
    seed: Optional[int] = None,
    output_path: Optional[str] = None,
    base_url: str = None,
    **params,
) -> Dict[str, Any]:
    """One-off VoiceDesign generation (`/v1/voice_design`) -- unlike
    `design_voice`, does NOT register a reusable named voice. For narration
    content itself (many chunks, each spoken once), not identity/reference
    clips -- registering one of those per chunk would clutter the voice
    registry with hundreds of one-off entries never meant to be cloned from.
    """
    payload = {"text": text, "instruct": instruct, "language": language, **params}
    if seed is not None:
        payload["seed"] = seed
    if output_path:
        payload["output_path"] = output_path
    return _post("/v1/voice_design", payload, base_url)


def generate_voice_design_with_retry(
    text: str,
    instruct: str,
    max_retries: int = 3,
    label: str = "line",
    base_url: str = None,
    **params,
) -> Optional[Dict[str, Any]]:
    """generate_voice_design() with retries, mirroring synthesize_with_retry's contract."""
    for attempt in range(max_retries):
        try:
            return generate_voice_design(text, instruct, base_url=base_url, **params)
        except TTSError as e:
            message = str(e)
            if "not downloaded" in message or "Cannot reach" in message:
                raise
            print(f"  {label}: TTS error on attempt {attempt + 1}/{max_retries}: {message}")
    return None


def list_voices(base_url: str = None) -> List[Dict[str, Any]]:
    return _get("/v1/voices", base_url)["voices"]


def voice_exists(name: str, base_url: str = None) -> bool:
    """Whether a voice is already registered -- samples are cached, so this is
    what makes stage 5 resumable across runs."""
    return any(voice["name"] == name for voice in list_voices(base_url))


def register_voice(
    name: str,
    audio_path: Union[str, Path],
    reference_text: str,
    base_url: str = None,
) -> Dict[str, Any]:
    """Register an existing wav as a reference voice.

    For voices that came from somewhere other than this server -- a clip
    designed in ComfyUI, or a hand-picked recording for the narrator.
    `reference_text` must be that clip's exact transcript; cloning conditions
    on it, so an approximate transcript degrades the result.
    """
    audio_b64 = base64.b64encode(Path(audio_path).read_bytes()).decode("ascii")
    return _post(
        "/v1/voices",
        {"name": name, "audio_b64": audio_b64, "reference_text": reference_text},
        base_url,
    )


def delete_voice(name: str, base_url: str = None) -> None:
    """Unregister a voice. Idempotent: a 404 means the registration is
    already gone, which is the requested end state, not a failure.

    That case is the normal one, not a rarity. Every caller deletes the
    voice's wav from disk before unregistering, and the server resolves its
    registry from that same (bind-mounted) voices directory -- so removing
    the file already drops the registration and the explicit DELETE that
    follows arrives too late. Found live: discard-unused-voices aborted on
    its FIRST character, having deleted one file, because a 404 that meant
    "nothing left to do" was raised as an error and killed the whole batch.
    """
    base_url = _resolve(base_url)
    try:
        response = httpx.delete(f"{base_url}/v1/voices/{name}", timeout=30)
        if response.status_code == 404:
            return
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise TTSError(f"Failed to delete voice {name!r}: {e}")


def custom_voice(
    text: Union[str, List[str]],
    speaker: str,
    instruct: Optional[str] = None,
    language: str = "English",
    output_path: Optional[str] = None,
    base_url: str = None,
    **params,
) -> Dict[str, Any]:
    """Generate speech from one of the CustomVoice model's pretrained speaker
    tokens (`/v1/custom_voice`), with an optional `instruct` for delivery.

    Distinct from `design_voice`/`synthesize`: `speaker` must be one of the
    model's trained voices (see ai-tts/models/*-CustomVoice/README.md for the
    list -- only 2 are native English: "Ryan", "Aiden"), not an arbitrary
    registered clone. In exchange for that fixed roster, this is the model
    variant Qwen's own docs describe as trained for "adaptive control of
    tone, speaking rate, and emotional expression based on instructions" --
    unlike voice_clone's `instruct`, which the model accepts without error
    but (confirmed by ear, real book content, varied instructs) doesn't
    audibly act on.
    """
    payload = {"text": text, "speaker": speaker, "language": language, **params}
    if instruct is not None:
        payload["instruct"] = instruct
    if output_path:
        payload["output_path"] = output_path

    return _post("/v1/custom_voice", payload, base_url)


# -- stage 6: line synthesis -----------------------------------------------


def synthesize(
    text: Union[str, List[str]],
    voice: str,
    output_path: Optional[str] = None,
    language: str = "English",
    base_url: str = None,
    **params,
) -> Dict[str, Any]:
    """Synthesize one line (or a batch) in a registered character's voice.

    Pass `output_path` (relative to the server's /output, which is
    ai-tts/output/ on the host) for bulk work: the server writes the wav and
    returns its path, skipping the base64 round trip entirely. Without it the
    audio comes back as base64 in `clips[i]["audio_b64"]`.

    The clone prompt for `voice` is built on its first use and cached
    server-side for every later call, so the per-line cost is generation only.
    Synthesizing all of one character's lines together avoids nothing extra --
    the cache persists across calls -- but does keep the logs readable.
    """
    payload = {"text": text, "voice": voice, "language": language, **params}
    if output_path:
        payload["output_path"] = output_path

    result = _post("/v1/voice_clone", payload, base_url)
    return result


def synthesize_with_retry(
    text: Union[str, List[str]],
    voice: str,
    output_path: Optional[str] = None,
    max_retries: int = 3,
    label: str = "line",
    base_url: str = None,
    **params,
) -> Optional[Dict[str, Any]]:
    """synthesize() with retries, mirroring llm.chat_with_retry's contract.

    `text` may be a list -- /v1/voice_clone natively accepts a batch of texts
    against one `voice` in a single call (see qwen3-tts's VoiceCloneRequest),
    and synthesize() already passes it through unchanged. A batch retries as
    a whole: there's no way to tell which specific item in a failed batch
    call was the problem, so a failure re-submits every item in the batch
    together, not just one. Same all-or-nothing granularity a caller gets
    from any other single API call.

    Returns None rather than raising once every attempt has failed, so one bad
    line (or batch) degrades to a gap instead of aborting a book-length run --
    the same tradeoff Phase A extraction settled on. A missing model or an
    unreachable server is raised immediately instead, since retrying those
    just burns attempts on something that will fail identically every time.
    """
    for attempt in range(max_retries):
        try:
            return synthesize(text, voice, output_path=output_path, base_url=base_url, **params)
        except TTSError as e:
            message = str(e)
            if "not downloaded" in message or "Cannot reach" in message or "not registered" in message:
                raise
            print(f"  {label}: TTS error on attempt {attempt + 1}/{max_retries}: {message}")
    return None


def custom_voice_with_retry(
    text: str,
    speaker: str,
    output_path: Optional[str] = None,
    max_retries: int = 3,
    label: str = "line",
    base_url: str = None,
    **params,
) -> Optional[Dict[str, Any]]:
    """custom_voice() with retries, mirroring synthesize_with_retry's contract."""
    for attempt in range(max_retries):
        try:
            return custom_voice(text, speaker, output_path=output_path, base_url=base_url, **params)
        except TTSError as e:
            message = str(e)
            if "not downloaded" in message or "Cannot reach" in message:
                raise
            print(f"  {label}: TTS error on attempt {attempt + 1}/{max_retries}: {message}")
    return None


def save_clip(result: Dict[str, Any], path: Union[str, Path], index: int = 0) -> Path:
    """Write a base64 clip from a synthesize() result to disk.

    Only needed when `output_path` wasn't used -- with it, the server has
    already written the file and `clips[i]["path"]` is where it landed.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(result["clips"][index]["audio_b64"]))
    return path

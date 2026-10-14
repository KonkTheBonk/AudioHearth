"""Client for the local Breeze TTS 2 servers (ai-tts/breeze-tts/server).

Same shape as tts.py: a thin JSON wrapper, no torch in this venv. The server
does the work tts.py's server does -- it resolves voices by registry name from
its /voices mount (the clip plus its `.reference.txt` transcript sidecar) and
writes clips under its /output mount -- so this module only names things.

One server per GPU, each a compose service mounting the project's Breeze tree
(ai-tts/breeze-voices, ai-tts/breeze-output):

    breeze-tts      RTX 4070 Ti SUPER   :7860
    breeze-tts-amd  Radeon AI PRO R9700 :7861

endpoints.json's `breeze` list holds the ones the project's setup switched on
(audio_setup). Unlike Qwen there is no primary: every Breeze server designs,
clones and directs, so any one of them may be the only one up.

Three modes, decided by what a request carries:

    voice + no instruction   plain clone        cfg fixed at 1.0 (no negative prompt)
    voice + instruction      directed clone     cfg from the request, default 4, never below CFG_MIN
    no voice + instruction   design             cfg from the request, default 4, never below CFG_MIN

There is no registry call. A voice exists for Breeze when its wav and
`.reference.txt` sit in the Breeze voices tree -- writing them IS registering.
The /voices mount is read-only for the server, so a designed clip comes back
under /output and the app moves it into the voices tree (voice_generation).
"""
import time
from typing import Any, Dict, List, Optional

import httpx

import endpoints
import workers
import tts

# Design and the first call after an idle unload pay a model load (~20 s); a
# batch of long narration lines runs minutes. Connect stays short so a server
# that is down fails at once.
TIMEOUT = httpx.Timeout(connect=5.0, read=900.0, write=60.0, pool=900.0)

# Upstream's README value for design and direction; also the server's default.
DESIGN_CFG_DEFAULT = 4.0
# The floor for every cfg this app sends (the user's rule, 2026-10-09): near 1
# the guidance is gone and the delivery goes flat -- what an undirected plain
# clone sounds like. Applied where each payload is built, so a value stored
# before the rule (a project's 1.5, a voice's design cfg) is raised too.
CFG_MIN = 2.0


def cfg(value: float) -> float:
    """`value` raised to CFG_MIN."""
    return max(CFG_MIN, float(value))


class BreezeTTSError(tts.TTSError):
    """A Breeze request failed. A tts.TTSError, so the out-of-memory restart
    helpers (tts.is_restarting / tts.wait_for_restart) and every caller that
    already catches TTSError handle it unchanged."""


def servers() -> List[str]:
    """Every enabled Breeze server, in endpoints.json order."""
    return endpoints.enabled_base_urls("breeze")


def _resolve(base_url: str = None) -> str:
    if base_url:
        return base_url.rstrip("/")
    urls = servers()
    if not urls:
        raise BreezeTTSError("No Breeze TTS server is switched on -- open TTS Setup on the Voice step "
                             "and turn on at least one card.")
    return urls[0]


def _post(path: str, payload: Dict[str, Any], base_url: str = None) -> Dict[str, Any]:
    base_url = _resolve(base_url)
    payload = tts.with_project(payload)
    try:
        workers.prepare("breeze", base_url, path, payload)     # a worker gets the files it will read
    except workers.WorkerError as e:
        raise BreezeTTSError(str(e))
    try:
        response = httpx.post(f"{base_url}{path}", json=payload, timeout=TIMEOUT, headers=workers.headers(base_url))
    except httpx.TimeoutException as e:
        raise BreezeTTSError(f"{path} timed out waiting for the Breeze server at {base_url} ({e})")
    except httpx.HTTPError as e:
        raise BreezeTTSError(f"Cannot reach the Breeze server at {base_url} -- is its container up? ({e})")
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except Exception:
            detail = response.text
        raise BreezeTTSError(f"{path} failed ({response.status_code}): {detail}")
    try:
        return workers.finish("breeze", base_url, response.json())   # and its clips come back
    except workers.WorkerError as e:
        raise BreezeTTSError(str(e))


def _get(path: str, base_url: str = None, params: Dict[str, str] = None, timeout: float = 30) -> Dict[str, Any]:
    base_url = _resolve(base_url)
    try:
        response = httpx.get(f"{base_url}{path}", params=params or None, timeout=timeout, headers=workers.headers(base_url))
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise BreezeTTSError(f"Cannot reach the Breeze server at {base_url} ({e})")
    return response.json()


# -- server state ------------------------------------------------------------


def health(base_url: str = None, timeout: float = 30) -> Dict[str, Any]:
    return _get("/health", base_url, timeout=timeout)


def is_available(base_url: str = None) -> bool:
    try:
        health(base_url)
        return True
    except BreezeTTSError:
        return False


def available_servers() -> List[str]:
    """The enabled servers answering right now."""
    return [url for url in servers() if is_available(url)]


def loaded_model(base_url: str = None, timeout: float = 30) -> Optional[str]:
    """"breeze-tts-2" while the model is resident, else None -- the same
    question tts.loaded_model answers for Qwen."""
    return "breeze-tts-2" if health(base_url, timeout=timeout).get("loaded") else None


def unload(base_url: str = None) -> bool:
    return bool(_post("/v1/unload", {}, base_url).get("unloaded"))


def unload_all() -> list:
    """unload() on every enabled Breeze server, best-effort per server.
    Returns the servers that could not be asked."""
    failed = []
    for url in servers():
        try:
            unload(url)
        except BreezeTTSError:
            failed.append(url)
    return failed


def wait_for_restart(base_url: str, timeout: float = 180.0) -> bool:
    """tts.wait_for_restart against a Breeze server: same /health `started`
    contract (ai-tts breeze-tts/server/app.py)."""
    return tts.wait_for_restart(base_url=base_url, timeout=timeout)


# -- voices ------------------------------------------------------------------


def list_voices(base_url: str = None) -> List[Dict[str, Any]]:
    """Every clip under the server's /voices, by registry name, with whether
    its transcript sidecar exists (without one the server refuses to clone)."""
    return _get("/v1/voices", base_url, tts._project_params())["voices"]


def design(description: str, text: str, output_path: str, seed: int, cfg_scale: float = None,
           base_url: str = None) -> Dict[str, Any]:
    """A NEW identity from a description: `text` read in a voice that fits
    `description`. Written to `<output_path>.wav` under the server's /output;
    returns that clip's entry ({"path", "seconds", ...}). Same seed, same
    description, same card = the same voice; the R9700 and the 4070 give
    different audio for one seed (different numerics)."""
    started = time.monotonic()
    payload = {"description": description, "text": text, "output_path": output_path, "seed": int(seed)}
    if cfg_scale is not None:
        payload["cfg_scale"] = cfg(cfg_scale)
    clip = _post("/v1/voice_design", payload, base_url)["clips"][0]
    print(f"  [breeze] designed {output_path!r}: {clip.get('seconds')}s in {time.monotonic() - started:.1f}s")
    return clip


def clone(text: str, voice: str, output_path: str = None, instruction: str = None, seed: int = 42,
          cfg_scale: float = None, base_url: str = None) -> Dict[str, Any]:
    """One line in `voice` (a registry name under /voices), directed by
    `instruction` when given. Returns the server's {"clips": [...]}."""
    payload = {"text": text, "voice": voice, "seed": int(seed)}
    if output_path:
        payload["output_path"] = output_path
    if instruction:
        payload["instruction"] = instruction
        if cfg_scale is not None:
            payload["cfg_scale"] = cfg(cfg_scale)
    return _post("/v1/voice_clone", payload, base_url)


def synthesize_items(items: List[Dict[str, Any]], base_url: str = None) -> Dict[str, Any]:
    """Narration's batch: each item {text, voice?, instruction?, seed,
    cfg_scale?, max_seconds?, output_path}. Results in request order."""
    return _post("/v1/synthesize_items", {"items": items}, base_url)


def similarity(names: List[str], base_url: str = None) -> List[Dict[str, Any]]:
    """Pairwise CAMPPlus speaker similarity -- seed_vc.pairwise_similarity's
    contract and scores (validated within 0.0005), so its thresholds carry
    over. `names` are clips under /voices or /output, with or without .wav."""
    return _post("/v1/similarity", {"names": list(names)}, base_url)["pairs"]

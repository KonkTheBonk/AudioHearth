"""Client for the local seed-vc server (see seed_VC.md) -- voice identity
transfer. Same shape as tts.py: a thin HTTP wrapper, server owns model
loading/VRAM.

The mental model (seed_VC.md section 6):

    source  ->  content, timing, pitch contour, energy   (the acting)
    target  ->  timbre                                    (who it sounds like)

`convert()` bakes in the v2 settings validated in seed_VC.md section 9:
version="v2", diffusion_steps=100 (not the server's own default of 25 --
100 is v2's measured working value, more steps costs expression for no
identity gain), similarity_cfg_rate/intelligibility_cfg_rate=0.7,
convert_style=False (must stay False -- engages the AR path, which
overwrites the source's emotion with the neutral target's, measured
directly: F0 spread 3.38 -> 2.89 semitones). These are all overridable via
**params for a one-off experiment, but the defaults here are "going
forward we use v2 [at these settings]", not a blank v1 pass-through.

Runs behind a compose profile (`COMPOSE_PROFILES=vc`), unlike qwen3-tts --
see seed_VC.md section 5. Start it before calling convert() (seed-vc Setup,
or `COMPOSE_PROFILES=vc podman-compose up -d seed-vc` in the stack folder).
"""
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import httpx

import endpoints
import workers
import tts

# See tts.py's note on the same pair: the address lives in endpoints.py, and
# every base_url parameter below defaults to None ("resolve at call time")
# rather than to this constant.
DEFAULT_BASE_URL = endpoints.SERVICES["seed_vc"]["default"]


def _resolve(base_url: str = None) -> str:
    return base_url or endpoints.base_url("seed_vc")

# Read timeout generous for the same reason as tts.py's: a batch conversion
# of 15 clips at 100 diffusion steps can run minutes, and the first call
# after an idle period also pays the model load.
TIMEOUT = httpx.Timeout(connect=5.0, read=2400.0, write=60.0, pool=2400.0)

# Validated in seed_VC.md section 9 -- see module docstring.
V2_DEFAULTS = {
    "version": "v2",
    "diffusion_steps": 100,
    "similarity_cfg_rate": 0.7,
    "intelligibility_cfg_rate": 0.7,
    "convert_style": False,
}


class SeedVCError(RuntimeError):
    """A seed-vc request failed. Carries the server's own message where there is one."""


def _post(path: str, payload: Dict[str, Any], base_url: str = None) -> Dict[str, Any]:
    base_url = _resolve(base_url)
    payload = tts.with_project(payload)
    try:
        workers.prepare("seed_vc", base_url, path, payload)     # a worker gets the files it will read
    except workers.WorkerError as e:
        raise SeedVCError(str(e))
    try:
        response = httpx.post(f"{base_url}{path}", json=payload, timeout=TIMEOUT, headers=workers.headers(base_url))
    except httpx.HTTPError as e:
        raise SeedVCError(f"Cannot reach the seed-vc server at {base_url} -- is it up? ({e})")
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail") or response.json().get("error")
        except Exception:
            detail = response.text
        raise SeedVCError(f"{path} failed ({response.status_code}): {detail}")
    try:
        return workers.finish("seed_vc", base_url, response.json())   # and its clips come back
    except workers.WorkerError as e:
        raise SeedVCError(str(e))


def is_available(base_url: str = None, timeout: float = 10) -> bool:
    try:
        httpx.get(f"{_resolve(base_url)}/health", timeout=timeout, headers=workers.headers(_resolve(base_url))).raise_for_status()
        return True
    except httpx.HTTPError:
        return False


def health(base_url: str = None) -> Dict[str, Any]:
    """The server's own status, including `f0_enabled`.

    That field is why this exists rather than just is_available(): the
    F0-conditioned model is only loaded when the container runs with
    SEEDVC_ENABLE_F0=1, and `f0_condition`/`auto_f0_adjust`/`pitch_shift`
    are rejected without it. A caller offering those as options needs to
    know which mode the server is actually in, not assume.

    Older builds don't report the field at all -- callers should treat a
    missing key as "unknown", not as False.
    """
    response = httpx.get(f"{_resolve(base_url)}/health", timeout=10, headers=workers.headers(_resolve(base_url)))
    response.raise_for_status()
    return response.json()


def convert_batch(
    sources: List[str],
    target: str,
    output_path: str,
    base_url: str = None,
    **params,
) -> List[str]:
    """Convert several source performances onto one target identity in one
    call. `sources` order is preserved in the output filenames -- the server
    suffixes `output_path` with `_0000`, `_0001`... in list order (see
    seed_VC.md section 6), so pass a sorted/deterministic list and zip the
    same list back against the returned paths to know which clip is which.

    Paths (sources, target, output_path) are server-side, relative to
    /voices (falling back to /output) for inputs, /output for output_path --
    see seed_VC.md's caution about glob() and `[emotion]`-bracketed
    filenames being misparsed as character classes; callers should use
    os.listdir()-style filtering, not glob, to build `sources`.
    """
    payload = {**V2_DEFAULTS, **params, "source": sources, "target": target, "output_path": output_path}
    started = time.monotonic()
    result = _post("/v1/convert", payload, base_url)
    print(f"  [seed-vc] converted {len(sources)} clip(s) onto {target!r} in {time.monotonic() - started:.1f}s")
    return [clip_rel(clip) for clip in result["clips"]]


def clip_rel(clip: Dict[str, Any]) -> str:
    """Where a converted clip landed, relative to the server's output folder --
    the app joins it onto its own view of that folder. A server older than
    the `rel` field reports a /output path."""
    return clip.get("rel") or Path(clip["path"]).relative_to("/output").as_posix()


def pairwise_similarity(names: List[str], base_url: str = None) -> List[Dict[str, Any]]:
    """Pairwise CAMPPlus speaker-embedding cosine similarity across voice
    clips already sitting under seed-vc's /voices mount (the same directory
    tts.design_voice() writes into). Raw scores, unfiltered -- see
    voice_generation.check_cast_similarity for threshold flagging.

    Needs the seed-vc container up (COMPOSE_PROFILES=vc, see module
    docstring) -- raises SeedVCError with a clear message if it isn't.
    """
    result = _post("/v1/similarity", {"names": names}, base_url)
    return result["pairs"]


def unload(base_url: str = None) -> bool:
    """Release the server's VRAM now.

    seed-vc has its own idle-unload watchdog (SEEDVC_IDLE_UNLOAD_SECONDS,
    600s by default -- see seed_VC.md section 5), but that's a fallback for
    a genuinely idle service, not something to lean on between pipeline
    stages: v2's model plus HuBERT holds ~8GB resident, and the very next
    stage in practice is TTS Base-model synthesis (up to ~11GB at batch,
    see tts.py) -- stacked without an explicit unload, the two together can
    exceed a 16GB card. Call this at the end of any script that used
    seed-vc, mirroring tts.unload()'s role at the start of the same scripts.
    """
    result = _post("/v1/unload", {}, base_url)
    unloaded = bool(result.get("unloaded_v1") or result.get("unloaded_v2"))
    if unloaded:
        print(f"  [seed-vc] model unloaded, VRAM released (v1={result.get('unloaded_v1')}, v2={result.get('unloaded_v2')})")
    return unloaded


def unload_all() -> list:
    """unload() on every enabled seed-vc server, best-effort per server.
    Returns the servers that could not be asked."""
    failed = []
    for url in endpoints.enabled_base_urls("seed_vc"):
        try:
            unload(url)
        except Exception:
            failed.append(url)
    return failed


def convert_one(
    source: str,
    target: str,
    output_path: Optional[str] = None,
    base_url: str = None,
    **params,
) -> Dict[str, Any]:
    """Convert a single source clip onto one target identity."""
    payload = {**V2_DEFAULTS, **params, "source": source, "target": target}
    if output_path:
        payload["output_path"] = output_path
    return _post("/v1/convert", payload, base_url)

import time

import pynvml

import llm
import tts



def query_vram(device_index: int = 0) -> dict:
    """Live VRAM snapshot for one GPU: {'total', 'used', 'free'} in bytes.

    Queried fresh each call rather than cached, since other apps' usage
    changes over time -- confirmed on real hardware during testing: browser
    and IDE GPU processes were holding ~1.6GB alongside the local model
    server's ~8.4GB, none of it ours to plan around statically.
    """
    pynvml.nvmlInit()
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(device_index)
        info = pynvml.nvmlDeviceGetMemoryInfo(handle)
        return {"total": info.total, "used": info.used, "free": info.free}
    finally:
        pynvml.nvmlShutdown()


def ensure_tts_not_loaded() -> None:
    """Raise if the ai-tts server currently has a model resident.

    Call this once at the start of any LLM-driving pipeline stage --
    ai-stack's LLM and ai-tts's TTS model can't both be resident at once on
    a 16GB card (see TTS_SETUP.md's "Operational notes"; ~13GB LLM + ~4.5GB
    TTS has no real margin left even unbatched).

    Asks the TTS server directly (tts.loaded_model()) rather than doing a
    raw VRAM-threshold check -- a raw check can't tell "TTS resident"
    apart from "LLM resident", which matters here specifically (this
    function only cares about the TTS side). If the server isn't even
    reachable, there's obviously nothing of its to conflict with.
    """
    if not tts.is_available():
        return
    loaded = tts.loaded_model()
    if loaded:
        raise RuntimeError(
            f"ai-tts server has {loaded!r} resident -- call tts.unload() "
            "before starting this LLM stage."
        )


def ensure_llm_not_loaded() -> None:
    """Raise if the LLM router currently has a model resident.

    Call this once at the start of any TTS-driving pipeline stage, for the
    same 16GB-card reason as ensure_tts_not_loaded(). Checks both of
    ai-stack's configured presets (--models-max 1 means only one can ever
    be resident at a time, but either could be the one currently loaded).

    Unlike the TTS side, there's no client-exposed unload for the LLM
    router -- only its own --sleep-idle-seconds timer releases it -- so a
    caller hitting this just has to wait it out or stop the router
    manually. If the router isn't reachable, is_model_loaded() already
    returns False for both, so this is a no-op rather than a false alarm.
    """
    for model in (llm.DEFAULT_MODEL, llm.BIG_CONTEXT_MODEL):
        if llm.is_model_loaded(model):
            raise RuntimeError(
                f"LLM router has {model!r} resident -- wait for its idle timer "
                "or stop it manually before starting this TTS stage."
            )


def wait_until_llm_unloaded(timeout: float = 60.0, poll_interval: float = 2.0) -> None:
    """Block until the LLM router's idle timer has released its model.

    For a single script that needs both stacks in sequence (classify with
    the LLM, then synthesize with TTS) -- there's no client-exposed unload
    for the LLM router (see ensure_llm_not_loaded), so the only way to move
    on to the TTS phase is to wait out its --sleep-idle-seconds timer
    (tuned to 15s in ai-stack's docker-compose.yaml). Raises TimeoutError if
    it doesn't clear in time, rather than silently proceeding into a VRAM
    conflict.
    """
    deadline = time.monotonic() + timeout
    while any(llm.is_model_loaded(model) for model in (llm.DEFAULT_MODEL, llm.BIG_CONTEXT_MODEL)):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"LLM router still resident after {timeout}s -- didn't release in time")
        time.sleep(poll_interval)

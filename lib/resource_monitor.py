import time
from pathlib import Path

import pynvml

import breeze_tts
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
    if tts.is_available():
        loaded = tts.loaded_model()
        if loaded:
            raise RuntimeError(
                f"ai-tts server has {loaded!r} resident -- call tts.unload() "
                "before starting this LLM stage."
            )
    # A Breeze project's servers, same rule. Asked only when up: in a Qwen
    # project they are stopped.
    for url in breeze_tts.servers():
        try:
            loaded = breeze_tts.loaded_model(url)
        except breeze_tts.BreezeTTSError:
            continue
        if loaded:
            raise RuntimeError(
                f"The Breeze TTS server at {url} has its model resident -- call breeze_tts.unload() "
                "before starting this LLM stage."
            )


def ensure_llm_not_loaded() -> None:
    """Raise if any LLM is resident on any backend behind the router.

    Checks every model, not just this project's presets: on the pooled
    R9700 + 4070 stack every preset spans both cards, so an OpenCode session's
    27B (~10.7 GB on the 4070 by design) blocks TTS just as surely as the
    pipeline's own Gemma (~4.5 GB) does.
    """
    resident = llm.loaded_models()
    if resident:
        raise RuntimeError(
            f"LLM resident: {', '.join(resident)} -- call wait_until_llm_unloaded() "
            "before starting this TTS stage."
        )


def wait_until_llm_unloaded(timeout: float = 900.0, poll_interval: float = 2.0,
                            progress_callback=None) -> None:
    """Hand the GPUs from the LLM to TTS: unload every resident model, then
    return once none is.

    Called at the start of every TTS-driving stage. It used to only WAIT, for
    60 s, on the premise that the router had no client-side unload and slept
    idle models after 15 s. Neither holds on the current ai-stack: models sleep
    after 7200 s, so a voice job started within two hours of any LLM stage
    timed out here, and model-router exposes POST /models/unload -- the handoff
    its own compose file tells this pipeline to perform.

    Two rules, both from model-router's design:
      * Never cut an answer off. Wait for in-flight LLM answers to drain first
        (/router/status), bounded by `timeout`. An answer still running at the
        deadline raises rather than being killed.
      * Unload everything resident, whoever loaded it, on every backend: the
        pipeline's llm-4070 worker holds ~12 GB on the 4070 itself, and the
        router's models span it too (x5 pooled ~4.5 GB, the 27B ~10.7 GB).
        Unloading the R9700-only worker as well costs a few seconds' reload and
        keeps this rule simple; placement-aware would let LLM and TTS overlap.

    Not a lock: a client can load a model again after this returns. The
    router knows nothing about TTS, so closing that needs TTS as a router lane.

    Raises TimeoutError rather than proceeding into a VRAM conflict.
    """
    def report(message):
        if progress_callback:
            progress_callback({"message": message})
        else:
            print(f"  {message}")

    deadline = time.monotonic() + timeout
    resident = llm.loaded_models()
    if not resident:
        return

    announced = False
    while (busy := llm.router_inflight()):
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"{busy} LLM answer(s) still running after {timeout:.0f}s -- not cutting them off. "
                f"Resident: {', '.join(resident)}. Retry once they finish."
            )
        if not announced:
            report(f"Waiting for {busy} in-flight LLM answer(s) to finish before taking the GPUs...")
            announced = True
        time.sleep(poll_interval)

    report(f"Unloading {', '.join(resident)} to free the GPUs for TTS...")
    for model in resident:
        llm.unload(model)

    while (resident := llm.loaded_models()):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"LLM still resident after {timeout:.0f}s: {', '.join(resident)}")
        time.sleep(poll_interval)


def _amd_gpus() -> list:
    """AMD cards from sysfs -- amdgpu exposes VRAM counters there, so this
    needs no ROCm tooling on the host (there is none: no rocm-smi/amd-smi)."""
    gpus = []
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        device = card / "device"
        if "-" in card.name or not (device / "mem_info_vram_total").is_file():
            continue
        try:
            if (device / "vendor").read_text().strip() != "0x1002":
                continue
            total = int((device / "mem_info_vram_total").read_text())
            used = int((device / "mem_info_vram_used").read_text())
        except (OSError, ValueError):
            continue
        gpus.append({"name": "AMD GPU", "vendor": "amd", "pci": device.resolve().name,
                     "total": total, "used": used, "free": total - used})
    return gpus


def query_gpus() -> list:
    """Every GPU's VRAM, NVIDIA via NVML and AMD via sysfs, in bytes.

    query_vram() alone reports NVML device 0 -- the 4070, which is the card
    TTS uses but only one of the two the pooled LLM spans. Either source
    failing drops its cards, not the whole answer.
    """
    gpus = []
    try:
        pynvml.nvmlInit()
        try:
            for i in range(pynvml.nvmlDeviceGetCount()):
                handle = pynvml.nvmlDeviceGetHandleByIndex(i)
                info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                name = pynvml.nvmlDeviceGetName(handle)
                gpus.append({"name": name.decode() if isinstance(name, bytes) else name,
                             "vendor": "nvidia", "pci": pynvml.nvmlDeviceGetPciInfo(handle).busId,
                             "total": info.total, "used": info.used, "free": info.free})
        finally:
            pynvml.nvmlShutdown()
    except pynvml.NVMLError:
        pass
    return gpus + _amd_gpus()

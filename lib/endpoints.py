"""Where the three model servers live -- one resolution point for every
caller in the project.

Why this module exists at all: `tts.py` and `seed_vc.py` already accepted a
`base_url` on every public function, and `llm.py` didn't accept one anywhere
(the address was baked into `chat()`). Neither shape was usable from a UI.
Threading an address down from a settings panel through ~30 call sites would
have meant touching every stage of the pipeline; instead the three client
modules ask *here* at call time, and the settings panel only writes this
module's file. A call site that wants a specific server can still pass
`base_url=` explicitly and this is bypassed entirely -- that's still how the
benchmark scripts point at a scratch server.

Resolution order, highest first:

  1. an explicit `base_url=` argument at the call site
  2. the service's environment variable (AUDIOBOOK_LLM_URL etc.) -- for a
     containerized/deployed run where the address is part of the deployment,
     not a user preference. Reported as `locked_by_env` so the UI can show
     the field as read-only instead of silently ignoring an edit.
  3. this module's config file
  4. the built-in default (localhost, the ports this project has always used)

The stored shape is a LIST of backends per service. For the LLM every enabled
backend is used: llm.py pools backends that serve the same model id and hands
each call to the one with the fewest calls in flight (since 2026-10-01: one
Gemma per GPU, llm-4070 + llm-r9700). TTS narration uses every enabled entry too (narration.tts_pool): the
first is the PRIMARY -- it alone registers and designs voices -- and the rest
take narration batches alongside it. Everything else on TTS, and seed-vc, uses
the first enabled entry only. This module only stores and validates the list;
the scheduling lives in llm.py and narration.py.
"""
import json
import os
from pathlib import Path
from urllib.parse import urlparse

import app_paths

CONFIG_PATH = Path(os.environ.get(
    "AUDIOBOOK_ENDPOINTS",
    app_paths.state("endpoints.json"),
))

# label/help are here rather than in the frontend so the CLI and the web UI
# describe the same thing, and so adding a fourth service is a one-line change.
SERVICES = {
    "llm": {
        "label": "LLM",
        # The first LLM worker's port (servers/docker-compose.yaml). It was
        # :8080, another stack's model router, which a machine without that
        # stack does not have.
        "default": "http://127.0.0.1:8092/v1",
        "env": "AUDIOBOOK_LLM_URL",
        "help": "OpenAI-compatible chat completions -- llama.cpp's server, ollama, "
                "vLLM, or anything else that serves /v1/chat/completions. Include the /v1.",
        "probe": "/models",
    },
    "tts": {
        "label": "TTS",
        "default": "http://localhost:8090",
        "env": "AUDIOBOOK_TTS_URL",
        "help": "The Qwen3-TTS server (servers/qwen3-tts). Not OpenAI-compatible -- "
                "this is that specific service's own API.",
        "probe": "/health",
    },
    "seed_vc": {
        "label": "seed-vc",
        "default": "http://localhost:8091",
        "env": "AUDIOBOOK_SEED_VC_URL",
        "help": "The seed-vc voice-conversion server. Runs behind the `vc` compose "
                "profile, so it is often deliberately down.",
        "probe": "/health",
    },
    "breeze": {
        "label": "Breeze TTS 2",
        "default": "http://localhost:7860",
        "env": "AUDIOBOOK_BREEZE_URL",
        "help": "Breeze TTS 2 (lib/breeze_tts.py): voice design, cloning and per-line "
                "direction in one model -- the audio backend of a project switched to "
                "Breeze. One server per card (breeze-tts :7860 on the 4070, "
                "breeze-tts-amd :7861 on the R9700); TTS Setup on the Voice step "
                "decides which are on.",
        "probe": "/health",
    },
}


class EndpointError(ValueError):
    """A rejected address. Message is written to be shown to a user as-is."""


def _normalize(url: str) -> str:
    """Validate and canonicalize one address, or raise EndpointError.

    Deliberately strict about scheme and host and deliberately relaxed about
    everything else: the whole point of this setting is pointing at whatever
    machine on the LAN happens to be serving, so no allowlist of hosts is
    possible here. The strictness that does matter is rejecting a value that
    would fail confusingly *later* -- a bare "localhost:8080" parses with an
    empty scheme and would be requested as a relative path.
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        raise EndpointError("Address is empty.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise EndpointError(
            f"{url!r} needs to start with http:// or https:// "
            "(a bare host:port isn't a URL)."
        )
    if not parsed.hostname:
        raise EndpointError(f"{url!r} has no host.")
    if parsed.query or parsed.fragment:
        raise EndpointError(f"{url!r} should be a base address -- no query string or #fragment.")
    return url


def _blank() -> dict:
    return {name: {"backends": []} for name in SERVICES}


def load() -> dict:
    """The stored file, merged onto the empty shape. Never writes -- a project
    that has never opened the settings panel has no endpoints.json at all, and
    reading one must not create it."""
    data = _blank()
    if CONFIG_PATH.is_file():
        try:
            stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return data
        for name in SERVICES:
            entry = stored.get(name)
            if isinstance(entry, dict) and isinstance(entry.get("backends"), list):
                data[name]["backends"] = [b for b in entry["backends"] if isinstance(b, dict) and b.get("base_url")]
    return data


def save(data: dict) -> None:
    import fileio
    fileio.atomic_write_text(CONFIG_PATH, json.dumps(data, indent=2))


def env_override(service: str) -> str:
    return (os.environ.get(SERVICES[service]["env"]) or "").strip().rstrip("/") or None


def base_url(service: str) -> str:
    """The address `service` should be called on right now. Resolution order
    is in the module docstring. Never raises -- a malformed stored value falls
    back to the default rather than breaking every call in the pipeline."""
    if service not in SERVICES:
        raise KeyError(f"Unknown service {service!r} -- expected one of {sorted(SERVICES)}")
    override = env_override(service)
    if override:
        return override
    for backend in load()[service]["backends"]:
        if backend.get("enabled", True):
            try:
                return _normalize(backend["base_url"])
            except EndpointError:
                continue
    return SERVICES[service]["default"]


def backends(service: str) -> list:
    """Every configured backend for a service, in order, enabled or not."""
    return load()[service]["backends"]


def enabled_base_urls(service: str) -> list:
    """Every address `service` may be called on, in order, deduplicated.

    The environment override pins ONE address and wins outright, as for
    base_url(). Malformed stored entries are skipped, never fatal; with
    nothing usable this is [the built-in default].
    """
    override = env_override(service)
    if override:
        return [override]
    urls = []
    for backend in load()[service]["backends"]:
        if not backend.get("enabled", True):
            continue
        try:
            url = _normalize(backend["base_url"])
        except EndpointError:
            continue
        if url not in urls:
            urls.append(url)
    return urls or [SERVICES[service]["default"]]


def none_enabled(service: str) -> bool:
    """True when this install's endpoints.json LISTS the service and enables
    none of it, with no environment override: a computer whose cards cannot
    hold the LLM (setup writes an empty list, #25), or every LLM card turned
    off. enabled_base_urls() would answer the built-in default for it -- an
    address nothing listens on there. No file, or a file without the service,
    keeps meaning that default (a checkout)."""
    if env_override(service) or not CONFIG_PATH.is_file():
        return False
    try:
        entry = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get(service)
    except (ValueError, OSError, AttributeError):
        return False
    if not isinstance(entry, dict) or not isinstance(entry.get("backends"), list):
        return False
    return not any(b.get("enabled", True) for b in entry["backends"] if isinstance(b, dict) and b.get("base_url"))


def set_backends(service: str, entries: list) -> dict:
    """Replace one service's backend list. Validates every address before
    writing anything, so a typo in the second row can't leave the first row
    saved and the panel half-applied."""
    if service not in SERVICES:
        raise EndpointError(f"Unknown service {service!r}.")
    cleaned = []
    for i, entry in enumerate(entries or []):
        if not isinstance(entry, dict):
            raise EndpointError(f"Backend {i + 1} isn't an object.")
        cleaned.append({
            "base_url": _normalize(entry.get("base_url")),
            "enabled": bool(entry.get("enabled", True)),
            "label": (entry.get("label") or "").strip()[:60],
        })
    data = load()
    data[service]["backends"] = cleaned
    save(data)
    return data


def describe() -> dict:
    """Everything the settings panel needs in one call: what each service is,
    what it resolves to right now, and *why* it resolves to that."""
    out = {}
    for name, meta in SERVICES.items():
        override = env_override(name)
        out[name] = {
            "label": meta["label"],
            "help": meta["help"],
            "default": meta["default"],
            "env_var": meta["env"],
            "locked_by_env": bool(override),
            "active": base_url(name),
            "backends": backends(name),
        }
    return out


def probe(service: str, url: str = None, timeout: float = 5.0) -> dict:
    """Is something answering there? Used by the settings panel's Test button.

    Reports `reachable` (the HTTP request completed at all) separately from
    `ok` (it answered the way this specific service should), because those
    fail for different reasons and want different advice: an unreachable
    address is usually a typo or a service that isn't up, while reachable-but-
    wrong is usually the right machine and the wrong port.
    """
    import httpx
    if service not in SERVICES:
        raise EndpointError(f"Unknown service {service!r}.")
    target = _normalize(url) if url else base_url(service)
    probe_path = SERVICES[service]["probe"]
    result = {"service": service, "base_url": target, "reachable": False, "ok": False, "detail": ""}
    try:
        import workers                                # at call time: workers imports this module
        response = httpx.get(f"{target}{probe_path}", timeout=timeout, headers=workers.headers(target))
    except httpx.HTTPError as e:
        result["detail"] = f"No answer from {target} ({type(e).__name__})."
        return result
    result["reachable"] = True
    if response.status_code >= 400:
        result["detail"] = f"{target}{probe_path} answered HTTP {response.status_code} -- reachable, but not this service."
        return result
    try:
        payload = response.json()
    except ValueError:
        result["detail"] = f"{target}{probe_path} answered, but not with JSON -- probably not {SERVICES[service]['label']}."
        return result

    result["ok"] = True
    if service == "llm":
        models = [m.get("id") for m in (payload.get("data") or []) if isinstance(m, dict)]
        result["models"] = models
        result["detail"] = f"{len(models)} model(s) served." if models else "Reachable, but serving no models."
        result["ok"] = bool(models)
    else:
        loaded = payload.get("model") or payload.get("loaded_model")
        result["detail"] = f"Healthy (loaded: {loaded})." if loaded else "Healthy."
    return result

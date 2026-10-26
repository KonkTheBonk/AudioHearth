import json
import math
import os
import threading
import time
from pathlib import Path

import httpx
from openai import APIConnectionError, APIError, OpenAI

import endpoints
import workers
import vault

# The router's address is configurable (Import -> Advanced) and resolved per
# call through endpoints.py, so pointing this at a different machine takes
# effect on the next request rather than on the next restart. This constant
# is only the fallback, and is defined there so the two can't drift.
DEFAULT_BASE_URL = endpoints.SERVICES["llm"]["default"]


def _resolve(base_url: str = None) -> str:
    return base_url or endpoints.base_url("llm")


# The router now serves two presets against the same weights (see
# ai-stack/models/config.ini): DEFAULT_MODEL is ctx-size=36864 split across
# parallel=3 slots (n_ctx_slot=12288 each, confirmed via server logs) for
# small, independently-parallelizable calls (scene chunking, per-chapter
# extraction); BIG_CONTEXT_MODEL is ctx-size=256000 with parallel=1 -- one
# slot, the model's full context, for the single-shot Phase B1/B2 calls that
# need to see the whole book's notes at once. --models-max 1 means only one
# of the two is ever resident in VRAM; the router swaps between them like
# any other idle-unload, so picking a model= per call is enough.
#
# Slot count vs. tokens/slot was tuned by direct measurement, not guessed:
#   parallel=8, ctx-size=32000 (4096/slot): 14266MiB used, and every real
#     request truncated at the 4096-token wall regardless of max_tokens --
#     this model's reasoning length is variable enough to blow through it.
#   parallel=8, ctx-size=256000 (32000/slot, i.e. "give every slot what
#     BIG_CONTEXT_MODEL gets"): hard OOM at load (CUDA cudaMalloc failed).
#     KV-cache-per-token cost is real once slot count is held fixed, it's
#     just not the dominant cost when slot count also varies.
#   parallel=4, ctx-size=32000 (8192/slot): 13343MiB used (less than 8
#     slots, despite more tokens/slot each -- n_slots dominates VRAM more
#     than n_ctx does), but still ~46% of real chunk requests truncated at
#     the 8192 wall over a real multi-unit run.
#   parallel=3, ctx-size=36864 (12288/slot): 13107MiB used -- the best
#     headroom of the three that loaded (~3.2GB free) -- chosen to test
#     whether 12288 tokens/slot gets the truncation rate down further.
#
# Since each alias's slot count is a fixed fact of the running server config
# (not something that varies with live VRAM once the model's already
# loaded -- all of a model's slots are pre-allocated in one shot at load
# time), callers should size their own parallel worker count directly off
# this rather than off live-free-VRAM math:
# that math answers "how much *unallocated* VRAM is there", which undercounts
# once a model's slots are already resident and paid for, and can't prevent
# an OOM at load time either way (that's a server-config concern, not a
# per-request one). Confirmed directly: it computed exactly 1 worker for
# DEFAULT_MODEL once already loaded, serializing 8 configured slots down to
# one thread's worth of real concurrency.

# Superseded the plain QAT alias after direct benchmarking (3-unit and 5-unit
# partial-book runs) found: MTP speculative decoding alone was a ~1.76x wall-
# clock win over the plain QAT baseline with no measurable content-quality
# loss (diffed line-by-line against baseline output -- word counts matched
# within <1%, and every apparent "difference" traced back to chunking
# granularity or alias-naming choice, not misattribution or dropped
# content); going from 3 to 5 parallel slots on top of that added another
# ~1.44x aggregate throughput (measured via lines/min across a 5-unit run,
# since per-slot speed drops as more slots contend for the same memory
# bandwidth -- this workload is bandwidth-bound, not compute-bound, so
# aggregate throughput across all slots is the number that matters for
# whole-book processing time, not any single slot's own tok/s). ctx-size is
# sized at 20000 tokens/slot (100000 total / 5 slots) -- deliberately above
# the real worst case (CHUNK_MAX_TOKENS=10000 completion + ~2500-token
# prompt observed in practice) rather than the historical 12288/slot, which
# was tight enough to hit the completion cap and force a handful of
# split-retries.
# 3 workers x 100096 tokens/slot. Phase A extraction genuinely needs a big
# slot: a long unit's prompt (unit text + the known_characters index, which
# grows with every book added to a series + template) once reached ~18.4k of
# prefill against a 20k slot, leaving no room for the completion -- 5 units
# failed unrecoverably that way, at any retry count.
#
# Every preset was resized after measuring what the card actually holds,
# replacing a set of numbers that had been picked to be "safe" and then left
# alone. Four loads of this same model+draft, reading the llama-server
# process's own VRAM (not the card total -- see _qwen_tts_vram_mib for why
# that distinction bites) fit to under 1%:
#
#     VRAM_MiB = 7016 + 14.02 * (total_ctx / 1000) + 214 * n_slots
#
# So weights+draft are a fixed ~7.0GB, KV costs ~14MiB per 1k tokens, and each
# slot adds ~214MiB of non-KV overhead. Two things follow that the old numbers
# got wrong:
#
#   * ctx-size is the TOTAL allocation; each slot gets ctx-size / parallel.
#     KV therefore scales with the total and is nearly indifferent to how it
#     is split, so more workers is close to free as long as the total fits.
#   * 256k is the model's PER-SEQUENCE attention limit, not a cap on the
#     total. Above one worker the only real constraint is VRAM, which is why
#     300000 total is legal even though no single slot may exceed 256k.
#
# Every 12B preset now targets 300000 total, chosen with headroom rather than
# at the ~380000 the fit allows. Measured on load, against ~3.0GB of desktop:
#
#     3 x 100096   11600 MiB   1798 MiB card free
#     4 x  75008   11800 MiB   1598 MiB card free
#     5 x  60160   12038 MiB   1317 MiB card free
#
# The binding risk is NOT the model, it is the desktop: browser video and
# Electron apps have crashed before with a big model resident (see
# PROJECT_PLAN), and the desktop moved ~470MiB during this very measurement.
# That is the reason for 300000 rather than 380000.
#
# It used to also be the reason to prefer 3 workers over 5. That no longer
# follows: all three 12B presets were resized to the same 300000 TOTAL, so
# their KV allocation is identical and only the per-slot compute buffer
# differs -- about 214MiB each by the measured fit, so five slots cost roughly
# 430MiB more than three, not the multiple the old wording implied.
#
# 5 workers is therefore the default: same VRAM to within half a gigabyte,
# and every stage that runs on this preset is a batch of independent calls
# where slot count is the throughput lever. 60000 per slot remains ample --
# the largest measured prompts are Phase A at ~13,500 tokens and speaker
# resolution at ~20,800, both far inside it once resolve_max_tokens has taken
# its cut. Stages needing one enormous slot use BIG_CONTEXT_MODEL instead,
# which is unaffected by this.
# One Gemma 12B PER CARD since 2026-10-01: ai-tts's llm-4070 and llm-r9700,
# each a llama.cpp router serving this same id. Because both serve it,
# list_presets reports one preset with every card's slots summed, and chat()
# spreads calls across the cards by free slots (see "backend pool" below).
#
# The id names NO worker count or context size: those are the project's LLM
# Setup (lib/llm_setup.py), which writes each card's preset file and can
# change both without this name moving. It was "... - 60k x5 - Audiobook"
# until the setup made that suffix a claim nothing enforced.
#
# Measured, same args per placement: splitting ONE copy across both cards is a
# 2.4x LOSS -- x5 pooled 155 tok/s aggregate vs 371 on the 4070 alone and 279
# on the R9700 alone -- because every token crosses CUDA -> host RAM -> ROCm
# and the cards take turns. Two independent copies keep both cards busy.
# Not ai-stack's "60k x5" preset: that one is pooled, and it is The Herald's.
#
# These instances bypass model-router's VRAM guard; make_room() and
# release_dedicated() stand in for it.
DEFAULT_MODEL = "Gemma 4 12B QAT - Audiobook"
# Fallback only, for when the servers cannot be asked -- see parallel_slots().
DEFAULT_MODEL_PARALLEL_SLOTS = 10
# NOTE: this string must match a preset the router actually serves. It did
# not for six days: the preset was renamed to "... - MTP - Big Context MTP"
# on 2026-08-15 when the MTP build replaced the non-MTP one, and this constant
# was not updated. Every Phase B1/B2 call then failed all its retries and fell
# back silently -- clustering degraded to one cluster per note and produced a
# cast of 539 entries for 116 people. It stayed invisible because B1's result
# is checkpointed and reused whenever the note set is unchanged, so the broken
# call was skipped on every run until a re-cook changed the notes. See
# assert_model_available below, which turns this class of mistake into an
# immediate, named error.
# The same preset as DEFAULT_MODEL since the move to the pooled R9700 + 4070
# stack (2026-10-01). config-all.ini, live since 2026-09-25, never carried a
# Gemma 256k preset, so the old "... - 256k - MTP" name had been unservable
# from then on -- assert_model_available turned that into a loud error rather
# than a silent fallback, which is the only reason nothing degraded unnoticed.
#
# A dedicated huge slot turned out not to be needed. Measured on a 255k-word
# book (Zenith of Sorcery, 308 notes): the B1 prompt is ~6.7k tokens and the
# largest B2 prompt ~5.5k, leaving ~49k of a 60k slot for the answer once
# resolve_max_tokens has taken its cut. Same weights as every earlier run, so
# clustering behaviour is unchanged; only the output ceiling is lower.
#
# That clamp only works because slot sizes are now read from the server (see
# list_presets). With them unknown, CLUSTER_MAX_TOKENS would be sent raw to a
# 60k slot, fail as context-exceeded, and B1 would fall back silently.
#
# If a series grows past what 60k holds, give config-all.ini a parallel=1
# Gemma preset and name it here.
BIG_CONTEXT_MODEL = DEFAULT_MODEL
BIG_CONTEXT_MODEL_PARALLEL_SLOTS = 1
# For genuinely sequential work (e.g. a single-chapter rerun via
# scene_chunking.run_chapter_chunks, where chunks within one chapter must run
# in order for rolling-tail continuity). The old 1-worker preset no longer
# exists; one request against DEFAULT_MODEL still gets a full 60k slot.
SEQUENTIAL_MODEL = DEFAULT_MODEL
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "AI Prompts"
# DEFAULT_MODEL's weight size per /v1/models. Not currently consumed by any
# worker-sizing decision (those now use *_PARALLEL_SLOTS above instead, see
# the comment there for why) -- kept for any future resource_monitor-style
# use (e.g. VisionWorker, which won't have a fixed-slot server to key off).
MODEL_WEIGHTS_BYTES = 6_960_054_464


def load_prompt(name: str) -> str:
    """Read a prompt file from the AI Prompts/ folder."""
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


# Fallback only: list_presets reads ctx-size/parallel from the server first
# (llama.cpp's router reports them in /models). A preset file to read when a
# server does not: AUDIOBOOK_LLAMA_CONFIG, else none -- the default used to be
# another stack's file on one machine.
LLAMA_CONFIG_PATH = (vault.env_path("AUDIOBOOK_LLAMA_CONFIG", "")
                     if (os.environ.get("AUDIOBOOK_LLAMA_CONFIG") or "").strip() else None)


def _server_root(base_url: str = None) -> str:
    """The server's own root, without the OpenAI `/v1` prefix.

    llama.cpp's router-management routes (`/models`, `/models/unload`) and
    model-router's `/router/status` live at the root, not under `/v1`.
    """
    url = _resolve(base_url).rstrip("/")
    return url[:-3] if url.endswith("/v1") else url


def _arg_value(args: list, *flags: str):
    """The value following the first of `flags` in a launch argv, or None."""
    for i, arg in enumerate(args[:-1]):
        if arg in flags:
            return args[i + 1]
    return None


def _read_config_ini() -> dict:
    """{section: {key: value}} from LLAMA_CONFIG_PATH, or {} if unreadable."""
    parsed = {}
    if LLAMA_CONFIG_PATH is None or not LLAMA_CONFIG_PATH.is_file():
        return parsed
    section = None
    try:
        for raw in LLAMA_CONFIG_PATH.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith(";") or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
                parsed[section] = {}
            elif section and "=" in line:
                key, _, value = line.partition("=")
                parsed[section][key.strip()] = value.strip()
    except OSError:
        return {}
    return parsed


class NoBackend(RuntimeError):
    """This computer has no LLM to call (endpoints.none_enabled)."""


NO_LLM = ("This computer runs no LLM: its graphics cards are too small for it, or every LLM card is turned off. "
          "The text steps need one -- add a computer that lends its cards (Model servers -> Workers), "
          "or turn a card's LLM on in LLM Setup.")


def backend_urls() -> list:
    """Every enabled LLM backend (OpenAI `/v1` base URLs), in configured order.
    [] on a computer with none (#25) -- what unloading and the status panels
    then see; a call says so instead (require_backend)."""
    if endpoints.none_enabled("llm"):
        return []
    return endpoints.enabled_base_urls("llm")


def require_backend() -> None:
    """Raise NoBackend, with what to do about it, when there is no LLM to
    call. Before, every call went to the built-in default address and burned
    its retries on "connection refused"."""
    if not backend_urls():
        raise NoBackend(NO_LLM)


def _backend_presets(url: str) -> list:
    """One backend's presets with their real slot numbers -- see list_presets."""
    try:
        response = httpx.get(f"{url}/models", timeout=15, headers=workers.headers(url))
        response.raise_for_status()
        entries = [m for m in response.json().get("data", []) if m.get("id")]
    except (httpx.HTTPError, KeyError, ValueError):
        return []
    parsed = None
    out = []
    for entry in entries:
        args = (entry.get("status") or {}).get("args") or []
        ctx_raw = _arg_value(args, "--ctx-size", "-c")
        par_raw = _arg_value(args, "--parallel", "-np")
        if ctx_raw is None and par_raw is None:
            if parsed is None:
                parsed = _read_config_ini()
            cfg = parsed.get(entry["id"], {})
            ctx_raw, par_raw = cfg.get("ctx-size"), cfg.get("parallel")
        try:
            ctx = int(ctx_raw or 0)
        except ValueError:
            ctx = 0
        try:
            par = int(par_raw or 1) or 1
        except ValueError:
            par = 1
        out.append({"id": entry["id"], "parallel": par, "ctx_size": ctx,
                    "ctx_per_slot": (ctx // par) if ctx else None})
    return out


_PRESET_CACHE = {"key": None, "at": 0.0, "value": None}
PRESET_CACHE_SECONDS = 20


def list_presets(base_url: str = None) -> list:
    """Every preset the configured backends expose, enriched with the two
    numbers that actually decide whether a stage can succeed: how many
    requests run in parallel, and how large each one's slot is.

    `ctx-size` in llama.cpp's config is the TOTAL KV allocation, divided by
    `parallel` (n_ctx_seq = ctx-size / parallel, padded) -- so the headline
    number in the config is NOT what a single request gets. Reporting
    ctx_per_slot directly avoids the trap that cost real failures here: the
    "5 Workers" preset reads as 100000 but gives each request 20000, and an
    extraction prompt of 20,706 tokens overflowed it before generating a
    single token.

    Both numbers come from the server first: llama.cpp's router reports each
    preset's launch argv in `status.args`. The config file is only a fallback
    for a server that does not -- reading it first is what broke when the
    ai-stack retired config.ini for config-all.ini and nothing here noticed.

    A model id served by SEVERAL backends is one pool: `parallel` is the sum,
    `ctx_per_slot` the smallest slot among them (so a budget fits wherever a
    call lands), and `backends` says where the slots are. That is how the two
    one-card Gemma instances read as one 10-slot preset.

    `base_url` restricts the answer to that one backend. The pooled answer is
    cached for PRESET_CACHE_SECONDS: every chat call consults it.
    """
    urls = [_resolve(base_url)] if base_url else backend_urls()
    key = tuple(urls)
    if (not base_url and _PRESET_CACHE["key"] == key
            and time.monotonic() - _PRESET_CACHE["at"] < PRESET_CACHE_SECONDS):
        return [dict(p, backends=list(p["backends"])) for p in _PRESET_CACHE["value"]]

    merged = {}
    for url in urls:
        for preset in _backend_presets(url):
            entry = merged.get(preset["id"])
            if entry is None:
                merged[preset["id"]] = {**preset, "is_default": preset["id"] == DEFAULT_MODEL,
                                        "backends": [{"url": url, "parallel": preset["parallel"]}]}
                continue
            entry["parallel"] += preset["parallel"]
            entry["ctx_size"] += preset["ctx_size"]
            slots = [x for x in (entry["ctx_per_slot"], preset["ctx_per_slot"]) if x]
            entry["ctx_per_slot"] = min(slots) if slots else None
            entry["backends"].append({"url": url, "parallel": preset["parallel"]})
    presets = list(merged.values())
    if not base_url:
        _PRESET_CACHE.update(key=key, at=time.monotonic(), value=presets)
    return presets


def parallel_slots(model: str = None, base_url: str = None) -> int:
    """How many requests `model`'s preset serves at once -- the worker count a
    parallel stage should run against it.

    Asked at CALL time, from the server. Every stage used to freeze
    DEFAULT_MODEL_PARALLEL_SLOTS into a module constant at import, so raising a
    preset's `parallel` left the extra slots idle until someone also edited the
    code -- and picking a different preset in the UI was the only way round it.
    Still the server's configured slot count, never a live-VRAM estimate: all
    slots are allocated at load, so free-VRAM math undercounts once resident.
    """
    name = model or DEFAULT_MODEL
    try:
        for preset in list_presets(base_url):
            if preset["id"] == name:
                return preset["parallel"]
    except Exception:
        pass
    return DEFAULT_MODEL_PARALLEL_SLOTS


# A model in any of these states holds VRAM. "sleeping" counts: a slept
# instance releases its weights but keeps up to ~8 GiB of prompt cache.
RESIDENT_STATES = frozenset({"loaded", "loading", "sleeping"})


def _backend_residents(url: str) -> list:
    """Ids of the models holding VRAM on ONE backend, read live.

    The root `/models`, never `/v1/models`: model-router serves the latter from
    a cached table (TABLE_TTL), while `/models` is merged live from every
    backend. A plain llama-server with no router falls back to `/v1/models`.
    An unreachable backend holds nothing.
    """
    for target in (f"{_server_root(url)}/models", f"{url}/models"):
        try:
            response = httpx.get(target, timeout=10, headers=workers.headers(url))
            if response.status_code == 404:
                continue
            response.raise_for_status()
            return [m["id"] for m in response.json().get("data", [])
                    if (m.get("status") or {}).get("value") in RESIDENT_STATES]
        except (httpx.HTTPError, KeyError, ValueError):
            return []
    return []


def resident_models(base_url: str = None) -> list:
    """[(backend url, model id)] for every model holding VRAM, on every backend."""
    urls = [_resolve(base_url)] if base_url else backend_urls()
    return [(url, model) for url in urls for model in _backend_residents(url)]


def loaded_models(base_url: str = None) -> list:
    """Ids of every model currently holding VRAM, on any backend, deduplicated
    (the same pooled model resident on two cards is one id)."""
    seen = []
    for _, model in resident_models(base_url):
        if model not in seen:
            seen.append(model)
    return seen


def unload(model: str, base_url: str = None) -> bool:
    """Unload `model` now -- on `base_url`, or on every backend holding it.
    True if every unload asked for was accepted.

    model-router forwards this ungated to whichever of its backends owns the
    model, so it also works for presets served behind it.
    """
    urls = [_resolve(base_url)] if base_url else [u for u, m in resident_models() if m == model]
    ok = True
    for url in urls:
        try:
            response = httpx.post(f"{_server_root(url)}/models/unload", json={"model": model}, timeout=60, headers=workers.headers(url))
            ok = ok and response.status_code < 400
        except httpx.HTTPError:
            ok = False
    return ok


def router_inflight(base_url: str = None) -> int | None:
    """LLM answers in flight right now, per model-router's /router/status,
    summed over every configured backend that IS a model-router.

    Counts only LLM lanes -- ComfyUI runs on the R9700 alone and is gated by
    the router itself. None when no backend is a model-router: "unknown", not
    "zero". The one-card Gemma backends have no such endpoint; the only
    client sending them work is this process, which knows what it is doing.
    """
    urls = [_resolve(base_url)] if base_url else backend_urls()
    total, any_router = 0, False
    for url in urls:
        try:
            response = httpx.get(f"{_server_root(url)}/router/status", timeout=5, headers=workers.headers(url))
            if response.status_code != 200:
                continue
            inflight = response.json().get("inflight") or {}
            total += sum(v for k, v in inflight.items() if k != "comfyui")
            any_router = True
        except (httpx.HTTPError, ValueError, AttributeError):
            continue
    return total if any_router else None


def is_router(url: str) -> bool:
    """Whether `url` is ai-stack's model-router (shared with OpenCode and Open
    WebUI), as opposed to a backend this pipeline has to itself."""
    try:
        return httpx.get(f"{_server_root(url)}/router/status", timeout=5, headers=workers.headers(url)).status_code == 200
    except httpx.HTTPError:
        return False


def release_dedicated(progress_callback=None) -> list:
    """Unload every model on the backends this pipeline has to itself.

    Called when the last job ends. The one-card Gemma instances bypass
    model-router, so nothing else will ever evict them: left resident, they
    hold ~12 GB on each card -- including the display card -- until their idle
    timer, and an OpenCode request loading through the router meanwhile can
    OOM. Never touches model-router's residents; those are the user's.
    """
    released = []
    for url, model in resident_models():
        if is_router(url):
            continue
        unload(model, url)
        released.append(model)
    if released and progress_callback:
        progress_callback({"message": f"Released {', '.join(sorted(set(released)))} from the pipeline's own GPUs."})
    return released


# -- backend pool ------------------------------------------------------------
# Calls from this process currently running on each backend. Slots per backend
# come from list_presets. The pick is the card with the FEWEST calls in flight
# among those with a free slot, so calls alternate until a card is full: a
# 5 + 5 pool settles at five per card, and a 5 + 15 pool fills 5/5 before the
# bigger card takes the rest. It used to be "most free slots", which sent
# every call of a small stage (5 groups, 5 calls) to the 15-slot card and left
# the other card idle with its model unloaded -- seen live, 2026-10-02.
#
# Since 2026-10-08 the pool is a load balancer for cards of different speeds
# (a throttling laptop card beside a worker's desktop cards): each call goes
# where it is expected to FINISH soonest -- which may mean WAITING for a fast
# card to free up rather than starting now on a slow one. A big stage has a
# queue, so a slow card's call finishes before the queue drains and it helps;
# the last calls of a stage wait for a fast card instead of becoming a slow
# tail. Round robin and "most throughput" both ended stages on the slowest card.
#
# What it knows, all learned from answers (nothing to configure):
#   _speed[url][n] tok/s per call with n calls on the card (moving average);
#                  a load not measured yet is extrapolated from the nearest
#                  measured one with SHARING
#   _length[label] how many tokens a call of that stage generates (moving average)
#   _running[url]  each call in flight: when it started, how long it should take
# The cost of starting a call on a card = its own expected duration there plus
# the delay it adds to the calls already there (they slow down); the cost of
# waiting for a card = when its next slot frees up (behind the calls already
# waiting for it) plus the call's duration at the card's current load. A card
# never measured is tried as soon as it is idle; with nothing measured at all
# the pick is the old one: fewest calls in flight.
#
# What it learned is kept in <state>/llm_speeds.json and read back at the first
# pick after a restart: a stage that sends all its calls at once (character
# extraction) placed them before any answer came back, so a freshly restarted
# app spread its first wave by count -- the R9700 ran dry while the 4070 still
# had five calls queued (2026-10-08).
_inflight: dict = {}
_speed: dict = {}
_length: dict = {}
_running: dict = {}
_waiting: dict = {}
SPEED_WEIGHT = 0.3            # how much one answer moves an estimate
# How a card's per-call speed falls as calls share it, for a load not measured
# yet: speed(n) = speed(m) * (m/n)**SHARING. llama.cpp batches parallel slots,
# so two calls do NOT halve each other: the laptop's 3080 Ti answered one call
# at ~92 tok/s and two at ~57 each (0.62 = 2**-0.7). Assuming an even split
# made a card measured while busy look twice as fast as one measured alone: a
# chunking run put 23 calls on the workstation's 4070 and 5 on its idle R9700
# (2026-10-08). Measured loads replace the guess as answers come in.
SHARING = 0.7
DEFAULT_TOKENS = 4000          # a stage's first call, before any answer is measured
WAIT_RECHECK = 5.0             # a waiting call re-plans at least this often
_pool_lock = threading.Lock()
_pool_cond = threading.Condition(_pool_lock)
_own_calls = threading.local()  # this thread's calls per url, for release
# Whether this thread's last chat() stopped at its max_tokens cap: what
# chat_with_retry(stop_on_truncation=True) reads to tell a runaway from a
# malformed answer (chat() itself returns only the text).
_last_call = threading.local()
# Serializes make_room: ten workers starting together must not each decide to
# unload, and the second must see what the first already cleared.
_room_lock = threading.Lock()

# How long a stage waits for someone else's in-flight answer before giving up.
MAKE_ROOM_TIMEOUT = 900.0


_learned = {"loaded": False}


def _learned_path():
    import app_paths
    return app_paths.state("llm_speeds.json")


def _load_learned() -> None:
    """What earlier runs measured, once per process. Caller holds _pool_lock.
    Anything unreadable is ignored: the balancer then learns again."""
    if _learned["loaded"]:
        return
    _learned["loaded"] = True
    try:
        data = json.loads(_learned_path().read_text(encoding="utf-8"))
        for url, by_n in (data.get("speed") or {}).items():
            seen = _speed.setdefault(url, {})
            for n, v in by_n.items():
                seen.setdefault(int(n), float(v))
        for label, v in (data.get("length") or {}).items():
            _length.setdefault(label, float(v))
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def _save_learned() -> None:
    """Caller holds _pool_lock. Best effort: a read-only state folder only
    means the next restart learns again."""
    try:
        import fileio
        fileio.atomic_write_text(_learned_path(), json.dumps(
            {"speed": {u: {str(n): round(v, 2) for n, v in by_n.items()} for u, by_n in _speed.items()},
             "length": {k: round(v) for k, v in _length.items()}}, indent=1))
    except (OSError, ValueError):
        pass


def _expected_tokens(label: str) -> float:
    if label in _length:
        return _length[label]
    return sum(_length.values()) / len(_length) if _length else DEFAULT_TOKENS


def _per_call(url: str, n: int):
    """tok/s one call gets on `url` with n calls there: measured, else from
    the nearest measured load; None for a card never measured."""
    seen = _speed.get(url) or {}
    if not seen:
        return None
    if n in seen:
        return seen[n]
    m = min(seen, key=lambda k: (abs(k - n), k))
    return seen[m] * (m / max(1, n)) ** SHARING


def _slowest(n: int):
    known = [v for v in (_per_call(u, n) for u in _speed) if v]
    return min(known) if known else None


def _remaining(url: str, speed_now: float, now: float) -> list:
    """Seconds each call in flight on `url` still needs, soonest first. A call
    past its estimate is assumed to need a quarter of its age again, so a long
    overrun makes waiting for that card look worse and worse."""
    calls = list((_running.get(url) or {}).values())
    out = []
    for t0, tokens in calls:
        left = t0 + tokens / speed_now - now
        out.append(max(left, 0.25 * (now - t0), 1.0))
    return sorted(out)


def _plan(backends: list, label: str, now: float) -> tuple:
    """("start", url) or ("wait", url): where this call should go now. Caller
    holds _pool_lock."""
    import heapq
    _load_learned()
    tokens = _expected_tokens(label)
    best = None
    for b in backends:
        url, busy = b["url"], _inflight.get(b["url"], 0)
        free = b["parallel"] - busy
        if not _speed.get(url):
            if busy == 0 and free > 0:
                return "start", url                    # never measured: try it
            if _slowest(1) is None:
                continue
            speed = lambda n: _slowest(n)               # busy and unmeasured: assume the slowest
        else:
            speed = lambda n, url=url: _per_call(url, n)
        rem = _remaining(url, speed(max(1, busy)), now)
        if free > 0:
            cost = tokens / speed(busy + 1)
            if busy:
                cost += sum(rem) * (speed(busy) / speed(busy + 1) - 1)   # the calls there slow down
            if best is None or cost < best[0]:
                best = (cost, "start", url)
        if busy:
            # Behind the calls already waiting for this card: each takes the
            # next slot to free up and holds it for its own duration.
            times = list(rem)
            heapq.heapify(times)
            for _ in range(_waiting.get(url, 0)):
                heapq.heappush(times, heapq.heappop(times) + tokens / speed(busy))
            cost = heapq.heappop(times) + tokens / speed(busy)
            if best is None or cost < best[0]:
                best = (cost, "wait", url)
    if best is None:
        # Nothing measured anywhere: the fewest calls in flight, among cards with a free slot.
        pick = max(backends, key=lambda b: (b["parallel"] - _inflight.get(b["url"], 0) > 0,
                                            -_inflight.get(b["url"], 0), b["parallel"] - _inflight.get(b["url"], 0)))
        return "start", pick["url"]
    return best[1], best[2]


def _acquire_backend(model: str, label: str = "chat") -> str:
    require_backend()
    entry = next((p for p in list_presets() if p["id"] == model), None)
    backends = (entry or {}).get("backends") or [{"url": _resolve(), "parallel": 1}]
    generation = _abort_generation
    with _pool_cond:
        while True:
            kind, url = _plan(backends, label, time.monotonic())
            if kind == "start" or _abort_generation != generation:
                break
            # A faster card frees up sooner than this call would finish
            # elsewhere: wait for it (any release re-plans).
            _waiting[url] = _waiting.get(url, 0) + 1
            try:
                _pool_cond.wait(timeout=WAIT_RECHECK)
            finally:
                _waiting[url] -= 1
        _inflight[url] = _inflight.get(url, 0) + 1
        call = object()
        _running.setdefault(url, {})[call] = (time.monotonic(), _expected_tokens(label))
        if not hasattr(_own_calls, "by_url"):
            _own_calls.by_url = {}
        _own_calls.by_url.setdefault(url, []).append(call)
        return url


def _release_backend(url: str) -> None:
    with _pool_cond:
        _inflight[url] = max(0, _inflight.get(url, 0) - 1)
        mine = getattr(_own_calls, "by_url", {}).get(url) or []
        if mine:
            (_running.get(url) or {}).pop(mine.pop(), None)
        _pool_cond.notify_all()


def _note_speed(url: str, tok_s, n_tokens=None, label: str = None) -> None:
    """One answer into the estimates: the card's speed alone (from its
    server-reported decode speed and the calls sharing it) and the stage's
    call length."""
    with _pool_lock:
        if tok_s and tok_s > 0:
            n = max(1, len(_running.get(url) or {}) or _inflight.get(url, 1))
            seen = _speed.setdefault(url, {})
            seen[n] = tok_s if n not in seen else seen[n] + SPEED_WEIGHT * (tok_s - seen[n])
        if label and n_tokens:
            before = _length.get(label)
            _length[label] = n_tokens if before is None else before + SPEED_WEIGHT * (n_tokens - before)
        _load_learned()          # merge what an earlier run knew before writing over it
        _save_learned()


def make_room(url: str, model: str, progress_callback=None, timeout: float = MAKE_ROOM_TIMEOUT) -> None:
    """Clear the GPUs for `model` to load on `url`, unless it already has.

    Unloads every resident model except copies of `model` itself (the other
    half of a pool is not in the way, it is the point). Needed because the
    one-card instances bypass model-router's exclusivity: the router does that
    eviction for its own backends, but not across into these, nor from these
    into it. Same rule as the router's: an answer in flight on the router
    finishes first, and one still running at the deadline raises rather than
    being cut off.
    """
    if model in _backend_residents(url):
        return
    with _room_lock:
        if model in _backend_residents(url):
            return
        in_the_way = [(u, m) for u, m in resident_models() if m != model]
        if not in_the_way:
            return
        deadline = time.monotonic() + timeout
        while (busy := router_inflight()):
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"{busy} answer(s) still running on model-router after {timeout:.0f}s -- not cutting them "
                    f"off to load {model!r}. Resident: {', '.join(sorted({m for _, m in in_the_way}))}.")
            time.sleep(2)
        names = ", ".join(sorted({m for _, m in in_the_way}))
        if progress_callback:
            progress_callback({"message": f"Unloading {names} to make room for {model}..."})
        else:
            print(f"  Unloading {names} to make room for {model}...")
        for u, m in in_the_way:
            unload(m, u)
        while any(m != model for _, m in resident_models()):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Could not clear the GPUs for {model!r} within {timeout:.0f}s.")
            time.sleep(1)


def is_model_loaded(model: str = DEFAULT_MODEL) -> bool:
    """Whether `model` is currently resident -- "loaded" vs "sleeping"/"unloaded".

    Reads the same live endpoint as loaded_models(); see there for why the
    cached `/v1/models` table is not trusted for this.
    """
    return model in loaded_models()


def is_context_exceeded_error(error: APIError) -> bool:
    """True if `error` looks like the server rejecting a request for
    exceeding its configured context window -- a real capacity problem, not
    a transient one, so retrying the exact same request won't help. Callers
    should surface this to the user instead of silently burning through
    retries (observed directly: "Context size has been exceeded.", a 500
    from the server, when a request's prompt+completion together exceeded
    its context budget).
    """
    message = str(getattr(error, "message", "") or error).lower()
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        message += " " + str(body.get("error", {}).get("message", "")).lower()
    return "context" in message and ("exceed" in message or "too large" in message or "too long" in message)


def chat(
    prompt: str,
    system: str = None,
    model: str = DEFAULT_MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = None,
    temperature: float = None,
    label: str = "chat",
    progress_callback=None,
    base_url: str = None,
) -> str:
    """Single-turn chat call to the local llama.cpp server; returns final content.

    max_tokens needs real headroom: the served model reasons in a separate
    `reasoning_content` field before producing `content`, and a too-small
    budget gets spent entirely on reasoning with empty final content. Open-
    ended analytical tasks (e.g. "find the scene breaks in this text") can
    reason for thousands of tokens even at reasoning_effort="low" -- observed
    directly against this server, quite variable run to run -- so give those
    callers a generous max_tokens rather than relying on effort alone.

    Prints one line per call with the server's own reported speed (llama.cpp
    returns a `timings` field beyond the standard OpenAI schema -- confirmed
    it survives through the openai client as response.timings/model_extra,
    so this is real server-reported throughput, not something computed
    client-side from wall-clock alone). Without this, the only way to see
    per-call progress or inference speed was to shell into the container's
    own logs -- not something a caller of this module should have to do.

    `progress_callback`, when given, receives the same info as a structured
    event dict (`{"message": ..., "tok_s": ...}`) *instead of* the print --
    lets a caller (e.g. the web backend) surface real inference speed to a
    UI. The print still happens when no callback is given (plain CLI use,
    e.g. main.py) -- found live that leaving both on for the web backend
    just double-reports every call, once to its own terminal and once to
    the browser's console panel that already renders this same event.
    """
    # An explicit None means "the default", same as leaving it out. Stages
    # pass their request's `model` straight through, and since LLM Setup
    # replaced the per-stage preset dropdowns that is None: the rewrite pass
    # sent requests with no model at all, every one answered 400 "model name
    # is missing", and the pass reported 0 lines changed.
    model = model or DEFAULT_MODEL
    # A pinned base_url bypasses the pool (benchmarks, scratch servers).
    # Otherwise: the least-busy backend serving this model, cleared for it.
    url = _resolve(base_url) if base_url else _acquire_backend(model, label)
    try:
        if not base_url:
            make_room(url, model, progress_callback=progress_callback)
        return _chat_on(url, prompt, system, model, max_tokens, reasoning_effort, temperature,
                        label, progress_callback)
    finally:
        if not base_url:
            _release_backend(url)


def _chat_on(url, prompt, system, model, max_tokens, reasoning_effort, temperature, label,
             progress_callback) -> str:
    """chat()'s request and its reporting, against one chosen backend."""
    # max_retries=0: chat_with_retry owns retries. The SDK's own two retried a
    # timed-out call twice more and a context-exceeded 500 twice before the
    # caller could classify it as permanent (issue #31).
    client = OpenAI(base_url=url, api_key=workers.token_for(url) or "not-needed", max_retries=0,
                    timeout=httpx.Timeout(call_timeout(prompt, system, max_tokens), connect=CONNECT_TIMEOUT))
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    extra_body = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
    kwargs = {"temperature": temperature} if temperature is not None else {}
    t0 = time.monotonic()
    response = client.chat.completions.create(
        model=model, messages=messages, max_tokens=max_tokens, extra_body=extra_body, **kwargs
    )
    elapsed = time.monotonic() - t0
    timings = getattr(response, "timings", None) or {}
    n_tokens = timings.get("predicted_n")
    tok_s = timings.get("predicted_per_second")
    # Prefill (prompt processing) timing + cache-hit count -- llama.cpp
    # reports these in the same `timings` object as the predicted_* fields
    # above but they went unread until now, so prefill cost was completely
    # invisible (only decode speed was ever surfaced). `cache_n` is how
    # many of `prompt_n`'s tokens were served from the server's own
    # per-slot prompt cache (llama.cpp's built-in longest-common-prefix
    # reuse, already active by default -- confirmed live, no server config
    # needed) rather than actually reprocessed.
    prompt_n = timings.get("prompt_n")
    prompt_ms = timings.get("prompt_ms")
    prompt_tok_s = timings.get("prompt_per_second")
    cache_n = timings.get("cache_n")
    # Whether the model stopped because it was finished or because it hit
    # max_tokens. This was discarded entirely, and the difference is the
    # difference between "the answer" and "most of the answer" -- a response
    # cut off mid-JSON fails to parse exactly like a malformed one, so a cap
    # set too low presents as a mysterious parse failure and a retry, never
    # as "the budget was too small". Cost real time to diagnose on scene
    # chunking, where every failing call was landing on exactly 10000 tokens.
    finish_reason = None
    reasoning_chars = 0
    try:
        choice = response.choices[0]
        finish_reason = choice.finish_reason
        # The server puts thinking in its own field before `content`. It was
        # read and thrown away, so the cost of thinking was invisible per
        # call and had to be reconstructed by subtracting the answer's size
        # from the generated total -- which is how a measured 90% reasoning
        # share on scene chunking was found, well after the fact.
        #
        # Worth surfacing rather than inferring, because reasoning_effort is
        # not a reliable bound on this server (see above: thousands of tokens
        # even at "low", quite variable run to run). A per-call number makes
        # choosing an effort level an empirical question instead of a guess.
        reasoning = getattr(choice.message, "reasoning_content", None)
        if reasoning is None and getattr(choice.message, "model_extra", None):
            reasoning = choice.message.model_extra.get("reasoning_content")
        reasoning_chars = len(reasoning or "")
    except (AttributeError, IndexError):
        pass
    hit_cap = finish_reason == "length"
    _last_call.hit_cap = hit_cap
    reasoning_tokens = int(reasoning_chars / CHARS_PER_TOKEN) if reasoning_chars else 0

    # Only answers long enough for the speed to mean something.
    if n_tokens and n_tokens >= 64:
        _note_speed(url, tok_s, n_tokens, label)
    if n_tokens is not None and tok_s is not None:
        message = f"[{label}] {n_tokens} tokens in {elapsed:.1f}s ({tok_s:.1f} tok/s)"
        if prompt_n is not None and prompt_ms is not None:
            message += f" -- prefill {prompt_n}tok ({cache_n or 0} cached) in {prompt_ms:.0f}ms"
        if reasoning_tokens and n_tokens:
            message += f" -- reasoning ~{reasoning_tokens} ({reasoning_tokens / n_tokens * 100:.0f}%)"
        if hit_cap:
            message += f" -- TRUNCATED: hit the {max_tokens}-token output cap"
    else:
        message = f"[{label}] done in {elapsed:.1f}s (no timings reported)"
    if progress_callback:
        progress_callback({
            "message": message, "tok_s": tok_s, "n_tokens": n_tokens,
            "prompt_n": prompt_n, "prompt_ms": prompt_ms, "prompt_tok_s": prompt_tok_s, "cache_n": cache_n,
            "finish_reason": finish_reason, "hit_token_cap": hit_cap,
            "reasoning_tokens": reasoning_tokens,
        })
    else:
        print(f"    {message}")
    return response.choices[0].message.content or ""


def _embedded_json(cleaned: str, opener: str, closer: str):
    """The answer inside a response that is not JSON as a whole.

    Strict parsing requires the WHOLE response to be JSON, so a single line
    of preamble ("Here is the JSON:") throws away an otherwise perfect
    answer. The fallback used to be only the span from the FIRST opener to
    the LAST closer, which a runaway breaks (issue #80): the rewrite pass's
    model wrote a correct array, then kept going in prose until the token cap
    -- "Wait, I apologize, I missed line 289..." with more brackets -- and
    that span was no JSON, so a complete answer at the start of the response
    was thrown away and retried at full cost.

    So first: the first COMPLETE value from an opener (raw_decode stops at
    its end, whatever follows) that looks like an answer -- an object, or a
    NON-EMPTY array of objects (every array stage answers with one). Prose
    brackets ("line [289]", "[]") never qualify: taken as an answer, a
    runaway would read as "nothing to change" and a chapter would count as
    done with no edits (#71). Then the old span, so nothing that parsed
    before stops parsing. Only tried after strict parsing fails, and every
    stage still checks what it takes.
    """
    decoder = json.JSONDecoder()
    position = cleaned.find(opener)
    while position != -1:
        try:
            value, _ = decoder.raw_decode(cleaned, position)
        except json.JSONDecodeError:
            value = None
        if (opener == "{" and isinstance(value, dict)) or (
                opener == "[" and isinstance(value, list) and value and all(isinstance(v, dict) for v in value)):
            return value
        position = cleaned.find(opener, position + 1)
    start, end = cleaned.find(opener), cleaned.rfind(closer)
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None


def parse_json_array(response: str):
    """Strip common ```json fences and parse; None if not a JSON array."""
    cleaned = response.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = _embedded_json(cleaned, "[", "]")
    return parsed if isinstance(parsed, list) else None


def parse_json_object(response: str):
    """Strip common ```json fences and parse; None if not a JSON object."""
    cleaned = response.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = _embedded_json(cleaned, "{", "}")
    return parsed if isinstance(parsed, dict) else None


# How many tokens a single call may generate before it is treated as a
# runaway. This is a LATENCY bound, not an estimate of how big an answer
# should be -- at the ~85 tok/s observed on this hardware it is about six
# minutes for one stalled call, against the ~19 a full 100k slot would allow.
#
# Output length is not a function of the input: reasoning length in
# particular is long-tailed, so a cap sized to "how big should this answer
# be" does not bound a cost, it selects which fraction of that distribution
# fails. Measured live on scene chunking: a 10,000-token cap against a
# 100,096-token slot, prompt under 1,000 tokens, and every failure landing on
# exactly 10,000 -- ~96k of the slot unused while calls died at the ceiling.
DEFAULT_RUNAWAY_CEILING = 32000

# How long one call may take before the client gives up on it (issue #31).
# max_tokens is the runaway bound; the timeout must never be the tighter one.
# The SDK's default was 600 s for every call, which a legitimate answer
# outruns: the slowest calls in the llama.cpp logs (2026-10-03, every call of
# 500+ tokens since the last restart) decoded at 36 tok/s on the R9700 and
# 49 on the 4070 under a full pool, so CHUNK_MAX_TOKENS' 32,000 alone needs
# ~15 minutes and B1/B2's 124,000 (clamped to the slot) far more. Sized from
# a floor well under the slowest measured speed, because a request also
# waits in the server's queue when every slot of its backend is busy.
FLOOR_DECODE_TOK_S = 20
FLOOR_PREFILL_TOK_S = 200     # measured 1,500+ tok/s; a cold slot is slower
TIMEOUT_SLACK_SECONDS = 120   # connection, a model still loading
CONNECT_TIMEOUT = 10


def call_timeout(prompt: str, system: str, max_tokens: int) -> float:
    """Seconds one chat call may run: time to read the prompt and generate
    max_tokens at the slowest plausible speed, plus slack."""
    prompt_tokens = (len(prompt or "") + len(system or "")) / CHARS_PER_TOKEN
    return TIMEOUT_SLACK_SECONDS + prompt_tokens / FLOOR_PREFILL_TOK_S + max_tokens / FLOOR_DECODE_TOK_S


# A call that could not reach its server (a container restarting after an OOM
# or a force-stop) waits this much more on each retry. The SDK used to back
# off for it; without that, every retry failed against the same restart.
CONNECTION_BACKOFF_SECONDS = 5


# Held back from the slot for the prompt's own growth (a rolling tail, a
# character list that grows with a series) and for tokenizer estimate error.
OUTPUT_MARGIN_TOKENS = 4000

# Rough bytes-per-token for English prose with this vocab. Only used to keep
# max_tokens inside the slot, so an estimate is fine -- OUTPUT_MARGIN_TOKENS
# absorbs the error, and being wrong low simply leaves more headroom.
CHARS_PER_TOKEN = 3.5


def slot_size(model: str = None, base_url: str = None) -> int | None:
    """The per-request context of `model`'s preset, or None if unknown.

    This is ctx_per_slot, not ctx-size: llama.cpp divides the total KV
    allocation by `parallel`, so the headline number in the config is not
    what a single request gets. See list_presets.
    """
    try:
        for preset in list_presets(base_url):
            if preset["id"] == (model or DEFAULT_MODEL):
                return preset.get("ctx_per_slot")
    except Exception:
        return None
    return None


def resolve_max_tokens(prompt: str, model: str = None, ceiling: int = None,
                       base_url: str = None) -> int:
    """How many tokens this call may generate.

    `ceiling` is the stage's own latency tolerance -- one call of B1 per book
    can afford minutes, one of hundreds of chunking calls cannot. The slot is
    the hard limit: a max_tokens larger than the slot can serve after the
    prompt is not generous, it is a guaranteed context-exceeded error. That is
    not hypothetical -- CLUSTER_MAX_TOKENS is 124,000, which fits its 256k
    slot but is impossible on a 60,160 one, so B1 run on a many-worker preset
    would fail every call before generating a token.

    Returns the smaller of the two, never below MIN_OUTPUT_TOKENS: a budget
    too small to hold any useful answer should fail loudly on the response,
    not be quietly clamped to something unusable.
    """
    ceiling = DEFAULT_RUNAWAY_CEILING if ceiling is None else ceiling
    slot = slot_size(model, base_url)
    if not slot:
        return ceiling
    room = slot - int(len(prompt) / CHARS_PER_TOKEN) - OUTPUT_MARGIN_TOKENS
    return max(MIN_OUTPUT_TOKENS, min(ceiling, room))


MIN_OUTPUT_TOKENS = 512


class ModelNotServedError(RuntimeError):
    """A configured preset name does not exist on the router."""


_served_cache: dict = {}


def assert_model_available(model: str, base_url: str = None) -> None:
    """Raise if `model` is not a preset the router serves.

    Exists because a stale preset name is indistinguishable from a flaky
    server at the call site: both surface as a failed request, both burn
    every retry, and both end in a silent fallback. The difference is that
    one will never succeed, no matter how many times it is retried or how
    long the user waits.

    Cached per (base_url, name) for the process lifetime -- a name that
    resolves once will not stop existing mid-run, and a name that does not
    resolve should fail on every attempt rather than re-query per retry.
    Never blocks the call on a lookup failure: if the model list itself
    cannot be fetched, that is the server being unreachable, which the
    normal error path already reports properly.
    """
    if not base_url:
        require_backend()       # a stage starts by asking: no LLM here says so at once (#25)
    key = (base_url, model)
    if not model or _served_cache.get(key):
        return
    try:
        served = {p["id"] for p in list_presets(base_url)}
    except Exception:
        return
    if model in served:
        _served_cache[key] = True
        return
    close = [s for s in served if model.split(" - ")[0] in s]
    hint = f" Did you mean one of: {close}?" if close else f" Served: {sorted(served)}"
    raise ModelNotServedError(f"The router does not serve a model named {model!r}.{hint}")


# -- force-stop ---------------------------------------------------------------
# Bumped by abort_inflight(). A chat_with_retry that started under an older
# value raises Aborted instead of retrying or returning None. Without this a
# force-stop only killed the requests in flight: each call retried against the
# restarting container, the job carried on once it was back, and a call whose
# retries all failed returned None -- which Phase B2 read as "the model could
# not answer" and wrote a mechanical fallback page for, stamped as finished
# (found live, 2026-10-02: Claudia and Renatus).
_abort_generation = 0
_abort_lock = threading.Lock()


class Aborted(RuntimeError):
    """The LLM was force-stopped while this call was running or retrying."""


def abort_inflight() -> None:
    global _abort_generation
    with _abort_lock:
        _abort_generation += 1


class Rejected(Exception):
    """Raised by a chat_with_retry parse_fn to reject a well-formed answer FOR
    A REASON (it named the character, it says another age...). The reason is
    what the log shows -- a raw snippet cut at 200 characters showed only the
    answer's first fields, never the one that failed (2026-10-09)."""


def chat_with_retry(prompt: str, max_tokens: int, max_retries: int, label: str, parse_fn,
                    stop_on_truncation: bool = False, outcome: dict = None, **chat_kwargs):
    """chat() + parse_fn(response), retried on a parse failure or transient
    API error -- except a context-exceeded error, which means the prompt
    itself is too large for the model's context window and retrying the
    exact same prompt will just fail the same way again, so it's surfaced
    to the user immediately (clear feedback on *why*) instead of silently
    burning through every retry first. Returns parse_fn's result, or None
    if every attempt failed.

    `stop_on_truncation`: an answer that hit the max_tokens cap AND did not
    parse is not retried -- the same prompt runs away the same way, at the
    full cap each time (issue #80: ~5 minutes per attempt on a rewrite batch).
    `outcome` (a dict, if given) then gets "truncated": True, so the caller
    can change the request instead (the rewrite pass splits the batch). It
    also gets "error": why the last attempt failed, in words, so a caller that
    gives up can say why (the rewrite pass said only "part of them failed").
    """
    def failed(note):
        if outcome is not None:
            outcome["error"] = note.strip()

    # Before spending retries: a name the router does not serve can never
    # succeed, and the resulting silent fallback is far more expensive to
    # diagnose than a loud failure here.
    #
    # `or DEFAULT_MODEL` is the whole point. chat() defaults its `model`
    # argument to DEFAULT_MODEL, so a caller that names no preset is still
    # asking for a specific one -- and passing the bare None straight through
    # meant the guard returned immediately and never checked the name almost
    # every stage actually uses. Found live: DEFAULT_MODEL was left pointing
    # at a preset that had been renamed, and instead of one loud
    # ModelNotServedError, every orphan-speaker inference failed
    # individually and reported itself as "every retry returned an invalid
    # response" -- a config error wearing the costume of a model that could
    # not make up its mind.
    assert_model_available(chat_kwargs.get("model") or DEFAULT_MODEL, chat_kwargs.get("base_url"))

    # The caller's max_tokens is a CEILING (its own latency tolerance), not
    # the budget. The budget is whatever the slot can actually serve after
    # this prompt -- see resolve_max_tokens for why a ceiling larger than the
    # slot is a guaranteed failure rather than generosity.
    max_tokens = resolve_max_tokens(
        prompt, chat_kwargs.get("model"), ceiling=max_tokens,
        base_url=chat_kwargs.get("base_url"),
    )

    generation = _abort_generation
    for attempt in range(max_retries):
        if _abort_generation != generation:
            raise Aborted(f"{label}: the LLM was force-stopped")
        _last_call.hit_cap = False
        try:
            response = chat(prompt, max_tokens=max_tokens, label=label, **chat_kwargs)
        except APIError as e:
            if _abort_generation != generation:
                raise Aborted(f"{label}: the LLM was force-stopped") from e
            if is_context_exceeded_error(e):
                note = f"  {label}: prompt too large for the model's context window ({len(prompt)} chars) -- {e}"
                failed(note)
                if chat_kwargs.get("progress_callback"):
                    chat_kwargs["progress_callback"]({"message": note, "api_error": True})
                else:
                    print(note)
                return None
            note = f"  {label}: API error on attempt {attempt + 1}/{max_retries}: {e!r}"
            failed(note)
            if chat_kwargs.get("progress_callback"):
                chat_kwargs["progress_callback"]({"message": note, "api_error": True})
            else:
                print(note)
            if isinstance(e, APIConnectionError) and attempt + 1 < max_retries:
                time.sleep(CONNECTION_BACKOFF_SECONDS * (attempt + 1))
            continue
        truncated = bool(getattr(_last_call, "hit_cap", False))
        try:
            parsed = parse_fn(response)
        except Rejected as e:
            note = f"  {label}: answer rejected on attempt {attempt + 1}/{max_retries} -- {e}"
            failed(note)
            if chat_kwargs.get("progress_callback"):
                chat_kwargs["progress_callback"]({"message": note, "parse_failure": True})
            else:
                print(note)
            continue
        if parsed is not None:
            return parsed
        if truncated and stop_on_truncation:
            note = (f"  {label}: the answer ran to the {max_tokens}-token cap with nothing usable in it -- "
                    f"not retried unchanged")
            failed(note)
            if chat_kwargs.get("progress_callback"):
                chat_kwargs["progress_callback"]({"message": note, "parse_failure": True})
            else:
                print(note)
            if outcome is not None:
                outcome["truncated"] = True
            return None
        # A parse failure used to be completely silent: the response was
        # discarded, the attempt retried, and the only visible consequence
        # was a stage giving up much later (scene chunking splitting a chunk
        # in half, B1 falling back to one cluster per note). With
        # finish_reason now distinguishing truncation, everything reaching
        # here is a CONTENT problem -- a preamble, prose instead of JSON, a
        # refusal -- and the response is the only evidence of which. Log a
        # bounded snippet so the next occurrence is diagnosable instead of
        # being reconstructed from downstream symptoms.
        snippet = " ".join((response or "").split())[:200] or "(empty response)"
        note = (f"  {label}: response did not parse on attempt "
                f"{attempt + 1}/{max_retries} -- {snippet}")
        failed(note)
        if chat_kwargs.get("progress_callback"):
            chat_kwargs["progress_callback"]({"message": note, "parse_failure": True})
        else:
            print(note)
    return None

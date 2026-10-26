"""The project's LLM setup: which cards run the audiobook's model, how many
workers each one runs, and the one context size every worker gets.

The audiobook has one LLM container per GPU (lib/cards.py; llm-4070 and
llm-r9700 on the development machine), each a llama.cpp router that loads
`<presets folder>/active-<card>.ini`
when it STARTS -- it has no reload. That file is a symlink:

    active-4070.ini -> presets-4070.ini           hand-kept starting point
    active-4070.ini -> custom/presets-4070.ini    written here from a setup

Workers' cards (other machines lending theirs, lib/worker_setup.py) are listed
and stored beside this machine's, keyed `<worker host:port>/<service>`; their
presets and containers are the worker's own, so Apply sends their part there.

A setup is stored per project (manifest key `llm`, see projects.defaults) and
applied by writing the custom files, repointing the links, enabling or
disabling each card's entry in endpoints.json, and recreating every container
whose preset changed. An empty setup means the starting files -- that is
what Reset restores. Loading a project applies its setup (server.load_project).

ONE context size for every worker on every card, deliberately. A call is
budgeted against the SMALLEST slot in the pool (llm.list_presets), because the
budget has to fit wherever the call lands; a bigger slot on one card would be
paid for in VRAM and never used.

VRAM is the user's call, not refused here: the popup shows an estimate per
card next to what that card already holds, and Apply loads the model on every
enabled card and reports what it really took.
"""
import os
import time
from pathlib import Path

import httpx

import cards
import endpoints
import fileio
import llm
import projects
import resource_monitor
import tts_mounts
import worker_setup

# The LLM workers' preset folder: AUDIOBOOK_LLM_PRESETS (the install's, mounted
# into the server's container), else the managed stack's llm/, else none.
LLM_DIR = (Path(os.environ["AUDIOBOOK_LLM_PRESETS"]) if (os.environ.get("AUDIOBOOK_LLM_PRESETS") or "").strip()
           else tts_mounts.TTS_ROOT / "llm" if tts_mounts.TTS_ROOT is not None else None)
CUSTOM_DIR = LLM_DIR / "custom" if LLM_DIR is not None else None

# What a card's LLM holds, in MiB:
#     fixed + per_1k * (workers * ctx_per_worker / 1000) + per_worker * workers
# Least-squares fit over real loads on 2026-10-01 -- Gemma 4 12B QAT Q4_K_XL
# with its MTP draft, q8_0 KV cache, flash attention -- five configurations on
# the 4070 and six on the R9700, 1 x 40k up to 10 x 60k. Every one landed
# within 50 MiB of the fit. Separating the terms took two loads with the same
# total context and different worker counts (2 x 120k vs 6 x 40k): each worker
# costs ~220 MiB on top of its share of the context.
#
# Specific to that model and quant. A different model in the starting files
# makes these wrong, which is why Apply measures and reports the real number.
# The cards (and these coefficients, per vendor) come from the install: lib/cards.py.
CARDS = cards.of("llm")

# The floor is what the pipeline's largest calls need, not a VRAM rule. A
# Phase A unit of 10,000 words is ~14k tokens, plus the cast index (~3k), plus
# a 16k answer ceiling; speaker resolution prompts reach ~21k with 6-10k of
# reasoning on top. Below that those calls fail as context-exceeded instead of
# merely running slower: historically about 80% of calls failed under 45k (the
# user, 2026-10-26), so that is the floor, not ~40k.
MIN_CTX = 45_000
# gemma4.context_length in the GGUF: no single sequence can be longer.
MAX_CTX = 262_144
MAX_WORKERS = 32
CTX_STEP = 1_000

LOAD_TIMEOUT = 180
READY_TIMEOUT = 120


class SetupError(ValueError):
    """A setup that cannot be applied. The message is shown to the user as-is."""


def card(service: str) -> dict:
    for entry in CARDS:
        if entry["service"] == service:
            return entry
    raise SetupError(f"Unknown card {service!r}.")


def _llm_dir() -> Path:
    if LLM_DIR is None:
        raise SetupError("This install has no LLM preset folder (AUDIOBOOK_LLM_PRESETS, or a managed stack's llm/), "
                         "so it has no LLM presets to set up.")
    return LLM_DIR


def _base_path(c: dict) -> Path:
    return _llm_dir() / c["preset"]


def _custom_path(c: dict) -> Path:
    return CUSTOM_DIR / c["preset"]


def _active_link(c: dict) -> Path:
    return _llm_dir() / c["preset"].replace("presets-", "active-", 1)


def _parse_preset(path: Path) -> tuple:
    """(section, [(key, value), ...]) of a one-model llama.cpp preset file.

    Hand-parsed rather than configparser: the order and spelling of the keys
    are kept exactly as the starting file has them, and the file is the
    user's -- nothing here should normalise it.
    """
    section, pairs = None, []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith((";", "#")):
            continue
        if line.startswith("[") and line.endswith("]"):
            if section is not None:
                raise SetupError(f"{path} declares more than one model -- the LLM setup expects exactly one.")
            section = line[1:-1].strip()
            continue
        if "=" in line and section is not None:
            key, value = line.split("=", 1)
            pairs.append((key.strip(), value.strip()))
    if section is None:
        raise SetupError(f"{path} declares no model.")
    return section, pairs


def model_id() -> str:
    """The id the starting files serve. Every card must serve the same one --
    that shared id is what makes them one pool (llm.list_presets). With no
    LLM card of its own (only workers'), the id every install's setup writes."""
    if not CARDS:
        return llm.DEFAULT_MODEL
    ids = {_parse_preset(_base_path(c))[0] for c in CARDS}
    if len(ids) != 1:
        raise SetupError(f"The cards' starting presets serve different models ({', '.join(sorted(ids))}); "
                         f"they must serve the same id to work as one pool.")
    return ids.pop()


def base_setup() -> dict:
    """The setup the starting files describe."""
    cards, ctx = {}, None
    for c in CARDS:
        values = dict(_parse_preset(_base_path(c))[1])
        workers = int(values.get("parallel", 1) or 1)
        total = int(values.get("ctx-size", 0) or 0)
        cards[c["service"]] = {"enabled": True, "workers": workers}
        if ctx is None and total:
            ctx = total // workers
    return {"ctx_per_worker": ctx or MIN_CTX, "cards": cards}


def active_setup() -> dict:
    """What each card's container loads now (its active-<card>.ini, the
    starting file or a custom one): {service: {workers, ctx_per_worker}}. For
    a worker's agent, which reports it to the main machine's popup."""
    out = {}
    for c in CARDS:
        try:
            values = dict(_parse_preset(_active_link(c))[1])
        except (OSError, SetupError):
            continue
        workers = int(values.get("parallel", 1) or 1)
        total = int(values.get("ctx-size", 0) or 0)
        out[c["service"]] = {"workers": workers, "ctx_per_worker": total // workers if total else None}
    return out


def all_cards() -> list:
    """This machine's cards, then every worker's."""
    return [*CARDS, *worker_setup.remote_cards("llm")]


def stored(project_dir) -> dict | None:
    """The project's own setup, or None when it uses the starting files."""
    if project_dir is None:
        return None
    setup = projects.load(project_dir).get("llm") or {}
    return setup if setup.get("cards") else None


def current(project_dir) -> dict:
    """The project's setup on THIS install's cards: an entry stored under
    another machine's service name carries over by vendor (cards.carry_over),
    and a card the project never set up gets the starting file's values.
    A worker's card is in it only once the project stored it: until then the
    worker runs what its own setup chose, and nothing is sent to it."""
    setup = stored(project_dir)
    if setup is None:
        return base_setup()
    base = base_setup()["cards"]
    carried = cards.carry_over("llm", {s: e for s, e in setup["cards"].items() if not worker_setup.is_key(s)})
    remote = {c["service"] for c in worker_setup.remote_cards("llm")}
    return {**setup, "cards": {**{s: carried.get(s, d) for s, d in base.items()},
                               **{s: e for s, e in setup["cards"].items() if s in remote}}}


def validate(setup: dict) -> dict:
    """The setup normalised to exactly the known cards, or SetupError."""
    try:
        ctx = int(setup.get("ctx_per_worker"))
    except (TypeError, ValueError):
        raise SetupError("Context per worker must be a number of tokens.")
    if not MIN_CTX <= ctx <= MAX_CTX:
        raise SetupError(f"Context per worker must be between {MIN_CTX:,} and {MAX_CTX:,} tokens "
                         f"(the model's own limit); got {ctx:,}.")
    given = setup.get("cards") or {}
    known = all_cards()
    unknown = set(given) - {c["service"] for c in known}
    if unknown:
        raise SetupError(f"Unknown card(s): {', '.join(sorted(unknown))}.")
    cards = {}
    for c in known:
        if c.get("worker") and c["service"] not in given:
            continue              # a worker's card the popup did not send: left as the worker has it
        entry = given.get(c["service"]) or {}
        enabled = bool(entry.get("enabled", False))
        try:
            workers = int(entry.get("workers", 1))
        except (TypeError, ValueError):
            raise SetupError(f"{c['label']}: workers must be a whole number.")
        if not 1 <= workers <= MAX_WORKERS:
            raise SetupError(f"{c['label']}: workers must be between 1 and {MAX_WORKERS}.")
        cards[c["service"]] = {"enabled": enabled, "workers": workers}
    if not any(e["enabled"] for e in cards.values()):
        raise SetupError("At least one card has to run the model -- every text stage needs it.")
    return {"ctx_per_worker": ctx, "cards": cards}


def estimate_mib(c: dict, workers: int, ctx_per_worker: int) -> int:
    v = c["vram"]
    return round(v["fixed"] + v["per_1k"] * workers * ctx_per_worker / 1000 + v["per_worker"] * workers)


def render(c: dict, setup: dict) -> str:
    """The card's preset file for `setup`: the starting file's model and every
    one of its settings, with only `parallel` and `ctx-size` replaced.

    Deterministic -- no timestamp, no project name -- so the same setup
    renders the same bytes, and write() can tell which containers actually
    need recreating.
    """
    section, pairs = _parse_preset(_base_path(c))
    workers = setup["cards"][c["service"]]["workers"]
    overrides = {"parallel": str(workers), "ctx-size": str(workers * setup["ctx_per_worker"])}
    lines = [
        f"; Written by AudioHearth's LLM Setup from ../{c['preset']} -- do not edit by hand.",
        f"; {workers} worker(s) x {setup['ctx_per_worker']:,} tokens of context each.",
        f"; Reset in the app points ../{_active_link(c).name} back at the starting file.",
        f"[{section}]",
    ]
    seen = set()
    for key, value in pairs:
        if key in overrides:
            value = overrides[key]
            seen.add(key)
        lines.append(f"{key} = {value}")
    lines.extend(f"{key} = {value}" for key, value in overrides.items() if key not in seen)
    return "\n".join(lines) + "\n"


def _relink(link: Path, target: str) -> None:
    """Point `link` at `target` (relative to the link's directory) atomically.
    Relative, because the containers see this directory at /presets."""
    tmp = link.with_name(link.name + ".tmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(target, tmp)
    os.replace(tmp, link)


def _active_text(c: dict) -> str | None:
    try:
        return _active_link(c).read_text(encoding="utf-8")
    except OSError:
        return None


def _set_enabled(setup: dict | None) -> None:
    """Each card's endpoints.json entry on or off. A card taken out of the
    setup keeps its container -- the router holds no VRAM without a model --
    but the pool stops sending it work. Other entries are left alone."""
    entries = list(endpoints.backends("llm"))
    for c in CARDS:
        enabled = True if setup is None else setup["cards"][c["service"]]["enabled"]
        for entry in entries:
            if entry.get("base_url", "").rstrip("/") == c["url"]:
                entry["enabled"] = enabled
                break
        else:
            entries.append({"base_url": c["url"], "enabled": enabled, "label": f"Audiobook LLM on {c['label']}"})
    endpoints.set_backends("llm", entries)


def write(setup: dict | None) -> list:
    """Make the files say `setup` (None = the starting files), without
    touching any container. Returns the services whose preset changed --
    those need recreating before it takes effect.

    Split from apply() for project loading, which recreates every container
    anyway. Without a managed stack there are no files to write: [].
    """
    if setup is not None:
        worker_setup.set_enabled("llm", setup["cards"])   # workers' cards: this machine's pool only
    if LLM_DIR is None:
        return []
    model_id()   # refuse before writing anything if the cards disagree
    changed = []
    for c in CARDS:
        before = _active_text(c)
        if setup is None:
            target = c["preset"]
        else:
            CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
            fileio.atomic_write_text(_custom_path(c), render(c, setup))
            target = f"{CUSTOM_DIR.name}/{c['preset']}"
        _relink(_active_link(c), target)
        if _active_text(c) != before:
            changed.append(c["service"])
    _set_enabled(setup)
    _forget_cached_presets()
    return changed


def _forget_cached_presets() -> None:
    llm._PRESET_CACHE["key"] = None
    llm._served_cache.clear()


def _root(c: dict) -> str:
    return llm._server_root(c["url"])


def _status(c: dict, model: str) -> dict | None:
    try:
        response = httpx.get(f"{_root(c)}/models", timeout=10)
        response.raise_for_status()
    except httpx.HTTPError:
        return None
    for entry in response.json().get("data", []):
        if entry.get("id") == model:
            return entry.get("status") or {}
    return {}


def _wait_ready(c: dict, model: str, workers: int, ctx: int) -> str | None:
    """None once the card's router serves `model` with exactly this setup's
    arguments, else what is wrong. Checks the arguments, not just that it
    answers: a router that came back with the OLD file means the restart did
    not take, and every later number would describe a setup nobody applied."""
    deadline = time.monotonic() + READY_TIMEOUT
    last = "not answering"
    while time.monotonic() < deadline:
        status = _status(c, model)
        if status is None:
            last = "not answering"
        elif not status:
            last = f"answering, but not serving {model!r}"
        else:
            args = status.get("args") or []
            got = (llm._arg_value(args, "--parallel", "-np"), llm._arg_value(args, "--ctx-size", "-c"))
            if got == (str(workers), str(workers * ctx)):
                return None
            last = f"still running {got[0]} worker(s) / {got[1]} context"
        time.sleep(1)
    return f"{c['label']}: the LLM container is {last} after {READY_TIMEOUT}s."


def _gpu(c: dict) -> dict | None:
    return next((g for g in resource_monitor.query_gpus() if g.get("vendor") == c["vendor"]), None)


def _post(c: dict, path: str, model: str) -> bool:
    try:
        return httpx.post(f"{_root(c)}{path}", json={"model": model}, timeout=60).status_code < 400
    except httpx.HTTPError:
        return False


def measure(c: dict, model: str) -> dict:
    """Load `model` on this card, read what the card gained, unload it.

    The before/after difference of the whole card, so it counts everything
    the load allocated (weights, KV, compute buffers, the draft model) and
    nothing that was already there. Unloaded afterwards: Apply should not
    leave ~12 GB pinned on a card the user may want for something else.
    """
    gpu = _gpu(c)
    before = gpu["used"] if gpu else None
    if not _post(c, "/models/load", model):
        return {"error": "the router refused the load request"}
    deadline = time.monotonic() + LOAD_TIMEOUT
    state, started = None, False
    while time.monotonic() < deadline:
        status = _status(c, model)
        state = None if status is None else status.get("value")
        if state in ("loaded", "failed") or status is None:
            break
        if state == "loading":
            started = True
        elif state == "unloaded" and started:
            break           # a load that failed falls back to "unloaded"
        time.sleep(1)
    result = {}
    if state == "loaded":
        time.sleep(2)
        gpu = _gpu(c)
        if gpu and before is not None:
            result["measured_mib"] = round((gpu["used"] - before) / 2**20)
            result["total_mib"] = round(gpu["total"] / 2**20)
    else:
        result["error"] = ("the model did not load -- most likely it does not fit next to what the card "
                           "already holds. Lower the workers or the context and apply again.")
    _post(c, "/models/unload", model)
    return result


def apply(setup: dict | None, *, measure_load: bool = True) -> dict:
    """Write `setup`, recreate what changed, wait for every enabled card to
    serve it, and (by default) load once per card to measure it. A worker's
    cards in it go to that worker, which does the same there, alongside."""
    from concurrent.futures import ThreadPoolExecutor
    effective = setup or base_setup()
    model = model_id()
    pool = ThreadPoolExecutor(max_workers=1)
    remote = pool.submit(worker_setup.apply_llm, setup, measure_load) if setup else None
    pool.shutdown(wait=False)
    changed = write(setup)
    if changed:
        tts_mounts.recreate_services(changed)
    _forget_cached_presets()

    cards = []
    for c in CARDS:
        entry = effective["cards"][c["service"]]
        out = {"service": c["service"], "label": c["label"], "enabled": entry["enabled"],
               "workers": entry["workers"], "restarted": c["service"] in changed,
               "estimate_mib": estimate_mib(c, entry["workers"], effective["ctx_per_worker"])}
        if not entry["enabled"]:
            # Taken out of the pool: release what it holds, if anything.
            if ((_status(c, model) or {}).get("value")) in llm.RESIDENT_STATES:
                _post(c, "/models/unload", model)
            cards.append(out)
            continue
        problem = _wait_ready(c, model, entry["workers"], effective["ctx_per_worker"])
        if problem:
            out["error"] = problem
        elif measure_load:
            out.update(measure(c, model))
        cards.append(out)
    if remote is not None:
        cards.extend(remote.result())
    _forget_cached_presets()
    return {"model": model, "ctx_per_worker": effective["ctx_per_worker"], "custom": setup is not None,
            "changed": changed, "cards": cards}


def describe(project_dir) -> dict:
    """Everything the LLM Setup popup shows: the project's setup, each card's
    size and what it holds right now, and the numbers to estimate with."""
    setup = current(project_dir)
    own = stored(project_dir)
    gpus = resource_monitor.query_gpus()
    try:
        model = model_id()
        model_error = None
    except (SetupError, OSError) as e:
        model, model_error = None, str(e)
    cards = []
    for c in CARDS:
        entry = setup["cards"].get(c["service"], {"enabled": False, "workers": 1})
        gpu = next((g for g in gpus if g.get("vendor") == c["vendor"]), None)
        status = _status(c, model) if model else None
        cards.append({
            "service": c["service"], "label": c["label"], "vendor": c["vendor"],
            "enabled": entry["enabled"], "workers": entry["workers"],
            "vram": c["vram"],
            "total_mib": round(gpu["total"] / 2**20) if gpu else None,
            "used_mib": round(gpu["used"] / 2**20) if gpu else None,
            # Its own model is resident right now: part of used_mib is OURS,
            # and the popup must not count it as somebody else's.
            "llm_resident": bool(status and status.get("value") in llm.RESIDENT_STATES),
            "reachable": status is not None,
            "measured": ((own or {}).get("measured") or {}).get(c["service"]),
        })
    described = worker_setup.describe()
    for c in worker_setup.remote_cards("llm"):
        now = worker_setup.live(c, described)
        error = (described.get(c["worker"]) or {}).get("error")
        # Not stored by the project yet: what the worker runs now.
        entry = setup["cards"].get(c["service"]) or {"enabled": True, "workers": now.get("workers") or 1}
        cards.append({
            "service": c["service"], "label": c["label"], "vendor": c["vendor"], "worker": c["host"],
            "enabled": entry["enabled"], "workers": entry["workers"], "vram": c["vram"],
            "total_mib": now.get("total_mib"), "used_mib": now.get("used_mib"),
            "llm_resident": bool(now.get("resident")), "reachable": bool(now.get("running")),
            "running_workers": now.get("workers"), "running_ctx": now.get("ctx_per_worker"),
            "error": error, "measured": ((own or {}).get("measured") or {}).get(c["service"]),
            "offline": bool((described.get(c["worker"]) or {}).get("offline")),
        })
    ctx = setup["ctx_per_worker"]
    if own is None and not CARDS:
        # Only workers' cards and nothing stored: the context they run now,
        # not a made-up starting value Apply would shrink them to.
        ctx = next((c["running_ctx"] for c in cards if c.get("running_ctx")), ctx)
    return {"model": model, "model_error": model_error, "custom": own is not None,
            "ctx_per_worker": ctx, "cards": cards,
            "limits": {"min_ctx": MIN_CTX, "max_ctx": MAX_CTX, "max_workers": MAX_WORKERS, "ctx_step": CTX_STEP}}


def summary(project_dir) -> str:
    """One line for the button row."""
    setup = current(project_dir)
    on = [c for c in all_cards() if setup["cards"].get(c["service"], {}).get("enabled")]
    parts = [f"{c['label']}{' on ' + c['host'] if c.get('host') else ''} {setup['cards'][c['service']]['workers']}"
             for c in on]
    total = sum(setup["cards"][c["service"]]["workers"] for c in on)
    return f"{' + '.join(parts)} = {total} worker(s), {setup['ctx_per_worker'] // 1000}k context each"

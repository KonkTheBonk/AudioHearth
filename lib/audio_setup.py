"""The project's TTS and seed-vc setup: which cards run each server, and how
many lines a narration batch holds on each card.

One audio server per kind and GPU, as the install describes them (lib/cards.py).
On the development machine, a pair of each:

    qwen3-tts      4070   :8090   PRIMARY -- the only one that registers and
                                  designs voices; cannot be switched off
    qwen3-tts-amd  R9700  :8094   narration batches beside it
    seed-vc        4070   :8091   emotion-pack characters
    seed-vc-amd    R9700  :8095   emotion-pack characters beside it

Switching a card OFF stops its container, not just its share of the work: an
idle ROCm server still holds ~1.6 GB and keeps the card 3% busy, and the
point of switching a card off is to have it free. ON starts it again.

Stored per project (manifest key `audio`: {"tts": {...}, "seed_vc": {...},
"measured": {...}}) and applied when the project loads, like the LLM setup
(lib/llm_setup.py). Unlike the LLM there is nothing to rewrite in the
servers: lines per batch is the client's own batching (narration), and on/off
is endpoints.json plus the container's state.

A project switched to Breeze TTS 2 (lib/audio_backend.py) runs the third kind,
`breeze`, instead of both of the above -- one server per card, either of which
may be the only one on:

    breeze-tts      4070   :7860
    breeze-tts-amd  R9700  :7861

Only the active backend's servers run: `write` (project load) and
`apply_backend` (the Import step's switch) stop the other backend's, so a Breeze
project leaves no idle Qwen or seed-vc server holding VRAM, and the reverse.
Breeze batching is the server's own (BREEZE_MAX_BATCH / BREEZE_BATCH_CHARS in
ai-tts's compose), so its cards have no lines setting here yet.

Workers' cards (other machines lending theirs, lib/worker_setup.py) are listed
and stored beside this machine's, keyed `<worker host:port>/<service>`, on by
default like a local card. On/off reaches the worker (its agent starts or
stops the container) and this machine's endpoints.json; lines per batch is
this machine's batching, so it needs nothing from the worker. Never measured.

Lines per batch drive VRAM and speed. A batch's cost tracks count x LONGEST
line (batched generation pads to the longest), and narration budgets it at
CHARS_PER_LINE per line -- 12 lines = the 2,400 padded characters it has always
used on the 4070 -- so the setting moves both limits together.
"""
import time
from pathlib import Path

import audio_backend
import breeze_tts
import cards
import endpoints
import narration
import projects
import resource_monitor
import seed_vc
import tts
import tts_mounts
import worker_setup

# The cards come from the install (lib/cards.py: <state>/cards.json, or the
# development machine's 4070 + R9700). Their VRAM coefficients were calibrated
# 2026-10-01 against real batches of ~183-character lines, the model unloaded
# before each size so no reading inherits the last one's allocations:
#   4070 (CUDA):  peak MiB = 4247 + 3.17 x (lines x longest line), 2 to 14 lines,
#                 every point within ~100 MiB of the line.
#   R9700 (ROCm): needs at least the same per-character cost, but its peaks were
#                 erratic -- 16.6 GB at 12 lines, 14.8 GB at 18, 31.5 GB at 24 of
#                 32 -- because ROCm also claims spare memory for kernel
#                 workspaces while it renders. So its estimate is a floor, and
#                 the popup says so (`greedy`).
# seed-vc, one 15-clip emotion pack with the F0 stack (V1_DEFAULTS): 4.1 GB peak
# on the 4070 (50 s), 5.3 GB on the R9700 (91 s). Fixed per pack.
# Breeze: ~7.7 GB per engine, eager (Phase 0, 03-validation.md); a narration
# batch adds to it. `batch` = (lines, characters) of one request, matching the
# server's own BREEZE_MAX_BATCH / BREEZE_BATCH_CHARS, so one request is one
# generate() call there.
CARDS = {kind: cards.of(kind) for kind in ("tts", "seed_vc", "breeze")}
KINDS = tuple(CARDS)
# Breeze's direction cfg: how hard a directed line follows its direction. The
# project's one value (part of every directed chunk's hash, so changing it
# re-renders those lines and nothing else). 4 = upstream's and the Phase 0
# listening test's; above ~5 deliveries get harsh, near 1 there is no guidance
# (floor = breeze_tts.CFG_MIN; a project saved at 1.5 before it reads as 2).
DIRECTION_CFG_DEFAULT = 4.0
DIRECTION_CFG_RANGE = (2.0, 6.0)
LABELS = {"tts": "TTS", "seed_vc": "seed-vc", "breeze": "Breeze TTS"}
# The kinds each audio backend runs; the rest are stopped while it is active.
BACKEND_KINDS = {"qwen": ("tts", "seed_vc"), "breeze": ("breeze",)}


def kinds_for(backend: str) -> tuple:
    return BACKEND_KINDS[audio_backend.validate(backend)]

CHARS_PER_LINE = narration.BATCH_CHAR_BUDGET // narration.BATCH_SIZE   # 200
DEFAULT_LINES = narration.BATCH_SIZE
MIN_LINES, MAX_LINES = 1, 64
# Lines of the measuring batch Apply renders: as long as the budget allows,
# so the batch is a worst case for its line count.
PROBE_TEXT = ("The wind came down off the ridge in long cold sheets, and the lanterns along the wall "
              "swung and guttered while the watchmen pulled their cloaks tight and counted the hours ")[:CHARS_PER_LINE]
START_TIMEOUT = 180


class SetupError(ValueError):
    """A setup that cannot be applied. The message is shown to the user as-is."""


def _kind(kind: str) -> tuple:
    if kind not in CARDS:
        raise SetupError(f"Unknown service {kind!r} -- expected one of {', '.join(KINDS)}.")
    return CARDS[kind]


def all_cards(kind: str) -> list:
    """This machine's cards of `kind`, then every worker's."""
    return [*_kind(kind), *worker_setup.remote_cards(kind)]


def card_for_url(kind: str, url: str) -> dict | None:
    url = (url or "").rstrip("/")
    return next((c for c in _kind(kind) if c["url"] == url), None)


def default_setup(kind: str) -> dict:
    """Every card on, today's batch on each: what a project gets until it
    saves its own."""
    cards = {}
    for c in _kind(kind):
        entry = {"enabled": True}
        if kind == "tts":
            entry["lines"] = DEFAULT_LINES
        cards[c["service"]] = entry
    return {"cards": cards}


def stored(project_dir, kind: str) -> dict | None:
    if project_dir is None:
        return None
    section = (projects.load(project_dir).get("audio") or {}).get(kind) or {}
    return section if section.get("cards") else None


def current(project_dir, kind: str) -> dict:
    """The project's setup for `kind` on THIS install's cards: an entry stored
    under another machine's service name carries over by vendor
    (cards.carry_over), and a card the project never set up gets its default."""
    setup = stored(project_dir, kind)
    defaults = default_setup(kind)
    remote = {}
    for c in worker_setup.remote_cards(kind):
        remote[c["service"]] = {"enabled": True, **({"lines": DEFAULT_LINES} if kind == "tts" else {})}
        if setup is not None and c["service"] in setup["cards"]:
            remote[c["service"]] = setup["cards"][c["service"]]
    if setup is None:
        return {**defaults, "cards": {**defaults["cards"], **remote}}
    carried = cards.carry_over(kind, {s: e for s, e in setup["cards"].items() if not worker_setup.is_key(s)})
    return {**setup, "cards": {**{s: carried.get(s, d) for s, d in defaults["cards"].items()}, **remote}}


def validate(kind: str, setup: dict) -> dict:
    cards = all_cards(kind)
    given = (setup or {}).get("cards") or {}
    unknown = set(given) - {c["service"] for c in cards}
    if unknown:
        raise SetupError(f"Unknown card(s): {', '.join(sorted(unknown))}.")
    out = {}
    for c in cards:
        if c.get("worker") and c["service"] not in given:
            continue              # a worker's card the popup did not send: left as it is
        entry = given.get(c["service"]) or {}
        enabled = True if c["primary"] else bool(entry.get("enabled", False))
        normalised = {"enabled": enabled}
        if kind == "tts":
            try:
                lines = int(entry.get("lines", DEFAULT_LINES))
            except (TypeError, ValueError):
                raise SetupError(f"{c['label']}: lines per batch must be a whole number.")
            if not MIN_LINES <= lines <= MAX_LINES:
                raise SetupError(f"{c['label']}: lines per batch must be between {MIN_LINES} and {MAX_LINES}.")
            normalised["lines"] = lines
        out[c["service"]] = normalised
    if not any(e["enabled"] for e in out.values()):
        raise SetupError(f"At least one card has to run {LABELS[kind]}.")
    result = {"cards": out}
    if kind == "breeze":
        try:
            cfg = float((setup or {}).get("direction_cfg", DIRECTION_CFG_DEFAULT))
        except (TypeError, ValueError):
            raise SetupError("The direction cfg must be a number.")
        lo, hi = DIRECTION_CFG_RANGE
        if not lo <= cfg <= hi:
            raise SetupError(f"The direction cfg must be between {lo} and {hi}.")
        result["direction_cfg"] = round(cfg, 2)
    return result


def estimate_mib(kind: str, c: dict, entry: dict) -> int:
    v = c["vram"]
    if kind == "tts":
        return round(v["fixed"] + v["per_char"] * entry["lines"] * CHARS_PER_LINE)
    return v["fixed"]


def batch_limits(project_dir=None) -> dict:
    """{server url: (max lines, padded-character budget)} for narration.

    Read at call time from the loaded project, so a narration run uses the
    setup that is current when it starts. A server the setup does not know
    (a LAN backend added by hand) gets narration's own defaults."""
    if project_dir is None:
        project_dir = projects.active_project()
    setup = current(project_dir, "tts")
    out = {}
    for c in CARDS["tts"]:
        lines = (setup["cards"].get(c["service"]) or {}).get("lines", DEFAULT_LINES)
        out[c["url"]] = (lines, lines * CHARS_PER_LINE)
    for c in CARDS["breeze"]:
        out[c["url"]] = c["batch"]
    for c in worker_setup.remote_cards("tts"):
        lines = (setup["cards"].get(c["service"]) or {}).get("lines", DEFAULT_LINES)
        out[c["url"]] = (lines, lines * CHARS_PER_LINE)
    for c in worker_setup.remote_cards("breeze"):
        out[c["url"]] = c["batch"]     # the worker's own server batches to these
    return out


def direction_cfg(project_dir=None) -> float:
    """The loaded project's Breeze direction cfg (TTS Setup in Breeze mode)."""
    if project_dir is None:
        project_dir = projects.active_project()
    value = float(current(project_dir, "breeze").get("direction_cfg", DIRECTION_CFG_DEFAULT))
    return max(DIRECTION_CFG_RANGE[0], value)


# -- applying ------------------------------------------------------------------


def _set_endpoints(kind: str, setup: dict) -> None:
    """The service's endpoints.json list = the enabled cards, in card order
    (primary first), followed by any entry the setup does not own."""
    owned = {c["url"] for c in CARDS[kind]}
    others = [b for b in endpoints.backends(kind) if b.get("base_url", "").rstrip("/") not in owned]
    mine = [{"base_url": c["url"], "enabled": setup["cards"][c["service"]]["enabled"],
             "label": f"{c['service']} on {c['label']}"} for c in CARDS[kind]]
    endpoints.set_backends(kind, mine + others)
    worker_setup.set_enabled(kind, setup["cards"])


def services_to_run(setups: dict) -> tuple:
    """(services to have running, services to have stopped) across both kinds."""
    run, stop = [], []
    for kind, setup in setups.items():
        for c in CARDS[kind]:
            (run if setup["cards"][c["service"]]["enabled"] else stop).append(c["service"])
    return run, stop


def write(project_dir) -> tuple:
    """Point endpoints.json at the project's setup for every kind, touching no
    container. Returns (services to run, services to stop) for the caller --
    project loading feeds these to the container recreate it does anyway.

    Only the project's backend's kinds run; every server of the other
    backend is in the stop list."""
    setups = {kind: current(project_dir, kind) for kind in KINDS}
    for kind, setup in setups.items():
        _set_endpoints(kind, setup)
    active = kinds_for(audio_backend.active(project_dir))
    run, stop = services_to_run({k: s for k, s in setups.items() if k in active})
    stop += [c["service"] for k in KINDS if k not in active for c in CARDS[k]]
    return run, stop


def worker_results(project_dir, only: str = None) -> list:
    """The workers' audio servers as the project wants them: the active
    backend's on/off per its setup, the other backend's stopped (`only`: on
    that one worker). One result per card (worker_setup.apply_services)."""
    active = kinds_for(audio_backend.active(project_dir))
    results = []
    for kind in KINDS:
        results += worker_setup.apply_services(kind, current(project_dir, kind)["cards"], run=kind in active, only=only)
    return results


def push_workers(project_dir) -> list:
    """worker_results, as the problems worth showing: [] when every worker did
    as asked, is offline, or there are none (worker_setup.summarize)."""
    return worker_setup.summarize(worker_results(project_dir))


def apply_backend(project_dir) -> dict:
    """Bring the containers in line with the project's backend, after the
    Import step's switch: the other backend's servers stopped, this one's
    enabled cards started. Returns {"started": [...], "stopped": [...]}; does
    not wait for a started server to finish loading."""
    run, stop = write(project_dir)
    running = {c["service"] for k in KINDS for c in CARDS[k] if _running(c)}
    to_stop = [s for s in stop if s in running]
    to_start = [s for s in run if s not in running]
    if to_stop:
        tts_mounts.stop_services(to_stop)
    if to_start:
        tts_mounts.start_services(to_start)
    return {"started": to_start, "stopped": to_stop, "workers": push_workers(project_dir)}


def _running(c: dict) -> bool:
    try:
        if c["kind"] == "tts":
            return tts.is_available(c["url"])
        if c["kind"] == "breeze":
            return breeze_tts.is_available(c["url"])
        return seed_vc.is_available(c["url"])
    except Exception:
        return False


def _wait_running(c: dict) -> bool:
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if _running(c):
            return True
        time.sleep(2)
    return False


def _gpu_used(vendor: str) -> int | None:
    gpu = next((g for g in resource_monitor.query_gpus() if g.get("vendor") == vendor), None)
    return round(gpu["used"] / 2**20) if gpu else None


def _probe_tts(c: dict, lines: int) -> dict:
    """Render one worst-case batch for this line count and report the card's
    peak while it ran. Real audio, written under _dry_run/ and removed."""
    import threading

    voices = [v["name"] for v in tts.list_voices(base_url=c["url"])]
    if not voices:
        return {"note": "no voices registered yet -- nothing to measure with"}
    try:
        tts.unload(base_url=c["url"])
        tts.require_model("base", base_url=c["url"])
    except tts.TTSError as e:
        return {"error": str(e)}
    time.sleep(2)
    base = _gpu_used(c["vendor"])
    peak, stop = [base or 0], threading.Event()

    def sample():
        while not stop.is_set():
            used = _gpu_used(c["vendor"])
            if used is not None:
                peak[0] = max(peak[0], used)
            time.sleep(0.2)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    prefix = f"_dry_run/_setup_probe/{c['service']}"
    started = time.monotonic()
    try:
        tts.synthesize(text=[PROBE_TEXT] * lines, voice=voices[0], output_path=prefix, seed=1,
                       temperature=narration.TEMPERATURE_DEFAULT, max_new_tokens=narration._token_cap(PROBE_TEXT),
                       base_url=c["url"])
        result = {"peak_mib": peak[0] - base if base is not None else None,
                  "seconds": round(time.monotonic() - started, 1)}
    except tts.TTSError as e:
        result = {"error": ("out of memory at this batch size -- lower the lines per batch"
                            if narration._is_oom_error(str(e)) else str(e))}
        # Apply must not hand back a card whose server is still coming up.
        if tts.is_restarting(str(e)) and not tts.wait_for_restart(base_url=c["url"]):
            result["error"] += " (the TTS server restarted to release the memory and has not come back)"
    finally:
        stop.set()
        sampler.join()
        probe_dir = narration._mount_root("qwen") / Path(prefix).parent
        for clip in probe_dir.glob(f"{c['service']}*.wav"):
            clip.unlink(missing_ok=True)
        try:
            tts.unload(base_url=c["url"])
        except tts.TTSError:
            pass
    if "seconds" in result:
        result["lines_per_second"] = round(lines / result["seconds"], 2) if result["seconds"] else None
    return result


def apply(project_dir, kind: str, setup: dict | None, *, measure: bool = True) -> dict:
    """Make `kind` run as `setup` says (None = the defaults): endpoints.json,
    containers started or stopped, and for TTS one measuring batch per card.

    Does NOT save -- the caller stores the setup with what was measured."""
    effective = setup or default_setup(kind)
    _set_endpoints(kind, effective)
    if kind not in kinds_for(audio_backend.active(project_dir)):
        # The other backend's setup: kept for when the project switches back,
        # but its servers stay down while this backend is active.
        return {"kind": kind, "custom": setup is not None, "inactive": True,
                "cards": [{"service": c["service"], "label": c["label"],
                           "enabled": effective["cards"][c["service"]]["enabled"]} for c in CARDS[kind]]}
    to_start = [c for c in CARDS[kind] if effective["cards"][c["service"]]["enabled"] and not _running(c)]
    to_stop = [c["service"] for c in CARDS[kind] if not effective["cards"][c["service"]]["enabled"]]
    if to_stop:
        tts_mounts.stop_services(to_stop)
    if to_start:
        tts_mounts.start_services([c["service"] for c in to_start])
    remote = worker_setup.apply_services(kind, effective["cards"])

    if measure and kind == "tts":
        # Nothing else may hold the cards while a worst case is measured.
        resource_monitor.wait_until_llm_unloaded()
        for unload in (seed_vc.unload_all, tts.unload_all):
            try:
                unload()
            except Exception:
                pass

    cards = []
    for c in CARDS[kind]:
        entry = effective["cards"][c["service"]]
        out = {"service": c["service"], "label": c["label"], "enabled": entry["enabled"],
               "started": c in to_start, "stopped": c["service"] in to_stop,
               "estimate_mib": estimate_mib(kind, c, entry) if entry["enabled"] else 0}
        if kind == "tts":
            out["lines"] = entry["lines"]
        if entry["enabled"]:
            if not _wait_running(c):
                out["error"] = f"the {c['service']} container did not come up within {START_TIMEOUT}s"
            elif measure and kind == "tts":
                out.update(_probe_tts(c, entry["lines"]))
        cards.append(out)
    for r in remote:
        entry = effective["cards"][r["service"]]
        cards.append({**r, **({"lines": entry["lines"]} if kind == "tts" else {}),
                      **({"note": "on a worker -- not measured"} if kind == "tts" and entry["enabled"] else {})})
    return {"kind": kind, "custom": setup is not None, "cards": cards}


# -- describing ----------------------------------------------------------------


def _model_resident(kind: str, c: dict) -> bool:
    try:
        if kind == "tts":
            return bool(tts.loaded_model(c["url"]))
        if kind == "breeze":
            return bool(breeze_tts.loaded_model(c["url"]))
        health = seed_vc.health(c["url"])
        return bool(health.get("loaded_v1") or health.get("loaded_v2") or health.get("loaded"))
    except Exception:
        return False


def describe(project_dir, kind: str) -> dict:
    setup = current(project_dir, kind)
    own = stored(project_dir, kind)
    measured = ((projects.load(project_dir).get("audio") or {}).get("measured") or {}) if project_dir else {}
    gpus = resource_monitor.query_gpus()
    cards = []
    for c in CARDS[kind]:
        entry = setup["cards"].get(c["service"]) or {"enabled": c["primary"]}
        gpu = next((g for g in gpus if g.get("vendor") == c["vendor"]), None)
        running = _running(c)
        cards.append({
            "service": c["service"], "label": c["label"], "vendor": c["vendor"],
            "primary": c["primary"], "greedy": c["greedy"], "vram": c["vram"],
            "enabled": entry["enabled"], "lines": entry.get("lines"),
            "running": running,
            # Its own model is loaded right now: that share of used_mib is
            # this server's, not somebody else's.
            "resident": running and _model_resident(kind, c),
            "total_mib": round(gpu["total"] / 2**20) if gpu else None,
            "used_mib": round(gpu["used"] / 2**20) if gpu else None,
            "measured": measured.get(c["service"]),
        })
    described = worker_setup.describe()
    for c in worker_setup.remote_cards(kind):
        now = worker_setup.live(c, described)
        entry = setup["cards"].get(c["service"]) or {"enabled": True}
        cards.append({
            "service": c["service"], "label": c["label"], "vendor": c["vendor"], "worker": c["host"],
            "primary": False, "greedy": c["greedy"], "vram": c["vram"],
            "enabled": entry["enabled"], "lines": entry.get("lines"),
            "running": bool(now.get("running")), "resident": False,
            "total_mib": now.get("total_mib"), "used_mib": now.get("used_mib"),
            "error": (described.get(c["worker"]) or {}).get("error"), "measured": None,
            "offline": bool((described.get(c["worker"]) or {}).get("offline")),
        })
    out = {"kind": kind, "label": LABELS[kind], "custom": own is not None, "cards": cards,
           "limits": {"min_lines": MIN_LINES, "max_lines": MAX_LINES, "chars_per_line": CHARS_PER_LINE}}
    if kind == "breeze":
        out["direction_cfg"] = setup.get("direction_cfg", DIRECTION_CFG_DEFAULT)
        out["direction_cfg_default"] = DIRECTION_CFG_DEFAULT
        out["direction_cfg_range"] = DIRECTION_CFG_RANGE
    return out


def summary(project_dir, kind: str) -> str:
    setup = current(project_dir, kind)
    parts = []
    for c in all_cards(kind):
        entry = setup["cards"].get(c["service"]) or {}
        label = f"{c['label']} on {c['host']}" if c.get("host") else c["label"]
        if entry.get("enabled"):
            parts.append(f"{label} ({entry['lines']} lines/batch)" if kind == "tts" else label)
    text = " + ".join(parts) if parts else "no card"
    if kind == "breeze":
        text += f", direction cfg {setup.get('direction_cfg', DIRECTION_CFG_DEFAULT):g}"
    return text

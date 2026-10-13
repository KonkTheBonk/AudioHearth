"""A worker's cards in this project's LLM and TTS Setup (local/Worker_Plan.md).

The setup popups list every worker's cards beside this machine's own, and a
project stores them like its own cards, under a key that names the worker:

    "192.168.50.128:8700/llm-nvidia0"     <worker host:port>/<its service>

(two workers both have an llm-nvidia0). What the user chooses is sent to the
worker's agent (web/worker_agent.py: /setup, /setup/llm, /setup/services),
which applies it to its own install with the code a studio runs for its own
cards. Here, only endpoints.json changes: a worker server that is off leaves
this machine's pools.

A worker that does not answer keeps what it has and is reported card by card;
it never fails the setup of the cards that did answer.
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx

import cards
import endpoints
import workers

DESCRIBE_TIMEOUT = 6
# A worker's LLM apply recreates its containers, waits for each card and
# loads once to measure: minutes, like the local one.
APPLY_TIMEOUT = httpx.Timeout(connect=5.0, read=900.0, write=30.0, pool=30.0)


def key(worker: dict, service: str) -> str:
    return f"{urlparse(worker['address']).netloc}/{service}"


def is_key(name: str) -> bool:
    return "/" in name


def remote_cards(kind: str) -> list:
    """The workers' servers of `kind`, as card entries shaped like
    cards.of(kind)'s, keyed by key(): `worker` (its address), `remote` (the
    service's name on the worker), `host` (the worker's label)."""
    out = []
    for w in workers.load():
        for s in w.get("services") or []:
            if s.get("kind") != kind:
                continue
            vendor = s.get("vendor") if s.get("vendor") in ("nvidia", "amd") else "nvidia"
            entry = {"kind": kind, "service": key(w, s["service"]), "remote": s["service"], "worker": w["address"],
                     "host": w.get("label") or urlparse(w["address"]).hostname,
                     "label": s.get("label") or s["service"], "vendor": vendor,
                     "url": workers.endpoint_url(w, s), "vram": dict(cards.VRAM_COST[(kind, vendor)]),
                     "greedy": vendor == "amd", "primary": False}
            if kind == "breeze":
                entry["batch"] = tuple(s.get("batch") or cards.BREEZE_BATCH[vendor])
            out.append(entry)
    return out


class WorkerOffline(workers.WorkerError):
    """Nothing answers at the worker's address: its computer is off or asleep,
    or Audiobook Studio is not running there in the lending role. Not a
    problem (2026-10-13, the user: a worker that was added and is gone "should
    just show Offline"): its cards read Offline, the pools leave them out (they
    health-check every server), and it is sent the project's setup when it
    answers again (catch_up). Only a worker that answers and refuses is one."""


# Workers that were offline when the project's setup was sent: catch_up sends
# it once each answers again.
_missed = set()
_missed_lock = threading.Lock()
# Called when a worker is first found offline (the server starts its catch-up).
on_missed = None


def _mark(address: str, offline: bool) -> None:
    """A worker that answered -- even with an error, which is reported where
    it happened -- is no longer missing anything catch_up could send."""
    with _missed_lock:
        new = offline and address not in _missed
        (_missed.add if offline else _missed.discard)(address)
    if new and on_missed:
        on_missed()


def missed() -> list:
    with _missed_lock:
        return sorted(_missed)


def answers(address: str) -> bool:
    """Whether a worker agent answers at `address` (its token-free /ping)."""
    try:
        return httpx.get(f"{address.rstrip('/')}/ping", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


def _call(worker: dict, method: str, path: str, payload: dict = None, timeout=DESCRIBE_TIMEOUT) -> dict:
    try:
        r = httpx.request(method, f"{worker['address']}{path}", json=payload, timeout=timeout,
                          headers={"Authorization": f"Bearer {worker['token']}"})
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise WorkerOffline(f"the worker at {worker['address']} is offline")
    except httpx.HTTPError as e:
        raise workers.WorkerError(f"the worker at {worker['address']} did not answer ({e})")
    if r.status_code == 404:
        raise workers.WorkerError(f"the worker at {worker['address']} runs an older Audiobook Studio -- "
                                  f"run setup on it again with the current version")
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text
        raise workers.WorkerError(f"the worker at {worker['address']}: {detail}")
    return r.json()


def describe() -> dict:
    """{worker address: {remote service: what its /setup says}} for every
    worker, asked at once; a worker that does not answer maps to {"error": ...}."""
    ws = workers.load()

    def ask(w):
        try:
            return {"services": {s["service"]: s for s in _call(w, "GET", "/setup")["services"]}}
        except WorkerOffline:
            return {"offline": True}
        except workers.WorkerError as e:
            return {"error": str(e)}
    if not ws:
        return {}
    with ThreadPoolExecutor(max_workers=len(ws)) as pool:
        return dict(zip((w["address"] for w in ws), pool.map(ask, ws)))


def live(card: dict, described: dict) -> dict:
    """What `describe()` knows about one remote card, {} when nothing."""
    return ((described.get(card["worker"]) or {}).get("services") or {}).get(card["remote"]) or {}


def set_enabled(kind: str, setup_cards: dict) -> None:
    """Each worker server `setup_cards` names, in or out of this machine's
    pool (its endpoints.json entry on or off). Others are left alone."""
    by_url = {c["url"]: c for c in remote_cards(kind)}
    entries = list(endpoints.backends(kind))
    touched = False
    for entry in entries:
        c = by_url.get((entry.get("base_url") or "").rstrip("/"))
        if c and c["service"] in setup_cards:
            entry["enabled"] = bool(setup_cards[c["service"]].get("enabled"))
            touched = True
    if touched:
        endpoints.set_backends(kind, entries)


def _by_worker(kind: str, setup_cards: dict) -> dict:
    """{worker address: [(card, entry), ...]} for the remote cards the setup names."""
    out = {}
    for c in remote_cards(kind):
        if c["service"] in setup_cards:
            out.setdefault(c["worker"], []).append((c, setup_cards[c["service"]]))
    return out


def _worker(address: str) -> dict:
    return next(w for w in workers.load() if w["address"] == address)


def apply_llm(setup: dict, measure: bool = True, only: str = None) -> list:
    """Send the setup's worker cards to their workers (`only`: to that one
    worker). One result per card, shaped like llm_setup.apply's: label,
    enabled, workers, restarted, measured_mib / error / offline."""
    groups = {a: pairs for a, pairs in _by_worker("llm", setup["cards"]).items() if only in (None, a)}

    def one(address):
        pairs = groups[address]
        body = {"ctx_per_worker": setup["ctx_per_worker"], "measure": measure,
                "cards": {c["remote"]: {"enabled": e["enabled"], "workers": e["workers"]} for c, e in pairs}}
        try:
            got = {r["service"]: r for r in _call(_worker(address), "POST", "/setup/llm", body, APPLY_TIMEOUT)["cards"]}
            _mark(address, False)
        except WorkerOffline:
            _mark(address, True)
            got = {c["remote"]: {"offline": True} for c, _ in pairs}
        except workers.WorkerError as e:
            _mark(address, False)
            got = {c["remote"]: {"error": str(e)} for c, _ in pairs}
        out = []
        for c, e in pairs:
            r = got.get(c["remote"]) or {"error": "the worker did not report this card"}
            out.append({**{k: v for k, v in r.items() if k in ("restarted", "measured_mib", "total_mib", "error", "offline")},
                        "service": c["service"], "label": f"{c['label']} on {c['host']}", "enabled": e["enabled"],
                        "workers": e["workers"], "worker": address,
                        "estimate_mib": _estimate(c, e["workers"], setup["ctx_per_worker"])})
        return out
    if not groups:
        return []
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        return [r for rs in pool.map(one, groups) for r in rs]


def _estimate(c: dict, workers_: int, ctx: int) -> int:
    v = c["vram"]
    return round(v["fixed"] + v["per_1k"] * workers_ * ctx / 1000 + v["per_worker"] * workers_)


def apply_services(kind: str, setup_cards: dict, run: bool = True, only: str = None) -> list:
    """Start the setup's worker servers of `kind` that are on and stop those
    that are off (all of them when `run` is False: the other audio backend);
    `only`: on that one worker. One result per card: service, label, enabled,
    started/stopped, or error / offline."""
    groups = {a: pairs for a, pairs in _by_worker(kind, setup_cards).items() if only in (None, a)}

    def one(address):
        pairs = groups[address]
        on = [c["remote"] for c, e in pairs if run and e.get("enabled")]
        off = [c["remote"] for c, e in pairs if not (run and e.get("enabled"))]
        offline = False
        try:
            r = _call(_worker(address), "POST", "/setup/services", {"start": on, "stop": off}, APPLY_TIMEOUT)
            error = None
            _mark(address, False)
        except WorkerOffline:
            r, error, offline = {}, None, True
            _mark(address, True)
        except workers.WorkerError as e:
            r, error = {}, str(e)
            _mark(address, False)
        return [{"service": c["service"], "label": f"{c['label']} on {c['host']}", "enabled": bool(e.get("enabled")),
                 "started": c["remote"] in (r.get("started") or []), "stopped": c["remote"] in (r.get("stopped") or []),
                 "worker": address, **({"error": error} if error else {}), **({"offline": True} if offline else {})}
                for c, e in pairs]
    if not groups:
        return []
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        return [r for rs in pool.map(one, groups) for r in rs]


def summarize(results: list) -> list:
    """The real problems among per-card results, one line per distinct error
    with the cards it hit: an offline worker is none, and one worker's error
    used to be repeated for every card and every kind (eight lines for one
    stopped worker, 2026-10-13)."""
    by_error = {}
    for r in results:
        if r.get("error"):
            labels = by_error.setdefault(r["error"], [])
            if r["label"] not in labels:
                labels.append(r["label"])
    return [f"{', '.join(labels)}: {error}" for error, labels in by_error.items()]


# -- the topology (Model servers panel) ---------------------------------------------

def probe(kind: str, url: str, headers: dict = None) -> bool:
    """Whether a model server answers: an LLM's router on /models, an audio
    server on /health."""
    root = url.rstrip("/")
    if kind == "llm":
        root = root[:-3] if root.endswith("/v1") else root
    try:
        r = httpx.get(f"{root}/{'models' if kind == 'llm' else 'health'}", headers=headers or {}, timeout=3)
        return r.status_code < 500
    except httpx.HTTPError:
        return False


def topology(local_cards: dict, gpus: list, llm_inflight: dict) -> dict:
    """This computer and every worker: their cards, the servers on each card,
    whether each answers, is in this machine's pools, and how many requests
    it has in flight (the LLM's counted here; a worker counts its own).

    local_cards: cards.load()'s data (this install's cards.json or BUILTIN)."""
    enabled = {}
    for kind in ("llm", "tts", "seed_vc", "breeze"):
        for b in endpoints.backends(kind):
            enabled[(b.get("base_url") or "").rstrip("/")] = bool(b.get("enabled", True))
    resolved = cards.resolve(local_cards)
    local = [s for kind in cards.KINDS for s in resolved[kind]]
    ws = workers.load()

    def worker_view(w):
        try:
            status = _call(w, "GET", "/status")
        except WorkerOffline:
            return {"offline": True}
        except workers.WorkerError as e:
            return {"error": str(e)}
        try:
            running = {s["service"]: s.get("running") for s in _call(w, "GET", "/setup")["services"]}
        except workers.WorkerError:
            running = {}               # an older worker: no /setup, so no running state
        return {"status": status, "running": running}

    with ThreadPoolExecutor(max_workers=8) as pool:
        up = list(pool.map(lambda s: probe(s["kind"], s["url"]), local))
        views = list(pool.map(worker_view, ws))

    def card_of(label, vendor, total, used):
        return {"label": label, "vendor": vendor, "total_mib": total, "used_mib": used, "services": []}

    here = {}
    for c in local_cards.get("cards") or []:
        gpu = next((g for g in gpus if g.get("vendor") == c["vendor"]), None)
        here[c["id"]] = card_of(c["label"], c["vendor"], round(gpu["total"] / 2**20) if gpu else None,
                                round(gpu["used"] / 2**20) if gpu else None)
    for s, answers in zip(local, up):
        url = s["url"].rstrip("/")
        here[s["card"]]["services"].append({
            "service": s["service"], "kind": s["kind"], "running": answers, "in_pool": enabled.get(url, False),
            "in_flight": llm_inflight.get(url, 0) if s["kind"] == "llm" else None})
    machines = [{"name": "This computer", "address": None, "reachable": True, "cards": list(here.values())}]
    for w, view in zip(ws, views):
        m = {"name": w.get("label") or w["address"], "address": w["address"],
             "reachable": "status" in view, "offline": bool(view.get("offline")), "error": view.get("error"), "cards": []}
        if "status" in view:
            status = view["status"]
            m["in_flight"] = status.get("in_flight", 0)
            by_card = {}
            for s in status.get("services") or []:
                gpu = next((g for g in status.get("gpus") or [] if g.get("vendor") == s.get("vendor")), None)
                card = by_card.setdefault(s.get("card") or s.get("label"), card_of(
                    s.get("label"), s.get("vendor"), round(gpu["total"] / 2**20) if gpu else None,
                    round(gpu["used"] / 2**20) if gpu else None))
                url = workers.endpoint_url(w, s).rstrip("/")
                card["services"].append({
                    "service": s["service"], "kind": s["kind"], "running": view["running"].get(s["service"]),
                    "in_pool": enabled.get(url, False), "in_flight": s.get("in_flight", 0),
                    "served": s.get("served", 0)})
            m["cards"] = list(by_card.values())
        machines.append(m)
    return {"machines": machines}


def test_connection(address: str = None, local_cards: dict = None, expected_kinds=("llm", "tts", "seed_vc", "breeze")) -> dict:
    """An explicit check for the Model servers panel's Test button: how long
    the computer takes to answer, and which of its servers answer.
    address None = this computer (local_cards: cards.load()'s data).
    A server of a kind not in `expected_kinds` (the other audio backend's,
    stopped on purpose) or switched off in the pool is `off`, not a fault."""
    disabled = {(b.get("base_url") or "").rstrip("/") for kind in ("llm", "tts", "seed_vc", "breeze")
                for b in endpoints.backends(kind) if not b.get("enabled", True)}
    import time
    if address is None:
        resolved = cards.resolve(local_cards or {})
        local = [s for kind in cards.KINDS for s in resolved[kind]]

        def one(s):
            t0 = time.monotonic()
            up = probe(s["kind"], s["url"])
            return {"service": s["service"], "ok": up, "ms": round((time.monotonic() - t0) * 1000)}
        with ThreadPoolExecutor(max_workers=8) as pool:
            services = list(pool.map(one, local)) if local else []
        for s, c in zip(services, local):
            s["off"] = c["kind"] not in expected_kinds or c["url"].rstrip("/") in disabled
        return {"ok": all(s["ok"] or s["off"] for s in services), "services": services, "ms": None}
    worker = next((w for w in workers.load() if w["address"] == address), None)
    if worker is None:
        return {"ok": False, "error": f"{address} is not a worker of this studio.", "services": []}
    t0 = time.monotonic()
    try:
        _call(worker, "GET", "/status")
    except workers.WorkerError as e:
        return {"ok": False, "error": str(e), "services": []}
    ms = round((time.monotonic() - t0) * 1000)
    try:
        services = [{"service": s["service"], "kind": s["kind"], "ok": bool(s.get("running"))}
                    for s in _call(worker, "GET", "/setup")["services"]]
    except workers.WorkerError as e:
        return {"ok": False, "ms": ms, "error": f"answers, but could not list its servers: {e}", "services": []}
    for s in services:
        url = f"{worker['address']}/s/{s['service']}"
        s["off"] = s["kind"] not in expected_kinds or url in disabled or f"{url}/v1" in disabled
    return {"ok": all(s["ok"] or s["off"] for s in services), "ms": ms, "services": services}


def emergency_stop(kind: str) -> list:
    """The emergency stop on every worker at once: "llm" recreates their LLM
    servers, "audio" restarts their running audio servers. One entry per
    worker: {worker, restarted} or {worker, error}; never raises."""
    ws = workers.load()

    def one(w):
        try:
            r = _call(w, "POST", "/setup/restart", {"kind": kind}, httpx.Timeout(connect=5.0, read=240.0, write=10.0, pool=10.0))
            return {"worker": w["address"], "restarted": r.get("restarted", [])}
        except workers.WorkerError as e:
            return {"worker": w["address"], "error": str(e)}
    if not ws:
        return []
    with ThreadPoolExecutor(max_workers=len(ws)) as pool:
        return list(pool.map(one, ws))

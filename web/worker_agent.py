"""The worker agent: what a WORKER machine shows the network (local/Worker_Plan.md).

A worker lends its GPUs to another Audiobook Studio on the LAN: its model
servers stay on its own container network, and this agent -- the only thing
published on the LAN -- passes requests to them and keeps a MIRROR of the
files those requests read and write:

    GET  /ping                                   no token: "an Audiobook Studio worker answers here"
    GET  /status                                 its servers, requests in flight, GPU telemetry
    ANY  /s/<service>/<path>                     the request, passed to that model server
    POST /files/have {project, files: [...]}     which of these the mirror lacks (by sha256)
    PUT  /files/<backend>/<tree>/<rel>?project=  one file into the mirror (header x-sha256)
    GET  /files/<backend>/<tree>/<rel>?project=  one file out (a clip a server wrote)
    GET  /setup                                  each server: running, its card's VRAM, an LLM's workers
    POST /setup/llm {ctx_per_worker, cards, measure}   the main machine's LLM Setup for these cards
    POST /setup/services {start: [...], stop: [...]}   audio servers on or off (TTS Setup)

(The project is a query parameter: it may contain slashes itself, and two
free-form path segments in one route cannot be told apart.)

The model servers run with PROJECTS_DIR = the mirror, so a request naming a
project reads and writes `<mirror>/<project>/Data/TTS_Data/<backend>/{Voices,Clips}`
exactly as on the main machine, once the main machine has sent the files.

Every route but /ping needs `Authorization: Bearer <token>` (made by setup,
shown on the worker's screen). Plain HTTP: meant for a home LAN, not the internet.

    WORKER_TOKEN  (or WORKER_TOKEN_FILE)  the token
    WORKER_MIRROR                         the mirror folder (default /mirror)
    WORKER_CARDS                          cards.json: the services and their addresses
    AUDIOBOOK_LLM_PRESETS, AUDIOBOOK_CONTROLLER, AUDIOBOOK_STATE_DIR
                                          what /setup/* changes: the install's LLM presets,
                                          and its containers through the worker app's controller
"""
import hashlib
import hmac
import json
import os
import re
import threading
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

MIRROR = Path(os.environ.get("WORKER_MIRROR", "/mirror"))
CARDS = Path(os.environ.get("WORKER_CARDS", "/state/cards.json"))
BACKENDS = ("Qwen", "Breeze2")
TREES = ("Voices", "Clips")
MAX_FILE = 512 * 1024 * 1024
STARTED = time.time()


def _token() -> str:
    token = os.environ.get("WORKER_TOKEN", "").strip()
    if not token and os.environ.get("WORKER_TOKEN_FILE"):
        token = Path(os.environ["WORKER_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
    if len(token) < 16:
        raise RuntimeError("The worker has no token (WORKER_TOKEN / WORKER_TOKEN_FILE, 16 characters at least).")
    return token


TOKEN = _token()
app = FastAPI(title="Audiobook Studio worker")


def _services() -> dict:
    """{service: {kind, label, vendor, card, url}} from cards.json, read each
    time: setup may have rewritten it."""
    data = json.loads(CARDS.read_text(encoding="utf-8"))
    cards = {c["id"]: c for c in data.get("cards", [])}
    # Requests are passed to a server's ROOT: an LLM's cards.json address ends
    # in /v1 (for the web app), and the main machine adds /v1 itself.
    return {s["service"]: {"kind": s["kind"], "card": s["card"], "label": cards[s["card"]]["label"],
                           "vendor": cards[s["card"]]["vendor"], "url": re.sub(r"/v1$", "", s["url"].rstrip("/")),
                           **({"batch": s["batch"]} if s.get("batch") else {})}
            for s in data.get("services", [])}


# -- auth and bookkeeping --------------------------------------------------------

_lock = threading.Lock()
_in_flight: dict = {}
_served: dict = {}


@app.middleware("http")
async def _require_token(request: Request, call_next):
    if request.url.path != "/ping":
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {TOKEN}".encode()):
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "This worker needs its token (Authorization: Bearer ...)."}, status_code=401)
    return await call_next(request)


@app.get("/ping")
def ping():
    return {"app": "audiobook-worker"}


@app.get("/status")
def status():
    services = _services()
    try:
        import resource_monitor
        gpus = resource_monitor.query_gpus()
    except Exception:          # telemetry is a courtesy; never fail /status for it
        gpus = []
    with _lock:
        flight, served = dict(_in_flight), dict(_served)
    return {"app": "audiobook-worker", "started": STARTED,
            "services": [{"service": name, "path": f"/s/{name}", **{k: v for k, v in s.items() if k != "url"},
                          "in_flight": flight.get(name, 0), "served": served.get(name, 0)}
                         for name, s in services.items()],
            "in_flight": sum(flight.values()), "gpus": gpus}


# -- the proxy -------------------------------------------------------------------

_client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0))
_HOP = {"host", "authorization", "content-length", "connection", "transfer-encoding", "accept-encoding"}


@app.api_route("/s/{service}/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(service: str, path: str, request: Request):
    target = _services().get(service)
    if target is None:
        raise HTTPException(404, f"This worker has no server {service!r}.")
    url = f"{target['url']}/{path}"
    if request.url.query:
        url += f"?{request.url.query}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
    content = await request.body()
    _ensure_named_project(content)
    with _lock:
        _in_flight[service] = _in_flight.get(service, 0) + 1
    try:
        upstream = await _client.send(_client.build_request(request.method, url, headers=headers,
                                                            content=content), stream=True)
    except httpx.HTTPError as e:
        with _lock:
            _in_flight[service] -= 1
        raise HTTPException(502, f"{service} on the worker did not answer: {e}")

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            with _lock:
                _in_flight[service] -= 1
                _served[service] = _served.get(service, 0) + 1

    passed = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP | {"content-encoding"}}
    return StreamingResponse(body(), status_code=upstream.status_code, headers=passed)


# -- the mirror ------------------------------------------------------------------

def _path(project: str, backend: str, tree: str, rel: str) -> Path:
    """A file in the mirror, or 400: only the audio trees of a project inside
    the mirror, never anything outside it."""
    if backend not in BACKENDS or tree not in TREES:
        raise HTTPException(400, f"Unknown tree {backend}/{tree}.")
    for part in (project, rel):
        if not part or part.startswith("/") or "\\" in part or any(p in ("", ".", "..") for p in part.split("/")):
            raise HTTPException(400, f"Not a relative path: {part!r}.")
    base = (MIRROR / project).resolve()
    target = (base / "Data" / "TTS_Data" / backend / tree / rel).resolve()
    if not base.is_relative_to(MIRROR.resolve()) or not target.is_relative_to(base):
        raise HTTPException(400, "Outside the mirror.")
    return target


def _ensure_named_project(content: bytes) -> None:
    """The mirror folder of the project a request names, made before the
    server sees the request. Only uploads made it before: a request that reads
    no file -- a Breeze voice design, the first thing a new project sends --
    reached the server for a project the mirror had never seen and got 400
    "not a project" (2026-10-09)."""
    if not content.startswith(b"{"):
        return
    try:
        project = json.loads(content).get("project")
    except (ValueError, AttributeError):
        return
    if isinstance(project, str) and project:
        _path(project, BACKENDS[0], TREES[0], "x")       # the same 400 for a path outside the mirror
        _ensure_project(project)


def _ensure_project(project: str) -> None:
    """The model servers serve a folder only if it looks like a project: a
    `<name>.absp` beside `Data/`."""
    root = MIRROR / project
    for backend in BACKENDS:                     # project_roots refuses a project without its TTS tree
        for tree in TREES:
            (root / "Data" / "TTS_Data" / backend / tree).mkdir(parents=True, exist_ok=True)
    manifest = root / f"{Path(project).name}.absp"
    if not manifest.exists():
        manifest.write_text(json.dumps({"name": Path(project).name, "worker_mirror": True}), encoding="utf-8")


_hashes: dict = {}


def _sha256(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _hashes:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _hashes[key] = h.hexdigest()
    return _hashes[key]


class FileRef(BaseModel):
    backend: str
    tree: str
    rel: str
    sha256: str


class Have(BaseModel):
    project: str
    files: list[FileRef]


@app.post("/files/have")
def have(req: Have):
    """Indexes (into req.files) of the files the mirror lacks or holds another copy of."""
    missing = [i for i, f in enumerate(req.files)
               if _sha256(_path(req.project, f.backend, f.tree, f.rel)) != f.sha256.lower()]
    return {"missing": missing}


@app.put("/files/{backend}/{tree}/{rel:path}")
async def put_file(backend: str, tree: str, rel: str, project: str, request: Request):
    target = _path(project, backend, tree, rel)
    data = await request.body()
    if len(data) > MAX_FILE:
        raise HTTPException(413, "File too large.")
    want = (request.headers.get("x-sha256") or "").lower()
    if hashlib.sha256(data).hexdigest() != want:
        raise HTTPException(400, "The file does not match its x-sha256.")
    _ensure_project(project)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.part")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return {"stored": rel, "bytes": len(data)}


@app.get("/files/{backend}/{tree}/{rel:path}")
def get_file(backend: str, tree: str, rel: str, project: str):
    target = _path(project, backend, tree, rel)
    if not target.is_file():
        raise HTTPException(404, f"No {tree}/{rel} on the worker.")
    return FileResponse(target, headers={"x-sha256": _sha256(target) or ""})


# -- the main machine's setup ------------------------------------------------------
# The main machine's LLM and TTS Setup list this worker's cards beside its own
# (lib/worker_setup.py) and send here what the user chose. Applied with the
# code a studio runs for its own cards -- lib/llm_setup.py writes the presets in
# <install>/llm, tts_mounts recreates, starts and stops containers through the
# worker app's controller -- imported late: they read the install's state
# folder at import, which only the agent's container has.

_setup_lock = threading.Lock()


def _controls() -> bool:
    return bool((os.environ.get("AUDIOBOOK_CONTROLLER") or "").strip()
                and (os.environ.get("AUDIOBOOK_LLM_PRESETS") or "").strip())


def _require_controls() -> None:
    if not _controls():
        raise HTTPException(501, "This worker was set up by an older Audiobook Studio and cannot change its own "
                                 "servers. Run setup on it again with the current version.")


def _up(s: dict) -> dict:
    """Whether a server answers, and for an LLM whether its model is loaded."""
    try:
        if s["kind"] == "llm":
            r = httpx.get(f"{s['url']}/models", timeout=3)
            r.raise_for_status()
            states = [(m.get("status") or {}).get("value") for m in r.json().get("data", [])]
            return {"running": True, "resident": any(v in ("loaded", "loading") for v in states)}
        r = httpx.get(f"{s['url']}/health", timeout=3)
        return {"running": r.status_code < 500}
    except (httpx.HTTPError, ValueError):
        return {"running": False}


@app.get("/setup")
def setup_state():
    """What the main machine's setup popups show for this worker's cards."""
    from concurrent.futures import ThreadPoolExecutor
    services = _services()
    try:
        import resource_monitor
        gpus = resource_monitor.query_gpus()
    except Exception:          # telemetry is a courtesy, as in /status
        gpus = []
    llm_now = {}
    if _controls():
        try:
            import llm_setup
            llm_now = llm_setup.active_setup()
        except Exception:      # an unreadable preset: the card shows without its numbers
            llm_now = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        states = dict(zip(services, pool.map(_up, services.values())))
    out = []
    for name, s in services.items():
        gpu = next((g for g in gpus if g.get("vendor") == s["vendor"]), None)
        out.append({"service": name, "kind": s["kind"], "card": s["card"], "label": s["label"], "vendor": s["vendor"],
                    "total_mib": round(gpu["total"] / 2**20) if gpu else None,
                    "used_mib": round(gpu["used"] / 2**20) if gpu else None,
                    **states[name], **llm_now.get(name, {})})
    return {"app": "audiobook-worker", "controls": _controls(), "services": out}


class LLMSetup(BaseModel):
    ctx_per_worker: int
    cards: dict
    measure: bool = True


@app.post("/setup/llm")
def setup_llm(req: LLMSetup):
    """The main machine's LLM Setup for this worker's cards: write the presets,
    recreate what changed, wait for each card, and (by default) load once to
    measure -- llm_setup.apply on this install. A card the request leaves out
    keeps its worker count; the context is the project's one size."""
    _require_controls()
    import llm_setup
    if not llm_setup.MIN_CTX <= req.ctx_per_worker <= llm_setup.MAX_CTX:
        raise HTTPException(400, f"Context per worker must be between {llm_setup.MIN_CTX:,} and {llm_setup.MAX_CTX:,}.")
    unknown = set(req.cards) - {c["service"] for c in llm_setup.CARDS}
    if unknown:
        raise HTTPException(400, f"This worker has no LLM {', '.join(sorted(unknown))}.")
    now = llm_setup.active_setup()
    cards = {}
    for c in llm_setup.CARDS:
        entry = req.cards.get(c["service"]) or {}
        try:
            workers = int(entry.get("workers") or (now.get(c["service"]) or {}).get("workers") or 1)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{c['label']}: workers must be a whole number.")
        if not 1 <= workers <= llm_setup.MAX_WORKERS:
            raise HTTPException(400, f"{c['label']}: workers must be between 1 and {llm_setup.MAX_WORKERS}.")
        cards[c["service"]] = {"enabled": bool(entry.get("enabled", True)), "workers": workers}
    if not _setup_lock.acquire(blocking=False):
        raise HTTPException(409, "This worker is already applying a setup.")
    try:
        return llm_setup.apply({"ctx_per_worker": req.ctx_per_worker, "cards": cards}, measure_load=req.measure)
    except (llm_setup.SetupError, RuntimeError, ValueError, OSError) as e:
        raise HTTPException(500, f"The worker could not apply the LLM setup: {e}")
    finally:
        _setup_lock.release()


class Services(BaseModel):
    start: list[str] = []
    stop: list[str] = []


@app.post("/setup/services")
def setup_services(req: Services):
    """Audio servers on or off. Off STOPS the container (an idle server still
    holds VRAM), as a studio does for its own cards (audio_setup). Never an
    LLM -- the main machine takes one out of its pool and the container stays,
    as llm_setup does locally -- and never the agent itself."""
    _require_controls()
    services = _services()
    for name in (*req.start, *req.stop):
        if name not in services or services[name]["kind"] == "llm":
            raise HTTPException(400, f"Not an audio server of this worker: {name!r}.")
    import tts_mounts
    if not _setup_lock.acquire(blocking=False):
        raise HTTPException(409, "This worker is already applying a setup.")
    try:
        _remember_off(req.start, req.stop)
        stop = [n for n in req.stop if _up(services[n])["running"]]
        start = [n for n in req.start if not _up(services[n])["running"]]
        if stop:
            tts_mounts.stop_services(stop)
        if start:
            tts_mounts.start_services(start)
        return {"started": start, "stopped": stop}
    except (RuntimeError, ValueError) as e:
        raise HTTPException(500, f"The worker could not start or stop its servers: {e}")
    finally:
        _setup_lock.release()


def _off_file() -> Path:
    return CARDS.parent / "services.json"


def _remember_off(start: list, stop: list) -> None:
    """What the main machine switched off, kept in the install's state folder:
    the worker app starts every OTHER server (desktop/src/main.js startWorker),
    instead of bringing back what a Breeze project stopped."""
    try:
        off = set(json.loads(_off_file().read_text(encoding="utf-8")).get("off", []))
    except (OSError, ValueError):
        off = set()
    off = (off - set(start)) | set(stop)
    tmp = _off_file().with_suffix(".tmp")
    tmp.write_text(json.dumps({"off": sorted(off)}, indent=1), encoding="utf-8")
    os.replace(tmp, _off_file())


class Restart(BaseModel):
    kind: str          # "llm" | "audio"


@app.post("/setup/restart")
def setup_restart(req: Restart):
    """The main machine's emergency stop, reaching this worker: "llm"
    recreates every LLM server (a call it was answering stops now instead of
    running to its end), "audio" restarts the audio servers that are running
    (a stopped one stays stopped). Whatever was mid-request is simply lost --
    every stage on the main machine is resumable."""
    _require_controls()
    if req.kind not in ("llm", "audio"):
        raise HTTPException(400, "kind must be llm or audio.")
    import tts_mounts
    services = _services()
    if req.kind == "llm":
        names = [n for n, s in services.items() if s["kind"] == "llm"]
    else:
        names = [n for n, s in services.items() if s["kind"] != "llm" and _up(s)["running"]]
    try:
        if req.kind == "llm" and names:
            tts_mounts.recreate_services(names)
        for name in ([] if req.kind == "llm" else names):
            tts_mounts.container_action("restart", name)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(500, f"The worker could not restart its servers: {e}")
    return {"restarted": names}

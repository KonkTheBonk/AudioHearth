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
                           "vendor": cards[s["card"]]["vendor"], "url": re.sub(r"/v1$", "", s["url"].rstrip("/"))}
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
    with _lock:
        _in_flight[service] = _in_flight.get(service, 0) + 1
    try:
        upstream = await _client.send(_client.build_request(request.method, url, headers=headers,
                                                            content=await request.body()), stream=True)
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


def _ensure_project(project: str) -> None:
    """The model servers serve a folder only if it looks like a project: a
    `<name>.absp` beside `Data/`."""
    root = MIRROR / project
    (root / "Data").mkdir(parents=True, exist_ok=True)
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

"""Workers: other machines on the LAN that lend their GPUs (local/Worker_Plan.md).

A worker runs model servers behind one agent (web/worker_agent.py) at an
address like http://192.168.1.20:8700, with a token. Adding it puts one
endpoints.json entry per server it has, through the agent
(`<address>/s/<service>`), and from then on the pipeline's pools use it like
another local card.

Two things differ from a local server, and both are handled here, beneath the
three audio clients (tts.py, breeze_tts.py, seed_vc.py) and llm.py:
- every request carries the worker's token (`headers`, `token_for`);
- the worker has none of the project's files. Before an audio request the
  files it reads are copied into the worker's mirror -- only those the mirror
  lacks, by sha256 (`prepare`) -- and after it the clips it wrote are copied
  back into this project's Clips/ at the same relative path (`finish`), so
  everything downstream finds exactly what a local server would have left.

Stored in <state>/workers.json: [{id, address, token, label, services}].
"""
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlparse

import httpx

import app_paths
import endpoints
import fileio
import projects

FILE = app_paths.state("workers.json")
TIMEOUT = httpx.Timeout(connect=5.0, read=300.0, write=300.0, pool=60.0)
# A worker's service kind -> the endpoints.json service it serves.
ENDPOINT_SERVICE = {"llm": "llm", "tts": "tts", "seed_vc": "seed_vc", "breeze": "breeze"}
# The project audio tree each audio service reads and writes.
BACKEND = {"tts": "qwen", "seed_vc": "qwen", "breeze": "breeze"}
FOLDER = {"qwen": "Qwen", "breeze": "Breeze2"}


class WorkerError(RuntimeError):
    """A worker refused or could not be reached. Shown to the user as-is."""


# -- the list -----------------------------------------------------------------------

def load() -> list:
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save(workers: list) -> None:
    fileio.atomic_write_text(FILE, json.dumps(workers, indent=2))


def normalize_address(address: str) -> str:
    address = (address or "").strip().rstrip("/")
    if not re.match(r"^https?://", address):
        address = f"http://{address}"
    parsed = urlparse(address)
    if not parsed.hostname:
        raise WorkerError(f"{address!r} is not an address.")
    if parsed.port is None:
        address = f"{address}:8700"
    return address


def for_url(url: str) -> dict | None:
    """The worker a server address belongs to, or None (a local server)."""
    url = (url or "").rstrip("/")
    return next((w for w in load() if url == w["address"] or url.startswith(w["address"] + "/")), None)


def token_for(url: str) -> str | None:
    w = for_url(url)
    return w["token"] if w else None


def headers(url: str) -> dict:
    token = token_for(url)
    return {"Authorization": f"Bearer {token}"} if token else {}


def status(address: str, token: str) -> dict:
    """The worker's /status, or WorkerError saying why not."""
    try:
        r = httpx.get(f"{address}/status", headers={"Authorization": f"Bearer {token}"}, timeout=10)
    except httpx.HTTPError as e:
        raise WorkerError(f"No answer from {address} ({e}). Is the worker's app open, and its firewall port open?")
    if r.status_code == 401:
        raise WorkerError(f"{address} refused the token. Copy it again from the worker's screen.")
    if r.status_code != 200 or r.json().get("app") != "audiobook-worker":
        raise WorkerError(f"{address} is not an Audiobook Studio worker.")
    return r.json()


def add(address: str, token: str) -> dict:
    """Register a worker and put its servers into endpoints.json."""
    address = normalize_address(address)
    token = (token or "").strip()
    info = status(address, token)
    host = urlparse(address).hostname
    worker = {"id": host, "address": address, "token": token, "label": host,
              "services": [{k: s[k] for k in ("service", "kind", "label", "vendor", "path", "card", "batch") if k in s}
                           for s in info["services"]]}
    workers = [w for w in load() if w["address"] != address] + [worker]
    _save(workers)
    _sync_endpoints(worker)
    return worker


def remove(address: str) -> None:
    worker = for_url(normalize_address(address))
    if worker is None:
        return
    _save([w for w in load() if w["address"] != worker["address"]])
    _sync_endpoints(worker, remove=True)


def endpoint_url(worker: dict, service: dict) -> str:
    """A worker server's endpoints.json address: through the agent, and an
    LLM's with the /v1 the OpenAI client expects."""
    return f"{worker['address']}{service['path']}" + ("/v1" if service["kind"] == "llm" else "")


def _sync_endpoints(worker: dict, remove: bool = False) -> None:
    """The worker's servers as endpoints.json entries (after every local one),
    or out of it. Entries are recognised by the worker's address."""
    for kind, service in ENDPOINT_SERVICE.items():
        current = [b for b in endpoints.backends(service) if not b.get("base_url", "").startswith(worker["address"] + "/")]
        if not remove:
            for s in worker["services"]:
                if s["kind"] == kind:
                    url = endpoint_url(worker, s)
                    current.append({"base_url": url, "enabled": True, "label": f"{s['service']} on {worker['label']}"[:60]})
        endpoints.set_backends(service, current)


# -- files ----------------------------------------------------------------------------

_hashes: dict = {}


def _sha256(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _hashes:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _hashes[key] = h.hexdigest()
    return _hashes[key]


def _roots(kind: str) -> tuple:
    project = projects.active_project()
    name = projects.server_project()
    if project is None or name is None:
        raise WorkerError("A worker serves projects inside the projects folder -- load one first.")
    backend = BACKEND[kind]
    return name, FOLDER[backend], projects.voices_dir(project, backend), projects.audio_dir(project, backend)


def _with_wav(name: str) -> str:
    return name if Path(name).suffix else f"{name}.wav"


def _reads(kind: str, path: str, payload: dict) -> tuple:
    """(registry voice names, plain clip names) the request reads: a voice is
    its .wav and its .reference.txt in Voices/; a clip is looked up in Voices/
    then Clips/, as the servers do."""
    if path == "/v1/voice_clone" and payload.get("voice"):
        return [payload["voice"]], []
    if path == "/v1/synthesize_items":
        return sorted({i["voice"] for i in payload.get("items", []) if i.get("voice")}), []
    if path == "/v1/similarity":
        return [], list(payload.get("names", []))
    if path == "/v1/convert":
        sources = payload.get("source")
        sources = sources if isinstance(sources, list) else [sources]
        return [], [*sources, payload.get("target")]
    return [], []


def prepare(kind: str, base_url: str, path: str, payload: dict) -> None:
    """Copy into the worker's mirror whatever this request reads and the
    mirror lacks. Nothing for a local server."""
    worker = for_url(base_url)
    if worker is None or kind not in BACKEND:
        return
    voices, clips = _reads(kind, path, payload)
    if not voices and not clips:
        return
    project, folder, voices_dir, audio_dir = _roots(kind)
    files = []
    for name in voices:
        for suffix in (".wav", ".reference.txt"):
            local = voices_dir / f"{name}{suffix}"
            if local.is_file():
                files.append(("Voices", f"{name}{suffix}", local))
    for name in clips:
        rel = _with_wav(name)
        for tree, root in (("Voices", voices_dir), ("Clips", audio_dir)):
            if (root / rel).is_file():
                files.append((tree, rel, root / rel))
                break
    if not files:
        return
    refs = [{"backend": folder, "tree": tree, "rel": rel, "sha256": _sha256(local)} for tree, rel, local in files]
    auth = {"Authorization": f"Bearer {worker['token']}"}
    try:
        r = httpx.post(f"{worker['address']}/files/have", json={"project": project, "files": refs}, headers=auth, timeout=TIMEOUT)
        r.raise_for_status()
        for i in r.json()["missing"]:
            tree, rel, local = files[i]
            put = httpx.put(f"{worker['address']}/files/{folder}/{tree}/{rel}", params={"project": project},
                            content=local.read_bytes(), headers={**auth, "x-sha256": refs[i]["sha256"]}, timeout=TIMEOUT)
            put.raise_for_status()
    except httpx.HTTPError as e:
        raise WorkerError(f"Could not send the voices to the worker at {worker['address']} ({e}).")


def finish(kind: str, base_url: str, response: dict) -> dict:
    """Copy back every clip the request wrote on the worker into this
    project's Clips/ at the same relative path, and point each clip's `path`
    at the local copy. The response, unchanged, for a local server."""
    worker = for_url(base_url)
    clips = (response or {}).get("clips") if isinstance(response, dict) else None
    if worker is None or kind not in BACKEND or not clips:
        return response
    project, folder, _voices_dir, audio_dir = _roots(kind)
    auth = {"Authorization": f"Bearer {worker['token']}"}
    for clip in clips:
        rel = clip.get("rel") if isinstance(clip, dict) else None
        if not rel:
            continue                    # returned inline (audio_b64), nothing on the worker's disk
        local = audio_dir / rel
        try:
            r = httpx.get(f"{worker['address']}/files/{folder}/Clips/{rel}", params={"project": project}, headers=auth, timeout=TIMEOUT)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise WorkerError(f"Could not fetch {rel} from the worker at {worker['address']} ({e}).")
        data = r.content
        if r.headers.get("x-sha256") and hashlib.sha256(data).hexdigest() != r.headers["x-sha256"]:
            raise WorkerError(f"{rel} arrived damaged from the worker at {worker['address']}.")
        local.parent.mkdir(parents=True, exist_ok=True)
        tmp = local.with_name(f".{local.name}.part")
        tmp.write_bytes(data)
        tmp.replace(local)
        clip["path"] = str(local)
    return response

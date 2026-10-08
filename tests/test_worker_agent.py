"""The worker agent (web/worker_agent.py): a worker machine's one door to the LAN.

    .venv/bin/python tests/test_worker_agent.py

A fake model server stands behind it. The point of each test: nothing passes
without the token, a request reaches the named server and comes back as the
server answered it (without the token), and the mirror takes only the audio
trees of a project inside it, checked by sha256.
"""
import hashlib
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

TOKEN = "t" * 32
seen = []


class Upstream(BaseHTTPRequestHandler):
    """A model server: echoes what it was asked."""
    def log_message(self, *a):
        pass

    def _answer(self, status=200):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        seen.append({"method": self.command, "path": self.path, "auth": self.headers.get("authorization"), "body": body})
        data = json.dumps({"path": self.path, "got": body.decode() or None}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._answer(404 if self.path.startswith("/missing") else 200)

    def do_POST(self):
        self._answer()


upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
threading.Thread(target=upstream.serve_forever, daemon=True).start()
state = Path(tempfile.mkdtemp())
(state / "cards.json").write_text(json.dumps({
    "schema": 1, "cards": [{"id": "nvidia0", "label": "RTX 3080 Ti Laptop GPU", "vendor": "nvidia"}],
    "services": [{"kind": "breeze", "card": "nvidia0", "service": "breeze-tts-nvidia0",
                  "url": f"http://127.0.0.1:{upstream.server_port}"},
                 # An LLM's address ends in /v1 in cards.json; the main machine adds /v1 itself.
                 {"kind": "llm", "card": "nvidia0", "service": "llm-nvidia0",
                  "url": f"http://127.0.0.1:{upstream.server_port}/v1"}]}))
MIRROR = Path(tempfile.mkdtemp())
os.environ.update(WORKER_TOKEN=TOKEN, WORKER_MIRROR=str(MIRROR), WORKER_CARDS=str(state / "cards.json"))

from fastapi.testclient import TestClient  # noqa: E402
import worker_agent  # noqa: E402

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_nothing_but_ping_answers_without_the_token():
    with TestClient(worker_agent.app) as c:
        assert c.get("/ping").json() == {"app": "audiobook-worker"}
        for method, path in (("get", "/status"), ("get", "/s/breeze-tts-nvidia0/health"), ("post", "/files/have")):
            assert getattr(c, method)(path).status_code == 401, path
        assert c.get("/status", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_status_lists_the_servers_but_not_their_addresses():
    with TestClient(worker_agent.app) as c:
        s = c.get("/status", headers=AUTH).json()
    assert s["app"] == "audiobook-worker"
    assert [(x["service"], x["kind"], x["path"], x["label"]) for x in s["services"]] == [
        ("breeze-tts-nvidia0", "breeze", "/s/breeze-tts-nvidia0", "RTX 3080 Ti Laptop GPU"),
        ("llm-nvidia0", "llm", "/s/llm-nvidia0", "RTX 3080 Ti Laptop GPU")]
    assert "url" not in s["services"][0], "the LAN never learns the container addresses"


def test_a_request_reaches_its_server_and_comes_back_as_answered():
    seen.clear()
    with TestClient(worker_agent.app) as c:
        r = c.get("/s/breeze-tts-nvidia0/v1/voices?project=Book%20One", headers=AUTH)
        assert r.status_code == 200 and r.json()["path"] == "/v1/voices?project=Book%20One"
        r = c.post("/s/breeze-tts-nvidia0/v1/synthesize_items", headers=AUTH, json={"items": [1]})
        assert r.json()["got"] == '{"items":[1]}'
        assert c.get("/s/breeze-tts-nvidia0/missing", headers=AUTH).status_code == 404, "the server's own status passes"
        assert c.get("/s/qwen3-tts-amd0/health", headers=AUTH).status_code == 404, "no such server here"
        r = c.post("/s/llm-nvidia0/v1/chat/completions", headers=AUTH, json={"model": "m"})
        assert r.json()["path"] == "/v1/chat/completions", "one /v1, not two (found 2026-10-08)"
        counts = {x["service"]: x["served"] for x in c.get("/status", headers=AUTH).json()["services"]}
    assert all(s["auth"] is None for s in seen), "the token stops at the agent"
    assert counts["breeze-tts-nvidia0"] >= 3


def test_the_mirror_takes_a_projects_audio_files_checked_by_hash():
    clip = b"RIFF....WAVEfake" * 100
    sha = hashlib.sha256(clip).hexdigest()
    ref = {"backend": "Breeze2", "tree": "Voices", "rel": "Zenith/main_characters/Jax/neutral.wav", "sha256": sha}
    with TestClient(worker_agent.app) as c:
        assert c.post("/files/have", headers=AUTH, json={"project": "Series/Zenith", "files": [ref]}).json() == {"missing": [0]}
        url = "/files/Breeze2/Voices/Zenith/main_characters/Jax/neutral.wav"
        assert c.put(url, params={"project": "Series/Zenith"}, headers={**AUTH, "x-sha256": "0" * 64}, content=clip).status_code == 400
        assert c.put(url, params={"project": "Series/Zenith"}, headers={**AUTH, "x-sha256": sha}, content=clip).status_code == 200
        assert c.post("/files/have", headers=AUTH, json={"project": "Series/Zenith", "files": [ref]}).json() == {"missing": []}
        got = c.get(url, params={"project": "Series/Zenith"}, headers=AUTH)
        assert got.content == clip and got.headers["x-sha256"] == sha
    stored = MIRROR / "Series/Zenith/Data/TTS_Data/Breeze2/Voices/Zenith/main_characters/Jax/neutral.wav"
    assert stored.read_bytes() == clip
    assert (MIRROR / "Series/Zenith/Zenith.absp").is_file(), "the model servers serve only a folder that looks like a project"


def test_the_mirror_refuses_anything_outside_a_projects_audio_trees():
    clip = b"x"
    sha = hashlib.sha256(clip).hexdigest()
    with TestClient(worker_agent.app) as c:
        put = lambda url, project: c.put(url, params={"project": project}, headers={**AUTH, "x-sha256": sha}, content=clip).status_code
        assert put("/files/Breeze2/Voices/a.wav", "../escape") == 400
        assert put("/files/Breeze2/Voices/a.wav", "/etc") == 400
        assert put("/files/Breeze2/Voices/../../../../x.wav", "Book") in (400, 404)
        assert put("/files/Breeze2/Notes/a.wav", "Book") == 400, "only Voices and Clips"
        assert put("/files/Other/Voices/a.wav", "Book") == 400, "only Qwen and Breeze2"
    assert not any(MIRROR.parent.glob("escape*")) and not (MIRROR.parent / "x.wav").exists()


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

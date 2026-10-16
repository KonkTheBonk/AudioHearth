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
MODEL = "Gemma 4 12B QAT - Audiobook"
LLM_DIR = Path(tempfile.mkdtemp())
seen = []
compose_calls = []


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
        if self.path == "/models":
            # A llama.cpp router: serves MODEL with whatever its active preset says.
            values = dict(line.split(" = ", 1) for line in (LLM_DIR / "active-nvidia0.ini").read_text().splitlines()
                          if " = " in line)
            data = json.dumps({"data": [{"id": MODEL, "status": {"value": "unloaded", "args": [
                "--parallel", values["parallel"], "--ctx-size", values["ctx-size"]]}}]}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self._answer(404 if self.path.startswith("/missing") else 200)

    def do_POST(self):
        self._answer()


class Controller(BaseHTTPRequestHandler):
    """The worker app's container controller (desktop/src/controller.js), recording."""
    def log_message(self, *a):
        pass

    def _json(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._json({"project": "audiobook-models", "engine": "podman"})

    def do_POST(self):
        compose_calls.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
        self._json({"code": 0, "stdout": "", "output": ""})


upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
threading.Thread(target=upstream.serve_forever, daemon=True).start()
controller = ThreadingHTTPServer(("127.0.0.1", 0), Controller)
threading.Thread(target=controller.serve_forever, daemon=True).start()
(LLM_DIR / "presets-nvidia0.ini").write_text(f"[{MODEL}]\nm = /models/x.gguf\nctx-size = 300000\nparallel = 5\n")
os.symlink("presets-nvidia0.ini", LLM_DIR / "active-nvidia0.ini")
state = Path(tempfile.mkdtemp())
(state / "cards.json").write_text(json.dumps({
    "schema": 1, "cards": [{"id": "nvidia0", "label": "RTX 3080 Ti Laptop GPU", "vendor": "nvidia"}],
    "services": [{"kind": "breeze", "card": "nvidia0", "service": "breeze-tts-nvidia0",
                  "url": f"http://127.0.0.1:{upstream.server_port}"},
                 # An LLM's address ends in /v1 in cards.json; the main machine adds /v1 itself.
                 {"kind": "llm", "card": "nvidia0", "service": "llm-nvidia0",
                  "url": f"http://127.0.0.1:{upstream.server_port}/v1"}]}))
MIRROR = Path(tempfile.mkdtemp())
os.environ.update(WORKER_TOKEN=TOKEN, WORKER_MIRROR=str(MIRROR), WORKER_CARDS=str(state / "cards.json"),
                  # What /setup/* changes: this worker's install, as its compose file sets them.
                  AUDIOBOOK_STATE_DIR=str(state), AUDIOBOOK_LLM_PRESETS=str(LLM_DIR),
                  AUDIOBOOK_CONTROLLER=f"http://127.0.0.1:{controller.server_port}")

from fastapi.testclient import TestClient  # noqa: E402
import resource_monitor  # noqa: E402
resource_monitor.query_gpus = lambda: []   # fake agent status must not inspect host GPUs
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


def test_a_request_naming_a_new_project_finds_it_in_the_mirror():
    """A voice design reads no file, so nothing was uploaded first and the
    server answered 400 "not a project" (found 2026-10-09 with a fresh project)."""
    with TestClient(worker_agent.app) as c:
        r = c.post("/s/breeze-tts-nvidia0/v1/voice_design", headers=AUTH,
                   json={"description": "d", "text": "t", "output_path": "a/b", "seed": 1, "project": "Fresh Book"})
        assert r.status_code == 200
        assert (MIRROR / "Fresh Book/Fresh Book.absp").is_file()
        assert (MIRROR / "Fresh Book/Data/TTS_Data/Breeze2/Clips").is_dir(), "the servers want the book layout too"
        assert c.post("/s/breeze-tts-nvidia0/v1/voice_design", headers=AUTH,
                      json={"project": "../escape"}).status_code == 400
    assert not (MIRROR.parent / "escape").exists()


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


def test_setup_reports_each_server_and_what_its_llm_runs():
    with TestClient(worker_agent.app) as c:
        s = c.get("/setup", headers=AUTH).json()
        assert c.get("/setup").status_code == 401
    assert s["controls"] is True
    by = {x["service"]: x for x in s["services"]}
    assert by["breeze-tts-nvidia0"]["running"] is True and by["breeze-tts-nvidia0"]["label"] == "RTX 3080 Ti Laptop GPU"
    assert by["llm-nvidia0"]["workers"] == 5 and by["llm-nvidia0"]["ctx_per_worker"] == 60000, by["llm-nvidia0"]
    assert by["llm-nvidia0"]["resident"] is False


def test_the_main_machines_llm_setup_rewrites_the_preset_and_recreates_that_container():
    compose_calls.clear()
    with TestClient(worker_agent.app) as c:
        r = c.post("/setup/llm", headers=AUTH, json={"ctx_per_worker": 40000, "measure": False,
                                                     "cards": {"llm-nvidia0": {"enabled": True, "workers": 3}}})
        assert r.status_code == 200, r.text
        card = r.json()["cards"][0]
        assert card["service"] == "llm-nvidia0" and card["restarted"] is True and "error" not in card, card
        text = (LLM_DIR / "active-nvidia0.ini").read_text()
        assert "parallel = 3" in text and "ctx-size = 120000" in text, text
        assert os.readlink(LLM_DIR / "active-nvidia0.ini") == "custom/presets-nvidia0.ini"
        assert [(x["verb"], x["services"], x["force_recreate"]) for x in compose_calls] == [("up", ["llm-nvidia0"], True)]
        # The same again changes nothing: no restart.
        compose_calls.clear()
        r = c.post("/setup/llm", headers=AUTH, json={"ctx_per_worker": 40000, "measure": False,
                                                     "cards": {"llm-nvidia0": {"enabled": True, "workers": 3}}})
        assert r.json()["cards"][0]["restarted"] is False and compose_calls == []
        assert c.post("/setup/llm", headers=AUTH, json={"ctx_per_worker": 40000, "cards": {"llm-amd0": {}}}).status_code == 400
        assert c.post("/setup/llm", headers=AUTH, json={"ctx_per_worker": 1000, "cards": {}}).status_code == 400


def test_audio_servers_go_on_and_off_but_never_an_llm_or_the_agent():
    compose_calls.clear()
    with TestClient(worker_agent.app) as c:
        # The fake answers /health, so breeze counts as running: stop it; nothing to start.
        r = c.post("/setup/services", headers=AUTH, json={"stop": ["breeze-tts-nvidia0"]})
        assert r.json() == {"started": [], "stopped": ["breeze-tts-nvidia0"]}, r.text
        assert [(x["verb"], x["services"]) for x in compose_calls] == [("stop", ["breeze-tts-nvidia0"])]
        for bad in (["llm-nvidia0"], ["worker-agent"], ["nope"]):
            assert c.post("/setup/services", headers=AUTH, json={"stop": bad}).status_code == 400, bad


def test_the_emergency_stop_recreates_the_llms_and_restarts_running_audio_servers():
    compose_calls.clear()
    with TestClient(worker_agent.app) as c:
        r = c.post("/setup/restart", headers=AUTH, json={"kind": "llm"})
        assert r.json() == {"restarted": ["llm-nvidia0"]}, r.text
        assert [(x.get("verb"), x.get("services"), x.get("force_recreate")) for x in compose_calls] == [("up", ["llm-nvidia0"], True)]
        compose_calls.clear()
        r = c.post("/setup/restart", headers=AUTH, json={"kind": "audio"})
        assert r.json() == {"restarted": ["breeze-tts-nvidia0"]}, r.text
        assert compose_calls == [{"action": "restart", "name": "breeze-tts-nvidia0"}], compose_calls
        assert c.post("/setup/restart", headers=AUTH, json={"kind": "all"}).status_code == 400
        assert c.post("/setup/restart", json={"kind": "llm"}).status_code == 401


def test_what_the_main_machine_switches_off_is_remembered_for_the_next_start():
    with TestClient(worker_agent.app) as c:
        c.post("/setup/services", headers=AUTH, json={"stop": ["breeze-tts-nvidia0"]})
        assert json.loads((state / "services.json").read_text()) == {"off": ["breeze-tts-nvidia0"]}
        c.post("/setup/services", headers=AUTH, json={"start": ["breeze-tts-nvidia0"]})
        assert json.loads((state / "services.json").read_text()) == {"off": []}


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

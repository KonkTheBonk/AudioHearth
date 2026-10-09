"""The server reaches the model servers' containers through the desktop app's
controller (desktop/src/controller.js), never the Podman socket.

    .venv/bin/python tests/test_controller_client.py

A fake controller on a unix socket records what lib/tts_mounts.py asks of it.
The point of each test: the same compose operations as before, as the
controller's few verbs -- and a project load with no links (the servers mount
the books folder) starts and stops services without taking anything down.
"""
import json
import os
import socketserver
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()   # never an inherited one: it reached a real worker (2026-10-09)
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import projects     # noqa: E402
import tts_mounts   # noqa: E402


class _Fake:
    def __init__(self, running=(), named=lambda s: f"ai-tts_{s}_1"):
        self.calls = []
        self.running = list(running)
        self.named = named          # the container name compose gives a service


def _serve(fake: _Fake) -> tuple:
    sock = Path(tempfile.mkdtemp()) / "controller.sock"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            fake.calls.append(("GET", self.path, None))
            if self.path.startswith("/containers"):
                return self._reply({"ok": True, "containers": [fake.named(s) for s in fake.running]})
            return self._reply({"project": "ai-tts", "engine": "podman"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
            fake.calls.append(("POST", self.path, body))
            if self.path == "/compose" and body["verb"] == "stop":
                fake.running = [s for s in fake.running if s not in body["services"]] if body["services"] else []
            if self.path == "/compose" and body["verb"] == "up":
                fake.running += [s for s in body["services"] if s not in fake.running]
            return self._reply({"code": 0, "stdout": "", "output": ""})

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

        def get_request(self):                 # BaseHTTPRequestHandler wants a client address
            request, _ = super().get_request()
            return request, ("controller", 0)

    server = Server(str(sock), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"unix://{sock}"


class _Using:
    """tts_mounts talking to `fake` and managing no links, for the duration."""

    def __init__(self, fake):
        self.fake = fake

    def __enter__(self):
        self.server, url = _serve(self.fake)
        self.saved = (tts_mounts.CONTROLLER, tts_mounts.TTS_ROOT, dict(tts_mounts._PROJECT_NAME))
        tts_mounts.CONTROLLER, tts_mounts.TTS_ROOT = url, None
        tts_mounts._PROJECT_NAME.clear()
        return self.fake

    def __exit__(self, *exc):
        self.server.shutdown()
        tts_mounts.CONTROLLER, tts_mounts.TTS_ROOT = self.saved[0], self.saved[1]
        tts_mounts._PROJECT_NAME.clear()
        tts_mounts._PROJECT_NAME.update(self.saved[2])


def _compose_calls(fake):
    return [body for method, path, body in fake.calls if path == "/compose"]


def test_the_compose_operations_become_the_controllers_verbs():
    with _Using(_Fake()) as fake:
        tts_mounts.recreate_services(["llm-4070"])
        tts_mounts.start_services(["breeze-tts"])
        tts_mounts.stop_services(["qwen3-tts"])
        tts_mounts.stop_all()
        got = [(c["verb"], c["services"], c["no_deps"], c["force_recreate"]) for c in _compose_calls(fake)]
    assert got == [("up", ["llm-4070"], True, True), ("up", ["breeze-tts"], True, False),
                   ("stop", ["qwen3-tts"], False, False), ("stop", [], False, False)], got


def test_containers_are_listed_and_named_through_the_controller():
    with _Using(_Fake(running=["breeze-tts", "llm-4070"])):
        assert tts_mounts.compose_project() == "ai-tts"
        assert tts_mounts.project_containers(running_only=True) == ["ai-tts_breeze-tts_1", "ai-tts_llm-4070_1"]
        assert tts_mounts.service_of("ai-tts_breeze-tts_1") == "breeze-tts"
        tts_mounts.container_action("restart", "ai-tts_breeze-tts_1")


def test_a_project_load_without_links_starts_and_stops_and_takes_nothing_down():
    """The servers mount the books folder, so nothing needs rebinding: the
    other backend's servers are stopped FIRST (their card's memory is wanted),
    then the project's own are started. No `down`, no recreate."""
    project = projects.create(Path(tempfile.mkdtemp()), "A Book")
    with _Using(_Fake(running=["qwen3-tts", "seed-vc", "qwen3-tts-amd", "llm-4070"])) as fake:
        result = tts_mounts.switch_to(project, extra=["breeze-tts", "breeze-tts-amd"],
                                      stop=["qwen3-tts", "seed-vc", "qwen3-tts-amd", "seed-vc-amd"])
        calls = _compose_calls(fake)
    assert result == {}, "no links were made"
    assert [c["verb"] for c in calls] == ["stop", "up"], calls
    assert calls[0]["services"] == ["qwen3-tts", "seed-vc", "qwen3-tts-amd"], "only what runs is stopped"
    assert set(calls[1]["services"]) == {"llm-4070", "llm-r9700", "breeze-tts", "breeze-tts-amd"}, calls[1]
    assert not calls[1]["force_recreate"]
    assert projects.voices_dir(project, "breeze").is_dir(), "the project's folders are still prepared"


def test_an_install_names_its_containers_after_their_services():
    """The setup's compose file sets container_name = the service. Those names
    were not recognised (found 2026-10-08 on a test install): nothing counted
    as running, so loading a Breeze project left every Qwen server up."""
    project = projects.create(Path(tempfile.mkdtemp()), "A Book")
    with _Using(_Fake(running=["qwen3-tts", "seed-vc", "llm-4070"], named=lambda s: s)) as fake:
        assert tts_mounts.service_of("qwen3-tts") == "qwen3-tts"
        tts_mounts.switch_to(project, extra=["breeze-tts"], stop=["qwen3-tts", "seed-vc"])
        calls = _compose_calls(fake)
    assert calls[0]["verb"] == "stop" and calls[0]["services"] == ["qwen3-tts", "seed-vc"], calls


def test_a_changed_llm_preset_recreates_that_worker_only():
    """llama.cpp reads its preset when it starts. With links every container
    was recreated on a project load; without them, the workers whose preset
    the project changed must be, and nothing else."""
    project = projects.create(Path(tempfile.mkdtemp()), "A Book")
    with _Using(_Fake(running=["llm-4070", "llm-r9700", "breeze-tts"])) as fake:
        tts_mounts.switch_to(project, extra=["breeze-tts"], stop=["qwen3-tts", "seed-vc"], recreate=["llm-r9700"])
        calls = _compose_calls(fake)
    assert [(c["verb"], c["services"], c["force_recreate"]) for c in calls] == [
        ("up", ["llm-r9700"], True), ("up", ["llm-4070", "breeze-tts"], False)], calls


def test_a_missing_controller_says_the_app_is_needed():
    saved = (tts_mounts.CONTROLLER, tts_mounts.TTS_ROOT)
    tts_mounts.CONTROLLER = f"unix://{tempfile.mkdtemp()}/nothing-here.sock"
    tts_mounts.TTS_ROOT = None
    try:
        assert tts_mounts.project_containers() is None, "an unanswered question is not 'no containers'"
        try:
            tts_mounts.start_services(["breeze-tts"])
        except RuntimeError as e:
            assert "desktop app" in str(e) or "Audiobook Studio app" in str(e), str(e)
        else:
            raise AssertionError("a compose call with no controller succeeded")
    finally:
        tts_mounts.CONTROLLER, tts_mounts.TTS_ROOT = saved


def test_an_operation_the_controller_has_no_verb_for_is_refused_here():
    with _Using(_Fake()) as fake:
        try:
            tts_mounts._compose("exec", "breeze-tts", "sh", timeout=10)
        except ValueError:
            pass
        else:
            raise AssertionError("compose exec was passed on")
        assert _compose_calls(fake) == []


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

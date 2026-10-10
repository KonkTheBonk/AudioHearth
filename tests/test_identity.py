"""/api/identity says who is answering, and lists every book's running jobs.

    .venv/bin/python tests/test_identity.py

The desktop app (desktop/src/backend.js) loads a page into a window with a
privileged bridge only when this answers as Audiobook Studio, adopts a server
it left running only when `pid` matches, and warns before quitting when
`jobs` is not empty -- for ANY book, unlike /api/jobs/active -- or `busy`
names an exclusive operation.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
# Discard deployment overrides before imports resolve paths/access settings.
# Never inherit model startup, worker endpoints, a vault, or sharing credentials.
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
_fixture = tempfile.TemporaryDirectory(prefix="studio-identity-")
os.environ.update({
    "AUDIOBOOK_STATE_DIR": _fixture.name,
    "AUDIOBOOK_PROJECT": str(Path(_fixture.name) / "no-project"),
    "AUDIOBOOK_PROJECTS_ROOT": str(Path(_fixture.name) / "projects"),
    "AUDIOBOOK_VAULT": str(Path(_fixture.name) / "vault"),
})

import jobs     # noqa: E402
import server   # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# A finished job releases the GPU when nothing else runs: that would unload
# the LIVE model servers in endpoints.json in the middle of someone's render.
jobs._release_gpu_when_idle = lambda: None

client = TestClient(server.app)


def test_it_names_the_app_and_its_process():
    body = client.get("/api/identity").json()
    assert body["app"] == "audiobook-studio", body
    assert body["pid"] == os.getpid(), body
    assert body["version"] and body["version"] != "unknown", body


def test_it_lists_running_jobs_of_every_book():
    release = threading.Event()

    def run(progress_callback, cancel_event):
        release.wait(10)
        return {}

    job_id = jobs.start(run, "Some Other Book", kind="narration")
    try:
        listed = client.get("/api/identity").json()["jobs"]
        assert {"job_id": job_id, "kind": "narration", "book": "Some Other Book"} in listed, listed
    finally:
        release.set()
        for _ in range(100):           # let it end before the next test needs exclusive()
            if not jobs.running():
                break
            time.sleep(0.05)


def test_it_reports_an_exclusive_operation_as_busy():
    """A project switch is not a job, but stopping the server during one
    leaves the containers half recreated."""
    assert client.get("/api/identity").json()["busy"] is None
    with jobs.exclusive("switch projects"):
        assert client.get("/api/identity").json()["busy"] == "switch projects"


def test_each_server_process_has_its_own_instance_id():
    """In a container every server is pid 1; the desktop app adopts a server
    it left running by this id instead."""
    body = client.get("/api/identity").json()
    assert len(body["instance"]) == 32 and body["instance"] == server.INSTANCE_ID, body
    assert body["stack_error"] is None, body


def test_starting_the_model_servers_holds_the_switch_lock_and_reports_failure():
    """The container's server rebinds the loaded project's model servers at
    start. While it does, /api/identity says so (busy); when it fails, the
    reason is there for the desktop app to show."""
    seen = []

    def fake_switch(path):
        seen.append(client.get("/api/identity").json()["busy"])
        raise server.HTTPException(500, "podman did not respond")

    saved = (server._switch_project, server.projects.active_project)
    server._switch_project = fake_switch
    server.projects.active_project = lambda: Path("/somewhere/Some Book")
    try:
        server._start_model_servers()
    finally:
        server._switch_project, server.projects.active_project = saved
    body = client.get("/api/identity").json()
    try:
        assert seen == ["start the model servers"], seen
        assert body["busy"] is None, body
        assert "podman did not respond" in (body["stack_error"] or ""), body
    finally:
        server._stack_error = None


class _stubbed_switch:
    """switch_to fails `fails` times, then works; nothing touches podman."""

    def __init__(self, fails, exc=RuntimeError("port still held")):
        self.fails, self.exc, self.calls = fails, exc, 0

    def __enter__(self):
        self.saved = (server.tts_mounts.switch_to, server._apply_project_files, server.projects.active_project,
                      server.config.set_project, server.narration.reset_voice_fingerprints, server.projects.book_of)
        def switch_to(path, extra=None, stop=(), recreate=()):
            self.calls += 1
            if self.calls <= self.fails:
                raise self.exc
            return {"voices": str(path)}
        server.tts_mounts.switch_to = switch_to
        server._apply_project_files = lambda path: ([], [], None, [])
        server.projects.active_project = lambda: Path("/somewhere/Same Book")
        server.config.set_project = lambda *a, **k: None
        server.narration.reset_voice_fingerprints = lambda: None
        server.projects.book_of = lambda path: "Same Book"
        return self

    def __exit__(self, *exc):
        (server.tts_mounts.switch_to, server._apply_project_files, server.projects.active_project,
         server.config.set_project, server.narration.reset_voice_fingerprints, server.projects.book_of) = self.saved


def test_reloading_the_loaded_project_retries_instead_of_switching_back():
    """The server's own start-up reloads the loaded project. A failure used to
    "switch back" to that same project -- the same rebind again -- and report
    failure even when that second attempt worked."""
    with _stubbed_switch(fails=1) as stub:
        result = server._switch_project(Path("/somewhere/Same Book"))
        assert stub.calls == 2, stub.calls
        assert "second worked" in (result["note"] or ""), result
    with _stubbed_switch(fails=2) as stub:
        try:
            server._switch_project(Path("/somewhere/Same Book"))
            raise AssertionError("two failures were reported as success")
        except server.HTTPException as e:
            assert "second attempt failed" in e.detail and "Switched back" not in e.detail, e.detail


def test_a_degraded_start_is_reported_as_a_warning():
    """The rebind worked, but the project's setup could not be applied: the
    stack is not what the project asks for, and the desktop app must say so."""
    saved = (server._switch_project, server.projects.active_project, server.tts_mounts.verify_bound)
    server._switch_project = lambda path: {"note": "Its TTS/seed-vc setup could not be applied (bad file)."}
    server.projects.active_project = lambda: Path("/somewhere/Some Book")
    server.tts_mounts.verify_bound = lambda path: {"bound": False, "detail": "breeze-tts serves 0 of 35 voices."}
    try:
        server._start_model_servers()
        body = client.get("/api/identity").json()
        assert body["stack_error"] is None, body
        assert "could not be applied" in body["stack_warning"] and "0 of 35" in body["stack_warning"], body
    finally:
        server._switch_project, server.projects.active_project, server.tts_mounts.verify_bound = saved
        server._stack_warning = None


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            failures += 1
            print(f"  ERROR {name}: {e!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

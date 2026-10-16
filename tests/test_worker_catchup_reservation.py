"""Worker recovery serializes setup pushes without waiting for running jobs."""
# hardening-gate: isolated
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = tempfile.TemporaryDirectory(prefix="catchup-lock-")
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
os.environ.update(AUDIOBOOK_STATE_DIR=SCRATCH.name,
                  AUDIOBOOK_PROJECT=str(Path(SCRATCH.name) / "project"),
                  AUDIOBOOK_ENDPOINTS=str(Path(SCRATCH.name) / "endpoints.json"))
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
import jobs
import server
import worker_setup

ADDRESS = "http://worker.invalid:8700"


def test_a_switch_during_ping_sends_only_the_new_projects_setup():
    active = [Path(SCRATCH.name) / "A"]
    pushed = []
    def ping(address):
        active[0] = Path(SCRATCH.name) / "B"
        return True
    with patch.object(worker_setup, "answers", side_effect=ping), \
         patch.object(server.projects, "active_project", side_effect=lambda: active[0]), \
         patch.object(server, "_push_workers", side_effect=lambda p, only=None: pushed.append((p.name, only)) or []), \
         patch.object(worker_setup, "_mark"):
        server._catch_up_worker(ADDRESS)
    assert pushed == [("B", ADDRESS)], pushed


def test_a_running_job_does_not_block_recovery():
    with patch.object(worker_setup, "answers", return_value=True), \
         patch.object(server.projects, "active_project", return_value=Path(SCRATCH.name)), \
         patch.object(server, "_push_workers", return_value=[]) as push, \
         patch.object(worker_setup, "_mark"), \
         patch.object(jobs, "_jobs", {"running": jobs.Job(id="running", book_name="B")}), \
         patch.object(jobs, "exclusive", side_effect=AssertionError("recovery used job admission")):
        server._catch_up_worker(ADDRESS)
        push.assert_called_once_with(Path(SCRATCH.name), only=ADDRESS)


def test_a_switch_during_a_push_finishes_with_the_new_setup():
    active = [Path(SCRATCH.name) / "A"]
    entered, release, switched = threading.Event(), threading.Event(), threading.Event()
    pushed, errors = [], []
    def push(project, only=None):
        if only:
            entered.set()
            assert release.wait(5), "catch-up was not released"
        pushed.append(project.name)
        return []
    def switch_config(path, **kwargs):
        active[0] = path
        switched.set()
    def run(fn):
        try:
            fn()
        except BaseException as e:
            errors.append(e)
    with patch.object(worker_setup, "answers", return_value=True), \
         patch.object(worker_setup, "_mark"), \
         patch.object(server.projects, "active_project", side_effect=lambda: active[0]), \
         patch.object(server.projects, "book_of", return_value=None), \
         patch.object(server, "_push_workers", side_effect=push), \
         patch.object(server, "_apply_project_files", return_value=([], [], None, [])), \
         patch.object(server.tts_mounts, "switch_to", return_value={}), \
         patch.object(server.config, "set_project", side_effect=switch_config), \
         patch.object(server.narration, "reset_voice_fingerprints"):
        recovery = threading.Thread(target=lambda: run(lambda: server._catch_up_worker(ADDRESS)))
        switch = threading.Thread(target=lambda: run(lambda: server._switch_project(Path(SCRATCH.name) / "B")))
        recovery.start()
        try:
            assert entered.wait(5)
            switch.start()
            assert switched.wait(5), "project identity must change before waiting for the worker lock"
            assert pushed == [], "switch push overlapped catch-up"
        finally:
            release.set()
            recovery.join(5)
            if switch.ident is not None:
                switch.join(5)
    assert not errors, errors
    assert not recovery.is_alive() and not switch.is_alive()
    assert pushed == ["A", "B"], pushed


def test_setup_applies_and_resets_hold_the_lock_through_saving():
    def locked(*args, **kwargs):
        assert server._worker_push_lock.locked(), "Apply/save raced worker catch-up"
        return {"cards": []}
    with patch.object(server.projects, "active_project", return_value=Path(SCRATCH.name)), \
         patch.object(server.llm_setup, "validate", return_value={}), \
         patch.object(server.llm_setup, "apply", side_effect=locked), \
         patch.object(server.llm_setup, "summary", return_value={}), \
         patch.object(server.projects, "save", side_effect=locked), \
         patch.object(server.audio_setup, "validate", return_value={}), \
         patch.object(server.audio_setup, "apply", side_effect=locked), \
         patch.object(server.audio_setup, "summary", return_value={}), \
         patch.object(server, "_save_audio", side_effect=locked):
        server.apply_llm_setup(server.LLMSetup(ctx_per_worker=4096, cards={}))
        server.reset_llm_setup()
        server.apply_audio_setup("tts", server.AudioSetup(cards={}))
        server.reset_audio_setup("tts")
    assert not server._worker_push_lock.locked()


def test_an_offline_worker_does_not_take_the_lock():
    with patch.object(worker_setup, "answers", return_value=False), \
         patch.object(server, "_worker_push_lock") as lock:
        server._catch_up_worker(ADDRESS)
        lock.__enter__.assert_not_called()


def test_a_failed_push_releases_the_lock():
    with patch.object(worker_setup, "answers", return_value=True), \
         patch.object(server.projects, "active_project", return_value=Path(SCRATCH.name)), \
         patch.object(server, "_push_workers", side_effect=RuntimeError("fixture failure")):
        try:
            server._catch_up_worker(ADDRESS)
        except RuntimeError:
            pass
        else:
            raise AssertionError("failure was hidden")
    assert not server._worker_push_lock.locked()


if __name__ == "__main__":
    tests = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"{len(tests)} worker locking checks passed")

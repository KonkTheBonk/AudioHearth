"""A recovered worker stays queued if any required setup request goes offline."""
# hardening-gate: isolated
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = tempfile.TemporaryDirectory(prefix="catchup-retry-")
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
os.environ.update(AUDIOBOOK_STATE_DIR=SCRATCH.name, AUDIOBOOK_PROJECT=str(Path(SCRATCH.name) / "project"),
                  AUDIOBOOK_ENDPOINTS=str(Path(SCRATCH.name) / "endpoints.json"))
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
import jobs
import server
import worker_setup

ADDRESS = "http://worker.invalid:8700"
PROJECT = Path(SCRATCH.name) / "project"


def _push(llm_offline, audio_offline):
    def result(offline):
        worker_setup._mark(ADDRESS, offline)
        return [{"worker": ADDRESS, "label": "fixture", **({"offline": True} if offline else {})}]
    with patch.object(server.llm_setup, "stored", return_value=True), \
         patch.object(server.llm_setup, "current", return_value={}), \
         patch.object(worker_setup, "apply_llm", side_effect=lambda *a, **k: result(llm_offline)), \
         patch.object(server.audio_setup, "worker_results", side_effect=lambda *a, **k: result(audio_offline)):
        assert server._push_workers(PROJECT, only=ADDRESS) == []


def test_any_offline_stage_survives_a_later_success_and_a_complete_retry_clears_it():
    with patch.object(worker_setup, "_missed", set()), patch.object(worker_setup, "on_missed", None):
        for llm_offline, audio_offline in [(True, False), (False, True), (True, True)]:
            _push(llm_offline, audio_offline)
            assert worker_setup.missed() == [ADDRESS]
            _push(False, False)
            assert worker_setup.missed() == []


def test_a_successful_ping_followed_by_an_offline_push_is_retried():
    attempts = []
    def push(project, only=None):
        attempts.append(only)
        worker_setup._mark(only, len(attempts) == 1)
        return []
    with patch.object(worker_setup, "_missed", {ADDRESS}), patch.object(worker_setup, "on_missed", None), \
         patch.object(worker_setup, "answers", return_value=True), \
         patch.object(server.projects, "active_project", return_value=PROJECT), \
         patch.object(server, "_push_workers", side_effect=push), \
         patch.object(jobs, "_jobs", {"running": jobs.Job(id="running", book_name="fixture")}):
        server._catch_up_worker(ADDRESS)
        assert worker_setup.missed() == [ADDRESS]
        server._catch_up_worker(ADDRESS)
        assert worker_setup.missed() == []
        assert attempts == [ADDRESS, ADDRESS]


def test_removed_worker_with_no_remaining_setup_does_not_retry_forever():
    with patch.object(worker_setup, "_missed", {ADDRESS}), patch.object(worker_setup, "on_missed", None), \
         patch.object(server.llm_setup, "stored", return_value=False), \
         patch.object(server.audio_setup, "worker_results", return_value=[]):
        assert server._push_workers(PROJECT, only=ADDRESS) == []
        assert worker_setup.missed() == []


if __name__ == "__main__":
    tests = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"{len(tests)} worker retry checks passed")

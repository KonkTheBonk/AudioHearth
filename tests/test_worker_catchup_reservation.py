"""Worker recovery reserves project identity and model-server mutation."""
# hardening-gate: isolated
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = tempfile.TemporaryDirectory(prefix="catchup-reservation-")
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
        with jobs.exclusive("switch project"):
            active[0] = Path(SCRATCH.name) / "B"
        return True
    def push(project, only=None):
        assert jobs.exclusive_holder() == "catch up a worker"
        for operation in (lambda: jobs.exclusive("switch project").__enter__(),
                          lambda: jobs.start(lambda **kw: None, book_name="B")):
            try:
                operation()
            except jobs.BookBusyError:
                pass
            else:
                raise AssertionError("recovery admitted a competing mutation")
        pushed.append((project.name, only))
        return []
    with patch.object(worker_setup, "answers", side_effect=ping), \
         patch.object(server.projects, "active_project", side_effect=lambda: active[0]), \
         patch.object(server, "_push_workers", side_effect=push), \
         patch.object(worker_setup, "_mark"):
        server._catch_up_worker(ADDRESS)
    assert pushed == [("B", ADDRESS)], pushed
    assert jobs.exclusive_holder() is None


def test_a_switch_or_job_winning_admission_leaves_recovery_pending():
    with patch.object(worker_setup, "answers", return_value=True), \
         patch.object(server, "_push_workers") as push, \
         patch.object(worker_setup, "_mark") as mark:
        with jobs.exclusive("switch project"):
            server._catch_up_worker(ADDRESS)
        with patch.object(jobs, "_jobs", {"running": jobs.Job(id="running", book_name="B")}):
            server._catch_up_worker(ADDRESS)
        push.assert_not_called()
        mark.assert_not_called()


def test_an_offline_worker_does_not_reserve_the_machine():
    with patch.object(worker_setup, "answers", return_value=False), \
         patch.object(jobs, "exclusive") as reserve:
        server._catch_up_worker(ADDRESS)
        reserve.assert_not_called()


def test_a_failed_push_releases_the_reservation():
    with patch.object(worker_setup, "answers", return_value=True), \
         patch.object(server.projects, "active_project", return_value=Path(SCRATCH.name)), \
         patch.object(server, "_push_workers", side_effect=RuntimeError("fixture failure")):
        try:
            server._catch_up_worker(ADDRESS)
        except RuntimeError:
            pass
        else:
            raise AssertionError("failure was hidden")
    assert jobs.exclusive_holder() is None


if __name__ == "__main__":
    tests = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"{len(tests)} worker reservation checks passed")

"""A change to a book and a job for it cannot overlap (#34).

    .venv/bin/python tests/test_book_hold.py

Sixteen endpoints asked "is a job running for this book?" and then changed it
as a second step: a job could start in between and write the same files.
jobs.hold_book() makes the check and the change one reservation, under the
lock job admission uses. Temp state only; no job does real work.
"""
# hardening-gate: isolated
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import jobs  # noqa: E402

jobs._release_gpu_when_idle = lambda: None      # no model server is ever asked


def _settle():
    """Wait for the previous test's jobs to finish (they run in threads)."""
    import time
    deadline = time.monotonic() + 5
    while any(j.status == "running" for j in jobs._jobs.values()) and time.monotonic() < deadline:
        time.sleep(0.01)


def _refused(fn) -> bool:
    try:
        fn()
    except jobs.BookBusyError:
        return True
    return False


def test_no_job_starts_for_a_held_book():
    _settle()
    with jobs.hold_book("Book", "removing a volume"):
        assert _refused(lambda: jobs.start(lambda **kw: None, book_name="Book"))
        job = jobs.start(lambda **kw: None, book_name="Other")      # another book is not held
        assert job
    started = jobs.start(lambda **kw: None, book_name="Book")
    assert started, "the hold is released"


def test_a_book_with_a_running_job_cannot_be_held():
    gate = threading.Event()
    jobs.start(lambda progress_callback, cancel_event: gate.wait(5), book_name="Busy")
    try:
        assert _refused(lambda: jobs.hold_book("Busy", "x").__enter__())
    finally:
        gate.set()


def test_the_same_thread_may_hold_again_another_may_not():
    with jobs.hold_book("Book", "outer"):
        with jobs.hold_book("Book", "inner"):
            pass
        assert "Book" in jobs._held, "the inner hold must not release the outer one"
        other = []
        t = threading.Thread(target=lambda: other.append(_refused(lambda: jobs.hold_book("Book", "y").__enter__())))
        t.start(); t.join()
        assert other == [True]
    assert "Book" not in jobs._held


def test_a_held_book_and_a_project_switch_exclude_each_other():
    _settle()
    with jobs.hold_book("Book", "a change to the book"):
        assert _refused(lambda: jobs.exclusive("switch project").__enter__())
    with jobs.exclusive("switch project"):
        assert _refused(lambda: jobs.hold_book("Book", "x").__enter__())


def test_a_failure_inside_releases_the_hold():
    try:
        with jobs.hold_book("Book", "x"):
            raise ValueError("fixture")
    except ValueError:
        pass
    assert "Book" not in jobs._held


def test_the_endpoints_answer_409_with_their_own_message():
    sys.path.insert(0, str(ROOT / "web"))
    import server
    from fastapi import HTTPException
    gate = threading.Event()
    jobs.start(lambda progress_callback, cancel_event: gate.wait(5), book_name="Endpoint")
    try:
        try:
            with server._hold_book("Endpoint", "A job is running for this book -- wait for it to finish first."):
                raise AssertionError("held a book with a job running")
        except HTTPException as e:
            assert e.status_code == 409 and e.detail.startswith("A job is running for this book"), e.detail
    finally:
        gate.set()
    source = (ROOT / "web" / "server.py").read_text(encoding="utf-8")
    assert "if jobs.active_for_book(name):\n        raise" not in source, "a check-then-change endpoint is left"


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
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

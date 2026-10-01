"""A failing job must end as "failed" -- found live on 2026-10-01.

jobs.py recorded each failure with errlog.record("job", msg, ..., kind=job.kind),
and `kind` is record()'s own first parameter. Python raised TypeError at the
call site -- inside the `except` block, BEFORE `job.status = "failed"`. So every
job that failed stayed "running" forever: its event stream never closed, and
because one job per book is enforced, the book refused every later job with a
409 until the server restarted. A crawl_check on Zenith of Sorcery did exactly
that.

No real service is touched: the GPU-release step at the end of every job is
stubbed, so this can never unload a TTS model mid-render.
"""
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

import errlog  # noqa: E402
import jobs  # noqa: E402

jobs._release_gpu_when_idle = lambda: None


def _with_log(test):
    path = Path(tempfile.mkdtemp()) / "errors.jsonl"
    saved = errlog.log_path
    errlog.log_path = lambda: path
    try:
        test(path)
    finally:
        errlog.log_path = saved


def _wait(job_id, timeout=10):
    deadline = time.monotonic() + timeout
    while jobs.get(job_id).status == "running":
        assert time.monotonic() < deadline, "job still 'running' -- the failure path did not finish"
        time.sleep(0.05)
    return jobs.get(job_id)


def test_a_failing_job_ends_failed_and_frees_its_book():
    def check(path):
        def boom(progress_callback, cancel_event):
            raise RuntimeError("This book wasn't ingested from a link")
        job = _wait(jobs.start(boom, book_name="Test Book", kind="crawl_check"))
        assert job.status == "failed", job.status
        assert "wasn't ingested" in job.error
        # the book must not stay locked
        later = _wait(jobs.start(lambda progress_callback, cancel_event: "ok", book_name="Test Book", kind="next"))
        assert later.status == "done"
        line = path.read_text().strip().splitlines()[-1]
        assert '"kind": "job"' in line and '"job_kind": "crawl_check"' in line, line
    _with_log(check)


def test_record_never_raises_on_a_clashing_context_key():
    """The guarantee errlog states, held against any caller."""
    def check(path):
        errlog.record("job", "msg", kind="crawl_check", message="clash", exc=ValueError("x"))
        line = path.read_text()
        assert '"kind": "job"' in line, "a context key overwrote the entry's own kind"
        assert '"context_kind": "crawl_check"' in line and '"context_message": "clash"' in line, line
    _with_log(check)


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

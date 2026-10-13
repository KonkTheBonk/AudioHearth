"""Every job's events are also written to the project's Data/Logs/jobs/ (2026-10-13).

    .venv/bin/python tests/test_job_log.py

The in-memory history died with the process, so nothing could say afterwards
how often a rewrite pass hit the token cap (issue #80) or why an update needed
several rounds. Temp dirs only; no model is called.
"""
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

import jobs  # noqa: E402

jobs._release_gpu_when_idle = lambda: None      # never the live servers


def _wait(job_id):
    for _ in range(300):
        if jobs.get(job_id).status != "running":
            return jobs.get(job_id)
        time.sleep(0.01)
    raise AssertionError("the job never finished")


def _lines(folder):
    [log] = sorted((folder / "jobs").glob("*.jsonl"))
    return log, [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_a_job_writes_every_event_and_how_it_ended():
    folder = Path(tempfile.mkdtemp())

    def work(progress_callback, cancel_event):
        def burst(n):
            for k in range(50):
                progress_callback({"message": f"[enhance] call {n}.{k}", "n_tokens": 24000, "hit_token_cap": k == 7})
        threads = [threading.Thread(target=burst, args=(n,)) for n in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        progress_callback({"message": "done", "current": 1, "total": 1, "obj": Path("/x")})
        return {"ok": True}

    _wait(jobs.start(work, book_name="B1", kind="enhance", log_dir=folder))
    log, lines = _lines(folder)
    assert " enhance " in log.name, log.name
    assert lines[0]["event"] == "started" and lines[0]["kind"] == "enhance" and lines[0]["book"] == "B1"
    assert lines[-1] == {**lines[-1], "event": "finished", "status": "done", "error": None}
    calls = [l for l in lines if l.get("message", "").startswith("[enhance]")]
    assert len(calls) == 200 and sum(l["hit_token_cap"] for l in calls) == 4, "every line whole, none lost"
    assert all("t" in l for l in lines) and lines[-2]["obj"] == "/x", "anything not JSON is written as text"


def test_a_failed_job_says_why():
    folder = Path(tempfile.mkdtemp())

    def work(progress_callback, cancel_event):
        progress_callback({"message": "starting"})
        raise RuntimeError("the worker went away")
    _wait(jobs.start(work, book_name="B2", kind="update", log_dir=folder))
    _, lines = _lines(folder)
    assert lines[-1]["status"] == "failed" and "the worker went away" in lines[-1]["error"], lines[-1]
    assert any("ERROR: RuntimeError" in (l.get("message") or "") for l in lines)


def test_old_logs_are_pruned_and_no_folder_means_no_file():
    folder = Path(tempfile.mkdtemp())
    (folder / "jobs").mkdir()
    for n in range(jobs.JOB_LOGS_KEPT + 5):
        (folder / "jobs" / f"2026-01-01 {n:06d} x {n}.jsonl").write_text("{}\n")
    _wait(jobs.start(lambda progress_callback, cancel_event: None, book_name="B3", kind="chunk", log_dir=folder))
    kept = sorted((folder / "jobs").glob("*.jsonl"))
    assert len(kept) == jobs.JOB_LOGS_KEPT and kept[0].name == "2026-01-01 000006 x 6.jsonl", kept[0].name
    job = _wait(jobs.start(lambda progress_callback, cancel_event: None, book_name="B4", kind="chunk"))
    assert job.log_path is None and job.status == "done"


def test_a_log_that_cannot_be_written_never_stops_the_job():
    blocker = Path(tempfile.mkdtemp()) / "file"
    blocker.write_text("not a folder")
    job = _wait(jobs.start(lambda progress_callback, cancel_event: progress_callback({"message": "x"}) or 7,
                           book_name="B5", kind="chunk", log_dir=blocker))
    assert job.status == "done" and job.result == 7 and job.log_path is None


def test_a_running_job_streams_its_events_to_the_page():
    """What the page reads (GET /api/jobs/<id>/events -> stream_events). 0.4.7
    put _open_log between Job's methods, so history_from became a function
    nested in it: every job's stream died, and the page said "Lost the
    connection to the server" (the serial check, 2026-10-13). Nothing here
    streamed a job, so no test saw it."""
    import asyncio
    folder = Path(tempfile.mkdtemp())
    release = threading.Event()

    def work(progress_callback, cancel_event):
        progress_callback({"message": "first"})
        release.wait(5)
        progress_callback({"message": "second"})
        return 1

    job_id = jobs.start(work, book_name="B6", kind="crawl_check", log_dir=folder)

    async def read():
        seen = []
        async for event in jobs.stream_events(job_id):
            seen.append(event.get("message"))
            if event.get("message") == "first":
                release.set()
        return seen
    seen = asyncio.run(read())
    assert seen[:2] == ["first", "second"], seen
    assert _wait(job_id).status == "done"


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

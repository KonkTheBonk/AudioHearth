"""Minimal background-job tracking for long-running pipeline stages.

No task-queue framework (Celery/RQ) -- matches this project's existing
preference for plain `ThreadPoolExecutor`-style concurrency over a heavier
dependency, and at this scale (one job running at a time in practice, since
every stage already serializes on the shared LLM/TTS/seed-vc servers
anyway) a thread-per-job model is enough.

Each job keeps a full, append-only `history` of its structured progress
events (dicts, see character_modeling.py's run_phase_a docstring for the
event shape) rather than a one-shot `Queue`. Found live why this matters:
a `Queue` is consumed as it's read, so a client that reloads the page mid-
job (or a background executor thread left dangling by a dropped
connection) can silently eat events a *new* connection would never see
again -- the job kept running server-side the whole time, but the UI lost
all track of it. `stream_events(job_id, start_index)` instead replays
`history` from any index and then polls forward -- a reconnecting client
just asks for the full history from 0, a live one continues from wherever
it left off.

Each job also gets a `threading.Event` for graceful cancellation -- see
`cancel()`. A Python thread can't be forcibly interrupted from outside, so
this only stops a job at whatever checkpoint the underlying lib function
checks it at (between chunks/units, not mid-call) -- bounded by however
long the in-flight LLM call takes. For a call that's actually stuck (not
just slow), the real fix is force-stopping the LLM server itself
(web/server.py's /api/llm/force-stop), not this event.
"""
import asyncio
import json
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import breeze_tts
import errlog
import llm
import seed_vc
import tts

POLL_INTERVAL = 0.3  # seconds between history-catch-up checks in stream_events

# _jobs otherwise grows for the process's entire lifetime, retaining every
# job's full event history -- fine for a short session, not for one left
# running for days. Pruned down to MAX_RETAINED_JOBS - PRUNE_MARGIN (not
# right at the cap) so pruning doesn't fire on almost every subsequent job
# start once the cap is first reached.
MAX_RETAINED_JOBS = 200
PRUNE_MARGIN = 50

# Every job's events, also on disk: <log_dir>/jobs/<date time> <kind> <id>.jsonl,
# one JSON object per line (2026-10-13). The history above dies with the
# process, and it was the only record of what a run did -- a rewrite pass's
# per-call token counts and TRUNCATED marks (issue #80), why an update needed
# several rounds: nothing survived a restart but errors.jsonl. Best effort:
# a write that fails never touches the job. The oldest files beyond this many
# are removed when a job starts.
JOB_LOGS_KEPT = 300


@dataclass
class Job:
    id: str
    book_name: Optional[str] = None
    kind: Optional[str] = None  # "extract" | "chunk" | "enrich" -- lets the UI know which panel to re-attach to
    history: list = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    status: str = "running"  # running -> done | failed | cancelled
    error: Optional[str] = None
    result: object = None
    created_at: float = field(default_factory=time.monotonic)
    log_path: Optional[Path] = None
    _hist_lock: threading.Lock = field(default_factory=threading.Lock)

    def push(self, event: dict) -> None:
        with self._hist_lock:
            self.history.append(event)
            self._write(event)

    def _write(self, event: dict) -> None:
        """One line in the job's log file. Caller holds _hist_lock, so lines
        from the job's worker threads never interleave."""
        if self.log_path is None:
            return
        try:
            line = json.dumps({"t": datetime.now().isoformat(timespec="milliseconds"), **event},
                              ensure_ascii=False, default=str)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            self.log_path = None          # a disk that refuses once is not retried per event

    def history_from(self, index: int) -> list:
        with self._hist_lock:
            return self.history[index:]


def _open_log(job: Job, log_dir) -> None:
    """Give `job` its log file under <log_dir>/jobs/, removing the oldest
    beyond JOB_LOGS_KEPT. Never raises: a job without a log still runs."""
    try:
        folder = Path(log_dir) / "jobs"
        folder.mkdir(parents=True, exist_ok=True)
        old = sorted(folder.glob("*.jsonl"))
        for stale in old[:max(0, len(old) - JOB_LOGS_KEPT + 1)]:
            stale.unlink(missing_ok=True)
        job.log_path = folder / f"{datetime.now():%Y-%m-%d %H%M%S} {job.kind or 'job'} {job.id[:8]}.jsonl"
        job._write({"job": job.id, "kind": job.kind, "book": job.book_name, "event": "started"})
    except Exception:
        job.log_path = None


_jobs: dict[str, Job] = {}
_lock = threading.Lock()


class BookBusyError(Exception):
    """Raised by start() when a job is already running for the same book --
    found live: running two extraction jobs back to back (a resumability
    test, immediately re-triggering before the first had actually finished
    Phase B2 in the background) raced both onto the same Characters/*.md
    files, re-consolidating characters the first job hadn't gotten to yet
    but the second one's hash-check had no way to know were "already
    claimed." Resumability's hash-checking prevents *redoing* genuinely
    complete work, but nothing previously stopped two jobs from racing on
    the same in-progress book at once -- this closes that gap directly,
    rather than trying to make concurrent writes to the same files safe.
    """


def _prune_locked() -> None:
    """Caller must hold _lock. Drops the oldest *finished* jobs once the
    total exceeds MAX_RETAINED_JOBS -- never touches a job that's still
    running, so this can't break reconnect-after-reload for an in-progress
    or just-finished job (the just-finished one is always among the most
    recent, never among the ones pruned).
    """
    if len(_jobs) <= MAX_RETAINED_JOBS:
        return
    finished = sorted(
        (j for j in _jobs.values() if j.status != "running"),
        key=lambda j: j.created_at,
    )
    n_to_drop = len(_jobs) - (MAX_RETAINED_JOBS - PRUNE_MARGIN)
    for j in finished[:max(n_to_drop, 0)]:
        del _jobs[j.id]


def _release_gpu_when_idle() -> None:
    """Hand the card back once the last running job finishes.

    The TTS server's own `TTS_IDLE_UNLOAD_SECONDS=600` watchdog is not a
    substitute, confirmed live: it only fires after 600s with *no requests
    at all*, and every `/api/status` poll, `chapter_status()` call and
    `_registered_voices()` lookup touches the server and resets its idle
    timer. A browser tab left open on the status panel therefore pins a
    model in VRAM indefinitely -- observed holding ~10.7GB of VoiceDesign
    with nothing running at all, on a 16GB card where the next LLM stage
    wants ~13GB. That's the exact collision the one-model-at-a-time rule
    exists to prevent (see TTS_SETUP.md), so it can't be left to a timer
    that a UI poll silently defeats.

    Only unloads when *nothing* is left running. `start()` registers a job
    with status "running" before its thread is launched, so a job that has
    been queued but hasn't begun executing is still visible here -- there's
    no window where a pending job looks like an idle system.

    Best-effort by design: a failure to unload must never turn a finished
    job into a failed one, and seed-vc in particular is profile-gated and
    frequently not running at all (see ai-tts/docker-compose.yaml), so an
    unreachable service here is an ordinary outcome, not an error.
    """
    with _lock:
        if any(j.status == "running" for j in _jobs.values()):
            return
    # llm.release_dedicated: the one-card Gemma instances bypass model-router,
    # so nothing else would ever evict them -- left loaded they pin ~12 GB on
    # each card, the display card included. model-router's residents are the
    # user's and are left alone.
    # *_all: narration and emotion packs spread over every enabled server.
    # breeze_tts.unload_all: a Breeze project's servers; in a Qwen project
    # they are stopped and the call costs a refused connection.
    for unload in (tts.unload_all, seed_vc.unload_all, breeze_tts.unload_all, llm.release_dedicated):
        try:
            unload()
        except Exception:
            pass


class JobsRunningError(BookBusyError):
    """exclusive() refused: jobs are running. `kinds` says which."""

    def __init__(self, kinds: list):
        self.kinds = kinds
        super().__init__(f"Something is running ({', '.join(kinds)}).")


# Set while exclusive() holds the machine: a project switch, a setup being
# applied. start() refuses then, under the same lock exclusive() checked in.
_exclusive = {"what": None}
# Books held by hold_book(): {book: (what, holding thread)}. start() refuses a
# job for a held book, under the same lock hold_book checked in.
_held = {}


@contextmanager
def exclusive(what: str):
    """Run the body with no job running and none able to start (#7, #34).

    The check and the hold are ONE critical section with start(): checking
    list_active() and then switching left a window where a job could start in
    between and have its containers recreated under it. Raises
    JobsRunningError if any job is running, BookBusyError if something else
    holds it already.
    """
    with _lock:
        running = sorted({j.kind or "job" for j in _jobs.values() if j.status == "running"})
        if running:
            raise JobsRunningError(running)
        if _exclusive["what"]:
            raise BookBusyError(f"{_exclusive['what']} is in progress -- try again when it finishes.")
        if _held:
            book, (doing, _) = next(iter(_held.items()))
            raise BookBusyError(f"{doing} for {book!r} is in progress -- try again when it finishes.")
        _exclusive["what"] = what
    try:
        yield
    finally:
        with _lock:
            _exclusive["what"] = None


@contextmanager
def hold_book(book_name: str, what: str):
    """Run the body with no job running for `book_name` and none able to start
    for it -- the per-book exclusive() (#34). The old "is a job running?" check
    and the change after it were two steps, and a job could start in between
    and write the same files. Raises BookBusyError when a job runs for the
    book, it is held already, or the machine is (a project switch). The same
    thread may hold it again inside: one endpoint calling another's helper.
    """
    me = threading.get_ident()
    with _lock:
        holder = _held.get(book_name)
        if holder and holder[1] == me:
            nested = True
        else:
            nested = False
            if any(j.status == "running" and j.book_name == book_name for j in _jobs.values()):
                raise BookBusyError(f"A job is running for {book_name!r}.")
            if holder:
                raise BookBusyError(f"{holder[0]} for {book_name!r} is in progress -- try again when it finishes.")
            if _exclusive["what"]:
                raise BookBusyError(f"{_exclusive['what']} is in progress -- try again when it finishes.")
            _held[book_name] = (what, me)
    try:
        yield
    finally:
        if not nested:
            with _lock:
                _held.pop(book_name, None)


def start(fn: Callable, book_name: str = None, kind: str = None, prepare: Callable = None, log_dir=None) -> str:
    """Run `fn(progress_callback=..., cancel_event=...)` in a background
    thread, return its job id. `fn` should be a small lambda/partial closing
    over whatever it needs (vault, book, etc.) and forwarding both kwargs
    straight through to the underlying lib function -- every lib pipeline
    function now accepts both.

    Raises BookBusyError if a job is already running for `book_name` (when
    given) -- see BookBusyError's docstring for why this matters even
    though each stage is independently resumable.

    `prepare()`, when given, runs synchronously in the caller once the book
    is reserved and before the thread starts: the part of an operation that
    must not happen at all unless the job can run. A merge used to write the
    cast and THEN find the book busy, leaving the merge half done (PR #82
    review). If prepare raises, the reservation is dropped and the error
    propagates, so nothing runs.

    `log_dir`: where the job's events are also written (see JOB_LOGS_KEPT).
    """
    job = Job(id=str(uuid.uuid4()), book_name=book_name, kind=kind)
    with _lock:
        if _exclusive["what"]:
            raise BookBusyError(f"{_exclusive['what']} is in progress -- start this when it finishes.")
        if book_name in _held:
            raise BookBusyError(f"{_held[book_name][0]} for {book_name!r} is in progress -- start this when it finishes.")
        if book_name is not None and any(
            j.status == "running" and j.book_name == book_name for j in _jobs.values()
        ):
            raise BookBusyError(f"A job is already running for {book_name!r}.")
        _jobs[job.id] = job
        _prune_locked()
    if prepare is not None:
        try:
            prepare()
        except BaseException:
            with _lock:
                _jobs.pop(job.id, None)
            raise
    if log_dir is not None:
        _open_log(job, log_dir)

    def run():
        try:
            job.result = fn(progress_callback=job.push, cancel_event=job.cancel_event)
            job.status = "cancelled" if job.cancel_event.is_set() else "done"
        except Exception as e:
            # Push BEFORE the status flip, matching the success path above.
            # stream_events reads a batch, yields it, then returns as soon as
            # status != "running" -- so a reader landing between the two
            # closes the SSE stream without ever delivering the reason the
            # job failed, and the UI just sees the console stop.
            job.error = f"{type(e).__name__}: {e}"
            job.push({"message": f"ERROR: {job.error}"})
            # The SSE history dies with the process, and a failed run is
            # exactly what someone reads about afterwards. errlog never
            # raises, so this cannot make a failure worse.
            errlog.record("job", f"{job.kind or 'job'} failed", exc=e,
                          job_id=job.id, job_kind=job.kind, book=job.book_name)
            job.status = "failed"
        finally:
            with job._hist_lock:
                job._write({"event": "finished", "status": job.status, "error": job.error})
            # After the status assignments above, never before: this job must
            # already be out of "running" for the idle check to see the true
            # picture. In `finally` so a failed or cancelled job releases the
            # card just like a successful one -- those are exactly the cases
            # where a model would otherwise sit resident after the user has
            # stopped paying attention.
            _release_gpu_when_idle()

    threading.Thread(target=run, daemon=True).start()
    return job.id


def get(job_id: str) -> Optional[Job]:
    with _lock:
        return _jobs.get(job_id)


def cancel(job_id: str) -> bool:
    """Request graceful cancellation -- see module docstring for why this
    isn't instant. Returns False if the job doesn't exist."""
    job = get(job_id)
    if job is None:
        return False
    job.cancel_event.set()
    return True


def list_active() -> list:
    with _lock:
        return [j.id for j in _jobs.values() if j.status == "running"]


def exclusive_holder():
    """What holds exclusive() right now ("switch projects", ...), or None.
    Not a job -- nothing to cancel -- but stopping the server mid-way leaves
    containers half recreated, so the desktop app must wait for it."""
    with _lock:
        return _exclusive["what"]


def running() -> list:
    """Every running job, any book: [{job_id, kind, book}]."""
    with _lock:
        return [{"job_id": j.id, "kind": j.kind, "book": j.book_name}
                for j in _jobs.values() if j.status == "running"]


def active_for_book(book_name: str) -> list:
    """Running jobs for one book -- lets the UI, on page load or after
    ingest, discover "there's already a job going, re-attach to it" instead
    of only ever finding out via a 409 on the next button click.
    """
    with _lock:
        return [j for j in _jobs.values() if j.status == "running" and j.book_name == book_name]


async def stream_events(job_id: str, start_index: int = 0):
    """Async generator: replays history[start_index:], then polls forward
    until the job finishes. `start_index=0` (a fresh page load reconnecting
    to a job it doesn't have any history for) replays everything from the
    start; a client that's been listening continuously would pass its own
    running count instead, though in practice every caller here just wants
    the full replay -- the UI doesn't currently try to avoid re-processing
    events it's already seen, since re-rendering the same console lines is
    harmless.
    """
    job = get(job_id)
    if job is None:
        return
    i = start_index
    while True:
        batch = job.history_from(i)
        for event in batch:
            yield event
        i += len(batch)
        if job.status != "running":
            # Drain once more before closing. The reader can land between
            # run()'s final push and its status assignment, and without this
            # the last events -- including the ERROR line carrying the reason
            # a job failed -- are dropped and the console just stops.
            # Ordering in run() alone can't fix that: any gap between the two
            # statements is a gap this loop can fall into.
            for event in job.history_from(i):
                yield event
            return
        await asyncio.sleep(POLL_INTERVAL)

"""Failures have to survive the process that produced them.

    .venv/bin/python tests/test_errlog.py

Until now every failure went to exactly one place: the job's SSE history,
which lives in memory and dies with the server. That is fine while you are
watching and useless afterwards -- and afterwards is when it matters.

The motivating case: DEFAULT_MODEL named a preset the router had been renamed
away from, so every orphan-speaker inference failed and each one reported
"every retry returned an invalid response". A config error read as a model
that could not make up its mind, across labels as easy as "woman". One
recorded ModelNotServedError would have answered it in seconds.

The property that matters most here is the boring one: this must never raise.
A logger that throws inside an exception handler replaces a real error with
its own.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import errlog  # noqa: E402


class in_project:
    """Point the log at a temporary directory, as a loaded project would."""

    def __init__(self, root):
        self.root = Path(root)

    def __enter__(self):
        self.saved = errlog.log_dir
        errlog.log_dir = lambda: self.root / "logs"
        return errlog.log_path()

    def __exit__(self, *exc):
        errlog.log_dir = self.saved
        return False


def test_an_entry_lands_in_the_project_folder():
    with tempfile.TemporaryDirectory() as tmp:
        with in_project(tmp) as path:
            errlog.record("job", "narration failed", job_id="abc", book="A Book")
            assert path.is_file(), "no log written"
            entry = json.loads(path.read_text(encoding="utf-8").strip())
    assert entry["kind"] == "job"
    assert entry["message"] == "narration failed"
    assert entry["book"] == "A Book"
    assert entry["at"], "every entry needs a timestamp"


def test_an_exception_keeps_its_type_and_traceback():
    with tempfile.TemporaryDirectory() as tmp:
        with in_project(tmp) as path:
            try:
                raise ValueError("the router does not serve that name")
            except ValueError as e:
                errlog.record("job", "phase failed", exc=e, model="Some Preset")
            entry = json.loads(path.read_text(encoding="utf-8").strip())
    assert entry["error"].startswith("ValueError:"), entry["error"]
    assert "the router does not serve that name" in entry["error"]
    assert "test_errlog.py" in entry["traceback"], "the traceback should name where it came from"
    assert entry["model"] == "Some Preset"


def test_one_object_per_line_so_a_torn_write_costs_one_entry():
    with tempfile.TemporaryDirectory() as tmp:
        with in_project(tmp) as path:
            for i in range(5):
                errlog.record("orphan_speaker", f"label {i} failed", label=f"L{i}")
            lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 5, lines
    for line in lines:
        json.loads(line)          # each line stands alone


def test_logging_never_raises_however_broken_the_destination():
    """The one property worth more than the log itself."""
    saved = errlog.log_dir
    try:
        # A path that cannot be created: an existing FILE where the directory
        # has to go.
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "logs"
            blocker.write_text("not a directory", encoding="utf-8")
            errlog.log_dir = lambda: blocker
            errlog.record("job", "should not raise")

        errlog.log_dir = lambda: (_ for _ in ()).throw(RuntimeError("no project"))
        errlog.record("job", "should not raise either")
    finally:
        errlog.log_dir = saved


def test_context_that_cannot_be_serialized_is_kept_as_its_repr():
    """A lossy note beats a missing one -- and beats a TypeError inside an
    exception handler."""
    with tempfile.TemporaryDirectory() as tmp:
        with in_project(tmp) as path:
            errlog.record("job", "odd context", thing=object(), fine=3, skipped=None)
            entry = json.loads(path.read_text(encoding="utf-8").strip())
    assert entry["fine"] == 3
    assert "object object" in entry["thing"], entry["thing"]
    assert "skipped" not in entry, "a None is absent, not recorded as null"


def test_recent_returns_newest_first_and_filters_by_kind():
    with tempfile.TemporaryDirectory() as tmp:
        with in_project(tmp):
            errlog.record("job", "first")
            errlog.record("narration_chunk", "chunk 5007 ran away", chunk=5007)
            errlog.record("job", "last")
            newest = errlog.recent(limit=10)
            chunks = errlog.recent(limit=10, kind="narration_chunk")
    assert [e["message"] for e in newest] == ["last", "chunk 5007 ran away", "first"]
    assert [e["chunk"] for e in chunks] == [5007]


def test_a_full_log_rotates_rather_than_losing_the_line_that_explains_it():
    """A run that fails 3,000 times must not push out the first entry, which
    is usually the one that says why."""
    saved_max = errlog.MAX_BYTES
    errlog.MAX_BYTES = 400
    try:
        with tempfile.TemporaryDirectory() as tmp:
            with in_project(tmp) as path:
                for i in range(40):
                    errlog.record("job", f"failure number {i} with some padding text")
                rotated = list(path.parent.glob("errors.*.jsonl"))
        assert rotated, "the log grew past the cap without rotating"
    finally:
        errlog.MAX_BYTES = saved_max


def test_it_falls_back_to_a_gitignored_folder_with_no_project():
    """`local/` is gitignored, so a pre-project install still gets a log and it
    still never reaches version control."""
    saved = errlog.log_dir
    try:
        errlog.log_dir = saved          # the real one
        import projects
        saved_active = projects.active_project
        projects.active_project = lambda: None
        try:
            assert errlog.log_dir() == errlog.app_paths.state("local", "logs"), errlog.log_dir()
        finally:
            projects.active_project = saved_active
    finally:
        errlog.log_dir = saved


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

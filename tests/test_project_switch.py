"""Switching projects (#7): the right book, no job slipping in, and no
half-switched state.

Three regressions reproduced on 2026-09-25 and fixed here:

  * Loading a project left the PREVIOUS project's book selected, so every
    path resolved -- or was created -- as `<new project>/<old book>/`.
  * The busy check and the switch were two steps. A job could start between
    them and have its containers recreated under it.
  * A failed container recreate left config on the new project while the
    containers were wherever the failure left them.

No container is touched: tts_mounts and the setup writers are stubbed.
"""
import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
import os  # noqa: E402
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()   # never an inherited one: it reached a real worker (2026-10-09)

import jobs  # noqa: E402
import projects  # noqa: E402

jobs._release_gpu_when_idle = lambda: None


def _project(title=None, book_dirs=(), notes_at_root=False):
    root = Path(tempfile.mkdtemp())
    project = root / "Proj"
    project.mkdir()
    manifest = {"source": {"title": title}} if title else {}
    (project / f"Proj{projects.MANIFEST_SUFFIX}").write_text(json.dumps(manifest))
    for name in book_dirs:
        (project / name).mkdir()
        (project / name / f"{name}.txt").write_text("text")
    if notes_at_root:
        (project / "characters.json").write_text("[]")
    return root, project


def test_book_of_reads_the_projects_own_book():
    cases = [
        (dict(title="Book B", book_dirs=["Book B"]), "Book B", "title confirmed by its folder"),
        (dict(book_dirs=["Book B"]), "Book B", "no title recorded: the one book folder"),
        (dict(title="Old Name", book_dirs=["New Name"]), "New Name", "folder renamed by hand"),
        (dict(), None, "an empty project selects nothing"),
        (dict(notes_at_root=True), "Proj", "a pre-subfolder project's book is named after it"),
    ]
    for kwargs, expected, why in cases:
        root, project = _project(**kwargs)
        try:
            assert projects.book_of(project) == expected, f"{why}: got {projects.book_of(project)!r}"
        finally:
            shutil.rmtree(root, ignore_errors=True)


def test_exclusive_refuses_while_a_job_runs():
    release = threading.Event()
    job_id = jobs.start(lambda progress_callback, cancel_event: release.wait(5), kind="narrate")
    try:
        try:
            with jobs.exclusive("switch projects"):
                raise AssertionError("entered while a job was running")
        except jobs.JobsRunningError as e:
            assert e.kinds == ["narrate"], e.kinds
    finally:
        release.set()
        for _ in range(100):
            if jobs.get(job_id).status != "running":
                break
            threading.Event().wait(0.05)


def test_no_job_can_start_while_a_switch_holds_the_machine():
    with jobs.exclusive("switch projects"):
        try:
            jobs.start(lambda progress_callback, cancel_event: None, book_name="B", kind="chunk")
        except jobs.BookBusyError as e:
            assert "switch projects" in str(e)
        else:
            raise AssertionError("a job started in the middle of a switch")
        try:
            with jobs.exclusive("change the LLM setup"):
                raise AssertionError("two exclusive holds at once")
        except jobs.BookBusyError:
            pass
    job_id = jobs.start(lambda progress_callback, cancel_event: None, kind="chunk")
    assert jobs.get(job_id) is not None, "the hold must be released afterwards"


def _with_server(check):
    """server._switch_project with every side effect recorded instead of done."""
    import server
    calls = {"switch": [], "set_project": [], "files": []}
    saved = (server.tts_mounts.switch_to, server._apply_project_files, server.config.set_project,
             server.projects.active_project, server.narration.reset_voice_fingerprints)
    server._apply_project_files = lambda path: calls["files"].append(Path(path).name) or ([], [], None, [])
    server.config.set_project = lambda path, book_name=None: calls["set_project"].append((Path(path).name, book_name))
    server.narration.reset_voice_fingerprints = lambda: None
    try:
        check(server, calls)
    finally:
        (server.tts_mounts.switch_to, server._apply_project_files, server.config.set_project,
         server.projects.active_project, server.narration.reset_voice_fingerprints) = saved


def test_a_switch_selects_the_new_projects_book():
    root, project = _project(title="Book B", book_dirs=["Book B"])

    def check(server, calls):
        server.projects.active_project = lambda: Path("/old/Previous")
        server.tts_mounts.switch_to = lambda path, extra=None, stop=(), recreate=(): calls["switch"].append(Path(path).name) or {}
        server._switch_project(project)
        assert calls["set_project"] == [("Proj", "Book B")], calls["set_project"]
    try:
        _with_server(check)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_a_failed_switch_goes_back_to_the_previous_project():
    root, project = _project(title="Book B", book_dirs=["Book B"])

    def check(server, calls):
        server.projects.active_project = lambda: Path("/old/Previous")

        def switch(path, extra=None, stop=(), recreate=()):
            calls["switch"].append(Path(path).name)
            if Path(path).name == "Proj":
                raise RuntimeError("podman-compose up failed")
            return {}
        server.tts_mounts.switch_to = switch
        try:
            server._switch_project(project)
        except server.HTTPException as e:
            assert "Switched back to Previous" in e.detail, e.detail
        else:
            raise AssertionError("a failed recreate must be reported")
        assert calls["switch"] == ["Proj", "Previous"], calls["switch"]
        assert calls["files"] == ["Proj", "Previous"], "the previous project's setup files must be restored too"
        assert calls["set_project"] == [], "config must not move to a project whose switch failed"
    try:
        _with_server(check)
    finally:
        shutil.rmtree(root, ignore_errors=True)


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

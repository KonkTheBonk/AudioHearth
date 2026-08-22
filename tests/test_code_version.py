"""The running process must be able to tell that it is out of date.

Python loads a module once, so a .py edited after startup is invisible to the
process executing it -- and to the user, who watched the file change and has no
way to know it is not the file running. Found live: a change landed on disk
while a multi-hour job was running and the job silently used the old code.
"""
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import code_version  # noqa: E402


def tree():
    root = Path(tempfile.mkdtemp())
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "b.py").write_text("y = 2\n", encoding="utf-8")
    return root


def test_unchanged_tree_is_silent():
    root = tree()
    snap = code_version.snapshot([root])
    assert code_version.changes_since(snap, [root]) == []


def test_edit_is_detected():
    root = tree()
    snap = code_version.snapshot([root])
    (root / "a.py").write_text("x = 2\n", encoding="utf-8")
    changed = code_version.changes_since(snap, [root])
    assert [c["kind"] for c in changed] == ["modified"], changed
    assert changed[0]["path"].endswith("a.py")


def test_new_file_is_detected():
    """A module the process has never imported is as invisible as an edit."""
    root = tree()
    snap = code_version.snapshot([root])
    (root / "c.py").write_text("z = 3\n", encoding="utf-8")
    changed = code_version.changes_since(snap, [root])
    assert [c["kind"] for c in changed] == ["added"], changed


def test_deleted_file_is_detected():
    root = tree()
    snap = code_version.snapshot([root])
    (root / "sub" / "b.py").unlink()
    changed = code_version.changes_since(snap, [root])
    assert [c["kind"] for c in changed] == ["removed"], changed


def test_touch_without_content_change_is_not_reported():
    """An alarm that fires during normal work is one nobody reads. A formatter
    rewriting a file unchanged, or a git checkout restoring identical bytes,
    must stay silent."""
    root = tree()
    snap = code_version.snapshot([root])
    time.sleep(0.01)
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")  # same bytes, new mtime
    assert code_version.changes_since(snap, [root]) == []


def test_pycache_and_tests_are_ignored():
    root = tree()
    for d in ("__pycache__", "tests"):
        (root / d).mkdir()
        (root / d / "junk.py").write_text("q = 0\n", encoding="utf-8")
    snap = code_version.snapshot([root])
    assert not any("junk" in k for k in snap), snap.keys()
    (root / "__pycache__" / "junk.py").write_text("q = 9\n", encoding="utf-8")
    assert code_version.changes_since(snap, [root]) == []


def test_describe_is_empty_when_clean():
    assert code_version.describe([]) == ""


def test_describe_names_the_files_and_says_what_to_do():
    root = tree()
    snap = code_version.snapshot([root])
    (root / "a.py").write_text("x = 2\n", encoding="utf-8")
    msg = code_version.describe(code_version.changes_since(snap, [root]), root)
    assert "a.py" in msg and "restart" in msg.lower(), msg


def test_missing_root_is_not_an_error():
    assert code_version.snapshot([Path("/nonexistent-xyz")]) == {}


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

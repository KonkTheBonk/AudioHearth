"""An atomic write must create the directory it writes into.

    .venv/bin/python tests/test_atomic_write_dirs.py

atomic_write_text creates its temp file INSIDE the destination directory --
it has to, because os.replace is only atomic within one filesystem. So a
missing directory surfaces as a FileNotFoundError naming the temp path, which
reads like a vanished scratch file rather than a directory that was never
created:

    No such file or directory:
    '.../narration/.Chapter Book 1 19.manifest.json._l0px7hg.tmp'

Found live. Resetting a book's vault data removed narration/, and the pooled
batch narration path -- unlike the single-chapter one, which mkdirs -- never
recreated it, so "Generate all chapters" failed on every chapter with an error
that pointed at a temp file nobody had ever heard of.
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import fileio  # noqa: E402


def test_a_missing_directory_is_created():
    target = Path(tempfile.mkdtemp()) / "narration" / "Chapter Book 1 19.manifest.json"
    fileio.atomic_write_text(target, '{"chunks": []}')
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == '{"chunks": []}'


def test_nested_directories_are_created():
    target = Path(tempfile.mkdtemp()) / "a" / "b" / "c" / "f.json"
    fileio.atomic_write_text(target, "x")
    assert target.is_file()


def test_an_existing_file_is_still_replaced_atomically():
    """The guarantee this function exists for must survive the mkdir: a write
    over an existing file leaves no temp file behind and no partial content."""
    d = Path(tempfile.mkdtemp())
    target = d / "sub" / "f.json"
    fileio.atomic_write_text(target, "first")
    fileio.atomic_write_text(target, "second")
    assert target.read_text(encoding="utf-8") == "second"
    assert [p.name for p in (d / "sub").iterdir()] == ["f.json"], list((d / "sub").iterdir())


def test_a_failed_write_leaves_no_temp_file():
    d = Path(tempfile.mkdtemp())
    target = d / "sub" / "f.json"

    try:
        fileio.atomic_write_text(target, 123)  # f.write() rejects a non-str
    except TypeError:
        pass
    else:
        raise AssertionError("the write should have failed")
    assert not target.exists()
    assert list((d / "sub").iterdir()) == [], list((d / "sub").iterdir())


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

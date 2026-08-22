"""Notes from a dead labelling scheme must not be read as current.

Phase A only ever writes note folders, and read_character_notes globs
"Chapter *", so a folder left by an older labelling scheme is
indistinguishable on disk from a live one.

Observed live. The volume prefix was spelled out ("B1 3.01" -> "Book 1
3.01"), Phase A correctly re-extracted into new folders, the 28 old ones
stayed, and Phase B read 354 notes that were really 177 -- every character
present twice under two identities. B1 clustered that mess and dropped a main
character with 98 spoken lines out of the cast entirely, with nothing
reporting a problem.

Any change to labels does this: a re-detect, adding or removing a book, or
changing how the prefix is built.
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling as cm  # noqa: E402

NOTE = """---
character: Xiao
aliases: []
age: unknown
sex: female
voice_description: an old woman
---
She said something.
"""


def book_with(labels):
    v = Path(tempfile.mkdtemp())
    for lbl in labels:
        d = v / "book" / f"Chapter {lbl}"
        d.mkdir(parents=True)
        (d / "Xiao.md").write_text(NOTE)
    return v


def test_folders_for_dead_labels_are_identified():
    v = book_with(["B1 1", "Book 1 1"])
    stale = cm.stale_note_folders(v, "book", {"Book 1 1"})
    assert [p.name for p in stale] == ["Chapter B1 1"], [p.name for p in stale]


def test_current_labels_are_left_alone():
    v = book_with(["Book 1 1", "Book 1 2"])
    assert cm.stale_note_folders(v, "book", {"Book 1 1", "Book 1 2"}) == []


def test_reading_unfiltered_double_counts_the_same_character():
    """The bug, in one assertion: two labelling schemes on disk means every
    character is read twice, which is what B1 then tries to cluster."""
    v = book_with(["B1 1", "Book 1 1"])
    assert len(cm.read_character_notes(v, "book")) == 2


def test_reading_with_labels_sees_each_character_once():
    v = book_with(["B1 1", "Book 1 1"])
    notes = cm.read_character_notes(v, "book", labels={"Book 1 1"})
    assert len(notes) == 1
    assert notes[0]["character"] == "Xiao"


def test_no_labels_argument_keeps_the_old_behaviour():
    """Callers that cannot know the current unit set must still work."""
    v = book_with(["Book 1 1"])
    assert len(cm.read_character_notes(v, "book")) == 1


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

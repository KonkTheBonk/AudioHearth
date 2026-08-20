"""The "finished" flag must stay tied to what it was a decision about.

    .venv/bin/python tests/test_accepted_flag.py

Marking a chapter finished hides it from generation AND from QC. Stored as a
bare label, that survived a re-chunk, an accepted rewrite, or a chunk-window
change -- after any of which the chapter holds DIFFERENT content but stays
invisible, permanently, with no way to notice short of remembering.

Storing the script hash alongside makes the decision re-surface when its
subject changes, which is a better reading of set_accepted's own intent ("a
human decision shouldn't be destroyed by a regeneration") than an unguarded
list was: the decision is not destroyed, it is re-asked.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import narration  # noqa: E402
import qc  # noqa: E402

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"  {name}: expected {want!r}, got {got!r}")


LINES = [
    {"speaker": "NARRATOR", "text": "The room had gone cold.", "emotion": "neutral"},
    {"speaker": "OREN", "text": "Feck, that was lucky!", "emotion": "amused"},
]


def _book(tmp: Path, lines):
    book = tmp / "Book"
    (book / "script").mkdir(parents=True, exist_ok=True)
    (book / "narration").mkdir(parents=True, exist_ok=True)
    (book / "script" / "Chapter 1.json").write_text(json.dumps(lines), encoding="utf-8")
    return book


def main() -> int:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        _book(tmp, LINES)

        check("unmarked", narration.accepted_state(tmp, "Book", "1"), narration.ACCEPTED_NO)

        narration.set_accepted(tmp, "Book", "1", True)
        check("marked finished", narration.accepted_state(tmp, "Book", "1"), narration.ACCEPTED_YES)
        check("read_accepted still returns labels", narration.read_accepted(tmp, "Book"), {"1"})

        # The hash is recorded, not just the label.
        stored = json.loads((tmp / "Book" / "narration" / ".accepted.json").read_text())
        check("stored as a mapping", isinstance(stored, dict), True)
        check("hash recorded", bool(stored.get("1")), True)

        # Change the script -- what a re-chunk or an accepted rewrite does.
        changed = [dict(l) for l in LINES] + [{"speaker": "NARRATOR", "text": "A door closed.", "emotion": "neutral"}]
        (tmp / "Book" / "script" / "Chapter 1.json").write_text(json.dumps(changed), encoding="utf-8")
        check("goes stale when the chapter changes",
              narration.accepted_state(tmp, "Book", "1"), narration.ACCEPTED_STALE)

        # Re-confirming re-ties the decision to the current content.
        narration.set_accepted(tmp, "Book", "1", True)
        check("re-confirmed", narration.accepted_state(tmp, "Book", "1"), narration.ACCEPTED_YES)

        narration.set_accepted(tmp, "Book", "1", False)
        check("unmarked again", narration.accepted_state(tmp, "Book", "1"), narration.ACCEPTED_NO)
        check("removed from the file", narration.read_accepted(tmp, "Book"), set())

    # A pre-existing bare list is grandfathered, not invalidated -- refusing
    # it would retroactively un-finish a book to fix a problem it never had.
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        _book(tmp, LINES)
        (tmp / "Book" / "narration" / ".accepted.json").write_text(json.dumps(["1", "2"]), encoding="utf-8")
        check("legacy list still reads as finished",
              narration.accepted_state(tmp, "Book", "1"), narration.ACCEPTED_YES)
        check("legacy labels all load", narration.read_accepted(tmp, "Book"), {"1", "2"})
        check("legacy entry for a chapter with no script is still honoured",
              narration.accepted_state(tmp, "Book", "2"), narration.ACCEPTED_YES)

    # QC reports a stale accept, and says nothing about a valid one.
    check("qc flags a stale accept", bool(qc._check_stale_accept({"accepted_stale": True})), True)
    check("qc silent on a valid accept", qc._check_stale_accept({"accepted_stale": False}), None)
    check("registered in the pass", "stale_accept" in [c["id"] for c in qc.describe()], True)

    total = 14
    print(f"{total - len(failures)}/{total} passed")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

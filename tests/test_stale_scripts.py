"""Stranded scripts must not be read as live ones.

Unit labels are recomputed from the chapter list on every request and never
stored, so changing the labelling scheme (e.g. the volume prefix "B1 " ->
"Book 1 ") renames every unit while the scripts on disk keep their old
filenames. A reader that globs "Chapter *.json" cannot tell the stranded copy
from its replacement, and counts both.

Observed live: 28 orphaned scripts sat beside the 28 that replaced them and
every speaker tally was roughly doubled. That feeds cast tiering, which demotes
characters on line/chapter counts -- so a doubled tally silently re-tiers the
cast, and resolve_orphan_speakers mints stub cast members for speakers no live
chapter contains.

Same failure as test_stale_notes, in the script reader instead of the notes
reader.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import speaker_matching  # noqa: E402
import speaker_resolution  # noqa: E402

CHARACTERS = [{"name": "Oracle", "aliases": ["the little one"]}]
LINES = [("Oracle", "Hello."), ("THE WISP", "Who calls?"), ("Oracle", "Me.")]
LIVE = {"Book 1 1"}


def book_with(labels):
    """A book carrying a script under each of `labels`, contents identical."""
    v = Path(tempfile.mkdtemp())
    script_dir = v / "book" / "script"
    script_dir.mkdir(parents=True)
    payload = json.dumps([{"speaker": s, "text": t} for s, t in LINES], indent=2)
    for lbl in labels:
        (script_dir / f"Chapter {lbl}.json").write_text(payload, encoding="utf-8")
    return v


def test_tally_counts_each_line_once():
    v = book_with(["B1 1", "Book 1 1"])
    tally = speaker_matching.tally_speaking_lines(v, "book", CHARACTERS, labels=LIVE)
    assert tally["counts"]["Oracle"] == 2, tally["counts"]
    assert tally["unmatched"]["THE WISP"] == 1, tally["unmatched"]


def test_tally_unfiltered_double_counts():
    """The bug in one assertion, so the filter can't be quietly dropped."""
    v = book_with(["B1 1", "Book 1 1"])
    tally = speaker_matching.tally_speaking_lines(v, "book", CHARACTERS)
    assert tally["counts"]["Oracle"] == 4, tally["counts"]


def test_unmatched_samples_respect_labels():
    v = book_with(["B1 1", "Book 1 1"])
    samples = speaker_matching.collect_unmatched_speaker_samples(
        v, "book", CHARACTERS, labels=LIVE)
    assert samples["THE WISP"]["line_count"] == 1, samples["THE WISP"]
    assert samples["THE WISP"]["chapters"] == ["Book 1 1"], samples["THE WISP"]


def test_unmatched_samples_unfiltered_double_count():
    v = book_with(["B1 1", "Book 1 1"])
    samples = speaker_matching.collect_unmatched_speaker_samples(v, "book", CHARACTERS)
    assert samples["THE WISP"]["line_count"] == 2, samples["THE WISP"]


def test_unresolved_collection_respects_labels():
    v = book_with(["B1 1", "Book 1 1"])
    entries = speaker_resolution.collect_unresolved(v, "book", CHARACTERS, labels=LIVE)
    assert [e["speaker"] for e in entries] == ["THE WISP"], entries
    assert entries[0]["count"] == 1, entries[0]
    assert entries[0]["units"] == ["Book 1 1"], entries[0]
    assert all(p["unit"] == "Book 1 1" for p in entries[0]["passages"]), entries[0]["passages"]


def test_apply_skips_stranded_scripts():
    v = book_with(["B1 1", "Book 1 1"])
    changed = speaker_resolution.apply_resolutions(
        v, "book", {("Book 1 1", 1): "Oracle"}, labels=LIVE)
    assert changed["units"] == ["Book 1 1"], changed
    stranded = json.loads((v / "book" / "script" / "Chapter B1 1.json").read_text())
    assert stranded[1]["speaker"] == "THE WISP", "the stranded script was rewritten"
    live = json.loads((v / "book" / "script" / "Chapter Book 1 1.json").read_text())
    assert live[1]["speaker"] == "Oracle", live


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

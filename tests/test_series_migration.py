"""Chapter-label renaming: no stranded state, no collateral rewrites.

    .venv/bin/python tests/test_series_migration.py

Two failures are reproduced here as tests rather than described:

  * The two-phase rename (needed when a target is also a source, e.g.
    removing book 1 of 3 maps B2->B1 AND B3->B2) validated phase 2's targets
    only AFTER phase 1 had renamed every path to __mig__N. Phase 2 checks
    against a different `sources` set, so a pre-existing final target that
    phase 1 legitimately excused becomes a conflict there -- and the raise
    landed with the whole book under __mig__ names and no way back.

  * Label rewriting replaced every occurrence of the quoted label anywhere in
    a file. A single-chapter unit's label is a bare number, so a 40-chapter
    book migrating "40" -> "B1 40" would also rewrite a character whose `age`
    is the string "40". This cast has three such characters.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import series_migration as sm  # noqa: E402

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"  {name}: expected {want!r}, got {got!r}")


def _book(tmp: Path, labels) -> Path:
    book = tmp / "Book"
    for sub in ("script", "narration"):
        (book / sub).mkdir(parents=True, exist_ok=True)
    for label in labels:
        (book / f"Chapter {label}").mkdir(parents=True, exist_ok=True)
        (book / "script" / f"Chapter {label}.json").write_text("[]", encoding="utf-8")
    return book


def test_conflict_leaves_everything_at_its_original_name():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        book = _book(tmp, ["B2 1", "B3 1"])
        (book / "Chapter B1 1").mkdir()          # a final target that is NOT a source
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        try:
            sm.apply_label_map(tmp, "Book", {"B2 1": "B1 1", "B3 1": "B2 1"})
            check("conflicting map raises", False, True)
        except RuntimeError:
            pass
        stranded = sorted(p.name for p in book.glob("Chapter __mig__*"))
        check("no __mig__ directories left behind", stranded, [])
        check("originals still present",
              sorted(p.name for p in book.glob("Chapter B*")),
              ["Chapter B1 1", "Chapter B2 1", "Chapter B3 1"])


def test_two_phase_rename_succeeds():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        book = _book(tmp, ["B2 1", "B3 1"])
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        sm.apply_label_map(tmp, "Book", {"B2 1": "B1 1", "B3 1": "B2 1"})
        check("renumbered cleanly",
              sorted(p.name for p in book.glob("Chapter B*")),
              ["Chapter B1 1", "Chapter B2 1"])
        check("no __mig__ residue", sorted(p.name for p in book.glob("Chapter __mig__*")), [])


def test_label_rewrite_does_not_touch_unrelated_fields():
    note = "\n".join([
        "---",
        'character: "Rikka"',
        'aliases: ["4872", "the kid"]',
        'age: "40"',
        'chapters_present: ["40", "12"]',
        "---",
        "",
        "## Appears in",
        "- [[Chapter 40/Rikka]]",
    ])
    out = sm._rewrite_labels_in_text(note, {"40": "B1 40", "12": "B1 12"})
    check("chapters_present rewritten", 'chapters_present: ["B1 40", "B1 12"]' in out, True)
    check("wikilink rewritten", "[[Chapter B1 40/Rikka]]" in out, True)
    check("age left alone", 'age: "40"' in out, True)
    check("alias left alone", '"4872"' in out, True)


def test_json_rewrite_is_structural():
    doc = json.dumps([{"name": "Rikka", "age": "40", "aliases": ["4872"],
                       "chapters_present": ["40", "12"]}])
    out = json.loads(sm._rewrite_labels_in_json(doc, {"40": "B1 40", "12": "B1 12"}))
    check("chapters_present mapped", out[0]["chapters_present"], ["B1 40", "B1 12"])
    check("age untouched", out[0]["age"], "40")
    check("alias untouched", out[0]["aliases"], ["4872"])


def main() -> int:
    # Scans globals() rather than calling a hardcoded list. The list version
    # ran every test it named -- but silently ignored any test added
    # afterwards, and the fabricated `total` could not notice: a deliberately
    # failing probe appended to this file reported "30/30 passed", exit 0.
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
        except AssertionError as e:
            failures.append(f"  {name}: {e}")
    print(f"{'FAILED' if failures else 'OK'} -- {len(failures)} failure(s)")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

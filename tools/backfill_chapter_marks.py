"""One-time migration: record chapter-start control lines in existing scripts.

    .venv/bin/python tools/backfill_chapter_marks.py            # dry run
    .venv/bin/python tools/backfill_chapter_marks.py --apply

An m4b's contents should follow the BOOK's chapters. Ours followed the
extraction units, which merge short chapters and split long ones -- so book 2
exported 31 markers for 38 chapters, with names like "Chapter One (part 2) +
Chapter Two (part 1)".

Scene chunking now tags the line that opens each source chapter as it
produces a script. This puts the same field on scripts written before it
existed. The field is never narrated and never hashed.

Recorded as a FIELD rather than an inserted line for a reason worth keeping:
accepted script_enhancement patches are keyed by line INDEX, so inserting a
line shifts every entry after it, their base_sha guards fail, flatten()
silently drops them, and the chapter reverts to pristine text. Measured when
it happened: 28 of 61 chapters flipped from done to partial.

Safe to run: chapter_start is in narration._NON_AUDIO_FIELDS, so adding it
invalidates no manifest and no rendered audio.
"""
import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling  # noqa: E402
import config  # noqa: E402
import fileio  # noqa: E402
import narration  # noqa: E402
import pacing  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the scripts (default: dry run)")
    args = parser.parse_args()

    book = config.book_name()
    vault = config.vault_path()
    text = (config.output_dir() / f"{book}.txt").read_text(encoding="utf-8")
    chapters = json.loads((config.output_dir() / f"{book}.chapters.json").read_text(encoding="utf-8"))
    units = character_modeling.merge_short_chapters(chapters, text=text)

    inserted_total = 0
    expected_total = 0
    rows = []
    for unit in units:
        script_path = vault / book / "script" / f"Chapter {unit['label']}.json"
        if not script_path.is_file():
            continue
        lines = json.loads(script_path.read_text(encoding="utf-8"))

        expected = [c for c in chapters if unit["start"] <= c["start"] < unit["end"]]
        expected_total += len(expected)

        before = narration._script_content_hash(lines)
        inserted = pacing.mark_chapter_starts(lines, unit, chapters, text)
        after = narration._script_content_hash(lines)
        if before != after:
            print(f"  REFUSING {unit['label']}: chapter marks changed the script hash")
            return 1

        inserted_total += inserted
        if inserted or expected:
            rows.append((unit["label"], len(expected), inserted, 0))
        if args.apply:
            backup = script_path.with_suffix(".json.premarks")
            if not backup.exists():
                shutil.copy2(script_path, backup)
            fileio.atomic_write_text(script_path, json.dumps(lines, indent=2, ensure_ascii=False))

    print(f"{'APPLIED' if args.apply else 'DRY RUN -- nothing written'}\n")
    print(f"  source chapters falling inside a unit : {expected_total}")
    print(f"  chapter marks placed                  : {inserted_total}")
    missed = [r for r in rows if r[2] < r[1]]
    if missed:
        print(f"\n  boundaries that could not be placed ({sum(r[1] - r[2] for r in missed)}):")
        for label, expected, inserted, _ in missed[:10]:
            print(f"    {label:18} {inserted}/{expected} placed")
    if not args.apply:
        print("\nRe-run with --apply to write. Scripts are backed up to *.json.premarks first.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""One-time migration: record paragraph boundaries in existing scripts.

    .venv/bin/python tools/backfill_paragraph_breaks.py            # dry run
    .venv/bin/python tools/backfill_paragraph_breaks.py --apply

Scene chunking now records `paragraph_break` on every script line as it
writes the chapter (it has the source span in hand, so it is exact). Scripts
written before that have no such field, and assembly falls back to the
speaker rules -- which gives a scene break the same pause as a mid-paragraph
continuation.

This recovers it for those scripts by locating each line's opening text back
in the source. That works for lines whose wording is unchanged; a line an
accepted rewrite pass has since altered will not be found and is left
unmarked rather than guessed at.

Safe to run: `paragraph_break` is excluded from narration's script hash
(narration._NON_AUDIO_FIELDS), so adding it invalidates no manifest and no
rendered audio. It changes where pauses go, not what any clip contains.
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

    total_lines = total_located = total_breaks = 0
    rows, unchanged = [], 0
    for unit in units:
        label = unit["label"]
        script_path = vault / book / "script" / f"Chapter {label}.json"
        if not script_path.is_file():
            continue
        lines = json.loads(script_path.read_text(encoding="utf-8"))
        if not lines:
            continue
        if all("paragraph_break" in line for line in lines):
            unchanged += 1
            continue

        before = narration._script_content_hash(lines)
        located = pacing.annotate_paragraph_breaks(lines, text[unit["start"]:unit["end"]])
        after = narration._script_content_hash(lines)
        if before != after:
            print(f"  REFUSING {label}: annotation changed the script hash "
                  f"({before[:12]} -> {after[:12]}) -- that would invalidate its audio")
            return 1

        breaks = sum(1 for line in lines if line.get("paragraph_break"))
        total_lines += len(lines)
        total_located += located
        total_breaks += breaks
        rows.append((label, len(lines), located, breaks))
        if args.apply:
            backup = script_path.with_suffix(".json.prepacing")
            if not backup.exists():
                shutil.copy2(script_path, backup)
            fileio.atomic_write_text(script_path, json.dumps(lines, indent=2, ensure_ascii=False))

    print(f"{'APPLIED' if args.apply else 'DRY RUN -- nothing written'}\n")
    print(f"  chapters annotated : {len(rows)}" + (f" ({unchanged} already had the field)" if unchanged else ""))
    print(f"  lines              : {total_lines}")
    print(f"  located in source  : {total_located} ({100 * total_located / max(total_lines, 1):.0f}%)")
    print(f"  paragraph breaks   : {total_breaks} ({100 * total_breaks / max(total_lines, 1):.0f}% of lines)")
    worst = sorted(rows, key=lambda r: r[2] / max(r[1], 1))[:5]
    if worst:
        print("\n  lowest match rates (lines a rewrite pass likely altered):")
        for label, n, located, breaks in worst:
            print(f"    {label:18} {located:4}/{n:4} located, {breaks:4} breaks")
    if not args.apply:
        print("\nRe-run with --apply to write. Scripts are backed up to *.json.prepacing first.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

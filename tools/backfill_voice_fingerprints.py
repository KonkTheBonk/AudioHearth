"""One-time migration: record which voice each rendered chunk actually used.

    .venv/bin/python tools/backfill_voice_fingerprints.py            # dry run
    .venv/bin/python tools/backfill_voice_fingerprints.py --apply

Narration reuse compares a chunk's recorded voice fingerprint against the
voice on disk (see narration.reusable_prior). Entries written before that
existed carry neither the fingerprint nor the voice name, so they are
grandfathered -- reusable forever, even after their voice is replaced. That
is safe but permanent: without this backfill, regenerating a character's
emotion pack still silently reuses the old audio.

The voice is recoverable even though the entry does not name it: hashing the
current resolution of each chapter and matching on the content hash tells us
which unit -- and therefore which voice -- produced that clip.

For each recoverable entry, the clip's mtime decides what gets recorded:

  clip NEWER than its voice  -> stamp the voice's current fingerprint. The
                                clip really was rendered from this voice, so
                                it stays reusable and future changes to that
                                voice will correctly invalidate it.
  clip OLDER than its voice  -> stamp SUPERSEDED. The voice was replaced
                                after this clip was made, so the chapter is
                                narrating with audio the current voice would
                                not produce. Reuse drops these, and the
                                chapter shows as needing regeneration.

mtime is a proxy and worth treating as one -- a restore from backup could
move it. It is trustworthy here because the split lines up with a documented
event rather than looking like noise (see the summary this prints).

Manifests are copied to <name>.manifest.json.bak before anything is written.
They are the only record of what has been rendered; losing one means
re-synthesizing that chapter.
"""
import argparse
import json
import shutil
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling  # noqa: E402
import config  # noqa: E402
import narration  # noqa: E402
import voice_paths  # noqa: E402

SUPERSEDED = "superseded"

_voice_mtime_cache = {}


def voice_mtime(voice_name: str) -> float:
    """Newest mtime among a voice's clip and its metadata sidecar."""
    if voice_name not in _voice_mtime_cache:
        newest = 0.0
        for candidate in (voice_paths.VOICES_ROOT / f"{voice_name}.meta.json",
                          voice_paths.VOICES_ROOT / f"{voice_name}.wav"):
            if candidate.is_file():
                newest = max(newest, candidate.stat().st_mtime)
        _voice_mtime_cache[voice_name] = newest
    return _voice_mtime_cache[voice_name]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the manifests (default: dry run)")
    parser.add_argument("--skip-finished", action="store_true",
                        help="leave chapters marked finished untouched")
    args = parser.parse_args()

    book = config.book_name()
    vault = config.vault_path()
    characters = json.loads((vault / book / "characters.json").read_text(encoding="utf-8"))
    text = (config.output_dir() / f"{book}.txt").read_text(encoding="utf-8")
    chapters = json.loads((config.output_dir() / f"{book}.chapters.json").read_text(encoding="utf-8"))
    labels = [u["label"] for u in character_modeling.merge_short_chapters(chapters, text=text)]
    finished = narration.read_accepted(vault, book)
    registered = narration._registered_voices()

    tally = Counter()
    per_chapter = []

    for label in labels:
        manifest_path = narration._manifest_path(vault, book, label)
        if not manifest_path.is_file():
            continue
        if args.skip_finished and label in finished:
            tally["skipped_finished"] += 1
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            tally["unreadable_manifest"] += 1
            continue

        try:
            lines = narration._read_script(vault, book, label)
            units = narration.resolve_chapter_units(book, label, lines, characters, registered)["units"]
        except Exception:
            tally["unresolvable_chapter"] += 1
            continue

        by_hash = {narration._hash_chunk(u["text"], u["voice_name"], u["seed"], u["temperature"]): u
                   for u in units}
        raw_dir = narration._local_output_dir(book, label) / "raw"

        stamped = superseded = unmatched = 0
        for entry in manifest.get("chunks", []):
            if entry.get("status") != "done" or entry.get("voice_fp"):
                continue
            unit = by_hash.get(entry.get("hash"))
            if unit is None:
                unmatched += 1
                continue
            clip = raw_dir / f"{entry['index']:04d}.wav"
            voice = unit["voice_name"]
            vt = voice_mtime(voice)
            entry["voice_name"] = voice
            if vt and clip.is_file() and clip.stat().st_mtime < vt:
                entry["voice_fp"] = SUPERSEDED
                superseded += 1
            else:
                entry["voice_fp"] = narration.voice_fingerprint(voice)
                stamped += 1

        tally["stamped"] += stamped
        tally["superseded"] += superseded
        tally["unmatched"] += unmatched
        if superseded or stamped:
            per_chapter.append((label, stamped, superseded, unmatched, label in finished))
        if args.apply and (stamped or superseded):
            backup = manifest_path.with_suffix(".json.bak")
            if not backup.exists():
                shutil.copy2(manifest_path, backup)
            manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"{'APPLIED' if args.apply else 'DRY RUN -- nothing written'}\n")
    print(f"  stamped with the current voice fingerprint : {tally['stamped']}")
    print(f"  marked superseded (voice replaced after)   : {tally['superseded']}")
    print(f"  unmatched (chunk-window drift, unreusable) : {tally['unmatched']}")
    for key in ("skipped_finished", "unreadable_manifest", "unresolvable_chapter"):
        if tally[key]:
            print(f"  {key:42}: {tally[key]}")

    affected = [row for row in per_chapter if row[2]]
    if affected:
        print(f"\nchapters with superseded chunks ({len(affected)}):")
        for label, stamped, superseded, _unmatched, is_finished in affected[:12]:
            flag = "  [finished -- excluded from bulk actions]" if is_finished else ""
            print(f"  {label:18} {superseded:5} superseded, {stamped:5} current{flag}")
        if len(affected) > 12:
            print(f"  ... and {len(affected) - 12} more")
    if not args.apply:
        print("\nRe-run with --apply to write. Manifests are backed up to *.manifest.json.bak first.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

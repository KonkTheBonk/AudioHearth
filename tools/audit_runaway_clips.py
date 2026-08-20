"""Audit every already-generated raw clip for runaway (looping) audio.

Compares each clip's real duration against what its own text implies,
using the same rule now wired into generation (_is_runaway). Read-only --
reports, changes nothing.
"""
import sys, json, subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / 'web'))
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / 'lib'))
import config
from lib import narration

name = config.book_name()
vault = config.vault_path()
characters = json.loads((vault / name / 'characters.json').read_text(encoding='utf-8'))
registered = narration._registered_voices()

narr_dir = vault / name / "narration"
labels = sorted(p.stem.replace("Chapter ", "").replace(".manifest", "")
                for p in narr_dir.glob("*.manifest.json"))

print(f"auditing {len(labels)} chapter(s) with manifests\n")
total_clips = 0
flagged = []

for label in labels:
    try:
        lines = narration._read_script(vault, name, label)
        units = narration.resolve_chapter_units(name, label, lines, characters, registered)["units"]
    except Exception as e:
        print(f"  {label}: skipped ({type(e).__name__})")
        continue

    raw_dir = narration._OUTPUT_ROOT / name / label / "raw"
    if not raw_dir.is_dir():
        print(f"  {label}: no raw dir")
        continue

    chapter_flags = []
    checked = 0
    for u in units:
        wav = raw_dir / f"{u['index']:04d}.wav"
        if not wav.is_file():
            continue
        try:
            dur = float(subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(wav)],
                capture_output=True, text=True, check=True).stdout.strip())
        except Exception:
            continue
        checked += 1
        if narration._is_runaway(u["text"], dur):
            expected = len(u["text"]) * 0.69 / 12
            chapter_flags.append((u["index"], len(u["text"]), dur, expected))

    total_clips += checked
    status = "clean" if not chapter_flags else f"*** {len(chapter_flags)} FLAGGED ***"
    print(f"  {label:<12} {checked:>4} clips   {status}")
    for idx, chars, dur, exp in chapter_flags:
        print(f"        chunk {idx}: {dur:.1f}s for {chars} chars (expected ~{exp:.1f}s)")
    flagged.extend((label, *f) for f in chapter_flags)

print(f"\nchecked {total_clips} clips, flagged {len(flagged)}")

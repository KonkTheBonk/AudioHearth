"""One-off: re-run scene chunking for a single chapter with the retooled
prompt_to_run_on_chunk (direct emotion selection, no more free-text
instruct -- see PROJECT_PLAN.md's voice pipeline timeline, item 20).
Overwrites that chapter's script/<label>.json in place.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling  # noqa: E402
import llm  # noqa: E402
import resource_monitor  # noqa: E402
import scene_chunking as sc  # noqa: E402

from vault import default_vault  # noqa: E402

VAULT = default_vault()
TEMP = default_vault() / "temp"
BOOK = "The High Crusade (TEST)"

CHAPTER_LABEL = sys.argv[1] if len(sys.argv) > 1 else "3"


def main():
    resource_monitor.ensure_tts_not_loaded()

    text = (TEMP / "The_High_Crusade.txt").read_text(encoding="utf-8")
    chapters = json.loads((TEMP / "The_High_Crusade.chapters.json").read_text(encoding="utf-8"))
    characters = json.loads((VAULT / BOOK / "characters.json").read_text(encoding="utf-8"))

    units = character_modeling.merge_short_chapters(chapters, text=text)
    unit = next(u for u in units if u["label"] == CHAPTER_LABEL)

    print(f"Re-chunking Chapter {CHAPTER_LABEL} ({unit['start']}-{unit['end']})...")
    lines = sc.run_chapter_chunks(text, unit, characters, model=llm.SEQUENTIAL_MODEL)

    out_path = VAULT / BOOK / "script" / f"Chapter {CHAPTER_LABEL}.json"
    out_path.write_text(json.dumps(lines, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{len(lines)} line(s) written to {out_path}")

    emotions = sorted({l["emotion"] for l in lines if "emotion" in l})
    missing = [l for l in lines if "emotion" not in l]
    print(f"Emotions used: {emotions}")
    if missing:
        print(f"WARNING: {len(missing)} line(s) missing an emotion field")


if __name__ == "__main__":
    main()

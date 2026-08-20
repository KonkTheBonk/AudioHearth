"""Stage 6 CLI wrapper -- real logic lives in lib/narration.py so the web
backend can import it too (same split voice_enrichment.py/voice_generation.py
already use). See that module's docstring for the full per-chunk resolution
and manifest-based resumability design.

Single-chapter only, same scope as the original script -- looping over
every chapter in a book needs the book's source text + detected chapters,
which this CLI context has no config-driven way to locate (scripts/
voice_pipeline/ only has lib/ on its import path, not web/config.py); the
web UI's "Generate all chapters" button is the real interface for that.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import narration  # noqa: E402

from vault import default_vault  # noqa: E402

VAULT = default_vault()
BOOK = "The High Crusade (TEST)"
CHAPTER = "4-5"  # a scene-chunking unit label -- lib/narration.py builds the full "Chapter <label>.json" path itself


def _print_event(event: dict) -> None:
    print(event.get("message", ""))


def main():
    characters = json.loads((VAULT / BOOK / "characters.json").read_text(encoding="utf-8"))
    result = narration.generate_chapter_narration(VAULT, BOOK, CHAPTER, characters, progress_callback=_print_event)

    print()
    print(f"Status: {result['status']}")
    print(f"Chunks: {result['done_chunks']}/{result['total_chunks']} done")
    if result["failed_chunks"]:
        print(f"Failed: {result['failed_chunks']}")
    if result["unmatched"]:
        print(f"Unmatched speakers: {result['unmatched']}")
    if result["blocked"]:
        print(f"Blocked characters: {result['blocked']}")


if __name__ == "__main__":
    main()

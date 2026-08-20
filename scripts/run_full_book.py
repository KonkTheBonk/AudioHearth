"""Real production run: scene chunking across the entire book, using
whatever llm.DEFAULT_MODEL/scene_chunking.MAX_CHAPTER_WORKERS are currently
configured to. Writes to the vault's actual script/ folder (not a benchmark
output folder) -- this is the real pipeline output.
"""
import json
import time
from pathlib import Path

import scene_chunking as sc

from vault import default_vault

TEMP = default_vault() / "temp"
VAULT = default_vault()
BOOK = "The High Crusade (TEST)"

text = (TEMP / "The_High_Crusade.txt").read_text(encoding="utf-8")
chapters = json.loads((TEMP / "The_High_Crusade.chapters.json").read_text(encoding="utf-8"))
characters = json.loads((VAULT / BOOK / "characters.json").read_text(encoding="utf-8"))

t0 = time.monotonic()
results = sc.run_phase_4(text, chapters, characters, VAULT, BOOK)
elapsed = time.monotonic() - t0
total_lines = sum(len(lines) for lines in results.values())
print(f"\nFULL BOOK RUN COMPLETE: {elapsed:.1f}s ({elapsed/60:.2f} min), {len(results)} units, {total_lines} total lines")

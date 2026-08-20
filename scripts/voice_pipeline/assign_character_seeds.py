"""Assigns each character a permanent, unique voice-generation seed, stored
in two places: `voice_seed` in characters.json (what scripts actually read)
and the same field added to the character's frontmatter in
<book>/Characters/<Name>.md (a human-visible, durable record in the vault
itself, not just the machine-readable DB).

Why this exists: generate_emotion_references.py was using one fixed seed
for every character. Confirmed via the earlier speaker-embedding cosine-
similarity test that a shared seed + similar instruct wording doesn't
reliably separate different voices -- cross-persona similarity came out
statistically indistinguishable from within-persona similarity. A lot of
this cast shares near-identical demographic buckets (several land on
"middle-aged male, low pitch, powerful/resonant"), so a shared seed risked
real voice collisions between different characters, not just a theoretical
one.

Each character's seed, once assigned, must never change -- it's the thing
that makes every future regeneration of that character's voice (this book,
a rerun, another book reusing the same character) land on the same
identity. Assigned once here, sorted alphabetically by name for a
reproducible initial assignment, and permanently skipped on any future run
via the same resumability convention as the rest of this pipeline.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from vault import default_vault  # noqa: E402

VAULT = default_vault()
BOOK = "The High Crusade (TEST)"

# Arbitrary starting point, just needs to be a fixed, documented constant so
# the initial assignment is reproducible if ever redone from scratch.
BASE_SEED = 1000


def _update_markdown_frontmatter(path: Path, seed: int) -> None:
    if not path.is_file():
        print(f"  [warn] no markdown page at {path}, skipping vault update")
        return
    text = path.read_text(encoding="utf-8")
    if "\nvoice_seed:" in text or text.startswith("voice_seed:"):
        return  # already has one -- don't duplicate
    # Frontmatter is a flat "---\nkey: value\n...\n---" block (see
    # character_modeling.write_final_character_note) -- insert the new
    # field right before the closing delimiter.
    match = re.match(r"^(---\n.*?\n)(---\n)", text, re.DOTALL)
    if not match:
        print(f"  [warn] {path} has no recognizable frontmatter block, skipping")
        return
    new_text = f"{match.group(1)}voice_seed: {seed}\n{match.group(2)}{text[match.end():]}"
    path.write_text(new_text, encoding="utf-8")


def main():
    characters_path = VAULT / BOOK / "characters.json"
    characters = json.loads(characters_path.read_text(encoding="utf-8"))

    used_seeds = {c["voice_seed"] for c in characters if "voice_seed" in c}
    next_seed = BASE_SEED

    def allocate() -> int:
        nonlocal next_seed
        while next_seed in used_seeds:
            next_seed += 1
        seed = next_seed
        used_seeds.add(seed)
        next_seed += 1
        return seed

    characters_dir = VAULT / BOOK / "Characters"
    assigned = 0
    for character in sorted(characters, key=lambda c: c["name"]):
        if "voice_seed" in character:
            continue
        seed = allocate()
        character["voice_seed"] = seed
        _update_markdown_frontmatter(characters_dir / f"{character['name']}.md", seed)
        print(f"  [{character['name']}] voice_seed = {seed}")
        assigned += 1

    characters_path.write_text(json.dumps(characters, indent=2, ensure_ascii=False), encoding="utf-8")
    print()
    print(f"Assigned: {assigned}")
    print(f"Already had a seed: {len(characters) - assigned}")


if __name__ == "__main__":
    main()

import sys
"""Stage 5: design one VoiceDesign reference clip per character in
characters.json -- the acoustic identity only (register, timbre, age, sex,
pitch), using the enriched fields from enrich_cast_voices.py and the
Section-I-only instruct assembly in voice_instruct.py.

Thin CLI wrapper -- the real logic (instruct assembly, seed resolution, the
metadata sidecar) lives in lib/voice_generation.py so the web backend can
call it directly, same split as enrich_cast_voices.py/voice_enrichment.py.

Supersedes both design_cast_voices.py (raw voice_description text, no
enriched schema, shared seed across the whole cast) and this repo's earlier
generate_emotion_references.py, which generated one design clip per
(character, emotion) pair -- 115 clips total. That approach mixed emotion/
speed/use-case (Section II-IV, "behavioral") into the same instruct string
as pitch/register/characteristics (Section I, "acoustic"), which Qwen's own
VOICE_REFERENCE.md documents as actively destabilizing: their "Bright
Tenor Investigation" found a single acoustic term and a single behavioral
term, each stable alone, interact destructively when combined in one
description. Emotion now belongs at stage 6 instead -- one clip per
character here, cloned per line with voice_instruct.build_delivery_instruct()
supplying the per-line emotion/pacing instruct on top of that clone. See
PROJECT_PLAN.md / TTS_SETUP.md for the full writeup.

Registered under the bare character name (matching design_cast_voices.py's
original convention) -- there is exactly one reference per character now,
so there's no emotion tag to disambiguate in the name.

No parallelism here, deliberately: TTSEngine holds a single lock across
every generate call server-side (confirmed directly, see TTS_SETUP.md), so
concurrent requests wouldn't run any faster, just queue identically.

Resumable: skips any character whose voice is already registered, same
convention as design_cast_voices.py's voice_exists() check. This bulk
"only fill gaps" behavior lives in this script's own loop, not in
voice_generation.generate_neutral_voice() itself -- the web UI's per-
character Regenerate button calls that function directly, unconditionally,
since a deliberate click is the only way to trigger it there.

Seed comes from each character's own `voice_seed` (assign_character_seeds.py,
also recorded in the vault's Characters/<Name>.md pages, not just
characters.json) if already assigned, else the next unused value -- see
voice_generation.resolve_seed().
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import resource_monitor  # noqa: E402
import tts  # noqa: E402
import voice_generation  # noqa: E402

from vault import default_vault  # noqa: E402

VAULT = default_vault()
BOOK = "The High Crusade (TEST)"


def main():
    resource_monitor.ensure_llm_not_loaded()
    characters_path = VAULT / BOOK / "characters.json"
    characters = json.loads(characters_path.read_text(encoding="utf-8"))

    tts.require_model("voice_design")

    print(f"{len(characters)} character voice(s) to generate...")

    generated = 0
    skipped = 0
    failed = []
    for i, character in enumerate(characters, 1):
        name = character["name"]
        if tts.voice_exists(name):
            skipped += 1
            continue

        try:
            metadata = voice_generation.generate_neutral_voice(character, characters)
            if metadata["seed_changed"]:
                character["voice_seed"] = metadata["seed"]
                characters_path.write_text(json.dumps(characters, indent=2, ensure_ascii=False), encoding="utf-8")
            generated += 1
            print(f"  [{i}/{len(characters)}] {name}: seed {metadata['seed']} -- {metadata['instruct']}")
        except tts.TTSError as e:
            print(f"  [{i}/{len(characters)}] {name}: FAILED -- {e}")
            failed.append(name)

    print()
    print(f"Generated: {generated}")
    print(f"Already existed (skipped): {skipped}")
    print(f"Failed: {len(failed)} -- {failed}")


if __name__ == "__main__":
    main()

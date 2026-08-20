"""Test the revived per-character emotion-pack approach on one real
character (Sir Roger de Toumeville), using the real 12-field VoiceDesign
schema (voice_instruct.build_schema_instruct) and the hand-picked,
emotion-matched reference texts in emotion_reference_texts.json.

Not yet a pipeline stage -- a consistency test. Generates one VoiceDesign
clip per emotion, all under the same character identity (sex/age/pitch/
characteristics) and the same seed, varying only the behavioral fields
(speed/volume/emotion/tone) and the reference text itself. Registered under
"<character> [<emotion>] PACK" so it doesn't collide with anything from the
earlier per-emotion attempt or the current single-identity stage-5 clip.

Judge by ear: does the character still sound like the same person across
all 16, or does identity drift between emotions the way earlier per-emotion
attempts did?
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import resource_monitor  # noqa: E402
import tts  # noqa: E402
import voice_instruct  # noqa: E402

from vault import default_vault  # noqa: E402

VAULT = default_vault()
BOOK = "The High Crusade (TEST)"
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

CHARACTER_NAME = "Sir Roger de Toumeville"
PERSONALITY = "Authoritative, noble, and pragmatic; a natural leader with a commanding presence."

TEMPERATURE = 0.9 * 0.8


def main():
    resource_monitor.ensure_llm_not_loaded()
    tts.require_model("voice_design")

    characters = json.loads((VAULT / BOOK / "characters.json").read_text(encoding="utf-8"))
    character = next(c for c in characters if c["name"] == CHARACTER_NAME)

    reference_texts = json.loads((PROJECT_ROOT / "emotion_reference_texts.json").read_text(encoding="utf-8"))
    emotions = list(voice_instruct.EMOTION_SCHEMA_FIELDS)
    print(f"{len(emotions)} emotion(s) for {CHARACTER_NAME!r}, seed={character['voice_seed']}")

    generated = 0
    skipped = 0
    failed = []
    for i, emotion in enumerate(emotions, 1):
        name = f"{CHARACTER_NAME} [{emotion}] PACK"
        if tts.voice_exists(name):
            skipped += 1
            continue

        instruct = voice_instruct.build_schema_instruct(
            sex=character["sex"], age_bucket=character["age_bucket"], pitch=character["pitch"],
            characteristics=character["characteristics"], personality=PERSONALITY,
            emotion=emotion, is_human=character["is_human"],
        )
        text = reference_texts[emotion]
        try:
            result = tts.design_voice(
                name=name, text=text, instruct=instruct,
                seed=character["voice_seed"], temperature=TEMPERATURE,
            )
            generated += 1
            print(f"  [{i}/{len(emotions)}] {emotion}: {result['duration']}s")
        except tts.TTSError as e:
            print(f"  [{i}/{len(emotions)}] {emotion}: FAILED -- {e}")
            failed.append(emotion)

    print()
    print(f"Generated: {generated}")
    print(f"Already existed (skipped): {skipped}")
    print(f"Failed: {len(failed)} -- {failed}")


if __name__ == "__main__":
    main()

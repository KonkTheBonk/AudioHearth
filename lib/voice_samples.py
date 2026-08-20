"""Stage 5's rendered voice-sample audio -- read-only lookup for the web
UI's browser preview panel (see PROJECT_PLAN.md §8). No generation logic
here; that stays CLI-only in scripts/voice_pipeline/*.py for now.

CAST_ROOT is a flat, global, cross-book namespace keyed only by the
literal character name (unsanitized -- real folders include lowercase
"the abbot" and spaced "Sir Roger de Toumeville", confirmed on disk),
entirely separate from vault_path/output_dir. Two different books with a
same-named character would collide here -- a pre-existing property of
convert_cast_emotions.py (which owns this directory), not something fixed
in this module.
"""
from pathlib import Path

CAST_ROOT = Path("/mnt/SteamSSD/ai-tts/output/cast_emotions")

EMOTIONS = [
    "neutral", "amused", "awe", "contemptuous", "despairing", "fearful",
    "furious", "joyful", "pensive", "sad", "sensual", "surprised",
    "tender", "tense", "triumphant", "weary",
]


def list_character_samples(character_name: str) -> dict:
    """Which of EMOTIONS have a rendered wav for `character_name`. Never
    raises -- a character with no folder at all (stage 5 not run yet, or
    just not this character) simply reports zero available.
    """
    folder = CAST_ROOT / character_name
    available = [e for e in EMOTIONS if (folder / f"{e}.wav").is_file()]
    missing = [e for e in EMOTIONS if e not in available]
    return {"available": available, "missing": missing, "count": len(available), "total": len(EMOTIONS)}


def summarize_all(character_names: list) -> dict:
    """One-call summary for the whole preview panel: name -> list_character_samples(name)."""
    return {name: list_character_samples(name) for name in character_names}


def resolve_sample_path(character_name: str, emotion: str) -> Path | None:
    """Resolve a safe, existing path to one character's one-emotion wav, or
    None if the emotion isn't in the fixed vocabulary, the resolved path
    escapes CAST_ROOT (character_name comes from a user-controlled query
    param -- this is the path-traversal guard), or the file doesn't exist.
    """
    if emotion not in EMOTIONS:
        return None
    root = CAST_ROOT.resolve()
    candidate = (CAST_ROOT / character_name / f"{emotion}.wav").resolve()
    if not candidate.is_relative_to(root):
        return None
    if not candidate.is_file():
        return None
    return candidate

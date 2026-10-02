"""Resolves the on-disk layout AND the TTS/seed-vc-registered voice name
for every generated clip -- both are the SAME string by construction, since
both servers' voice registries are literally "whatever's on disk under
their /voices mount" (confirmed by reading their actual source this
session -- see PROJECT_PLAN.md's sixth round).

Layout: VOICES_ROOT/<book_name>/<category>/<name>/<slug>.wav, e.g.
VOICES_ROOT/Brightblade-Jez Cajiao/main_characters/Jack Sanguis/neutral.wav
VOICES_ROOT/Brightblade-Jez Cajiao/main_characters/Jack Sanguis/furious.wav
VOICES_ROOT/Brightblade-Jez Cajiao/generic_voices/generic_young_male_1/neutral.wav
VOICES_ROOT/Brightblade-Jez Cajiao/emotion_references/Generic Male/furious.wav

One real folder per character/archetype/identity, holding its neutral
anchor AND its whole emotion pack together -- replaces the previous split
across two separate flat roots (voice_generation.VOICES_ROOT for neutral,
a flat cross-book CAST_ROOT for the emotion pack), and the previous complete
lack of per-book scoping (a real, documented collision risk before this).

Per explicit user decision, generic_voices/emotion_references are
duplicated per book (regenerated per book) rather than shared globally --
this reverses generic_pool.py's/generic_cast.py's original "generate once,
reuse across every book" design intent, accepted as a known cost in
exchange for every book's voices being self-contained in one folder.
"""
from pathlib import Path

import audio_backend
import vault

# Same override as lib/seed_registry.py and lib/generic_cast.py, which point
# at .seed_registry.json and .archetype_seed_overrides.json INSIDE this tree.
# They were parameterized and this was not, so setting AUDIOBOOK_TTS_VOICES
# used to move the registry away from the voices it describes -- worse than no
# configurability at all. See issue #11.
#
# Under the per-project layout this is a symlink into the loaded project, so
# it resolves differently per project without the constant changing.
VOICES_ROOT = vault.env_path("AUDIOBOOK_TTS_VOICES", "/mnt/SteamSSD/ai-tts/voices")


def root(backend: str = None) -> Path:
    """The voices tree of `backend` (default: the loaded project's). Qwen's is
    VOICES_ROOT -- the module constant it always was, which callers and tests
    patch -- Breeze's is its own ai-tts link. Both trees use the SAME registry
    names for different clips, so anything reading a clip by name must say
    which tree it means; this is that question, answered at call time."""
    backend = audio_backend.resolve(backend)
    if backend == audio_backend.DEFAULT:
        return VOICES_ROOT
    return audio_backend.mount_root(backend, "voices")

MAIN_CHARACTERS = "main_characters"
GENERIC_VOICES = "generic_voices"
EMOTION_REFERENCES = "emotion_references"


def registry_name(book_name: str, category: str, name: str, slug: str) -> str:
    """The name registered with the TTS/seed-vc server for one clip -- by
    construction, also its path on disk once VOICES_ROOT is prepended and
    ".wav" appended. `slug` is "neutral" or an emotion tag.
    """
    return f"{book_name}/{category}/{name}/{slug}"


def folder(book_name: str, category: str, name: str) -> Path:
    """The directory holding one character/archetype/identity's clips --
    everything for `name` lives here together (neutral anchor, full
    emotion pack, metadata sidecars)."""
    return root() / book_name / category / name


def clip_path(book_name: str, category: str, name: str, slug: str) -> Path:
    return folder(book_name, category, name) / f"{slug}.wav"


def metadata_path(book_name: str, category: str, name: str, slug: str) -> Path:
    return folder(book_name, category, name) / f"{slug}.meta.json"


def resolve_clip_path(book_name: str, category: str, name: str, slug: str) -> Path | None:
    """Path-traversal-guarded resolver for audio-serving endpoints -- all
    four of book_name/category/name/slug are potentially user-controlled
    query params on a serving endpoint."""
    tree = root().resolve()
    candidate = clip_path(book_name, category, name, slug).resolve()
    if not candidate.is_relative_to(tree) or not candidate.is_file():
        return None
    return candidate

"""Project-wide seed registry -- tracks every voice_seed ever assigned to a
character or generic-cast archetype, and every seed confirmed to produce an
implausible result, so a bad or already-claimed seed is never silently
handed out again.

Deliberately project-wide, not per-book: the problem this exists for (a
"stuck" seed producing a mismatched voice regardless of instruct wording --
e.g. seed 1018 always rendering young male, or seeds 9109/9110 always
rendering the "middle-aged female" archetypes male) is a property of the
seed against this TTS model, not something scoped to one book or character.

This only gates *automatic* suggestion (resolve_seed, random-draw retries).
A user typing a specific seed by hand always proceeds regardless of what
this registry says -- that's a deliberate override, not a mistake to
prevent.

`mark_used`/`mark_bad` hold `fileio.path_lock(REGISTRY_PATH)` across their
read-modify-write. jobs.BookBusyError does NOT cover this file: it is keyed
on book_name, while this registry is deliberately project-wide (see above),
so two books generating at once is the intended use and is exactly the case
BookBusyError permits. Without the lock, two interleaved mark_used calls
lose one seed's claim -- and that seed then gets handed to a different
character, which is the one outcome this module exists to prevent.
"""
import json
import random
from pathlib import Path

import fileio
import vault

REGISTRY_PATH = vault.env_path("AUDIOBOOK_TTS_VOICES", "/mnt/SteamSSD/ai-tts/voices") / ".seed_registry.json"

# Range for a fresh random draw (archetype "randomize" regeneration, or a
# future auto-retry after a bad seed) -- kept well clear of
# voice_generation.BASE_SEED's real-character range (1000+, currently in
# the low thousands for any real cast) and generic_cast.ARCHETYPE_BASE_SEED
# (9100-9112), so a random draw can't collide with either convention's
# likely values even before checking the registry.
RANDOM_SEED_MIN = 20000
RANDOM_SEED_MAX = 999999
_MAX_RANDOM_ATTEMPTS = 50


def _load() -> dict:
    if not REGISTRY_PATH.is_file():
        return {}
    try:
        return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save(registry: dict) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(REGISTRY_PATH, json.dumps(registry, indent=2, ensure_ascii=False, sort_keys=True))


def mark_used(seed: int, owner: str) -> None:
    """Record that `seed` is currently assigned to `owner` (e.g. a
    character name or archetype name) -- informational, and what makes a
    fresh automatic suggestion skip it for anyone else. Never downgrades an
    existing "bad" status -- a seed that failed the acoustic gate stays
    excluded from future suggestions even if something else briefly claims
    it in the meantime.
    """
    with fileio.path_lock(REGISTRY_PATH):
        registry = _load()
        entry = registry.setdefault(str(seed), {"status": "used", "owners": []})
        if entry["status"] != "bad":
            entry["status"] = "used"
        if owner not in entry["owners"]:
            entry["owners"].append(owner)
        _save(registry)


def mark_bad(seed: int, reason: str = "") -> None:
    """Record that `seed` produced a confirmed-implausible result (e.g.
    failed the gender acoustic-plausibility gate) -- excluded from every
    future automatic suggestion, project-wide, regardless of which
    character/archetype it was tried against.
    """
    with fileio.path_lock(REGISTRY_PATH):
        registry = _load()
        entry = registry.setdefault(str(seed), {"status": "bad", "owners": []})
        entry["status"] = "bad"
        entry["reason"] = reason
        _save(registry)


def status(seed: int) -> dict | None:
    return _load().get(str(seed))


def is_available(seed: int) -> bool:
    """Whether `seed` is safe to hand out as a FRESH automatic suggestion --
    not already claimed by something else, and not marked bad. Deliberately
    simple (used-or-bad both block a fresh suggestion) -- a caller that
    wants to reuse a seed already assigned to a SPECIFIC owner (e.g. a
    character's own permanent identity) does that by reading the owner's
    stored voice_seed directly, not through this function.
    """
    entry = _load().get(str(seed))
    return entry is None or entry.get("status") not in ("used", "bad")


def pick_random_available(min_val: int = RANDOM_SEED_MIN, max_val: int = RANDOM_SEED_MAX) -> int:
    """Draw a fresh random seed not already used or marked bad. Bounded
    attempt count rather than an unbounded loop -- if the range is somehow
    exhausted (astronomically unlikely at this range size), raises rather
    than hanging.

    Draws but does NOT claim: every caller marks the seed used only once the
    generation it feeds has succeeded, so a failed attempt doesn't burn a
    seed. That leaves a check-then-act window -- two concurrent draws can
    return the same seed before either marks it. Not closed here because
    closing it means claiming on draw, which trades a rare collision for
    burning a seed on every failed attempt, and the callers' retry loops make
    failed attempts the common case. The range is 980,000 wide against a cast
    in the dozens, so a collision needs two draws to land on the same value
    inside one generation window.
    """
    registry = _load()
    for _ in range(_MAX_RANDOM_ATTEMPTS):
        candidate = random.randint(min_val, max_val)
        entry = registry.get(str(candidate))
        if entry is None or entry.get("status") not in ("used", "bad"):
            return candidate
    raise RuntimeError(f"Couldn't find an available seed in [{min_val}, {max_val}] after {_MAX_RANDOM_ATTEMPTS} attempts.")

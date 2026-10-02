"""Safe, index-identity-respecting mutation of a single character inside
characters.json, for callers that captured a character's index before doing
slow work (an LLM/TTS call) and need to persist a delta afterward without
writing back the whole snapshot they read at the start -- see
web/server.py's generate_neutral_voice_endpoint, voice_generation.py's
generate_all_neutral_voices, and voice_enrichment.py's enrich_cast, all of
which used to write back their entire *original* in-memory characters list
after a slow per-character operation, silently reverting any PATCH/merge
made by the user in the meantime.
"""
import json
from pathlib import Path

import fileio


def patch_character(path: Path, index: int, expected_name: str, fields: dict, progress_callback=None,
                    nested: dict = None) -> bool:
    """Re-read `path` fresh, then apply `fields` onto the character at
    `index` -- but only if that character's `name` still matches
    `expected_name`, the staleness guard against a concurrent merge having
    reordered or collapsed the cast out from under a captured index. If the
    index is now out of range, or the name no longer matches, the cast
    changed shape while this call's slow work was in flight; we skip
    persisting rather than guess which character to patch, and surface a
    warning via progress_callback instead of silently corrupting an
    unrelated character's fields.

    `nested` = {key: {sub: value}} merged INTO the dict at `key` rather than
    replacing it -- `{"breeze": {"seed": 1003}}` keeps the stored design. Read
    from the fresh file, so an edit made while a slow call ran is kept.

    Held under a path-scoped lock so this read-modify-write can't itself
    race a concurrent PATCH/merge doing the same. Returns True if the write
    happened, False if skipped as stale.
    """
    path = Path(path)
    with fileio.path_lock(path):
        fresh = json.loads(path.read_text(encoding="utf-8"))
        if not (0 <= index < len(fresh)) or fresh[index].get("name") != expected_name:
            if progress_callback:
                progress_callback({
                    "message": f"Warning: could not persist {sorted({**fields, **(nested or {})})} for "
                               f"{expected_name!r} -- the cast changed (merge or edit) "
                               f"while this was running. Re-open Step 2/3 to see current state.",
                })
            return False
        fresh[index].update(fields)
        for key, sub in (nested or {}).items():
            current = fresh[index].get(key)
            fresh[index][key] = {**(current if isinstance(current, dict) else {}), **sub}
        fileio.atomic_write_text(path, json.dumps(fresh, indent=2, ensure_ascii=False))
        return True


def add_characters(path: Path, new_characters: list, progress_callback=None) -> int:
    """Append brand-new entries to characters.json -- for a caller building
    stub profiles for speakers that were never part of the original cast
    extraction (e.g. character_modeling.resolve_orphan_speakers), not
    patching an existing one. Skips any new entry whose name collides with
    an already-present character (by the time this runs, not what the
    caller originally saw) rather than silently duplicating or overwriting.

    Held under the same path-scoped lock as patch_character, for the same
    read-modify-write race reason. Returns how many were actually added.
    """
    path = Path(path)
    with fileio.path_lock(path):
        fresh = json.loads(path.read_text(encoding="utf-8"))
        existing_names = {c.get("name") for c in fresh}
        to_add = [c for c in new_characters if c.get("name") not in existing_names]
        skipped = len(new_characters) - len(to_add)
        if skipped and progress_callback:
            progress_callback({"message": f"Skipped {skipped} new character(s) whose name already exists in the cast."})
        if not to_add:
            return 0
        fresh.extend(to_add)
        fileio.atomic_write_text(path, json.dumps(fresh, indent=2, ensure_ascii=False))
        return len(to_add)

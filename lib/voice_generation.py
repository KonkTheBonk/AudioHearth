"""Stage 5 proper: design one VoiceDesign neutral reference clip per
character (acoustic identity only -- register, timbre, age, sex, pitch; no
emotion, see voice_instruct.py's module docstring for why that's kept
separate). Moved out of scripts/voice_pipeline/generate_character_voices.py
(now a thin wrapper) to make it importable from the web backend, same split
already used for lib/voice_enrichment.py.

Adds two things the CLI script never had: a per-clip metadata sidecar (seed/
instruct/temperature/text -- nothing recorded any of this before, so a clip
that turned out wrong could only be regenerated with fresh, unrelated
values) and a resolvable-but-overridable seed suggestion shown to the user
*before* generation, rather than assign-once-and-hide.

Every clip lives under voice_paths.folder(book_name, category, name) --
one real per-book, per-character folder holding the neutral anchor
alongside its whole emotion pack (see voice_paths.py) -- not a flat,
book-agnostic directory like before this session's sixth round.

BREEZE (audio_backend "breeze", 2026-10-02). The same steps against Breeze TTS 2,
in the project's Breeze tree (voice_paths.root() follows the loaded project's
backend), with these differences:

  * the description is the character's Breeze design (breeze_casting, of the
    current version -- an older one counts as none), not the Qwen instruct
    built from the enrichment fields;
  * the seed is `breeze.seed` on the character, never `voice_seed` -- the two
    models render one number as two unrelated voices -- and seed_registry keeps
    a separate used/bad list for it;
  * the per-voice dial is cfg (adherence to the description, default 4), not
    temperature, which Breeze fixes per server process;
  * the clip is designed under the server's /output (its /voices is read-only)
    and moved into the voices tree, with `neutral.reference.txt` beside it --
    that pair is the whole registration, there is no server registry;
  * one seed gives a different voice on the R9700 than on the 4070, so the
    clip records which server made it and a regenerate goes back to it;
  * "Generate all" spreads over every Breeze server that is up, one character
    per pull (_run_on_breeze_servers).
"""
import json
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import audio_backend
import breeze_casting
import breeze_sex_check
import breeze_tts
import characters_store
import fileio
import projects
import resource_monitor
import seed_registry
import seed_vc
import tts
import undo
import voice_acoustics
import voice_enrichment
import voice_instruct
import voice_packs
import voice_paths

# Shared by every caller that retries a generation on an acoustic-gate
# "implausible" result (main-cast neutral-voice endpoint, single-archetype
# regenerate, and generic_cast.generate_all_neutral_voices) -- one place so
# the retry budget can't drift between call sites.
MAX_ACOUSTIC_RETRIES = 3

# Deliberately varied in shape -- a question, an aside, a plain middle, a
# resigned close -- rather than one register held flat start to finish. See
# generate_character_voices.py's original docstring (seed_VC.md 9.5): a
# flatly "studied neutral" anchor caps every emotion later converted onto
# it, not just the neutral entry itself.
REFERENCE_TEXT = (
    "Wait -- is that truly what you saw? Because from where I stood, it "
    "looked nothing like the stories they tell now. I have walked a long "
    "road to say this plainly: some promises were kept, and far more were "
    "not. So be it. Whatever comes of it now is out of my hands."
)

# Breeze design's cfg: how hard the voice follows its description. Upstream's
# value, and what the Phase 0 listening test was judged at.
CFG_DEFAULT = breeze_tts.DESIGN_CFG_DEFAULT

# Server default is 0.9 (see ai-tts/server/qwen_tts/inference/qwen3_tts_model.py).
# 20% lower by default here -- same as the original script -- but always a
# first-class, visible/editable parameter in the web UI, not a hidden constant.
TEMPERATURE_DEFAULT = 0.9 * 0.8

BASE_SEED = 1000  # matches assign_character_seeds.py's convention

# seed_VC.md: "Speaker-verification systems generally treat ~0.7 as the
# same-speaker threshold" -- cross-validated against this cast directly by
# cast_neutral_similarity.py (CAMPPlus pairwise check, see PROJECT_PLAN.md
# item 33): 113/300 pairs landed at/above it, and every pair independently
# judged "too similar by ear" was among them. Shown to the user as an
# editable default, not hardcoded -- see check_cast_similarity.
SIMILARITY_THRESHOLD_DEFAULT = 0.7


def is_breeze(backend: str = None) -> bool:
    return audio_backend.resolve(backend) != audio_backend.DEFAULT


def seed_of(character: dict, backend: str = None):
    """The character's stored seed for `backend`: `voice_seed` for Qwen,
    `breeze.seed` for Breeze."""
    if is_breeze(backend):
        return (character.get("breeze") or {}).get("seed")
    return character.get("voice_seed")


def persist_seed(characters_path: Path, index: int, name: str, seed: int, progress_callback=None,
                 backend: str = None) -> bool:
    """Write the seed a generation used back into characters.json, into the
    backend's own field (patch_character re-reads the file under its lock)."""
    if is_breeze(backend):
        return characters_store.patch_character(characters_path, index, name, {}, progress_callback,
                                                nested={"breeze": {"seed": seed}})
    return characters_store.patch_character(characters_path, index, name, {"voice_seed": seed}, progress_callback)


def _with_seed(character: dict, seed: int, backend: str = None) -> None:
    """Set the seed on an in-memory character (see generate_all_neutral_voices
    for why the in-memory copy has to follow what was persisted)."""
    if is_breeze(backend):
        character["breeze"] = {**(character.get("breeze") or {}), "seed": seed}
    else:
        character["voice_seed"] = seed


def design_description(character: dict, backend: str = None) -> str | None:
    """What the voice is designed from, for the backend: the Qwen instruct
    built from the enrichment fields, or the Breeze design. None when the
    character has not got what that needs yet."""
    if is_breeze(backend):
        if breeze_casting.design_version(character) < breeze_casting.CURRENT_VERSION:
            return None                    # none, or an older design: Enrich casts it first
        return ((character.get("breeze") or {}).get("design") or "").strip() or None
    if not all(f in character for f in voice_enrichment.REQUIRED_FIELDS):
        return None
    return voice_instruct.build_voice_design_instruct(
        sex=character["sex"], age_bucket=character["age_bucket"],
        age_number=character["age_number"], pitch=character["pitch"],
        characteristics=character["characteristics"], is_human=character["is_human"],
        vocal_trait=character.get("vocal_trait"),
    )


def _breeze_server(preferred: str = None) -> str:
    """A Breeze server to design on: `preferred` (the one that made the
    existing clip, so its seed gives the same voice again) when it is up, else
    the first that is."""
    up = breeze_tts.available_servers()
    if preferred and preferred.rstrip("/") in up:
        return preferred.rstrip("/")
    if not up:
        raise breeze_tts.BreezeTTSError(
            "No Breeze TTS server is answering -- open TTS Setup on the Voice step and switch a card on "
            "(its container takes a minute to come up).")
    return up[0]


def _breeze_design_clip(description: str, text: str, seed: int, cfg_scale: float, dest: Path,
                        base_url: str, progress_callback=None) -> dict:
    """Design one clip on `base_url` and move it to `dest` in the voices tree.

    The server writes under its /output (its /voices mount is read-only), to a
    unique scratch name so two designs at once never collide; both trees are in
    the project folder, so the move is a rename. A server that answers out of
    memory restarts itself (ai-tts breeze-tts/server/app.py): wait for the new
    process and try once more, as narration does.
    """
    scratch = f"_design/{uuid.uuid4().hex}"
    for attempt in (1, 2):
        try:
            clip = breeze_tts.design(description, text, scratch, seed, cfg_scale, base_url=base_url)
            break
        except tts.TTSError as e:
            if attempt == 2 or not tts.is_restarting(str(e)):
                raise
            if progress_callback:
                progress_callback({"message": "The Breeze server ran out of memory and is restarting -- trying again..."})
            if not breeze_tts.wait_for_restart(base_url):
                raise
    src = audio_backend.mount_root("breeze", "output") / f"{scratch}.wav"
    if not src.is_file():
        raise breeze_tts.BreezeTTSError(f"The Breeze server reported {clip.get('path')!r} but {src} does not exist -- "
                                        f"is it mounting this project's breeze-output?")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    return clip


def resolve_neutral_clip_path(book_name: str, category: str, character_name: str) -> Path | None:
    """Resolve a safe, existing path to a character's neutral clip, or None
    if it doesn't exist or the resolved path escapes VOICES_ROOT (all three
    args are user-controlled via query params on the serving endpoint --
    this is the path-traversal guard, same convention as
    voice_paths.resolve_clip_path, which it delegates to)."""
    return voice_paths.resolve_clip_path(book_name, category, character_name, "neutral")


def _read_metadata(book_name: str, category: str, name: str) -> dict | None:
    path = voice_paths.metadata_path(book_name, category, name, "neutral")
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def resolve_seed(character: dict, all_characters: list, book_name: str = None,
                 category: str = voice_paths.MAIN_CHARACTERS, backend: str = None) -> int:
    """The seed to suggest to the user before generation -- the character's
    already-assigned `voice_seed` if it has one, else the next unused value
    starting from BASE_SEED (same convention as assign_character_seeds.py),
    skipping both this book's cast (`all_characters`) AND anything the
    project-wide `seed_registry` already knows is claimed by someone else or
    confirmed bad (e.g. a seed that produced a mismatched voice for a
    completely different character or book). A suggestion, not an
    assignment: the web UI shows this in an editable field, and whatever
    seed is actually used for a generation call -- suggested or overridden
    -- gets persisted back as the character's `voice_seed`, so the *next*
    suggestion for this character is always "whatever was last actually
    used."
    """
    existing = seed_of(character, backend)
    if existing is not None:
        return existing
    # Then whatever this character's own pack on disk was built with. Without
    # this, a character whose characters.json entry lost its seed (a vault reset
    # rebuilds that file; the voices outside the vault survive) gets suggested a
    # fresh unused value -- so Regenerate would quietly replace a finished
    # identity with a different one rather than reproduce it.
    if book_name:
        recorded = voice_packs.recorded_seed(book_name, category, character.get("name") or "")
        if recorded is not None:
            return recorded
    used = {seed_of(c, backend) for c in all_characters if seed_of(c, backend) is not None}
    seed = BASE_SEED
    while seed in used or not seed_registry.is_available(seed, backend=backend):
        seed += 1
    return seed


def neutral_voice_status(book_name: str, category: str, character: dict) -> dict:
    """Read-only: does a clip exist, what metadata (if any) produced it, and
    what would generation use right now given the character's current
    enrichment fields. Never raises -- a character missing enrichment
    fields just reports reduced info rather than failing the whole call.

    `exists` is filesystem-based (resolve_neutral_clip_path), not a live
    query against the TTS server's voice registry (tts.voice_exists) --
    filesystem-based avoids both a network round trip for a status badge
    and a real bug the registry query had: a momentarily unreachable TTS
    server used to make every "generated" badge falsely flip to "no clip".
    """
    name = character["name"]
    exists = resolve_neutral_clip_path(book_name, category, name) is not None
    breeze = is_breeze()
    instruct_preview = design_description(character)

    return {
        "exists": exists,
        # Made from an older Breeze design: Generate all redoes it.
        "outdated": exists and voice_is_outdated(book_name, category, name),
        # An undo went back further than the clips are kept.
        "undone": exists and voice_to_redo(book_name, category, name),
        # Has what the backend designs from: the enrichment fields for Qwen,
        # a Breeze design (Enrich, or Extend to Breeze) for Breeze.
        "is_enriched": instruct_preview is not None,
        "metadata": _read_metadata(book_name, category, name),
        "instruct_preview": instruct_preview,
        "reference_text_default": REFERENCE_TEXT,
        "backend": audio_backend.active(),
        "temperature_default": None if breeze else TEMPERATURE_DEFAULT,
        "cfg_default": CFG_DEFAULT if breeze else None,
    }


def recheck_acoustic_plausibility(book_name: str, category: str, character: dict) -> dict:
    """Re-run the F0 gender-plausibility check against an EXISTING clip,
    without regenerating it -- for clips that predate the acoustic gate (no
    `acoustic_check` in their metadata yet), or to re-verify by ear-and-Hz
    without burning a generation. Updates the persisted meta.json and the
    seed_registry exactly like generate_neutral_voice's own check does, so
    the result sticks around for the UI/future callers, not just this
    response.

    Returns {"acoustic_check", "mean_f0", "sex"}. Raises FileNotFoundError
    if there's no clip yet -- nothing to check.
    """
    name = character["name"]
    clip_path = resolve_neutral_clip_path(book_name, category, name)
    if clip_path is None:
        raise FileNotFoundError(f"No neutral clip for {name!r} yet -- nothing to check.")

    metadata = _read_metadata(book_name, category, name) or {}
    sex = character.get("sex")
    f0 = voice_acoustics.mean_f0(clip_path)
    seed = metadata.get("seed")
    registry_name = voice_paths.registry_name(book_name, category, name, "neutral")
    plausible = _sounds_like_sex(metadata, clip_path, character, registry_name)

    if plausible is None:
        metadata["acoustic_check"] = "skipped"
    elif plausible:
        metadata["acoustic_check"] = "passed"
        if seed is not None:
            seed_registry.mark_used(seed, owner=registry_name)
    else:
        metadata["acoustic_check"] = "implausible"
        if seed is not None:
            seed_registry.mark_bad(seed, reason=f"does not sound {sex!r} (owner: {registry_name}, found on manual re-check)")

    meta_path = voice_paths.metadata_path(book_name, category, name, "neutral")
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))

    return {"acoustic_check": metadata["acoustic_check"], "mean_f0": f0, "sex": sex}


def generate_neutral_voice(
    character: dict, all_characters: list, *, book_name: str, category: str = voice_paths.MAIN_CHARACTERS,
    text: str = None, seed: int = None, temperature: float = None, instruct: str = None,
    cfg_scale: float = None, base_url: str = None, progress_callback=None, cancel_event=None,
) -> dict:
    """Generate (or regenerate -- design_voice overwrites unconditionally,
    confirmed against the TTS server's own save handler, no delete needed
    first) one character's neutral clip.

    The metadata sidecar is written *before* calling the TTS server, not
    after success -- it's the actual input config for the clip about to be
    generated, not just a post-hoc record. If generation fails, the file
    stays as a record of what was attempted and what a retry would reuse.

    `instruct`, when given, is used verbatim instead of the computed
    template -- lets a user hand-tune wording `build_voice_design_instruct`
    doesn't cover (e.g. a nuance no enrichment field captures) without
    needing to fight the template. `instruct_inputs` in the metadata still
    records the character's actual enrichment fields either way, so a
    future regeneration's *default* is always derivable from real data,
    even after a one-off manual override.

    Returns the metadata dict, plus `seed_changed` (True if this call used
    a different seed than the character's current `voice_seed` -- the
    caller is responsible for persisting that back into characters.json,
    this function only touches the voices/ directory), plus
    `acoustic_check` ("passed"/"implausible"/"skipped" -- see
    voice_acoustics.py; "implausible" means the generated clip's F0 doesn't
    match the character's `sex`, e.g. a "stuck seed" rendering the wrong
    gender regardless of instruct wording -- a real, confirmed-live bug.
    This function does NOT retry on its own on a bad result -- it always
    generates with exactly the seed it was given/resolved and reports what
    happened; a caller wanting automatic retry-with-a-new-seed on failure
    owns that loop itself, since only the caller knows whether the seed
    was an explicit human choice that shouldn't be silently overridden).
    A failed check permanently marks the seed "bad" in the project-wide
    seed_registry, so no future automatic suggestion anywhere draws it
    again.

    Breeze (the loaded project's backend): designs from the Breeze design with
    `cfg_scale` (temperature does not apply), on `base_url` or the server that
    made the existing clip -- see the module docstring.
    """
    if is_breeze():
        return _generate_breeze_neutral(
            character, all_characters, book_name=book_name, category=category, text=text, seed=seed,
            instruct=instruct, cfg_scale=cfg_scale, base_url=base_url, progress_callback=progress_callback)
    name = character["name"]
    registry_name = voice_paths.registry_name(book_name, category, name, "neutral")
    if progress_callback:
        progress_callback({"message": f"Preparing to generate {name}'s neutral voice..."})

    resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)

    resolved_text = text or REFERENCE_TEXT
    resolved_seed = seed if seed is not None else resolve_seed(character, all_characters, book_name, category)
    resolved_temperature = temperature if temperature is not None else TEMPERATURE_DEFAULT
    resolved_instruct = instruct or voice_instruct.build_voice_design_instruct(
        sex=character["sex"], age_bucket=character["age_bucket"],
        age_number=character["age_number"], pitch=character["pitch"],
        characteristics=character["characteristics"], is_human=character["is_human"],
        vocal_trait=character.get("vocal_trait"),
    )

    metadata = {
        "text": resolved_text,
        "instruct": resolved_instruct,
        "seed": resolved_seed,
        "temperature": resolved_temperature,
        "instruct_inputs": {
            "sex": character["sex"], "age_bucket": character["age_bucket"],
            "age_number": character["age_number"], "pitch": character["pitch"],
            "characteristics": character["characteristics"], "is_human": character["is_human"],
            "vocal_trait": character.get("vocal_trait"),
        },
        "generated_at": None,  # filled in only once the call below actually succeeds
    }
    meta_path = voice_paths.metadata_path(book_name, category, name, "neutral")
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))

    if progress_callback:
        progress_callback({"message": f"Designing {name}'s voice (seed {resolved_seed})..."})
    tts.design_voice(
        name=registry_name, text=resolved_text, instruct=resolved_instruct,
        seed=resolved_seed, temperature=resolved_temperature,
    )

    metadata["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    clip_path = voice_paths.clip_path(book_name, category, name, "neutral")
    _acoustic_gate(metadata, clip_path, character, resolved_seed, registry_name, progress_callback)

    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))
    # Describe the pack next to its clips, so it stays legible after a rename
    # and can be adopted by another project -- see voice_packs.py. Written on
    # every generation rather than backfilled, because a description that only
    # exists for packs made from now on is one a matcher cannot use on the
    # library it was built for.
    voice_packs.write_manifest(book_name, category, name, character, source="generated")
    if progress_callback:
        progress_callback({"message": f"{name}: neutral voice generated."})

    metadata["seed_changed"] = resolved_seed != character.get("voice_seed")
    return metadata


def _age_bucket(character: dict):
    """The age bucket the pitch check uses: a Breeze project's from its casting
    (its cast may have no Qwen fields), else the enrichment's."""
    return breeze_casting.age_fields(character)[0] if is_breeze() else character.get("age_bucket")


def _sounds_like_sex(metadata: dict, clip_path: Path, character: dict, registry_name: str):
    """True / False / None (cannot tell). Breeze: the CAMPPlus lean against the
    shipped references decides when it is clear (breeze_sex_check -- mean F0
    rejected believable fast or loud men); otherwise, and for Qwen, the F0
    range of the character's sex and age."""
    if is_breeze():
        verdict, lean = breeze_sex_check.verdict(registry_name, character.get("sex"), metadata.get("server"))
        if lean is not None:
            metadata["sex_lean"] = round(lean, 3)
        if verdict is not None:
            return verdict
    return voice_acoustics.is_plausible_for_sex(clip_path, character.get("sex"), _age_bucket(character))


def voice_is_outdated(book_name: str, category: str, name: str) -> bool:
    """A Breeze voice made from a design older than the current version, or a
    clip an undo could not put back (undo.voices_to_redo) -- regenerated by
    Generate all, and narration refuses to start with one."""
    if voice_to_redo(book_name, category, name):
        return True
    return is_breeze() and breeze_casting.voice_outdated(_read_metadata(book_name, category, name))


def voice_to_redo(book_name: str, category: str, name: str) -> bool:
    """Whether an undo restored this voice's text and seed but not its clip."""
    folder = voice_paths.folder(book_name, category, name).resolve()
    return any(p.resolve().parent == folder for p in undo.voices_to_redo(projects.active_project()))


def made_from(book_name: str, category: str, name: str) -> dict:
    """For a Breeze voice an undo left to be made again: what its restored
    metadata says the wanted clip was made from -- the card it was made on, its
    cfg, its text, and its description, which may have been typed on the voice
    card and be nowhere else. {} for any other voice."""
    meta = _read_metadata(book_name, category, name) or {}
    if meta.get("backend") != "breeze" or breeze_casting.voice_outdated(meta) \
            or not voice_to_redo(book_name, category, name):
        return {}
    wanted = {"instruct": meta.get("instruct"), "text": meta.get("text"), "cfg_scale": meta.get("cfg_scale"),
              "base_url": meta.get("server"), "first_seed": meta.get("seed")}
    return {k: v for k, v in wanted.items() if v is not None}


def outdated_cast_voices(book_name: str, characters: list) -> list:
    """The voices a Breeze narration would use that were made from an older
    design: each main-cast character's own, and every archetype the
    supporting cast is routed to. Narration refuses to start while any is
    left -- one book is never voiced by two generations of designs (user,
    2026-10-09). In a Qwen project only those an undo left (voice_to_redo)."""
    stale, archetypes = [], set()
    for c in characters:
        if c.get("voice_mode") == "archetype":
            if c.get("archetype"):
                archetypes.add(c["archetype"])
        elif voice_is_outdated(book_name, voice_paths.MAIN_CHARACTERS, c["name"]):
            stale.append(c["name"])
    stale += sorted(a for a in archetypes if voice_is_outdated(book_name, voice_paths.GENERIC_VOICES, a))
    return stale


def _acoustic_gate(metadata: dict, clip_path: Path, character: dict, seed: int, registry_name: str,
                   progress_callback=None) -> None:
    """The F0 sex check on a fresh clip, recorded in `metadata` and the seed
    registry (of the loaded project's backend)."""
    name = character["name"]
    plausible = _sounds_like_sex(metadata, clip_path, character, registry_name)
    if plausible is None:
        metadata["acoustic_check"] = "skipped"
        seed_registry.mark_used(seed, owner=registry_name)
    elif plausible:
        metadata["acoustic_check"] = "passed"
        seed_registry.mark_used(seed, owner=registry_name)
    else:
        metadata["acoustic_check"] = "implausible"
        seed_registry.mark_bad(seed, reason=f"does not sound {character.get('sex')!r} (owner: {registry_name})")
        if progress_callback:
            progress_callback({"message": f"{name}: ⚠ generated clip doesn't sound {character.get('sex')} -- seed {seed} marked bad."})


def _generate_breeze_neutral(character: dict, all_characters: list, *, book_name: str, category: str,
                             text: str = None, seed: int = None, instruct: str = None, cfg_scale: float = None,
                             base_url: str = None, progress_callback=None) -> dict:
    """generate_neutral_voice for a Breeze project. Same contract: metadata
    written before the call, the acoustic gate after, no retry of its own."""
    name = character["name"]
    registry_name = voice_paths.registry_name(book_name, category, name, "neutral")
    description = (instruct or "").strip() or design_description(character)
    if not description:
        raise ValueError(f"{name} has no current Breeze voice design -- run Enrich voice profiles on Step 2 "
                         f"(or write a description in the card).")
    if progress_callback:
        progress_callback({"message": f"Preparing to design {name}'s Breeze voice..."})

    resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)

    previous = _read_metadata(book_name, category, name) or {}
    server = _breeze_server(base_url or previous.get("server"))
    resolved_text = text or REFERENCE_TEXT
    resolved_seed = seed if seed is not None else resolve_seed(character, all_characters, book_name, category)
    resolved_cfg = breeze_tts.cfg(cfg_scale if cfg_scale is not None else CFG_DEFAULT)
    breeze = character.get("breeze") or {}
    age_bucket, age_number, _ = breeze_casting.age_fields(character)
    metadata = {
        "backend": "breeze",
        "text": resolved_text,
        "instruct": description,
        # A description written in the card is the user's own and current.
        "design_version": breeze_casting.CURRENT_VERSION if (instruct or "").strip()
                          else breeze_casting.design_version(character),
        "seed": resolved_seed,
        "cfg_scale": resolved_cfg,
        # The same seed renders a different voice on the other card.
        "server": server,
        "instruct_inputs": {
            "design": breeze.get("design"), "invented": breeze.get("invented"),
            "accent": character.get("accent"), "sex": character.get("sex"),
            "age_bucket": age_bucket, "age_number": age_number,
        },
        "generated_at": None,
    }
    meta_path = voice_paths.metadata_path(book_name, category, name, "neutral")
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))

    if progress_callback:
        progress_callback({"message": f"Designing {name}'s voice (seed {resolved_seed}, cfg {resolved_cfg})..."})
    clip_path = voice_paths.clip_path(book_name, category, name, "neutral")
    _breeze_design_clip(description, resolved_text, resolved_seed, resolved_cfg, clip_path, server, progress_callback)
    # The transcript sidecar is what makes the clip a voice the server can
    # clone: it refuses a reference without one.
    fileio.atomic_write_text(clip_path.parent / "neutral.reference.txt", resolved_text)

    metadata["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _acoustic_gate(metadata, clip_path, character, resolved_seed, registry_name, progress_callback)
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))
    voice_packs.write_manifest(book_name, category, name, character, source="generated")
    if progress_callback:
        progress_callback({"message": f"{name}: Breeze voice designed."})

    metadata["seed_changed"] = resolved_seed != seed_of(character)
    return metadata


def upload_neutral_voice(
    character: dict, all_characters: list, *, book_name: str, category: str = voice_paths.MAIN_CHARACTERS,
    source_path: Path, reference_text: str, seed: int = None, progress_callback=None,
) -> dict:
    """Use an existing audio file as a character's neutral voice, instead
    of generating one via tts.design_voice -- a real recording, or a clip
    already processed externally (e.g. formant/pitch-shifted with
    praat-parselmouth to turn a generated middle-aged voice into an old
    one). Converts to the same format every generated clip uses (pcm_s16le,
    24000Hz, mono -- confirmed via ffprobe against a real generated clip)
    so it's indistinguishable to every downstream stage, then registers it
    under the resolved registry name exactly like a generated clip is
    (tts.register_voice -- the "existing wav from somewhere else" path
    tts.py already documents, built for exactly this).

    Also writes <name>.reference.txt (generate_neutral_voice does not --
    only the metadata sidecar's "text" field) -- emotion_conversion.
    generate_emotion_pack specifically reads that file for the neutral
    emotion's own registration, and an accurate transcript matters even
    more for a real recording than a synthesized one.

    Returns the same shape as generate_neutral_voice (metadata plus
    `seed_changed`) so callers don't need to branch on how a clip was
    produced.
    """
    name = character["name"]
    registry_name = voice_paths.registry_name(book_name, category, name, "neutral")
    resolved_seed = seed if seed is not None else resolve_seed(character, all_characters, book_name, category)
    resolved_text = reference_text.strip()

    if progress_callback:
        progress_callback({"message": f"Converting uploaded clip for {name}..."})
    dest = voice_paths.clip_path(book_name, category, name, "neutral")
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(source_path), "-ac", "1", "-ar", "24000", "-sample_fmt", "s16", str(dest)],
        check=True, capture_output=True,
    )
    (dest.parent / "neutral.reference.txt").write_text(resolved_text, encoding="utf-8")

    metadata = {
        "text": resolved_text, "instruct": None, "seed": resolved_seed, "temperature": None,
        "source": "upload", "generated_at": None,
    }
    meta_path = voice_paths.metadata_path(book_name, category, name, "neutral")
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))

    if is_breeze():
        # The clip and its transcript sidecar, both written above, are the
        # whole registration for Breeze.
        metadata["backend"] = "breeze"
    else:
        if progress_callback:
            progress_callback({"message": f"Registering {name}'s uploaded voice..."})
        tts.register_voice(name=registry_name, audio_path=dest, reference_text=resolved_text)

    metadata["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))
    seed_registry.mark_used(resolved_seed, owner=registry_name)
    voice_packs.write_manifest(book_name, category, name, character, source="upload")
    if progress_callback:
        progress_callback({"message": f"{name}: uploaded voice registered."})

    metadata["seed_changed"] = resolved_seed != seed_of(character)
    return metadata


def generate_all_neutral_voices(
    characters_path: Path, *, book_name: str, progress_callback=None, cancel_event=None,
) -> dict:
    """Generate a neutral clip for every character in `characters_path` that
    doesn't have one yet, skipping any character on voice_mode="archetype"
    -- they use the shared generic-cast pool instead and never need an
    individual clip (see generic_cast.py). Existing clips are left
    untouched -- this only fills gaps; an intentional redo goes through the
    per-character Regenerate instead. Sequential, not parallel: design_voice() calls are
    already serialized server-side by the TTS engine's single lock, and
    each one starts with wait_until_llm_unloaded(), so submitting several at
    once wouldn't shorten the batch, only queue them behind each other.

    Writes characters.json back in place as soon as a new seed gets
    assigned (not once at the end) -- same incremental-durability
    convention as character_modeling.run_phase_b: a mid-batch crash or
    cancellation doesn't lose seed assignments already made. Each write goes
    through characters_store.patch_character, which re-reads the file fresh
    and re-attaches by the character's *true* original index (captured via
    enumerate() before filtering into `todo`, since `todo`'s own position
    isn't the character's real position in the file) -- not the stale
    in-memory `characters` snapshot read at the top of this function, which
    a concurrent PATCH/merge could have moved on from by the time any given
    character's generation finishes.

    Returns {"generated": [names], "already": [names], "failed": [names]}.

    Breeze: the same, spread over every Breeze server that is up
    (_run_on_breeze_servers). Seeds are assigned to the whole batch BEFORE
    any worker starts -- resolved one at a time against the cast, so two
    workers can never be handed the same "next unused" seed.
    """
    characters = json.loads(characters_path.read_text(encoding="utf-8"))
    # A voice made from an older Breeze design counts as missing (breeze_casting).
    have = lambda c: (resolve_neutral_clip_path(book_name, voice_paths.MAIN_CHARACTERS, c["name"]) is not None
                      and not voice_is_outdated(book_name, voice_paths.MAIN_CHARACTERS, c["name"]))
    todo = [(i, c) for i, c in enumerate(characters) if c.get("voice_mode") != "archetype" and not have(c)]
    already = [c["name"] for c in characters if have(c)]

    if progress_callback:
        progress_callback({
            "message": f"{len(already)} already generated, {len(todo)} to generate...",
            "current": 0, "total": len(todo),
        })

    if is_breeze():
        # What characters.json holds now -- the in-memory seeds are about to
        # be pre-assigned, so `seed_changed` can no longer say what to persist.
        stored = {orig_index: seed_of(character) for orig_index, character in todo}
        for _, character in todo:
            _with_seed(character, resolve_seed(character, characters, book_name))

        def design_one(item, server, report):
            orig_index, character = item
            metadata = generate_with_retries(
                character, characters, book_name=book_name, progress_callback=report,
                **{"first_seed": seed_of(character), "base_url": server,
                   **made_from(book_name, voice_paths.MAIN_CHARACTERS, character["name"])})
            if metadata["seed"] != stored[orig_index]:
                persist_seed(characters_path, orig_index, character["name"], metadata["seed"], report)
            _with_seed(character, metadata["seed"])

        result = _run_on_breeze_servers(todo, design_one, label=lambda item: item[1]["name"],
                                        noun="characters", progress_callback=progress_callback,
                                        cancel_event=cancel_event)
        return {"generated": result["done"], "already": already, "failed": result["failed"]}

    generated = []
    failed = []
    for step, (orig_index, character) in enumerate(todo, start=1):
        if cancel_event is not None and cancel_event.is_set():
            if progress_callback:
                progress_callback({"message": "Batch generation cancelled -- not starting further characters."})
            break
        name = character["name"]
        try:
            # Same retry-on-implausible loop already proven in three other
            # places (web/server.py's single-character and single-archetype
            # endpoints, generic_cast.generate_all_neutral_voices) -- this
            # bulk main-cast path used to call generate_neutral_voice
            # exactly once and never look at metadata["acoustic_check"],
            # the one bulk path with no automatic correction at all: a
            # wrong-gender voice from a bulk run just sat there silently.
            for attempt in range(1, MAX_ACOUSTIC_RETRIES + 1):
                seed = seed_registry.pick_random_available() if attempt > 1 else None
                metadata = generate_neutral_voice(
                    character, characters, book_name=book_name, seed=seed,
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                if metadata.get("acoustic_check") != "implausible":
                    break
                if progress_callback and attempt < MAX_ACOUSTIC_RETRIES:
                    progress_callback({"message": f"{name}: attempt {attempt}/{MAX_ACOUSTIC_RETRIES} sounded wrong-gender, retrying with a new seed..."})
            else:
                if progress_callback:
                    progress_callback({"message": f"{name}: still implausible after {MAX_ACOUSTIC_RETRIES} attempts -- needs a manual look (try a specific seed)."})
        except Exception as e:
            if progress_callback:
                progress_callback({
                    "message": f"[{step}/{len(todo)}] {name}: failed ({e!r})",
                    "current": step, "total": len(todo),
                })
            failed.append(name)
            continue
        if metadata["seed_changed"]:
            characters_store.patch_character(
                characters_path, orig_index, name, {"voice_seed": metadata["seed"]}, progress_callback,
            )
            # patch_character() only persists to disk -- it re-reads the file
            # fresh and never touches this process's own `characters` list
            # (that's the point, see its docstring). But resolve_seed()'s
            # collision check reads voice_seed off THIS SAME in-memory list
            # for every later character in this loop -- without this line,
            # every character in a batch run got BASE_SEED (1000), a real
            # bug found live: multiple different characters ended up sharing
            # one seed AND (for those with matching enrichment fields, e.g.
            # generic background characters) byte-identical audio, despite
            # being registered under different names.
            character["voice_seed"] = metadata["seed"]
        generated.append(name)
        if progress_callback:
            progress_callback({
                "message": f"[{step}/{len(todo)}] {name}: generated.",
                "current": step, "total": len(todo),
            })

    return {"generated": generated, "already": already, "failed": failed}


def generate_with_retries(character: dict, all_characters: list, *, book_name: str,
                          category: str = voice_paths.MAIN_CHARACTERS, first_seed: int = None,
                          next_seed=None, progress_callback=None, **kwargs) -> dict:
    """generate_neutral_voice with the acoustic gate's retry: the resolved (or
    `first_seed`) seed first, then a fresh one from `next_seed()` (default: a
    random available seed) after each implausible result. The loop every bulk
    and automatic path runs -- see generate_all_neutral_voices."""
    name = character["name"]
    for attempt in range(1, MAX_ACOUSTIC_RETRIES + 1):
        if attempt == 1:
            seed = first_seed
        else:
            seed = next_seed() if next_seed else seed_registry.pick_random_available()
        metadata = generate_neutral_voice(character, all_characters, book_name=book_name, category=category,
                                          seed=seed, progress_callback=progress_callback, **kwargs)
        if metadata.get("acoustic_check") != "implausible":
            return metadata
        if progress_callback and attempt < MAX_ACOUSTIC_RETRIES:
            progress_callback({"message": f"{name}: attempt {attempt}/{MAX_ACOUSTIC_RETRIES} sounded wrong-gender, retrying with a new seed..."})
    if progress_callback:
        progress_callback({"message": f"{name}: still implausible after {MAX_ACOUSTIC_RETRIES} attempts -- needs a manual look (try a specific seed)."})
    return metadata


def _unreachable(error: Exception) -> bool:
    return isinstance(error, tts.TTSError) and str(error).startswith("Cannot reach")


def _run_on_breeze_servers(items: list, work, *, label, noun: str, progress_callback=None,
                           cancel_event=None) -> dict:
    """Run `work(item, server_url, report)` over `items` with one thread per
    Breeze server that is up, each pulling the next item when it finishes one
    -- so a faster card simply does more of them.

    A server that stops answering hands its item back and its thread stops;
    the others carry on. Any other failure is that item's alone. Items still
    queued when every server has gone are reported failed, not silently
    dropped. Returns {"done": [labels], "failed": [labels]}.
    """
    servers = breeze_tts.available_servers()
    if not servers:
        raise breeze_tts.BreezeTTSError(
            "No Breeze TTS server is answering -- open TTS Setup on the Voice step and switch a card on.")
    queue, lock = deque(items), threading.Lock()
    done, failed, total = [], [], len(items)

    def report(event):
        if progress_callback:
            with lock:
                n = len(done) + len(failed)
            progress_callback({"current": n, "total": total, **event})

    def worker(server):
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return
            with lock:
                if not queue:
                    return
                item = queue.popleft()
            try:
                work(item, server, report)
            except Exception as e:
                if _unreachable(e):
                    with lock:
                        queue.appendleft(item)
                    report({"message": f"{server} stopped answering -- its share goes to the other card(s). ({e})"})
                    return
                with lock:
                    failed.append(label(item))
                report({"message": f"{label(item)}: failed ({e!r})"})
                continue
            with lock:
                done.append(label(item))
            report({"message": f"{label(item)}: done."})

    if progress_callback:
        progress_callback({"message": f"Designing {total} {noun} on {len(servers)} Breeze server(s): "
                                      f"{', '.join(servers)}", "current": 0, "total": total})
    threads = [threading.Thread(target=worker, args=(url,), daemon=True, name=f"breeze-design-{url}")
               for url in servers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if cancel_event is not None and cancel_event.is_set():
        if progress_callback:
            progress_callback({"message": f"Cancelled -- {len(queue)} {noun} not started."})
    else:
        failed.extend(label(item) for item in queue)
    return {"done": done, "failed": failed}


def discard_neutral_voice(book_name: str, category: str, character_name: str, *, registered_voices: set = None) -> dict:
    """Delete a character's individually-generated neutral clip -- local
    files (wav, metadata sidecar, reference text) and its TTS registration.
    For when a character has been reclassified to voice_mode="archetype"
    (generic_cast.py) and their individual neutral voice is no longer
    needed.

    Does NOT touch characters.json -- voice_seed stays as-is, so
    regenerating later (e.g. after loosening the cast-tiering threshold)
    reuses the same identity instead of getting a new one.

    `registered_voices`, when given, skips the tts.list_voices() round trip
    -- for a batch caller checking many characters, compute this once
    instead of once per character. Safe to call on a character with no clip
    at all -- reports what it actually found and removed, never raises for
    "nothing there".
    """
    name = character_name
    registry_name = voice_paths.registry_name(book_name, category, name, "neutral")
    folder = voice_paths.folder(book_name, category, name)
    removed_files = []
    for path in (folder / "neutral.wav", folder / "neutral.meta.json", folder / "neutral.reference.txt"):
        if path.is_file():
            path.unlink()
            removed_files.append(path.name)

    if is_breeze():
        # No server registry: removing the files was the whole job.
        return {"character": name, "removed_files": removed_files, "unregistered": False}
    if registered_voices is None:
        registered_voices = {v["name"] for v in tts.list_voices()} if tts.is_available() else set()
    unregistered = registry_name in registered_voices
    if unregistered:
        tts.delete_voice(registry_name)

    return {"character": name, "removed_files": removed_files, "unregistered": unregistered}


def check_cast_similarity(book_name: str, characters: list, threshold: float = None, extra_names: list = None) -> dict:
    """Pairwise CAMPPlus speaker-embedding similarity across every main-cast
    character that already has a neutral clip -- the live version of the
    by-hand cast_neutral_similarity.py check (PROJECT_PLAN.md item 33).
    Flags any pair at/above `threshold` (default SIMILARITY_THRESHOLD_
    DEFAULT, but passed through from the caller so a user can loosen/
    tighten it without a code change) as an acoustic collision risk --
    seed-vc's downstream identity conversion still needs distinguishable
    neutral anchors to work from, so this is a check on the anchors, not on
    final converted output.

    Excludes any character on voice_mode="archetype" -- supporting-cast
    characters deliberately share one of 13 generic-cast voices with each
    other (see generic_cast.py), so flagging them as similar to one another
    would be noise, not a real finding.

    `extra_names`, when given, are additional already-generated neutral
    clips' full registry names (e.g. the 13 generic archetype voices, via
    voice_paths.registry_name) also compared against the main cast -- to
    catch a main-cast character's individual voice colliding with a shared
    archetype voice a supporting character might end up using. Pairs among
    extra_names themselves are excluded from the result -- not the focus of
    this check, and archetypes are hand-picked to already be distinct from
    each other.

    Only compares characters that actually have a generated clip -- a
    character still at "no clip" contributes nothing to compare yet.
    Raises seed_vc.SeedVCError if the seed-vc container isn't reachable
    (it's profile-gated, COMPOSE_PROFILES=vc, not always up) -- or, in a
    Breeze project, breeze_tts.BreezeTTSError when no Breeze server is.
    """
    threshold = SIMILARITY_THRESHOLD_DEFAULT if threshold is None else threshold
    main_cast = [
        (c["name"], voice_paths.registry_name(book_name, voice_paths.MAIN_CHARACTERS, c["name"], "neutral"))
        for c in characters
        if c.get("voice_mode") != "archetype" and resolve_neutral_clip_path(book_name, voice_paths.MAIN_CHARACTERS, c["name"]) is not None
    ]
    extra = [(n, n) for n in (extra_names or []) if (voice_paths.root() / f"{n}.wav").is_file()]
    display_by_registry = {reg: disp for disp, reg in main_cast + extra}
    names = [reg for _, reg in main_cast + extra]
    if len(main_cast) < 1 or len(names) < 2:
        return {"threshold": threshold, "pairs": [], "flagged": [], "checked": [disp for disp, _ in main_cast + extra]}

    clips = [f"{name}.wav" for name in names]
    if is_breeze():
        # The Breeze server runs the same CAMPPlus model (scores match
        # seed-vc's), so a Breeze project needs no seed-vc for this.
        raw_pairs = breeze_tts.similarity(clips, base_url=_breeze_server())
    else:
        raw_pairs = seed_vc.pairwise_similarity(clips)
    pairs = [
        {"a": display_by_registry.get(p["a"][:-4], p["a"][:-4]), "b": display_by_registry.get(p["b"][:-4], p["b"][:-4]), "score": p["score"]}
        for p in raw_pairs
    ]
    extra_display = {disp for disp, _ in extra}
    pairs = [p for p in pairs if not (p["a"] in extra_display and p["b"] in extra_display)]
    flagged = sorted((p for p in pairs if p["score"] >= threshold), key=lambda p: -p["score"])
    return {"threshold": threshold, "pairs": pairs, "flagged": flagged, "checked": [disp for disp, _ in main_cast + extra]}

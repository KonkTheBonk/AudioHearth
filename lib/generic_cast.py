"""Stage 5d: the 13-voice generic archetype pool -- shared, project-wide
"stand-in" voices that supporting-cast characters (see
speaker_matching.tally_speaking_lines / server.py's classify-cast endpoint)
get redirected to instead of an individually-generated voice.

Structurally these are 13 permanent synthetic characters with hand-picked
(not LLM-extracted/enriched) profile fields, run through the exact same
per-character pipeline as any real character -- voice_generation.
generate_neutral_voice (stage 5) then emotion_conversion.generate_emotion_pack
(stage 5c) -- ending up with a real neutral anchor + a real 16-emotion pack
registered as "<archetype name> [<emotion>] VC2", indistinguishable at the
TTS registry level from any real character.

NOT generic_pool.py's "Generic Male"/"Generic Female" -- those are SOURCE
performances seed-vc converts FROM (2 identities x 15 emotions, never
narration-ready alone). This module's 13 identities are narration-ready
TARGETS at the opposite end of that pipeline, each with a genuine neutral
anchor conversions land on.

Generated once, reused across every book -- same project-wide scope as
generic_pool.py. Never written into any book's characters.json.
"""
import json
from pathlib import Path

import audio_backend
import breeze_casting
import emotion_conversion
import fileio
import seed_registry
import seed_vc
import tts
import voice_generation
import voice_paths

# Archetypes have no characters.json to persist a corrected seed into (see
# ARCHETYPES's own hardcoded voice_seed values below) -- a real, live bug
# this exists to fix: generic_middleage_female_1/_2 (seeds 9109/9110)
# consistently rendered as young male voices regardless of the "senior/
# middle-aged female" instruct, and "Regenerate" couldn't help at all,
# since generation is fully deterministic and the hardcoded seed never
# changed. This sidecar lets a manually-chosen or successfully-randomized
# replacement seed override the hardcoded default, independent of any book.
# Qwen's file with no project loaded; tests patch it.
_OVERRIDES_PATH = audio_backend.legacy_root("voices") / ".archetype_seed_overrides.json"
_OVERRIDES_FILE = ".archetype_seed_overrides.json"


def _overrides_path(backend: str = None) -> Path:
    """In the backend's own voices tree -- a seed rescued for one model means
    nothing to the other. Qwen's with no project loaded: _OVERRIDES_PATH."""
    backend = audio_backend.resolve(backend)
    return audio_backend.mount_root(backend, "voices", legacy=_OVERRIDES_PATH.parent) / _OVERRIDES_FILE


def _load_overrides(backend: str = None) -> dict:
    path = _overrides_path(backend)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save_overrides(overrides: dict, backend: str = None) -> None:
    # atomic_write_text, not write_text: this sits in the same directory as
    # seed_registry's file, holds the same class of small JSON state, and is
    # written from the same request-handler threads -- there is no reason for
    # the two to have different durability. A torn write here loses every
    # archetype's chosen seed, not just the one being set.
    path = _overrides_path(backend)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps(overrides, indent=2, ensure_ascii=False))


def set_seed_override(name: str, seed: int, backend: str = None) -> None:
    """Persist a manually-chosen or successfully-randomized seed for one
    archetype, so it's used instead of ARCHETYPES's hardcoded default from
    now on. Also records it in the project-wide seed_registry.
    """
    if name not in ARCHETYPES:
        raise KeyError(f"Unknown archetype {name!r}")
    # Same read-modify-write hazard as seed_registry.mark_used, and the same
    # reason jobs.BookBusyError doesn't cover it: this file is project-wide,
    # so two books can reach it concurrently by design.
    with fileio.path_lock(_overrides_path(backend)):
        overrides = _load_overrides(backend)
        overrides[name] = seed
        _save_overrides(overrides, backend)
    seed_registry.mark_used(seed, owner=name, backend=backend)


def randomize_seed(name: str, backend: str = None) -> int:
    """Draw and persist a fresh seed for one archetype, avoiding anything
    the project-wide registry already knows is claimed or confirmed bad --
    the actual escape hatch for a stuck seed like 9109/9110. Returns the
    new seed."""
    seed = seed_registry.pick_random_available(backend=backend)
    set_seed_override(name, seed, backend)
    return seed

# Distinct from real-cast seeds (voice_generation.BASE_SEED = 1000+) and
# generic_pool.py's GENERIC_IDENTITIES seeds (9001/9002) -- its own isolated
# range, same convention that module documents.
ARCHETYPE_BASE_SEED = 9100

# pitch values are exactly voice_instruct.PITCH_DEFAULTS[age_bucket][sex],
# not arbitrary -- kept consistent with what a real character with the same
# demographics would default to. _1/_2 variants within a bucket deliberately
# differ in characteristics/age_number/seed so they're audibly distinct, not
# just two labels for the same voice (the same collision concern
# voice_generation.check_cast_similarity exists to catch for real
# characters). `personality` is carried for schema completeness / admin-UI
# readability, matching generic_pool.py's own GENERIC_PERSONALITY precedent
# -- it's currently inert here, since voice_generation.generate_neutral_voice
# builds its instruct via build_voice_design_instruct (sex/age/pitch/
# characteristics only), not the personality-consuming build_schema_instruct
# path generic_pool.py uses.
ARCHETYPES = {
    "generic_young_male_1": {
        "sex": "male", "age_bucket": "young_adult", "age_number": 24, "pitch": "medium",
        "pitch_source": "hand_picked", "characteristics": ["resonant"], "is_human": True, "vocal_trait": None,
        "personality": "Easygoing and quick to laugh, a background voice with no strong edges.",
        "voice_seed": ARCHETYPE_BASE_SEED + 0,
    },
    "generic_young_male_2": {
        "sex": "male", "age_bucket": "young_adult", "age_number": 27, "pitch": "medium",
        "pitch_source": "hand_picked", "characteristics": ["crisp"], "is_human": True, "vocal_trait": None,
        "personality": "Clipped and businesslike, efficient rather than warm.",
        "voice_seed": ARCHETYPE_BASE_SEED + 1,
    },
    "generic_middleage_male_1": {
        "sex": "male", "age_bucket": "middle_aged", "age_number": 42, "pitch": "low",
        "pitch_source": "hand_picked", "characteristics": ["resonant", "mellow"], "is_human": True, "vocal_trait": None,
        "personality": "Steady and unhurried, the voice of someone used to being listened to.",
        "voice_seed": ARCHETYPE_BASE_SEED + 2,
    },
    "generic_middleage_male_2": {
        "sex": "male", "age_bucket": "middle_aged", "age_number": 48, "pitch": "low",
        "pitch_source": "hand_picked", "characteristics": ["deep"], "is_human": True, "vocal_trait": None,
        "personality": "Gruff and plainspoken, little patience for small talk.",
        "voice_seed": ARCHETYPE_BASE_SEED + 3,
    },
    "generic_kid_1": {
        "sex": "unknown", "age_bucket": "child", "age_number": 9, "pitch": "high",
        "pitch_source": "hand_picked", "characteristics": ["sweet"], "is_human": True, "vocal_trait": None,
        "personality": "Bright and curious, still finding its footing in the world.",
        "voice_seed": ARCHETYPE_BASE_SEED + 4,
    },
    "generic_young_female_1": {
        "sex": "female", "age_bucket": "young_adult", "age_number": 23, "pitch": "slightly_high",
        "pitch_source": "hand_picked", "characteristics": ["sweet"], "is_human": True, "vocal_trait": None,
        "personality": "Warm and open, easy to like on first meeting.",
        "voice_seed": ARCHETYPE_BASE_SEED + 5,
    },
    "generic_young_female_2": {
        "sex": "female", "age_bucket": "young_adult", "age_number": 26, "pitch": "slightly_high",
        "pitch_source": "hand_picked", "characteristics": ["crisp"], "is_human": True, "vocal_trait": None,
        "personality": "Sharp and self-assured, doesn't waste words.",
        "voice_seed": ARCHETYPE_BASE_SEED + 6,
    },
    "generic_elderly_male_1": {
        "sex": "male", "age_bucket": "senior", "age_number": 68, "pitch": "low",
        "pitch_source": "hand_picked", "characteristics": ["husky"], "is_human": True, "vocal_trait": None,
        "personality": "Weathered and measured, a voice that has told a lot of stories.",
        "voice_seed": ARCHETYPE_BASE_SEED + 7,
    },
    "generic_elderly_male_2": {
        "sex": "male", "age_bucket": "senior", "age_number": 74, "pitch": "low",
        "pitch_source": "hand_picked", "characteristics": ["deep", "mellow"], "is_human": True, "vocal_trait": None,
        "personality": "Slow and deliberate, kindly but firm.",
        "voice_seed": ARCHETYPE_BASE_SEED + 8,
    },
    "generic_middleage_female_1": {
        "sex": "female", "age_bucket": "middle_aged", "age_number": 40, "pitch": "slightly_high",
        "pitch_source": "hand_picked", "characteristics": ["resonant"], "is_human": True, "vocal_trait": None,
        "personality": "Composed and capable, comfortable taking charge.",
        "voice_seed": ARCHETYPE_BASE_SEED + 9,
    },
    "generic_middleage_female_2": {
        "sex": "female", "age_bucket": "middle_aged", "age_number": 46, "pitch": "slightly_high",
        "pitch_source": "hand_picked", "characteristics": ["husky"], "is_human": True, "vocal_trait": None,
        "personality": "Dry-humored and direct, not easily impressed.",
        "voice_seed": ARCHETYPE_BASE_SEED + 10,
    },
    "generic_elderly_female_1": {
        "sex": "female", "age_bucket": "senior", "age_number": 66, "pitch": "medium",
        "pitch_source": "hand_picked", "characteristics": ["mellow"], "is_human": True, "vocal_trait": None,
        "personality": "Gentle and patient, speaks like she has all the time in the world.",
        "voice_seed": ARCHETYPE_BASE_SEED + 11,
    },
    "generic_elderly_female_2": {
        "sex": "female", "age_bucket": "senior", "age_number": 73, "pitch": "medium",
        "pitch_source": "hand_picked", "characteristics": ["crisp", "powerful"], "is_human": True, "vocal_trait": None,
        "personality": "Sharp-tongued and formidable, still commands a room.",
        "voice_seed": ARCHETYPE_BASE_SEED + 12,
    },
}

# What each archetype's Breeze voice is designed from -- written by hand in the
# form breeze_casting gives a real character (2026-10-09): sex and age first,
# the sound, a resting manner, a role last; no accent, because these stand in
# for anyone, and a plain everyday role for the same reason. The two of a
# bucket differ in register, texture and pace so they stay apart by ear, as the
# _1/_2 Qwen profiles do. Version: breeze_casting.CAST_VERSION -- the voices
# made from the older, Qwen-shaped designs are redone.
BREEZE_DESIGNS = {
    "generic_young_male_1": "Male, mid-20s. A warm, resonant voice, mid-range and relaxed, with clear, easy articulation. Friendly, easygoing manner. Everyday townsman.",
    "generic_young_male_2": "Male, late 20s. A crisp, slightly higher voice with clipped, precise articulation and a brisk pace. Efficient, matter-of-fact manner. Hired hand.",
    "generic_middleage_male_1": "Male, early 40s. A low, mellow baritone, smooth and unhurried. Assured, even-tempered manner. Seasoned tradesman.",
    "generic_middleage_male_2": "Male, late 40s. A deep, gruff voice with a rough edge, plain and blunt at a firm pace. Stern, no-nonsense manner. Old soldier.",
    "generic_kid_1": "Child, about nine. A bright, high, sweet voice, quick and light. Curious, lively manner. Village child.",
    "generic_young_female_1": "Female, early 20s. A warm, sweet voice, slightly high, soft and open. Friendly, gentle manner. Everyday townswoman.",
    "generic_young_female_2": "Female, mid-20s. A crisp, clear, mid-range voice with precise articulation and an economical pace. Confident, direct manner. Clerk.",
    "generic_elderly_male_1": "Male, late 60s. A low, husky, weathered voice with a slight rasp, measured and deliberate. Patient, worn manner. Retired labourer.",
    "generic_elderly_male_2": "Male, mid-70s. A deep, mellow, aged voice, slow and soft-edged. Kindly but firm manner. Village elder.",
    "generic_middleage_female_1": "Female, about 40. A resonant, composed, mid-range voice with clear articulation. Calm, capable manner. Household manager.",
    "generic_middleage_female_2": "Female, mid-40s. A husky, dry, slightly higher voice, direct and brisk. Matter-of-fact manner. Market trader.",
    "generic_elderly_female_1": "Female, mid-60s. A soft, mellow, aged voice, gentle and unhurried. Patient, warm manner. Grandmother.",
    "generic_elderly_female_2": "Female, early 70s. A crisp, strong, aged voice with sharp, precise articulation. Authoritative manner. Retired headmistress.",
}

# No numeric age ranges exist anywhere in voice_instruct.AGE_BUCKETS -- these
# two representative ages are defined here purely to make the one decision
# _teen_nearest_bucket needs (crossover lands at ~17-18, matching where most
# people would actually stop calling someone a "kid" by ear).
_CHILD_REPRESENTATIVE_AGE = 10
_YOUNG_ADULT_REPRESENTATIVE_AGE = 25

_BUCKET_VARIANTS = {
    ("young_adult", "male"): ["generic_young_male_1", "generic_young_male_2"],
    ("young_adult", "female"): ["generic_young_female_1", "generic_young_female_2"],
    ("middle_aged", "male"): ["generic_middleage_male_1", "generic_middleage_male_2"],
    ("middle_aged", "female"): ["generic_middleage_female_1", "generic_middleage_female_2"],
    ("senior", "male"): ["generic_elderly_male_1", "generic_elderly_male_2"],
    ("senior", "female"): ["generic_elderly_female_1", "generic_elderly_female_2"],
    ("child", None): ["generic_kid_1"],
}


def get_archetype(name: str) -> dict:
    """Full profile dict, structurally identical to a characters.json entry
    -- directly passable to voice_generation.*/emotion_conversion.*. Raises
    KeyError for an unknown name. `voice_seed` reflects a persisted override
    (set_seed_override/randomize_seed) when one exists, falling back to the
    hardcoded ARCHETYPES default otherwise.

    `breeze` = {design, seed} like a real character's, the seed from the
    Breeze override file or the same default number (a different model, so
    the same number is an unrelated voice). Read from the Breeze tree only
    in a Breeze project -- elsewhere that tree may not be mounted at all.
    """
    profile = {"name": name, **ARCHETYPES[name]}
    override = _load_overrides("qwen").get(name)
    if override is not None:
        profile["voice_seed"] = override
    breeze_seed = ARCHETYPES[name]["voice_seed"]
    if audio_backend.active() != audio_backend.DEFAULT:
        breeze_seed = _load_overrides("breeze").get(name, breeze_seed)
    profile["breeze"] = {"design": BREEZE_DESIGNS[name], "seed": breeze_seed,
                         "design_version": breeze_casting.CAST_VERSION}
    return profile


def all_archetype_profiles() -> list:
    return [get_archetype(name) for name in ARCHETYPES]


def _teen_nearest_bucket(age_number) -> str:
    """Teenagers have no dedicated archetype (see the 13-voice roster above)
    -- fall back to whichever neighboring bucket fits closer by apparent
    age. `age_number` absent (character never went through enrichment, or
    enrichment left it at a default) falls back consistently to
    "young_adult" rather than guessing per call.
    """
    if age_number is None:
        return "young_adult"
    dist_child = abs(age_number - _CHILD_REPRESENTATIVE_AGE)
    dist_young_adult = abs(age_number - _YOUNG_ADULT_REPRESENTATIVE_AGE)
    return "child" if dist_child <= dist_young_adult else "young_adult"


def _resolved_bucket(age_bucket: str, sex: str) -> tuple:
    if age_bucket == "child":
        return ("child", None)
    # Any sex other than male/female (including "unknown") defaults to
    # male -- there's no third archetype variant-set, matches
    # emotion_conversion._pool_for's identical any-other-sex->male fallback.
    return (age_bucket, sex if sex in ("male", "female") else "male")


def resolve_archetype(character: dict, cursor: dict) -> str:
    """Pick a supporting-cast character's archetype: nearest bucket (missing/
    unrecognized age_bucket defaults to "middle_aged", matching
    character_modeling.default_narrator_profile's own existing default),
    then round-robin across that bucket's 1-2 variants via `cursor` (a dict
    the CALLER owns and reuses across one whole classify-cast run, mutated
    in place, so consecutive same-bucket characters alternate _1/_2 instead
    of piling onto one voice).
    """
    age_bucket, age_number = character.get("age_bucket"), character.get("age_number")
    if voice_generation.is_breeze():          # a Breeze cast may have no Qwen fields
        age_bucket, age_number, _ = breeze_casting.age_fields(character)
    age_bucket = age_bucket or "middle_aged"
    if age_bucket == "teenager":
        age_bucket = _teen_nearest_bucket(age_number)
    if age_bucket not in ("child", "young_adult", "middle_aged", "senior"):
        age_bucket = "middle_aged"
    key = _resolved_bucket(age_bucket, character.get("sex"))
    variants = _BUCKET_VARIANTS[key]
    i = cursor.get(key, 0) % len(variants)
    cursor[key] = cursor.get(key, 0) + 1
    return variants[i]


def neutral_status(book_name: str) -> dict:
    return {name: voice_generation.neutral_voice_status(book_name, voice_paths.GENERIC_VOICES, get_archetype(name)) for name in ARCHETYPES}


def emotion_pack_status(book_name: str) -> dict:
    return {name: emotion_conversion.emotion_pack_status(book_name, voice_paths.GENERIC_VOICES, name) for name in ARCHETYPES}


def generate_all_neutral_voices(book_name: str, *, progress_callback=None, cancel_event=None) -> dict:
    """Loop voice_generation.generate_neutral_voice directly over all 13
    profiles (NOT voice_generation.generate_all_neutral_voices, which is
    characters.json-path-based and would try to persist voice_seed back
    into a book's file -- archetypes have no such file; their seed comes
    from ARCHETYPES or a persisted override, see set_seed_override).
    """
    profiles = all_archetype_profiles()
    # A voice made from an older Breeze design counts as missing (breeze_casting).
    missing = lambda p: (voice_generation.resolve_neutral_clip_path(book_name, voice_paths.GENERIC_VOICES, p["name"]) is None
                         or voice_generation.voice_is_outdated(book_name, voice_paths.GENERIC_VOICES, p["name"]))
    todo = [p for p in profiles if missing(p)]
    already = [p["name"] for p in profiles if not missing(p)]

    if progress_callback:
        progress_callback({
            "message": f"{len(already)} archetype(s) already generated, {len(todo)} to generate...",
            "current": 0, "total": len(todo),
        })

    if voice_generation.is_breeze():
        # Over every Breeze server that is up. Each archetype's first seed is
        # its own (distinct by construction), retries draw and persist a fresh
        # one, as below.
        def design_one(profile, server, report):
            voice_generation.generate_with_retries(
                profile, profiles, book_name=book_name, category=voice_paths.GENERIC_VOICES,
                next_seed=lambda: randomize_seed(profile["name"]), progress_callback=report,
                **{"first_seed": profile["breeze"]["seed"], "base_url": server,
                   **voice_generation.made_from(book_name, voice_paths.GENERIC_VOICES, profile["name"])})

        result = voice_generation._run_on_breeze_servers(
            todo, design_one, label=lambda p: p["name"], noun="archetypes",
            progress_callback=progress_callback, cancel_event=cancel_event)
        return {"generated": result["done"], "already": already, "failed": result["failed"]}

    generated, failed = [], []
    for step, profile in enumerate(todo, start=1):
        if cancel_event is not None and cancel_event.is_set():
            if progress_callback:
                progress_callback({"message": "Batch generation cancelled -- not starting further archetypes."})
            break
        name = profile["name"]
        try:
            # Same retry-on-implausible logic as the single-archetype
            # regenerate endpoint (server.py's generate_one_archetype) --
            # this bulk path used to call generate_neutral_voice exactly
            # once and ignore its acoustic_check result entirely, which is
            # how generic_middleage_female_2 (seed 9110) sat at
            # "implausible" indefinitely after a bulk "Generate all missing
            # neutral voices" run, with no way to notice short of opening
            # its meta.json by hand.
            for attempt in range(1, voice_generation.MAX_ACOUSTIC_RETRIES + 1):
                seed = randomize_seed(name) if attempt > 1 else profile["voice_seed"]
                metadata = voice_generation.generate_neutral_voice(
                    profile, profiles, book_name=book_name, category=voice_paths.GENERIC_VOICES, seed=seed,
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                if metadata.get("acoustic_check") != "implausible":
                    break
                if progress_callback and attempt < voice_generation.MAX_ACOUSTIC_RETRIES:
                    progress_callback({"message": f"{name}: attempt {attempt}/{voice_generation.MAX_ACOUSTIC_RETRIES} sounded wrong-gender, retrying with a new seed..."})
            else:
                if progress_callback:
                    progress_callback({"message": f"{name}: still implausible after {voice_generation.MAX_ACOUSTIC_RETRIES} attempts -- needs a manual look (try a specific seed)."})
        except Exception as e:
            failed.append(name)
            if progress_callback:
                progress_callback({"message": f"[{step}/{len(todo)}] {name}: failed ({e!r})", "current": step, "total": len(todo)})
            continue
        generated.append(name)
        if progress_callback:
            progress_callback({"message": f"[{step}/{len(todo)}] {name}: generated.", "current": step, "total": len(todo)})

    return {"generated": generated, "already": already, "failed": failed}


def discard_unused_individual_voices(book_name: str, characters_path: Path, *, progress_callback=None, cancel_event=None) -> dict:
    """Delete the individually-generated neutral clip + emotion pack (files
    and TTS registrations) for every character currently classified
    voice_mode="archetype" -- the cleanup half of cast tiering. Applying a
    tight threshold after a lot of characters already had individual voices
    generated (e.g. before this feature existed, or before a threshold
    change) leaves those now-unused files sitting around taking disk space
    and cluttering the TTS voice registry.

    Does NOT touch characters.json -- only removes now-unnecessary audio
    artifacts; voice_seed and every other field stay as they are, so
    regenerating an individual voice later (e.g. after loosening the
    threshold again) just reuses the same identity. Only ever touches
    characters already on voice_mode="archetype" -- never a character still
    at "individual".
    """
    characters = json.loads(characters_path.read_text(encoding="utf-8"))
    todo = [c for c in characters if c.get("voice_mode") == "archetype"]
    if progress_callback:
        progress_callback({
            "message": f"{len(todo)} supporting-cast character(s) to check...",
            "current": 0, "total": len(todo),
        })

    registered_voices = ({v["name"] for v in tts.list_voices()}
                         if not voice_generation.is_breeze() and tts.is_available() else set())

    discarded, untouched = [], []
    for step, character in enumerate(todo, start=1):
        if cancel_event is not None and cancel_event.is_set():
            if progress_callback:
                progress_callback({"message": "Discard cancelled -- not checking further characters."})
            break
        name = character["name"]
        neutral_result = voice_generation.discard_neutral_voice(book_name, voice_paths.MAIN_CHARACTERS, name, registered_voices=registered_voices)
        pack_result = emotion_conversion.discard_emotion_pack(book_name, voice_paths.MAIN_CHARACTERS, name, registered_voices=registered_voices)
        removed_count = len(neutral_result["removed_files"]) + len(pack_result["removed_files"])
        removed_anything = bool(removed_count or neutral_result["unregistered"] or pack_result["unregistered"])
        (discarded if removed_anything else untouched).append(name)
        if progress_callback:
            progress_callback({
                "message": f"[{step}/{len(todo)}] {name}: "
                           + (f"removed {removed_count} file(s)" if removed_anything else "nothing to remove"),
                "current": step, "total": len(todo),
            })

    return {"discarded": discarded, "untouched": untouched}


def generate_all_emotion_packs(book_name: str, *, progress_callback=None, cancel_event=None) -> dict:
    """emotion_conversion.generate_all_emotion_packs for the fixed 13-archetype
    list instead of a characters.json path -- the same pooled runner, so the
    archetypes spread over every seed-vc server that is up too.
    Raises emotion_conversion.EmotionPoolNotReadyError if the shared source
    pool isn't ready, seed_vc.SeedVCError if no seed-vc server is reachable.
    """
    return emotion_conversion.run_emotion_packs(
        all_archetype_profiles(), book_name=book_name, category=voice_paths.GENERIC_VOICES, noun="archetypes",
        progress_callback=progress_callback, cancel_event=cancel_event)

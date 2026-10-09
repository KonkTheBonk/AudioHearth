"""Stage 5a: resolve the TTS voice-design fields (age_bucket, age_number,
pitch, characteristics, vocal_trait) that characters.json doesn't have on
its own, and cache them onto each character.

Why this needs an LLM pass at all rather than pure Python: `age` is
frequently "unknown" and has to be inferred from voice_description/
character_arc when it is, and `characteristics` has to be picked from a
fixed vocabulary based on free-form prose -- both need real judgment about
the character's text, not a lookup. `pitch` is mostly a deterministic
age x sex default (see voice_instruct.PITCH_DEFAULTS) but can be overridden
by explicit textual evidence (a character described as "gravelly" or
"shrill"), which again needs the text read, not just the demographic
default applied blindly.

`vocal_trait` (added after a cast-wide CAMPPlus similarity check found a
crowded cluster of acoustically-similar background characters -- see
PROJECT_PLAN.md) is a permanent articulation/delivery quirk (lisp, stammer,
drawl), a different axis from `characteristics`' tonal texture. Null for
most characters -- set only on explicit textual evidence, never invented,
same principle as `pitch`'s override rule and the extraction prompt's own
"do not invent details not supported by the text".

Deliberately does NOT touch the per-line `emotion` tag or assemble any
instruct strings -- this only resolves the character-level fields. See
voice_instruct.py for the deterministic assembly step that runs at
generation time using this pass's cached output.

Resumable: skips any character that already has these fields cached, same
convention as design_cast_voices.py's voice_exists() check.

Moved here from scripts/voice_pipeline/enrich_cast_voices.py (which is now
a thin CLI wrapper around `enrich_cast()`) so the web backend can import it
-- web/server.py only has lib/ on its import path (the .pth-injected one),
not scripts/voice_pipeline/. Same lib-callable + thin-CLI-wrapper split
character_modeling.py already has.
"""
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import audio_backend
import breeze_casting
import characters_store
import llm
import resource_monitor
import validation
import voice_instruct
import vault

ENRICH_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_enrich_voice_profile")
# Output itself is a few dozen tokens; the real budget need is reasoning
# overhead, which is highly variable run to run even at reasoning_effort=
# "low" -- confirmed directly, a 2000 ceiling truncated multiple retries
# mid-reasoning before any JSON was emitted. Same lesson as
# character_modeling.py's CONSOLIDATE_MAX_TOKENS and scene_chunking.py's
# CHUNK_MAX_TOKENS: a generous ceiling costs nothing when the model finishes
# early.
ENRICH_MAX_TOKENS = 8000
ENRICH_MAX_RETRIES = 3

REQUIRED_FIELDS = ("is_human", "age_bucket", "age_number", "pitch", "pitch_source", "characteristics", "vocal_trait")


def has_qwen_fields(character: dict) -> bool:
    return all(f in character for f in REQUIRED_FIELDS)


def _print_event(event: dict) -> None:
    print(event.get("message", ""))


def _validate(response: str, stated_bucket: str = None) -> dict:
    """chat_with_retry's parse_fn: parses the raw response AND validates it,
    same contract as llm.parse_json_object -- reject anything malformed so a
    real retry triggers instead of caching garbage.

    `stated_bucket`: the bucket the identity's age plainly states
    (voice_instruct.age_bucket_of). Another bucket is accepted only WITH an
    age_override reason -- without one it is the model ignoring the age.
    """
    result = llm.parse_json_object(response)
    if result is None:
        return None
    if any(field not in result for field in REQUIRED_FIELDS):
        return None
    if not isinstance(result["is_human"], bool):
        return None
    if result["age_bucket"] not in voice_instruct.AGE_BUCKETS:
        return None
    if result["pitch"] not in voice_instruct.PITCH_VALUES:
        return None
    characteristics = result.get("characteristics")
    if not isinstance(characteristics, list) or not (1 <= len(characteristics) <= 2):
        return None
    vocab = voice_instruct.CHARACTERISTICS_VOCAB if result["is_human"] else voice_instruct.NON_HUMAN_CHARACTERISTICS_VOCAB
    if any(c not in vocab for c in characteristics):
        return None
    # vocal_trait: null (no textual evidence -- the common case) or a non-empty
    # string. Grounded in real text, not invented, same principle as the
    # extraction prompt's "do not invent details not supported by the text"
    # -- see PROJECT_PLAN.md's cast-similarity validation-pass note for why
    # this field exists at all.
    vocal_trait = result.get("vocal_trait")
    if vocal_trait is not None and not (isinstance(vocal_trait, str) and vocal_trait.strip()):
        return None
    # "He occasionally stammers when moved" is no trait a voice can have on
    # every line -- see validation.situational.
    if vocal_trait and validation.situational(vocal_trait):
        return None
    # Why the voice's age differs from the profile's (null when it does not).
    # Optional for an answer without it; the prompt asks for it.
    override = result.get("age_override")
    if override is not None and not (isinstance(override, str) and override.strip()):
        return None
    result["age_override"] = override.strip() if override else None
    if stated_bucket and result["age_bucket"] != stated_bucket and not result["age_override"]:
        return None
    return result


def enriched_age_is_stale(character: dict) -> bool:
    """True when a character's Qwen fields no longer answer its identity: the
    age or sex they were resolved from has changed since (a re-extraction
    re-decides them and keeps these fields), or -- for an entry enriched
    before that was recorded -- its bucket contradicts what the age plainly
    states, with no reason given."""
    if not has_qwen_fields(character):
        return False
    basis = character.get("enriched_from")
    if basis is not None:
        return basis.get("age") != character.get("age") or basis.get("sex") != character.get("sex")
    stated = voice_instruct.age_bucket_of(character.get("age"))
    return bool(stated) and stated != character.get("age_bucket") and not character.get("age_override")


def enrich_character(character: dict, progress_callback=None, reasoning_effort: str = "low", model: str = None) -> dict:
    """One LLM call, resolving is_human/age_bucket/age_number/pitch/
    characteristics/vocal_trait for a single character. Returns None if
    every retry failed."""
    aliases = ", ".join(character.get("aliases") or []) or "(none)"
    age = str(character.get("age", "unknown"))
    stated = voice_instruct.age_bucket_of(age)
    prompt = (
        ENRICH_PROMPT_TEMPLATE
        .replace("{name}", character.get("name", "unknown"))
        .replace("{aliases}", aliases)
        .replace("{sex}", character.get("sex", "unknown"))
        .replace("{age}", f"{age} (age_bucket {stated})" if stated else age)
        .replace("{voice_description}", character.get("voice_description", "unknown"))
        .replace("{accent}", character.get("accent") or "null")
        .replace("{character_arc}", character.get("character_arc", "unknown"))
    )
    return llm.chat_with_retry(
        prompt, ENRICH_MAX_TOKENS, ENRICH_MAX_RETRIES, "enrich", lambda r: _validate(r, stated),
        reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )


def enrich_cast(
    vault_path: Path, book_name: str, progress_callback=_print_event,
    skip_existing: bool = True, cancel_event=None, reasoning_effort: str = "low",
    model: str = None, workers: int = None, extend_only: bool = False,
) -> dict:
    """Resolve the voice fields of the project's audio engine for every
    character that lacks them (or every character, if skip_existing is False).

    Each engine has its own prompt (decided with the user, 2026-10-09): a Qwen
    project gets the Qwen fields (enrich_character); a Breeze project gets a
    Breeze casting (breeze_casting.cast_all -- profile + design, set apart from
    the voices it could be confused with), never derived from the Qwen fields.
    `extend_only` ("Extend to Breeze") runs the Breeze casting whatever the
    project's engine. Results are persisted per character as they complete
    (characters_store.patch_character) -- incremental durability, and no stale
    full-cast snapshot clobbering a concurrent PATCH/merge.

    Breeze: a character whose design is missing, older than the current
    version, or cast from an age/sex the identity no longer has is cast again
    (breeze_casting.needs_cast); with skip_existing False, everyone.

    `progress_callback` -- structured event dict, see character_modeling.py's
    run_phase_a docstring for the full convention this matches.
    `cancel_event`, when set, stops submitting further characters at the
    next opportunity -- already-in-flight ones still finish.

    Returns {"enriched": N, "already": N, "failed": [names]}.
    """
    resource_monitor.ensure_tts_not_loaded()
    characters_path = vault.book_dir(vault_path, book_name) / "characters.json"
    characters = json.loads(characters_path.read_text(encoding="utf-8"))

    if extend_only or audio_backend.active() == "breeze":
        todo = {i for i, c in enumerate(characters) if not skip_existing or breeze_casting.needs_cast(c)}
        progress_callback({"message": f"Breeze casting: {len(characters) - len(todo)} already cast, "
                                      f"{len(todo)} to cast...", "current": 0, "total": len(todo)})
        result = breeze_casting.cast_all(characters_path, book_name, characters, todo, progress_callback,
                                         cancel_event=cancel_event, reasoning_effort=reasoning_effort,
                                         model=model, workers=workers)
        progress_callback({
            "phase": "enrich_complete",
            "message": f"Breeze casting: {result['cast']} cast, {len(characters) - len(todo)} already cast, "
                       f"{len(result['failed'])} failed",
            "enriched": result["cast"], "already": len(characters) - len(todo), "failed": result["failed"],
        })
        return {"enriched": result["cast"], "already": len(characters) - len(todo), "failed": result["failed"]}

    def needs(c):
        return not skip_existing or not has_qwen_fields(c) or enriched_age_is_stale(c)

    todo = [(i, c) for i, c in enumerate(characters) if needs(c)]
    already = [c for c in characters if not needs(c)]

    workers = workers or llm.parallel_slots(model)
    progress_callback({
        "message": f"{len(already)} already enriched, {len(todo)} to process, {workers} parallel worker(s)"
                   f"{f' on {model}' if model else ''}...",
        "current": 0, "total": len(todo),
    })

    def process(index, character):
        result = enrich_character(character, progress_callback=progress_callback,
                                  reasoning_effort=reasoning_effort, model=model)
        return index, character, result

    enriched = 0
    completed = 0
    failed = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_meta = {}
        for orig_index, c in todo:
            if cancel_event is not None and cancel_event.is_set():
                progress_callback({"message": "Enrichment cancelled -- not submitting further characters."})
                break
            future_to_meta[executor.submit(process, orig_index, c)] = c["name"]
        for future in as_completed(future_to_meta):
            # Checked here as well as in the submission loop above. Submission
            # queues every character in milliseconds, so a Cancel pressed at
            # any realistic moment lands after that loop has finished and was
            # previously never seen -- the same defect fixed in Phase B2.
            if cancel_event is not None and cancel_event.is_set():
                dropped = sum(1 for f in future_to_meta if f.cancel())
                progress_callback({"message": f"Enrichment cancelled -- dropped {dropped} queued "
                                              f"character(s); {completed} already enriched are kept."})
                break
            completed += 1
            name = future_to_meta[future]
            try:
                orig_index, character, result = future.result()
            except Exception as e:
                progress_callback({
                    "message": f"[{completed}/{len(todo)}] {name}: failed ({e!r})",
                    "current": completed, "total": len(todo),
                })
                failed.append(name)
                continue
            if result is None:
                progress_callback({
                    "message": f"[{completed}/{len(todo)}] {name}: failed (every retry returned an invalid response)",
                    "current": completed, "total": len(todo),
                })
                failed.append(name)
                continue
            fields = {k: v for k, v in result.items() if k != "breeze_design"}
            # What these fields were resolved from: a re-extraction that
            # changes it makes them stale (enriched_age_is_stale).
            fields["enriched_from"] = {"age": character.get("age"), "sex": character.get("sex")}
            summary = (f"human={result['is_human']}, age={result['age_bucket']}/{result['age_number']}, "
                       f"pitch={result['pitch']} ({result['pitch_source']}), "
                       f"characteristics={result['characteristics']}"
                       + (f", vocal_trait={result['vocal_trait']!r}" if result.get("vocal_trait") else ""))
            character.update(fields)  # direct reference from process()'s own parameter -- no name re-lookup, immune to duplicate-name mixups
            characters_store.patch_character(characters_path, orig_index, name, fields, progress_callback)
            enriched += 1
            progress_callback({
                "message": f"[{completed}/{len(todo)}] {name}: {summary}",
                "current": completed, "total": len(todo),
            })

    progress_callback({
        "phase": "enrich_complete",
        "message": f"Enriched: {enriched}, already had fields: {len(already)}, failed: {len(failed)}",
        "enriched": enriched, "already": len(already), "failed": failed,
    })
    return {"enriched": enriched, "already": len(already), "failed": failed}

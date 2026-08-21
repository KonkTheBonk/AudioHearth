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

import characters_store
import llm
import resource_monitor
import voice_instruct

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
MAX_WORKERS = llm.DEFAULT_MODEL_PARALLEL_SLOTS

REQUIRED_FIELDS = ("is_human", "age_bucket", "age_number", "pitch", "pitch_source", "characteristics", "vocal_trait")


def _print_event(event: dict) -> None:
    print(event.get("message", ""))


def _validate(response: str) -> dict:
    """chat_with_retry's parse_fn: parses the raw response AND validates it,
    same contract as llm.parse_json_object -- reject anything malformed so a
    real retry triggers instead of caching garbage.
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
    return result


def enrich_character(character: dict, progress_callback=None, reasoning_effort: str = "low", model: str = None) -> dict:
    """One LLM call, resolving is_human/age_bucket/age_number/pitch/
    characteristics/vocal_trait for a single character. Returns None if
    every retry failed."""
    aliases = ", ".join(character.get("aliases") or []) or "(none)"
    prompt = (
        ENRICH_PROMPT_TEMPLATE
        .replace("{name}", character.get("name", "unknown"))
        .replace("{aliases}", aliases)
        .replace("{sex}", character.get("sex", "unknown"))
        .replace("{age}", str(character.get("age", "unknown")))
        .replace("{voice_description}", character.get("voice_description", "unknown"))
        .replace("{character_arc}", character.get("character_arc", "unknown"))
    )
    return llm.chat_with_retry(
        prompt, ENRICH_MAX_TOKENS, ENRICH_MAX_RETRIES, "enrich", _validate,
        reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )


def enrich_cast(
    vault_path: Path, book_name: str, progress_callback=_print_event,
    skip_existing: bool = True, cancel_event=None, reasoning_effort: str = "low",
    model: str = None, workers: int = None,
) -> dict:
    """Resolve voice-design fields for every character in <book>/characters.json
    that doesn't already have them (or every character, if skip_existing is
    False). Persists each character's result as it completes (not once at
    the end) via characters_store.patch_character -- both for incremental
    durability (a crash or Force-stop partway through a 74-character run no
    longer loses everything already done) and to avoid clobbering a
    concurrent PATCH/merge with a stale full-cast snapshot, the same
    stale-write hazard voice_generation.py's batch generation had.

    `progress_callback` -- structured event dict, see character_modeling.py's
    run_phase_a docstring for the full convention this matches.
    `cancel_event`, when set, stops submitting further characters at the
    next opportunity -- already-in-flight ones still finish.

    Returns {"enriched": N, "already": N, "failed": [names]}.
    """
    resource_monitor.ensure_tts_not_loaded()
    characters_path = vault_path / book_name / "characters.json"
    characters = json.loads(characters_path.read_text(encoding="utf-8"))

    if skip_existing:
        todo = [(i, c) for i, c in enumerate(characters) if not all(f in c for f in REQUIRED_FIELDS)]
        already = [c for c in characters if all(f in c for f in REQUIRED_FIELDS)]
    else:
        todo = list(enumerate(characters))
        already = []

    workers = workers or MAX_WORKERS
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
            character.update(result)  # direct reference from process()'s own parameter -- no name re-lookup, immune to duplicate-name mixups
            characters_store.patch_character(characters_path, orig_index, name, result, progress_callback)
            enriched += 1
            trait_note = f", vocal_trait={result['vocal_trait']!r}" if result.get("vocal_trait") else ""
            progress_callback({
                "message": f"[{completed}/{len(todo)}] {name}: human={result['is_human']}, "
                           f"age={result['age_bucket']}/{result['age_number']}, pitch={result['pitch']} "
                           f"({result['pitch_source']}), characteristics={result['characteristics']}{trait_note}",
                "current": completed, "total": len(todo),
            })

    progress_callback({
        "phase": "enrich_complete",
        "message": f"Enriched: {enriched}, already had fields: {len(already)}, failed: {len(failed)}",
        "enriched": enriched, "already": len(already), "failed": failed,
    })

    return {"enriched": enriched, "already": len(already), "failed": failed}

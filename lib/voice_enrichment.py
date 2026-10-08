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
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import characters_store
import llm
import resource_monitor
import validation
import voice_instruct
import vault

ENRICH_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_enrich_voice_profile")
# For a character enriched before Breeze existed: drafts its Breeze design from
# the Qwen fields it already has and asks the model only to verify and refine
# it (plus record an accent). Never re-resolves the Qwen fields -- those made a
# voice that is already generated, and moving them would put the two backends'
# descriptions of one character out of step.
EXTEND_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_extend_voice_design")
# Breeze only: gives a character who would sound like others in the cast an
# accent and/or texture the text does not state. See differentiate_cast.
DIFFERENTIATE_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_differentiate_voice_design")
TEXTURE_MAX_WORDS = 15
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


def has_breeze_design(character: dict) -> bool:
    return not validation.breeze_design((character.get("breeze") or {}).get("design"))


def _with_breeze_design(character: dict, design: str) -> dict:
    """The character's `breeze` dict with a new design, everything else in it
    (a seed, once Breeze voices are generated) kept -- except an `invented`
    identity built on a DIFFERENT design: it rewrote that one, so it is stale
    and differentiate_cast decides again."""
    breeze = {**(character.get("breeze") or {}), "design": design.strip()}
    if breeze.get("invented") and (character.get("breeze") or {}).get("design") != breeze["design"]:
        del breeze["invented"]
    return breeze


def breeze_design_for(character: dict) -> str:
    """The description a character's Breeze voice is designed from: the
    differentiated one when differentiate_cast gave it one, else the
    evidence-only design."""
    breeze = character.get("breeze") or {}
    return ((breeze.get("invented") or {}).get("design") or breeze.get("design") or "").strip()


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
    # "He occasionally stammers when moved" is no trait a voice can have on
    # every line -- see validation.situational.
    if vocal_trait and validation.situational(vocal_trait):
        return None
    if validation.breeze_design(result.get("breeze_design")):
        return None
    # Why the voice's age differs from the profile's (null when it does not).
    # Optional for an answer without it; the prompt asks for it.
    override = result.get("age_override")
    if override is not None and not (isinstance(override, str) and override.strip()):
        return None
    result["age_override"] = override.strip() if override else None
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
        .replace("{accent}", character.get("accent") or "null")
        .replace("{character_arc}", character.get("character_arc", "unknown"))
    )
    return llm.chat_with_retry(
        prompt, ENRICH_MAX_TOKENS, ENRICH_MAX_RETRIES, "enrich", _validate,
        reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )


def draft_breeze_design(character: dict) -> str:
    """The Breeze design a character's Qwen fields already imply, assembled
    mechanically -- the starting point the extend pass refines. Same builder
    the Qwen voice was designed from, so the two start from one description."""
    try:
        text = voice_instruct.build_voice_design_instruct(
            character.get("sex", "unknown"), character["age_bucket"], character["age_number"],
            character["pitch"], character["characteristics"], character.get("is_human", True),
            character.get("vocal_trait"),
        )
    except (KeyError, ValueError):
        # Fields the Qwen builder refuses (a hand-edited bucket, a word from
        # the wrong vocabulary) -- the draft is only a starting point, and the
        # prompt also carries every field and the voice_description.
        text = character.get("voice_description") or "A neutral speaking voice."
    accent = character.get("accent")
    return f"{text} Speaks with {accent}." if accent else text


def _validate_extend(response: str):
    result = llm.parse_json_object(response)
    if result is None or "breeze_design" not in result:
        return None
    if validation.breeze_design(result["breeze_design"]):
        return None
    try:
        result["accent"] = validation.normalize_accent(result.get("accent"))
    except ValueError:
        return None
    return result


def extend_character(character: dict, progress_callback=None, reasoning_effort: str = "low",
                     model: str = None) -> dict:
    """The Breeze half for a character that already has its Qwen fields:
    {"accent", "breeze_design"}, or None if every retry failed."""
    fields = {
        "{name}": character.get("name", "unknown"),
        "{aliases}": ", ".join(character.get("aliases") or []) or "(none)",
        "{sex}": character.get("sex", "unknown"),
        "{age}": str(character.get("age", "unknown")),
        "{voice_description}": character.get("voice_description", "unknown"),
        "{character_arc}": character.get("character_arc", "unknown"),
        "{accent}": character.get("accent") or "null",
        "{is_human}": str(character.get("is_human", True)).lower(),
        "{age_number}": str(character.get("age_number")),
        "{age_bucket}": str(character.get("age_bucket")),
        "{pitch}": str(character.get("pitch")),
        "{characteristics}": ", ".join(character.get("characteristics") or []),
        "{vocal_trait}": character.get("vocal_trait") or "null",
        "{draft}": draft_breeze_design(character),
    }
    prompt = EXTEND_PROMPT_TEMPLATE
    for key, value in fields.items():
        prompt = prompt.replace(key, value)
    return llm.chat_with_retry(
        prompt, ENRICH_MAX_TOKENS, ENRICH_MAX_RETRIES, "extend_voice_design", _validate_extend,
        reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )


# -- Differentiation (Breeze only) -----------------------------------------------
#
# The evidence-only rule (no accent, no vocal_trait without textual support)
# leaves a large cast with many designs that read alike -- "a man in his
# forties with a low, resonant voice", a dozen times. Breeze can render
# accents and textures Qwen cannot, so for Breeze ONLY a character who would
# sound like others gets identity the text does not state.
#
# "Only where needed": characters are grouped by how their fields say they
# sound -- human or not, sex, age bucket, pitch band. A group is crowded when
# two or more of its members have no accent from the text (an accented member
# is already distinct). The most prominent unaccented member (most chapters)
# keeps its design; every other one gets one LLM call that sees the voices
# already cast in the group and returns an accent and/or texture plus the
# rewritten design. Calls within a group run in order, so each sees the ones
# before it; groups run in parallel.
#
# Stored apart from the evidence: `breeze.invented = {accent, texture, design,
# among}`. The top-level `accent` stays what the text says, `breeze.design`
# stays evidence-only, and Qwen never sees any of it -- its voices are designed
# from the Qwen fields and are unchanged. Supporting cast (voice_mode
# "archetype") is left out: it is voiced by the shared archetypes.

_PITCH_BAND = {"high": "high", "slightly_high": "high", "medium": "medium",
               "slightly_low": "low", "low": "low"}
NARRATOR = "Narrator"


def _sound_key(character: dict) -> tuple:
    sex = (character.get("sex") or "").strip().lower()
    return (character.get("is_human", True) is not False,
            sex if sex in ("male", "female") else "unknown",
            character.get("age_bucket"),
            _PITCH_BAND.get(character.get("pitch"), character.get("pitch")))


def _differentiable(character: dict) -> bool:
    return (character.get("name") != NARRATOR
            and character.get("voice_mode") != "archetype"
            and has_qwen_fields(character) and has_breeze_design(character))


def differentiation_plan(characters: list) -> list:
    """[(group, todo)] for every crowded group: `group` is the members' indices,
    most prominent first; `todo` the ones still to differentiate, in that
    order. A member that already has `invented` is kept as it is."""
    groups = {}
    for i, c in enumerate(characters):
        if _differentiable(c):
            groups.setdefault(_sound_key(c), []).append(i)
    plan = []
    for members in groups.values():
        members.sort(key=lambda i: (-len(characters[i].get("chapters_present") or []),
                                    characters[i].get("name") or ""))
        plain = [i for i in members if not characters[i].get("accent")]
        if len(plain) < 2:
            continue
        todo = [i for i in plain[1:] if not (characters[i].get("breeze") or {}).get("invented")]
        if todo:
            plan.append((members, todo))
    return plan


# Words that grade or flavour an accent without changing which one it is:
# "soft, polished Received Pronunciation" and "clear, formal RP" are one accent.
_ACCENT_GRADES = {"a", "an", "and", "accent", "soft", "faint", "slight", "slightly", "mild", "mildly", "light",
                  "crisp", "clear", "polished", "formal", "robust", "gentle", "thick", "broad", "strong", "warm",
                  "cultured", "poised", "stately", "refined", "subtle", "hint", "of", "with", "lilting", "dry"}


def accent_core(accent) -> str:
    """An accent with its grading words removed, for telling whether two
    phrasings name the same accent. Catches rewordings of one name ("soft RP",
    "crisp Received Pronunciation"); true synonyms are the prompt's job."""
    words = re.findall(r"[a-z]+", (accent or "").lower())
    core = " ".join(w for w in words if w not in _ACCENT_GRADES)
    return {"rp": "received pronunciation"}.get(core, core)


def _accent_of(character: dict):
    return character.get("accent") or ((character.get("breeze") or {}).get("invented") or {}).get("accent")


def _validate_differentiate(response: str, others: list = ()):
    """Parse and check one answer. `others`: the group's voices it was shown.
    Seen live: three of one group's four answers were variants of Received
    Pronunciation -- the prompt says not to, so a repeat is a retry unless the
    answer names the one person it shares an origin with."""
    result = llm.parse_json_object(response)
    if result is None:
        return None
    try:
        accent = validation.normalize_accent(result.get("accent"))
    except ValueError:
        return None
    texture = result.get("texture")
    if texture is not None:
        if not isinstance(texture, str):
            return None
        texture = " ".join(texture.split()) or None
        if texture and len(texture.split()) > TEXTURE_MAX_WORDS:
            return None
    if not accent and not texture:
        return None
    if validation.breeze_design(result.get("design")):
        return None
    kin = result.get("same_origin_as")
    kin = kin.strip() if isinstance(kin, str) and kin.strip() else None
    by_name = {o.get("name"): o for o in others}
    if kin is not None and kin not in by_name:
        kin = None                        # a name it was never shown counts as none
    if kin is not None and not _accent_of(by_name[kin]) and accent:
        return None                       # a relative of an unaccented voice gets none
    if accent:
        mine = accent_core(accent)
        for other in others:
            if other.get("name") != kin and mine and accent_core(_accent_of(other)) == mine:
                return None
    return {"accent": accent, "texture": texture, "same_origin_as": kin,
            "design": " ".join(result["design"].split())}


def differentiate_character(character: dict, others: list, book_name: str, attested: list,
                            invented: dict = None, progress_callback=None, reasoning_effort: str = "low",
                            model: str = None):
    """One call: {"accent", "texture", "design"} setting `character` apart
    from `others` (characters), or None if every retry failed. `invented`:
    {accent: [names]} already invented anywhere in the cast -- without it each
    group reached for the same accent (3 of 4 were Received Pronunciation in a
    trial on a real cast)."""
    def describe(other):
        own = _accent_of(other)
        return f"- {other.get('name')}: {breeze_design_for(other)}" + (f" (accent: {own})" if own else "")

    fields = {
        "{book}": book_name,
        "{name}": character.get("name", "unknown"),
        "{aliases}": ", ".join(character.get("aliases") or []) or "(none)",
        "{sex}": character.get("sex", "unknown"),
        "{age_number}": str(character.get("age_number")),
        "{age_bucket}": str(character.get("age_bucket")),
        "{pitch}": str(character.get("pitch")),
        "{voice_description}": character.get("voice_description", "unknown"),
        "{character_arc}": character.get("character_arc", "unknown"),
        "{design}": (character.get("breeze") or {}).get("design", ""),
        "{others}": "\n".join(describe(o) for o in others),
        "{attested}": ", ".join(attested) or "(none)",
        "{invented}": "\n".join(f"- {accent}: {', '.join(names)}"
                                for accent, names in sorted((invented or {}).items())) or "(none yet)",
    }
    prompt = DIFFERENTIATE_PROMPT_TEMPLATE
    for key, value in fields.items():
        prompt = prompt.replace(key, value)
    return llm.chat_with_retry(
        prompt, ENRICH_MAX_TOKENS, ENRICH_MAX_RETRIES, "differentiate_voice",
        lambda response: _validate_differentiate(response, others),
        reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )


def differentiate_cast(characters_path: Path, book_name: str, characters: list, progress_callback=_print_event,
                       cancel_event=None, reasoning_effort: str = "low", model: str = None,
                       workers: int = None) -> dict:
    """Run differentiation_plan over `characters` (the in-memory cast, kept in
    step with what is written). Returns {"differentiated": N, "failed": [names]}."""
    plan = differentiation_plan(characters)
    total = sum(len(todo) for _, todo in plan)
    if not total:
        progress_callback({"message": "Breeze differentiation: no similar-sounding characters left to set apart."})
        return {"differentiated": 0, "failed": []}
    attested = sorted({c["accent"] for c in characters if c.get("accent")})
    # Shared across the groups (which run in parallel), so a later call knows
    # what earlier ones chose; includes what a previous run invented.
    invented = {}
    for c in characters:
        accent = ((c.get("breeze") or {}).get("invented") or {}).get("accent")
        if accent:
            invented.setdefault(accent, []).append(c["name"])
    workers = workers or llm.parallel_slots(model)
    progress_callback({"message": f"Breeze differentiation: {total} character(s) in {len(plan)} group(s) of "
                                  f"similar-sounding voices get an invented accent/texture...",
                       "current": 0, "total": total})
    lock = threading.Lock()
    counts = {"done": 0, "differentiated": 0}
    failed = []

    def run_group(members, todo):
        for index in todo:
            if cancel_event is not None and cancel_event.is_set():
                return
            character = characters[index]
            pending = set(todo[todo.index(index):])
            others = [characters[i] for i in members if i != index and i not in pending]
            with lock:
                so_far = {accent: list(names) for accent, names in invented.items()}
            try:
                result = differentiate_character(character, others, book_name, attested, so_far,
                                                 progress_callback=progress_callback,
                                                 reasoning_effort=reasoning_effort, model=model)
            except Exception as e:                 # one character must not lose the group
                result, error = None, repr(e)
            else:
                error = "every retry returned an invalid response"
            with lock:
                counts["done"] += 1
                if result is None:
                    failed.append(character["name"])
                    progress_callback({"message": f"[{counts['done']}/{total}] {character['name']}: "
                                                  f"differentiation failed ({error})",
                                       "current": counts["done"], "total": total})
                    continue
                breeze = {**(character.get("breeze") or {}),
                          "invented": {**result, "among": [o["name"] for o in others]}}
                if characters_store.patch_character(characters_path, index, character["name"],
                                                    {"breeze": breeze}, progress_callback):
                    character["breeze"] = breeze
                    counts["differentiated"] += 1
                    if result["accent"]:
                        invented.setdefault(result["accent"], []).append(character["name"])
                added = "; ".join(x for x in (result["accent"], result["texture"]) if x)
                progress_callback({"message": f"[{counts['done']}/{total}] {character['name']}: {added}",
                                   "current": counts["done"], "total": total})

    with ThreadPoolExecutor(max_workers=workers) as executor:
        for future in as_completed([executor.submit(run_group, m, t) for m, t in plan]):
            future.result()
    progress_callback({"message": f"Breeze differentiation: {counts['differentiated']} set apart"
                                  + (f", {len(failed)} failed" if failed else "") + "."})
    return {"differentiated": counts["differentiated"], "failed": failed}


def enrich_cast(
    vault_path: Path, book_name: str, progress_callback=_print_event,
    skip_existing: bool = True, cancel_event=None, reasoning_effort: str = "low",
    model: str = None, workers: int = None, extend_only: bool = False,
) -> dict:
    """Resolve voice-design fields for every character in <book>/characters.json
    that doesn't already have them (or every character, if skip_existing is
    False).

    Both backends' fields come out of one run. A character with neither gets
    the full enrichment call, which returns the Qwen fields and the Breeze
    design together. A character enriched before Breeze existed -- Qwen fields
    present, no Breeze design -- gets the cheaper extend call instead
    (extend_character), which leaves its Qwen fields exactly as they are.
    `extend_only` runs just those: the "Extend to Breeze" action. Persists each character's result as it completes (not once at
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
    characters_path = vault.book_dir(vault_path, book_name) / "characters.json"
    characters = json.loads(characters_path.read_text(encoding="utf-8"))

    def needs(c):
        """"full", "extend" or None."""
        if not skip_existing:
            return "full"
        if not has_qwen_fields(c):
            return None if extend_only else "full"
        return None if has_breeze_design(c) else "extend"

    todo = [(i, c, needs(c)) for i, c in enumerate(characters) if needs(c)]
    already = [c for c in characters if not needs(c)]

    workers = workers or llm.parallel_slots(model)
    progress_callback({
        "message": f"{len(already)} already enriched, {len(todo)} to process, {workers} parallel worker(s)"
                   f"{f' on {model}' if model else ''}...",
        "current": 0, "total": len(todo),
    })

    def process(index, character, kind):
        call = enrich_character if kind == "full" else extend_character
        result = call(character, progress_callback=progress_callback,
                      reasoning_effort=reasoning_effort, model=model)
        return index, character, kind, result

    enriched = 0
    completed = 0
    failed = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_meta = {}
        for orig_index, c, kind in todo:
            if cancel_event is not None and cancel_event.is_set():
                progress_callback({"message": "Enrichment cancelled -- not submitting further characters."})
                break
            future_to_meta[executor.submit(process, orig_index, c, kind)] = c["name"]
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
                orig_index, character, kind, result = future.result()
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
            if kind == "full":
                fields = {k: v for k, v in result.items() if k != "breeze_design"}
                summary = (f"human={result['is_human']}, age={result['age_bucket']}/{result['age_number']}, "
                           f"pitch={result['pitch']} ({result['pitch_source']}), "
                           f"characteristics={result['characteristics']}"
                           + (f", vocal_trait={result['vocal_trait']!r}" if result.get("vocal_trait") else ""))
            else:
                fields = {}
                if result["accent"] and not character.get("accent"):
                    fields["accent"] = result["accent"]
                summary = "extended to Breeze" + (f", accent={result['accent']!r}" if result["accent"] else "")
            fields["breeze"] = _with_breeze_design(character, result["breeze_design"])
            character.update(fields)  # direct reference from process()'s own parameter -- no name re-lookup, immune to duplicate-name mixups
            characters_store.patch_character(characters_path, orig_index, name, fields, progress_callback)
            enriched += 1
            progress_callback({
                "message": f"[{completed}/{len(todo)}] {name}: {summary}; breeze: {fields['breeze']['design']!r}",
                "current": completed, "total": len(todo),
            })

    # After the whole cast is resolved, never per character: whether a voice
    # needs setting apart depends on everyone else's fields.
    differentiated = {"differentiated": 0, "failed": []}
    if not (cancel_event is not None and cancel_event.is_set()):
        differentiated = differentiate_cast(characters_path, book_name, characters, progress_callback,
                                            cancel_event=cancel_event, reasoning_effort=reasoning_effort,
                                            model=model, workers=workers)

    progress_callback({
        "phase": "enrich_complete",
        "message": f"Enriched: {enriched}, already had fields: {len(already)}, failed: {len(failed)}"
                   + (f"; Breeze voices set apart: {differentiated['differentiated']}"
                      if differentiated["differentiated"] else ""),
        "enriched": enriched, "already": len(already), "failed": failed,
        "differentiated": differentiated["differentiated"],
    })

    return {"enriched": enriched, "already": len(already), "failed": failed,
            "differentiated": differentiated["differentiated"],
            "differentiation_failed": differentiated["failed"]}

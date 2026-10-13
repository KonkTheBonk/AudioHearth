"""Breeze casting: a Breeze voice designed for Breeze, not derived from Qwen (2026-10-09).

Breeze designs used to come out of the Qwen enrichment call -- "must agree with
the fields you resolved above", Qwen's seven timbre words, no manner, no role:
"A man in his early twenties with a medium-pitched, mellow voice." Breeze's own
voice-design benchmark (HF BreezeBlue/TTS-Voice-Design-Benchmark, scored on
"role fit") uses ~21-word fragments that lead with identity and end with who
the person is: "Mature male, 50s-60s, Japanese-accented English. Dignified,
measured, stoic tone. Clear texture with slight age rasp. Deliberate pacing."
Decided with the user (local/Breeze_Casting_Plan.md): Breeze gets its own
casting call, the design may carry a RESTING manner and a role (never an
emotional state -- the anchor clip bakes in what it is given), and
differentiation happens in the same call, which sees the voices already cast
in the character's sex/age group.

One call per character returns a profile (sex, age, accent, timbre, pitch,
pace, energy, manner, role) and the design text the model writes from it; code
checks the text against the profile. Stored as `breeze.profile`, `breeze.design`
and `breeze.design_version` (seed kept).

Versions: a design made here is CAST_VERSION, and CURRENT_VERSION says what
counts as up to date. The A/B test on a fresh book (2026-10-09: 7 of 11 voices
preferred by ear, 3 the old ones) decided the switch, so every older design is
redesigned (Enrich) and every voice made from one regenerated (Step 3);
narration refuses a mixed cast -- the user's call. A voice records the design
version it was made from in its meta.json (`design_version`, none = 1).
"""
import re
import threading
from pathlib import Path

import characters_store
import llm
import validation
import voice_instruct

CAST_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_cast_breeze_voice")
CAST_MAX_TOKENS = 8000
CAST_MAX_RETRIES = 3

CAST_VERSION = 2          # what cast_character produces
CURRENT_VERSION = 2       # what counts as up to date
DESIGN_MAX_WORDS = 45     # the prompt asks for 40
DESIGN_MIN_WORDS = 8
OTHERS_SHOWN = 12         # voices of the group shown to one call
NARRATOR = "Narrator"

PITCHES = ("very low", "low", "mid", "high", "very high")

# Emotional states and moments: true of a scene, not of a voice. A clip
# designed "sobbing" sobs on every line cloned from it.
_STATES = re.compile(
    r"\b(sob\w*|cry\w*|cries|tearful|weep\w*|angr\w*|furious|enraged|rag(?:e|ing)|panick\w*|terrified|"
    r"frightened|scared|hysteric\w*|desperate|griev\w*|shak(?:y|ing|en)|trembl\w*|scream\w*|shout\w*|yell\w*|"
    r"whisper\w*|exhausted|drunk\w*|breathless|out of breath|in tears|on the verge)\b", re.I)
# A tremor that age gives a voice: its resting sound for a senior, a moment for anyone else.
# Publius ("Male, eighties. A shaky, raspy voice") failed every retry on it (2026-10-14).
_AGED_TEXTURE = re.compile(r"\b(shak(?:y|ing)|trembl\w*|tremulous|quaver\w*)\b", re.I)
_FEMALE = re.compile(r"\b(female|woman|women|feminine|girl|lady|she|her|matron|grandmother|mother)\b", re.I)
_MALE = re.compile(r"\b(male|man|men|masculine|boy|gentleman|he|his|him|grandfather|father)\b", re.I)
# Music words: Breeze sings the line (user, 2026-10-09: every design with "song-like" was sung).
_MUSIC = re.compile(r"\b(song\w*|sings?|singing|sung|sing-song|singsong|chant\w*|hum|hums|humming|croon\w*|"
                    r"melod\w*|lyrical|musical\w*|aria|serenad\w*|lullab\w*)\b", re.I)
# Field names copied into the text (seen: "Female, young_adult.").
_FIELD_WORDS = re.compile(r"\b(young_adult|middle_aged|age_bucket|is_human)\b|_", re.I)
# "No accent" said in words -- seen: "Male, early 20s, plain English."
_NO_ACCENT_SAID = re.compile(r"\b(plain|standard|neutral|unaccented|general) (english|american|british)\b|\bunaccented\b", re.I)
# Name tokens that are ordinary words in a design ("Old", "Lady", "Captain").
_NAME_STOP = {"the", "old", "young", "lady", "lord", "sir", "master", "mister", "captain", "king", "queen",
              "prince", "princess", "father", "mother", "brother", "sister", "doctor", "elder", "great", "little"}


def design_version(character: dict) -> int:
    """The version of a character's Breeze design: 1 for one made before
    versions existed (from the Qwen enrichment), 0 for none."""
    breeze = character.get("breeze") or {}
    if validation.breeze_design(breeze.get("design")):
        return 0
    return int(breeze.get("design_version") or 1)


def is_outdated(character: dict) -> bool:
    """A Breeze design older than CURRENT_VERSION: it must be redesigned."""
    version = design_version(character)
    return 0 < version < CURRENT_VERSION


def needs_cast(character: dict) -> bool:
    """What Enrich casts in a Breeze project: no design, an outdated one, or
    one cast from an age or sex the identity no longer has (a re-extraction
    re-decides them and keeps the casting)."""
    if design_version(character) < CURRENT_VERSION:
        return True
    basis = ((character.get("breeze") or {}).get("profile") or {}).get("cast_from")
    return basis is not None and (basis.get("age") != character.get("age") or basis.get("sex") != character.get("sex"))


def voice_outdated(metadata: dict) -> bool:
    """A Breeze voice made from a design older than CURRENT_VERSION."""
    if not metadata or metadata.get("backend") != "breeze":
        return False
    return int(metadata.get("design_version") or 1) < CURRENT_VERSION


def age_fields(character: dict) -> tuple:
    """(age_bucket, age_number, is_human) as the Breeze casting resolved them,
    else the enrichment's top-level fields. What a Breeze project routes
    archetypes and checks pitch by -- its cast may have no Qwen fields."""
    profile = (character.get("breeze") or {}).get("profile") or {}
    if profile.get("age_bucket"):
        return profile["age_bucket"], profile.get("age_number"), profile.get("is_human", True)
    return character.get("age_bucket"), character.get("age_number"), character.get("is_human", True)


def _name_tokens(character: dict) -> set:
    """The words of a character's personal name, which a design must not
    contain. None for a name built like a title ("The Intern of The System",
    "Guardian of the Gate"): its words say what they are, not who."""
    name = character.get("name") or ""
    if re.search(r"\s(of|of the)\s", name, re.I):
        return set()
    # Nor a word the design must say anyway: "Female Voice", an unnamed speaker,
    # failed every retry because its design has to say "Female" (2026-10-14).
    return {t for t in re.findall(r"[A-Z][\w'’-]{2,}", name)
            if t.lower() not in _NAME_STOP and t.lower() != "voice" and not _FEMALE.fullmatch(t) and not _MALE.fullmatch(t)}


def _validate(response: str, character: dict, others: list, stated_bucket: str = None):
    """Parse and check one answer. None (unparseable) or llm.Rejected (a
    reason the log shows) makes chat_with_retry try again."""
    def reject(reason):
        raise llm.Rejected(f"{reason} -- design: {design!r}" if isinstance(design, str) else reason)

    r = llm.parse_json_object(response)
    if not isinstance(r, dict):
        return None
    design = r.get("design")
    if not isinstance(design, str) or validation.breeze_design(design):
        reject("no usable design text")
    design = " ".join(design.split())
    if not DESIGN_MIN_WORDS <= len(design.split()) <= DESIGN_MAX_WORDS:
        reject(f"{len(design.split())} words (expected {DESIGN_MIN_WORDS}-{DESIGN_MAX_WORDS})")
    if _FIELD_WORDS.search(design):
        reject("a field name in the text (\"young_adult\")")
    if _MUSIC.search(design):
        reject(f"a music word ({_MUSIC.search(design).group(0)!r}): Breeze would sing the line")
    if not isinstance(r.get("is_human"), bool) or r.get("sex") not in ("male", "female", "unknown"):
        reject("is_human/sex missing or malformed")
    if r.get("age_bucket") not in voice_instruct.AGE_BUCKETS or not isinstance(r.get("age_number"), int):
        reject("age_bucket/age_number missing or malformed")
    if r.get("pitch") not in PITCHES:
        reject(f"pitch {r.get('pitch')!r} is not one of {PITCHES}")
    override = r.get("age_override")
    if override is not None and not (isinstance(override, str) and override.strip()):
        reject("age_override is not a sentence")
    override = override.strip() if override else None
    if stated_bucket and r["age_bucket"] != stated_bucket and not override:
        reject(f"age {r['age_bucket']} although the identity states {stated_bucket}, with no reason")
    said = voice_instruct.age_bucket_of(design)
    if said and said != r["age_bucket"]:
        reject(f"the text says {said}, the profile {r['age_bucket']}")
    # The text must say the profile's sex, and the identity's when it has one.
    sex = (character.get("sex") or "").strip().lower()
    if sex in ("male", "female") and r["sex"] != sex:
        reject(f"sex {r['sex']} although the identity is {sex}")
    if (r["sex"] == "male" and _FEMALE.search(design)) or (r["sex"] == "female" and _MALE.search(design)):
        reject("the text says the other sex")
    if (r["sex"] == "male" and not _MALE.search(design)) or (r["sex"] == "female" and not _FEMALE.search(design)):
        reject("the text does not say the sex")      # Breeze guesses, often wrong (seen: "Non-human." for a man)
    timbre, manner = r.get("timbre"), r.get("manner")
    for words, most in ((timbre, 4), (manner, 3)):
        if not isinstance(words, list) or not 1 <= len(words) <= most \
                or not all(isinstance(w, str) and w.strip() and len(w.split()) <= 4 for w in words):
            reject("timbre/manner missing or malformed")
    aged = r["age_bucket"] == "senior"
    state = next((m for text in (design, *manner) for m in _STATES.finditer(text)
                  if not (aged and _AGED_TEXTURE.fullmatch(m.group(0)))), None)
    if state:
        reject(f"an emotional state or moment ({state.group(0)!r}), not a resting voice")
    if validation.situational(" ".join(manner)):
        reject("a conditional manner")
    role = r.get("role")
    if not isinstance(role, str) or not role.strip() or len(role.split()) > 10:
        reject("role missing or longer than 10 words")
    for name in _name_tokens(character):
        # A name that is an ordinary noun ("Scout") is fine where the role
        # phrase uses it as one, in lower case.
        if re.search(rf"\b{re.escape(name.lower())}\b", role):
            continue
        if re.search(rf"\b{re.escape(name)}\b", design) or re.search(rf"\b{re.escape(name)}\b", role):
            reject(f"names the character ({name!r})")
    for key in ("pace", "energy"):                    # null when it does not define the voice
        if r.get(key) is not None and not (isinstance(r[key], str) and r[key].strip()):
            reject(f"{key} malformed")
    try:
        accent = validation.normalize_accent(r.get("accent"))
    except ValueError:
        reject("accent malformed")
    invented = r.get("accent_invented") is True
    from_text = validation.normalize_accent(character.get("accent"))
    if from_text and not accent:
        reject(f"dropped the accent the text gives ({from_text!r})")
    if invented and not accent:
        reject("accent_invented with no accent")
    if not accent and (re.search(r"\baccent", design, re.I) or _NO_ACCENT_SAID.search(design)):
        reject("an accent in the text, none in the profile")
    kin = r.get("same_origin_as")
    by_name = {o.get("name"): o for o in others}
    kin = kin.strip() if isinstance(kin, str) and kin.strip() in by_name else None
    if invented and accent:
        mine = accent_core(accent)
        for other in others:
            if other.get("name") != kin and mine and accent_core(_accent_of(other)) == mine:
                reject(f"invented accent {accent!r} already belongs to {other.get('name')}")
    return {
        "is_human": r["is_human"], "sex": r["sex"], "age": str(r.get("age") or "").strip(),
        "age_bucket": r["age_bucket"], "age_number": r["age_number"], "age_override": override,
        "accent": accent, "accent_invented": bool(invented and accent), "same_origin_as": kin,
        "timbre": [" ".join(w.split()) for w in timbre], "pitch": r["pitch"],
        "pace": " ".join(r["pace"].split()) if r.get("pace") else None,
        "energy": " ".join(r["energy"].split()) if r.get("energy") else None,
        "manner": [" ".join(w.split()) for w in manner], "role": " ".join(role.split()),
        "design": design,
    }


# Words that grade or flavour an accent without changing which one it is:
# "soft, polished Received Pronunciation" and "clear, formal RP" are one accent.
_ACCENT_GRADES = {"a", "an", "and", "accent", "soft", "faint", "slight", "slightly", "mild", "mildly", "light",
                  "crisp", "clear", "polished", "formal", "robust", "gentle", "thick", "broad", "strong", "warm",
                  "cultured", "poised", "stately", "refined", "subtle", "hint", "of", "with", "lilting", "dry"}


def accent_core(accent) -> str:
    """An accent with its grading words removed, for telling whether two
    phrasings name the same accent ("soft RP", "crisp Received Pronunciation");
    true synonyms are the prompt's job. Seen before this existed: three of one
    group's four invented accents were variants of Received Pronunciation."""
    words = re.findall(r"[a-z]+", (accent or "").lower())
    core = " ".join(w for w in words if w not in _ACCENT_GRADES)
    return {"rp": "received pronunciation"}.get(core, core)


def _accent_of(character: dict):
    """A cast voice's accent: its casting's, the text's, or one invented by the
    differentiation pass that came before the casting (designs not yet redone)."""
    breeze = character.get("breeze") or {}
    return ((breeze.get("profile") or {}).get("accent") or character.get("accent")
            or (breeze.get("invented") or {}).get("accent"))


def _describe(other: dict) -> str:
    breeze = other.get("breeze") or {}
    text = breeze.get("design") if breeze.get("profile") else (
        (breeze.get("invented") or {}).get("design") or breeze.get("design"))
    return f"- {other.get('name')}: {text or '(no design yet)'}"


def cast_character(character: dict, others: list, book_name: str, attested=(), invented: dict = None,
                   progress_callback=None, reasoning_effort: str = "low", model: str = None):
    """One call: the validated answer (profile fields + "design"), or None if
    every retry failed. `others`: the voices already cast in its group."""
    age = str(character.get("age", "unknown"))
    stated = voice_instruct.age_bucket_of(age)
    fields = {
        "{book}": book_name,
        "{name}": character.get("name", "unknown"),
        "{aliases}": ", ".join(character.get("aliases") or []) or "(none)",
        "{sex}": character.get("sex", "unknown"),
        "{age}": f"{age} (age_bucket {stated})" if stated else age,
        "{accent}": validation.normalize_accent(character.get("accent")) or "none given",
        "{voice_description}": character.get("voice_description", "unknown"),
        "{character_arc}": character.get("character_arc", "unknown"),
        "{chapters}": str(len(character.get("chapters_present") or [])),
        "{others}": "\n".join(_describe(o) for o in others[:OTHERS_SHOWN]) or "(none yet)",
        "{attested}": ", ".join(attested) or "(none)",
        "{invented}": "\n".join(f"- {accent}: {', '.join(names)}"
                                for accent, names in sorted((invented or {}).items())) or "(none yet)",
    }
    prompt = CAST_PROMPT_TEMPLATE
    for key, value in fields.items():
        prompt = prompt.replace(key, value)
    return llm.chat_with_retry(
        prompt, CAST_MAX_TOKENS, CAST_MAX_RETRIES, "cast_breeze_voice",
        lambda response: _validate(response, character, others, stated),
        reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )


def breeze_fields(character: dict, answer: dict) -> dict:
    """The character's new `breeze` dict: profile, design and version from the
    answer, its seed kept. An `invented` identity from the old
    differentiation pass is dropped -- the casting call did that job."""
    profile = {k: v for k, v in answer.items() if k != "design"}
    profile["cast_from"] = {"age": character.get("age"), "sex": character.get("sex")}
    breeze = {k: v for k, v in (character.get("breeze") or {}).items() if k != "invented"}
    return {**breeze, "design": answer["design"], "profile": profile, "design_version": CAST_VERSION}


def _group_key(character: dict) -> tuple:
    sex = (character.get("sex") or "").strip().lower()
    bucket = voice_instruct.age_bucket_of(character.get("age")) or character.get("age_bucket") or "unknown"
    return (sex if sex in ("male", "female") else "unknown", bucket)


def cast_plan(characters: list, todo: set) -> list:
    """[(members, order)] per sex/age group: `members` = the group's main-cast
    indices (the voices a call may be shown), `order` = the indices in `todo`
    to cast, most prominent first, so each call sees the bigger parts already
    cast. The narrator is a group of its own."""
    groups = {}
    for i, c in enumerate(characters):
        key = ("narrator",) if c.get("name") == NARRATOR else _group_key(c)
        groups.setdefault(key, []).append(i)
    prominence = lambda i: (-len(characters[i].get("chapters_present") or []), characters[i].get("name") or "")
    plan = []
    for members in groups.values():
        members.sort(key=prominence)
        order = [i for i in members if i in todo]
        if order:
            plan.append(([i for i in members if characters[i].get("voice_mode") != "archetype"], order))
    return plan


def cast_all(characters_path: Path, book_name: str, characters: list, todo: set, progress_callback=None,
             cancel_event=None, reasoning_effort: str = "low", model: str = None, workers: int = None) -> dict:
    """Cast the characters at `todo` (indices into the in-memory cast, kept in
    step with what is written): groups in parallel, in prominence order within
    a group. Returns {"cast": N, "failed": [names]}."""
    from concurrent.futures import ThreadPoolExecutor
    progress_callback = progress_callback or (lambda e: None)
    plan = cast_plan(characters, todo)
    total = sum(len(order) for _, order in plan)
    attested = sorted({validation.normalize_accent(c.get("accent")) for c in characters
                       if validation.normalize_accent(c.get("accent"))})
    invented = {}
    lock = threading.Lock()
    counts = {"done": 0, "cast": 0}
    failed = []

    def run_group(members, order):
        for index in order:
            if cancel_event is not None and cancel_event.is_set():
                return
            character = characters[index]
            with lock:
                others = [characters[i] for i in members if i != index
                          and design_version(characters[i]) and (i not in order or order.index(i) < order.index(index))]
                so_far = {a: list(n) for a, n in invented.items()}
            try:
                answer = cast_character(character, others, book_name, attested, so_far,
                                        progress_callback=progress_callback,
                                        reasoning_effort=reasoning_effort, model=model)
                error = "every retry returned an invalid response"
            except Exception as e:                      # one character must not lose the group
                answer, error = None, repr(e)
            with lock:
                counts["done"] += 1
                if answer is None:
                    failed.append(character.get("name"))
                    progress_callback({"message": f"[{counts['done']}/{total}] {character.get('name')}: "
                                                  f"Breeze casting failed ({error})",
                                       "current": counts["done"], "total": total})
                    continue
                fields = {"breeze": breeze_fields(character, answer)}
                character.update(fields)
                if answer["accent_invented"]:
                    invented.setdefault(answer["accent"], []).append(character.get("name"))
                counts["cast"] += 1
                progress_callback({"message": f"[{counts['done']}/{total}] {character.get('name')}: {answer['design']}",
                                   "current": counts["done"], "total": total})
            characters_store.patch_character(characters_path, index, character.get("name"), fields, progress_callback)

    if plan:
        with ThreadPoolExecutor(max_workers=max(1, min(workers or llm.parallel_slots(model), len(plan)))) as pool:
            for future in [pool.submit(run_group, members, order) for members, order in plan]:
                future.result()
    return {"cast": counts["cast"], "failed": failed}

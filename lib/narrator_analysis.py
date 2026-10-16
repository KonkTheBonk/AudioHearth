"""The Narrator treated as a character (2026-10-13, the user's design).

The Narrator is the one cast member not derived from the text: a hard-coded
"neutral, calm, resonant" profile (character_modeling.default_narrator_profile),
which Breeze casting turned into a stoic anchor, and chunking's rule 7 tags its
lines "neutral" by default. Measured on one book: ~0.5 semitones less pitch
movement than the characters at every clip length; 47% of narrator directions
flat (23% for characters). A first-person book's narration is its protagonist's
inner voice, and a hand-written expressive anchor made chapter 1 "drastically
better" (the user).

OFF BY DEFAULT, per book: the Narrator entry's TOGGLE ("Treat as a character",
Narrator card). Off, nothing here runs and chunking is byte-for-byte as before.
On, the extraction job (or "Analyse now") adds:

  1. a READING per extraction unit: point of view, who "I" is, told looking
     back or as it happens, the narration's tone (prompt_to_read_narration).
     The narration only (dialogue removed), sampled. First vs third person is
     checked in code against the first-person pronouns outside the quotes.
     Kept in <LLM data>/narrator.json keyed by label AND the unit's text hash,
     so a relabelled or changed unit is simply read again;
  2. the narrator's CONSOLIDATION: code decides the book's mode from the
     readings, one call writes the teller's sex, age, a voice description and
     a summary for the directors (prompt_to_consolidate_narrator);
  3. APPLY: an unvoiced Narrator takes it (its old design is dropped, so Enrich
     casts it again); a voiced one gets a "narrator" proposal (cast_proposals):
     the frozen cast's rule, nothing re-cast without the user.

Chunking (scene_chunking.run_phase_4) then adds the unit's narration to each
chunk's context. Chapters chunked before keep their directions until the
user runs the separate narrator-directions pass (direct_narration), which
rewrites `direction` on NARRATOR lines and nothing else -- direction is part of
a Breeze line's hash, so exactly the narrator lines re-render. Which chapters
it would redo: <LLM data>/narrator_directions.json = {label: sha of the
narration context the chapter's narrator lines were directed with}.

Decisions with the user: one narrator voice per book (several POVs reach the
lines through directions, not voices); a first-person narrator gets its own
narration anchor from the protagonist, at the TELLER's age.
"""
import hashlib
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import breeze_extend
import cast_proposals
import character_modeling
import fileio
import llm
import validation
import vault
import voice_enrichment

TOGGLE = "treat_as_character"
FILE = "narrator.json"
DIRECTED_FILE = "narrator_directions.json"

READ_PROMPT = llm.load_prompt("prompt_to_read_narration")
CONSOLIDATE_PROMPT = llm.load_prompt("prompt_to_consolidate_narrator")
DIRECT_PROMPT = llm.load_prompt("prompt_to_direct_narration")
# Ceilings, not budgets (see llm.chat_with_retry): generation is mostly reasoning.
READ_MAX_TOKENS = 8000
CONSOLIDATE_MAX_TOKENS = 8000
DIRECT_MAX_TOKENS = 16000
MAX_RETRIES = 3
DIRECT_BATCH_LINES = 40

# A unit's narration is sampled from its start, middle and end: enough to
# read a point of view and a tone, and a POV change inside a unit shows.
SAMPLE_PIECE_CHARS = 3000
POVS = ("first", "third_limited", "third_omniscient", "second", "mixed")
TIMINGS = ("retrospective", "immediate")
# First-person pronouns per 1000 words of narration (quotes removed). Measured
# shape, not a fit: first-person narration runs tens per 1000; third-person
# narration only has stray quoted thoughts and letters. Between the two, the
# model's reading stands.
FIRST_PERSON_AT_LEAST = 15
THIRD_PERSON_AT_MOST = 3
# The book's mode: a point of view held by this share of the units.
MAJORITY = 0.6

_FIRST_PERSON = re.compile(r"\b(I|me|my|mine|myself)\b")
_WORD = re.compile(r"[A-Za-z']+")
# Dialogue spans. A single-quoted span opens at a quote after a space and
# before a letter, and closes only at a quote right after punctuation -- so an
# apostrophe inside it ("'I won't,' he said") or a plural possessive ("the
# boys' dog") is never taken for either end.
_SINGLE = r"(?:(?<=^)|(?<=[\s(\[—–-])){open}(?=\w)[^\n]*?[.,!?…—–-]{close}(?=[\s)\]—–-]|$)"
_DIALOGUE = (re.compile(r"“[^”]*”"), re.compile(r'"[^"\n]*"'),
             re.compile(_SINGLE.format(open="‘", close="’"), re.M),
             re.compile(_SINGLE.format(open="'", close="'"), re.M))


# -- the toggle ----------------------------------------------------------------

def narrator_entry(characters: list):
    """The Narrator's entry (the one ensure_narrator pins), or None."""
    name = character_modeling.NARRATOR_NAME.lower()
    return next((c for c in characters if isinstance(c, dict) and (c.get("name") or "").strip().lower() == name), None)


def enabled(characters: list) -> bool:
    return bool((narrator_entry(characters) or {}).get(TOGGLE))


# -- storage -------------------------------------------------------------------

def path(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / FILE


def directed_path(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / DIRECTED_FILE


def _read_json(file: Path) -> dict:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read(vault_path: Path, book_name: str) -> dict:
    """{"readings": {label: reading}, "profile": {...} | None}."""
    data = _read_json(path(vault_path, book_name))
    readings = data.get("readings") if isinstance(data.get("readings"), dict) else {}
    return {"readings": readings, "profile": data.get("profile") if isinstance(data.get("profile"), dict) else None}


def _update(file: Path, edit) -> None:
    """Locked read-modify-write of one JSON file: readings land from several
    worker threads, and a chunking run records directed chapters concurrently."""
    file.parent.mkdir(parents=True, exist_ok=True)
    with fileio.path_lock(file):
        data = _read_json(file)
        edit(data)
        fileio.atomic_write_text(file, json.dumps(data, indent=2, ensure_ascii=False))


def sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# -- 1. one reading per unit ---------------------------------------------------

def narration_only(text: str) -> str:
    """`text` with its dialogue removed."""
    for pattern in _DIALOGUE:
        text = pattern.sub(" ", text)
    return text


def first_person_rate(narration: str) -> float:
    words = len(_WORD.findall(narration))
    return 1000.0 * len(_FIRST_PERSON.findall(narration)) / words if words else 0.0


def sample(narration: str, piece: int = SAMPLE_PIECE_CHARS) -> str:
    """Start, middle and end of the narration, cut at whitespace."""
    narration = " ".join(narration.split())
    if len(narration) <= 3 * piece:
        return narration

    def cut(start):
        chunk = narration[start:start + piece]
        return chunk[chunk.find(" ") + 1:chunk.rfind(" ")] if start else chunk[:chunk.rfind(" ")]
    middle = (len(narration) - piece) // 2
    return " [...] ".join((cut(0), cut(middle), cut(len(narration) - piece)))


def _cast_list(characters: list) -> str:
    rows = []
    for c in characters:
        if c is narrator_entry(characters) or not c.get("name"):
            continue
        aliases = [a for a in c.get("aliases") or [] if a]
        rows.append(f"- {c['name']}" + (f" -- {', '.join(aliases[:6])}" if aliases else ""))
    return "\n".join(rows) or "(none extracted)"


def _name_index(characters: list) -> dict:
    """normalized name or alias -> cast name. A name wins over an alias; an
    alias two characters share names nobody (the same rule as Phase B)."""
    cast = [c for c in characters if c is not narrator_entry(characters) and c.get("name")]
    index = {validation.normalized_name(c["name"]): c["name"] for c in cast}
    owners = {}
    for c in cast:
        for alias in c.get("aliases") or []:
            key = validation.normalized_name(alias)
            if key and key not in index:
                owners.setdefault(key, set()).add(c["name"])
    index.update({key: next(iter(names)) for key, names in owners.items() if len(names) == 1})
    return index


def _validate_reading(response: str, rate: float, names: dict):
    def reject(reason):
        raise llm.Rejected(reason)

    r = llm.parse_json_object(response)
    if not isinstance(r, dict):
        return None
    pov = r.get("pov")
    if pov not in POVS:
        reject(f"pov {pov!r} is not one of {POVS}")
    # The pronouns outside the quotes check the point of view: a model that
    # calls first-person narration third person (or the reverse) is retried.
    if pov == "first" and rate < THIRD_PERSON_AT_MOST:
        reject(f"pov first, but the narration has {rate:.1f} first-person pronouns per 1000 words")
    if pov in ("third_limited", "third_omniscient") and rate >= FIRST_PERSON_AT_LEAST:
        reject(f"pov {pov}, but the narration has {rate:.1f} first-person pronouns per 1000 words")
    tone = r.get("tone")
    if not isinstance(tone, str) or not tone.strip() or len(tone.split()) > 16:
        reject("tone missing or longer than 16 words")
    if r.get("timing") not in (None, *TIMINGS):
        reject(f"timing {r.get('timing')!r}")

    def who(key, wanted):
        value = r.get(key)
        if pov != wanted or not isinstance(value, str) or not value.strip():
            return None, None
        # Never a guess: a name the cast does not have is kept for the log only.
        return names.get(validation.normalized_name(value)), value.strip()

    narrator, named = who("narrator", "first")
    focal, _ = who("focal", "third_limited")
    evidence = r.get("evidence")
    return {"pov": pov, "narrator": narrator, "named": named if narrator is None else None, "focal": focal,
            "timing": r.get("timing") if pov == "first" else None, "tone": " ".join(tone.split()),
            "evidence": " ".join(evidence.split())[:300] if isinstance(evidence, str) else None,
            "first_person_rate": round(rate, 1)}


def read_unit(unit_text: str, label: str, characters: list, book_name: str,
              reasoning_effort: str = "low", model: str = None, progress_callback=None):
    """One unit's validated reading, or None if every retry failed."""
    narration = narration_only(unit_text)
    rate = first_person_rate(narration)
    names = _name_index(characters)
    prompt = (READ_PROMPT.replace("{book}", book_name).replace("{label}", label)
              .replace("{cast}", _cast_list(characters)).replace("{narration}", sample(narration)))
    return llm.chat_with_retry(
        prompt, READ_MAX_TOKENS, MAX_RETRIES, "read_narration", lambda resp: _validate_reading(resp, rate, names),
        reasoning_effort=reasoning_effort, progress_callback=progress_callback, **({"model": model} if model else {}),
    )


def units(text: str, chapters: list) -> list:
    """[(label, unit text)] -- the same extraction units as Phase A and chunking."""
    return [(u["label"], text[u["start"]:u["end"]])
            for u in character_modeling.merge_short_chapters(chapters, text=text)]


def read_book(vault_path: Path, book_name: str, text: str, chapters: list, characters: list,
              progress_callback=None, cancel_event=None, reasoning_effort: str = "low", model: str = None,
              workers: int = None) -> dict:
    """A reading for every unit without a current one. {"read", "skipped", "failed": [labels]}."""
    report = progress_callback or (lambda e: None)
    stored = read(vault_path, book_name)["readings"]
    todo, skipped = [], 0
    for label, unit_text in units(text, chapters):
        if (stored.get(label) or {}).get("text_sha") == sha(unit_text):
            skipped += 1
        else:
            todo.append((label, unit_text))
    total = skipped + len(todo)
    report({"message": f"Narrator: reading the narration of {len(todo)} of {total} part(s)"
                       f"{f' ({skipped} already read)' if skipped else ''}.",
            "current": skipped, "total": total, "skipped": skipped})
    done, failed = skipped, []
    if not todo:
        return {"read": 0, "skipped": skipped, "failed": []}

    def one(label, unit_text):
        return read_unit(unit_text, label, characters, book_name, reasoning_effort, model)

    with ThreadPoolExecutor(max_workers=max(1, min(workers or llm.parallel_slots(model), len(todo)))) as pool:
        futures = {pool.submit(one, label, unit_text): (label, unit_text) for label, unit_text in todo}
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                dropped = sum(1 for f in futures if f.cancel())
                report({"message": f"Narrator reading cancelled -- dropped {dropped} queued part(s); "
                                   f"what was read is kept."})
                break
            label, unit_text = futures[future]
            done += 1
            try:
                reading = future.result()
            except Exception as e:                      # one part must not lose the run
                reading, error = None, repr(e)
            else:
                error = "every retry returned an invalid answer"
            if reading is None:
                failed.append(label)
                report({"message": f"[{done}/{total}] {label}: narration not read ({error})",
                        "current": done, "total": total, "unit_done": label})
                continue
            entry = {**reading, "text_sha": sha(unit_text), "at": _now()}
            _update(path(vault_path, book_name), lambda d: d.setdefault("readings", {}).__setitem__(label, entry))
            who = reading["narrator"] or reading["focal"] or reading.get("named") or ""
            report({"message": f"[{done}/{total}] {label}: {reading['pov'].replace('_', ' ')}"
                               f"{f', {who}' if who else ''}; {reading['tone']}",
                    "current": done, "total": total, "unit_done": label})
    return {"read": done - skipped - len(failed), "skipped": skipped, "failed": failed}


# -- 2. the narrator's consolidation ------------------------------------------

def book_mode(readings: list) -> dict:
    """What the readings say about the whole book, decided by code:
    {"mode", "narrators": [(name, units)], "text"}."""
    n = len(readings)
    povs = Counter(r["pov"] for r in readings)
    first = [r for r in readings if r["pov"] == "first"]
    third = [r for r in readings if r["pov"] in ("third_limited", "third_omniscient")]
    if n and len(first) >= MAJORITY * n:
        tellers = Counter(r["narrator"] for r in first if r.get("narrator")).most_common()
        # A narrator of a single part in a long book is a frame or a letter, not a POV.
        tellers = [(name, k) for name, k in tellers if k >= 2 or len(first) < 5]
        retro = sum(1 for r in first if r.get("timing") == "retrospective")
        told = "looking back" if retro > len(first) / 2 else "as it happens"
        if len(tellers) > 1:
            names = ", ".join(f"{name} ({k} part(s))" for name, k in tellers[:4])
            return {"mode": "first_person_multi", "narrators": tellers,
                    "text": f"First person, the narrator changing from part to part: {names}; mostly {told}."}
        who = tellers[0][0] if tellers else None
        return {"mode": "first_person", "narrators": tellers,
                "text": f"First person, told by {who or 'a narrator the parts do not name'}, mostly {told}."}
    if n and len(third) >= MAJORITY * n:
        focal = Counter(r["focal"] for r in third if r.get("focal")).most_common()
        kind = "close third person" if povs["third_limited"] >= povs["third_omniscient"] else "omniscient third person"
        follows = f", following {', '.join(name for name, _ in focal[:4])}" if focal else ""
        return {"mode": "third_person", "narrators": focal,
                "text": f"Told in {kind} by a narrator outside the story{follows}."}
    parts = ", ".join(f"{k} {pov.replace('_', ' ')}" for pov, k in povs.most_common())
    return {"mode": "mixed", "narrators": [], "text": f"The point of view varies: {parts} part(s)."}


def _readings_in_order(stored: dict, labels: list) -> list:
    return [{**stored[label], "label": label} for label in labels if isinstance(stored.get(label), dict)]


def _validate_profile(response: str, mode: dict, characters: list):
    def reject(reason):
        raise llm.Rejected(reason)

    r = llm.parse_json_object(response)
    if not isinstance(r, dict):
        return None
    sex = r.get("sex")
    if sex not in ("male", "female", "unknown"):
        reject(f"sex {sex!r}")
    if mode["mode"] == "first_person" and mode["narrators"]:
        teller = next((c for c in characters if c.get("name") == mode["narrators"][0][0]), {})
        own = (teller.get("sex") or "").strip().lower()
        if own in ("male", "female") and sex != own:
            reject(f"sex {sex} although the narrating character {teller.get('name')} is {own}")
    age = r.get("age")
    if not isinstance(age, str) or not age.strip() or len(age.split()) > 8:
        reject("age missing or longer than 8 words")
    description = r.get("voice_description")
    if not isinstance(description, str) or not description.strip() or len(description.split()) > 45:
        reject("voice_description missing or longer than 45 words")
    if validation.situational(description):
        reject(f"voice_description depends on the situation ({', '.join(validation.situational(description))})")
    summary = r.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary.split()) > 35:
        reject("summary missing or longer than 35 words")
    return {"sex": sex, "age": " ".join(age.split()), "voice_description": " ".join(description.split()),
            "summary": " ".join(summary.split())}


def _describe(character: dict) -> str:
    return (f"- {character.get('name')}: {character.get('sex') or 'unknown'}, {character.get('age') or 'age unknown'}. "
            f"{character.get('voice_description') or ''} {character.get('character_arc') or ''}").strip()


def consolidate(vault_path: Path, book_name: str, labels: list, characters: list,
                progress_callback=None, reasoning_effort: str = "low", model: str = None):
    """The narrator's profile from the readings, saved; None without readings or an answer."""
    readings = _readings_in_order(read(vault_path, book_name)["readings"], labels)
    if not readings:
        return None
    mode = book_mode(readings)
    tellers = [next((c for c in characters if c.get("name") == name), None) for name, _ in mode["narrators"][:3]]
    rows = []
    for r in readings:
        who = r.get("narrator") or r.get("focal") or "-"
        rows.append(f"- {r['label']}: {r['pov'].replace('_', ' ')}; {who}; {r.get('timing') or '-'}; {r['tone']}")
    prompt = (CONSOLIDATE_PROMPT.replace("{book}", book_name).replace("{mode}", mode["text"])
              .replace("{readings}", "\n".join(rows))
              .replace("{narrators}", "\n".join(_describe(c) for c in tellers if c) or "(none: the narrator is outside the story)"))
    answer = llm.chat_with_retry(
        prompt, CONSOLIDATE_MAX_TOKENS, MAX_RETRIES, "consolidate_narrator",
        lambda resp: _validate_profile(resp, mode, characters),
        reasoning_effort=reasoning_effort, progress_callback=progress_callback, **({"model": model} if model else {}),
    )
    if answer is None:
        return None
    profile = {**answer, "mode": mode["mode"], "mode_text": mode["text"],
               "narrators": [name for name, _ in mode["narrators"]],
               "readings_sha": sha(json.dumps([{k: r.get(k) for k in ("label", "pov", "narrator", "focal", "timing",
                                                                         "tone")} for r in readings], sort_keys=True)),
               "at": _now()}
    _update(path(vault_path, book_name), lambda d: d.__setitem__("profile", profile))
    return profile


# -- 3. apply, or propose ------------------------------------------------------

IDENTITY = ("sex", "age", "voice_description")


def identity_fields(profile: dict) -> dict:
    return {key: profile[key] for key in IDENTITY}


def reset_voice_fields(entry: dict) -> dict:
    """The Narrator after its identity changed: its Breeze design (seed kept)
    and its Qwen enrichment are dropped, so Enrich casts it again from the new
    identity. Returns the entry."""
    breeze = entry.get("breeze")
    if isinstance(breeze, dict):
        kept = {k: v for k, v in breeze.items() if k not in ("design", "profile", "design_version", "invented")}
        if kept:
            entry["breeze"] = kept
        else:
            entry.pop("breeze")
    for key in voice_enrichment.REQUIRED_FIELDS:
        entry.pop(key, None)
    return entry


def apply(characters_path: Path, vault_path: Path, book_name: str, profile: dict) -> str:
    """"applied" | "proposed" | "unchanged" | "missing" (no Narrator entry)."""
    proposed = identity_fields(profile)
    with fileio.path_lock(characters_path):
        characters = json.loads(characters_path.read_text(encoding="utf-8"))
        entry = narrator_entry(characters)
        if entry is None:
            return "missing"
        if all((entry.get(k) or "") == v for k, v in proposed.items()):
            return "unchanged"
        if not character_modeling.has_voice(entry, book_name):
            updated = reset_voice_fields({**entry, **proposed})
            entry.clear()
            entry.update(updated)
            fileio.atomic_write_text(characters_path, json.dumps(characters, indent=2, ensure_ascii=False))
            return "applied"
        current = {k: entry.get(k) for k in IDENTITY}
        name = entry["name"]
    cast_proposals.add(vault_path, book_name, [{"kind": "narrator", "name": name, "proposed": proposed,
                                                "current": current, "summary": profile.get("summary")}])
    return "proposed"


def analyse(characters_path: Path, vault_path: Path, book_name: str, text: str, chapters: list,
            progress_callback=None, cancel_event=None, reasoning_effort: str = "low", model: str = None,
            workers: int = None) -> dict:
    """Read, consolidate, apply -- the extraction job's narrator step and
    "Analyse now" alike. Returns what happened."""
    report = progress_callback or (lambda e: None)
    characters = json.loads(characters_path.read_text(encoding="utf-8"))
    if narrator_entry(characters) is None:
        characters, _ = character_modeling.ensure_narrator(characters)
    reading = read_book(vault_path, book_name, text, chapters, characters, report, cancel_event,
                        reasoning_effort, model, workers)
    if cancel_event is not None and cancel_event.is_set():
        return {**reading, "profile": None, "outcome": "cancelled"}
    labels = [label for label, _ in units(text, chapters)]
    report({"message": "Narrator: deciding the narration voice for the whole book...", "phase": "narrator_running"})
    profile = consolidate(vault_path, book_name, labels, characters, report, reasoning_effort, model)
    if profile is None:
        report({"message": "Narrator: no narration voice decided (no readings, or no usable answer) -- "
                           "the Narrator is left as it was."})
        return {**reading, "profile": None, "outcome": "failed"}
    outcome = apply(characters_path, vault_path, book_name, profile)
    said = {"applied": "applied to the Narrator -- run Enrich (Step 2) to cast its voice again",
            "proposed": "the Narrator already has a voice: proposed on the Cast tab, not applied",
            "unchanged": "the same as the Narrator already has",
            "missing": "no Narrator entry to apply it to"}[outcome]
    report({"message": f"Narrator: {profile['mode_text']} Voice: {profile['voice_description']} ({said}).",
            "phase": "narrator_complete"})
    return {**reading, "profile": profile, "outcome": outcome}


# -- chunking's context, and the narrator-directions pass ----------------------

def chunking_context(vault_path: Path, book_name: str, characters: list, label: str, unit_text: str):
    """(context text, its sha) for one unit's chunks, or None: the toggle off,
    or no narrator decided yet. Off is byte-for-byte the old prompt."""
    if not enabled(characters):
        return None
    data = read(vault_path, book_name)
    profile = data["profile"]
    if not profile:
        return None
    lines = [f"HOW THIS BOOK IS NARRATED: {profile.get('summary')}"]
    reading = data["readings"].get(label)
    if isinstance(reading, dict) and reading.get("text_sha") == sha(unit_text):
        who = reading.get("narrator") or reading.get("focal")
        pov = {"first": "first person", "third_limited": "close third person",
               "third_omniscient": "omniscient third person", "second": "second person",
               "mixed": "a changing point of view"}.get(reading["pov"], reading["pov"])
        role = (f", narrated by {who}" if reading["pov"] == "first" else f", following {who}") if who else ""
        timing = {"retrospective": ", told looking back", "immediate": ", told as it happens"}.get(reading.get("timing"), "")
        lines.append(f"THIS CHAPTER: {pov}{role}{timing}; the narration sounds {reading['tone']}.")
    lines.append("NARRATOR lines are this narrator's performed voice, not a neutral reading: tag and direct them in "
                 "that manner, and use \"neutral\" only where the narration is genuinely flat.")
    text = "\n".join(lines)
    return text, sha(text)


def record_directed(vault_path: Path, book_name: str, label: str, context_sha: str) -> None:
    """A chapter whose NARRATOR lines were directed with this narration context."""
    _update(directed_path(vault_path, book_name), lambda d: d.__setitem__(label, context_sha))


def _is_narration(line) -> bool:
    return isinstance(line, dict) and str(line.get("speaker") or "NARRATOR").strip().upper() == "NARRATOR" \
        and bool((line.get("text") or "").strip())


def directions_plan(vault_path: Path, book_name: str, text: str, chapters: list, characters: list) -> list:
    """[(label, context, sha, narrator line indices)] for every chunked chapter
    whose narrator lines were directed with another narration context (or
    none) than the current one. [] with the toggle off."""
    if not enabled(characters):
        return []
    directed = _read_json(directed_path(vault_path, book_name))
    plan = []
    for label, unit_text in units(text, chapters):
        context = chunking_context(vault_path, book_name, characters, label, unit_text)
        if context is None or directed.get(label) == context[1]:
            continue
        lines = breeze_extend._read_lines(breeze_extend.script_path(vault_path, book_name, label))
        indices = [i for i, line in enumerate(lines) if _is_narration(line)]
        if indices:
            plan.append((label, context[0], context[1], indices))
    return plan


def _format_lines(lines: list, batch: list) -> str:
    out = []
    for i in batch:
        line = lines[i]
        out.append(f'{i}. (tags: {", ".join(breeze_extend._tags(line))}) {(line.get("text") or "").replace(chr(10), " ")}\n'
                   f'    now: {(line.get("direction") or "").strip() or breeze_extend.draft_direction(line)}')
    return "\n".join(out)


def _direct_batch(lines: list, batch: list, context: str, reasoning_effort: str, model: str) -> dict:
    """{index: direction} for EVERY line of one batch. An answer that skips or
    botches a line is retried; raises when no retry came back complete, so the
    chapter stays pending (nothing of the batch is written)."""
    prompt = DIRECT_PROMPT.replace("{narration}", context).replace("{lines}", _format_lines(lines, batch))
    def parse(response):
        answers = llm.parse_json_array(response)
        if answers is None:
            return None
        allowed, chosen = set(batch), {}
        for answer in answers:
            if not isinstance(answer, dict):
                continue
            index, direction = answer.get("i"), answer.get("direction")
            if type(index) is not int or index not in allowed:
                continue
            if not isinstance(direction, str) or not direction.strip() or validation.direction(direction):
                continue
            chosen[index] = " ".join(direction.split())
        missing = sorted(allowed - chosen.keys())
        if missing:
            raise llm.Rejected(f"missing valid narrator directions for lines {missing}")
        return chosen

    directions = llm.chat_with_retry(
        prompt, DIRECT_MAX_TOKENS, MAX_RETRIES, "direct_narration", parse,
        reasoning_effort=reasoning_effort, **({"model": model} if model else {}),
    )
    if directions is None:
        raise RuntimeError("every retry returned incomplete or unusable narrator directions")
    return directions


def direct_narration(vault_path: Path, book_name: str, text: str, chapters: list, characters: list,
                     progress_callback=None, cancel_event=None, reasoning_effort: str = "low",
                     model: str = None, workers: int = None) -> dict:
    """Rewrite `direction` on the NARRATOR lines of every chapter
    directions_plan names. Nothing else on any line changes; a chapter is
    recorded as directed only when all its batches came back."""
    report = progress_callback or (lambda e: None)
    plan = directions_plan(vault_path, book_name, text, chapters, characters)
    jobs = []
    for label, context, context_sha, indices in plan:
        lines = breeze_extend._read_lines(breeze_extend.script_path(vault_path, book_name, label))
        batches = [indices[k:k + DIRECT_BATCH_LINES] for k in range(0, len(indices), DIRECT_BATCH_LINES)]
        jobs += [(label, context, context_sha, lines, batch, len(batches)) for batch in batches]
    report({"message": f"Narrator directions: {sum(len(p[3]) for p in plan)} narrator line(s) in {len(plan)} "
                       f"chapter(s), {len(jobs)} batch(es).", "current": 0, "total": len(jobs)})
    if not jobs:
        return {"lines": 0, "chapters": 0, "failed": [], "cancelled": False}
    workers = workers or llm.parallel_slots(model)
    written, done, cancelled = 0, 0, False
    finished, failed, completed = Counter(), set(), set()
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as pool:
        futures = {}
        for job in jobs:
            label, context, _, lines, batch, _ = job
            futures[pool.submit(_direct_batch, lines, batch, context, reasoning_effort, model)] = job
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                dropped = sum(1 for f in futures if f.cancel())
                report({"message": f"Cancelled -- dropped {dropped} queued batch(es); what was written is kept."})
                cancelled = True
                break
            label, _, context_sha, lines, batch, count = futures[future]
            done += 1
            try:
                directions = future.result()
            except Exception as e:
                failed.add(label)
                report({"message": f"[{done}/{len(jobs)}] {label}: batch failed ({e!r}) -- left for the next run",
                        "current": done, "total": len(jobs)})
                continue
            path = breeze_extend.script_path(vault_path, book_name, label)
            wrote = breeze_extend._write_batch(path, {i: lines[i].get("text") for i in batch}, directions)
            written += wrote
            if wrote != len(batch):
                failed.add(label)
                report({"message": f"[{done}/{len(jobs)}] {label}: script changed before every direction could be "
                                   "saved -- left for the next run", "current": done, "total": len(jobs)})
                continue
            finished[label] += 1
            if finished[label] == count and label not in failed:
                record_directed(vault_path, book_name, label, context_sha)
                completed.add(label)
            report({"message": f"[{done}/{len(jobs)}] {label}: {wrote} narrator direction(s)",
                    "current": done, "total": len(jobs)})
    chapters_done = len(completed)
    report({"message": f"Narrator directions written: {written} line(s); {chapters_done} chapter(s) done"
                       + (f", {len(failed)} to run again" if failed else "") + ".", "phase": "narrator_directions_complete"})
    return {"lines": written, "chapters": chapters_done, "failed": sorted(failed), "cancelled": cancelled}


def status(vault_path: Path, book_name: str, text: str, chapters: list, characters: list) -> dict:
    """For the Narrator card."""
    data = read(vault_path, book_name)
    all_units = units(text, chapters)
    current = sum(1 for label, unit_text in all_units
                  if (data["readings"].get(label) or {}).get("text_sha") == sha(unit_text))
    plan = directions_plan(vault_path, book_name, text, chapters, characters)
    return {"enabled": enabled(characters), "profile": data["profile"],
            "readings": {"current": current, "total": len(all_units)},
            "directions": {"chapters": len(plan), "lines": sum(len(p[3]) for p in plan)}}

"""Vocal events: put Breeze's non-verbal sounds -- "(laugh) Yes!" -- into the
script, where the narration says a line was voiced that way and, sparingly,
where a performer would make the sound unprompted.

Breeze TTS 2 performs an event tag written inline in the text
(script_enhancement.VOCAL_EVENTS, the tags that worked by ear). Qwen3-TTS
would read the same tag out loud, so this is a Breeze-only layer of the
script: script/patches/events/, in the rewrite pass's patch shape, applied
by narration._read_script after the accepted Breeze rewrites. Text, speakers
and line count are never changed -- only a tag inserted.

Why a pass of its own rather than a rewrite prompt or part of chunking: the
model only has to NAME events ({"i", "tag", "before"}), not echo every line
back, so it is cheap; and the tag lands exactly where the model said -- the
code inserts it in front of the words it quoted and refuses (drops) the
event when those words are not in the line. It never guesses a position.

Two sources:
  narration  the narration says so ("he said, laughing"). Always kept.
  implied    nothing says so, but the moment calls for it. Capped in CODE,
             not just in the prompt -- unchecked, every sad line gets a sigh:
             at most one event per line, never on the same speaker's
             previous or next line, and one implied event per DENSITY
             dialogue lines of a chapter (the book's setting), strongest first.

A line that already carries an event (the rewrite pass's vocal-events
prompt, kept alongside this one) is skipped.

Resumable PER LINE (2026-10-15): the layer records each line's hash as the
pass read it. A rewrite accepted afterwards changes some lines; only those
are asked about again ("reworded"), and every event on an unchanged line is
kept as it was -- before, one changed line made the whole chapter "changed
since", and a redo re-picked every implied event, re-rendering lines that
were fine (Reluctantly Isekai'd: 26 chapters, 7 of 145 events really lost).
A different line count (re-chunked) redoes the chapter whole. An event whose
line changed is never misplaced: flatten() refuses it until the redo.
"""
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import fileio
import llm
import narration
import projects
import script_enhancement

PROMPT_TEMPLATE = llm.load_prompt("prompt_to_add_vocal_events")
BATCH_LINES = 60
CONTEXT_LINES = 3
# How many implied events a book gets: one per this many dialogue lines of a
# chapter, at most (0 = none). The book's setting, manifest `vocal_events`
# {"density"}; "normal" is the rate the pass was tuned to by ear on Zenith.
# "extreme" also lets a speaker repeat a sound within a chapter.
DENSITY = {"off": 0, "few": 30, "normal": 15, "more": 8, "extreme": 4}
DEFAULT_DENSITY = "normal"
IMPLIED_PER_DIALOGUE_LINES = DENSITY[DEFAULT_DENSITY]
# What the prompt says about implied events, per density.
HOW_OFTEN = {
    "off": 'This book uses none of them: answer with "narration" events only.',
    "few": "These must be VERY RARE: only the few unmistakable moments of a chapter, never as a habit of a "
           "character, never just because a line is sad or happy. Almost every line needs nothing, and a calm "
           "stretch needs none at all.",
    "normal": "These must be RARE: only the clearest moments, never as a habit of a character, never just because "
              "a line is sad or happy. Most lines need nothing, and a calm stretch may need none at all.",
    "more": "Use them where a moment clearly calls for one, as a lively performer would, but never as a habit of a "
            "character and never just because a line is sad or happy. Many lines still need nothing.",
    "extreme": "Use them generously, as a very expressive performer would: wherever a sound would plausibly come "
               "out at that moment, up to the budget below. Still never on a line where no sound fits.",
}
MAX_TOKENS = 16000          # a ceiling, not a budget -- see llm.chat_with_retry
MAX_RETRIES = 2
SOURCES = ("narration", "implied")

_TAG = re.compile(r"\([^()]*\)")
# A tag with nothing after it but punctuation, quotes or space.
_ENDS_ON_EVENT = re.compile(r"(\([^()]*\))[^\w()]*$")

# The words narration uses for each sound. A "narration" event is only that
# if one of them is in a narrator line nearby -- the model labelled a third
# of its own guesses "narration" on a real book (Zenith, 32 of 111), and
# narration events are not capped, so the label alone was a way around the
# cap. One that fails this is counted as implied instead.
SOUND_WORDS = {
    "(laugh)": r"laugh", "(chuckles)": r"chuckl|chortl", "(giggles)": r"giggl|titter",
    "(sigh)": r"sigh", "(gasps)": r"gasp", "(inhales)": r"inhal|breath",
    "(exhales)": r"exhal|breath|blew out", "(breathing heavily)": r"pant|breath",
    "(coughs)": r"cough", "(clears throat)": r"throat", "(yawns)": r"yawn",
    "(sneezes)": r"sneez", "(hiccups)": r"hiccup", "(burps)": r"burp|belch",
    "(gulps)": r"gulp|swallow", "(grunts)": r"grunt", "(scoffs)": r"scoff",
    "(snorts)": r"snort", "(groans)": r"groan", "(moans)": r"moan",
    "(stutters)": r"stutter|stammer", "(humming)": r"\bhum", "(singing)": r"\bs[iau]ng|song",
    "(screams)": r"scream|shriek", "(pause)": r"paus",
}
NARRATION_WINDOW = 3
# A line that already hums in its own words ("Hm.", "Mmmaybe") must not get
# (humming), which performs a tune -- found on Zenith, where "he hummed" (a
# thoughtful "hm") was turned into a hummed melody in front of the "Hm".
_HUM_WORD = re.compile(r"\b(h+m+|m{2,}\w*)\b", re.IGNORECASE)


def narration_names(lines: list, i: int, tag: str) -> bool:
    """Whether a narrator line within NARRATION_WINDOW of line `i` names the
    sound `tag` makes."""
    pattern = re.compile(SOUND_WORDS[tag], re.IGNORECASE)
    window = range(max(0, i - NARRATION_WINDOW), min(len(lines), i + NARRATION_WINDOW + 1))
    return any(not _is_dialogue(lines[j]) and pattern.search(lines[j].get("text") or "") for j in window if j != i)


def _is_dialogue(line: dict) -> bool:
    return (line.get("speaker") or "NARRATOR").upper() != "NARRATOR" and bool((line.get("text") or "").strip())


def has_event(text: str) -> bool:
    return any(tag.lower() in script_enhancement.VOCAL_EVENTS for tag in _TAG.findall(text or ""))


def base_lines(vault_path: Path, book_name: str, label: str) -> list:
    """The text the events layer is computed on: the script with the shared
    and Breeze rewrite layers applied -- everything Breeze narrates except
    this layer itself."""
    lines = narration._read_script(vault_path, book_name, label, backend="qwen")      # pristine + shared layer
    breeze = script_enhancement.read_patch(vault_path, book_name, "accepted", label, "breeze")
    if breeze:
        lines, _ = script_enhancement.flatten(lines, breeze)
    return lines


def source_sha(lines: list) -> str:
    payload = json.dumps([[l.get("speaker"), l.get("text")] for l in lines], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _format(lines: list, indices: list) -> str:
    out = []
    for i in indices:
        line = lines[i]
        tags = ", ".join(line.get("sentence_emotions") or [line.get("emotion") or "neutral"])
        text = (line.get("text") or "").replace("\n", " ")
        out.append(f'{i}. [{line.get("speaker") or "NARRATOR"}] (tags: {tags}) '
                   f'direction: {line.get("direction") or "-"} | {text}')
    return "\n".join(out)


def density_of(vault_path: Path) -> str:
    """The book's density setting (manifest `vocal_events`), "normal" unset."""
    chosen = (projects.load(vault_path).get("vocal_events") or {}).get("density")
    return chosen if chosen in DENSITY else DEFAULT_DENSITY


def _rank(density: str) -> int:
    return list(DENSITY).index(density if density in DENSITY else DEFAULT_DENSITY)


def budget(lines: list, batch: list, density: str = DEFAULT_DENSITY) -> int:
    """Implied events this batch may propose: its share of the chapter's cap,
    at least one so a peak in a short batch is not ruled out up front (the
    chapter cap in select() is what binds). Told to the model as a number,
    because "rare" means little to it on its own -- it sees one batch, never
    the chapter, so it cannot judge a rate by itself."""
    per = DENSITY[density]
    dialogue = sum(1 for i in batch if _is_dialogue(lines[i]))
    return max(1, round(dialogue / per)) if dialogue and per else 0


def _prompt(lines: list, batch: list, density: str = DEFAULT_DENSITY) -> str:
    before = list(range(max(0, batch[0] - CONTEXT_LINES), batch[0]))
    after = list(range(batch[-1] + 1, min(len(lines), batch[-1] + 1 + CONTEXT_LINES)))
    parts = []
    if before:
        parts.append("CONTEXT (read only):\n" + _format(lines, before) + "\n")
    parts.append(_format(lines, batch))
    if after:
        parts.append("\nCONTEXT (read only):\n" + _format(lines, after))
    events = "\n".join(f"{tag} -- {meaning}" for tag, meaning in script_enhancement.VOCAL_EVENT_MEANINGS.items())
    per = DENSITY[density]
    book_rate = (f"Across the whole book this works out to roughly one implied sound per {per} lines of dialogue"
                 + (", so a listener notices them as moments, not as a habit." if per >= 15 else ".")) if per else ""
    return (PROMPT_TEMPLATE.replace("{events}", events)
            .replace("{how_often}", HOW_OFTEN[density])
            .replace("{budget}", str(budget(lines, batch, density)))
            .replace("{book_rate}", book_rate)
            .replace("{per}", str(per))
            .replace("{lines}", "\n".join(parts)))


def insert(text: str, tag: str, before: str):
    """`text` with `tag` in front of the words `before` ("" = the start), or
    None when those words are not in the line at a word boundary -- the
    event is then dropped, never placed somewhere else."""
    if not before:
        return f"{tag} {text.lstrip()}"
    pos = text.find(before)
    while pos > 0 and not (text[pos - 1].isspace() or text[pos - 1] in "\"'“‘(—–-…"):
        pos = text.find(before, pos + 1)
    if pos < 0:
        return None
    if pos == 0:
        return f"{tag} {text}"
    return f"{text[:pos]}{tag} {text[pos:]}"


def candidates(lines: list, batch: list, answers, only=None) -> list:
    """The model's answers that are usable at all, as
    [{"i", "tag", "source", "strength", "after"}]. Everything else is dropped:
    an index outside the batch (or outside `only`, the lines asked about
    again), a narrator line, a line that already has an event, an unknown
    tag, words not found in the line."""
    allowed, out, taken = set(batch) & set(only) if only is not None else set(batch), [], set()
    for answer in answers if isinstance(answers, list) else []:
        if not isinstance(answer, dict):
            continue
        i, tag = answer.get("i"), str(answer.get("tag") or "").strip().lower()
        if not isinstance(i, int) or i not in allowed or i in taken:
            continue
        if tag not in script_enhancement.VOCAL_EVENTS or not _is_dialogue(lines[i]):
            continue
        text = lines[i].get("text") or ""
        if has_event(text) or (tag == "(humming)" and _HUM_WORD.search(text)):
            continue
        before = answer.get("before") if isinstance(answer.get("before"), str) else ""
        after = insert(text, tag, before.strip())
        if after is None or after.replace(f"{tag} ", "", 1) != text:
            continue
        source = answer.get("source") if answer.get("source") in SOURCES else "implied"
        if source == "narration" and not narration_names(lines, i, tag):
            source = "implied"
        try:
            strength = max(1, min(3, int(answer.get("strength", 2))))
        except (TypeError, ValueError):
            strength = 2
        out.append({"i": i, "tag": tag, "source": source, "strength": strength, "after": after})
        taken.add(i)
    return out


def select(lines: list, found: list, density: str = DEFAULT_DENSITY, fixed=()) -> list:
    """Every narration event; implied ones strongest first, while the chapter's
    cap lasts, no event sits on the same speaker's neighbouring line, and the
    speaker has not had that sound yet in this chapter -- Zenith's first run
    gave one speaker three implied sighs in a chapter, 25 such repeats in all,
    which is exactly the habit the cap is meant to prevent ("extreme" allows
    the repeat). `fixed`: events kept as they are (a redo of reworded lines);
    they count against the cap and the spacing like any chosen one."""
    dialogue = [i for i, line in enumerate(lines) if _is_dialogue(line)]
    per = DENSITY[density]
    chosen = {c["i"]: c for c in fixed}
    cap = (len(dialogue) // per if per else 0) - sum(1 for c in fixed if c["source"] == "implied")
    chosen.update({c["i"]: c for c in found if c["source"] == "narration" and c["i"] not in chosen})
    marked = {i for i in dialogue if has_event(lines[i].get("text"))} | set(chosen)

    def neighbours(i):
        speaker = lines[i].get("speaker")
        same = [j for j in dialogue if lines[j].get("speaker") == speaker]
        k = same.index(i)
        return same[max(0, k - 1):k] + same[k + 1:k + 2]

    used = {(lines[i].get("speaker"), c["tag"]) for i, c in chosen.items()}
    implied = sorted((c for c in found if c["source"] == "implied"), key=lambda c: (-c["strength"], c["i"]))
    for c in implied:
        if cap <= 0:
            break
        key = (lines[c["i"]].get("speaker"), c["tag"])
        if c["i"] in marked or (key in used and density != "extreme") or any(j in marked for j in neighbours(c["i"])):
            continue
        chosen[c["i"]] = c
        marked.add(c["i"])
        used.add(key)
        cap -= 1
    return [chosen[i] for i in sorted(chosen)]


def _run_batch(lines, batch, reasoning_effort, model, density=DEFAULT_DENSITY, only=None) -> list:
    answers = llm.chat_with_retry(
        _prompt(lines, batch, density), MAX_TOKENS, MAX_RETRIES, "vocal_events", llm.parse_json_array,
        reasoning_effort=reasoning_effort, **({"model": model} if model else {}),
    )
    if answers is None:
        # Writing the chapter without this batch would mark it done; leave it
        # for the next run instead.
        raise RuntimeError("every retry returned an unusable response")
    return candidates(lines, batch, answers, only)


def _line_sha(line: dict) -> str:
    return script_enhancement._text_sha(f"{line.get('speaker') or ''}\n{line.get('text') or ''}")


def fits(entry: dict, line: dict) -> bool:
    """An event or a proposal still belongs on `line`: its text with the tag
    taken out is exactly the line's text (how candidates() built it)."""
    tag, after = entry.get("tag"), entry.get("after")
    return bool(tag) and isinstance(after, str) and after.replace(f"{tag} ", "", 1) == (line.get("text") or "")


def _recheck(entry: dict, lines: list) -> dict:
    """A kept "narration" event whose narration no longer names the sound (a
    rewrite took "laughing" out) counts as implied, as candidates() would."""
    if entry.get("source") == "narration" and entry.get("tag") in SOUND_WORDS \
            and not narration_names(lines, entry["i"], entry["tag"]):
        return {**entry, "source": "implied"}
    return entry


def _events(layer: dict) -> list:
    out = []
    for key, entry in (layer.get("changes") or {}).items():
        try:
            i = int(key)
        except (TypeError, ValueError):
            continue
        out.append({"i": i, "tag": entry.get("tag"), "source": entry.get("source") or "implied",
                    "strength": entry.get("strength") or 2, "after": entry.get("after")})
    return out


def _changed(vault_path: Path, book_name: str, label: str, layer: dict, lines: list):
    """Indices of the lines that changed since `layer` was computed, or None
    when the chapter must be redone whole (another line count: re-chunked)."""
    shas = layer.get("line_shas")
    if isinstance(shas, list):
        if len(shas) != len(lines):
            return None
        return [i for i, line in enumerate(lines) if _line_sha(line) != shas[i]]
    # A layer from before line hashes has only the chapter's. A rewrite never
    # adds, drops or moves a line, so what it can have changed is a line some
    # rewrite touches -- asked again even if it was rewritten BEFORE the pass
    # (once; the redo records line hashes) -- or a line a later pass RETRACTED
    # an edit from: back to the script's words, touched by nothing now, and
    # its event no longer fits (Reluctantly Isekai'd: 4 chapters, one or three
    # events each). Only a chapter where most of its events (2+) no longer fit
    # is taken for re-chunked: whole chapter.
    try:
        pristine = narration._read_script(vault_path, book_name, label, backend="qwen", pristine=True)
    except narration.ChapterNotReadyError:
        return None
    if len(pristine) != len(lines):
        return None
    touched = {i for i, (a, b) in enumerate(zip(pristine, lines)) if a.get("text") != b.get("text")}
    events = _events(layer)
    if any(not 0 <= e["i"] < len(lines) for e in events):
        return None
    off = {e["i"] for e in events if not fits(e, lines[e["i"]])}
    if len(off) >= 2 and len(off) * 2 > len(events):
        return None
    return sorted(touched | off)


def _state(vault_path: Path, book_name: str, label: str, density: str, layer: dict = None) -> dict:
    """One chapter: {"status", "lines", "layer", "changed", "kept"}.
      missing   no layer yet (or no script)
      stale     redo it whole: the script itself changed (re-chunked)
      below     its events were asked for at a lower density than the book's
      reworded  lines changed since (a rewrite accepted): only those are asked again
      done
    `changed`: the reworded lines; `kept`: the events still on unchanged lines."""
    if layer is None:
        layer = script_enhancement.read_events_layer(vault_path, book_name, label)
    out = {"status": "missing", "lines": None, "layer": layer, "changed": [], "kept": []}
    try:
        out["lines"] = lines = base_lines(vault_path, book_name, label)
    except narration.ChapterNotReadyError:
        return out
    if not layer:
        return out
    changed = [] if layer.get("source_sha") == source_sha(lines) else _changed(vault_path, book_name, label, layer, lines)
    if changed is None:
        return {**out, "status": "stale"}
    gone = set(changed)
    out["changed"] = changed
    out["kept"] = [_recheck(e, lines) for e in _events(layer)
                   if 0 <= e["i"] < len(lines) and e["i"] not in gone and fits(e, lines[e["i"]])]
    if _rank(density) > _rank(layer.get("asked") or DEFAULT_DENSITY):
        out["status"] = "below"
    else:
        out["status"] = "reworded" if changed else "done"
    return out


def chapter_status(vault_path: Path, book_name: str, label: str) -> str:
    """"done", "reworded", "below", "stale" or "missing" -- see _state."""
    return _state(vault_path, book_name, label, density_of(vault_path))["status"]


def _targets(lines: list, changed: list) -> list:
    """The lines a redo asks about: every changed dialogue line, and the
    dialogue around a changed narrator line (its words are what a narration
    event rests on)."""
    out = set()
    for i in changed:
        if _is_dialogue(lines[i]):
            out.add(i)
        else:
            out.update(j for j in range(max(0, i - NARRATION_WINDOW), min(len(lines), i + NARRATION_WINDOW + 1))
                       if _is_dialogue(lines[j]))
    return sorted(out)


def _windows(targets: list) -> list:
    """Contiguous batches around `targets`: neighbours closer than two
    contexts share one, none longer than BATCH_LINES."""
    out = []
    for i in targets:
        if out and i - out[-1][-1] <= 2 * CONTEXT_LINES and i - out[-1][0] < BATCH_LINES:
            out[-1].extend(range(out[-1][-1] + 1, i + 1))
        else:
            out.append([i])
    return out


def _reselect(vault_path: Path, book_name: str, label: str, state: dict, density: str) -> None:
    """A density at or below what the chapter was asked at: picked again from
    the proposals already stored, no model call. The text hashes are kept as
    they were, so reworded lines are still asked about on the next run."""
    lines, layer, gone = state["lines"], state["layer"], set(state["changed"])
    pool = layer.get("proposed") if isinstance(layer.get("proposed"), list) else _events(layer)
    valid = [_recheck(p, lines) for p in pool if isinstance(p, dict) and isinstance(p.get("i"), int)
             and 0 <= p["i"] < len(lines) and p["i"] not in gone and fits(p, lines[p["i"]])]
    _write(vault_path, book_name, label, lines, select(lines, valid, density), pool, density=density,
           asked=layer.get("asked") or DEFAULT_DENSITY, sha=layer.get("source_sha"), line_shas=layer.get("line_shas"))


def set_density(vault_path: Path, book_name: str, labels: list, density: str) -> dict:
    """Store the book's density and apply it where no model call is needed:
    a chapter asked at this density or a higher one is picked again from its
    stored proposals. One asked at a lower one needs a run ("below"), which
    keeps its events and adds to them."""
    if density not in DENSITY:
        raise ValueError(f"Unknown density {density!r} -- expected one of {', '.join(DENSITY)}.")
    projects.save(vault_path, {"vocal_events": {"density": density}})
    reselected = need_run = 0
    for label in labels:
        state = _state(vault_path, book_name, label, density)
        if state["status"] == "below":
            need_run += 1
        elif state["status"] in ("done", "reworded") and (state["layer"].get("density") or DEFAULT_DENSITY) != density:
            _reselect(vault_path, book_name, label, state, density)
            reselected += 1
    return {"density": density, "reselected": reselected, "need_run": need_run}


def remove_all(vault_path: Path, book_name: str) -> dict:
    """Drop every event this pass added, guessed or named in the text, with its
    stored proposals: Breeze reads the rewritten script again. The rewrites
    themselves stay, sounds a Breeze rewrite prompt wrote included. Remembered
    (`removed`), so the book is not reported as needing events until the pass
    is run again."""
    folder = script_enhancement.events_layer_file(vault_path, book_name, "x").parent
    removed = events = 0
    for path in sorted(folder.glob("Chapter *.json")) if folder.is_dir() else []:
        try:
            events += len(json.loads(path.read_text(encoding="utf-8")).get("changes") or {})
        except (OSError, ValueError, AttributeError):
            pass
        path.unlink()
        removed += 1
    projects.save(vault_path, {"vocal_events": {"removed": True}})
    return {"chapters": removed, "events": events}


def ends_on_event(text: str) -> bool:
    """A sound with no words after it: "Yes! (laugh)". This pass never writes
    one (insert() puts a tag BEFORE words); the Breeze rewrite prompt can. The
    review view marks them: the user hears a burst of noise at the end of some
    Breeze clips since events were added (2026-10-13), and a clip that ends on
    a sound is the case to rule in or out by ear."""
    match = _ENDS_ON_EVENT.search(text or "")
    return bool(match) and match.group(1).lower() in script_enhancement.VOCAL_EVENTS


def chapters(vault_path: Path, book_name: str, labels: list) -> list:
    """Per chapter, for the Vocal events list: {label, status (see _state),
    events, implied, reworded, at_end}. Events are the ones narration still
    applies; `reworded` counts lines changed since; `at_end` counts lines
    Breeze reads ending on a sound, from either layer."""
    density = density_of(vault_path)
    out = []
    for label in labels:
        state = _state(vault_path, book_name, label, density)
        row = {"label": label, "status": state["status"], "events": 0, "implied": 0,
               "reworded": len(state["changed"]), "at_end": 0}
        out.append(row)
        lines = state["lines"]
        if lines is None:
            continue
        if state["layer"]:
            lines, _ = script_enhancement.flatten(lines, state["layer"])
        if state["status"] != "stale":
            row["events"] = len(state["kept"])
            row["implied"] = sum(1 for e in state["kept"] if e["source"] == "implied")
        row["at_end"] = sum(1 for line in lines if ends_on_event(line.get("text")))
    return out


def status(vault_path: Path, book_name: str, labels: list) -> dict:
    rows = chapters(vault_path, book_name, labels)
    counts = {"done": 0, "reworded": 0, "below": 0, "stale": 0, "missing": 0}
    for row in rows:
        counts[row["status"]] += 1
    return {**counts, "events": sum(r["events"] for r in rows), "implied": sum(r["implied"] for r in rows),
            "removed": bool((projects.load(vault_path).get("vocal_events") or {}).get("removed")),
            "density": density_of(vault_path), "densities": {k: v for k, v in DENSITY.items()}, "chapters": rows}


def chapter_diff(vault_path: Path, book_name: str, label: str) -> dict:
    """Every line Breeze reads differently from the chunked script: the
    script's line, what Breeze narrates, and which layers changed it
    ("rewrite", "breeze rewrite", "event"). Built with flatten() exactly as
    narration._read_script applies the layers, so an event that no longer
    applies (its line changed since) is not shown as narrated -- it is
    counted in `stale`."""
    pristine = narration._read_script(vault_path, book_name, label, backend="qwen", pristine=True)
    changed_by = {}

    def apply(lines, patch, name):
        if not patch:
            return lines, []
        out, stale = script_enhancement.flatten(lines, patch)
        for i, (a, b) in enumerate(zip(lines, out)):
            if a.get("text") != b.get("text"):
                changed_by.setdefault(i, []).append(name)
        return out, stale

    lines, _ = apply(pristine, script_enhancement.read_patch(vault_path, book_name, "accepted", label, "both"),
                     "rewrite")
    lines, _ = apply(lines, script_enhancement.read_patch(vault_path, book_name, "accepted", label, "breeze"),
                     "breeze rewrite")
    layer = script_enhancement.read_events_layer(vault_path, book_name, label)
    lines, stale = apply(lines, layer, "event")
    changes = layer.get("changes") or {}
    rows = []
    for i in sorted(changed_by):
        row = {"index": i, "speaker": lines[i].get("speaker"), "before": pristine[i].get("text") or "",
               "after": lines[i].get("text") or "", "layers": changed_by[i],
               "at_end": ends_on_event(lines[i].get("text"))}
        if "event" in changed_by[i]:
            entry = changes.get(str(i)) or {}
            row["event"] = {k: entry.get(k) for k in ("tag", "source", "strength")}
        rows.append(row)
    return {"label": label, "lines": len(lines), "rows": rows, "stale": len(stale)}


def _write(vault_path, book_name, label, lines, chosen, proposed=(), *, density=DEFAULT_DENSITY,
           asked=None, sha=None, line_shas=None) -> None:
    """`proposed`: every usable answer, chosen or not -- kept so the selection
    rules (and a lower density) can be re-applied without asking the model
    again. `density`: what was selected with; `asked`: the density the model
    was asked at, which bounds what a re-pick can reach. `sha`/`line_shas`:
    the text the events were computed on (the current text by default)."""
    changes = {str(c["i"]): {"base_sha": script_enhancement._text_sha(lines[c["i"]].get("text")),
                             "before": lines[c["i"]].get("text"), "after": c["after"],
                             "speaker": lines[c["i"]].get("speaker"), "tag": c["tag"],
                             "source": c["source"], "strength": c["strength"]}
               for c in chosen}
    if sha is None:
        sha, line_shas = source_sha(lines), [_line_sha(line) for line in lines]
    data = {"label": label, "source_sha": sha, **({"line_shas": line_shas} if line_shas is not None else {}),
            "density": density, "asked": asked or density, "changes": changes, "proposed": list(proposed)}
    path = script_enhancement.events_layer_file(vault_path, book_name, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


def run(vault_path: Path, book_name: str, labels: list, progress_callback=None, cancel_event=None,
        reasoning_effort: str = "low", model: str = None, workers: int = None, force: bool = False,
        density: str = None) -> dict:
    """Add events to every chapter of `labels` that needs them (all of them,
    from scratch, with `force`): a new or re-chunked chapter whole; a reworded
    one only around its changed lines, every other event kept; one asked at a
    lower density than the book's whole, its events kept. A chapter is written
    only when every one of its batches answered, so a failed batch leaves it
    for the next run. Returns {"chapters", "events", "implied", "reselected",
    "failed", "cancelled"}."""
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    density = density or density_of(vault_path)
    if (projects.load(vault_path).get("vocal_events") or {}).get("removed"):
        projects.save(vault_path, {"vocal_events": {"removed": False}})
    todo = []                       # (label, lines, batches, only, kept, proposed, asked)
    reselected = 0
    for label in labels:
        state = _state(vault_path, book_name, label, density, layer={} if force else None)
        lines, layer = state["lines"], state["layer"]
        if lines is None:
            continue
        if state["status"] == "done":
            if (layer.get("density") or DEFAULT_DENSITY) != density:
                _reselect(vault_path, book_name, label, state, density)
                reselected += 1
            continue
        if state["status"] == "reworded":
            only = _targets(lines, state["changed"])
            batches = _windows(only)
            mine = set(only)
            pool = layer.get("proposed") if isinstance(layer.get("proposed"), list) else []
            proposed = [p for p in pool if isinstance(p, dict) and isinstance(p.get("i"), int)
                        and 0 <= p["i"] < len(lines) and p["i"] not in mine and fits(p, lines[p["i"]])]
            asked = list(DENSITY)[min(_rank(density), _rank(layer.get("asked") or DEFAULT_DENSITY))]
            report(f"Chapter {label}: {len(state['changed'])} line(s) reworded since -- asking about "
                   f"{len(only)} line(s), {len(state['kept'])} event(s) kept.")
        else:
            dialogue = {i for i, line in enumerate(lines) if _is_dialogue(line)}
            batches = [list(range(s, min(s + BATCH_LINES, len(lines)))) for s in range(0, len(lines), BATCH_LINES)]
            batches = [b for b in batches if any(i in dialogue for i in b)]
            only, proposed, asked = None, [], density
        kept = state["kept"] if state["status"] in ("reworded", "below") else []
        if not batches:
            _write(vault_path, book_name, label, lines, select(lines, [], density, kept), proposed,
                   density=density, asked=asked)
            continue
        todo.append((label, lines, batches, only, kept, proposed, asked))
    total = sum(len(t[2]) for t in todo)
    workers = workers or llm.parallel_slots(model)
    report(f"Vocal events: {len(todo)} chapter(s), {total} batch(es) on {workers} worker(s); density {density}.",
           current=0, total=total)

    found = {t[0]: [] for t in todo}
    left = {t[0]: len(t[2]) for t in todo}
    failed, written, events, implied, done = set(), 0, 0, 0, 0
    cancelled = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_run_batch, t[1], batch, reasoning_effort, model, density, t[3]): t
                   for t in todo for batch in t[2]}
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                dropped = sum(1 for f in futures if f.cancel())
                report(f"Cancelled -- dropped {dropped} queued batch(es); finished chapters are kept.")
                cancelled = True
                break
            label, lines, _, _, kept, proposed, asked = futures[future]
            done += 1
            try:
                found[label].extend(future.result())
            except Exception as e:                  # one bad batch must not lose the run
                failed.add(label)
                report(f"[{done}/{total}] Chapter {label}: a batch failed ({e!r}) -- the chapter is left "
                       f"for the next run", current=done, total=total)
            left[label] -= 1
            if left[label] or label in failed:
                report(f"[{done}/{total}] Chapter {label}: batch done", current=done, total=total)
                continue
            chosen = select(lines, found[label], density, kept)
            _write(vault_path, book_name, label, lines, chosen, proposed + found[label], density=density, asked=asked)
            written += 1
            n_implied = sum(1 for c in chosen if c["source"] == "implied")
            events += len(chosen)
            implied += n_implied
            report(f"[{done}/{total}] Chapter {label}: {len(chosen)} event(s), {n_implied} implied "
                   f"({len(found[label])} proposed{f', {len(kept)} kept' if kept else ''})", current=done, total=total)
    report(f"Vocal events: {events} in {written} chapter(s), {implied} of them implied"
           + (f"; {reselected} chapter(s) re-picked for the new density" if reselected else "")
           + (f"; {len(failed)} chapter(s) failed and are left for the next run" if failed else "") + ".",
           phase="vocal_events_complete")
    return {"chapters": written, "events": events, "implied": implied, "reselected": reselected,
            "failed": sorted(failed), "cancelled": cancelled}

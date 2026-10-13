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
             previous or next line, and IMPLIED_PER_DIALOGUE_LINES dialogue
             lines per implied event in a chapter, strongest first.

A line that already carries an event (the rewrite pass's vocal-events
prompt, kept alongside this one) is skipped.

Resumable per chapter: the layer records a hash of the text it was computed
on; a chapter whose text changed since (re-chunked, a rewrite accepted) is
redone, and until then its events read as stale, never misplaced.
"""
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import fileio
import llm
import narration
import script_enhancement

PROMPT_TEMPLATE = llm.load_prompt("prompt_to_add_vocal_events")
BATCH_LINES = 60
CONTEXT_LINES = 3
# One implied event per this many dialogue lines of a chapter, at most.
IMPLIED_PER_DIALOGUE_LINES = 15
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


def budget(lines: list, batch: list) -> int:
    """Implied events this batch may propose: its share of the chapter's cap,
    at least one so a peak in a short batch is not ruled out up front (the
    chapter cap in select() is what binds). Told to the model as a number,
    because "rare" means little to it on its own -- it sees one batch, never
    the chapter, so it cannot judge a rate by itself."""
    dialogue = sum(1 for i in batch if _is_dialogue(lines[i]))
    return max(1, round(dialogue / IMPLIED_PER_DIALOGUE_LINES)) if dialogue else 0


def _prompt(lines: list, batch: list) -> str:
    before = list(range(max(0, batch[0] - CONTEXT_LINES), batch[0]))
    after = list(range(batch[-1] + 1, min(len(lines), batch[-1] + 1 + CONTEXT_LINES)))
    parts = []
    if before:
        parts.append("CONTEXT (read only):\n" + _format(lines, before) + "\n")
    parts.append(_format(lines, batch))
    if after:
        parts.append("\nCONTEXT (read only):\n" + _format(lines, after))
    events = "\n".join(f"{tag} -- {meaning}" for tag, meaning in script_enhancement.VOCAL_EVENT_MEANINGS.items())
    return (PROMPT_TEMPLATE.replace("{events}", events)
            .replace("{budget}", str(budget(lines, batch)))
            .replace("{per}", str(IMPLIED_PER_DIALOGUE_LINES))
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


def candidates(lines: list, batch: list, answers) -> list:
    """The model's answers that are usable at all, as
    [{"i", "tag", "source", "strength", "after"}]. Everything else is dropped:
    an index outside the batch, a narrator line, a line that already has an
    event, an unknown tag, words not found in the line."""
    allowed, out, taken = set(batch), [], set()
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


def select(lines: list, found: list) -> list:
    """Every narration event; implied ones strongest first, while the chapter's
    cap lasts, no event sits on the same speaker's neighbouring line, and the
    speaker has not had that sound yet in this chapter -- Zenith's first run
    gave one speaker three implied sighs in a chapter, 25 such repeats in all,
    which is exactly the habit the cap is meant to prevent."""
    dialogue = [i for i, line in enumerate(lines) if _is_dialogue(line)]
    cap = len(dialogue) // IMPLIED_PER_DIALOGUE_LINES
    chosen = {c["i"]: c for c in found if c["source"] == "narration"}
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
        if c["i"] in marked or key in used or any(j in marked for j in neighbours(c["i"])):
            continue
        chosen[c["i"]] = c
        marked.add(c["i"])
        used.add(key)
        cap -= 1
    return [chosen[i] for i in sorted(chosen)]


def _run_batch(lines, batch, reasoning_effort, model) -> list:
    answers = llm.chat_with_retry(
        _prompt(lines, batch), MAX_TOKENS, MAX_RETRIES, "vocal_events", llm.parse_json_array,
        reasoning_effort=reasoning_effort, **({"model": model} if model else {}),
    )
    if answers is None:
        # Writing the chapter without this batch would mark it done; leave it
        # for the next run instead.
        raise RuntimeError("every retry returned an unusable response")
    return candidates(lines, batch, answers)


def chapter_status(vault_path: Path, book_name: str, label: str) -> str:
    """"done", "stale" (its text changed since) or "missing"."""
    layer = script_enhancement.read_events_layer(vault_path, book_name, label)
    if not layer:
        return "missing"
    try:
        lines = base_lines(vault_path, book_name, label)
    except narration.ChapterNotReadyError:
        return "missing"
    return "done" if layer.get("source_sha") == source_sha(lines) else "stale"


def ends_on_event(text: str) -> bool:
    """A sound with no words after it: "Yes! (laugh)". This pass never writes
    one (insert() puts a tag BEFORE words); the Breeze rewrite prompt can. The
    review view marks them: the user hears a burst of noise at the end of some
    Breeze clips since events were added (2026-10-13), and a clip that ends on
    a sound is the case to rule in or out by ear."""
    match = _ENDS_ON_EVENT.search(text or "")
    return bool(match) and match.group(1).lower() in script_enhancement.VOCAL_EVENTS


def chapters(vault_path: Path, book_name: str, labels: list) -> list:
    """Per chapter, for the Vocal events list: {label, status ("done" |
    "stale" | "missing"), events, implied, at_end}. `at_end` counts lines
    Breeze reads ending on a sound, from either layer."""
    out = []
    for label in labels:
        row = {"label": label, "status": "missing", "events": 0, "implied": 0, "at_end": 0}
        out.append(row)
        layer = script_enhancement.read_events_layer(vault_path, book_name, label)
        try:
            lines = base_lines(vault_path, book_name, label)
        except narration.ChapterNotReadyError:
            continue
        if layer:
            row["status"] = "done" if layer.get("source_sha") == source_sha(lines) else "stale"
            lines, _ = script_enhancement.flatten(lines, layer)
        if row["status"] == "done":
            changes = layer.get("changes") or {}
            row["events"] = len(changes)
            row["implied"] = sum(1 for c in changes.values() if c.get("source") == "implied")
        row["at_end"] = sum(1 for line in lines if ends_on_event(line.get("text")))
    return out


def status(vault_path: Path, book_name: str, labels: list) -> dict:
    rows = chapters(vault_path, book_name, labels)
    counts = {"done": 0, "stale": 0, "missing": 0}
    for row in rows:
        counts[row["status"]] += 1
    return {**counts, "events": sum(r["events"] for r in rows), "implied": sum(r["implied"] for r in rows),
            "chapters": rows}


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


def _write(vault_path, book_name, label, lines, sha, chosen, proposed=()) -> None:
    """`proposed`: every usable answer, chosen or not -- kept so the selection
    rules can be re-applied or tuned later without asking the model again."""
    changes = {str(c["i"]): {"base_sha": script_enhancement._text_sha(lines[c["i"]].get("text")),
                             "before": lines[c["i"]].get("text"), "after": c["after"],
                             "speaker": lines[c["i"]].get("speaker"), "tag": c["tag"],
                             "source": c["source"], "strength": c["strength"]}
               for c in chosen}
    path = script_enhancement.events_layer_file(vault_path, book_name, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps({"label": label, "source_sha": sha, "changes": changes,
                                               "proposed": list(proposed)},
                                              indent=2, ensure_ascii=False))


def run(vault_path: Path, book_name: str, labels: list, progress_callback=None, cancel_event=None,
        reasoning_effort: str = "low", model: str = None, workers: int = None, force: bool = False) -> dict:
    """Add events to every chapter of `labels` that has none for its current
    text (all of them with `force`). A chapter is written only when every one
    of its batches answered, so a failed batch leaves the chapter for the
    next run. Returns {"chapters", "events", "implied", "failed", "cancelled"}."""
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    todo = []                                       # (label, lines, sha, batches)
    for label in labels:
        if not force and chapter_status(vault_path, book_name, label) == "done":
            continue
        try:
            lines = base_lines(vault_path, book_name, label)
        except narration.ChapterNotReadyError:
            continue
        dialogue = [i for i, line in enumerate(lines) if _is_dialogue(line)]
        if not dialogue:
            _write(vault_path, book_name, label, lines, source_sha(lines), [])
            continue
        batches = [list(range(s, min(s + BATCH_LINES, len(lines)))) for s in range(0, len(lines), BATCH_LINES)]
        batches = [b for b in batches if any(i in dialogue for i in b)]
        todo.append((label, lines, source_sha(lines), batches))
    total = sum(len(b) for _, _, _, b in todo)
    workers = workers or llm.parallel_slots(model)
    report(f"Vocal events: {len(todo)} chapter(s), {total} batch(es) on {workers} worker(s).", current=0, total=total)

    found = {label: [] for label, _, _, _ in todo}
    left = {label: len(b) for label, _, _, b in todo}
    failed, written, events, implied, done = set(), 0, 0, 0, 0
    cancelled = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_run_batch, lines, batch, reasoning_effort, model): (label, lines, sha)
                   for label, lines, sha, batches in todo for batch in batches}
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                dropped = sum(1 for f in futures if f.cancel())
                report(f"Cancelled -- dropped {dropped} queued batch(es); finished chapters are kept.")
                cancelled = True
                break
            label, lines, sha = futures[future]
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
            chosen = select(lines, found[label])
            _write(vault_path, book_name, label, lines, sha, chosen, found[label])
            written += 1
            n_implied = sum(1 for c in chosen if c["source"] == "implied")
            events += len(chosen)
            implied += n_implied
            report(f"[{done}/{total}] Chapter {label}: {len(chosen)} event(s), {n_implied} implied "
                   f"({len(found[label])} proposed)", current=done, total=total)
    report(f"Vocal events: {events} in {written} chapter(s), {implied} of them implied"
           + (f"; {len(failed)} chapter(s) failed and are left for the next run" if failed else "") + ".",
           phase="vocal_events_complete")
    return {"chapters": written, "events": events, "implied": implied, "failed": sorted(failed),
            "cancelled": cancelled}

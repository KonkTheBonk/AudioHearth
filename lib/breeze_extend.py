"""Extend to Breeze: give scripts chunked before Breeze existed their `direction`.

Breeze TTS 2 is directed per line in free text ("furious but controlled,
clipped") where Qwen picks one of 16 prerecorded emotion clips per sentence.
New chunking runs write both (prompt_to_run_on_chunk). A script chunked
before that has only the tags, and re-chunking it to get directions would
re-decide speakers and line boundaries -- everything resolved since, and the
narration keyed to it, would be at risk. So this pass fills `direction` and
nothing else:

  1. a DRAFT per line, mechanically from its sentence tags ("Tense, then
     thoughtful.") -- see draft_direction;
  2. one LLM call per batch of lines that reads the actual words and verifies,
     sharpens or corrects the draft (prompt_to_extend_script_direction).

The model answers {"i", "direction"} per line and that is all this writes:
an index outside the batch is dropped, and text, speaker, tags and line count
are never touched -- the same enforcement script_enhancement applies, for the
same reason (narration's unit index is positional). Each batch is written as
it finishes, under the script's path lock and only onto lines whose text is
still what the model saw, so a cancelled run keeps its work and resumes where
it stopped. A line the model skipped keeps its draft.

The Qwen narration hash ignores `direction` (narration._BREEZE_ONLY_FIELDS),
so filling it costs a Qwen-rendered book nothing.
"""
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import fileio
import llm
import validation
import vault

PROMPT_TEMPLATE = llm.load_prompt("prompt_to_extend_script_direction")
BATCH_LINES = 40
# A direction is ~15 words a line, but generation is mostly reasoning on this
# model (see llm.chat_with_retry) -- a ceiling, not a budget.
EXTEND_MAX_TOKENS = 16000
EXTEND_MAX_RETRIES = 2

# How each of the 16 tags reads as words: the draft's vocabulary.
TAG_DIRECTIONS = {
    "neutral": "natural and unhurried",
    "furious": "furious, barely controlled",
    "fearful": "frightened, breath short",
    "tense": "tense and urgent, voice kept low",
    "sad": "sad and subdued",
    "despairing": "despairing, hollow and drained",
    "tender": "tender and gentle",
    "joyful": "joyful and bright",
    "triumphant": "triumphant and proud",
    "pensive": "thoughtful and unhurried",
    "contemptuous": "contemptuous, cutting",
    "weary": "weary, worn out",
    "amused": "amused, a smile in the voice",
    "awe": "awed and hushed",
    "surprised": "surprised, quick",
    "sensual": "warm, low and intimate",
}


def _tags(line: dict) -> list:
    tags = line.get("sentence_emotions")
    if isinstance(tags, list) and tags:
        return [str(t) for t in tags]
    return [str(line.get("emotion") or "neutral")]


def draft_direction(line: dict) -> str:
    """The direction a line's tags imply, in words -- never "": an all-neutral
    line still gets one (an undirected line reads flat). Consecutive repeats
    collapse: tense, tense, pensive reads "Tense and urgent, voice kept low,
    then thoughtful and unhurried." """
    phrases = []
    for tag in _tags(line):
        phrase = TAG_DIRECTIONS.get(tag)
        if phrase and (not phrases or phrases[-1] != phrase):
            phrases.append(phrase)
    if not phrases:
        phrases = [TAG_DIRECTIONS["neutral"]]
    text = ", then ".join(phrases)
    return text[0].upper() + text[1:] + "."


def script_path(vault_path: Path, book_name: str, label: str) -> Path:
    return vault.book_dir(vault_path, book_name) / "script" / f"Chapter {label}.json"


def _read_lines(path: Path) -> list:
    try:
        lines = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return lines if isinstance(lines, list) else []


def _missing(lines: list) -> list:
    """Indices of spoken lines with no direction: no `direction` key, or "".
    "" used to count as done ("nothing to direct" -- chunking was told to
    leave most narration so), until the user heard those lines rendered as
    flat plain clones (2026-10-09). Narration now gives them a fallback
    direction, and this pass can give them their own."""
    return [i for i, line in enumerate(lines)
            if isinstance(line, dict) and (line.get("text") or "").strip()
            and not (line.get("direction") or "").strip()]


def status(vault_path: Path, book_name: str, labels: list) -> dict:
    """How much of the book still lacks directions. Takes the LIVE labels --
    a glob would count scripts stranded under old labels (see CLAUDE.md)."""
    chapters = lines_missing = lines_total = 0
    for label in labels:
        lines = _read_lines(script_path(vault_path, book_name, label))
        if not lines:
            continue
        missing = len(_missing(lines))
        lines_total += sum(1 for l in lines if isinstance(l, dict) and (l.get("text") or "").strip())
        lines_missing += missing
        chapters += 1 if missing else 0
    return {"chapters_missing": chapters, "lines_missing": lines_missing, "lines_total": lines_total}


def _format_batch(lines: list, batch: list) -> str:
    out = []
    for i in batch:
        line = lines[i]
        text = (line.get("text") or "").replace("\n", " ")
        out.append(f'{i}. [{line.get("speaker") or "NARRATOR"}] (tags: {", ".join(_tags(line))}) {text}\n'
                   f'    draft: {draft_direction(line)}')
    return "\n".join(out)


def _run_batch(lines: list, batch: list, reasoning_effort: str, model: str) -> dict:
    """One call for one batch -> {index: direction}. Every index of the batch
    gets an answer: the model's where it gave a valid one, the draft where it
    skipped or botched a line (counted, so the run can say how often). Raises
    when the call produced nothing usable, leaving the batch for a later run."""
    prompt = PROMPT_TEMPLATE.replace("{lines}", _format_batch(lines, batch))
    answers = llm.chat_with_retry(
        prompt, EXTEND_MAX_TOKENS, EXTEND_MAX_RETRIES, "extend_direction", llm.parse_json_array,
        reasoning_effort=reasoning_effort, **({"model": model} if model else {}),
    )
    if answers is None:
        # No usable answer at all. Writing every draft now would mark the
        # batch done and it would never be verified -- leave it for the next run.
        raise RuntimeError("every retry returned an unusable response")
    allowed, chosen = set(batch), {}
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        index, direction = answer.get("i"), answer.get("direction")
        # An index the model was never shown must not reach an unrelated line.
        if not isinstance(index, int) or index not in allowed:
            continue
        if not isinstance(direction, str) or not direction.strip() or validation.direction(direction):
            continue
        chosen[index] = " ".join(direction.split())
    drafted = [i for i in batch if i not in chosen]
    for i in drafted:
        chosen[i] = draft_direction(lines[i])
    return {"directions": chosen, "drafted": len(drafted)}


def _write_batch(path: Path, seen_text: dict, directions: dict) -> int:
    """Set `direction` on the batch's lines, re-reading the script under its
    lock and skipping any line whose text changed since the model saw it.
    Returns how many were written."""
    with fileio.path_lock(path):
        lines = _read_lines(path)
        written = 0
        for index, direction in directions.items():
            if index < len(lines) and isinstance(lines[index], dict) \
                    and lines[index].get("text") == seen_text[index]:
                lines[index]["direction"] = direction
                written += 1
        if written:
            fileio.atomic_write_text(path, json.dumps(lines, indent=2, ensure_ascii=False))
        return written


def extend_scripts(vault_path: Path, book_name: str, labels: list, progress_callback=None,
                   cancel_event=None, reasoning_effort: str = "low", model: str = None,
                   workers: int = None) -> dict:
    """Fill `direction` on every line of `labels`' scripts that lacks one.

    Returns {"lines": written, "drafted": kept the draft, "chapters": touched,
    "cancelled": bool}.
    """
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    jobs = []                                   # (path, lines snapshot, batch)
    for label in labels:
        path = script_path(vault_path, book_name, label)
        lines = _read_lines(path)
        missing = _missing(lines)
        for start in range(0, len(missing), BATCH_LINES):
            jobs.append((path, lines, missing[start:start + BATCH_LINES]))
    total_lines = sum(len(batch) for _, _, batch in jobs)
    workers = workers or llm.parallel_slots(model)
    report(f"{total_lines} line(s) without a direction in {len({str(p) for p, _, _ in jobs})} chapter(s); "
           f"{len(jobs)} batch(es) on {workers} worker(s).", current=0, total=len(jobs))
    if not jobs:
        return {"lines": 0, "drafted": 0, "chapters": 0, "cancelled": False}

    written = drafted = done = 0
    touched = set()
    cancelled = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_run_batch, lines, batch, reasoning_effort, model): (path, lines, batch)
                   for path, lines, batch in jobs}
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                dropped = sum(1 for f in futures if f.cancel())
                report(f"Cancelled -- dropped {dropped} queued batch(es); what was written is kept.")
                cancelled = True
                break
            path, lines, batch = futures[future]
            done += 1
            try:
                result = future.result()
            except Exception as e:                  # one bad batch must not lose the run
                report(f"[{done}/{len(jobs)}] {path.stem}: batch failed ({e!r}) -- left for the next run",
                       current=done, total=len(jobs))
                continue
            count = _write_batch(path, {i: lines[i].get("text") for i in batch}, result["directions"])
            written += count
            drafted += result["drafted"]
            touched.add(path.stem)
            report(f"[{done}/{len(jobs)}] {path.stem}: {count} direction(s)"
                   + (f", {result['drafted']} kept the draft" if result["drafted"] else ""),
                   current=done, total=len(jobs))
    report(f"Directions written: {written} line(s) in {len(touched)} chapter(s)"
           + (f"; {drafted} kept their mechanical draft (the model gave no usable answer)" if drafted else "")
           + ".", phase="extend_complete")
    return {"lines": written, "drafted": drafted, "chapters": len(touched), "cancelled": cancelled}

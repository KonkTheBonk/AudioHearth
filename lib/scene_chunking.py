import hashlib
import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import character_modeling
import fileio
import llm
import narrator_analysis
import pacing
import resource_monitor
import speaker_matching
import validation
import vault


def _print_event(event: dict) -> None:
    """Default progress_callback -- see character_modeling._print_event
    (same shape, kept as a local copy rather than reaching into another
    module's underscore-prefixed helper)."""
    print(event.get("message", ""))


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

_RUN_CHUNK_SYSTEM_PROMPT, _RUN_CHUNK_USER_TEMPLATE = (
    part.strip() for part in llm.load_prompt("prompt_to_run_on_chunk").split("---SEPARATOR---", 1)
)

# "A few lines of dialogue, or a single descriptive beat" per the plan.
CHUNK_TARGET_WORDS = 250
# Same lesson as character_modeling's CLUSTER_MAX_TOKENS: a generous ceiling
# costs nothing when the model finishes early. An initial 8000-token budget
# here made even a 321-word chunk fail repeatedly and need two rounds of
# splitting (confirmed directly) before succeeding -- not a genuine
# reliability problem, just an under-provisioned budget, same as B1's.
# Superseded by a real constraint though: this now runs against DEFAULT_MODEL
# (see llm.py), whose preset splits ctx-size=36864 across parallel=3 slots --
# n_ctx_slot=12288 tokens total (prompt+reasoning+completion), confirmed via
# server logs. A chunk's prompt (chunk text + character/tail context) is
# small (a few hundred tokens), so there's still plenty of room for a
# generous completion budget -- just not 124000 anymore, since the whole
# request has to fit in 12288.
#
# In practice this "rarely, if ever" turned out wrong: real runs show many
# calls landing at exactly this ceiling (150-170s+ each), with periodic
# forced splits -- reasoning-length variance eating the completion budget
# on some chunks, the same documented behavior as EXTRACT_MAX_TOKENS.
# That justification is now stale and is kept only to explain the value:
# raising it was refused because 10000 was "already close to DEFAULT_MODEL's
# hard 12288-token n_ctx_slot ceiling." DEFAULT_MODEL's slot has since been
# 50176 and is now 100096 (see llm.py's measured VRAM model), so the ceiling
# that argument rests on is gone -- the cap outlived its reason, which is the
# failure mode the presets were just resized to avoid.
#
# There is now real room to raise this. The case for doing so: reasoning
# length is not a function of the input, so a fixed completion cap does not
# bound a cost, it just chooses which fraction of the reasoning-length
# distribution fails. Left at 10000 for now only so that a change here is
# not confounded with the thinking-mode comparison in progress.
# Measured with thinking on, against a 100,096-token slot: the prompt is
# 500-1,000 tokens plus ~3,000 cached, so ~96k of the slot goes unused while
# calls die at this ceiling. Successful chunks land at 7.7k-9.0k -- right
# against the old 10,000 -- and anything whose reasoning runs longer is cut
# off mid-JSON, fails to parse, and gets split in half and redone.
#
# 32,000 gives reasoning ~3.5x the room a successful chunk needs while still
# bounding a runaway: at the observed ~85 tok/s a call that burns the whole
# budget takes about six minutes and is then split, rather than ten-plus.
# Splitting is the expensive outcome -- it re-runs both halves -- so trading
# a longer worst case for far fewer splits is the right direction.
CHUNK_MAX_TOKENS = 32000
# Retry once at full size, then split -- was 2. A chunk that fails once at
# this size is not obviously more likely to succeed identically retried at
# the exact same size than it is to just need splitting; the second retry
# was pure wasted time (another 150s+ call) on the confirmed-slow path,
# and cutting it roughly halves the worst-case time a single dense chunk
# can stall a unit for (confirmed live: one unit stalled well behind its
# parallel siblings, most likely this exact mechanism).
CHUNK_RETRIES_BEFORE_SPLIT = 1
ROLLING_TAIL_LINES = 3
# Chunking's worker count is the preset's configured slot count, read from
# the server per run (llm.parallel_slots) -- a server-config fact, not live
# VRAM (see llm.py on why free-VRAM math is wrong once slots are resident).


# Some sources (confirmed on Brightblade: 44 blank lines across a ~1M-char
# book) separate paragraphs with a single newline instead of a blank line,
# which makes a plain text.split("\n\n") return one giant "paragraph" per
# chapter -- too big to fit CHUNK_MAX_TOKENS and, worse, unsplittable by
# run_chunk's own "\n\n" fallback, so every chunk in the book failed with
# "cannot split a single-paragraph chunk further". Any blank-line paragraph
# bigger than this gets further split on single newlines, which is a no-op
# for normally-formatted books (their blank-line paragraphs are already
# well under this size).
_MAX_PARAGRAPH_CHARS = 4000


def _split_paragraphs(text: str) -> list:
    paragraphs = [p for p in text.split("\n\n") if p.strip()]
    result = []
    for p in paragraphs:
        if len(p) > _MAX_PARAGRAPH_CHARS:
            result.extend(sub for sub in p.split("\n") if sub.strip())
        else:
            result.append(p)
    return result


def split_into_chunks(text: str, target_words: int = CHUNK_TARGET_WORDS) -> list:
    """Group consecutive paragraphs into small chunks of at least target_words.

    Mirrors character_modeling.merge_short_chapters's shape but splitting
    instead of merging: paragraphs accumulate into a chunk until it reaches
    the target, then a new chunk starts. A trailing remainder that never
    reaches the threshold is appended to the previous chunk rather than left
    too small on its own.
    """
    paragraphs = _split_paragraphs(text)
    if not paragraphs:
        return []

    chunks = []
    current = []
    current_words = 0
    for para in paragraphs:
        current.append(para)
        current_words += len(para.split())
        if current_words >= target_words:
            chunks.append("\n\n".join(current))
            current = []
            current_words = 0

    if current:
        if chunks:
            chunks[-1] = chunks[-1] + "\n\n" + "\n\n".join(current)
        else:
            chunks.append("\n\n".join(current))

    return chunks


def _character_context(characters: list, chapter_label: str) -> str:
    """Two lists: full profiles for this chapter's cast, then names only for
    everyone else in the book.

    Scoping strictly to `chapters_present` keeps the prompt small and the
    model's attention on the current scene, and that remains the primary
    list. But it made a character Phase A failed to record in a scene
    *unnameable* -- the model was not ignoring them, it had never been told
    they exist. Measured on a real run: the label THE TINY FORM is Seneschal,
    who was absent from that chapter's list, so there was no correct answer
    available and the line went unresolved to a generic voice.

    The second list is deliberately name-and-aliases only. It exists so a
    character can be *recognised*, which needs their names; it is not there
    to describe them, which is what the first list is for. That keeps the
    cost of carrying the whole roster low, and it holds the ordering the
    prompt asks for -- match within the scene first, widen only on a miss.
    """
    # One shared classifier, so the chunker and speaker matching cannot drift
    # on what counts as a name -- see speaker_matching.classify_aliases and
    # issue #20 for why the distinction matters.
    split = speaker_matching.classify_aliases(characters)

    def entry(c, full):
        buckets = split.get(c.get("name")) or {"names": [], "descriptors": []}
        parts = f"- {c.get('name')}"
        if buckets["names"]:
            parts += f" (also called: {', '.join(buckets['names'])})"
        if buckets["descriptors"]:
            parts += f" [described as: {', '.join(buckets['descriptors'])}]"
        if full:
            parts += f": {c.get('voice_description', 'unknown')}"
        return parts

    present, elsewhere = [], []
    for c in characters:
        (present if chapter_label in (c.get("chapters_present") or []) else elsewhere).append(c)

    blocks = []
    blocks.append("IN THIS CHAPTER:\n" + ("\n".join(entry(c, True) for c in present)
                                          if present else "(none recorded)"))
    if elsewhere:
        blocks.append("ELSEWHERE IN THIS BOOK (names only -- use if and only if none of the "
                      "above fits):\n" + "\n".join(entry(c, False) for c in elsewhere))
    return "\n\n".join(blocks)


def _tail_context(rolling_tail: list) -> str:
    if not rolling_tail:
        return "(start of chapter -- no previous lines)"
    return "\n".join(f'{line["speaker"]}: "{line["text"]}" [{line.get("emotion", "neutral")}]' for line in rolling_tail)


def run_chunk(
    chunk_text: str, characters: list, chapter_label: str, rolling_tail: list, model: str = None,
    progress_callback=None, reasoning_effort: str = "none", narration: str = None,
) -> list:
    """Resolve one chunk into a list of {speaker, text, emotion} lines.

    Falls back to splitting the chunk in half and retrying each half on
    repeated failure -- a generous max_tokens already prevents most token-
    budget-truncation failures (see character_modeling's CLUSTER_MAX_TOKENS
    lesson), so this is a rare last resort now, not the first line of
    defense. In practice this still triggers often enough to be a real time
    cost -- see CHUNK_MAX_TOKENS's comment.

    `model` overrides llm.DEFAULT_MODEL (e.g. to point at a different
    router alias for a benchmark comparison) -- omit it for normal runs.

    `reasoning_effort` defaults to "none", not "low" -- found live that
    "low" isn't actually a low ceiling on this server: a real run against a
    fresh book failed on every single chunk, the model spending its entire
    completion budget on reasoning and leaving nothing for the actual JSON
    (confirmed directly by reproducing the exact same call outside the job
    and inspecting the raw, truncated response). Retesting with
    reasoning_effort="none" against the same input reliably produced
    complete, valid output in a third of the time. Overridable per call --
    see the web UI's per-step thinking toggle.
    """
    context = (
        f"KNOWN CHARACTERS IN THIS CHAPTER:\n{_character_context(characters, chapter_label)}\n\n"
        f"PREVIOUS LINES (for continuity):\n{_tail_context(rolling_tail)}"
    )
    if narration:
        # The Narrator treated as a character (narrator_analysis): how this
        # chapter is narrated. None -- the toggle off -- is the old prompt.
        context = f"{narration}\n\n{context}"
    prompt = _RUN_CHUNK_USER_TEMPLATE.replace("{context}", context).replace("{chunk}", chunk_text)
    chat_kwargs = {"reasoning_effort": reasoning_effort, "system": _RUN_CHUNK_SYSTEM_PROMPT, "progress_callback": progress_callback}
    if model:
        chat_kwargs["model"] = model
    # Validate before accepting. A response can parse perfectly and still have
    # dropped a speech -- measured on a real run, 13 of 58 units were missing
    # runs of 10 to 29 consecutive prose words, entire lines of dialogue gone
    # from the finished script. Nothing downstream can detect that; the audio
    # simply lacks them. See issue #17.
    #
    # `best` keeps the most recent structurally-valid payload so a chunk whose
    # coverage never satisfies the check still yields its lines rather than
    # being lost entirely. Returning nothing would trade a partial line for
    # the whole passage, which is the worse failure.
    best = {}

    def _parse(response):
        payload = llm.parse_json_array(response)
        if payload is None:
            return None
        problems = validation.chunk_lines(payload, chunk_text)
        if not problems:
            _drop_bad_directions(payload, progress_callback)
            return payload
        best.setdefault("payload", payload)
        message = f"chunk: rejected a response -- {problems[0]}"
        print(f"  {message}")
        if progress_callback:
            progress_callback({"message": message, "validation_failure": True})
        return None

    result = llm.chat_with_retry(
        prompt, CHUNK_MAX_TOKENS, CHUNK_RETRIES_BEFORE_SPLIT, "chunk", _parse, **chat_kwargs
    )
    if result is not None:
        return result

    # Every retry failed on the whole chunk -- split it and try each half
    # independently, so a single dense chunk doesn't lose the whole passage.
    paragraphs = _split_paragraphs(chunk_text)
    if len(paragraphs) < 2:
        # Nothing left to split. Prefer a payload that failed validation over
        # no payload at all: a chunk with a gap still narrates most of the
        # passage, whereas [] silently removes all of it.
        salvage = best.get("payload")
        message = (f"chunk: cannot split further ({len(chunk_text)} chars) -- "
                   + (f"keeping the best of {len(salvage)} line(s) despite failing validation"
                      if salvage else "no usable response, this passage will be MISSING"))
        print(f"  {message}")
        if progress_callback:
            progress_callback({"message": message, "chunk_lost": not salvage})
        if salvage:
            _drop_bad_directions(salvage, progress_callback)
        return salvage or []
    mid = len(paragraphs) // 2
    message = f"chunk: splitting in half after repeated failure ({len(paragraphs)} paragraphs)"
    print(f"  {message}")
    if progress_callback:
        progress_callback({"message": message})
    first = run_chunk("\n\n".join(paragraphs[:mid]), characters, chapter_label, rolling_tail, model, progress_callback, reasoning_effort)
    new_tail = first[-ROLLING_TAIL_LINES:] if first else rolling_tail
    second = run_chunk("\n\n".join(paragraphs[mid:]), characters, chapter_label, new_tail, model, progress_callback, reasoning_effort)
    return first + second


def _drop_bad_directions(lines: list, progress_callback=None) -> None:
    """Remove a Breeze `direction` that fails validation, in place.

    Dropped rather than retried: the text, speakers and emotion tags are what
    a chunk call is for, and a whole passage re-asked over one rambling stage
    direction costs a call to fix something the "Extend to Breeze" pass fills
    in later anyway.
    """
    for i, line in enumerate(lines):
        problems = validation.direction(line.get("direction"))
        if problems:
            line.pop("direction", None)
            message = f"chunk: dropped line {i}'s direction -- {problems[0]}"
            print(f"  {message}")
            if progress_callback:
                progress_callback({"message": message})


def run_chapter_chunks(
    text: str, unit: dict, characters: list, model: str = None, progress_callback=None, cancel_event=None,
    reasoning_effort: str = "none", narration: str = None,
) -> list:
    """Resolve one extraction unit's chunks in order, sequentially -- each
    chunk's prompt gets the previous chunk's already-resolved tail, so
    continuity (who's speaking, tonal consistency) carries across chunk
    boundaries instead of every chunk being an independent guess.

    `cancel_event`, when set, stops before starting the next chunk -- the
    in-flight one (if any) still finishes, since it can't be interrupted
    from the client side once sent.
    """
    label = unit["label"]
    chunk_texts = split_into_chunks(text[unit["start"]:unit["end"]])
    resolved = []
    rolling_tail = []
    complete = True
    for i, chunk_text in enumerate(chunk_texts, 1):
        if cancel_event is not None and cancel_event.is_set():
            if progress_callback:
                progress_callback({"message": f"Chapter {label}: cancelled at chunk {i}/{len(chunk_texts)} "
                                              f"-- discarding this unit, it will be redone on resume"})
            complete = False
            break
        message = f"Chapter {label}: chunk {i}/{len(chunk_texts)}"
        print(f"  {message}")
        if progress_callback:
            # `done`: chunks finished, for the job bar's in-flight fraction --
            # this event is sent as chunk i STARTS.
            progress_callback({"message": message, "current": i, "total": len(chunk_texts), "unit": label,
                               "done": i - 1})
        lines = run_chunk(chunk_text, characters, label, rolling_tail, model, progress_callback, reasoning_effort,
                          narration=narration)
        resolved.extend(lines)
        if lines:
            rolling_tail = lines[-ROLLING_TAIL_LINES:]
    return resolved, complete


def _script_path(script_dir: Path, label: str) -> Path:
    return script_dir / f"Chapter {label}.json"


def _script_hash_path(script_dir: Path, label: str) -> Path:
    return script_dir / f"Chapter {label}.json.hash"


def _unit_done(script_dir: Path, label: str, unit_text: str) -> bool:
    """Same hash-checked resumability convention as character_modeling's
    Phase A (see `.done.json`) -- a unit already scripted and still matching
    its current text span is skipped, not silently redone.

    Also validates the existing output is actually on the current schema
    (has the per-line `emotion` field narration.py's _read_script requires
    on at least one line -- NOT specifically lines[0], which a bare
    chapter-title line like "Chapter Eleven" legitimately never carries
    even in a fully current, correctly-chunked file; checking lines[0]
    alone produced a false positive on exactly that case, confirmed live)
    -- a hash-only check would otherwise trust stale pre-emotion-schema
    output forever once its source text stops changing.
    """
    hash_path = _script_hash_path(script_dir, label)
    script_path = _script_path(script_dir, label)
    if not hash_path.is_file() or not script_path.is_file():
        return False
    if hash_path.read_text(encoding="utf-8").strip() != _hash_text(unit_text):
        return False
    try:
        lines = json.loads(script_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    return bool(lines) and any("emotion" in line for line in lines)


def phase_4_status(text: str, chapters: list, vault_path: Path, book_name: str) -> list:
    """Per-unit resumability status (read-only) -- see
    character_modeling.phase_a_status, same convention. `line_count` (the
    number of scripted speaker/text lines actually on disk for a done
    unit) is included so the web UI can show real visual feedback of
    what's there -- found live that a bare done/pending list wasn't enough
    for the user to tell what had actually been produced, especially after
    a page reload or server restart with no other record of the run.
    """
    units = character_modeling.merge_short_chapters(chapters, text=text)
    script_dir = vault.book_dir(vault_path, book_name) / "script"
    result = []
    for unit in units:
        label = unit["label"]
        unit_text = text[unit["start"]:unit["end"]]
        done = _unit_done(script_dir, label, unit_text)
        entry = {"unit": label, "status": "done" if done else "pending", "line_count": None}
        if done:
            try:
                entry["line_count"] = len(json.loads(_script_path(script_dir, label).read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                pass  # marker says done but the script itself is unreadable -- report status honestly, just without a count
        result.append(entry)
    return result


def resolve_script_path(vault_path: Path, book_name: str, label: str):
    """Safe path to one unit's script JSON, or None.

    `label` arrives from a query param, so the same traversal guard the
    audio-serving endpoints use applies here: resolve, then require the
    result to still sit inside script/.
    """
    root = (vault.book_dir(vault_path, book_name) / "script").resolve()
    candidate = (root / f"Chapter {label}.json").resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


def reset_chapter_chunking(vault_path: Path, book_name: str, label: str) -> dict:
    """Delete ONE unit's scene-chunking output so it re-chunks on the next
    run, leaving every other unit's work intact.

    The whole-book reset is too blunt for the common case: one unit came out
    badly (a mis-attributed speaker, a scene the model garbled) and wants a
    retry, possibly with thinking enabled, without paying to redo the other
    sixty. Removing the .json and its .hash marker is exactly what makes
    run_phase_4 treat that unit as pending again.
    """
    script_dir = vault.book_dir(vault_path, book_name) / "script"
    removed = []
    for suffix in (".json", ".json.hash"):
        path = script_dir / f"Chapter {label}{suffix}"
        if path.is_file():
            path.unlink()
            removed.append(path.name)
    return {"label": label, "removed": removed}


def reset_chunking(vault_path: Path, book_name: str) -> None:
    """Deletes every scene-chunking output for one book (<book>/script/'s
    per-unit .json scripts + their .hash markers) -- the equivalent of
    character_modeling.reset_book for this stage. Leaves everything
    upstream (chapters, characters.json) untouched.
    """
    script_dir = vault.book_dir(vault_path, book_name) / "script"
    if script_dir.exists():
        shutil.rmtree(script_dir)


def run_phase_4(
    text: str, chapters: list, characters: list, vault_path: Path, book_name: str,
    progress_callback=_print_event, skip_existing: bool = True, cancel_event=None,
    reasoning_effort: str = "none", model: str = None, workers: int = None,
) -> dict:
    """Scene chunking across a whole book.

    Uses the exact same extraction units as Phase A (merge_short_chapters)
    so unit labels line up with characters.json's `chapters_present` values
    -- otherwise the per-chapter character context would never match. Units
    run in parallel, one per DEFAULT_MODEL slot; chunks *within* a unit run
    sequentially (see run_chapter_chunks) so the rolling-tail context is
    real. Writes <book>/script/Chapter <label>.json per unit and returns
    {label: resolved_lines}.

    `progress_callback` -- see character_modeling.run_phase_a's docstring.
    `skip_existing`/`cancel_event` -- same resumability/cancellation
    convention as character_modeling.run_phase_a: a unit's output is
    trusted only if a hash of its current text span matches what's
    recorded, and a running unit's own in-flight chunk finishes before a
    cancellation actually stops anything (see run_chapter_chunks).
    """
    resource_monitor.ensure_tts_not_loaded()
    units = character_modeling.merge_short_chapters(chapters, text=text)
    # Caller's choice wins; otherwise the slot count of the preset this run
    # actually uses, asked of the server. A fixed default used to leave a
    # 5-slot preset running 3 workers. See issue #15.
    workers = workers or llm.parallel_slots(model)

    script_dir = vault.book_dir(vault_path, book_name) / "script"
    script_dir.mkdir(parents=True, exist_ok=True)
    results = {}

    pending = []
    for unit in units:
        label = unit["label"]
        unit_text = text[unit["start"]:unit["end"]]
        if skip_existing and _unit_done(script_dir, label, unit_text):
            results[label] = json.loads(_script_path(script_dir, label).read_text(encoding="utf-8"))
        else:
            pending.append(unit)

    skipped = len(units) - len(pending)
    progress_callback({
        "message": f"Running scene chunking across {len(units)} extraction unit(s) with {workers} parallel worker(s)"
                    f"{f' ({skipped} already done, skipped)' if skipped else ''}...",
        # `skipped`: the baseline the job bar measures from (jobs.js).
        "current": skipped, "total": len(units), "skipped": skipped,
    })

    def process(unit):
        label = unit["label"]
        unit_text = text[unit["start"]:unit["end"]]
        narration = narrator_analysis.chunking_context(vault_path, book_name, characters, label, unit_text)
        lines, complete = run_chapter_chunks(
            text, unit, characters, model=model, progress_callback=progress_callback, cancel_event=cancel_event,
            reasoning_effort=reasoning_effort, narration=narration[0] if narration else None,
        )
        # A cancelled unit is DISCARDED, never written. The write below stores
        # the script together with a hash of the source span, and _unit_done
        # accepts any script whose hash matches and whose lines carry an
        # `emotion` -- all of which a half-finished unit satisfies. So writing
        # a partial unit marks a truncated chapter as permanently done and
        # resume skips it: most of a chapter silently missing from the book,
        # with a green tick against it. Losing the in-flight work is the cheap
        # outcome; the unit is simply redone on resume.
        if not complete:
            return label, None
        # Record which lines open a paragraph in the source, while the source
        # span is still in hand. Assembly needs it to decide pause length, and
        # recovering it later means locating each line's text back in the book
        # -- which works, but only for lines a rewrite pass has not since
        # altered. Recording it here is exact.
        pacing.annotate_paragraph_breaks(lines, unit_text)
        # Tag the line opening each source chapter inside this unit. Never
        # narrated and never hashed, but it is what lets export place an m4b
        # marker at the book's own chapter rather than at whichever extraction
        # unit happened to contain it.
        pacing.mark_chapter_starts(lines, unit, chapters, text)
        fileio.atomic_write_text(_script_path(script_dir, label), json.dumps(lines, indent=2, ensure_ascii=False))
        fileio.atomic_write_text(_script_hash_path(script_dir, label), _hash_text(unit_text))
        if narration:
            # Its narrator lines are directed for this narration already: the
            # narrator-directions pass need not redo them.
            narrator_analysis.record_directed(vault_path, book_name, label, narration[1])
        return label, lines

    start = time.monotonic()
    completed = skipped
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_unit = {}
        for unit in pending:
            if cancel_event is not None and cancel_event.is_set():
                progress_callback({"message": "Scene chunking cancelled -- not submitting further units."})
                break
            future_to_unit[executor.submit(process, unit)] = unit
        for future in as_completed(future_to_unit):
            fallback_label = future_to_unit[future]["label"]
            try:
                label, lines = future.result()
            except Exception as e:
                completed += 1
                progress_callback({
                    "message": f"[{completed}/{len(units)}] Chapter {fallback_label}: failed ({e!r})",
                    "current": completed, "total": len(units), "unit_done": fallback_label,
                })
                results[fallback_label] = []
                continue
            if lines is None:      # cancelled mid-unit: discarded, not written
                progress_callback({"unit_done": fallback_label})
                continue
            completed += 1
            results[label] = lines
            elapsed = time.monotonic() - start
            progress_callback({
                "message": f"[{completed}/{len(units)}] Chapter {label}: {len(lines)} line(s) ({elapsed:.0f}s elapsed total)",
                "current": completed, "total": len(units), "unit_done": label,
            })

    elapsed_total = time.monotonic() - start
    progress_callback({
        "phase": "chunking_complete",
        "message": f"Scene chunking finished: {len(units)} unit(s) in {elapsed_total:.0f}s ({skipped} skipped)",
        "elapsed_s": round(elapsed_total, 1), "units": len(units), "skipped": skipped,
    })
    return results

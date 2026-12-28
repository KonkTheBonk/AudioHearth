import hashlib
import json
import re
import shutil
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path

import cast_proposals
import characters_store
import fileio
import errlog
import generic_cast
import llm
import paragraphs
import resource_monitor
import speaker_matching
import validation
import voice_paths
import vault
from speaker_matching import GENERIC_ALIASES

EXTRACT_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_extract_characters")
CLUSTER_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_cluster_aliases")
CONSOLIDATE_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_consolidate_character")

# The served model's reasoning length for this task is highly variable run
# to run, same issue already hit and fixed for chapter detection -- observed
# directly here too: a 4096-token budget was exhausted entirely on 15k+
# characters of reasoning with zero final content, on a call that succeeds
# fine other times. Generous budget + retry rather than one "safe" number.
# CAP: this is the TOTAL slot budget (prompt + reasoning + completion), not
# just a client-side cap. `ctx-size` in the llama.cpp preset is divided by
# `parallel`, so the number that matters is n_ctx_slot, confirmed in the
# server's own load line rather than inferred.
#
# Was a real, unrecoverable failure: on the "5 Workers" preset (100000/5 =
# 20000 per slot), a long unit's prompt reached ~18.4k of prefill -- unit
# text plus the known_characters index, which grows with every book added to
# a series -- leaving under 2k for a 9000-token completion. 5 units failed
# at any retry count. The oversized units were originally
# blamed on merge_short_chapters' trailing-merge, which only enforces a
# *minimum* unit size. Re-measured since, that is not the main cause:
# _split_oversized_chapter below splits on "\n\n", and in a book whose
# paragraphs are single "\n" that yields a median of 2 candidate cut points
# per chapter, both sitting at the chapter's own edges -- so an oversized
# chapter comes back as one enormous piece plus a scrap (measured: 117
# pieces, 50 still over the cap, largest 12,922 words, 43 of them zero-word).
# The trailing merge can nudge a unit past the cap; it cannot produce a 3.2x
# one. See issue #10 -- unfixed because changing unit boundaries orphans
# every existing script and rendered clip.
#
# DEFAULT_MODEL now points at a 3-worker preset with n_ctx_slot=50176, which
# clears the worst observed unit (~30k needed) with real margin. Raising the
# completion budget below is safe within that.
# Values that mean "no information", not a decision. Used when merging a
# re-consolidated profile over an existing entry: a real value already on
# disk must never be replaced by one of these.
_NO_INFO = (None, "", "unknown", "Unknown", [])

EXTRACT_MAX_TOKENS = 16000
EXTRACT_MAX_RETRIES = 3
# Phase A's worker count is the preset's configured slot count, read from the
# server per run (llm.parallel_slots) -- a server-config fact, not something
# to derive from live VRAM. All of a model's slots are pre-allocated in one
# shot at load time, so a live-free-VRAM computation done *after* the model's
# already loaded just sees however little is left over and badly undercounts
# (confirmed directly: it computed exactly 1 worker here once the model was
# resident, serializing what should've been real concurrent slots down to one
# thread).

# Chapters shorter than this get merged with their neighbors before
# extraction -- a lone 232-word Prologue doesn't give the model enough to
# work with (verified: it missed that an unnamed character gets a real name
# much later in the book, though that specific case needs the rolling
# character index below, not just more local context).
MIN_EXTRACTION_WORDS = 2000

# Chapters/sections larger than this get *split* before extraction -- the
# other half of the same budget problem MIN_EXTRACTION_WORDS solves, and
# the gap this project's own plan flagged as "not yet hit in practice"
# before it was: extract_chapter_characters sends a unit's whole text in
# one call, no internal re-chunking (unlike scene_chunking, which already
# breaks a unit into ~250-word pieces regardless of unit size) -- so a
# genuinely large unit blows DEFAULT_MODEL's 12288-token-per-slot budget on
# the chapter text alone, before any prompt overhead, reasoning, or
# completion. Confirmed directly: a real PDF with no detectable chapter
# headings fell back to ~100-page (~27,500-word) sections (see
# chapters.FALLBACK_PAGES_PER_CHAPTER) and Phase A failed outright
# ("context exceeded") on one. 4000 is a comfortable margin under the
# theoretical ~9400-word absolute ceiling (12288 tokens / ~1.3 tokens per
# word), leaving real room for reasoning -- this task's reasoning length is
# already documented as highly variable run to run (see EXTRACT_MAX_TOKENS).
# Bounds how much text one extraction unit may hold. Measured against this
# project's real chapters -- 67 of them, median 5,916 words, p75 7,752,
# p90 10,304 -- a 4,000-word cap (the previous value) split 75% of all
# chapters mid-scene, cutting a character's introduction away from their
# description, which is exactly what Phase A has to read together. At 10,000
# that drops to 10%.
#
# 4,000 was a context-budget number from when a slot held 12,288 tokens. A
# slot now holds 60,160-100,096 (see llm.py's measured VRAM model), so the
# budget stopped being the binding constraint. Affordability worst case, ten
# books into a series: 10,000 words (~13,300 tokens) + the rolling character
# index projected at ~14,000 + EXTRACT_MAX_TOKENS 16,000 = ~43,900 of a
# 60,160 slot, leaving real room for reasoning.
#
# Changing this moves every unit boundary, and a unit label names a folder of
# character notes, a script, a narration manifest and a rendered wav. There is
# deliberately no compatibility shim for books chunked under an older value:
# one algorithm, and a book that predates it gets re-detected and re-rendered.
MAX_EXTRACTION_WORDS = 10000

# A generous max_tokens ceiling costs nothing when the model finishes early
# -- confirmed directly: a 124000-token ceiling on a real 107-note book used
# only ~12.5k tokens (well within the server's actual 32768 ctx-size) and
# produced correct clusters, finish_reason "stop". The earlier 8000-token
# ceiling that produced 0 clusters after every retry wasn't a genuine
# reliability problem, just too small a budget for this task.
CLUSTER_MAX_TOKENS = 124000
CLUSTER_MAX_RETRIES = 3
CONSOLIDATE_MAX_TOKENS = 124000
CONSOLIDATE_MAX_RETRIES = 3

_UNSAFE_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')


def _safe_filename(name: str) -> str:
    return _UNSAFE_FILENAME_CHARS.sub("_", name).strip() or "unknown"


def _print_event(event: dict) -> None:
    """Default progress_callback -- prints just the human-readable line, so
    main.py's CLI output is visually unchanged from before structured
    events existed. A caller that wants the rest of an event's fields
    (current/total/tok_s/phase-boundary summaries) passes its own callback.
    """
    print(event.get("message", ""))


def _clean_aliases(aliases: list, name: str = None) -> list:
    """Drop bare pronouns/generic honorifics from an aliases list (the same
    GENERIC_ALIASES stoplist speaker_matching.py already uses for matching
    -- reused here, not a new list, so both stay in sync). These provide no
    identifying information ("he, him") and shouldn't be written into
    characters.json as if they were real aliases -- confirmed as a real,
    visible problem on a real cast (nearly every character showed "he, him"
    or "she, her" as if it were a distinguishing alias).
    """
    if not aliases:
        return []
    seen = set()
    cleaned = []
    for alias in aliases:
        if not alias or not alias.strip():
            continue
        if alias.strip().lower() in GENERIC_ALIASES:
            continue
        if alias == name:
            continue
        if alias in seen:
            continue
        seen.add(alias)
        cleaned.append(alias)
    return cleaned


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _split_oversized_chapter(chapter: dict, text: str, max_words: int,
                             paragraph_sep: str) -> list:
    """Split one chapter's span into pieces of at most ~max_words, snapped to
    paragraph boundaries (same technique as chapters.detect_fixed_size_chapters's
    fallback splitter). Split pieces get a fractional `index` (6 -> 6.01,
    6.02, ...) so unit_label() stays unique per piece downstream -- nothing
    else does arithmetic on `index`/`chapter_indices`, just str()s them.

    `paragraph_sep` is how THIS book separates paragraphs, from
    paragraphs.separator(). Required, with no default, because the default it
    used to have -- a blank line -- was the bug: on a book whose paragraphs
    are single newlines, "\n\n" marks chapter boundaries instead, leaving a
    median of two candidate cut points per chapter, both at the chapter's own
    edges. Every checkpoint then snapped to the same terminal mark and the
    chapter came back as one enormous piece plus a scrap (issue #10).
    """
    span_text = text[chapter["start"]:chapter["end"]]
    blocks = span_text.split(paragraph_sep)
    marks = []  # (offset within span, cumulative words before this paragraph)
    offset = 0
    cumulative = 0
    for para in blocks:
        marks.append((offset, cumulative))
        cumulative += len(para.split())
        offset += len(para) + len(paragraph_sep)
    total_words = cumulative

    cut_offsets = [0]
    checkpoint = max_words
    while checkpoint < total_words:
        closest_offset, _ = min(marks, key=lambda m: abs(m[1] - checkpoint))
        if closest_offset > cut_offsets[-1]:
            cut_offsets.append(closest_offset)
        checkpoint += max_words

    pieces = []
    for i, start_off in enumerate(cut_offsets):
        end_off = cut_offsets[i + 1] if i + 1 < len(cut_offsets) else len(span_text)
        abs_start = chapter["start"] + start_off
        abs_end = chapter["start"] + end_off
        piece = {
            "index": chapter["index"] + (i + 1) / 100,
            "start": abs_start,
            "end": abs_end,
            "heading": f"{chapter['heading']} (part {i + 1})",
            "word_count": len(text[abs_start:abs_end].split()),
        }
        # Carry the volume tag through the split, but only when the source
        # chapter actually had one -- a single-volume project's pieces must
        # stay byte-identical to what they were before volumes existed.
        if "volume" in chapter:
            piece["volume"] = chapter["volume"]
        if chapter.get(SKIP_KEY):
            piece[SKIP_KEY] = True
        if i == 0 and chapter.get(UNIT_START_KEY):
            piece[UNIT_START_KEY] = True
        pieces.append(piece)
    return pieces


def volume_prefix(volume: int) -> str:
    """The label prefix for one book of a series: "Book 2 ".

    Spelled out rather than "B2 " because it is user-facing -- it names
    chapter folders, script files and every row in the chapter list.
    """
    return f"Book {volume} "


def strip_volume_prefix(label: str) -> str:
    """'Book 2 3.01' -> '3.01'. Unprefixed labels come back unchanged.

    Accepts the legacy "B2 " form too, so a project labelled before the
    prefix was spelled out can still be read and migrated.
    """
    return re.sub(r"^(?:Book |B)\d+ ", "", label or "")


def _chapter_volume(chapter: dict) -> int:
    """Which book a chapter belongs to. Absent means 1: a project ingested
    before series support existed is volume 1 by definition, and never needs
    its chapters.json rewritten to say so."""
    return chapter.get("volume") or 1


# A chapter the reader has already read or heard elsewhere carries
# `"skip": true` in chapters.json (set on the Import step) and is left out of
# every later step -- which all build their work from merge_short_chapters.
SKIP_KEY = "skip"

# A chapter that must open a new extraction unit (chapters.json, set by the
# crawl's append when the book's last unit already has work done). Without it
# a trailing group under min_words merges BACKWARDS, so one new web-serial
# chapter turned the finished "Book 1 43-44" into "43-45" and every artifact of
# that unit -- notes, script, narration, rewrites -- had to be redone.
UNIT_START_KEY = "unit_start"


def merge_short_chapters(
    chapters: list, min_words: int = MIN_EXTRACTION_WORDS,
    max_words: int = MAX_EXTRACTION_WORDS, text: str = None,
    include_skipped: bool = False,
) -> list:
    """Group consecutive chapters into extraction units of at least min_words
    (and, when `text` is given, split any chapter over max_words first --
    see MAX_EXTRACTION_WORDS).

    A trailing group that never reaches the threshold is merged into the
    previous unit rather than left as its own too-small unit. Each returned
    unit carries `chapter_indices` (the original chapter numbers it spans)
    alongside the usual start/end/heading/word_count.

    `text` is optional (default None, skipping the oversized-split) purely
    so this stays a drop-in change for any caller that hasn't been updated
    to pass it yet -- every real caller in this codebase has `text` in
    scope and should pass it.

    Skipped chapters (SKIP_KEY) are grouped like any other and only then
    taken out, so a unit that touches none of them keeps its label whatever
    the reader skips -- grouping without them would re-cut every unit after
    the first skipped chapter. A unit made only of skipped chapters is
    dropped; one that mixes both is cut down to its kept runs, never bridged
    across a skipped chapter, because a unit's text is its start..end span.
    `include_skipped=True` returns the grouping as if nothing were skipped,
    for code that must reach the artifacts of a hidden unit too.
    """
    if not chapters:
        return []

    if text is not None:
        # Detecting the separator means splitting the whole book text, and this
        # function runs at request time in a dozen places (status polls
        # included), so it is computed at most once per call and only when
        # there is actually an oversized chapter to split.
        detected = None

        def separator():
            nonlocal detected
            if detected is None:
                detected = paragraphs.separator(text)
            return detected

        expanded = []
        for chapter in chapters:
            if chapter["word_count"] > max_words:
                expanded.extend(_split_oversized_chapter(
                    chapter, text, max_words, paragraph_sep=separator()))
            else:
                expanded.append(chapter)
        chapters = expanded

    # Grouping runs strictly WITHIN one volume. A unit that spanned two books
    # would make the export split impossible, and -- worse -- appending a book
    # would retroactively change the previous book's last unit: its trailing
    # group currently merges backwards, so a new volume's opening chapters
    # would spill into it and relabel it. That relabel silently invalidates
    # that unit's .done.json, its script + .hash, its narration manifest, and
    # every chapters_present reference to it (scene_chunking filters
    # characters by exactly that string), while the stale folders linger
    # forever because only reset_book deletes them.
    #
    # With no "volume" key anywhere this is a single group and the logic below
    # is byte-for-byte the original -- single-book projects are unaffected.
    # Presence of a volume tag, NOT how many volumes there are. Keying off the
    # count meant removing a book silently re-labelled the survivor: with one
    # volume left the project stopped being "multi-volume", every label lost
    # its prefix, and all 28 of the remaining book's scripts, notes and
    # manifests were orphaned in place. Found live.
    #
    # A project that never had volumes has no `volume` key at all and still
    # gets bare labels, so pre-series books are byte-for-byte unchanged --
    # which was the original intent of the count check.
    multi_volume = any("volume" in c for c in chapters)

    units = []
    for volume, run in groupby(chapters, key=_chapter_volume):
        run_units = []
        # A UNIT_START_KEY mark cuts the volume into segments grouped on their
        # own, like volumes are: a trailing group never merges backwards across
        # a mark. With no mark this is one segment, byte-for-byte as before.
        for segment in _unit_segments(list(run)):
            run_units.extend(_group_segment(segment, min_words, max_words))

        # The label is stamped here and nowhere else: this is the only place
        # that sees every chapter at once, so it is the only place that can
        # know whether the project has more than one volume and therefore
        # needs the disambiguating prefix.
        if not include_skipped:
            run_units = [kept for unit in run_units for kept in _without_skipped(unit)]
        for unit in run_units:
            del unit["_members"]
            unit["volume"] = volume
            bare = unit_label(unit["chapter_indices"])
            unit["label"] = (volume_prefix(volume) + bare) if multi_volume else bare
        units.extend(run_units)

    return units


def _unit_segments(run: list) -> list:
    """`run` cut before every chapter marked UNIT_START_KEY (a mark on the
    first chapter changes nothing)."""
    segments = []
    for chapter in run:
        if not segments or chapter.get(UNIT_START_KEY):
            segments.append([])
        segments[-1].append(chapter)
    return segments


def _group_segment(run: list, min_words: int, max_words: int) -> list:
    """merge_short_chapters' grouping of one volume segment, unlabelled."""
    current = None
    run_units = []
    for chapter in run:
        # Never carry a unit past max_words. The loop below emits
        # as soon as it reaches min_words, so a piece just under the cap
        # merged with a small neighbour lands over it -- measured as 41 of
        # 95 units, worst 1.49x, after the split itself was fixed. Closing
        # a unit slightly under min_words costs some LLM efficiency;
        # exceeding max_words cost unrecoverable Phase A failures, so the
        # cap wins when the two conflict.
        if (current is not None
                and current["word_count"] + chapter["word_count"] > max_words):
            run_units.append(current)
            current = None
        if current is None:
            current = {
                "start": chapter["start"],
                "end": chapter["end"],
                "heading": chapter["heading"],
                "word_count": chapter["word_count"],
                "chapter_indices": [chapter["index"]],
                "_members": [chapter],
            }
        else:
            current["end"] = chapter["end"]
            current["heading"] += f" + {chapter['heading']}"
            current["word_count"] += chapter["word_count"]
            current["chapter_indices"].append(chapter["index"])
            current["_members"].append(chapter)

        if current["word_count"] >= min_words:
            run_units.append(current)
            current = None

    if current is not None:
        over_cap = (run_units
                    and run_units[-1]["word_count"] + current["word_count"] > max_words)
        if run_units and not over_cap:
            prev = run_units[-1]
            prev["end"] = current["end"]
            prev["heading"] += f" + {current['heading']}"
            prev["word_count"] += current["word_count"]
            prev["chapter_indices"].extend(current["chapter_indices"])
            prev["_members"].extend(current["_members"])
        else:
            # A volume (or a segment after a unit_start mark) too short to
            # reach min_words on its own stays its own undersized unit rather
            # than being absorbed backwards -- absorbing it would merge two
            # books into one unit, or reopen a finished one. A trailing
            # group that would push the previous unit over max_words is
            # kept separate for the same reason.
            run_units.append(current)
    return run_units


def _without_skipped(unit: dict) -> list:
    """`unit` itself when none of its chapters is skipped, else one unit per
    run of kept chapters (none when every chapter is skipped)."""
    members = unit["_members"]
    if not any(m.get(SKIP_KEY) for m in members):
        return [unit]
    pieces, run = [], []
    for member in members + [None]:
        if member is not None and not member.get(SKIP_KEY):
            run.append(member)
            continue
        if run:
            pieces.append({
                "start": run[0]["start"],
                "end": run[-1]["end"],
                "heading": " + ".join(m["heading"] for m in run),
                "word_count": sum(m["word_count"] for m in run),
                "chapter_indices": [m["index"] for m in run],
                "_members": run,
            })
        run = []
    return pieces


def is_skipped(chapter: dict) -> bool:
    return bool(chapter.get(SKIP_KEY))


def _chapter_key(chapter: dict) -> tuple:
    return (_chapter_volume(chapter), chapter["index"])


def with_skipped(chapters: list, keys) -> list:
    """`chapters` with exactly the (volume, index) pairs in `keys` skipped.
    The key is absent, not false, on a kept chapter, so a book that never
    skips anything keeps a byte-identical chapters.json."""
    keys = {(int(v), i) for v, i in keys}
    out = []
    for chapter in chapters:
        chapter = {k: v for k, v in chapter.items() if k != SKIP_KEY}
        if _chapter_key(chapter) in keys:
            chapter[SKIP_KEY] = True
        out.append(chapter)
    return out


def carry_skips(old: list, new: list) -> list:
    """Re-detection writes a fresh chapter list: keep the reader's skips, and
    the UNIT_START_KEY marks that hold finished units' labels, on the chapters
    that are still there -- same book, number and heading."""
    def key(c):
        return (*_chapter_key(c), c.get("heading"))
    flags = {}
    for c in old:
        for flag in (SKIP_KEY, UNIT_START_KEY):
            if c.get(flag):
                flags.setdefault(key(c), {})[flag] = True
    return [{**c, **flags[key(c)]} if key(c) in flags else c for c in new]


def units_by_volume(units: list) -> dict:
    """{volume: [unit, ...]} -- what export slices on."""
    grouped = {}
    for unit in units:
        grouped.setdefault(unit.get("volume", 1), []).append(unit)
    return grouped


def unit_label(chapter_indices: list) -> str:
    if len(chapter_indices) == 1:
        return str(chapter_indices[0])
    return f"{chapter_indices[0]}-{chapter_indices[-1]}"




def extract_chapter_characters(
    chapter_text: str, known_characters: str = "(none yet)", progress_callback=None, reasoning_effort: str = "low",
    model: str = None,
) -> list:
    """Ask the local LLM for the character list of one chapter/extraction unit.

    Retries on an unparseable/empty response (the model's reasoning length
    for this task varies wildly run to run, sometimes exhausting the whole
    token budget with no final content -- same issue already hit and fixed
    for chapter detection) and on API errors (the server can reject a
    request outright, e.g. "Context size has been exceeded" when several
    parallel requests -- each reasoning heavily, plus a growing
    known_characters list -- collectively exceed the server's configured
    context budget; observed directly during testing, and without this
    catch it crashed the *entire* multi-chapter run, not just one unit).
    Returns None if every attempt fails (distinct from [], which means the
    unit really has no characters) so the caller can avoid marking a failed
    unit complete. Never raises.
    """
    prompt = EXTRACT_PROMPT_TEMPLATE.replace("{chapter_text}", chapter_text).replace(
        "{known_characters}", known_characters
    )
    def _parse(response):
        payload = llm.parse_json_array(response)
        if payload is None:
            return None
        problems = validation.extracted_characters(payload)
        if problems:
            message = f"  extract: rejected a response -- {problems[0]}"
            print(message)
            if progress_callback:
                progress_callback({"message": message, "validation_failure": True})
            return None
        return payload

    result = llm.chat_with_retry(
        prompt, EXTRACT_MAX_TOKENS, EXTRACT_MAX_RETRIES, "extract", _parse,
        reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        model=model or llm.DEFAULT_MODEL,
    )
    # None (every attempt failed) is returned as-is rather than flattened to
    # [], because run_phase_a MUST be able to tell it apart from a unit that
    # genuinely contains no characters -- see the marker logic there. Getting
    # this wrong cached 5 failed units as "done with 0 characters", which then
    # skipped them on every later run, including the one that fixed the
    # underlying cause.
    return result


def _is_real_character(character: dict) -> bool:
    """Filter for extract_chapter_characters' raw output: drop anonymous
    walk-on figures the model couldn't find a real name for. A character
    literally named "Unknown" (or empty) carries no identifying information
    at all -- confirmed as a real problem on a real cast (dozens of
    separate "Unknown" entries, each a different anonymous person from a
    different scene, none mergeable by Phase B since they share nothing but
    the placeholder name). The prompt itself now also asks not to invent
    these in the first place; this is the safety net for when it still does.
    """
    if not isinstance(character, dict):
        return False
    name = (character.get("name") or "").strip()
    return bool(name) and name.lower() != "unknown"


def write_character_note(vault_path: Path, book_name: str, chapter_label: str, character: dict) -> Path:
    """Write one character's note for one extraction unit: <vault>/<book>/Chapter <label>/<Character>.md"""
    folder = vault.book_dir(vault_path, book_name) / f"Chapter {chapter_label}"
    folder.mkdir(parents=True, exist_ok=True)
    name = character.get("name", "unknown")
    note_path = folder / f"{_safe_filename(name)}.md"

    aliases = _clean_aliases(character.get("aliases") or [name], name)
    frontmatter = (
        "---\n"
        f"character: {json.dumps(name, ensure_ascii=False)}\n"
        f"chapter: {json.dumps(chapter_label, ensure_ascii=False)}\n"
        f"book: {json.dumps(book_name, ensure_ascii=False)}\n"
        f"aliases: {json.dumps(aliases, ensure_ascii=False)}\n"
        f"age: {json.dumps(character.get('age', 'unknown'), ensure_ascii=False)}\n"
        f"sex: {json.dumps(character.get('sex', 'unknown'), ensure_ascii=False)}\n"
        f"voice_description: {json.dumps(character.get('voice_description', 'unknown'), ensure_ascii=False)}\n"
        f"accent: {json.dumps(validation.normalize_accent(character.get('accent')), ensure_ascii=False)}\n"
        "---\n\n"
    )
    body = (character.get("evolving_traits") or "").strip()
    fileio.atomic_write_text(note_path, frontmatter + body + "\n")
    return note_path


def _index_path(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / "Characters.md"


def _rolling_entry(character: dict) -> str:
    name = character.get("name", "unknown")
    other_aliases = [a for a in (character.get("aliases") or []) if a != name]
    alias_part = f" (aliases: {', '.join(other_aliases)})" if other_aliases else ""
    voice = character.get("voice_description", "unknown")
    return f"- [[{name}]]{alias_part} -- {voice}"


def _seen_path(vault_path: Path, book_name: str) -> Path:
    """{index name: [volumes it was extracted in]} beside Characters.md (#14)."""
    return vault.book_dir(vault_path, book_name) / "Characters.seen.json"


def _record_seen(vault_path: Path, book_name: str, characters: list, volume) -> None:
    path = _seen_path(vault_path, book_name)
    try:
        seen = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        seen = {}
    changed = False
    for c in characters:
        if isinstance(c, dict) and c.get("name"):
            volumes = seen.setdefault(c["name"], [])
            if volume not in volumes:
                volumes.append(volume)
                changed = True
    if changed:
        fileio.atomic_write_text(path, json.dumps(seen, indent=1, ensure_ascii=False))


def update_character_index(vault_path: Path, book_name: str, characters: list, volume: int = None) -> None:
    """Append newly-discovered characters to <book>/Characters.md.

    A single root-level file, wiki-linking each character's most recent
    note, that also serves as the source for the rolling `known_characters`
    context injected into later extraction calls -- deliberately kept to
    one compact line per character (name, aliases, voice) so it doesn't add
    much to any one prompt's context even for a large cast. Dedup here is
    exact-name-only, on purpose: recognizing that a *newly-named* character
    is the same as an earlier entry under a different name is what the
    prompt's own known-characters instruction is for (folding old names
    into the new entry's aliases) -- final cross-name merging is Phase B's
    job, this index is just context, not a source of truth.
    """
    path = _index_path(vault_path, book_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else ["# Characters"]
    known_names = {
        line.split("[[", 1)[1].split("]]", 1)[0] for line in existing_lines if "[[" in line
    }

    new_lines = []
    for c in characters:
        if not (isinstance(c, dict) and c.get("name")) or c["name"] in known_names:
            continue
        known_names.add(c["name"])  # also dedup within this same batch, not just against the file
        new_lines.append(_rolling_entry(c))

    if new_lines:
        fileio.atomic_write_text(path, "\n".join(existing_lines + new_lines) + "\n")
    if volume is not None:
        _record_seen(vault_path, book_name, characters, volume)


def main_cast_names(vault_path: Path, book_name: str) -> set:
    """Normalized names and aliases of the established main cast (characters.json,
    voice_mode "main" or not tiered yet): carried into every book's index."""
    path = vault.book_dir(vault_path, book_name) / "characters.json"
    try:
        cast = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        return set()
    names = set()
    for c in cast if isinstance(cast, list) else []:
        if isinstance(c, dict) and c.get("voice_mode") in (None, "main"):
            names.update(validation.normalized_name(n) for n in [c.get("name"), *(c.get("aliases") or [])] if n)
    return names


def read_character_index(vault_path: Path, book_name: str, volume: int = None, main_cast: set = None) -> str:
    """The known-characters list a Phase A call gets. With `volume` (a series,
    #14): only characters seen in that book or the ones beside it, the main
    cast from any book, and entries with no record (made before it was kept).
    It was every character of every book: ~7k tokens by book 5, ~14k by book
    10, and hundreds of long-gone candidates the model is invited to fold a
    new character into -- a wrong merge costs a voice, a missed link is caught
    by Phase B. In a one-book project every entry is book 1: nothing changes."""
    path = _index_path(vault_path, book_name)
    if not path.exists():
        return "(none yet)"
    body = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("- ")]
    if volume is not None:
        try:
            seen = json.loads(_seen_path(vault_path, book_name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = {}
        main_cast = main_cast or set()

        def near(line):
            name = line.split("[[", 1)[1].split("]]", 1)[0] if "[[" in line else ""
            volumes = seen.get(name)
            if not volumes or validation.normalized_name(name) in main_cast:
                return True
            return any(isinstance(v, int) and abs(v - volume) <= 1 for v in volumes)
        body = [line for line in body if near(line)]
    return "\n".join(body) if body else "(none yet)"


def _phase_a_marker_path(vault_path: Path, book_name: str, label: str) -> Path:
    return vault.book_dir(vault_path, book_name) / f"Chapter {label}" / ".done.json"


def _phase_a_unit_done(vault_path: Path, book_name: str, label: str, unit_text: str) -> bool:
    """A unit counts as done only if its marker exists *and* the hash of its
    current text span still matches what was recorded -- not just presence.
    A stale/mismatched marker (source text changed, or a previous write was
    interrupted) is treated the same as no marker at all: redo it.
    """
    marker = _phase_a_marker_path(vault_path, book_name, label)
    if not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    return data.get("input_hash") == _hash_text(unit_text)


def _write_phase_a_marker(vault_path: Path, book_name: str, label: str, unit_text: str, n_characters: int) -> None:
    marker = _phase_a_marker_path(vault_path, book_name, label)
    marker.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(marker, json.dumps({
        "input_hash": _hash_text(unit_text),
        "completed_at": _now_iso(),
        "characters_found": n_characters,
    }, indent=2))


def phase_a_status(text: str, chapters: list, vault_path: Path, book_name: str) -> list:
    """Per-unit resumability status (read-only) -- the exact same units and
    hash check run_phase_a itself uses, exposed for the web UI's
    "found existing data, resume?" view (see PROJECT_PLAN.md's crash-
    recovery notes) without needing to actually run anything.
    """
    units = merge_short_chapters(chapters, text=text)
    result = []
    for unit in units:
        label = unit["label"]
        unit_text = text[unit["start"]:unit["end"]]
        status = "done" if _phase_a_unit_done(vault_path, book_name, label, unit_text) else "pending"
        result.append({"unit": label, "status": status})
    return result


def cast_note_issues(vault_path: Path, book_name: str, orphans_only: bool = False) -> list:
    """Reconcile characters.json against Characters/*.md. [] means consistent.

    Phase B2 writes both from the same consolidated profile, so they are 1:1
    by construction -- see validation.cast_notes for what each direction of
    divergence means and why an orphan note is the more dangerous of the two.

    Cheap (two directory reads, no LLM) and worth running after any pass that
    touches the cast: the rot it detects accumulated silently across three
    labelling generations because nothing ever compared the two.
    """
    book_dir = vault.book_dir(vault_path, book_name)
    characters_path = book_dir / "characters.json"
    if not characters_path.is_file():
        return []
    try:
        characters = json.loads(characters_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return [f"characters.json is unreadable: {e}"]
    if not isinstance(characters, list):
        return [f"characters.json holds {type(characters).__name__}, not a list"]
    notes_dir = book_dir / "Characters"
    stems = [p.stem for p in notes_dir.glob("*.md")] if notes_dir.is_dir() else []
    # Auto-assigned fallback stubs are exempt: resolve_orphan_speakers mints
    # them WITHOUT a note by design -- they are walk-on labels routed to a
    # generic archetype voice, never consolidated identities. Reporting them
    # was worse than noise, because the report names a specific cause ("carried
    # forward from an earlier run") that is false for them: they were created
    # by the run the user just triggered. Found live -- one press of
    # "Auto-assign fallback voices" produced 23 of these.
    #
    # Identified the same way /api/characters/unresolved-speakers identifies
    # them: archetype-voiced, never enriched, and owning no consolidated page.
    exempt = [NARRATOR_NAME]
    for c in characters:
        if not isinstance(c, dict):
            continue
        name = c.get("name") or ""
        if (c.get("voice_mode") == "archetype" and not c.get("voice_description")
                and not (notes_dir / f"{_safe_filename(name)}.md").is_file()):
            exempt.append(name)
    return validation.cast_notes(
        [c.get("name") for c in characters if isinstance(c, dict)],
        stems, _safe_filename, exempt=tuple(exempt), return_orphans=orphans_only)


def orphan_pages(vault_path: Path, book_name: str) -> list:
    """The Characters/ pages no cast entry owns -- the ones cast_note_issues
    reports as resurrectable -- by their file stem."""
    found = cast_note_issues(vault_path, book_name, orphans_only=True)
    return found if all(isinstance(x, str) and not x.startswith("characters.json") for x in found) else []


MERGED_PAGES = ".merged"


def fold_into(vault_path: Path, book_name: str, kept: str, absorbed: list) -> dict:
    """Finish a merge where Phase B can see it: `absorbed` (cast names or page
    stems) are now `kept`.

    A merge used to rewrite characters.json only. The absorbed characters'
    Characters/ pages stayed, and so did their B1 clusters -- so the next
    extraction found the page by the cluster's name and put the character back
    beside the one it was merged into (seen 2026-10-09: "Ronald" beside
    "Ronald Donald Mac"). Here every absorbed cluster's notes join the kept
    character's cluster (one cluster, named `kept`, which B2 consolidates again
    under the established name), and the absorbed pages move to
    Characters/.merged/ -- set aside, never deleted.

    Returns {"clusters_folded": N, "pages_set_aside": [stems]}.
    """
    book = vault.book_dir(vault_path, book_name)
    absorbed = [a for a in absorbed if a and a != kept]
    stems = {_safe_filename(a) for a in absorbed} | set(absorbed)
    folded = 0
    path = _clusters_checkpoint_path(vault_path, book_name)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = None
        clusters = (data or {}).get("clusters")
        if isinstance(clusters, list):
            label = lambda c: c.get("profile_name") or c.get("canonical_name")
            target = next((c for c in clusters if label(c) == kept), None)
            moving = [c for c in clusters if c is not target
                      and (label(c) in stems or c.get("canonical_name") in stems
                           or _safe_filename(label(c) or "") in stems)]
            if moving:
                if target is None:
                    target = moving.pop(0)
                    folded += 1
                for c in moving:
                    target["members"] = sorted(set(target.get("members") or []) | set(c.get("members") or []))
                    clusters.remove(c)
                    folded += 1
                target["canonical_name"] = target["profile_name"] = kept
                fileio.atomic_write_text(path, json.dumps(data, indent=2))
    aside = []
    pages = book / "Characters"
    for stem in sorted(stems):
        page = pages / f"{stem}.md"
        if stem != _safe_filename(kept) and page.is_file():
            dest = pages / MERGED_PAGES / f"{stem}.md"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest = dest.with_name(f"{stem}.{int(time.time())}.md")
            page.rename(dest)
            aside.append(stem)
    return {"clusters_folded": folded, "pages_set_aside": aside}


VOICE_FIELDS = ("voice_seed", "voice_mode", "archetype", "breeze")


def adopt_voice(kept: dict, others: list, book_name: str = None):
    """A merge keeps one character; when it has no voice of its own, it takes
    the first voiced absorbed character's (in place: seed, Breeze design and
    seed, mode, archetype) and this returns that character's name, so the
    caller can adopt its voice folder too (voice_packs.import_pack). None
    when nothing is adopted. The voice's name is part of every narrated
    chunk's hash, so the adopted voice re-renders the kept character's lines
    -- the UI says so before the merge."""
    if has_voice(kept, book_name):
        return None
    donor = next((o for o in others if o.get("name") and o.get("name") != kept.get("name")
                  and has_voice(o, book_name)), None)
    if donor is None:
        return None
    for key in VOICE_FIELDS:
        if key in donor:
            kept[key] = json.loads(json.dumps(donor[key]))
    return donor["name"]


def _notes_by_member_hash(characters_dir: Path) -> dict:
    """{member_notes_hash: path} over the consolidated pages on disk.

    Identifies a page by its CONTENT rather than its name. That is what makes a
    rename recoverable on a vault written before `profile_name` was recorded:
    the hash covers exactly the member notes one cluster holds, and it is the
    same evidence the skip check already trusts to decide a page is still valid.
    """
    index = {}
    if not characters_dir.is_dir():
        return index
    for path in sorted(characters_dir.glob("*.md")):
        parsed = _parse_final_note(path)
        if parsed and parsed.get("member_notes_hash"):
            index.setdefault(parsed["member_notes_hash"], path)
    return index


def _find_cluster_note(characters_dir: Path, cluster: dict, canonical_name: str,
                       member_notes: list, by_hash: dict = None):
    """This cluster's consolidated page, or None. NOT where a new one would go.

    B2 names the profile itself, independently of the cluster that produced it,
    so the page can be filed under a different name than the cluster's. Measured
    on a clean 61-cluster run, four diverged:

        cluster 'Xiao'             -> page 'Madame Xiao'
        cluster 'Barabarattas'     -> page 'High Lord Barabarattas'
        cluster 'Jack Sanguis'     -> page 'Jax Sanguis'
        cluster 'Cai’Amanth a-Ull' -> page "Cai'Amanth a-Ull"   (curly -> straight)

    Keying the lookup on the cluster's name therefore missed, and missing is not
    a harmless miss: phase_b_status reported those four as `pending` forever on
    a finished cook, and skip_existing re-consolidated them on every subsequent
    run -- writing a second page under whatever name it picked that time. One
    person, two profiles, two voices. The same vault previously accumulated
    T'lek beside T’lek exactly this way.

    Resolution order, most trustworthy first:
      1. `profile_name`, recorded on the cluster by the run that wrote the page.
         Exact, and immune to any rename or normalisation the model applies.
      2. the cluster's canonical name -- the common case, where nothing diverged.
      3. a page whose member_notes_hash matches this cluster's members. Content,
         not name, so it recovers the divergence retroactively on checkpoints
         written before (1) existed, with no migration step.
    """
    recorded = cluster.get("profile_name")
    if recorded:
        path = characters_dir / f"{_safe_filename(recorded)}.md"
        if path.is_file():
            return path
    path = characters_dir / f"{_safe_filename(canonical_name)}.md"
    if path.is_file():
        return path
    if by_hash:
        return by_hash.get(_hash_notes(member_notes))
    return None


def _notes_by_links(characters_dir: Path) -> dict:
    """{frozenset of "Chapter <label>/<character>": page path}.

    A consolidated page ends with an "Appears in" list of wikilinks to the
    notes it was built from, which identifies it by CONTENT and survives both
    a rename and any change to how hashes are computed -- unlike
    member_notes_hash, which is exactly what cannot be trusted while those
    hashes are being rewritten.
    """
    index = {}
    for path in sorted(characters_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        links = frozenset(re.findall(r"^- \[\[(.+?)\]\]\s*$", text, flags=re.M))
        if links:
            index.setdefault(links, path)
    return index


def restamp_note_hashes(vault_path: Path, book_name: str) -> dict:
    """Recompute the Phase B checkpoints after a book's files MOVED.

    Only ever correct immediately after a pure relocation, where note content
    is provably unchanged and only paths differ -- callers must establish
    that, because this cannot: rewriting a hash marks work valid, and doing
    it over genuinely changed notes would mark stale clustering as current.

    Needed because `note_path` used to be hashed absolutely, so every
    checkpoint written before `_note_identity` existed is keyed to wherever
    the book sat at the time. Without this a relocation, or a restore to a
    different directory, silently discards the whole of Phase B.
    """
    notes = read_character_notes(vault_path, book_name)
    checkpoint = _clusters_checkpoint_path(vault_path, book_name)
    if not notes or not checkpoint.is_file():
        return {"clusters": False, "pages": [], "unmatched": []}
    data = json.loads(checkpoint.read_text(encoding="utf-8"))
    clusters = data.get("clusters") or []

    # Refuse if the note set no longer covers the membership indices -- that
    # means notes were added or removed, not moved, and the checkpoint is
    # genuinely stale rather than merely relocated.
    used = [i for c in clusters for i in c.get("members", [])]
    if used and max(used) >= len(notes):
        raise ValueError(
            f"the checkpoint references note {max(used)} but only {len(notes)} are on disk -- "
            f"the note set changed, so this is not a relocation and Phase B is genuinely stale.")

    data["notes_hash"] = _hash_notes(notes)
    fileio.atomic_write_text(checkpoint, json.dumps(data, indent=2, ensure_ascii=False))

    characters_dir = vault.book_dir(vault_path, book_name) / "Characters"
    by_hash = _notes_by_member_hash(characters_dir)
    # Hash matching cannot work here -- the pages still carry the OLD hashes
    # while this computes new ones -- so a page renamed by the model, with no
    # `profile_name` recorded (checkpoints written before that existed have
    # none), would be missed and its whole consolidation redone. The links
    # identify it regardless.
    by_links = _notes_by_links(characters_dir)
    restamped, unmatched = [], []
    for cluster in clusters:
        member_notes = [notes[i] for i in cluster.get("members", []) if 0 <= i < len(notes)]
        if not member_notes:
            continue
        canonical = cluster.get("canonical_name") or cluster.get("name")
        wanted_links = frozenset(
            f"Chapter {n.get('chapter')}/{n.get('character')}" for n in member_notes)
        path = by_links.get(wanted_links) or _find_cluster_note(
            characters_dir, cluster, canonical, member_notes, by_hash=by_hash)
        if path is None or not path.is_file():
            unmatched.append(canonical)
            continue
        wanted = json.dumps(_hash_notes(member_notes), ensure_ascii=False)
        text = path.read_text(encoding="utf-8")
        if re.search(rf"^{re.escape(FALLBACK_MARK)}$", text, flags=re.M):
            continue                # never consolidated -- stamping it would mark it done
        replaced = re.sub(r"^member_notes_hash: .*$", f"member_notes_hash: {wanted}",
                          text, count=1, flags=re.M)
        if replaced != text:
            fileio.atomic_write_text(path, replaced)
            restamped.append(path.name)
    return {"clusters": True, "pages": restamped, "unmatched": unmatched}


def phase_b_status(vault_path: Path, book_name: str) -> dict:
    """Resumability status (read-only) for Phase B -- B1 checkpoint validity
    plus per-character B2 status. Returns
    {"b1": "done"|"stale"|"pending", "characters": [{"character", "status"}]}.
    """
    notes = read_character_notes(vault_path, book_name)
    if not notes:
        return {"b1": "pending", "characters": []}

    clusters = _load_clusters_checkpoint(vault_path, book_name, notes)
    if clusters is None:
        b1_status = "stale" if _clusters_checkpoint_path(vault_path, book_name).is_file() else "pending"
        return {"b1": b1_status, "characters": []}

    # Same repair run_phase_b applies, on this function's own throwaway copy of
    # the checkpoint (read-only: nothing is written back). Without it the status
    # would under-report the cast by exactly the notes B1 dropped, and the
    # recovered characters would show as "done" by omission rather than as the
    # "pending" consolidations they really are.
    repair_cluster_coverage(clusters, notes)

    characters_dir = vault.book_dir(vault_path, book_name) / "Characters"
    by_hash = _notes_by_member_hash(characters_dir)
    result = []
    for cluster in clusters:
        member_notes = [notes[i] for i in cluster.get("members", []) if 0 <= i < len(notes)]
        if not member_notes:
            continue
        canonical_name = cluster.get("canonical_name") or member_notes[0].get("character", "unknown")
        existing_path = _find_cluster_note(characters_dir, cluster, canonical_name, member_notes, by_hash)
        status = "pending"
        existing = None
        if existing_path is not None:
            existing = _parse_final_note(existing_path)
            if existing and existing.get("member_notes_hash") == _hash_notes(member_notes):
                status = "done"
            else:
                status = "stale"
        # Report the name the page is actually FILED under, not the cluster's.
        # They are the same for all but a handful, and where they differ the
        # page's name is the one the rest of the app uses.
        result.append({"character": (existing or {}).get("name") or canonical_name,
                       "status": status})
    return {"b1": "done", "characters": result}


def reset_book(vault_path: Path, book_name: str) -> None:
    """Deletes every artifact a character-extraction run produces for one
    book: the per-unit `Chapter */` note folders (raw notes + `.done.json`
    markers), the B1 clustering checkpoint, the consolidated `Characters/`
    pages, the running character index, and `characters.json` itself
    (which also holds the enrichment fields, so there's nothing separate
    to clear for that). Leaves the book's source text/chapters and any
    scene-chunking output alone.

    Found live that `force=True` on run_phase_b (the existing "Start
    Fresh" path) *doesn't* actually cover this: it only clears the B1
    checkpoint and `Characters/*.md`, never the per-unit `Chapter */`
    note folders Phase A writes to -- those aren't deleted by Phase A
    either (it only overwrites files for characters found on the current
    run, never removes stale ones from a previous run). A book that was
    ever extracted with a buggy prompt (e.g. the "Unknown"-flood bug)
    keeps leaking those stale per-unit notes into every later re-cluster,
    even after "Start Fresh" -- since `run_phase_b` globs every `*.md` in
    every `Chapter */` folder regardless of when it was written. This is
    the actual clean-slate path; skip_existing/force on run_phase_a/b are
    for resuming or redoing *processing*, not for discarding stale files
    on disk.
    """
    book_dir = vault.book_dir(vault_path, book_name)
    for chapter_dir in book_dir.glob("Chapter *"):
        shutil.rmtree(chapter_dir)
    characters_dir = book_dir / "Characters"
    if characters_dir.exists():
        shutil.rmtree(characters_dir)
    _clusters_checkpoint_path(vault_path, book_name).unlink(missing_ok=True)
    _index_path(vault_path, book_name).unlink(missing_ok=True)
    _seen_path(vault_path, book_name).unlink(missing_ok=True)
    (book_dir / "characters.json").unlink(missing_ok=True)
    # Proposals are about the cast just deleted.
    cast_proposals.path(vault_path, book_name).unlink(missing_ok=True)


NARRATOR_NAME = "Narrator"


def default_narrator_profile() -> dict:
    """The narrator is never extracted from the text (there's no chapter
    where they're a character), so unlike everyone else in the cast, there's
    nothing for Phase A/B or enrichment to derive a profile from -- this is
    a fixed, hand-picked baseline instead. Fully editable afterward through
    the same character-edit UI as any other cast member; this is just the
    starting point so a book is never left with no narrator at all.
    Pre-filled with every field voice_enrichment.REQUIRED_FIELDS expects
    and valid voice_instruct.py values, so it works with voice generation
    immediately, no separate enrichment pass needed.
    """
    return {
        "name": NARRATOR_NAME,
        "aliases": [],
        "age": "unknown",
        "sex": "male",
        "voice_description": "A neutral, calm, resonant narrating voice.",
        "character_arc": "",
        "chapters_present": [],
        "is_human": True,
        "age_bucket": "middle_aged",
        "age_number": 45,
        "pitch": "medium",
        "pitch_source": "default",
        "characteristics": ["resonant", "mellow"],
        "vocal_trait": None,
    }


def ensure_narrator(characters: list) -> tuple[list, bool]:
    """Pins a default Narrator entry at the front of `characters` if one
    (case-insensitive name match, in case a story happens to have an
    in-story character literally called "Narrator") isn't already present.
    Returns (possibly-modified list, whether an insert happened) so the
    caller can decide whether to persist the change -- this function itself
    never touches disk.
    """
    if any(c.get("name", "").strip().lower() == NARRATOR_NAME.lower() for c in characters):
        return characters, False
    return [default_narrator_profile()] + characters, True


def run_phase_a(
    text: str, chapters: list, book_name: str, vault_path: Path,
    progress_callback=_print_event, skip_existing: bool = True, cancel_event=None,
    reasoning_effort: str = "low", model: str = None, workers: int = None,
) -> dict:
    """Per-chapter character extraction: short chapters merged into larger
    extraction units, as many in parallel as the LLM pool has slots.

    Units start in book order, rolling: whenever one finishes, its newly
    found characters are merged into <book>/Characters.md and the next unit
    starts, with that file as its "known characters so far" -- a compromise
    between full parallelism (every chapter in a narrative vacuum) and full
    sequential processing (each chapter sees everything before it, ruled out
    elsewhere in this project for being too slow).

    `progress_callback` receives a structured event dict
    (`{"message", "current", "total", ...}`) -- defaults to a helper that
    just prints `message`, so the CLI's existing output is visually
    unchanged; a caller (e.g. the web backend) can pass something that
    pushes the whole event onto a queue for SSE streaming instead.

    `skip_existing` (default True): a unit already marked done (see
    `.done.json`, hash-checked against its current text span, not just
    presence) is skipped rather than re-extracted -- a strict improvement
    even for CLI re-runs, since there's no reason to want to silently redo
    already-done extraction by default. Pass False for a deliberate full
    redo of every unit.

    `cancel_event`, when given and set, stops starting units -- the ones in
    flight still finish (or raise, if the LLM was force-stopped), but no
    further unit starts. Whatever's done so far is left in place and
    correctly resumable later, exactly like an ungraceful kill would be.

    Returns {unit_label: [note paths]}.
    """
    resource_monitor.ensure_tts_not_loaded()
    units = merge_short_chapters(chapters, text=text)

    # Quarantine notes belonging to labels that no longer exist, before
    # anything reads them. Phase A only ever writes, and read_character_notes
    # globs "Chapter *", so a folder from an older labelling scheme is
    # indistinguishable from a live one and its characters get counted twice.
    #
    # Not a hypothetical: after the volume prefix was spelled out, 28 old
    # folders sat beside 28 new ones, Phase B read 354 notes that were really
    # 177, and B1 dropped a main character with 98 spoken lines out of the
    # cast. Moved rather than deleted, so a mistake here costs nothing.
    stale = stale_note_folders(vault_path, book_name, {u["label"] for u in units})
    if stale:
        quarantine = vault_path / f".stale-label-notes-{_now_iso().replace(':', '')[:15]}"
        quarantine.mkdir(parents=True, exist_ok=True)
        for folder in stale:
            shutil.move(str(folder), str(quarantine / folder.name))
        progress_callback({
            "message": f"Moved {len(stale)} note folder(s) aside: their chapter labels are no "
                       f"longer produced by this book, so reading them would double-count every "
                       f"character in them. Kept in {quarantine.name}/ if you need them back.",
            "quarantined": len(stale),
        })

    # Sized to the CHOSEN preset's real slot count, not a module constant:
    # picking a preset with fewer, larger slots is exactly how an oversized
    # unit becomes extractable, and submitting more requests than the server
    # has slots just queues them behind each other.
    workers = workers or llm.parallel_slots(model)
    results = {}
    start = time.monotonic()
    completed = 0

    pending = []
    for unit in units:
        label = unit["label"]
        unit_text = text[unit["start"]:unit["end"]]
        if skip_existing and _phase_a_unit_done(vault_path, book_name, label, unit_text):
            completed += 1
            results[label] = sorted((vault.book_dir(vault_path, book_name) / f"Chapter {label}").glob("*.md"))
        else:
            pending.append(unit)

    skipped = completed
    progress_callback({
        "message": f"Running Phase A across {len(units)} extraction unit(s) with {workers} parallel worker(s)"
                    f"{f' ({skipped} already done, skipped)' if skipped else ''}...",
        # `skipped`: the baseline the job bar measures from (jobs.js) --
        # already-done units count in current/total, not in this run's work.
        "current": completed, "total": len(units), "skipped": skipped,
    })

    def process(unit, known_characters):
        label = unit["label"]
        unit_text = text[unit["start"]:unit["end"]]
        raw_characters = extract_chapter_characters(
            unit_text, known_characters, progress_callback=progress_callback, reasoning_effort=reasoning_effort,
            model=model,
        )
        if raw_characters is None:
            # Deliberately no marker: an unmarked unit is retried next run,
            # a marked one is skipped forever. Writing one here is what made
            # 5 genuinely-failed units read as "done, 0 characters" and
            # survive every subsequent re-run untouched.
            return label, None, []
        characters = [c for c in raw_characters if _is_real_character(c)]
        paths = [write_character_note(vault_path, book_name, label, c) for c in characters]
        # Reported, never rejected. A long passage with nobody in it is
        # possible -- travel, description, a battle seen from above -- so
        # this cannot fail the unit without risking the "marked failed
        # forever" trap above. But a 10,000-word unit finding no one is far
        # more often a bad response than a crowd-free chapter, and until now
        # it was indistinguishable from a good one in every log and marker.
        if not paths and len(unit_text.split()) >= validation.SUSPICIOUS_EMPTY_UNIT_WORDS:
            progress_callback({
                "message": f"  {label}: no characters found in {len(unit_text.split()):,} words -- "
                           f"possible, but worth a look before narrating",
                "suspicious_empty_unit": label,
            })
        _write_phase_a_marker(vault_path, book_name, label, unit_text, len(paths))
        return label, characters, paths

    # Rolling, not in batches: up to `workers` units in flight, and the moment
    # one finishes its characters join the index and the next unit starts,
    # seeing everything found so far. It used to run a batch of `workers`
    # units, wait for ALL of them, then start the next batch -- so the card
    # that answers faster sat idle at every batch boundary waiting for the
    # slower one (measured 2026-10-02: the 4070 decodes ~1.5x faster per call
    # than the R9700 and idled about a third of each batch). The card is
    # picked per call (llm._acquire_backend), so a slot that frees up is
    # refilled on that same card.
    queue = list(pending)
    in_flight = {}

    # A series: each unit sees its own book's neighbourhood and the main cast,
    # not every character of every book (#14). Single books: unit "volume" is
    # absent, the whole index as before.
    main_cast = main_cast_names(vault_path, book_name)

    def index_for(unit):
        return read_character_index(vault_path, book_name, unit.get("volume"), main_cast)

    def submit_next(executor):
        unit = queue.pop(0)
        in_flight[executor.submit(process, unit, index_for(unit))] = unit

    with ThreadPoolExecutor(max_workers=workers) as executor:
        while queue or in_flight:
            if queue and cancel_event is not None and cancel_event.is_set():
                progress_callback({"message": f"Phase A cancelled -- not starting the {len(queue)} remaining "
                                              f"unit(s); the ones already running finish."})
                queue.clear()
            while queue and len(in_flight) < workers:
                submit_next(executor)
            if not in_flight:
                break
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in done:
                finished_unit = in_flight.pop(future)
                fallback_label = finished_unit["label"]
                try:
                    label, characters, paths = future.result()
                except Exception as e:
                    # Belt-and-suspenders: extract_chapter_characters already
                    # catches API errors, but a single unit's unexpected
                    # failure still shouldn't take down the run.
                    completed += 1
                    progress_callback({
                        "message": f"[{completed}/{len(units)}] Chapter {fallback_label}: failed ({e!r})",
                        "current": completed, "total": len(units),
                    })
                    results[fallback_label] = None
                    continue
                completed += 1
                elapsed = time.monotonic() - start
                if characters is None:
                    results[label] = None
                    progress_callback({
                        "message": f"[{completed}/{len(units)}] Chapter {label}: extraction FAILED -- not marked done, "
                                   f"it will be retried ({elapsed:.0f}s elapsed total)",
                        "current": completed, "total": len(units),
                    })
                    continue
                results[label] = paths
                # Before the next unit is submitted (the loop above), so it
                # sees these characters as known.
                update_character_index(vault_path, book_name, characters, finished_unit.get("volume"))
                progress_callback({
                    "message": f"[{completed}/{len(units)}] Chapter {label}: {len(paths)} character(s) ({elapsed:.0f}s elapsed total)",
                    "current": completed, "total": len(units),
                })

    # A unit can fail from transient contention (e.g. several parallel
    # requests collectively exceeding the server's context budget) rather
    # than anything wrong with that unit's text -- retrying sequentially,
    # after the rest of the book's parallel load has cleared, often
    # succeeds where the original parallel attempt didn't.
    failed_units = [u for u in pending if results.get(u["label"], None) is None]
    if failed_units and not (cancel_event is not None and cancel_event.is_set()):
        progress_callback({"message": f"Retrying {len(failed_units)} failed unit(s) sequentially..."})
        for unit in failed_units:
            if cancel_event is not None and cancel_event.is_set():
                progress_callback({"message": "Phase A cancelled -- stopping the retry pass."})
                break
            label, characters, paths = process(unit, index_for(unit))
            results[label] = None if characters is None else paths
            if characters is None:
                progress_callback({"message": f"Chapter {label}: still failed after retry -- left unmarked so the next run retries it"})
            elif paths:
                update_character_index(vault_path, book_name, characters, unit.get("volume"))
                progress_callback({"message": f"Chapter {label}: recovered on retry, {len(paths)} character(s)"})
            else:
                # Succeeded and genuinely found nobody -- a marker WAS written,
                # so this is correctly never retried again.
                progress_callback({"message": f"Chapter {label}: no characters in this unit (extraction succeeded)"})

    elapsed_total = time.monotonic() - start
    progress_callback({
        "phase": "phase_a_complete",
        "message": f"Phase A finished: {len(units)} unit(s) in {elapsed_total:.0f}s ({skipped} skipped)",
        "elapsed_s": round(elapsed_total, 1), "units": len(units), "skipped": skipped,
    })
    return results


def _note_identity(note: dict) -> str:
    """A note's identity WITHIN its book -- "Chapter Book 1 3/Jack Sanguis.md".

    Deliberately not the absolute path, which is what this used to hash. The
    checkpoint describes note content, so anything that moves the book
    without touching a note invalidated it: relocating a project, restoring
    an archive to a different directory, moving the projects root. All of
    those would silently discard hours of clustering that is still perfectly
    valid.
    """
    path = Path(note.get("note_path") or "")
    return f"{path.parent.name}/{path.name}"


def _hash_notes(notes: list) -> str:
    """Stable content hash over a set of Phase A notes -- used both for the
    Phase B1 clustering checkpoint (all notes) and each character's
    member_notes_hash (just its own cluster's notes), so either checkpoint
    is correctly invalidated if the underlying notes change (e.g. a
    resumed Phase A unit adds notes that weren't there when a checkpoint
    was first computed), not just "did a marker get written."
    """
    # `accent` (added for Breeze, 2026-10-02) joins the payload only when a
    # note HAS one. Notes written before it existed must hash exactly as they
    # did, or every finished book's B1 clustering and every B2 page would be
    # invalidated by an upgrade -- a full re-cluster for no change in content.
    payload = sorted(
        (_note_identity(n), n.get("character"), n.get("chapter"), tuple(n.get("aliases") or []),
         n.get("age"), n.get("sex"), n.get("voice_description"), n.get("evolving_traits"))
        + ((n["accent"],) if n.get("accent") else ())
        for n in notes
    )
    return _hash_text(json.dumps(payload, ensure_ascii=False, default=str))


def _parse_note(path: Path) -> dict:
    """Parse one Phase A character note back into a dict.

    Every frontmatter value was written with json.dumps (see
    write_character_note), so json.loads round-trips it exactly -- no need
    for a real YAML parser for a format we fully control ourselves.
    """
    content = path.read_text(encoding="utf-8")
    if not content.startswith("---\n"):
        return None
    end = content.find("\n---\n", 4)
    if end == -1:
        return None
    data = {}
    for line in content[4:end].splitlines():
        key, sep, value = line.partition(": ")
        if not sep:
            continue
        try:
            data[key] = json.loads(value)
        except json.JSONDecodeError:
            data[key] = value
    data["evolving_traits"] = content[end + 5:].strip()
    data["note_path"] = path
    return data


def stale_note_folders(vault_path: Path, book_name: str, labels) -> list:
    """Note folders whose label is not a current extraction unit.

    They accumulate whenever unit labels change -- a re-detect, a book added
    or removed, a change to how labels are built. Nothing deleted them,
    because Phase A only ever writes, and read_character_notes globs
    "Chapter *" rather than reading by label.

    That is not merely untidy. Observed live after the volume prefix was
    spelled out ("B1 3.01" -> "Book 1 3.01"): Phase A correctly re-extracted
    into new folders, the 28 old ones stayed, and Phase B read 354 notes that
    were really 177 -- every character present twice under two identities.
    B1 clustered that and dropped a main character with 98 spoken lines out of
    the cast entirely.
    """
    labels = set(labels)
    return [p for p in sorted((vault.book_dir(vault_path, book_name)).glob("Chapter *"))
            if p.is_dir() and p.name.replace("Chapter ", "", 1) not in labels]


def read_character_notes(vault_path: Path, book_name: str, labels=None) -> list:
    """Load every Phase A per-chapter character note for a book (not Characters.md).

    `labels`, when given, restricts the read to those units. Callers that know
    the current unit set should pass it: a folder left behind by an older
    labelling scheme is indistinguishable from a live one on disk, and reading
    it silently duplicates its characters.
    """
    book_dir = vault.book_dir(vault_path, book_name)
    keep = set(labels) if labels is not None else None
    notes = []
    for chapter_dir in sorted(book_dir.glob("Chapter *")):
        if not chapter_dir.is_dir():
            continue
        if keep is not None and chapter_dir.name.replace("Chapter ", "", 1) not in keep:
            continue
        for note_path in sorted(chapter_dir.glob("*.md")):
            note = _parse_note(note_path)
            if note:
                notes.append(note)
    return notes


def group_notes_by_name(notes: list) -> dict:
    """{exact character name: [note indices]}, in first-seen order.

    Exact-name identity is the one merge that needs no LLM to justify (the
    same argument repair_cluster_coverage makes), so it is done in code and
    never asked of the model.
    """
    groups = {}
    for i, note in enumerate(notes):
        name = (note.get("character") or "unknown").strip()
        groups.setdefault(name, []).append(i)
    return groups


def default_clusters(notes: list) -> list:
    """Fallback when clustering fails entirely: one cluster per NAME.

    Was one cluster per note, which is how a failed B1 produced a cast of
    501 entries from 122 distinct people -- 'Jax Sanguis' alone came back as
    47 separate clusters, each consolidating into the same
    Characters/Jax Sanguis.md and each writing its own characters.json row.
    Grouping by exact name costs nothing, cannot be wrong, and turns a
    failed clustering pass into "nothing was merged across names" instead of
    "nothing was merged at all".

    Still loses no data: every note ends up in exactly one cluster.
    """
    return [
        {"canonical_name": name, "members": members}
        for name, members in group_notes_by_name(notes).items()
    ]


def repair_cluster_coverage(clusters: list, notes: list, progress_callback=None) -> int:
    """Force B1's clustering to be a true partition of `notes`.

    B1 is one LLM call that must echo back every input index. Nothing checked
    that it did, and `cluster_aliases`'s `or []` only catches a *total*
    failure -- a partial answer sailed straight through. Found live on the
    480-note two-book vault: the model returned 80 clusters covering 429
    notes and silently dropped 51, taking 14 characters with it (Torin ‘Ek
    Thun, Ame, Cheena, Decin, Hanau, Helena, Isabella, Jana, ...). Because
    B2 iterates clusters rather than notes, a dropped note is a character
    that never reaches characters.json at all.

    The damage is quiet rather than loud, which is why this guard is worth
    its weight: `resolve_orphan_speakers` later re-adds most of the missing
    names as generic-archetype stubs, so the cast list looks complete while
    every one of them has lost the sex/age/voice_description Phase A already
    extracted. And a name that fuzzy-matches a *surviving* character isn't
    even rescued -- script speaker "TORIN" matched "Trin" through
    match_speaker's fuzzy tier and got voiced as the wrong person.

    Repairs in place, preferring the model's answer wherever it is valid:
    out-of-range indices are dropped, a note claimed by several clusters
    stays with the first, and emptied clusters are removed. Forgotten notes
    are then re-homed by exact (normalized) character name -- rejoining the
    one existing cluster that already answers to that name, or failing that
    grouping with the other forgotten notes sharing it. Only a name no
    cluster claims, or one that several claim ambiguously, falls back to a
    cluster of its own.

    Grouping by name rather than emitting one cluster per note is what makes
    this a repair instead of a different bug: B2 iterates clusters and keys
    its output page on the canonical name, so seven forgotten "Cheena" notes
    as seven singletons would mean seven duplicate characters.json entries
    all overwriting `Characters/Cheena.md`. Exact-name identity is the one
    merge that needs no LLM to justify. Anything subtler is left alone --
    an extra character the user can merge beats a wrong merge they cannot
    see.

    Returns the number of notes rescued.
    """
    seen = set()
    for cluster in clusters:
        members = []
        for i in cluster.get("members", []):
            if isinstance(i, int) and 0 <= i < len(notes) and i not in seen:
                seen.add(i)
                members.append(i)
        cluster["members"] = members
    clusters[:] = [c for c in clusters if c["members"]]

    uncovered = [i for i in range(len(notes)) if i not in seen]
    if not uncovered:
        return 0

    def key(name):
        return " ".join(str(name or "").lower().split())

    # Which cluster, if any, unambiguously owns a given name -- by its
    # canonical name or by any member note's own extracted name. A name two
    # clusters both answer to is deliberately treated as owned by neither.
    owner = {}
    for idx, cluster in enumerate(clusters):
        names = {key(cluster.get("canonical_name"))}
        names |= {key(notes[i].get("character")) for i in cluster["members"]}
        for k in names - {""}:
            owner[k] = idx if owner.get(k, idx) == idx else None

    touched, adopted = set(), {}
    for i in uncovered:
        target = owner.get(key(notes[i].get("character")))
        if target is not None:
            clusters[target]["members"].append(i)
            touched.add(target)
        else:
            adopted.setdefault(key(notes[i].get("character")), []).append(i)
    for idx in touched:
        clusters[idx]["members"].sort()
    for members in adopted.values():
        clusters.append({"canonical_name": notes[members[0]].get("character", "unknown"), "members": members})

    if uncovered and progress_callback:
        names = sorted({notes[i].get("character", "unknown") for i in uncovered})
        progress_callback({
            "message": f"WARNING: B1 clustering omitted {len(uncovered)} of {len(notes)} note(s) covering "
                       f"{len(names)} character(s); recovered by name into {len(touched)} existing "
                       f"and {len(adopted)} new cluster(s): "
                       f"{', '.join(names[:10])}{' ...' if len(names) > 10 else ''}",
        })
    return len(uncovered)


def _format_cluster_line(i: int, name: str, aliases: list, chapter) -> str:
    alias_str = ", ".join(a for a in aliases if a != name)
    alias_part = f" (aliases: {alias_str})" if alias_str else ""
    return f'{i}. "{name}"{alias_part} [Chapter {chapter}]'


def _cluster_call(lines: list, progress_callback=None, reasoning_effort: str = "low") -> list:
    """Raw clustering LLM call over pre-formatted, pre-numbered lines.

    Returns clusters (member indices match the input line numbers) or None
    if every retry fails to produce a parseable response.
    """
    prompt = CLUSTER_PROMPT_TEMPLATE.replace("{character_list}", "\n".join(lines))
    return llm.chat_with_retry(
        prompt, CLUSTER_MAX_TOKENS, CLUSTER_MAX_RETRIES, "cluster", llm.parse_json_array,
        reasoning_effort=reasoning_effort, model=llm.BIG_CONTEXT_MODEL, progress_callback=progress_callback,
    )


def cluster_aliases(notes: list, progress_callback=None, reasoning_effort: str = "low") -> list:
    """Phase B1: group per-chapter notes referring to the same person.

    One pass over the whole book's notes. Deliberately cheap on the input
    side (only name/aliases/chapter go into the prompt, not full note
    bodies) but given a generous completion budget (CLUSTER_MAX_TOKENS) --
    confirmed directly on a real 107-note book: a big ceiling cost nothing
    (the model finished in ~12.5k tokens, well under both the ceiling and
    the server's actual context size) and produced correct clusters.

    Notes sharing an exact name are grouped BEFORE the call, and the model
    clusters those groups rather than individual notes. Two reasons:

    * It is the only merge that needs no model to justify, so asking for it
      spends budget on a decision already known.
    * It is what keeps the call's size tied to the size of the *cast* rather
      than the length of the book. Measured on this project: 501 notes
      collapse to 122 groups, a 4x reduction in both the input list and the
      indices the model has to echo back. At 501 the call failed all its
      retries and the caller fell back to one cluster per note, producing a
      cast of 539 entries for 122 people -- 'Jax Sanguis' as 47 separate
      characters. The model's real job is merging ACROSS names ("the
      captain" -> "Torin"); this leaves it only that.

    Returns [{"canonical_name", "members": [indices into notes]}, ...], or
    [] if every attempt fails (caller falls back to default_clusters).
    """
    if not notes:
        return []

    groups = group_notes_by_name(notes)
    names = list(groups)
    lines = []
    for g, name in enumerate(names):
        members = groups[name]
        aliases = []
        for i in members:
            for a in notes[i].get("aliases") or []:
                if a not in aliases:
                    aliases.append(a)
        chapters = [str(notes[i].get("chapter")) for i in members if notes[i].get("chapter")]
        summary = ", ".join(chapters[:3]) + (f" +{len(chapters) - 3} more" if len(chapters) > 3 else "")
        lines.append(_format_cluster_line(g, name, aliases, summary or "?"))

    if progress_callback and len(names) < len(notes):
        progress_callback({"message": f"Phase B1: {len(notes)} note(s) grouped by exact name into "
                                      f"{len(names)} candidate(s) before clustering."})

    raw = _cluster_call(lines, progress_callback=progress_callback, reasoning_effort=reasoning_effort)
    if not raw:
        return []

    # Member indices come back as GROUP indices; expand them to note indices.
    # An index outside the list is dropped rather than guessed at -- a bad
    # index is a model error, and repair_cluster_coverage rescues any note
    # that ends up in no cluster.
    by_name = {}
    for cluster in raw:
        members = []
        for g in cluster.get("members", []):
            if isinstance(g, int) and 0 <= g < len(names):
                members.extend(groups[names[g]])
        if not members:
            continue
        canonical = cluster.get("canonical_name") or notes[members[0]].get("character", "unknown")
        # Two clusters answering to the same canonical name are the same
        # person by the exact-name rule above, whatever the model intended.
        existing = by_name.get(canonical)
        if existing is None:
            by_name[canonical] = {"canonical_name": canonical, "members": sorted(set(members))}
        else:
            existing["members"] = sorted(set(existing["members"]) | set(members))
    return list(by_name.values())


def _naive_merge(member_notes: list) -> dict:
    """Fallback when a single character's consolidation call fails: union
    the aliases and take the first non-"unknown" value per field, rather
    than losing the character. No synthesized character_arc -- just the
    per-chapter notes concatenated.
    """
    aliases = []
    for n in member_notes:
        for a in n.get("aliases") or []:
            if a not in aliases:
                aliases.append(a)
    aliases = _clean_aliases(aliases, member_notes[0].get("character"))

    def first_known(field):
        for n in member_notes:
            value = n.get(field)
            if value and value != "unknown":
                return value
        return "unknown"

    arc = " ".join(n["evolving_traits"] for n in member_notes if n.get("evolving_traits"))
    return {
        "name": member_notes[0].get("character", "unknown"),
        "aliases": aliases,
        "age": first_known("age"),
        "sex": first_known("sex"),
        "voice_description": first_known("voice_description"),
        "accent": next((n["accent"] for n in member_notes if n.get("accent")), None),
        "character_arc": arc,
    }


def _distinct_values(member_notes: list, field: str) -> list:
    """Distinct raw values of `field` (e.g. "age"/"sex") across
    member_notes, first-seen order, deduped case/whitespace-insensitively.
    "unknown" and blank values are excluded -- they're not a real answer,
    just an absence of one, so they can't "disagree" with anything.
    Original casing is preserved (for display), only the comparison is
    normalized.
    """
    seen = set()
    values = []
    for note in member_notes:
        value = (note.get(field) or "").strip()
        if not value or value.lower() == "unknown":
            continue
        key = " ".join(value.lower().split())
        if key in seen:
            continue
        seen.add(key)
        values.append(value)
    return values


def compute_disagreement(member_notes: list) -> dict:
    """Age/sex disagreement signal computed straight from a cluster's raw
    per-chapter notes -- NOT from consolidate_character's synthesized
    answer, which already collapsed any disagreement into one value with no
    trace of what it overrode. Real bug this exists to catch: a protagonist
    was tagged as a child because 4 of 27 chapters extracted age="kid" (a
    condescending nickname other characters called him) while most said
    "unknown" and two said "young man"/"young" -- consolidation picked the
    most FREQUENT value, not the most evidence-based one. Flagging happens
    here, before that collapse, so it survives into characters.json instead
    of vanishing along with the raw notes.

    Deliberately conservative: no fuzzy near-duplicate merging (e.g. "young
    man" and "young" count as 2 distinct values, not 1) -- a fuzzy heuristic
    could just as easily hide the exact "one confident-looking but wrong
    value among mostly-unknowns" shape that caused the real bug. The raw
    value list is meant to be read by a human in the review UI, who can
    judge a near-duplicate at a glance; silently merging it away here would
    defeat the point.
    """
    age_values = _distinct_values(member_notes, "age")
    sex_values = _distinct_values(member_notes, "sex")
    return {
        "age_values": age_values,
        "age_disagreement": len(age_values) > 1,
        "sex_values": sex_values,
        "sex_disagreement": len(sex_values) > 1,
    }


def consolidate_character(member_notes: list, progress_callback=None, reasoning_effort: str = "low") -> dict:
    """Phase B2: merge one character's per-chapter notes into one final profile.

    Found live: the observations fed to this call used to omit each
    chapter's own extracted `character` name entirely (only aliases/age/
    sex/voice_description/evolving_traits went in) -- so whenever a
    character's aliases were sparse or empty (common; _clean_aliases
    strips generic/pronoun aliases, often leaving []), the consolidation
    LLM had nothing solid to name them from and defaulted to "Unknown",
    even though Phase A had already extracted their real name correctly.
    Now included as the primary naming signal.
    """
    observations = []
    for note in member_notes:
        aliases = ", ".join(note.get("aliases") or [])
        observations.append(
            f"Chapter {note.get('chapter')}: name={note.get('character')!r}, aliases=[{aliases}], age={note.get('age')}, "
            f"sex={note.get('sex')}, voice_description={note.get('voice_description')!r}, "
            f"accent={note.get('accent')!r}, notes={note.get('evolving_traits')!r}"
        )
    prompt = CONSOLIDATE_PROMPT_TEMPLATE.replace("{observations}", "\n".join(observations))
    def _parse(response):
        payload = llm.parse_json_object(response)
        if payload is None:
            return None
        problems = validation.consolidated_profile(payload)
        if problems:
            message = f"  consolidate: rejected a response -- {problems[0]}"
            print(message)
            if progress_callback:
                progress_callback({"message": message, "validation_failure": True})
            return None
        return payload

    profile = llm.chat_with_retry(
        prompt, CONSOLIDATE_MAX_TOKENS, CONSOLIDATE_MAX_RETRIES, "consolidate", _parse,
        reasoning_effort=reasoning_effort, model=llm.BIG_CONTEXT_MODEL, progress_callback=progress_callback,
    )
    if profile:
        profile["aliases"] = _clean_aliases(profile.get("aliases") or [], profile.get("name"))
        # Kept separate from aliases on purpose: a name identifies one
        # character and is safe to match on, a descriptor describes a kind and
        # identifies nobody by itself. speaker_matching.classify_aliases
        # derives a floor for casts written before this field existed; an
        # explicit list from B2 wins, because the model judged it with the
        # character's whole note set in view. See #20.
        profile["descriptors"] = _clean_aliases(profile.get("descriptors") or [], profile.get("name"))
        profile["accent"] = validation.normalize_accent(profile.get("accent"))
    return profile


# Frontmatter marking a page _naive_merge wrote because consolidation never
# answered. Such a page has NO member_notes_hash, so the next run consolidates
# it properly -- before, it was stamped like a real one and kept for good.
FALLBACK_MARK = 'consolidated_by: "fallback"'


def write_final_character_note(vault_path: Path, book_name: str, profile: dict, member_notes: list,
                               fallback: bool = False) -> Path:
    """Write the consolidated character page: <book>/Characters/<Name>.md.

    Also persists `chapters_present` (previously only set on the in-memory
    profile dict, never written to disk) and `member_notes_hash` (a content
    hash of `member_notes` -- see run_phase_b's resumability: a future run
    can trust this page as still-valid only if the hash still matches).
    `fallback`: the profile is _naive_merge's, not the model's -- written so
    the character is not lost, but with no hash, so it is not trusted.
    """
    folder = vault.book_dir(vault_path, book_name) / "Characters"
    folder.mkdir(parents=True, exist_ok=True)
    name = profile.get("name", "unknown")
    note_path = folder / f"{_safe_filename(name)}.md"

    frontmatter = (
        "---\n"
        f"character: {json.dumps(name, ensure_ascii=False)}\n"
        f"book: {json.dumps(book_name, ensure_ascii=False)}\n"
        f"aliases: {json.dumps(profile.get('aliases', []), ensure_ascii=False)}\n"
        f"age: {json.dumps(profile.get('age', 'unknown'), ensure_ascii=False)}\n"
        f"sex: {json.dumps(profile.get('sex', 'unknown'), ensure_ascii=False)}\n"
        f"voice_description: {json.dumps(profile.get('voice_description', 'unknown'), ensure_ascii=False)}\n"
        f"accent: {json.dumps(profile.get('accent'), ensure_ascii=False)}\n"
        f"chapters_present: {json.dumps(profile.get('chapters_present', []), ensure_ascii=False)}\n"
        f"age_values: {json.dumps(profile.get('age_values', []), ensure_ascii=False)}\n"
        f"age_disagreement: {json.dumps(profile.get('age_disagreement', False), ensure_ascii=False)}\n"
        f"sex_values: {json.dumps(profile.get('sex_values', []), ensure_ascii=False)}\n"
        f"sex_disagreement: {json.dumps(profile.get('sex_disagreement', False), ensure_ascii=False)}\n"
        f"member_notes_hash: {json.dumps(None if fallback else _hash_notes(member_notes), ensure_ascii=False)}\n"
        + (f"{FALLBACK_MARK}\n" if fallback else "")
        + "---\n\n"
    )
    arc = (profile.get("character_arc") or "").strip()
    links = "\n".join(f'- [[Chapter {n.get("chapter")}/{n.get("character")}]]' for n in member_notes)
    fileio.atomic_write_text(note_path, f"{frontmatter}{arc}\n\n## Appears in\n{links}\n")
    return note_path


def _parse_final_note(path: Path) -> dict:
    """Parse one Phase B consolidated character page back into a profile
    dict -- the counterpart to write_final_character_note, used by
    run_phase_b to skip re-consolidating a character whose page already
    exists *and* is still valid (its stored member_notes_hash matches that
    cluster's current members).
    """
    content = path.read_text(encoding="utf-8")
    if not content.startswith("---\n"):
        return None
    end = content.find("\n---\n", 4)
    if end == -1:
        return None
    data = {}
    for line in content[4:end].splitlines():
        key, sep, value = line.partition(": ")
        if not sep:
            continue
        try:
            data[key] = json.loads(value)
        except json.JSONDecodeError:
            data[key] = value
    body = content[end + 5:]
    arc_end = body.find("\n## Appears in")
    data["character_arc"] = (body[:arc_end] if arc_end != -1 else body).strip()
    data["name"] = data.get("character", "unknown")
    return data


def _clusters_checkpoint_path(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / ".clusters.json"


def _load_clusters_checkpoint(vault_path: Path, book_name: str, notes: list, progress_callback=None):
    """Returns the checkpointed B1 clustering result if it's still valid
    (its stored notes_hash matches the current note set exactly) -- None
    otherwise, meaning B1 needs to run for real. A resumed Phase A unit
    that added notes after this checkpoint was written correctly
    invalidates it, since the hash covers every note's identity+content.
    """
    path = _clusters_checkpoint_path(vault_path, book_name)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if data.get("notes_hash") != _hash_notes(notes):
        return None

    # A checkpoint is only worth reusing if it was actually clustered. One
    # written by the fallback holds exact-name groups and nothing else -- it
    # is a record of a failure, not a result, and reusing it means the
    # failure outlives its own fix.
    #
    # A missing `source` predates this field. Treated as unsuitable rather
    # than assumed good: recomputing costs one call, while being wrong costs
    # a whole cast, and every checkpoint written before this change was
    # produced during the period when B1 was silently failing.
    source = data.get("source")
    if source != CLUSTERS_FROM_LLM:
        if progress_callback:
            progress_callback({"message": (
                f"Phase B1: discarding the cached clustering -- "
                + ("it came from the fallback, not a real clustering pass."
                   if source == CLUSTERS_FROM_FALLBACK
                   else "it predates provenance tracking, so it cannot be trusted.")
                + " Re-clustering."
            )})
        return None
    return data.get("clusters")


# How a checkpoint's clusters were produced. The hash covers the INPUT, so
# without this a checkpoint written by the fallback is indistinguishable from
# one written by a successful clustering call -- and being input-valid, it is
# reused on every later run, surviving restarts and the fix for whatever made
# the call fail. Observed exactly that: B1's model name was stale, the
# fallback wrote 501 singleton clusters, the name was fixed, and the next run
# reused the poisoned checkpoint and spent hours consolidating it. See #16.
CLUSTERS_FROM_LLM = "llm"
CLUSTERS_FROM_FALLBACK = "fallback"


def _save_clusters_checkpoint(vault_path: Path, book_name: str, notes: list, clusters: list,
                              source: str = CLUSTERS_FROM_LLM, leftovers: dict = None) -> None:
    """`clusters` index into every note, frozen characters' included (marked
    `frozen`); `leftovers` is B1's own answer for the notes assign_to_frozen
    left over, keyed by their hash, so a run that only adds notes to
    established characters asks the model nothing."""
    data = {
        "notes_hash": _hash_notes(notes),
        "clusters": clusters,
        "computed_at": _now_iso(),
        "source": source,
    }
    if leftovers is not None:
        data["leftovers"] = leftovers
    fileio.atomic_write_text(_clusters_checkpoint_path(vault_path, book_name), json.dumps(data, indent=2))


# -- the frozen cast (2026-10-10) ---------------------------------------------
#
# Every character already in characters.json is FROZEN. Phase B used to
# recompute the whole cast from the notes on every run and keep the existing
# one only through after-the-fact guards (a canonical-name stabilizer, the
# name-keyed carry-forward), and both failed live: "Jack Sanguis" became "Jax
# Sanguis"; a duplicate "Yula Frostweaver" (aliases: Yula) absorbed the voiced
# "Yula", whose seed and design were not carried and whose voice folder was
# orphaned. Now a frozen character keeps its name, voice and identity; a run
# may only grow its aliases, chapters and description. Its notes are assigned
# to it first (assign_to_frozen), only the rest go to B1, and anything a run
# would have changed beyond that is a proposal (lib/cast_proposals.py).

# Set on a character (PATCH /api/characters/{i}) to re-derive its identity from
# the text on the next extraction only; that run clears it.
REDERIVE_KEY = "rederive_from_text"
# Re-decided by consolidation but re-cast a voice when they change
# (breeze_casting.needs_cast), so a frozen character only gets a proposal.
IDENTITY_FIELDS = ("sex", "age")
# Grow: a fresh consolidation reads every note, the old ones included.
GROWING_FIELDS = ("voice_description", "character_arc", "accent",
                  "age_values", "age_disagreement", "sex_values", "sex_disagreement")


def has_voice(character: dict, book_name: str = None) -> bool:
    """A seed of either backend, or clips in the loaded backend's voices tree."""
    if character.get("voice_seed") is not None or (character.get("breeze") or {}).get("seed") is not None:
        return True
    if book_name and character.get("name"):
        try:
            folder = voice_paths.folder(book_name, voice_paths.MAIN_CHARACTERS, character["name"])
        except Exception:
            return False
        return folder.is_dir() and any(folder.glob("*.wav"))
    return False


def _link_identity(note: dict) -> str:
    """How a consolidated page names a member note ("Appears in" links)."""
    return f"Chapter {note.get('chapter')}/{note.get('character')}"


def _page_links(page: Path) -> set:
    try:
        text = page.read_text(encoding="utf-8")
    except OSError:
        return set()
    return set(re.findall(r"^- \[\[(.+?)\]\]\s*$", text, flags=re.MULTILINE))


def assign_to_frozen(notes: list, frozen: list, characters_dir: Path = None) -> tuple:
    """({note index: frozen name}, [duplicate proposal]) -- which notes belong
    to a frozen character without asking the model.

    In order: the note is already a member of that character's consolidated
    page (a judgment an earlier clustering made and the user kept); its label
    is that character's name; its label is an alias of exactly one frozen
    character; one of its aliases names or is an alias of exactly one.
    Compared with validation.normalized_name; generic aliases ("he", "the
    captain") never identify anyone -- the same rules as build_alias_index.

    A label that is one frozen character's NAME and another's name or alias
    is evidence the two are one person: a duplicate proposal, never a merge.
    The note still goes to whoever owns the name.
    """
    norm = validation.normalized_name
    names = {}
    for c in frozen:
        if c.get("name"):
            names.setdefault(norm(c["name"]), c["name"])
    # Every non-generic alias, for the duplicate evidence; for assignment, a
    # name claims its key and the alias does not count (build_alias_index).
    claimed = speaker_matching.claims(frozen)
    alias_any = {}
    for c in frozen:
        for alias in c.get("aliases") or []:
            key = norm(alias)
            if key and alias.lower().strip() not in GENERIC_ALIASES:
                alias_any.setdefault(key, set()).add(c["name"])
    # A name the user gave one of them is that one's alone (speaker_matching.claims).
    for c in frozen:
        for alias in c.get("aliases") or []:
            if claimed.get(speaker_matching._normalize(alias)) == c.get("name"):
                alias_any[norm(alias)] = {c["name"]}
    alias_owners = {key: owners for key, owners in alias_any.items() if key not in names}

    page_owner = {}
    if characters_dir is not None:
        for c in frozen:
            if not c.get("name"):
                continue
            for link in _page_links(characters_dir / f"{_safe_filename(c['name'])}.md"):
                page_owner[link] = None if link in page_owner and page_owner[link] != c["name"] else c["name"]

    def owners(label):
        """(owner by name, {owners by alias}, {duplicate evidence}) of one label.
        Evidence is an alias only ONE frozen character has: a surname two
        relatives share ("Smith") named both of them on every note of either,
        and proposed them as one person (review 2026-10-13)."""
        key = norm(label)
        if not key:
            return None, set(), set()
        evidence = set(alias_any.get(key, ()))
        return names.get(key), set(alias_owners.get(key, ())), evidence if len(evidence) == 1 else set()

    assignment, duplicates, strong, weak = {}, [], {}, {}
    for i, note in enumerate(notes):
        label = note.get("character") or ""
        by_name, by_alias, label_evidence = owners(label)
        other_names, other_aliases, alias_evidence = set(), set(), set()
        for alias in note.get("aliases") or []:
            n, a, e = owners(alias)
            if n:
                other_names.add(n)
            other_aliases |= a
            alias_evidence |= e
        evidence = label_evidence | alias_evidence

        owner = page_owner.get(_link_identity(note))
        if owner is None and by_name:
            owner = by_name
        if owner is None and len(by_alias) == 1:
            owner = next(iter(by_alias))
        if owner is None:
            touched = other_names | other_aliases
            if len(touched) == 1:
                owner = next(iter(touched))
        if owner is not None:
            assignment[i] = owner

        # The note's own subject and another frozen character it identifies,
        # where at least one of the two is identified by its NAME (a shared
        # alias alone proves nothing). Only the SUBJECT pairs: a Quindolin note
        # that mentioned both Sira and The Goddess proposed THEM as one person
        # (2026-10-14). A pair resting on an alias of the other one alone --
        # no name -- needs two chapters: one chapter's note gave Quindolin
        # Sira's "Ass. Goddess", a slip of the model, not an identity.
        # A note about someone not in the cast pairs the characters it names.
        subject = by_name or owner
        named = {n for n in (by_name, *other_names) if n}
        describe = f"{_link_identity(note)} is called {label!r}" + (
            f" (aliases: {', '.join(note.get('aliases') or [])})" if note.get("aliases") else "")
        candidates = [(subject, other) for other in (named | evidence) - {subject}] if subject \
            else [(a, b) for a in named for b in (named | evidence) - {a}]
        for a, b in candidates:
            if a not in named and b not in named:
                continue
            pair = tuple(sorted((a, b)))
            # Strong: the other one is named outright, or the note's own label
            # is its alias (Yula, a name and Yula Frostweaver's alias). Weak:
            # only an alias in the note's alias list -- two chapters needed.
            if b in named or b in label_evidence:
                strong.setdefault(pair, describe)
            else:
                weak.setdefault(pair, {}).setdefault(note.get("chapter"), describe)
    for pair, describe in strong.items():
        duplicates.append({"kind": "duplicate", "names": list(pair), "evidence": describe})
    for pair, by_chapter in weak.items():
        if pair not in strong and len(by_chapter) >= 2:
            duplicates.append({"kind": "duplicate", "names": list(pair),
                               "evidence": " / ".join(list(by_chapter.values())[:2])})
    return assignment, duplicates


def taken_names(frozen: list) -> dict:
    """{frozen name: normalized names and non-generic aliases of every OTHER
    frozen character} -- what freeze_merge may not hand that character."""
    norm = validation.normalized_name
    owners = {}
    for c in frozen:
        if not c.get("name"):
            continue
        for label in [c["name"], *(c.get("aliases") or [])]:
            if label and str(label).lower().strip() not in GENERIC_ALIASES:
                owners.setdefault(norm(label), set()).add(c["name"])
    return {c["name"]: {k for k, who in owners.items() if who - {c["name"]}} for c in frozen if c.get("name")}


def freeze_merge(frozen: dict, profile: dict, member_notes: list, *, fresh: bool,
                 book_name: str = None, taken: set = None) -> tuple:
    """(the character to write, [identity proposal]) for a frozen character a
    run consolidated (`fresh`) or found unchanged.

    The name never changes: another name the profile or a note uses becomes an
    alias. Aliases and chapters grow; the description, arc and accent are
    refreshed from a fresh consolidation (it read every note) unless it has
    nothing to say. Sex and age are kept: a fresh reading that would cast
    differently (cast_proposals.identity_class) is a proposal -- except
    filling a value the character never had, while it has no voice yet. A
    resolved age/sex disagreement stays resolved. Voice, design, seed, mode, archetype and enrichment fields
    are not in a profile at all, so they are never touched.
    A REDERIVE_KEY character takes the profile's identity as is, this once.

    `taken` (taken_names): names and aliases of the OTHER frozen characters.
    A new alias among them is not added -- one chapter's note that called
    Quindolin "Ass. Goddess", Sira's alias, put it on Quindolin for good, and
    the alias then named nobody, being ambiguous (2026-10-14). Aliases the
    character already has are never removed.
    """
    entry = dict(frozen)
    name = frozen["name"]
    norm = validation.normalized_name
    rederive = bool(frozen.get(REDERIVE_KEY))
    entry.pop(REDERIVE_KEY, None)

    aliases, keys = [], {norm(name)}
    own = list(frozen.get("aliases") or [])
    candidates = own + list(profile.get("aliases") or []) + \
        [profile.get("name")] + [n.get("character") for n in member_notes]
    for i, alias in enumerate(candidates):
        if not alias or norm(alias) in keys:
            continue
        if i >= len(own) and taken and norm(alias) in taken:
            continue
        keys.add(norm(alias))
        aliases.append(alias)
    entry["aliases"] = aliases
    entry["chapters_present"] = sorted(set(map(str, frozen.get("chapters_present") or []))
                                       | set(map(str, profile.get("chapters_present") or [])), key=str)

    proposals = []
    if fresh or rederive:
        for key in GROWING_FIELDS:
            if profile.get(key) not in _NO_INFO or key.endswith("_disagreement"):
                if key in profile:
                    entry[key] = profile[key]
            # A disagreement the user resolved (the age/sex review clears the
            # flag) stays resolved: the frozen value is their answer, and a
            # fresh reading that differs is a proposal below. Re-raising it from
            # the notes made the same review return after every append.
            if key.endswith("_disagreement") and frozen.get(key) is False and not rederive:
                entry[key] = False
        voiced = has_voice(frozen, book_name)
        for key in IDENTITY_FIELDS:
            proposed, current = profile.get(key), frozen.get(key)
            if proposed in _NO_INFO or norm(str(proposed)) == norm(str(current or "")):
                continue
            if rederive or (current in _NO_INFO and not voiced):
                entry[key] = proposed
                continue
            # Only a reading that casts differently: the same bucket (or sex)
            # reworded, or one that states no single bucket, is not a change.
            if not cast_proposals.casts_differently(key, current, proposed):
                continue
            proposals.append({"kind": "identity", "name": name, "field": key,
                              "current": current, "proposed": proposed})
    return entry, proposals


def run_phase_b(
    vault_path: Path, book_name: str, progress_callback=_print_event,
    skip_existing: bool = True, force: bool = False, cancel_event=None,
    reasoning_effort: str = "low",
) -> list:
    """Phase B: cluster Phase A's per-chapter notes into canonical characters
    (B1), then consolidate each cluster into one final profile (B2).

    Writes a final page per character (<book>/Characters/<Name>.md, linking
    back to its source per-chapter notes) and the actual machine-readable
    Character DB later stages will consume: <book>/characters.json.

    `progress_callback` -- see run_phase_a's docstring.

    `force` (default False): deletes the B1 checkpoint (`.clusters.json`)
    and every existing `Characters/*.md` page before starting -- the real
    "Start Fresh" path. Without it, both B1 and B2 are resumable:
    - B1 is skipped and its checkpoint reused if the checkpoint's notes_hash
      still matches the current note set (see `_load_clusters_checkpoint`).
    - B2 skips a cluster whose `Characters/<name>.md` already exists *and*
      its stored `member_notes_hash` still matches that cluster's current
      members (see `_parse_final_note`) -- reusing the existing profile
      instead of re-consolidating. This replaces the old behavior of
      unconditionally clearing the whole `Characters/` folder at the start
      of every run (which was directly at odds with resuming) -- staleness
      is now handled by the hash check instead: a page that's actually
      stale (its cluster's members changed) fails the hash check and gets
      redone, one character at a time, not nuked wholesale up front.
    """
    resource_monitor.ensure_tts_not_loaded()
    characters_dir = vault.book_dir(vault_path, book_name) / "Characters"

    if force:
        _clusters_checkpoint_path(vault_path, book_name).unlink(missing_ok=True)
        if characters_dir.exists():
            for stale in characters_dir.glob("*.md"):
                stale.unlink()
        progress_callback({"message": "Start Fresh: cleared the B1 checkpoint and all consolidated character pages."})

    notes = read_character_notes(vault_path, book_name)
    if not notes:
        found = any((vault.book_dir(vault_path, book_name)).glob("Chapter */.done.json"))
        progress_callback({"message":
            "No characters were found in this book. Only characters with a name of their own are picked up, not ones "
            "known by a role or description (\"the captain\", \"the old woman\"). If somebody should have been found, "
            "use Start fresh: a normal run skips the chapters already read." if found
            else "No character notes found -- run Phase A first."})
        return []

    # Read once, up front: every entry in it is FROZEN (see assign_to_frozen
    # and freeze_merge), and B2 preserves the fields the note schema doesn't
    # carry from it.
    existing_characters = []
    _db_path = vault.book_dir(vault_path, book_name) / "characters.json"
    if _db_path.is_file():
        try:
            existing_characters = json.loads(_db_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            existing_characters = []
    existing_characters = [c for c in existing_characters if isinstance(c, dict) and c.get("name")]
    existing_by_name = {}
    for c in existing_characters:
        existing_by_name.setdefault(c["name"], c)
    names_before = set(existing_by_name)
    frozen_names_norm = {validation.normalized_name(n): n for n in existing_by_name}
    taken_by_name = taken_names(existing_characters)

    # Assign first: a note that already belongs to a frozen character goes
    # straight to it, with no LLM call. Only the leftovers are clustered.
    assignment, proposals = assign_to_frozen(notes, existing_characters, characters_dir)

    raw_checkpoint = None
    if skip_existing and _clusters_checkpoint_path(vault_path, book_name).is_file():
        try:
            raw_checkpoint = json.loads(_clusters_checkpoint_path(vault_path, book_name).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raw_checkpoint = None
    # The last clustering is a record of judgment merges too ("the old man" in
    # "Elder Marn"), and while it still matches these notes its indices are
    # valid: a note it put in a frozen character's cluster stays there, even
    # where that character's page is missing.
    if (raw_checkpoint or {}).get("notes_hash") == _hash_notes(notes) \
            and raw_checkpoint.get("source") == CLUSTERS_FROM_LLM:
        for c in raw_checkpoint.get("clusters") or []:
            owner = c.get("profile_name") or c.get("canonical_name")
            if owner in existing_by_name:
                for m in c.get("members") or []:
                    if isinstance(m, int) and 0 <= m < len(notes):
                        assignment.setdefault(m, owner)
    frozen_members = {}
    for i, owner in sorted(assignment.items()):
        frozen_members.setdefault(owner, []).append(i)
    leftover_idx = [i for i in range(len(notes)) if i not in assignment]
    leftover_notes = [notes[i] for i in leftover_idx]
    if existing_by_name:
        progress_callback({"message": f"Phase B1: {len(assignment)} of {len(notes)} note(s) belong to "
                                      f"{len(frozen_members)} established character(s); "
                                      f"{len(leftover_notes)} left to cluster."})

    def reusable_leftover_clusters():
        """B1's answer for exactly these leftovers, if a checkpoint holds one:
        recorded for them (`leftovers`), or -- a checkpoint from before the
        frozen cast, or the same note set -- the whole-book clustering cut
        down to them."""
        lo = (raw_checkpoint or {}).get("leftovers") or {}
        if lo.get("notes_hash") == _hash_notes(leftover_notes) and lo.get("source") == CLUSTERS_FROM_LLM:
            return [dict(c, members=list(c.get("members") or [])) for c in lo.get("clusters") or []]
        whole = _load_clusters_checkpoint(vault_path, book_name, notes, progress_callback)
        if whole is None:
            return None
        position = {g: k for k, g in enumerate(leftover_idx)}
        cut = []
        for c in whole:
            if c.get("frozen"):
                continue
            members = [position[m] for m in c.get("members") or [] if m in position]
            if members:
                cut.append(dict(c, members=members))
        return cut

    clusters_source = CLUSTERS_FROM_LLM
    b1 = [] if not leftover_notes else (reusable_leftover_clusters() if skip_existing else None)
    reused_clusters = b1 is not None
    if reused_clusters:
        if leftover_notes:
            progress_callback({"message": f"Phase B1: reusing checkpointed clustering -> {len(b1)} canonical character(s)."})
    else:
        # B1 is one monolithic LLM call over every leftover note at once (needed
        # so the model sees all aliases together for clustering) -- unlike
        # Phase A/B2's per-unit loops, there's no sub-progress to report
        # mid-call, hence the "_running" phase marker instead of a
        # current/total pair: it's the frontend's cue to show an
        # indeterminate/elapsed-time indicator rather than nothing at all.
        progress_callback({
            "phase": "phase_b1_running",
            "message": f"Phase B1: clustering {len(leftover_notes)} character note(s) (single LLM call, no incremental progress)...",
        })
        b1 = cluster_aliases(leftover_notes, progress_callback=progress_callback, reasoning_effort=reasoning_effort)
        # A structurally valid clustering can still be a failed one. B1 once
        # returned 501 clusters for 501 notes -- a correct partition that
        # merged nothing, producing a cast of 539 entries for 116 people.
        # Treat that as a failure so the fallback (exact-name grouping) runs
        # and is reported, rather than being cached and reused. See #17, #16.
        if b1:
            problems = validation.cluster_partition(b1, leftover_notes)
            if problems:
                progress_callback({"message": f"Phase B1: rejecting the clustering -- {problems[0]}"})
                b1 = []
                clusters_source = CLUSTERS_FROM_FALLBACK
        if not b1:
            # Was a silent `or default_clusters(notes)`. B1 failing every
            # retry is invisible otherwise: the run continues, B2 finishes
            # unusually fast because every cluster holds one note, and the
            # only symptom is a cast several times too large -- which reads
            # as a bad book, not a failed call. Say so.
            b1 = default_clusters(leftover_notes)
            clusters_source = CLUSTERS_FROM_FALLBACK
            progress_callback({
                "message": f"Phase B1: clustering FAILED after {CLUSTER_MAX_RETRIES} attempt(s). "
                           f"Falling back to exact-name grouping only: {len(b1)} cluster(s) "
                           f"from {len(leftover_notes)} note(s). Characters known under two different names "
                           f"will NOT be merged -- worth re-running Phase B before narrating.",
            })

    # Runs on REUSED checkpoints too: a checkpoint written by a lossy B1 call
    # still hashes correctly and would otherwise be reused, minus its dropped
    # characters, forever.
    repair_cluster_coverage(b1, leftover_notes, progress_callback)
    leftovers_record = {"notes_hash": _hash_notes(leftover_notes), "clusters": b1, "source": clusters_source}

    # One cluster per frozen character with notes, in the cast's order, then
    # the leftovers' -- global note indices, as every reader of the checkpoint
    # expects. A leftover cluster never takes a frozen name (that would be a
    # silent join); one that LOOKS like a frozen character is a link proposal.
    clusters = [{"canonical_name": name, "profile_name": name, "members": frozen_members[name], "frozen": True}
                for name in existing_by_name if name in frozen_members]
    frozen_index = speaker_matching.build_alias_index(existing_characters) if existing_characters else None
    link_candidates = {}
    for c in b1:
        members = [leftover_idx[m] for m in c.get("members") or [] if 0 <= m < len(leftover_idx)]
        if not members:
            continue
        cluster = {k: v for k, v in c.items() if k not in ("members", "frozen")}
        cluster["members"] = members
        own = cluster.get("canonical_name") or notes[members[0]].get("character", "unknown")
        if validation.normalized_name(own) in frozen_names_norm:
            free = [notes[m].get("character") for m in members
                    if notes[m].get("character")
                    and validation.normalized_name(notes[m]["character"]) not in frozen_names_norm]
            renamed = free[0] if free else f"{own} (new)"
            progress_callback({"message": f"Phase B1: a new {len(members)}-note cluster was named {own!r}, an "
                                          f"established character -- kept apart as {renamed!r}; see proposals."})
            cluster["canonical_name"] = renamed
            cluster.pop("profile_name", None)
            link_candidates.setdefault(len(clusters), set()).add(frozen_names_norm[validation.normalized_name(own)])
        if frozen_index is not None:
            for note in (notes[m] for m in members):
                for label in [note.get("character")] + list(note.get("aliases") or []):
                    hit = speaker_matching.match_speaker(label, frozen_index) if label else None
                    if hit:
                        link_candidates.setdefault(len(clusters), set()).add(hit)
        clusters.append(cluster)

    _save_clusters_checkpoint(vault_path, book_name, notes, clusters, clusters_source, leftovers=leftovers_record)
    if not reused_clusters:
        progress_callback({
            "phase": "phase_b1_complete",
            "message": f"  -> {len(clusters)} canonical character(s)",
            "raw_notes": len(notes), "clusters": len(clusters),
        })

    # One call per character, as many at once as the pool has slots. This ran
    # one at a time while BIG_CONTEXT_MODEL was a single 256k slot; it is the
    # pooled preset now (every card's workers), and a consolidation prompt fits
    # one of its slots. Measured on a full book over three cards (2026-10-08):
    # 41 consolidations back to back on one card, ~16 min, every other card idle.
    workers = max(1, min(llm.parallel_slots(llm.BIG_CONTEXT_MODEL), len(clusters) or 1))
    progress_callback({"message": f"Phase B2: consolidating {len(clusters)} character(s), {workers} at a time..."})

    # Built once: it parses every consolidated page, and it is the fallback that
    # reattaches a cluster to a page filed under a different name.
    notes_by_hash = _notes_by_member_hash(characters_dir)

    def process(cluster):
        """(character for characters.json, reused?, page name, [proposal])."""
        member_notes = [notes[i] for i in cluster.get("members", []) if 0 <= i < len(notes)]
        if not member_notes:
            return None, False, None, []
        frozen = existing_by_name.get(cluster["canonical_name"]) if cluster.get("frozen") else None
        canonical_name = cluster.get("canonical_name") or member_notes[0].get("character", "unknown")
        existing_path = _find_cluster_note(characters_dir, cluster, canonical_name,
                                           member_notes, notes_by_hash)
        rederive = bool(frozen and frozen.get(REDERIVE_KEY))
        if skip_existing and existing_path is not None and not rederive:
            existing = _parse_final_note(existing_path)
            if existing and existing.get("member_notes_hash") == _hash_notes(member_notes):
                # Pin the link (by the caller), so a page found the slow way
                # (by content) is found the exact way next run.
                page_name = existing.get("name") or canonical_name
                if frozen is not None:
                    entry, _ = freeze_merge(frozen, existing, member_notes, fresh=False, book_name=book_name,
                                            taken=taken_by_name.get(frozen["name"]))
                    return entry, True, page_name, []
                return _merged(existing), True, page_name, []
        profile = consolidate_character(member_notes, progress_callback=progress_callback, reasoning_effort=reasoning_effort)
        fallback = profile is None
        if fallback:
            progress_callback({"message": f"{canonical_name}: consolidation gave no usable answer -- writing a "
                                          f"merged page so the character is kept; the next run consolidates it again."})
            profile = _naive_merge(member_notes)
        profile["chapters_present"] = sorted({str(n.get("chapter")) for n in member_notes}, key=str)
        profile.update(compute_disagreement(member_notes))
        if frozen is not None:
            # The established name and identity win; see freeze_merge.
            entry, found = freeze_merge(frozen, profile, member_notes, fresh=not fallback, book_name=book_name,
                                        taken=taken_by_name.get(frozen["name"]))
            if profile.get("name") and profile["name"] != frozen["name"]:
                progress_callback({"message": f"Kept established name {frozen['name']!r} "
                                              f"(consolidation proposed {profile.get('name')!r})."})
            page = {**profile, **{k: entry.get(k) for k in ("name", "aliases", "chapters_present", *IDENTITY_FIELDS)}}
            write_final_character_note(vault_path, book_name, page, member_notes, fallback=fallback)
            return entry, False, frozen["name"], found
        # A new character may not take an established name either: B2 picks
        # its own name independently of the cluster's (found live: "Wilhelm"
        # consolidated as "Wilhelm of House Granth"), and landing on a frozen
        # one would put two people under one voice.
        if validation.normalized_name(profile.get("name") or "") in frozen_names_norm:
            taken = profile["name"]
            profile["aliases"] = list(profile.get("aliases") or []) + [taken]
            profile["name"] = canonical_name
            progress_callback({"message": f"{canonical_name}: consolidation named it {taken!r}, an established "
                                          f"character -- kept apart; see proposals."})
        write_final_character_note(vault_path, book_name, profile, member_notes, fallback=fallback)
        # Which page this cluster produced. Everything that later looks a
        # consolidated character up keys off it, instead of re-deriving it from
        # a name the next run may pick differently. Recorded by the caller: this
        # runs in a worker thread while the caller serializes `clusters`.
        return _merged(profile), False, profile.get("name") or canonical_name, []

    # Written after *every* cluster, not just once at the end -- found live
    # that a job killed mid-B2 left every Characters/*.md page and the B1
    # checkpoint saved but characters.json -- the one thing the web UI
    # actually reads -- stale, since its only write used to happen after the
    # whole loop finished.
    db_path = vault.book_dir(vault_path, book_name) / "characters.json"

    # Phase B rebuilds characters from Characters/*.md frontmatter, and that
    # frontmatter carries only 12 keys (see write_final_character_note).
    # Everything added *after* consolidation lives nowhere else: voice_seed,
    # voice_mode, archetype, breeze, and every voice_enrichment field. For a
    # frozen character freeze_merge keeps them; for a new one, _merged keeps
    # whatever an entry of the same name already had (none, normally).
    def _merged(profile: dict) -> dict:
        """This run's consolidated fields win; anything the note schema
        doesn't carry is preserved from the entry already on disk. A re-run
        must never DOWNGRADE an established concrete value to "unknown"."""
        base = dict(existing_by_name.get(profile.get("name"), {}))
        for key, value in profile.items():
            if value in _NO_INFO and base.get(key) not in _NO_INFO:
                continue
            base[key] = value
        return base

    # characters.json: every frozen entry in its own place -- the one this run
    # produced for it, else exactly as it was (no notes this run, an orphan-
    # speaker stub, a hand-added character: a frozen character is never
    # dropped) -- then the new characters in their clusters' order.
    produced_frozen, produced_new = {}, {}

    def compose() -> list:
        out, placed = [], set()
        for c in existing_characters:
            name = c["name"]
            if name in produced_frozen and name not in placed:
                out.append(produced_frozen[name])
                placed.add(name)
            else:
                out.append(c)
        return out + [produced_new[i] for i in sorted(produced_new)]

    profiles = compose()
    reused = 0
    start = time.monotonic()
    completed = 0
    cancelled = False
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_cluster = {}
        for position, c in enumerate(clusters):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                progress_callback({"message": "Phase B2 cancelled -- not submitting further clusters."})
                break
            future_to_cluster[executor.submit(process, c)] = position
        for future in as_completed(future_to_cluster):
            # Checked HERE as well as in the submission loop above: submission
            # queues every cluster in milliseconds, so the flag would otherwise
            # never be read again (found live on a 501-cluster run). Cancelling
            # the queued futures leaves at most `workers` calls in flight.
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                dropped = sum(1 for f in future_to_cluster if f.cancel())
                progress_callback({
                    "message": f"Phase B2 cancelled -- dropped {dropped} queued cluster(s); "
                               f"{completed} already consolidated are kept. "
                               f"Waiting only for the {workers} call(s) still in flight.",
                })
                break
            completed += 1
            try:
                profile, was_reused, profile_name, found = future.result()
            except Exception as e:
                progress_callback({
                    "message": f"[{completed}/{len(clusters)}] consolidation failed: {e!r}",
                    "current": completed, "total": len(clusters),
                })
                continue
            if profile:
                position = future_to_cluster[future]
                cluster = clusters[position]
                cluster["profile_name"] = profile_name
                if cluster.get("frozen"):
                    produced_frozen[cluster["canonical_name"]] = profile
                else:
                    produced_new[position] = profile
                    for candidate in sorted(link_candidates.get(position, ())):
                        proposals.append({"kind": "link", "name": profile.get("name"), "candidate": candidate,
                                          "evidence": f"a new character's notes name {candidate!r}"})
                proposals.extend(found)
                profiles = compose()
                fileio.atomic_write_text(db_path, json.dumps(profiles, indent=2, ensure_ascii=False))
                # Persist the cluster -> page link the same way and at the same
                # moment as characters.json: incrementally, so a run killed part
                # way through keeps the links it earned rather than losing them
                # and re-consolidating those clusters next time.
                _save_clusters_checkpoint(vault_path, book_name, notes, clusters, clusters_source,
                                          leftovers=leftovers_record)
                reused += was_reused
                n_chapters = len(profile.get("chapters_present", []))
                elapsed = time.monotonic() - start
                progress_callback({
                    "message": f"[{completed}/{len(clusters)}] {profile.get('name')}: "
                               f"{'reused (unchanged)' if was_reused else 'consolidated'} from "
                               f"{n_chapters} chapter(s) ({elapsed:.0f}s elapsed total)",
                    "current": completed, "total": len(clusters),
                })

    # A REDERIVE_KEY with no notes to re-derive from is spent all the same:
    # it means "the next extraction", not "the next one that finds notes".
    # Only by a run that FINISHED, and never on a character whose own
    # consolidation did not happen (failed, or dropped by a cancel): those keep
    # the flag for the next run. freeze_merge already spent it on the rest.
    unfinished = {c["canonical_name"] for c in clusters if c.get("frozen")} - set(produced_frozen)
    if not cancelled and any(c.get(REDERIVE_KEY) and c.get("name") not in unfinished for c in profiles):
        profiles = [{k: v for k, v in c.items() if k != REDERIVE_KEY or c.get("name") in unfinished}
                    for c in profiles]
    fileio.atomic_write_text(db_path, json.dumps(profiles, indent=2, ensure_ascii=False))

    new_proposals = cast_proposals.add(vault_path, book_name, proposals)
    if new_proposals:
        progress_callback({"message": f"{new_proposals} change(s) to established characters proposed, not "
                                      f"applied (a different sex or age, a possible duplicate, a new character "
                                      f"that looks like an existing one) -- review them on the Cast tab."})

    dropped = names_before - {p.get("name") for p in profiles}
    if dropped:
        # Cannot happen through this function any more (a frozen character is
        # never dropped); kept as the alarm it was, in case something does.
        progress_callback({"message": f"WARNING: {len(dropped)} established character(s) missing after Phase B: "
                                      f"{', '.join(sorted(dropped)[:8])}."})

    elapsed_total = time.monotonic() - start
    progress_callback({
        "phase": "phase_b2_complete",
        "message": f"Phase B2 finished: {len(clusters)} character(s) in {elapsed_total:.0f}s ({reused} reused unchanged)",
        "elapsed_s": round(elapsed_total, 1), "canonical_characters": len(profiles), "reused": reused,
    })
    progress_callback({"message": f"Wrote {len(profiles)} character(s) to {db_path}"})

    # Reconcile what was just written against the notes written alongside it.
    # Free, and it closes the gap that let three labelling generations of dead
    # identities accumulate: nothing had ever compared the two, so an orphan
    # note stayed dormant until skip_existing resurrected it by name.
    issues = cast_note_issues(vault_path, book_name)
    if issues:
        progress_callback({
            "phase": "cast_reconciliation",
            "message": f"WARNING: the cast and its notes disagree in {len(issues)} way(s) -- "
                       f"this is stale state, not a model failure:",
            "issues": issues,
        })
        for issue in issues:
            progress_callback({"message": f"  - {issue}"})

    return profiles


def reconsolidate_character(
    vault_path: Path, book_name: str, character_name: str, reasoning_effort: str = "low",
) -> dict:
    """Re-run Phase B2 consolidation for ONE already-clustered character,
    using whatever consolidate_character's prompt currently says -- lets a
    prompt fix (e.g. the age/sex evidence-quality guidance) benefit an
    already-extracted character without a full Phase A/B rerun. Reuses the
    exact member_notes a full run would use (same B1-checkpoint-based
    lookup as backfill_disagreement_flags, same "matched by cluster
    canonical_name" caveat -- a character consolidation later renamed away
    from its cluster's initial name hint won't be found this way).

    Does NOT write anything to disk or touch characters.json -- this is a
    suggestion for a human to review and apply (or not) via the normal
    character-edit endpoint, not an automatic overwrite. Raises ValueError
    if the B1 checkpoint is missing/stale, or if no cluster matches
    character_name.
    """
    notes = read_character_notes(vault_path, book_name)
    clusters = _load_clusters_checkpoint(vault_path, book_name, notes)
    if clusters is None:
        raise ValueError("B1 checkpoint (.clusters.json) is missing or stale for the current notes -- rerun Phase B1 first.")
    cluster = next((c for c in clusters if c.get("canonical_name") == character_name), None)
    if cluster is None:
        raise ValueError(f"No cluster found for {character_name!r} -- it may have been renamed by a previous consolidation.")
    member_notes = [notes[i] for i in cluster.get("members", []) if 0 <= i < len(notes)]
    if not member_notes:
        raise ValueError(f"Cluster for {character_name!r} has no member notes.")
    profile = consolidate_character(member_notes, reasoning_effort=reasoning_effort) or _naive_merge(member_notes)
    profile.update(compute_disagreement(member_notes))
    return profile


def backfill_disagreement_flags(vault_path: Path, book_name: str) -> dict:
    """One-off migration for a book that was already through Phase B2
    before compute_disagreement existed: re-derive age_values/
    age_disagreement/sex_values/sex_disagreement for every already-
    consolidated character straight from the still-on-disk Phase A notes +
    the B1 clustering checkpoint -- no LLM call, no re-extraction, no
    re-consolidation.

    Requires the B1 checkpoint (.clusters.json) to still be valid for the
    CURRENT note set (same notes_hash check _load_clusters_checkpoint
    already does) -- that's what makes trusting cluster["members"]'
    positional indices into read_character_notes() safe here.

    Matches each cluster to a characters.json entry by exact name (cluster
    order isn't the same as characters.json order, since run_phase_b writes
    profiles in LLM-completion order, not cluster order). A cluster with no
    exact-name match is reported under "unmatched", never guessed.

    Returns {"updated": [names], "unmatched": [names], "clusters_stale": bool}.
    """
    notes = read_character_notes(vault_path, book_name)
    clusters = _load_clusters_checkpoint(vault_path, book_name, notes)
    if clusters is None:
        return {"updated": [], "unmatched": [], "clusters_stale": True}

    db_path = vault.book_dir(vault_path, book_name) / "characters.json"
    if not db_path.is_file():
        return {"updated": [], "unmatched": [], "clusters_stale": False}
    characters = json.loads(db_path.read_text(encoding="utf-8"))
    by_name = {c.get("name"): c for c in characters}

    updated, unmatched = [], []
    for cluster in clusters:
        canonical_name = cluster.get("canonical_name") or "unknown"
        member_notes = [notes[i] for i in cluster.get("members", []) if 0 <= i < len(notes)]
        if not member_notes:
            continue
        target = by_name.get(canonical_name)
        if target is None:
            unmatched.append(canonical_name)
            continue
        target.update(compute_disagreement(member_notes))
        note_path = vault.book_dir(vault_path, book_name) / "Characters" / f"{_safe_filename(canonical_name)}.md"
        if note_path.is_file():
            write_final_character_note(vault_path, book_name, target, member_notes)
        updated.append(canonical_name)

    fileio.atomic_write_text(db_path, json.dumps(characters, indent=2, ensure_ascii=False))
    return {"updated": updated, "unmatched": unmatched, "clusters_stale": False}


# -- orphan speaker fallback (unmatched script speaker labels -> generic archetype voice) --------------------


ORPHAN_DEMOGRAPHICS_PROMPT_TEMPLATE = llm.load_prompt("prompt_to_infer_orphan_speaker_demographics")
ORPHAN_DEMOGRAPHICS_MAX_TOKENS = 4000
ORPHAN_DEMOGRAPHICS_MAX_RETRIES = 3


def _validate_orphan_demographics(response: str) -> dict:
    result = llm.parse_json_object(response)
    if result is None:
        return None
    if result.get("sex") not in ("male", "female", "unknown"):
        return None
    if result.get("age_bucket") not in ("child", "teenager", "young_adult", "middle_aged", "senior"):
        return None
    return result


def infer_orphan_speaker_demographics(speaker_label: str, sample_lines: list, progress_callback=None, reasoning_effort: str = "low") -> dict:
    """One LLM call, resolving sex/age_bucket for a script speaker with no
    characters.json entry at all -- from just the raw label and a few of
    their actual lines, unlike voice_enrichment.enrich_character which
    needs sex already known plus a real voice_description/character_arc.
    Returns None if every retry failed.
    """
    lines_block = "\n".join(f'- "{line}"' for line in sample_lines) or "(no dialogue captured)"
    prompt = (
        ORPHAN_DEMOGRAPHICS_PROMPT_TEMPLATE
        .replace("{speaker_label}", speaker_label)
        .replace("{sample_lines}", lines_block)
    )
    return llm.chat_with_retry(
        prompt, ORPHAN_DEMOGRAPHICS_MAX_TOKENS, ORPHAN_DEMOGRAPHICS_MAX_RETRIES, "orphan_demographics",
        _validate_orphan_demographics, reasoning_effort=reasoning_effort, progress_callback=progress_callback,
    )


def resolve_orphan_speakers(
    vault_path: Path, book_name: str, progress_callback=_print_event, cancel_event=None, reasoning_effort: str = "low",
    labels=None,
) -> dict:
    """Give every script speaker that resolve_chapter_units currently drops
    silently (no characters.json entry, no alias match -- see
    speaker_matching.match_speaker) a real stub profile routed to the
    nearest-matching generic archetype voice, so their lines actually get
    narrated instead of vanishing.

    Per orphan: infer sex/age_bucket from their label + real dialogue
    (infer_orphan_speaker_demographics), assign an archetype via the exact
    same nearest-bucket/round-robin logic cast-tiering uses
    (generic_cast.resolve_archetype), then append as a new characters.json
    entry with voice_mode="archetype" -- once persisted, resolve_
    chapter_units's existing archetype-mode handling picks it up for free,
    no narration.py changes needed. The new entry's own `name` becomes
    exactly-matchable going forward (build_alias_index indexes every
    character's name unconditionally), so a second run against the same
    book is naturally idempotent without extra bookkeeping here.

    Deliberately excludes pronoun/generic-title labels (a bare "I", "he",
    "sir", ...) -- see collect_unmatched_speaker_samples's docstring for
    why giving one of those its own fixed voice would be actively harmful,
    not just unhelpful.

    Returns {"added": [{"name", "sex", "age_bucket", "archetype", "line_count"}],
             "failed": [raw_speaker_label]}.
    """
    characters_path = vault.book_dir(vault_path, book_name) / "characters.json"
    characters = json.loads(characters_path.read_text(encoding="utf-8"))
    # `labels` must be the units that currently exist. This function WRITES to
    # characters.json, so reading a script stranded by an earlier labelling
    # scheme does not just miscount -- it mints stub cast members for speakers
    # that no live chapter contains, and they persist after the stale file is
    # gone. The caller knows the live labels; this module must not guess.
    orphans = speaker_matching.collect_unmatched_speaker_samples(vault_path, book_name, characters,
                                                                labels=labels)

    if not orphans:
        progress_callback({"message": "No unmatched speakers found -- nothing to do."})
        return {"added": [], "failed": []}

    # Always DEFAULT_MODEL here; its slot count is asked of the server per run.
    workers = llm.parallel_slots()
    progress_callback({
        "message": f"{len(orphans)} unmatched speaker(s) found, inferring demographics with {workers} parallel worker(s)...",
        "current": 0, "total": len(orphans),
    })

    def process(label, info):
        result = infer_orphan_speaker_demographics(label, info["lines"], progress_callback=progress_callback, reasoning_effort=reasoning_effort)
        return label, info, result

    demographics = {}
    failed = []
    completed = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_label = {}
        for label, info in orphans.items():
            if cancel_event is not None and cancel_event.is_set():
                progress_callback({"message": "Cancelled -- not submitting further speakers."})
                break
            future_to_label[executor.submit(process, label, info)] = label
        for future in as_completed(future_to_label):
            completed += 1
            label = future_to_label[future]
            try:
                _, info, result = future.result()
            except Exception as e:
                progress_callback({"message": f"[{completed}/{len(orphans)}] {label}: failed ({e!r})", "current": completed, "total": len(orphans)})
                # A whole run failing identically is almost never the model
                # being indecisive -- it is one cause repeated. Recording the
                # exception is what tells those two apart afterwards.
                errlog.record("orphan_speaker", f"{label}: demographics inference raised",
                              exc=e, book=book_name, label=label)
                failed.append(label)
                continue
            if result is None:
                progress_callback({"message": f"[{completed}/{len(orphans)}] {label}: failed (every retry returned an invalid response)", "current": completed, "total": len(orphans)})
                errlog.record("orphan_speaker", f"{label}: every retry returned an invalid response",
                              book=book_name, label=label, model=llm.DEFAULT_MODEL)
                failed.append(label)
                continue
            demographics[label] = result
            progress_callback({"message": f"[{completed}/{len(orphans)}] {label}: {result['sex']}/{result['age_bucket']}.", "current": completed, "total": len(orphans)})

    # Archetype assignment is sequential (not inside the thread pool above)
    # -- resolve_archetype mutates a shared round-robin cursor, same
    # single-threaded convention classify_cast already uses for the exact
    # same reason (consecutive same-bucket orphans should alternate _1/_2,
    # not race each other for the same cursor slot).
    cursor = {}
    new_characters = []
    added_summary = []
    for label, info in orphans.items():
        result = demographics.get(label)
        if result is None:
            continue
        stub = {
            "name": label.title(),
            "aliases": [label] if label != label.title() else [],
            "sex": result["sex"],
            "age_bucket": result["age_bucket"],
            "chapters_present": info["chapters"],
            "voice_mode": "archetype",
        }
        stub["archetype"] = generic_cast.resolve_archetype(stub, cursor)
        new_characters.append(stub)
        added_summary.append({
            "name": stub["name"], "sex": stub["sex"], "age_bucket": stub["age_bucket"],
            "archetype": stub["archetype"], "line_count": info["line_count"],
        })

    added_count = characters_store.add_characters(characters_path, new_characters, progress_callback=progress_callback)
    progress_callback({"message": f"Added {added_count} fallback character(s), {len(failed)} failed."})
    return {"added": added_summary, "failed": failed}

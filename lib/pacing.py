"""Chapter pacing: trim the silence the TTS left, then insert deliberate gaps.

Chapter assembly was a plain butt-splice of normalized clips, so the gap
between any two lines was whatever silence the model happened to leave on
their edges. Measured across 120 real clips:

    leading silence    median 144 ms   mean 244 ms   p90 660 ms   max  832 ms
    trailing silence   median 124 ms   mean 132 ms   p90 236 ms   max  664 ms
    gap at a splice    median 292 ms   mean 377 ms   p90 778 ms   max 1248 ms

7.3% of runtime was clip-edge silence, and the gap varied by more than 4x
with no relationship to the text. Leading silence is the worse half -- twice
the mean of trailing and far more variable -- because the model takes an
inconsistent run-up before speaking, which a listener hears as hesitation.

So: trim both edges to a fixed margin, then insert a gap chosen by what
actually changed between the two lines. The point is not shorter pauses, it
is *intentional* ones -- a scene break and a mid-paragraph continuation
should not sound the same, and today they do.

Fade ramps, not crossfades. Because a gap of silence is inserted between
clips, there is nothing to crossfade into; the risk trimming introduces is a
click when a cut lands mid-waveform, and a few milliseconds of fade at each
edge removes it. A true crossfade overlaps two clips, which is right only
where the gap is negative -- one character talking over another -- and wrong
everywhere else, since adjacent chunks are usually different speakers and
blending them doubles the voice.
"""
import contextlib
import re
import wave
import vault
from pathlib import Path

import numpy as np

# All durations in milliseconds. Defaults are a starting point to judge by
# ear, not measured optima -- the whole set is meant to be user-tunable,
# because how much air a book wants is a property of its prose style.
DEFAULTS = {
    # Off means assemble exactly as before -- a plain butt-splice of
    # normalized clips. Kept as a real switch rather than "set every gap to
    # zero", because those are different things: zero gaps still trims and
    # fades, which is itself a change to the audio.
    "enabled": True,
    "trim_lead_ms": 60,        # silence kept before speech starts
    "trim_tail_ms": 90,        # silence kept after speech ends
    "fade_ms": 10,             # ramp at each trimmed edge; declick only
    "gap_same_speaker_ms": 180,     # same voice, same paragraph: keep it moving
    "gap_speaker_change_ms": 380,   # a different voice takes over
    "gap_narrator_switch_ms": 420,  # character <-> narrator: enforce the handoff
    "gap_paragraph_ms": 650,        # a paragraph break in the source
    "gap_scene_break_ms": 1400,     # a scene break ("***") in the source
    "gap_trailing_off_ms": 700,     # previous line ended in an ellipsis
    "gap_interrupted_ms": 60,       # previous line was cut off mid-word
    "silence_floor": 0.02,     # fraction of peak counted as "not speech"
}

NARRATOR_LABELS = {"NARRATOR", "Narrator"}


def _read_wav(path: Path):
    with contextlib.closing(wave.open(str(path), "rb")) as w:
        rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    if channels == 2:
        audio = audio.reshape(-1, 2).mean(axis=1)
    return audio, rate, width


def speech_bounds(audio: np.ndarray, floor: float) -> tuple:
    """(first, last) sample indices of speech, or None when the clip is silent."""
    if audio.size == 0:
        return None
    envelope = np.abs(audio)
    peak = envelope.max()
    if peak <= 0:
        return None
    voiced = np.flatnonzero(envelope > peak * floor)
    if voiced.size == 0:
        return None
    return int(voiced[0]), int(voiced[-1])


def trim_clip(audio: np.ndarray, rate: int, settings: dict) -> np.ndarray:
    """Trim to a fixed margin around the speech and fade both edges.

    Never trims INTO speech: the margin is clamped to what the clip actually
    has, so a clip that starts abruptly is left alone rather than clipped
    tighter than its own first syllable.
    """
    bounds = speech_bounds(audio, settings["silence_floor"])
    if bounds is None:
        return audio[:0]
    first, last = bounds
    lead = int(rate * settings["trim_lead_ms"] / 1000)
    tail = int(rate * settings["trim_tail_ms"] / 1000)
    start = max(0, first - lead)
    end = min(audio.size, last + tail)
    clip = audio[start:end].copy()

    fade = int(rate * settings["fade_ms"] / 1000)
    if fade > 0 and clip.size > fade * 2:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        clip[:fade] *= ramp
        clip[-fade:] *= ramp[::-1]
    return clip


def speaker_of(unit: dict) -> str:
    """Who this unit is voiced as.

    Resolved narration units carry `character` (the canonical name matched
    from the script's raw speaker label) -- NOT `speaker`, which only exists
    on the raw script lines. Reading the wrong one is silent: every unit
    returns None, every comparison says "same speaker", and the speaker rules
    below never fire. Measured on a real chapter that way: 186 of 186
    boundaries reported as same-speaker in a chapter with eight voices.
    """
    return (unit.get("character") or unit.get("speaker") or "").strip()


def _is_narrator(speaker: str) -> bool:
    return (speaker or "").strip().upper() == "NARRATOR"


def gap_for(previous: dict, current: dict, settings: dict) -> tuple:
    """(milliseconds, why) for the gap between two consecutive units.

    Order matters: the most specific signal wins. An interruption is checked
    before anything else because a cut-off line is the one case where a
    normal pause would actively contradict the text.
    """
    if previous is None:
        return 0, "chapter start"
    if current.get("paragraph_break") == "scene":      # text_chunking.SCENE_BREAK
        return settings["gap_scene_break_ms"], "scene break"

    prev_text = (previous.get("text") or "").rstrip()
    if prev_text.endswith(("—", "--", "–")):
        return settings["gap_interrupted_ms"], "interrupted"
    if prev_text.endswith(("…", "...")):
        return settings["gap_trailing_off_ms"], "trailing off"
    if current.get("paragraph_break"):
        return settings["gap_paragraph_ms"], "paragraph break"

    prev_speaker, speaker = speaker_of(previous), speaker_of(current)
    if _is_narrator(prev_speaker) != _is_narrator(speaker):
        return settings["gap_narrator_switch_ms"], "narrator handoff"
    if (prev_speaker or "") != (speaker or ""):
        return settings["gap_speaker_change_ms"], "speaker change"
    return settings["gap_same_speaker_ms"], "same speaker"


def chunk_offsets(clips: list, units: list, settings: dict = None) -> list:
    """Where each chunk begins inside the assembled chapter, in seconds.

    Reads the same clips and applies the same trim and gap rules as
    assemble() without writing audio, so a caller can ask "how far into this
    chapter does chunk N start" -- which is what places a chapter marker on
    a boundary that falls in the middle of an extraction unit.
    """
    return timeline(clips, units, settings)[0]


def timeline(clips: list, units: list, settings: dict = None) -> tuple:
    """(chunk_offsets, end): the offsets above, plus where the assembled
    chapter ends -- what a caller checks the real file's duration against.

    Must stay in lockstep with assemble(); both walk the clips through
    trim_clip() and gap_for() in the same order, so a change to one that is
    not made to the other would silently move every marker. That includes
    the first gap: assemble() inserts one only after a clip it kept, so a
    leading clip that trims to nothing adds no gap here either.
    """
    settings = {**DEFAULTS, **(settings or {})}
    offsets, position, previous, started = [], 0.0, None, False
    for path, unit in zip(clips, units):
        audio, rate, _ = _read_wav(Path(path))
        clip = _shaped(audio, rate, settings)
        if clip.size == 0:
            offsets.append(None)
            continue
        gap_ms, _ = _gap(previous, unit, settings)
        if gap_ms > 0 and started:
            position += gap_ms / 1000
        offsets.append(position)
        position += clip.size / rate
        previous, started = unit, True
    return offsets, position


def _shaped(audio: np.ndarray, rate: int, settings: dict) -> np.ndarray:
    """A clip as it goes into the chapter: trimmed and faded with pacing on,
    untouched with it off (silent clips included -- off is a butt-splice)."""
    return trim_clip(audio, rate, settings) if settings.get("enabled") else audio


def _gap(previous, unit, settings: dict) -> tuple:
    return gap_for(previous, unit, settings) if settings.get("enabled") else (0, "pacing off")


def assemble(clips: list, units: list, destination: Path, settings: dict = None) -> dict:
    """Trim, gap and concatenate one chapter into `destination`.

    Honours `enabled`: off is a plain butt-splice of the clips as they are --
    no trim, no fade, no gap. Every assembly path goes through here (a single
    chapter's render, a pooled render, re-assembly), so a chapter sounds the
    same whichever one built it (issue #58).

    `clips` are paths in playback order; `units` the matching metadata
    (speaker, text, paragraph_break). Returns a summary including a count of
    each gap reason, which is what makes the result reviewable -- "412 same
    speaker, 190 paragraph break, 3 interrupted" says more about whether the
    rules fired correctly than the finished duration does.
    """
    settings = {**DEFAULTS, **(settings or {})}
    if not clips:
        raise ValueError("No clips to assemble.")

    pieces, reasons, rate, width = [], {}, None, 2
    trimmed_ms = inserted_ms = 0.0
    previous = None
    for path, unit in zip(clips, units):
        audio, clip_rate, clip_width = _read_wav(Path(path))
        rate = rate or clip_rate
        width = clip_width
        if clip_rate != rate:
            raise ValueError(f"{Path(path).name} is {clip_rate} Hz but the chapter is {rate} Hz.")
        original = audio.size
        clip = _shaped(audio, rate, settings)
        if clip.size == 0:
            continue
        trimmed_ms += (original - clip.size) / rate * 1000

        gap_ms, why = _gap(previous, unit, settings)
        reasons[why] = reasons.get(why, 0) + 1
        if gap_ms > 0 and pieces:
            pieces.append(np.zeros(int(rate * gap_ms / 1000), dtype=np.float32))
            inserted_ms += gap_ms
        pieces.append(clip)
        previous = unit

    if not pieces:
        raise ValueError("Every clip was silent.")

    combined = np.concatenate(pieces)
    np.clip(combined, -32768, 32767, out=combined)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(wave.open(str(destination), "wb")) as w:
        w.setnchannels(1)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(combined.astype(np.int16).tobytes())

    return {
        "path": str(destination),
        "seconds": combined.size / rate,
        "clips": len(clips),
        "trimmed_seconds": trimmed_ms / 1000,
        "inserted_seconds": inserted_ms / 1000,
        "gap_reasons": reasons,
    }


# -- paragraph boundaries ----------------------------------------------------

PARAGRAPH_FIELD = "paragraph_break"
_PROBE_CHARS = 40


# How far ahead of the cursor a line is allowed to match. Generous enough to
# skip a stat block or a passage the chunker dropped, tight enough that a
# common short phrase cannot match somewhere else entirely.
_SEARCH_WINDOW = 4000


def _probe_pattern(text: str, max_words: int = 8) -> "re.Pattern | None":
    """A whitespace-insensitive matcher for a line's opening words.

    Whitespace differs between the script and the source more than expected:
    LitRPG stat blocks come back with blank lines where the source has single
    newlines, and the source carries non-breaking spaces. Matching literally
    lost lines that are plainly present.
    """
    words = re.findall(r"[^\s]+", text)[:max_words]
    if not words:
        return None
    return re.compile(r"\s+".join(re.escape(w) for w in words))


def annotate_paragraph_breaks(lines: list, source_text: str) -> int:
    """Mark each script line that starts a new paragraph in the source.

    Sets `paragraph_break` on every line and returns how many were located.

    Walks the source FORWARD, anchoring each line near where the previous one
    ended, rather than searching the whole span per line. That distinction is
    the whole algorithm: two thirds of the lines in some chapters are one or
    two words ("Rarity", "Magical", "1) Cure Disease" -- LitRPG stat blocks),
    and a one-word probe searched globally matches nothing useful. Anchored,
    those same lines are located by position, because scene chunking never
    reorders anything.

    A line that still cannot be found is left unmarked rather than guessed
    at; the pause then falls back to the speaker rules, which is a worse
    pause than the right one but never a wrong claim about the text.

    In this book's source a paragraph is a single newline (12,472 of them
    against 91 blank lines), so any newline between two consecutive matches
    is a paragraph boundary.

    Called by scene_chunking as a chapter is written, so new books record
    this exactly. tools/backfill_paragraph_breaks.py applies the same
    function to scripts written before the field existed.
    """
    located = 0
    cursor = 0
    previous_end = None
    for line in lines:
        text = (line.get("text") or "").strip()
        line[PARAGRAPH_FIELD] = False
        pattern = _probe_pattern(text)
        if pattern is None:
            continue

        match = pattern.search(source_text, cursor, cursor + _SEARCH_WINDOW)
        if match is None and len(re.findall(r"[^\s]+", text)) >= 4:
            # Long enough to be unambiguous: allow a global search, for a
            # line the chunker moved further than the window allows.
            match = pattern.search(source_text)
        if match is None:
            continue

        located += 1
        if previous_end is not None and match.start() >= previous_end:
            if "\n" in source_text[previous_end:match.start()]:
                line[PARAGRAPH_FIELD] = True
        previous_end = match.end()
        cursor = max(cursor, match.end())
    return located


# -- per-book settings -------------------------------------------------------
# Stored in the vault beside the book rather than in web/config, because they
# describe THIS book's prose style -- how much air a dense LitRPG stat dump
# wants is not how much a slow literary chapter wants -- and because a book
# that is later archived or reopened should carry its own pacing with it.

SETTINGS_FILE = "pacing.json"


def settings_path(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / SETTINGS_FILE


def load_settings(vault_path: Path, book_name: str) -> dict:
    """Stored settings merged onto the defaults. Never raises -- a corrupt
    file falls back to defaults rather than blocking assembly."""
    path = settings_path(vault_path, book_name)
    if not path.is_file():
        return dict(DEFAULTS)
    try:
        import json
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return dict(DEFAULTS)
    return {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}}


def save_settings(vault_path: Path, book_name: str, values: dict) -> dict:
    import json
    import fileio
    merged = {**load_settings(vault_path, book_name),
              **{k: v for k, v in values.items() if k in DEFAULTS}}
    path = settings_path(vault_path, book_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps(merged, indent=2))
    return merged


def locate_units(units: list, source_text: str) -> list:
    """Each unit's character offset within `source_text`, or None.

    Same anchored forward walk as annotate_paragraph_breaks: chunk text is
    the author's wording in document order, so matching each chunk's opening
    words near where the previous one ended resolves reliably even for very
    short chunks that a global search could not place.
    """
    offsets, cursor = [], 0
    for unit in units:
        pattern = _probe_pattern((unit.get("text") or "").strip())
        if pattern is None:
            offsets.append(None)
            continue
        match = pattern.search(source_text, cursor, cursor + _SEARCH_WINDOW) or pattern.search(source_text, cursor)
        if match is None:
            offsets.append(None)
            continue
        offsets.append(match.start())
        cursor = max(cursor, match.end())
    return offsets


# -- chapter marks -----------------------------------------------------------
# Which of the BOOK's own chapters a script line begins. Export reads it to
# place m4b markers, so the contents follow the book rather than our
# extraction units.
#
# Recorded as a FIELD on the line that opens the chapter, NOT as an inserted
# control line. That distinction is load-bearing and was learned the hard way:
# accepted script_enhancement patches are keyed by line INDEX, so inserting a
# line shifts every entry after it, their base_sha guards fail, flatten()
# silently drops them, and the chapter quietly reverts to pristine text.
# Measured when it happened: 28 of 61 chapters flipped from done to partial.
# A field changes no index and no hash -- the same reason paragraph_break is
# a field.

CHAPTER_FIELD = "chapter_start"


def mark_chapter_starts(lines: list, unit: dict, chapters: list, source_text: str) -> int:
    """Tag the line that opens each source chapter falling inside this unit.

    Returns how many were placed. Uses the same anchored matching as
    annotate_paragraph_breaks, and only here, once, when the script is
    written -- everything downstream reads the field instead of matching
    again. A boundary that cannot be placed is skipped rather than guessed
    at: a marker in the wrong place is worse than one chapter missing from
    the contents.
    """
    inside = [c for c in chapters if unit["start"] <= c["start"] < unit["end"]]
    for line in lines:
        line.pop(CHAPTER_FIELD, None)
    if not inside:
        return 0

    span = source_text[unit["start"]:unit["end"]]
    positions, cursor = [], 0
    for line in lines:
        pattern = _probe_pattern((line.get("text") or "").strip())
        if pattern is None:
            positions.append(None)
            continue
        match = pattern.search(span, cursor, cursor + _SEARCH_WINDOW) or pattern.search(span, cursor)
        if match is None:
            positions.append(None)
            continue
        positions.append(match.start())
        cursor = max(cursor, match.end())

    placed = 0
    used = set()
    for chapter in inside:
        target = chapter["start"] - unit["start"]
        at = 0 if target <= 0 else next(
            (i for i, pos in enumerate(positions) if pos is not None and pos >= target and i not in used), None)
        if at is None:
            continue
        used.add(at)
        title = re.sub(r"\s+", " ", (chapter.get("heading") or "").split("\n")[0].strip())
        lines[at][CHAPTER_FIELD] = {"index": chapter["index"], "title": title or f"Chapter {chapter['index']}"}
        placed += 1
    return placed

"""TTS-generation text chunking: never cut mid-word, target ~250 characters,
cap at ~300 -- the sweet-spot range found in this project's own chunk-length
A/B test (test_chunk_length_ab.py, sentence-level clearly beat both a
midpoint 2-way split and a single whole-passage call) and corroborated by
other Qwen3-TTS users independently landing on the same 200-300 character
range with tempo/speedup problems outside it in both directions -- too long
accelerates/rushes, too short is a separate, not-yet-characterized failure
mode (see PROJECT_PLAN.md Open Decisions).

Two-pass: first break the text into sentences and split any single sentence
that alone exceeds MAX_CHARS at its nearest internal clause punctuation
(comma/semicolon/dash) rather than mid-clause; then greedily accumulate
those pieces into chunks, closing a chunk once it reaches TARGET_CHARS --
so every chunk boundary lands on real punctuation, never an arbitrary
character offset.
"""
import re

TARGET_CHARS = 250
MAX_CHARS = 300

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_CLAUSE_SPLIT = re.compile(r"[,;—-]\s+")  # comma, semicolon, em-dash, hyphen


def split_into_sentences(text: str) -> list:
    parts = _SENTENCE_SPLIT.split(text.strip())
    return [p.strip() for p in parts if p.strip()]


def _split_long_sentence(sentence: str, max_chars: int = MAX_CHARS) -> list:
    """A sentence under max_chars is returned as-is. Over that, split at the
    clause-punctuation position closest to (but not past) max_chars, then
    recurse on the remainder -- so a very long sentence yields several
    clause-sized pieces, each still ending on real punctuation. If there's no
    clause punctuation to split on at all, the sentence is returned whole
    rather than cut mid-word; an oversized chunk is a smaller problem than a
    corrupted one.
    """
    if len(sentence) <= max_chars:
        return [sentence]

    positions = [m.end() for m in _CLAUSE_SPLIT.finditer(sentence)]
    under_max = [p for p in positions if p <= max_chars]
    if not under_max:
        if not positions:
            return [sentence]
        split_at = positions[0]
    else:
        split_at = under_max[-1]

    left = sentence[:split_at].strip()
    right = sentence[split_at:].strip()
    if not right:
        return [left]
    return [left] + _split_long_sentence(right, max_chars)


def chunk_for_tts(text: str, target_chars: int = TARGET_CHARS, max_chars: int = MAX_CHARS) -> list:
    """Split `text` into TTS-generation chunks, each ending on real
    punctuation (sentence end where possible, clause punctuation for
    oversized sentences), targeting `target_chars` and never knowingly
    exceeding `max_chars` except for a single unsplit-able long sentence.
    """
    pieces = []
    for sentence in split_into_sentences(text):
        pieces.extend(_split_long_sentence(sentence, max_chars))

    chunks = []
    current = ""
    for piece in pieces:
        candidate = f"{current} {piece}".strip() if current else piece
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = piece
        else:
            current = candidate
        if len(current) >= target_chars:
            chunks.append(current)
            current = ""
    if current:
        chunks.append(current)
    return chunks


def _line_sentence_emotions(line: dict) -> list:
    """Return [(sentence, emotion), ...] for one script line (prompt_to_run_on_chunk's
    output, see PROJECT_PLAN.md's voice pipeline timeline). Falls back to the
    line's overall `emotion` repeated for every sentence if `sentence_emotions`
    is missing or its length doesn't match the actual sentence count --
    real LLM output, so length drift is a real possibility, not a
    theoretical one, and a mismatch shouldn't crash a whole chapter's
    generation over one bad line. `emotion` itself can also be absent --
    real data confirmed it on bare chapter-title lines (e.g. {"speaker":
    "NARRATOR", "text": "Chapter Eleven"}), which the LLM's per-line
    emotion tagging pass skips since they're headings, not performed
    narration -- so that's defaulted too rather than raising.
    """
    sentences = split_into_sentences(line["text"])
    tags = line.get("sentence_emotions")
    if not isinstance(tags, list) or len(tags) != len(sentences):
        return [(s, line.get("emotion", "neutral")) for s in sentences]
    return list(zip(sentences, tags))


# A script line with nothing to speak: no letter or digit in it. The chunker
# turns a scene-break marker into a NARRATOR line ("***"), and a beat of
# silence into a character's "..." -- and narration used to send them to the
# TTS like any line. Breeze cannot end a clip with no words in it: "***" ran
# into its runaway cap on every seed and as a plain clone, on every render of
# the chapter (2026-10-09/10), and the chapter was assembled without it.
SCENE_BREAK = "scene"
_SEPARATOR = re.compile(r"^\s*(?:[*_~=#\-]\s*){3,}$")


def is_silent(text: str) -> bool:
    return not any(c.isalnum() for c in (text or ""))


def fold_silent_lines(lines: list) -> list:
    """`lines` without the ones there is nothing to speak in, each folded into
    the pause before the next spoken line: a separator ("***", "* * *",
    "---") makes it a scene break (`paragraph_break` = SCENE_BREAK), anything
    else ("...", a lone dash) a paragraph break. A chapter mark on a dropped
    line moves to the next one, so no chapter loses its start. Never mutates
    `lines`; a trailing silent line just ends the chapter."""
    out, pause, chapter = [], None, None
    for line in lines:
        text = line.get("text") or ""
        if is_silent(text):
            if _SEPARATOR.match(text) or pause == SCENE_BREAK:
                pause = SCENE_BREAK
            else:
                pause = True
            chapter = chapter or line.get("chapter_start")
            continue
        if pause is not None or chapter:
            line = dict(line)
            if pause == SCENE_BREAK or (pause and not line.get("paragraph_break")):
                line["paragraph_break"] = pause
            if chapter and not line.get("chapter_start"):
                line["chapter_start"] = chapter
            pause, chapter = None, None
        out.append(line)
    return out


def chunk_script_lines(lines: list, target_chars: int = TARGET_CHARS, max_chars: int = MAX_CHARS,
                       min_chars: int = 0) -> list:
    """Expand a chapter's script lines into (sentence, speaker, emotion)
    units, then merge *consecutive* units sharing the same speaker and the
    same emotion into TTS-ready chunks -- never crossing a speaker or
    emotion boundary, never reordering anything, so every chunk still lands
    in exactly its original position in the narrative.

    This is the fix for two separate problems found by ear on real
    generated chapters: (1) very short individual sentences/lines
    (interjections, one-word narrator attribution tags) making poor
    standalone TTS clips, and (2) a single long same-emotion line sounding
    over-acted when forced to sustain one peak emotion evenly across
    several sentences (see prompt_to_run_on_chunk's per-sentence
    "sentence_emotions", which this function consumes). Merging consecutive
    same-speaker/same-emotion sentences -- even across a line boundary --
    gives short fragments more to sit inside of, while never merging across
    an actual emotion or speaker change keeps the over-acting fix intact.

    An initial idea to also merge *non-adjacent* same-character/same-emotion
    content from anywhere in the book (to solve the short-chunk problem via
    bigger batches) was considered and dropped: reassembling generated audio
    back into original narrative order would require cutting a merged clip
    back apart at its original line boundaries, which isn't feasible without
    forced-alignment tooling this pipeline doesn't have. Staying strictly
    adjacent/in-order avoids that problem entirely.

    Returns [(text_chunk, speaker, emotion, paragraph_break), ...] in
    original document order. `paragraph_break` is the flag from the script
    line the chunk STARTS at (SCENE_BREAK for a scene break, which also
    always opens a chunk -- see fold_silent_lines) -- assembly needs to know whether a chunk opens
    a new paragraph in the source, and that is only knowable here, where
    lines are still identifiable before being merged into chunks. Absent from
    older scripts, in which case it is False throughout and pacing falls back
    to the speaker rules.
    """
    units = []  # (sentence, speaker, emotion, paragraph_break, chapter_start)
    for line in lines:
        pending_chapter = None
        speaker = line["speaker"]
        # Handed to the next chunk produced, so assembly can ask "which chunk
        # opens chapter N" without matching any text.
        pending_chapter = line.get("chapter_start") or None
        # Only the FIRST sentence of a line can open a paragraph; the rest
        # continue it.
        first = True
        opens = line.get("paragraph_break")
        opens = SCENE_BREAK if opens == SCENE_BREAK else bool(opens)
        for sentence, emotion in _line_sentence_emotions(line):
            units.append((sentence, speaker, emotion,
                          opens if first else False,
                          pending_chapter if first else None))
            first = False
        pending_chapter = None

    chunks = []
    current_text = ""
    current_speaker = None
    current_emotion = None
    current_break = False
    current_chapter = None

    def flush():
        nonlocal current_text, current_speaker, current_emotion, current_break, current_chapter
        if current_text:
            chunks.append((current_text, current_speaker, current_emotion, current_break, current_chapter))
        current_text = ""
        current_speaker = None
        current_emotion = None
        current_break = False
        current_chapter = None

    for sentence, speaker, emotion, opens_paragraph, opens_chapter in units:
        # Both flags are CONSUMED by the first chunk that takes them, not
        # re-read for every piece. A sentence long enough to split spans
        # several chunks, and re-applying the same flag to each one stamped
        # the marker repeatedly: a chapter-opening line that split produced
        # two "Chapter I" markers in the m4b, the first an 11-second sliver
        # ending where the real one began. Same shape for the paragraph flag,
        # where the cost is a 650 ms pause inserted twice mid-sentence.
        pending_chapter, pending_break = opens_chapter, opens_paragraph
        for piece in _split_long_sentence(sentence, max_chars):
            # A chapter's opening line always starts a chunk. Merged into the
            # chunk before it (same speaker and emotion -- the narrator,
            # nearly always), the chunk adopted the mark and the chapter
            # began up to ~300 characters early: in the m4b, and in the
            # per-chapter export, which cut the previous chapter's last words
            # into the next file (issue #59).
            # A scene break likewise: merged, its pause would vanish.
            boundary_changed = (speaker != current_speaker or emotion != current_emotion
                                or pending_chapter is not None or pending_break == SCENE_BREAK)
            if boundary_changed:
                flush()
                current_text = piece
                current_speaker = speaker
                current_emotion = emotion
                current_break, pending_break = pending_break, False
                if current_chapter is None:
                    current_chapter, pending_chapter = pending_chapter, None
            else:
                candidate = f"{current_text} {piece}".strip()
                if len(candidate) > max_chars:
                    flush()
                    current_text = piece
                    current_speaker = speaker
                    current_emotion = emotion
                    current_break, pending_break = pending_break, False
                    if current_chapter is None:
                        current_chapter, pending_chapter = pending_chapter, None
                else:
                    current_text = candidate
                    if current_chapter is None:
                        current_chapter, pending_chapter = pending_chapter, None
            if len(current_text) >= target_chars:
                flush()
    flush()
    return _absorb_stubs(chunks, min_chars, max_chars) if min_chars else chunks


def clip_starts(texts: list, chunk_texts: list):
    """Where each chunk starts in `texts` (the lines the chunks were built
    from, in order), as [(line position, character offset), ...] -- or None
    when the chunks do not account for the text word for word.

    Chunks are built from sentences and can span lines or cut one, and keep
    no record of either; the script view needs both to show where a clip
    begins. Every piece comes from splitting on whitespace (sentences) or
    after punctuation plus whitespace (clauses) and is rejoined with single
    spaces, so the words are the same sequence on both sides.
    """
    words = [(n, m.start(), m.group()) for n, text in enumerate(texts) for m in re.finditer(r"\S+", text or "")]
    starts, k = [], 0
    for chunk in chunk_texts:
        chunk_words = chunk.split()
        if not chunk_words or [w for _, _, w in words[k:k + len(chunk_words)]] != chunk_words:
            return None
        starts.append(words[k][:2])
        k += len(chunk_words)
    return starts if k == len(words) else None


def _absorb_stubs(chunks: list, min_chars: int, max_chars: int) -> list:
    """Merge any chunk still under `min_chars` into an adjacent same-speaker
    chunk, crossing an emotion boundary if it has to.

    The lower half of the model's working window. Measured over 17,378 real
    chunks: 26.8% come out under 50 characters, and below that the seed
    dominates delivery (drift 2.35x vs 1.26x inside the window; the seed
    moves a short line's rendition ~3x more than any text change does). A
    stub is therefore a worse outcome than a slightly-blended emotion.

    A *post-pass* rather than a rule inside the accumulation loop, which is
    how this was first written and was wrong. Absorbing mid-loop mutates the
    accumulator's emotion, so the next sentence no longer matches it and
    gets flushed alone -- the rule manufactured stubs while removing others
    (measured: 1,354 removed, 71 created), and a listening test caught one
    of the 71 as the single case where the change made things worse. Working
    on the finished chunk list instead makes creating a stub structurally
    impossible: every step strictly merges, so the count only falls.

    The over-acting fix that the emotion boundary exists for is preserved by
    the length condition -- a long same-emotion run is never touched, only
    fragments are, and only until they clear the minimum. Speaker boundaries
    are never crossed.
    """
    chunks = list(chunks)
    merged = True
    while merged:
        merged = False
        for i, (text, speaker, emotion, opens_paragraph, opens_chapter) in enumerate(chunks):
            if len(text) >= min_chars:
                continue
            # Never across a chapter start: the later of the two may not open a
            # chapter, or the merged chunk would carry its mark onto the
            # previous chapter's text. A heading stub still joins the chunk
            # AFTER it, which is its own chapter.
            candidates = [
                j for j in (i - 1, i + 1)
                if 0 <= j < len(chunks)
                and chunks[j][1] == speaker
                and len(text) + 1 + len(chunks[j][0]) <= max_chars
                and not chunks[max(i, j)][4]
                and chunks[max(i, j)][3] != SCENE_BREAK
            ]
            if not candidates:
                continue
            # The shorter neighbour, so a stub prefers to pair with another
            # fragment rather than dilute a full-length chunk's emotion.
            j = min(candidates, key=lambda k: len(chunks[k][0]))
            lo, hi = min(i, j), max(i, j)
            a, b = chunks[lo], chunks[hi]
            joined = f"{a[0]} {b[0]}".strip()
            keep = a if len(a[0]) >= len(b[0]) else b
            # The merged chunk starts where the EARLIER one did, so it opens a
            # paragraph exactly when that one did -- not when the longer of
            # the two happens to.
            chunks[lo:hi + 1] = [(joined, speaker, keep[2], a[3], a[4] or b[4])]
            merged = True
            break
    return chunks

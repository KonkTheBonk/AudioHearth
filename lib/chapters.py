import re

import ebooklib
from bs4 import BeautifulSoup
from ebooklib import epub

import character_modeling
import helper_context
import llm

# Paragraph-start markers: "CHAPTER 1 -- TITLE", "Part Two", "BOOK III", etc.
_KEYWORD_START = re.compile(
    r'(?:^|\n\n)(CHAPTER|Chapter|PART|Part|BOOK|Book)\s+([0-9]+|[IVXLCDM]+|[A-Za-z]+)'
    r'\b[\s:.\-–—]*([A-Z][^\n]{0,80})?'
)
# Paragraph-start markers with no keyword: "BREAKOUT\n1" reconstructed as
# "BREAKOUT 1" (an all-caps title immediately followed by a bare number).
_ALLCAPS_TITLE = re.compile(r"(?:^|\n\n)([A-Z][A-Z '\-]{2,40})\s+([0-9]{1,3})\b")
# CHAPTER can also appear mid-text, glued onto the end of the previous
# paragraph by imperfect PDF paragraph reconstruction (see
# formater._reconstruct_paragraphs) -- safe to match anywhere after a
# sentence boundary since "chapter" is distinctive, unlike "part"/"book"
# which are common enough words to false-positive there.
_CHAPTER_MIDTEXT = re.compile(
    r'(?<=[.!?"”])\s+(CHAPTER|Chapter)\s+([0-9]+|[IVXLCDM]+|[A-Za-z]+)'
    r'\b[\s:.\-–—]*([A-Z][^\n]{0,80})?'
)

# Chapter-like divisions that carry no number and no keyword the patterns
# above look for. Missing these is what put a book's Prologue in the wrong
# place (issue #10): with nothing matching it, the Prologue is not a boundary,
# so it falls into whichever span happens to surround it -- absorbed into the
# first chapter in one volume of the test project, and left inside no chapter
# at all in the other, where 9,876 words including the Prologue sat before the
# first detected heading.
#
# The (?:^|\n\n) anchor is doing real work here beyond marking a paragraph
# start: a book's table of contents lists "Prologue" too, but as one line of a
# run separated by single newlines, so it does not match and the TOC entry is
# not mistaken for the section itself.
#
# Deliberately a short list. "Foreword", "Preface" and "Introduction" are also
# front matter, but they are ordinary enough words to appear in body text,
# and a false chapter boundary is worse than a missed one -- it splits a
# chapter mid-scene.
# No optional trailing-title group, unlike the keyword patterns above: these
# divisions are almost never subtitled, and allowing one made the match run on
# into the body ("Prologue\nThomas sat back with a groan as the wagon...").
_UNNUMBERED_DIVISION = re.compile(
    r'(?:^|\n\n)(PROLOGUE|Prologue|EPILOGUE|Epilogue|INTERLUDE|Interlude)\b'
)

HEADING_PATTERNS = [_KEYWORD_START, _ALLCAPS_TITLE, _CHAPTER_MIDTEXT, _UNNUMBERED_DIVISION]

VERIFY_SYSTEM_PROMPT = llm.load_prompt("prompt_to_verify_chapters")
VERIFY_MAX_TOKENS = 8000
VERIFY_MAX_RETRIES = 3

# Rough publishing-page estimate (words/page) used only to translate "N
# pages" into a word-count target for the fixed-size fallback below -- there
# is no literal page concept in plain text.
FALLBACK_PAGE_WORDS = 275
FALLBACK_PAGES_PER_CHAPTER = 100
# Divisor passed to helper_context -- see detect_fixed_size_chapters.
FALLBACK_HELPER_LENGTH = 50



def stamp_algorithm(chapters: list) -> list:
    """Record which unit algorithm these freshly-detected chapters belong to.

    Every producer in this module stamps its output, so a book detected from
    now on gets the current boundary rules while one detected earlier keeps
    the rules its labels -- and therefore its scripts, notes and rendered
    audio -- were built under. See character_modeling._chapter_algorithm for
    why the value rides on each chapter rather than living once per book.

    Chapters are only ever written by a detection run, so stamping here means
    an existing chapters.json is never rewritten as a side effect of anything
    else: opting a book in is exactly "detect chapters again", which is
    already the action that re-labels a book.
    """
    for chapter in chapters:
        chapter["unit_algorithm"] = character_modeling.UNITS_V2_DETECTED_SEP
    return chapters


def detect_headings(text: str) -> list:
    """Regex-based chapter-heading detection over already-reconstructed text.

    Operates on the final DocumentConverter output, not raw per-page text.
    Real test books showed chapter headings landing either as their own
    short paragraph (ebook-derived text) or glued onto the start -- or even
    the end -- of a body paragraph (PDF-derived text, a known limitation of
    the paragraph-reconstruction heuristic), so all three patterns above are
    checked. This is a cheap heuristic, not exact -- see verify_with_llm for
    an optional second pass over its output.
    """
    headings = []
    seen_offsets = []
    for pattern in HEADING_PATTERNS:
        for m in pattern.finditer(text):
            start = m.start(1)
            if any(abs(start - o) < 20 for o in seen_offsets):
                continue
            seen_offsets.append(start)
            headings.append({"offset": start, "heading": m.group(0).strip()})
    headings.sort(key=lambda h: h["offset"])
    return headings


def _headings_to_chapters(text: str, headings: list) -> list:
    """Turn a list of {offset, heading} into {index, start, end, heading, word_count} records."""
    chapters = []
    for i, h in enumerate(headings):
        end = headings[i + 1]["offset"] if i + 1 < len(headings) else len(text)
        chapters.append({
            "index": i + 1,
            "start": h["offset"],
            "end": end,
            "heading": h["heading"],
            "word_count": len(text[h["offset"]:end].split()),
        })
    return stamp_algorithm(chapters)


def build_chapters(text: str) -> list:
    """Turn regex-detected headings into {index, start, end, heading, word_count} records.

    Returns [] (triggering the caller's fixed-size fallback) if fewer than
    two headings were found. One heading isn't "structure" -- it just means
    everything before it is still one undivided blob -- and a single
    heading is disproportionately likely to be a false positive rather than
    a genuinely one-chapter book: confirmed directly on a real PDF (a
    108k-word novel with no real "Chapter N" headings at all) where the
    *only* regex match in the whole text was a character's line of
    dialogue -- "REVELATIONS, he said. CHAPTER SIX." -- that happened to
    have the exact shape `_CHAPTER_MIDTEXT` looks for. Without this check
    that one false positive silently produced a single, mostly-useless
    36,000-word "chapter" instead of falling back to the fixed-size
    splitter, since a non-empty (if wrong) list doesn't trigger "no
    chapters detected."
    """
    headings = detect_headings(text)
    if len(headings) < 2:
        return []
    return _headings_to_chapters(text, headings)


def extract_epub(input_path: str) -> tuple:
    """Extract text and chapters directly from an epub's native TOC/spine.

    Bypasses ebook-convert entirely: reads the spine in reading order, strips
    each item's HTML with BeautifulSoup, and marks a chapter boundary at the
    offset where any TOC-linked item's text begins. This is more reliable
    than regex heuristics over already-flattened text (verified against a
    real 23-chapter epub, exact match) since the epub declares its own
    chapter structure -- no guessing involved.

    Returns (text, chapters). Raises ValueError if the epub has no TOC.
    """
    book = epub.read_epub(input_path)

    toc_hrefs = {}

    def collect_toc(toc):
        for entry in toc:
            if isinstance(entry, tuple):
                section, children = entry
                toc_hrefs[section.href.split("#")[0]] = section.title
                collect_toc(children)
            else:
                toc_hrefs[entry.href.split("#")[0]] = entry.title

    collect_toc(book.toc)
    if not toc_hrefs:
        raise ValueError(f"{input_path}: epub has no TOC to extract chapters from.")

    text_parts = []
    headings = []
    offset = 0
    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        href = item.get_name().split("/")[-1]
        soup = BeautifulSoup(item.get_content(), "html.parser")
        chunk_text = re.sub(r"\n{2,}", "\n\n", soup.get_text(separator="\n").strip())
        if not chunk_text:
            continue
        if href in toc_hrefs:
            headings.append({"offset": offset, "heading": toc_hrefs[href]})
        text_parts.append(chunk_text)
        offset += len(chunk_text) + 2

    text = "\n\n".join(text_parts)
    return text, _headings_to_chapters(text, headings)


def verify_with_llm(chapters: list, reasoning_effort: str = "low") -> list:
    """Ask the local LLM to sanity-check detected chapters; returns a list of issues."""
    summary = "\n".join(
        f"{c['index']}. \"{c['heading']}\" ({c['word_count']} words)" for c in chapters
    )
    issues = llm.chat_with_retry(
        f"CHAPTERS:\n{summary}", VERIFY_MAX_TOKENS, VERIFY_MAX_RETRIES, "verify", llm.parse_json_array,
        system=VERIFY_SYSTEM_PROMPT, reasoning_effort=reasoning_effort,
    )
    if issues is None:
        return [{"index": None, "issue": "Could not get a parseable response from the LLM after retries."}]
    return issues


def detect_fixed_size_chapters(
    text: str,
    pages_per_chapter: int = FALLBACK_PAGES_PER_CHAPTER,
    page_words: int = FALLBACK_PAGE_WORDS,
    helper_length: int = FALLBACK_HELPER_LENGTH,
) -> list:
    """Deterministic last-resort fallback: split into ~pages_per_chapter-page
    segments, each boundary snapped to the nearest actual paragraph break.

    Used when neither native structure nor the regex heuristic finds
    anything. An LLM sliding-window scan was tried first and abandoned: the
    served model's reasoning length for this open-ended task was wildly
    inconsistent run to run (sometimes ~70s, sometimes never finishing even
    at a 20,000-token budget), and forcing temperature=0 for determinism
    made it worse -- it got stuck reasoning in a loop with no randomness to
    break out of, deterministically failing on the same input. This is not
    trying to find real chapters (there's nothing to find); it just produces
    even, readable segments for downstream per-chapter processing.

    Unlike regex/native-TOC chapters, these boundaries are genuinely
    arbitrary -- they can land mid-scene -- so each section also gets
    `helper_context_before`/`helper_context_after`: a bit of surrounding
    prose (see helper_context.py) so downstream LLM processing isn't
    confused by a harsh, non-narrative cut. The first section has no
    `helper_context_before` and the last has no `helper_context_after`
    (nothing on the other side to borrow from).
    """
    target_words = pages_per_chapter * page_words
    if target_words <= 0 or not text.strip():
        return []

    paragraphs = text.split("\n\n")
    marks = []  # (offset, cumulative word count before this paragraph)
    offset = 0
    cumulative = 0
    for para in paragraphs:
        marks.append((offset, cumulative))
        cumulative += len(para.split())
        offset += len(para) + 2
    total_words = cumulative

    if total_words <= target_words:
        chapters = _headings_to_chapters(text, [{"offset": 0, "heading": "Section 1"}])
    else:
        offsets = [0]
        checkpoint = target_words
        while checkpoint < total_words:
            closest_offset, _ = min(marks, key=lambda m: abs(m[1] - checkpoint))
            if closest_offset > offsets[-1]:
                offsets.append(closest_offset)
            checkpoint += target_words

        headings = [{"offset": o, "heading": f"Section {i + 1}"} for i, o in enumerate(offsets)]
        chapters = _headings_to_chapters(text, headings)

    for i, chapter in enumerate(chapters):
        chapter["helper_context_before"] = (
            helper_context.context_before(text, chapter["start"], chapter["word_count"], helper_length)
            if i > 0 else ""
        )
        chapter["helper_context_after"] = (
            helper_context.context_after(text, chapter["end"], chapter["word_count"], helper_length)
            if i < len(chapters) - 1 else ""
        )

    return stamp_algorithm(chapters)

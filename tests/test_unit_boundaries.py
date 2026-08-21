"""Extraction-unit boundaries: paragraph detection and the size cap.

Issue #10. The bug was that `_split_oversized_chapter` split spans on "\\n\\n"
unconditionally, and the book this project was built against separates its
paragraphs with a single "\\n" -- so "\\n\\n" marked *chapter* boundaries and the
splitter's only candidate cut points were the chapter's own edges. Measured on
that book: 117 pieces, 50 still over the 4,000-word cap, largest 12,922 (3.2x),
43 of them zero-word scraps.

The fixtures below are synthetic, deliberately. The real book lives under
`web/data/`, which is gitignored (it is a copyrighted novel), so a test that
read it would pass here and fail for everyone else -- exactly the class of
"works only on the author's machine" problem that test_entrypoints.py exists
to catch. They reproduce the *shape* that caused the failure instead.

There is deliberately no compatibility path for books chunked under older
values. A version-stamped variant existed briefly and was removed: it kept the
buggy splitter alive permanently to protect data that was disposable, forced
every boundary decision to reason about mixed-version projects, and produced
two silent fallback bugs of its own within an hour. One algorithm; a book that
predates it gets re-detected and re-rendered.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import chapters  # noqa: E402
import character_modeling as cm  # noqa: E402
import paragraphs  # noqa: E402


def single_newline_book(chapter_count=3, paras_per_chapter=400, words_per_para=30):
    """A book shaped like the real one: paragraphs on single newlines,
    chapters separated by a blank line. Each chapter is ~12,000 words, over
    both the v1 and the v2 cap, so every one of them must be split."""
    body = "\n".join(" ".join(["word"] * words_per_para) for _ in range(paras_per_chapter))
    return "\n\n".join(f"Chapter {i + 1}\n{body}" for i in range(chapter_count))


def blank_line_book(chapter_count=3, paras_per_chapter=400, words_per_para=30):
    """A conventional book: paragraphs separated by blank lines."""
    body = "\n\n".join(" ".join(["word"] * words_per_para) for _ in range(paras_per_chapter))
    return "\n\n".join(f"Chapter {i + 1}\n\n{body}" for i in range(chapter_count))


def as_chapters(text):
    """One chapter dict spanning the whole fixture."""
    return [{"index": 1, "start": 0, "end": len(text), "heading": "Chapter 1",
             "word_count": len(text.split())}]


# --------------------------------------------------------------- paragraphs

def test_separator_detects_single_newline_book():
    text = single_newline_book()
    assert paragraphs.separator(text) == paragraphs.SINGLE_LINE, paragraphs.describe(text)


def test_separator_leaves_conventional_book_alone():
    text = blank_line_book()
    assert paragraphs.separator(text) == paragraphs.BLANK_LINE, paragraphs.describe(text)


def test_separator_defaults_when_there_is_nothing_to_judge():
    """Too few blocks to form an opinion -- stay on the conventional answer
    rather than guessing from a handful of lines."""
    assert paragraphs.separator("") == paragraphs.BLANK_LINE
    assert paragraphs.separator("One short paragraph.") == paragraphs.BLANK_LINE


def test_hard_wrapped_book_is_not_mistaken_for_single_newline():
    """The case the rule is built to survive: blank lines separate paragraphs
    AND every line is hard-wrapped, so single newlines vastly outnumber blank
    ones while the book is still a blank-line book. Counting newlines would
    get this wrong; measuring block size does not."""
    para = "\n".join(" ".join(["word"] * 8) for _ in range(5))   # 40 words, wrapped
    text = "\n\n".join([para] * 60)
    assert paragraphs.separator(text) == paragraphs.BLANK_LINE, paragraphs.describe(text)


# ------------------------------------------------------------------ the split


def test_split_respects_the_cap():
    text = single_newline_book(chapter_count=1)
    chapter = as_chapters(text)[0]
    pieces = cm._split_oversized_chapter(text=text, chapter=chapter,
                                         max_words=cm.MAX_EXTRACTION_WORDS,
                                         paragraph_sep=paragraphs.separator(text))
    assert len(pieces) > 1, "an oversized chapter must actually split"
    # Snapping to the nearest paragraph can overshoot by at most one paragraph.
    worst = max(p["word_count"] for p in pieces)
    assert worst <= cm.MAX_EXTRACTION_WORDS * 1.1, f"worst piece {worst}"
    assert all(p["word_count"] > 0 for p in pieces), "no zero-word scraps"


def _units(text):
    return cm.merge_short_chapters(as_chapters(text), text=text)


def test_book_holds_the_cap_through_the_merge():
    text = single_newline_book(chapter_count=1)
    units = _units(text)
    worst = max(u["word_count"] for u in units)
    assert worst <= cm.MAX_EXTRACTION_WORDS * 1.1, f"worst unit {worst}"
    assert len(units) > 1


def test_prologue_and_epilogue_are_detected():
    """Missing these is why a real book's 9,322-word Prologue ended up inside
    no chapter at all, and so was never chunked or narrated."""
    body = " ".join(["word"] * 400)
    text = f"Prologue\n{body}\n\nChapter One\n{body}\n\nEpilogue\n{body}"
    found = [h["heading"] for h in chapters.detect_headings(text)]
    assert "Prologue" in found and "Epilogue" in found, found


def test_table_of_contents_entries_are_not_mistaken_for_sections():
    """A contents list names "Prologue" too. It is a run of single-newline
    lines, so the (?:^|\\n\\n) anchor excludes it -- which is the only thing
    keeping the TOC entry from being detected as the section itself."""
    body = " ".join(["word"] * 400)
    text = ("Contents\nPrologue\nChapter One\nChapter Two\nEpilogue\n\n"
            f"Prologue\n{body}")
    offsets = [h["offset"] for h in chapters.detect_headings(text) if h["heading"] == "Prologue"]
    assert len(offsets) == 1, f"expected only the real Prologue, got {offsets}"
    assert offsets[0] > text.index("Contents\n") + 40


def test_explicit_max_words_still_wins():
    """Tooling that wants to preview a different cap can still pass one."""
    text = single_newline_book(chapter_count=1)
    units = cm.merge_short_chapters(as_chapters(text), text=text, max_words=3000)
    assert max(u["word_count"] for u in units) <= 3000 * 1.1


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

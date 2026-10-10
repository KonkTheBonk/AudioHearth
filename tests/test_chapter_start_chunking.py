"""A chapter's opening line always starts a TTS chunk (issue #59).

    .venv/bin/python tests/test_chapter_start_chunking.py

The chunker merges consecutive sentences of one speaker and emotion. Across
a chapter boundary inside a multi-chapter unit that is nearly always the
narrator on both sides, so the heading was appended to the previous
chapter's last chunk, which then took the chapter mark: the m4b marker landed
up to ~300 characters early, and the per-chapter export put the end of
chapter N into chapter N+1's file. Pure functions; no files.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import text_chunking  # noqa: E402

MARK = {"index": 2, "title": "Chapter Two"}
END_OF_ONE = "She closed the door behind her and sat down."
OPENING = "The morning came slowly over the hills, grey and cold and full of rain that would not fall."


def _lines():
    return [
        {"speaker": "NARRATOR", "text": END_OF_ONE, "emotion": "neutral"},
        {"speaker": "NARRATOR", "text": "Chapter Two", "emotion": "neutral", "chapter_start": MARK,
         "paragraph_break": True},
        {"speaker": "NARRATOR", "text": OPENING, "emotion": "neutral", "paragraph_break": True},
    ]


def test_a_line_with_nothing_to_speak_becomes_a_pause():
    """"***" went to Breeze as a narrator line and ran away on every seed and
    as a plain clone (chapter Book 1 28, 2026-10-10); the chapter was
    assembled without it, on every render."""
    lines = [{"speaker": "NARRATOR", "text": "I groaned. Load.", "emotion": "neutral"},
             {"speaker": "NARRATOR", "text": "***", "emotion": "neutral"},
             {"speaker": "YULA", "text": "Ronald, wait!", "emotion": "tense", "paragraph_break": True},
             {"speaker": "YULA", "text": "\u2026", "emotion": "neutral"},
             {"speaker": "NARRATOR", "text": "She stared.", "emotion": "neutral"},
             {"speaker": "NARRATOR", "text": "* * *", "emotion": "neutral", "chapter_start": "29"},
             {"speaker": "NARRATOR", "text": "Morning came.", "emotion": "neutral"}]
    folded = text_chunking.fold_silent_lines(lines)
    assert [l["text"] for l in folded] == ["I groaned. Load.", "Ronald, wait!", "She stared.", "Morning came."]
    assert [l.get("paragraph_break") for l in folded] == [None, "scene", True, "scene"]
    assert folded[3]["chapter_start"] == "29", "a chapter mark on a dropped line moves to the next one"
    assert lines[1]["text"] == "***" and "paragraph_break" not in lines[4], "the input is not mutated"
    chunks = text_chunking.chunk_script_lines(folded, min_chars=60)
    assert [c[0] for c in chunks] == ["I groaned. Load.", "Ronald, wait!", "She stared.", "Morning came."], \
        "a stub is never merged across a scene break"
    assert chunks[3][3] == "scene" and chunks[3][4] == "29"


def test_a_scene_break_opens_a_chunk_even_in_one_voice():
    lines = [{"speaker": "NARRATOR", "text": "The day ended.", "emotion": "neutral"},
             {"speaker": "NARRATOR", "text": "---", "emotion": "neutral"},
             {"speaker": "NARRATOR", "text": "Morning came.", "emotion": "neutral"}]
    chunks = text_chunking.chunk_script_lines(text_chunking.fold_silent_lines(lines))
    assert [(c[0], c[3]) for c in chunks] == [("The day ended.", False), ("Morning came.", "scene")], chunks


def test_the_heading_starts_its_own_chunk_and_takes_the_mark():
    for min_chars in (0, 50):
        chunks = text_chunking.chunk_script_lines(_lines(), min_chars=min_chars)
        assert [c[0] for c in chunks] == [END_OF_ONE, f"Chapter Two {OPENING}"], (min_chars, chunks)
        assert chunks[0][4] is None and chunks[1][4] == MARK, "the mark is on the chapter's own text"
        assert chunks[1][3] is True, "the heading keeps its paragraph break"


def test_a_stub_before_the_chapter_is_not_merged_across_it():
    lines = [{"speaker": "NARRATOR", "text": "He nodded.", "emotion": "neutral"}] + _lines()[1:]
    chunks = text_chunking.chunk_script_lines(lines, min_chars=50)
    assert chunks[0] == ("He nodded.", "NARRATOR", "neutral", False, None), chunks
    assert chunks[1][4] == MARK and chunks[1][0].startswith("Chapter Two")


def test_a_lone_heading_stub_joins_the_chunk_after_it():
    lines = _lines()
    lines[2] = {**lines[2], "emotion": "tense"}       # an emotion change after the heading
    chunks = text_chunking.chunk_script_lines(lines, min_chars=50)
    assert [c[0] for c in chunks] == [END_OF_ONE, f"Chapter Two {OPENING}"], chunks
    assert chunks[1][4] == MARK


def test_lines_without_a_chapter_start_still_merge():
    lines = [{**line, "chapter_start": None} for line in _lines()]
    chunks = text_chunking.chunk_script_lines(lines, min_chars=0)
    assert len(chunks) == 1 and chunks[0][0].startswith(END_OF_ONE), chunks


def test_a_long_opening_line_is_marked_once():
    long_line = " ".join(["The rain held off for one more hour."] * 30)
    lines = [_lines()[0], {"speaker": "NARRATOR", "text": long_line, "emotion": "neutral", "chapter_start": MARK}]
    chunks = text_chunking.chunk_script_lines(lines, min_chars=0)
    assert sum(1 for c in chunks if c[4]) == 1 and chunks[1][4] == MARK, [c[4] for c in chunks]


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
        except Exception as e:
            failures += 1
            print(f"  ERROR {name}: {e!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

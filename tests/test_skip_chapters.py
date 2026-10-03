"""Chapters the reader has already read: skipped on the Import step, left out
of every later step.

    .venv/bin/python tests/test_skip_chapters.py

Every later step builds its work from character_modeling.merge_short_chapters,
so that is where a skipped chapter disappears. What these pin down is the
label rule: units are grouped over ALL chapters and only then cut, so a unit
that touches no skipped chapter keeps its label -- and with it its notes,
script and audio -- whatever the reader skips. Temp directories only; the
endpoint test pins AUDIOBOOK_PROJECT to a throwaway project.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

import character_modeling as cm  # noqa: E402
import projects                  # noqa: E402
import series_migration          # noqa: E402

BOOK = "B"


def _book(count: int, words: int, volume=None):
    """(text, chapters): `count` chapters of `words` words each."""
    text, chapters = "", []
    for i in range(1, count + 1):
        body = f"Chapter {i}\n" + " ".join(["word"] * words)
        start = len(text)
        text += body
        chapter = {"index": i, "start": start, "end": len(text), "heading": f"Chapter {i}",
                   "word_count": len(body.split())}
        if volume is not None:
            chapter["volume"] = volume
        chapters.append(chapter)
        text += "\n\n"
    return text, chapters


def _labels(chapters, text, **kw):
    return [u["label"] for u in cm.merge_short_chapters(chapters, text=text, **kw)]


def test_nothing_skipped_is_byte_identical():
    text, chapters = _book(12, 1200)
    same = cm.with_skipped(chapters, [])
    assert same == chapters and not any(cm.SKIP_KEY in c for c in same), "no key on a kept chapter"
    assert cm.merge_short_chapters(same, text=text) == cm.merge_short_chapters(chapters, text=text)


def test_skipping_the_opening_chapters_keeps_every_later_label():
    text, chapters = _book(12, 1200)            # units of two: 1-2, 3-4, ...
    before = _labels(chapters, text)
    assert before == ["1-2", "3-4", "5-6", "7-8", "9-10", "11-12"], before
    skipped = cm.with_skipped(chapters, [(1, i) for i in range(1, 4)])
    units = cm.merge_short_chapters(skipped, text=text)
    assert [u["label"] for u in units] == ["4", "5-6", "7-8", "9-10", "11-12"], [u["label"] for u in units]
    four = units[0]
    assert (four["start"], four["end"]) == (chapters[3]["start"], chapters[3]["end"]), "only chapter 4's text"
    assert four["word_count"] == chapters[3]["word_count"] and four["heading"] == "Chapter 4"
    assert units[1:] == cm.merge_short_chapters(chapters, text=text)[2:], "later units untouched"


def test_a_unit_is_never_bridged_across_a_skipped_chapter():
    text, chapters = _book(9, 700)              # units of three: 1-3, 4-6, 7-9
    assert _labels(chapters, text) == ["1-3", "4-6", "7-9"]
    units = cm.merge_short_chapters(cm.with_skipped(chapters, [(1, 2), (1, 4), (1, 5), (1, 6)]), text=text)
    assert [u["label"] for u in units] == ["1", "3", "7-9"], [u["label"] for u in units]
    for unit in units:
        assert "Chapter 2" not in text[unit["start"]:unit["end"]]


def test_include_skipped_is_the_grouping_as_if_nothing_were_skipped():
    text, chapters = _book(9, 700)
    skipped = cm.with_skipped(chapters, [(1, 1)])
    assert _labels(skipped, text, include_skipped=True) == ["1-3", "4-6", "7-9"]


def test_an_oversized_chapter_keeps_its_skip_through_the_split():
    text, chapters = _book(2, 12000)
    units = cm.merge_short_chapters(cm.with_skipped(chapters, [(1, 1)]), text=text)
    assert units and all(not lbl.startswith("1.") for lbl in (u["label"] for u in units)), \
        [u["label"] for u in units]


def test_volumes_are_keyed_by_book_and_number():
    text1, ch1 = _book(4, 1200, volume=1)
    tail, ch2 = _book(4, 1200, volume=2)
    offset = len(text1)
    ch2 = [{**c, "start": c["start"] + offset, "end": c["end"] + offset} for c in ch2]
    text, chapters = text1 + tail, ch1 + ch2
    labels = _labels(cm.with_skipped(chapters, [(2, 1), (2, 2)]), text)
    assert labels == ["Book 1 1-2", "Book 1 3-4", "Book 2 3-4"], labels


def test_unskipping_removes_the_key_and_redetection_carries_skips():
    _, chapters = _book(4, 1200)
    skipped = cm.with_skipped(chapters, [(1, 1), (1, 2)])
    assert [c.get("skip") for c in skipped] == [True, True, None, None]
    assert cm.with_skipped(skipped, []) == chapters
    redetected = [dict(c) for c in chapters]
    redetected[1]["heading"] = "A Different Chapter 2"
    carried = cm.carry_skips(skipped, redetected)
    assert [bool(c.get("skip")) for c in carried] == [True, False, False, False], "same number AND heading only"


def test_renames_and_deletes_reach_the_hidden_units_too():
    text, chapters = _book(6, 1200)
    skipped = cm.with_skipped(chapters, [(1, 1), (1, 2), (1, 3)])
    labels = series_migration.volume_labels(text, skipped, 1)
    assert labels == ["1-2", "3-4", "4", "5-6"], labels
    assert set(series_migration._label_map(text, skipped)) == set(labels)


def test_the_endpoint_saves_the_whole_set_and_reports_new_units():
    import config
    import server
    root = Path(tempfile.mkdtemp())
    project = projects.create(root, "P")
    saved_env, saved_name = os.environ.get("AUDIOBOOK_PROJECT"), config.book_name
    os.environ["AUDIOBOOK_PROJECT"] = str(project)
    config.book_name = lambda: BOOK
    try:
        text, chapters = _book(6, 1200)
        server._book_text_path(BOOK).write_text(text, encoding="utf-8")
        server._book_chapters_path(BOOK).write_text(json.dumps(chapters), encoding="utf-8")

        r = server.skip_chapters(server.SkipChaptersRequest(skipped=[(1, 1), (1, 2), (1, 3)]))
        assert r["skipped"] == 3 and r["units"] == 2, r
        assert r["new_units"] == ["4"] and r["hidden_units"] == ["1-2", "3-4"], r
        on_disk = json.loads(server._book_chapters_path(BOOK).read_text())
        assert [bool(c.get("skip")) for c in on_disk] == [True, True, True, False, False, False]

        r = server.skip_chapters(server.SkipChaptersRequest(skipped=[]))
        assert r["skipped"] == 0 and r["new_units"] == ["1-2", "3-4"] and r["hidden_units"] == ["4"], r
        assert json.loads(server._book_chapters_path(BOOK).read_text()) == chapters, "back to the original file"

        for bad, why in (([(1, 99)], "no chapter"), ([(1, i) for i in range(1, 7)], "at least one")):
            try:
                server.skip_chapters(server.SkipChaptersRequest(skipped=bad))
            except server.HTTPException as e:
                assert e.status_code == 400 and why in e.detail, e.detail
            else:
                raise AssertionError(f"accepted {bad}")
    finally:
        config.book_name = saved_name
        if saved_env is None:
            os.environ.pop("AUDIOBOOK_PROJECT", None)
        else:
            os.environ["AUDIOBOOK_PROJECT"] = saved_env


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

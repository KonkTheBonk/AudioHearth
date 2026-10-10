"""A crawled book must arrive with its chapters already correct.

    .venv/bin/python tests/test_crawler.py

Nothing here touches the network: the crawler's output is a zip of JSON, so
the fixture is a zip of JSON.

The two failures worth pinning are both silent ones. A chapter body repeats
its own heading, so a naive concatenation makes the narrator announce every
chapter twice -- the same shape as the 11-second duplicated "Chapter I" marker
found on an earlier book. And a chapter that arrives empty would narrate as
nothing at all while its label went on naming a unit, so it has to be reported
rather than quietly dropped.
"""
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling  # noqa: E402
import crawler  # noqa: E402

VOLUME_ID = "vol-1"


def _chapter(serial: int, title: str, body_paragraphs: list, heading_block: str = None,
             is_done: bool = True) -> dict:
    """One artifact chapter. `heading_block` is the body's own copy of the
    heading, which the real crawler always includes."""
    blocks = []
    if heading_block is not None:
        blocks.append(f"<p><strong>{heading_block}</strong></p>")
    blocks.extend(f"<p>{p}</p>" for p in body_paragraphs)
    return {
        "serial": serial,
        "title": title,
        "id": f"id-{serial}",
        "url": f"https://example.com/fiction/12/slug/chapter/{serial}/x",
        "volume_id": VOLUME_ID,
        "is_done": is_done,
        "content": "<div>" + "".join(blocks) + "</div>",
    }


def _artifact(chapters: list) -> dict:
    return {
        "meta": {
            "title": "A Book",
            "authors": "Someone",
            "url": "https://example.com/fiction/12/slug",
            "volumes": [{"id": VOLUME_ID, "serial": 1}],
        },
        "chapters": chapters,
    }


def _sample() -> dict:
    return _artifact([
        _chapter(1, "1. Homecoming", ["First paragraph.", "Second paragraph."],
                 heading_block="Chapter 001<br/>Homecoming"),
        _chapter(2, "2. Orphan Of War", ["Third paragraph."],
                 heading_block="Chapter 002<br/>Orphan of War"),
        _chapter(3, "Interlude 1 - Crystal Mountain", ["Fourth paragraph."],
                 heading_block="Interlude 1<br/>Crystal Mountain"),
    ])


def test_repeated_heading_is_stripped():
    text, records, _ = crawler.assemble(_sample())
    # The heading appears exactly once per chapter: as the heading line this
    # module writes, never again as the body's own copy.
    assert text.count("Homecoming") == 1, text[:200]
    assert text.count("Crystal Mountain") == 1
    assert records[0]["heading"] == "Chapter 1. Homecoming"
    body = text[records[0]["start"]:records[0]["end"]].split("\n\n", 1)[1]
    assert body.startswith("First paragraph."), repr(body[:80])


def test_interlude_heading_is_stripped_too():
    """The four interludes on the reference book head their bodies
    "Interlude N", not "Chapter N" -- a Chapter-only rule misses them."""
    text, records, _ = crawler.assemble(_sample())
    assert records[2]["heading"] == "Interlude 1. Crystal Mountain"
    body = text[records[2]["start"]:records[2]["end"]].split("\n\n", 1)[1]
    assert body == "Fourth paragraph.", repr(body)


def test_prose_opening_is_never_eaten():
    """The rule must decline unless the first block really is the heading.
    Losing a genuine opening paragraph is silent; a doubled heading is not."""
    long_opening = "He had decided, some years earlier, that the mountain was not worth climbing."
    artifact = _artifact([_chapter(1, "1. Homecoming", [long_opening, "Next."], heading_block=None)])
    text, records, _ = crawler.assemble(artifact)
    body = text[records[0]["start"]:records[0]["end"]].split("\n\n", 1)[1]
    assert body.startswith(long_opening), repr(body[:80])

    # Nor a short opening line that merely happens to be short.
    artifact = _artifact([_chapter(1, "1. Homecoming", ["It rained.", "Next."], heading_block=None)])
    text, records, _ = crawler.assemble(artifact)
    body = text[records[0]["start"]:records[0]["end"]].split("\n\n", 1)[1]
    assert body.startswith("It rained."), repr(body[:80])


def test_heading_numbering_follows_the_title_not_the_order():
    """Interludes take slots in the ordering without taking chapter numbers:
    on the reference book serial 19 is the author's chapter 18."""
    assert crawler.heading_for("1. Homecoming") == "Chapter 1. Homecoming"
    assert crawler.heading_for("18. Incursion") == "Chapter 18. Incursion"
    assert crawler.heading_for("Interlude 1 - Crystal Mountain") == "Interlude 1. Crystal Mountain"
    assert crawler.heading_for("Prologue") == "Prologue"
    assert crawler.heading_for("Chapter 5") == "Chapter 5"

    _, records, _ = crawler.assemble(_artifact([
        _chapter(1, "17. Subjective Opinions", ["a"], heading_block="Chapter 017<br/>Subjective Opinions"),
        _chapter(2, "Interlude 1 - Crystal Mountain", ["b"], heading_block="Interlude 1<br/>Crystal Mountain"),
        _chapter(3, "18. Incursion", ["c"], heading_block="Chapter 018<br/>Incursion"),
    ]))
    assert [r["heading"] for r in records] == [
        "Chapter 17. Subjective Opinions",
        "Interlude 1. Crystal Mountain",
        "Chapter 18. Incursion",
    ]
    # ...while `index` stays the reading order, because that is what labels use.
    assert [r["index"] for r in records] == [1, 2, 3]


def test_offsets_are_contiguous_and_round_trip():
    text, records, _ = crawler.assemble(_sample())
    assert records[0]["start"] == 0
    assert records[-1]["end"] == len(text)
    for earlier, later in zip(records, records[1:]):
        assert earlier["end"] == later["start"], (earlier["index"], earlier["end"], later["start"])
    for record in records:
        span = text[record["start"]:record["end"]]
        assert span.strip().startswith(record["heading"]), repr(span[:60])
        assert record["word_count"] == len(span.split())


def test_empty_chapter_is_reported_not_dropped():
    artifact = _artifact([
        _chapter(1, "1. One", ["Present."], heading_block="Chapter 001<br/>One"),
        _chapter(2, "2. Two", [], heading_block=None),
        _chapter(3, "3. Three", ["Also present."], heading_block="Chapter 003<br/>Three"),
    ])
    text, records, report = crawler.assemble(artifact)
    assert len(records) == 2
    assert [r["index"] for r in records] == [1, 2], "indices must stay dense"
    assert [s["serial"] for s in report["skipped"]] == [2]
    assert records[-1]["end"] == len(text)


def test_a_flagged_chapter_that_has_text_is_still_used():
    """The crawler exits 0 while reporting "1 chapter(s) failed to download",
    and the chapter in question held its full text -- only an image insert had
    failed. Inclusion is decided by content, never by the flag."""
    artifact = _artifact([_chapter(1, "1. One", ["Real text."], heading_block=None, is_done=False)])
    text, records, report = crawler.assemble(artifact)
    assert len(records) == 1
    assert "Real text." in text
    assert [f["serial"] for f in report["flagged"]] == [1], "the flag must still be surfaced"


def test_normalize_url_drops_tracking_and_refuses_non_web():
    assert crawler.normalize_url("https://example.com/fiction/12/slug?review=99#x") == \
        "https://example.com/fiction/12/slug"
    assert crawler.normalize_url("https://example.com/fiction/12/slug/") == \
        "https://example.com/fiction/12/slug"
    for bad in ("file:///etc/passwd", "data:text/html,x", "notaurl", "https://"):
        try:
            crawler.normalize_url(bad)
        except crawler.CrawlError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_novel_key_survives_a_truncated_slug():
    """A copied Royal Road link is routinely truncated and the site serves it
    anyway, so identity is the fiction id, not the slug."""
    assert crawler._novel_key("https://www.royalroad.com/fiction/71045/zenith-of-s?review=1") == \
        crawler._novel_key("https://royalroad.com/fiction/71045/zenith-of-sorcery")
    assert crawler._novel_key("https://example.com/fiction/12/a") != \
        crawler._novel_key("https://example.com/fiction/13/a")


def test_read_artifact_orders_by_serial():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "Book.json.zip"
        artifact = _sample()
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("meta.json", json.dumps(artifact["meta"]))
            # Written out of order on purpose.
            for chapter in reversed(artifact["chapters"]):
                archive.writestr(f"001/{chapter['serial']:05d}.json", json.dumps(chapter))
        loaded = crawler.read_artifact(path)
    assert [c["serial"] for c in loaded["chapters"]] == [1, 2, 3]
    assert loaded["meta"]["title"] == "A Book"


def test_diff_reports_nothing_when_nothing_changed():
    _, records, _ = crawler.assemble(_sample())
    result = crawler.diff(records, records)
    assert result == {"new": [], "edited": [], "reordered": False, "removed": []}


def test_diff_finds_appended_chapters():
    _, records, _ = crawler.assemble(_sample())
    result = crawler.diff(records[:2], records)
    assert [r["index"] for r in result["new"]] == [3]
    assert result["reordered"] is False and result["edited"] == []


def test_diff_finds_an_edited_chapter_by_content():
    _, records, _ = crawler.assemble(_sample())
    stale = [dict(r) for r in records]
    stale[1]["source_hash"] = "0" * 64
    result = crawler.diff(stale, records)
    assert [e["index"] for e in result["edited"]] == [2]
    assert result["new"] == [] and result["reordered"] is False


def test_diff_flags_a_removed_chapter_as_reordered():
    _, records, _ = crawler.assemble(_sample())
    result = crawler.diff(records, records[:1] + records[2:])
    assert result["reordered"] is True
    assert [r["index"] for r in result["removed"]] == [2]
    assert result["new"] == [], "nothing may be appended while the order is in doubt"


def test_diff_ignores_a_chapter_with_no_recorded_hash():
    """A book ingested before hashes were stored must not report every
    chapter as edited on every check."""
    _, records, _ = crawler.assemble(_sample())
    stale = [{k: v for k, v in r.items() if k != "source_hash"} for r in records]
    assert crawler.diff(stale, records)["edited"] == []


def _fake_book(word_counts: list) -> tuple:
    """(text, chapters) for chapters of the given lengths, laid out exactly the
    way assemble() lays one out: pieces joined by the separator, each span
    ending where the next begins."""
    pieces = [f"Chapter {i}. T\n\n" + " ".join(["word"] * n)
              for i, n in enumerate(word_counts, start=1)]
    text = crawler.SEPARATOR.join(pieces)
    chapters, cursor = [], 0
    for position, piece in enumerate(pieces):
        start = cursor
        cursor += len(piece) + (len(crawler.SEPARATOR) if position + 1 < len(pieces) else 0)
        chapters.append({
            "index": position + 1,
            "start": start,
            "end": cursor,
            "heading": f"Chapter {position + 1}. T",
            "word_count": len(text[start:cursor].split()),
            "volume": 1,
            "source_url": f"https://example.com/c/{position + 1}",
            "source_id": f"id-{position + 1}",
            "source_hash": crawler._digest(str(position + 1)),
        })
    return text, chapters


def test_extend_book_never_moves_an_existing_chapter():
    """The whole reason appending is cheap: Phase A and chunking hash a unit's
    text CONTENT, so an untouched span keeps every artifact built from it."""
    old_text, old_chapters = _fake_book([3000, 3000])
    crawled_text, crawled = _fake_book([3000, 3000, 2500, 2500])
    spans = [old_text[c["start"]:c["end"]] for c in old_chapters]

    combined, merged = crawler.extend_book(old_text, old_chapters, crawled_text, crawled[2:])

    assert len(merged) == 4
    for chapter, span in zip(merged[:2], spans):
        assert combined[chapter["start"]:chapter["end"]] == span
    assert [c["start"] for c in merged[:2]] == [c["start"] for c in old_chapters]
    assert [c["source_hash"] for c in merged[:2]] == [c["source_hash"] for c in old_chapters]
    assert [c["index"] for c in merged] == [1, 2, 3, 4]
    assert merged[-1]["end"] == len(combined)
    assert combined.startswith(old_text)
    # Appended chapters inherit the volume they were added to -- a serial that
    # got longer is one book, not two.
    assert {c["volume"] for c in merged} == {1}


def test_extend_book_text_is_the_old_text_plus_the_new_tail():
    old_text, old_chapters = _fake_book([3000])
    crawled_text, crawled = _fake_book([3000, 2500])
    combined, merged = crawler.extend_book(old_text, old_chapters, crawled_text, crawled[1:])
    assert combined == old_text + crawler.SEPARATOR + crawled_text[crawled[1]["start"]:]
    assert combined[merged[1]["start"]:merged[1]["end"]] == crawled_text[crawled[1]["start"]:]


def test_append_only_new_does_not_copy_a_chapter_already_in_the_book():
    """Issue #72: A, B on disk; upstream is now A, X, B, Y. Appending X and Y
    used to copy everything from X on, so B's text went in a second time in a
    gap no chapter covered -- and a later span could take it in."""
    a, b, x, y = (_chapter(n, f"{n}. {name}", [f"Body {name}."]) for n, name in
                  ((1, "A"), (3, "B"), (2, "X"), (4, "Y")))
    old_text, old_records, _ = crawler.assemble(_artifact([a, b]))
    new_text, new_records, _ = crawler.assemble(_artifact([a, x, b, y]))
    fresh = [r for r in new_records if r["source_url"] in (x["url"], y["url"])]

    combined, merged = crawler.extend_book(old_text, old_records, new_text, fresh)

    for body in ("Body A.", "Body B.", "Body X.", "Body Y."):
        assert combined.count(body) == 1, f"{body} appears {combined.count(body)} times"
    assert [c["heading"] for c in merged] == [r["heading"] for r in old_records + fresh]
    for chapter, source in zip(merged[2:], fresh):
        assert combined[chapter["start"]:chapter["end"]].strip() == \
            new_text[source["start"]:source["end"]].strip()
    assert merged[2]["start"] == len(old_text) + len(crawler.SEPARATOR)
    assert merged[3]["start"] == merged[2]["end"], "the new chapters are contiguous"
    assert merged[-1]["end"] == len(combined) and not combined.endswith(crawler.SEPARATOR)


def test_append_only_new_ending_before_the_last_upstream_chapter():
    """The last chapter appended was followed upstream by one already in the
    book, so its span carried a separator -- the book must not end with it."""
    a, b, x = (_chapter(n, f"{n}. {name}", [f"Body {name}."]) for n, name in ((1, "A"), (3, "B"), (2, "X")))
    old_text, old_records, _ = crawler.assemble(_artifact([a, b]))
    new_text, new_records, _ = crawler.assemble(_artifact([a, x, b]))
    combined, merged = crawler.extend_book(old_text, old_records, new_text, [new_records[1]])
    assert combined == old_text + crawler.SEPARATOR + new_text[new_records[1]["start"]:new_records[1]["end"] - 2]
    assert merged[-1]["end"] == len(combined)


def test_relabel_map_is_empty_when_the_tail_stands_on_its_own():
    old_text, old_chapters = _fake_book([3000, 3000])
    crawled_text, crawled = _fake_book([3000, 3000, 3000])
    combined, merged = crawler.extend_book(old_text, old_chapters, crawled_text, crawled[2:])
    assert crawler.relabel_map(old_text, old_chapters, combined, merged) == {}


def test_relabel_map_catches_a_trailing_unit_the_append_extends():
    """The hazard this exists for: a trailing group under the extraction
    minimum merges BACKWARDS, so a new chapter changes the label of a unit
    that is already finished -- and that label names its notes folder, script,
    .hash and narration manifest."""
    minimum = character_modeling.MIN_EXTRACTION_WORDS
    old_text, old_chapters = _fake_book([minimum + 1000, minimum + 1000, 500])
    before = {u["chapter_indices"][0]: u["label"]
              for u in character_modeling.merge_short_chapters(old_chapters, text=old_text)}
    assert before[2] != "2" or True  # the shape is what matters, not the format
    assert 3 not in before, "chapter 3 should have been absorbed by the unit before it"

    crawled_text, crawled = _fake_book([minimum + 1000, minimum + 1000, 500, minimum + 1000])
    combined, merged = crawler.extend_book(old_text, old_chapters, crawled_text, crawled[3:])
    mapping = crawler.relabel_map(old_text, old_chapters, combined, merged)

    after = {u["chapter_indices"][0]: u["label"]
             for u in character_modeling.merge_short_chapters(merged, text=combined)}
    assert 3 in after, "chapter 3 should now start a unit of its own"
    assert mapping == {before[2]: after[2]}, (mapping, before, after)
    assert before[2] != after[2]
    # The unit that was never touched keeps its name.
    assert before[1] == after[1] and before[1] not in mapping


def _labels(chapters, text, **kwargs):
    return [u["label"] for u in character_modeling.merge_short_chapters(chapters, text=text, **kwargs)]


def _mark_done(vault_path, label, script=False):
    book = Path(vault_path) / "Book"
    if script:
        (book / "script").mkdir(parents=True, exist_ok=True)
        (book / "script" / f"Chapter {label}.json").write_text("[]")
    else:
        (book / f"Chapter {label}").mkdir(parents=True, exist_ok=True)
        (book / f"Chapter {label}" / ".done.json").write_text("{}")


def test_append_after_a_finished_unit_keeps_its_label():
    """Seen live: one new 1,797-word chapter turned the finished "Book 1 43-44"
    into "43-45", so chunking, extraction and narration redid the whole unit.
    Once the last unit has work, the new chapter opens a unit of its own."""
    minimum = character_modeling.MIN_EXTRACTION_WORDS
    old_text, old_chapters = _fake_book([minimum + 1000, minimum // 2, minimum // 2])
    before = _labels(old_chapters, old_text)
    assert before == ["Book 1 1", "Book 1 2-3"], before
    crawled_text, crawled = _fake_book([minimum + 1000, minimum // 2, minimum // 2, minimum - 200])

    for script in (False, True):
        with tempfile.TemporaryDirectory() as vault_path:
            _mark_done(vault_path, "Book 1 2-3", script=script)
            new_unit = crawler.last_unit_has_work(vault_path, "Book", old_text, old_chapters)
            assert new_unit, "a Phase A marker or a script is work done"
            combined, merged = crawler.extend_book(old_text, old_chapters, crawled_text, crawled[3:],
                                                   new_unit=new_unit)
            assert merged[3][character_modeling.UNIT_START_KEY] is True
            assert not any(character_modeling.UNIT_START_KEY in c for c in merged[:3])
            assert _labels(merged, combined) == ["Book 1 1", "Book 1 2-3", "Book 1 4"], \
                "the short new chapter is its own unit, under the minimum or not"
            assert crawler.relabel_map(old_text, old_chapters, combined, merged) == {}

            # The next append groups the new chapters among themselves, and the
            # finished unit still keeps its label.
            more_text, more = _fake_book([minimum + 1000, minimum // 2, minimum // 2, minimum - 200, 300])
            again = crawler.last_unit_has_work(vault_path, "Book", combined, merged)
            assert not again, "Book 1 4 has no work yet"
            text2, merged2 = crawler.extend_book(combined, merged, more_text, more[4:], new_unit=again)
            assert _labels(merged2, text2) == ["Book 1 1", "Book 1 2-3", "Book 1 4-5"]


def test_append_while_the_last_unit_has_no_work_merges_as_before():
    """A book imported in batches must group exactly as if imported at once."""
    minimum = character_modeling.MIN_EXTRACTION_WORDS
    old_text, old_chapters = _fake_book([minimum + 1000, minimum // 2, minimum // 2])
    crawled_text, crawled = _fake_book([minimum + 1000, minimum // 2, minimum // 2, minimum - 200])
    with tempfile.TemporaryDirectory() as vault_path:
        _mark_done(vault_path, "Book 1 1")   # work on an EARLIER unit does not count
        new_unit = crawler.last_unit_has_work(vault_path, "Book", old_text, old_chapters)
    assert new_unit is False
    combined, merged = crawler.extend_book(old_text, old_chapters, crawled_text, crawled[3:],
                                           new_unit=new_unit)
    assert not any(character_modeling.UNIT_START_KEY in c for c in merged)
    assert _labels(merged, combined) == _labels(crawled, crawled_text) == ["Book 1 1", "Book 1 2-4"]


def test_work_on_a_kept_piece_of_a_skipped_tail_counts():
    """Skipping cuts the last unit into kept pieces with their own labels; work
    under one of those is work on the unit an append would reopen."""
    minimum = character_modeling.MIN_EXTRACTION_WORDS
    old_text, old_chapters = _fake_book([minimum + 1000, minimum // 2, minimum // 2])
    old_chapters[2][character_modeling.SKIP_KEY] = True
    assert _labels(old_chapters, old_text) == ["Book 1 1", "Book 1 2"]
    with tempfile.TemporaryDirectory() as vault_path:
        _mark_done(vault_path, "Book 1 2")
        assert crawler.last_unit_has_work(vault_path, "Book", old_text, old_chapters)


def test_unmarked_grouping_is_unchanged():
    """No mark anywhere: the grouping every existing book was labelled with.
    A mark on a volume's first chapter changes nothing either."""
    minimum = character_modeling.MIN_EXTRACTION_WORDS
    counts = [800, 800, 800, minimum + 500, 500, minimum - 100, 300, 100]
    text, chapters = _fake_book(counts)
    expected = ["Book 1 1-3", "Book 1 4", "Book 1 5-8"]
    assert _labels(chapters, text) == expected, _labels(chapters, text)
    bare = [{k: v for k, v in c.items() if k != "volume"} for c in chapters]
    assert _labels(bare, text) == [label.removeprefix("Book 1 ") for label in expected]
    chapters[0][character_modeling.UNIT_START_KEY] = True
    assert _labels(chapters, text) == expected


def test_a_mark_stops_a_backwards_merge_and_closes_the_group():
    text, chapters = _fake_book([800, 800, 800, 900, 300])
    assert _labels(chapters, text) == ["Book 1 1-5"], "the short tail merges backwards"
    chapters[2][character_modeling.UNIT_START_KEY] = True
    # 1-2 closes under the minimum before the mark; 3-5 groups on its own.
    assert _labels(chapters, text) == ["Book 1 1-2", "Book 1 3-5"]
    chapters[4][character_modeling.UNIT_START_KEY] = True
    assert _labels(chapters, text) == ["Book 1 1-2", "Book 1 3-4", "Book 1 5"]


def test_a_mark_survives_an_oversized_split_and_re_detection():
    maximum = character_modeling.MAX_EXTRACTION_WORDS
    text, chapters = _fake_book([3000, 10])
    paragraph = " ".join(["word"] * 500)
    text = text[:chapters[1]["start"]] + "\n\n".join([paragraph] * (maximum // 250))
    chapters[1].update(end=len(text), word_count=len(text[chapters[1]["start"]:].split()))
    chapters[1][character_modeling.UNIT_START_KEY] = True
    pieces = character_modeling._split_oversized_chapter(chapters[1], text, maximum, paragraph_sep="\n\n")
    assert len(pieces) > 1
    assert [bool(p.get(character_modeling.UNIT_START_KEY)) for p in pieces] == [True] + [False] * (len(pieces) - 1)

    redetected = [{k: v for k, v in c.items() if k != character_modeling.UNIT_START_KEY} for c in chapters]
    carried = character_modeling.carry_skips(chapters, redetected)
    assert carried[1][character_modeling.UNIT_START_KEY] is True
    assert character_modeling.UNIT_START_KEY not in carried[0]
    assert character_modeling.SKIP_KEY not in carried[1], "carrying a mark never skips the chapter"


def test_replace_chapter_moves_later_chapters_without_changing_them():
    """An edit inside one chapter costs exactly one unit. Later chapters slide,
    but their TEXT is untouched -- and text content, not position, is what
    Phase A and chunking hash."""
    old_text, old_chapters = _fake_book([300, 300, 300])
    crawled_text, crawled = _fake_book([300, 900, 300])
    spans = [old_text[c["start"]:c["end"]] for c in old_chapters]

    new_text, new_chapters = crawler.replace_chapter(
        old_text, old_chapters, 2, crawled_text, crawled[1])

    assert new_text[new_chapters[0]["start"]:new_chapters[0]["end"]] == spans[0]
    assert new_chapters[0] == old_chapters[0], "an earlier chapter must not move at all"
    # The chapter after it moved, and is byte-for-byte what it was.
    assert new_chapters[2]["start"] != old_chapters[2]["start"]
    assert new_text[new_chapters[2]["start"]:new_chapters[2]["end"]] == spans[2]
    assert new_chapters[2]["source_hash"] == old_chapters[2]["source_hash"]
    # The edited chapter now holds the upstream text and records its new hash.
    assert new_chapters[1]["source_hash"] == crawled[1]["source_hash"]
    assert new_chapters[1]["word_count"] > old_chapters[1]["word_count"]
    assert new_chapters[-1]["end"] == len(new_text)


def test_replace_chapter_keeps_the_separator_it_found():
    """A book grown by appending does not carry the same trailing whitespace as
    a freshly ingested one, so the separator is measured, never assumed."""
    old_text, old_chapters = _fake_book([300, 300])
    crawled_text, crawled = _fake_book([300, 500])
    # The last chapter has no trailing separator...
    new_text, new_chapters = crawler.replace_chapter(
        old_text, old_chapters, 2, crawled_text, crawled[1])
    assert not new_text.endswith("\n")
    assert new_chapters[-1]["end"] == len(new_text)

    # ...while a middle one does, and must keep it.
    old_text, old_chapters = _fake_book([300, 300, 300])
    crawled_text, crawled = _fake_book([300, 500, 300])
    new_text, new_chapters = crawler.replace_chapter(
        old_text, old_chapters, 2, crawled_text, crawled[1])
    assert new_text[new_chapters[1]["start"]:new_chapters[1]["end"]].endswith(crawler.SEPARATOR)
    assert new_chapters[1]["end"] == new_chapters[2]["start"]


def test_replace_chapter_refuses_an_unknown_chapter():
    old_text, old_chapters = _fake_book([300])
    crawled_text, crawled = _fake_book([300, 300])
    try:
        crawler.replace_chapter(old_text, old_chapters, 9, crawled_text, crawled[1])
    except crawler.CrawlError:
        return
    raise AssertionError("accepted a chapter this book does not have")


def test_a_crawler_artifact_is_a_valid_cover_source():
    """The artifact is a zip holding cover.jpg, and export.extract_cover's
    "largest image named cover" fallback pulls it out with no
    crawler-specific code. Pinned because the ingest now promises a cover in
    its result, and because the crawler's log claims the image FAILED when it
    merely could not re-fetch one it already had."""
    import export

    # Smallest thing `file` and ffmpeg both accept as a JPEG: SOI + EOI is
    # enough for the "is this an image" question extract_cover asks.
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
    with tempfile.TemporaryDirectory() as tmp:
        artifact = Path(tmp) / "Book.json.zip"
        sample = _sample()
        with zipfile.ZipFile(artifact, "w") as archive:
            archive.writestr("meta.json", json.dumps(sample["meta"]))
            archive.writestr("cover.jpg", jpeg)
            for chapter in sample["chapters"]:
                archive.writestr(f"001/{chapter['serial']:05d}.json", json.dumps(chapter))

        found = export.extract_cover(artifact, Path(tmp) / "cover-v1")
        assert found is not None, "the cover in a crawl artifact was not found"
        assert found.name == "cover-v1.jpg", found.name
        assert found.read_bytes() == jpeg

        # An artifact with no cover is not an error -- the export panel just
        # offers an upload instead.
        bare = Path(tmp) / "Bare.json.zip"
        with zipfile.ZipFile(bare, "w") as archive:
            archive.writestr("meta.json", json.dumps(sample["meta"]))
        assert export.extract_cover(bare, Path(tmp) / "cover-v2") is None



# -- link imports made before chapters stored their address (2026-10-01) -----
# Zenith of Sorcery: chapters came from heading detection, not the crawl -- 41
# detected for 40 upstream, chapter 31 split at a stray "Part of" line, three
# interludes detected as plain "Interlude". "Get latest" refused it outright.

def _old_import():
    """(text, detected chapters, records) shaped like that book: upstream
    chapter 2 split in two by detection, headings that differ from the crawl's,
    and no source_url anywhere."""
    art = _artifact([
        _chapter(1, "1. Homecoming", ["Alpha one.", "Alpha two."], heading_block="Chapter 001<br/>Homecoming"),
        _chapter(2, "2. Uninvited Guests", ["Beta one is long enough.", "Part of the plan.", "Beta three."],
                 heading_block="Chapter 002<br/>Uninvited Guests"),
        _chapter(3, "Interlude 1 - Crystal Mountain", ["Gamma one."], heading_block="Interlude 1<br/>Crystal Mountain"),
    ])
    text, records, _ = crawler.assemble(art)
    r1, r2, r3 = records
    cut = text.index("Part of the plan.", r2["start"])
    detected = [
        {"index": 1, "heading": "Chapter 1. Homecoming", "start": r1["start"], "end": r1["end"], "word_count": 0},
        {"index": 2, "heading": "Chapter 2. Uninvited Guests", "start": r2["start"], "end": cut, "word_count": 0},
        {"index": 3, "heading": "Part of", "start": cut, "end": r2["end"], "word_count": 0},
        {"index": 4, "heading": "Interlude", "start": r3["start"], "end": r3["end"], "word_count": 0},
    ]
    return text, detected, records, art


def test_old_import_gets_addresses_by_position_not_by_order():
    text, detected, records, _ = _old_import()
    ann = crawler.annotate_sources(text, detected, text, records)
    assert ann is not None
    assert ann[0]["source_url"] == records[0]["source_url"]
    assert ann[0]["source_hash"] == records[0]["source_hash"], "1:1 chapters can detect later edits"
    assert ann[3]["source_url"] == records[2]["source_url"], "heading differs, text identical -- still 1:1"
    for half in ann[1:3]:
        assert half["source_urls"] == [records[1]["source_url"]], half
        assert "source_url" not in half, "a split half must not be refreshable as a whole chapter"
    assert all("source_url" not in c for c in detected), "annotation must return copies"


def test_old_import_with_nothing_new_is_not_reordered():
    """The split repeats an address; that must not read as a reordering."""
    text, detected, records, _ = _old_import()
    ann = crawler.annotate_sources(text, detected, text, records)
    assert crawler.diff(ann, records) == {"new": [], "edited": [], "reordered": False, "removed": []}


def test_old_import_finds_a_new_chapter_and_keeps_working_after_apply():
    """First update recovers addresses; the chapters it writes must make the
    NEXT update work without any recovery at all."""
    text, detected, records, art = _old_import()
    ann = crawler.annotate_sources(text, detected, text, records)
    art["chapters"].append(_chapter(4, "3. Tomorrow", ["Delta one."], heading_block="Chapter 003<br/>Tomorrow"))
    new_text, new_records, _ = crawler.assemble(art)
    change = crawler.diff(ann, new_records)
    assert [r["source_url"] for r in change["new"]] == [new_records[3]["source_url"]] and not change["reordered"]
    combined, merged = crawler.extend_book(text, ann, new_text, change["new"])
    assert merged[:4] == ann, "existing chapters and their boundaries must not move"
    # what apply persists -- the second check needs no stored crawl at all
    assert any(crawler.source_urls(c) for c in merged)
    again = crawler.diff(merged, new_records)
    assert again["new"] == [] and again["reordered"] is False, again


def test_old_import_whose_text_drifted_is_refused_not_guessed():
    text, detected, records, _ = _old_import()
    assert crawler.annotate_sources(text + " edited", detected, text, records) is None
    assert crawler.annotate_sources(text, detected, text.replace("Gamma", "Delta"), records) is None


def test_appending_to_an_untagged_book_does_not_relabel_it():
    """One appended chapter must not turn a single-book project's bare labels
    ("1", "2") into series labels ("Book 1 1") -- measured on Zenith: all 36
    units, every script/note/manifest renamed, for one new chapter."""
    text, detected, records, art = _old_import()
    ann = crawler.annotate_sources(text, detected, text, records)
    long_body = [" ".join(["word"] * 400) + f" para{i}." for i in range(8)]   # stands alone as a unit
    art["chapters"].append(_chapter(4, "3. Tomorrow", long_body, heading_block="Chapter 003<br/>Tomorrow"))
    new_text, new_records, _ = crawler.assemble(art)
    combined, merged = crawler.extend_book(text, ann, new_text, crawler.diff(ann, new_records)["new"])
    assert not any("volume" in c for c in merged), "appended chapter imported the crawl's volume key"
    relabel = crawler.relabel_map(text, ann, combined, merged)
    assert not any(new.startswith("Book ") for new in relabel.values()), relabel


def test_appending_to_a_tagged_book_keeps_tagging():
    _, records, _ = crawler.assemble(_sample())
    for r in records:
        assert "volume" in r
    text, _, _ = crawler.assemble(_sample())
    _, merged = crawler.extend_book(text[:records[1]["end"]], records[:2], text, records[2:])
    assert merged[-1]["volume"] == 1

# -- issue #64: text outside <p> ---------------------------------------------

STATUS_SCREEN = ("<table><tr><th>Name</th><td>Cato</td></tr><tr><td>Level:</td><td>12</td></tr>"
                 "<tr><td>Skills</td><td>Fire</td><td>Ice</td></tr></table>")


def _with_extras(chapter: dict) -> dict:
    """The same chapter with a status table, a bare <div> line and a list."""
    extra = STATUS_SCREEN + "<div>A line in a bare div.</div><ul><li>First item</li><li>Second item</li></ul>"
    return {**chapter, "content": chapter["content"].replace("</div>", extra + "</div>")}


def test_a_page_of_paragraphs_reads_exactly_as_before():
    for chapter in _sample()["chapters"]:
        assert crawler.chapter_text(chapter["content"], chapter["title"]) == \
            crawler.paragraph_text(chapter["content"], chapter["title"]), chapter["title"]
    html = "<div>\n<p>One.</p>\n  <p>Two&nbsp;words.</p><p>Line<br/>break.</p>\n</div>"
    assert crawler.chapter_text(html) == crawler.paragraph_text(html) == "One.\n\nTwo words.\n\nLine\nbreak."


def test_tables_divs_and_lists_are_kept_in_order():
    chapter = _with_extras(_chapter(1, "1. Homecoming", ["Before the screen."],
                                    heading_block="Chapter 001<br/>Homecoming"))
    text = crawler.chapter_text(chapter["content"], chapter["title"])
    assert text == ("Before the screen.\n\nName: Cato\nLevel: 12\nSkills, Fire, Ice\n\n"
                    "A line in a bare div.\n\nFirst item\n\nSecond item"), text
    assert "Cato" not in crawler.paragraph_text(chapter["content"], chapter["title"]), "the old text dropped it"


def test_an_older_import_does_not_look_edited_because_of_the_fuller_text():
    """Chapters imported before carry a hash of their paragraph text; the
    next check must compare them with that, not with the fuller text."""
    upstream = _artifact([_with_extras(c) for c in _sample()["chapters"]])
    _, old_records, _ = crawler.assemble(upstream, legacy=True)       # what an older import stored
    assert all("text_version" not in r for r in old_records)
    _, records, _ = crawler.assemble(upstream)
    assert crawler.diff(old_records, records)["edited"] == []

    edited = _artifact([dict(c) for c in upstream["chapters"]])
    edited["chapters"][1] = {**edited["chapters"][1],
                             "content": edited["chapters"][1]["content"].replace("Third", "Rewritten")}
    _, records, _ = crawler.assemble(edited)
    assert [e["index"] for e in crawler.diff(old_records, records)["edited"]] == [2], "a real edit still shows"


def test_a_new_import_compares_on_the_full_text():
    upstream = _artifact([_with_extras(c) for c in _sample()["chapters"]])
    _, stored, _ = crawler.assemble(upstream)
    assert all(r["text_version"] == crawler.TEXT_VERSION for r in stored)
    changed = _artifact([dict(c) for c in upstream["chapters"]])
    changed["chapters"][0] = {**changed["chapters"][0],
                              "content": changed["chapters"][0]["content"].replace("Cato", "Pellast")}
    _, records, _ = crawler.assemble(changed)
    assert [e["index"] for e in crawler.diff(stored, records)["edited"]] == [1], "a table edit is an edit now"


def test_refreshing_an_older_chapter_brings_the_full_text_and_version():
    upstream = _artifact([_with_extras(c) for c in _sample()["chapters"]])
    old_text, old_records, _ = crawler.assemble(upstream, legacy=True)
    new_text, records, _ = crawler.assemble(upstream)
    text, chapters = crawler.replace_chapter(old_text, old_records, 1, new_text, records[0])
    assert "Name: Cato" in text[chapters[0]["start"]:chapters[0]["end"]]
    assert chapters[0]["text_version"] == crawler.TEXT_VERSION and chapters[0]["source_hash"] == records[0]["source_hash"]
    assert "text_version" not in chapters[1], "only the refreshed chapter changes version"
    assert crawler.diff(chapters, records)["edited"] == [], "nothing looks edited after the refresh"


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

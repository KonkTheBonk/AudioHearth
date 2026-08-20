"""m4b packaging: chapter markers, metadata escaping, heading cleanup.

    .venv/bin/python tests/test_export.py

Chapter markers are the part worth pinning. They are derived from the actual
duration of each wav rather than from anything the pipeline recorded, so a
marker cannot point somewhere the audio does not -- and the arithmetic has to
be exactly cumulative or every marker after the first drifts.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import export  # noqa: E402

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"  {name}: expected {want!r}, got {got!r}")


def test_headings_are_cleaned():
    # Detected headings carry the matched line plus whatever followed it,
    # and merged units join theirs with " + ".
    check("single heading", export._clean_heading("Chapter One\nThe man walked in."), "Chapter One")
    check("merged headings",
          export._clean_heading("Chapter One\nT + Chapter Two\nI"), "Chapter One + Chapter Two")
    check("whitespace collapsed", export._clean_heading("Chapter   Three  "), "Chapter Three")
    check("empty heading", export._clean_heading(""), "")
    check("none heading", export._clean_heading(None), "")


def test_chapter_markers_are_cumulative():
    entries = [{"title": "One", "seconds": 61.5},
               {"title": "Two", "seconds": 30.25},
               {"title": "Three", "seconds": 10.0}]
    meta = export.build_ffmetadata(entries, {"title": "Book"})
    starts = [int(l.split("=")[1]) for l in meta.splitlines() if l.startswith("START=")]
    ends = [int(l.split("=")[1]) for l in meta.splitlines() if l.startswith("END=")]
    check("first starts at zero", starts[0], 0)
    check("boundaries are contiguous", starts[1:], ends[:-1])
    check("final end is the total", ends[-1], 101750)
    check("one chapter block each", meta.count("[CHAPTER]"), 3)
    check("timebase is milliseconds", meta.count("TIMEBASE=1/1000"), 3)


def test_metadata_escaping():
    # ffmetadata treats = ; # \ and newline as special; unescaped, a title
    # containing one silently truncates or corrupts the tag.
    check("equals escaped", export._escape_metadata("a=b"), r"a\=b")
    check("semicolon escaped", export._escape_metadata("a;b"), r"a\;b")
    check("hash escaped", export._escape_metadata("a#b"), r"a\#b")
    check("plain text untouched", export._escape_metadata("The Forgotten Faithful"), "The Forgotten Faithful")
    meta = export.build_ffmetadata([{"title": "Chapter 1: A;B#C", "seconds": 1.0}], {})
    check("chapter title escaped in output", r"title=Chapter 1: A\;B\#C" in meta, True)


def test_tags_prefer_edited_values_over_the_ingest_title():
    tags = export.tags_for({"title": "The Forgotten Faithful", "author": "Jez Cajiao",
                            "series": "Brightblade", "series_index": "2", "year": "2024"},
                           "The Forgotten Faithful (z-library.sk, 1lib.sk)")
    check("edited title wins", tags["title"], "The Forgotten Faithful")
    check("author set", tags["artist"], "Jez Cajiao")
    check("album is the series", tags["album"], "Brightblade")
    check("track is the series index", tags["track"], "2")
    check("genre is Audiobook", tags["genre"], "Audiobook")
    # With nothing edited, the ingest title is the fallback rather than blank.
    fallback = export.tags_for({}, "Some Ingested Name")
    check("falls back to ingest title", fallback["title"], "Some Ingested Name")
    check("empty fields are dropped", "artist" in fallback, False)


def main() -> int:
    for t in (test_headings_are_cleaned, test_chapter_markers_are_cumulative,
              test_metadata_escaping, test_tags_prefer_edited_values_over_the_ingest_title):
        t()
    total = 21
    print(f"{total - len(failures)}/{total} passed")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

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


def _epub(path: Path, opf: str, images: dict) -> Path:
    import zipfile
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("content.opf", opf)
        for name, data in images.items():
            z.writestr(name, data)
    return path


def test_cover_extraction():
    import tempfile
    big, small = b"x" * 5000, b"y" * 100
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)

        # EPUB 2: <meta name="cover" content="<id>"> pointing into the manifest.
        book = _epub(tmp / "epub2.epub",
                     '<package><metadata><meta name="cover" content="cid"/></metadata>'
                     '<manifest><item id="cid" href="images/front.jpeg"/></manifest></package>',
                     {"images/front.jpeg": big, "images/thumb.jpeg": small})
        out = export.extract_cover(book, tmp / "out2")
        check("epub2 cover found", out is not None and out.read_bytes() == big, True)
        check("epub2 keeps the suffix", out.suffix if out else None, ".jpeg")

        # EPUB 3: the manifest item declares properties="cover-image".
        book = _epub(tmp / "epub3.epub",
                     '<package><manifest><item href="art/c.png" properties="cover-image"/>'
                     '<item href="art/other.png"/></manifest></package>',
                     {"art/c.png": big, "art/other.png": small})
        out = export.extract_cover(book, tmp / "out3")
        check("epub3 cover found", out is not None and out.read_bytes() == big, True)

        # Neither declared: largest image named "cover" wins over a thumbnail.
        book = _epub(tmp / "bare.epub", "<package></package>",
                     {"cover-thumb.jpg": small, "cover-full.jpg": big})
        out = export.extract_cover(book, tmp / "outbare")
        check("undeclared falls back to the largest cover-named image",
              out is not None and out.read_bytes() == big, True)

        # No images at all, and a file that is not an archive.
        book = _epub(tmp / "empty.epub", "<package></package>", {})
        check("no images gives None", export.extract_cover(book, tmp / "oute"), None)
        plain = tmp / "book.pdf"
        plain.write_bytes(b"%PDF-1.4 not really")
        check("non-archive with no sibling image gives None",
              export.extract_cover(plain, tmp / "outp"), None)

        # A sibling image beside a non-archive source is used.
        (tmp / "cover.jpg").write_bytes(big)
        check("sibling cover.jpg is picked up",
              export.extract_cover(plain, tmp / "outs") is not None, True)

    # A corrupt archive must not raise -- a bad cover is not a failed export.
    # Its own directory: an unreadable archive correctly falls through to the
    # sibling-image branch, so a stray cover.jpg from an earlier case would
    # mask exactly what this is checking.
    with tempfile.TemporaryDirectory() as d2:
        tmp2 = Path(d2)
        broken = tmp2 / "broken.epub"
        broken.write_bytes(b"PK\x03\x04 truncated")
        check("corrupt archive gives None, not an exception",
              export.extract_cover(broken, tmp2 / "outb"), None)
        check("missing file gives None", export.extract_cover(tmp2 / "nope.epub", tmp2 / "outn"), None)


def main() -> int:
    # Scans globals() rather than calling a hardcoded list. The list version
    # ran every test it named -- but silently ignored any test added
    # afterwards, and the fabricated `total` could not notice: a deliberately
    # failing probe appended to this file reported "30/30 passed", exit 0.
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
        except AssertionError as e:
            failures.append(f"  {name}: {e}")
    print(f"{'FAILED' if failures else 'OK'} -- {len(failures)} failure(s)")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

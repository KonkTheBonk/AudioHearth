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


# -- one file per chapter ----------------------------------------------------
# ffmpeg is stubbed throughout: what is under test is where the cuts land and
# what each file is told about itself, not whether the encoder works.

def _entry(label, seconds, marks):
    return {"label": label, "title": f"Chapter {label}", "path": Path(f"/audio/{label}.wav"),
            "seconds": seconds, "marks": marks}


def test_chapter_files_sort_in_reading_order():
    """Zero-padded because a plain alphabetical listing is the only ordering
    some older players offer -- "10" must not land between "1" and "2"."""
    check("padding at 9", export.chapter_filename(1, "One", 9), "01 - One.m4a")
    check("padding at 120", export.chapter_filename(7, "Seven", 120), "007 - Seven.m4a")
    names = [export.chapter_filename(i, f"C{i}", 12) for i in (1, 2, 10, 12)]
    check("sorts as written", sorted(names), names)


def test_a_chapter_title_is_made_safe_for_a_filesystem():
    check("separators dropped", export.chapter_filename(1, "Book 1/2: what?", 5),
          "01 - Book 12 what.m4a")
    check("trailing dot trimmed", export.chapter_filename(2, "Mr. Smith.", 5),
          "02 - Mr. Smith.m4a")
    check("empty title falls back", export.chapter_filename(3, "///", 5), "03 - Chapter 3.m4a")


def test_a_unit_holding_several_chapters_becomes_several_files():
    """Short chapters are merged into one extraction unit, so one wav can hold
    several of the book's own chapters. Each becomes its own file, cut at the
    mark the .m4b would have embedded."""
    segments = export.chapter_segments([_entry("1-3", 900.0, [(0.0, "One"), (300.0, "Two"), (600.0, "Three")])])
    check("three files", [s["title"] for s in segments], ["One", "Two", "Three"])
    check("starts", [s["start"] for s in segments], [0.0, 300.0, 600.0])
    check("durations", [s["duration"] for s in segments], [300.0, 300.0, 300.0])
    check("last runs to the end of the file", segments[-1]["start"] + segments[-1]["duration"], 900.0)


def test_a_unit_with_one_mark_exports_whole():
    """When the marks could not be trusted, volume_chapters collapses them to
    a single mark at 0. Exporting the unit intact is the right answer there --
    better one file than a cut at a guessed offset."""
    segments = export.chapter_segments([_entry("7", 1200.0, [(0.0, "Seven")])])
    check("one file", len(segments), 1)
    check("covers the whole unit", segments[0]["duration"], 1200.0)


def test_a_marker_on_top_of_another_does_not_become_its_own_file():
    """Reconstructed offsets can land two marks within a second of each other.
    That is an artifact, and emitting it puts a two-second file between two
    real chapters."""
    segments = export.chapter_segments([_entry("1", 600.0, [(0.0, "One"), (1.5, "Stray"), (300.0, "Two")])])
    check("the stray mark is dropped", [s["title"] for s in segments], ["One", "Two"])
    check("and its time stays with the chapter that opened", segments[0]["duration"], 300.0)


def test_every_unit_in_the_volume_is_carried_through():
    segments = export.chapter_segments([
        _entry("1", 100.0, [(0.0, "One")]),
        _entry("2-3", 200.0, [(0.0, "Two"), (100.0, "Three")]),
    ])
    check("four chapters across two units", [s["title"] for s in segments], ["One", "Two", "Three"])
    check("each names its source wav", [s["path"].name for s in segments],
          ["1.wav", "2-3.wav", "2-3.wav"])


class _FakeRun:
    """Records the ffmpeg command lines and writes a plausible output file."""

    def __init__(self):
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        Path(command[-1]).write_bytes(b"\0" * 1024)
        class Result:
            returncode = 0
            stderr = ""
        return Result()


def _run_export(tmp, entries, tags=None, cover=None, speed=1.0):
    import subprocess as real_subprocess
    fake = _FakeRun()
    saved_run, saved_chapters = export.subprocess.run, export.volume_chapters
    export.subprocess.run = fake
    export.volume_chapters = lambda *a, **k: entries
    try:
        result = export.export_chapters(Path("/vault"), "Book", "text", [], 1,
                                        destination=Path(tmp), tags=tags or {}, cover=cover, speed=speed)
    finally:
        export.subprocess.run = saved_run
        export.volume_chapters = saved_chapters
    return fake, result


def test_each_file_is_cut_at_its_own_offset():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        fake, result = _run_export(tmp, [_entry("1-2", 600.0, [(0.0, "One"), (240.0, "Two")])])
        check("two files written", result["chapters"], 2)
        first, second = fake.commands
        check("first starts at 0", first[first.index("-ss") + 1], "0.000")
        check("first runs to the mark", first[first.index("-t") + 1], "240.000")
        check("second starts at the mark", second[second.index("-ss") + 1], "240.000")
        check("second runs to the end", second[second.index("-t") + 1], "360.000")
        # -ss must precede -i, or it seeks the output rather than the input.
        assert first.index("-ss") < first.index("-i"), "-ss landed after -i"


def test_every_file_carries_the_album_tags_that_group_it():
    """A folder of loose tracks is not an audiobook. The album, the author and
    a track number out of the total are what make a player show them as one."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        tags = {"title": "Zenith", "album": "Zenith", "artist": "Nobody", "album_artist": "Nobody"}
        fake, result = _run_export(tmp, [_entry("1-2", 600.0, [(0.0, "One"), (300.0, "Two")])], tags=tags)
        for position, command in enumerate(fake.commands, start=1):
            meta = [command[i + 1] for i, a in enumerate(command) if a == "-metadata"]
            check(f"track {position}", f"track={position}/2" in meta, True)
            check(f"album on {position}", "album=Zenith" in meta, True)
            check(f"artist on {position}", "artist=Nobody" in meta, True)
        check("titles are per chapter",
              [t for c in fake.commands for t in
               [c[i + 1] for i, a in enumerate(c) if a == "-metadata"] if t.startswith("title=")],
              ["title=One", "title=Two"])


def test_the_cover_is_attached_to_every_file():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cover = Path(tmp) / "cover.jpg"
        cover.write_bytes(b"\xff\xd8\xff\xd9")
        fake, _ = _run_export(tmp, [_entry("1", 60.0, [(0.0, "One")])], cover=cover)
        command = fake.commands[0]
        check("cover is an input", str(cover) in command, True)
        check("and marked as the picture", "attached_pic" in command, True)


# -- playback speed ------------------------------------------------------------
# Applied only at export, with atempo (pitch kept). Every time a player shows --
# chapter starts, file lengths -- must shrink by the same factor as the audio.

def test_speed_scales_the_chapter_markers():
    entries = [{"title": "One", "seconds": 61.5}, {"title": "Two", "seconds": 30.25},
               {"title": "Three", "seconds": 10.0}]
    meta = export.build_ffmetadata(entries, {}, speed=1.25)
    starts = [int(l.split("=")[1]) for l in meta.splitlines() if l.startswith("START=")]
    ends = [int(l.split("=")[1]) for l in meta.splitlines() if l.startswith("END=")]
    check("second starts at 61.5 s / 1.25", starts[1], 49200)
    check("boundaries stay contiguous", starts[1:], ends[:-1])
    check("final end is the total / 1.25", ends[-1], 81400)


def test_speed_goes_into_every_chapter_file():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        fake, result = _run_export(tmp, [_entry("1-2", 600.0, [(0.0, "One"), (240.0, "Two")])], speed=1.2)
        for command in fake.commands:
            check("tempo filter", command[command.index("-filter:a") + 1], "atempo=1.2")
        first = fake.commands[0]
        check("the cut is still measured on the source", first[first.index("-t") + 1], "240.000")
        check("reported lengths are the written ones", [round(f["seconds"]) for f in result["files"]], [200, 300])
        fake, _ = _run_export(tmp, [_entry("1", 60.0, [(0.0, "One")])])
        check("1.0 adds no filter", "-filter:a" in fake.commands[0], False)


def test_a_speed_out_of_range_is_refused():
    for bad in (0.2, 3, "fast", None):
        try:
            export.check_speed(bad)
        except export.ExportError:
            continue
        raise AssertionError(f"speed {bad!r} accepted")
    check("in range passes", export.check_speed("1.15"), 1.15)


def test_a_real_m4b_at_speed_is_shorter_and_its_markers_follow():
    """ffmpeg for real, on two 2-second tones: 4 s of audio at 1.25x must come
    out at 3.2 s with the second chapter starting at 1.6 s."""
    import json as _json
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        entries = []
        for n in (1, 2):
            wav = tmp / f"{n}.wav"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={300 * n}:duration=2", "-ar", "24000", "-ac", "1", str(wav)],
                           check=True)
            entries.append({"label": str(n), "title": f"Chapter {n}", "path": wav, "seconds": 2.0})
        saved = export.volume_chapters
        export.volume_chapters = lambda *a, **k: entries
        try:
            result = export.export_volume(Path("/vault"), "Book", "text", [], 1,
                                          destination=tmp / "out.m4b", speed=1.25)
        finally:
            export.volume_chapters = saved
        probe = _json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-show_chapters", "-of", "json", str(tmp / "out.m4b")],
            capture_output=True, text=True, check=True).stdout)
        duration = float(probe["format"]["duration"])
        assert abs(duration - 3.2) < 0.15, f"duration {duration}"
        starts = [round(float(c["start_time"]), 2) for c in probe["chapters"]]
        check("chapter starts follow the speed", starts, [0.0, 1.6])
        check("reported length", round(result["seconds"], 2), 3.2)


def _tones(tmp, count=2, seconds=2):
    import subprocess
    entries = []
    for n in range(1, count + 1):
        wav = tmp / f"{n}.wav"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"sine=frequency={300 * n}:duration={seconds}", "-ar", "24000", "-ac", "1", str(wav)],
                       check=True)
        entries.append({"label": str(n), "title": f"Chapter {n}", "path": wav, "seconds": float(seconds)})
    return entries


def _with_entries(entries, fn):
    saved = export.volume_chapters
    export.volume_chapters = lambda *a, **k: entries
    try:
        return fn()
    finally:
        export.volume_chapters = saved


def test_a_cancelled_or_failed_m4b_export_keeps_the_previous_file():
    """Issue #60: ffmpeg wrote straight to the destination, so a cancelled or
    failed re-export destroyed the last good .m4b and left a partial one."""
    import tempfile
    import threading
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        good = tmp / "out.m4b"
        good.write_bytes(b"the previous, complete export")
        cancel = threading.Event()
        cancel.set()
        for name, entries, kwargs in (
                ("cancelled", _tones(tmp), {"cancel_event": cancel}),
                ("failed", [{"label": "1", "title": "Chapter 1", "path": tmp / "missing.wav", "seconds": 2.0}], {})):
            try:
                _with_entries(entries, lambda: export.export_volume(Path("/vault"), "Book", "text", [], 1,
                                                                     destination=good, **kwargs))
            except export.ExportError:
                pass
            else:
                failures.append(f"  {name} export did not raise")
            check(f"{name}: previous export intact", good.read_bytes(), b"the previous, complete export")
            check(f"{name}: no work folder left", sorted(p.name for p in tmp.iterdir() if p.name.startswith(".")), [])
        _with_entries(_tones(tmp), lambda: export.export_volume(Path("/vault"), "Book", "text", [], 1,
                                                                 destination=good))
        check("a finished export replaces it", good.read_bytes()[:4] != b"the ", True)


def test_a_chapter_export_replaces_the_earlier_files_and_nothing_else():
    """Issue #61: re-exporting left the previous export's files beside the
    new ones. Only files named like chapter files are removed."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        folder = tmp / "Book - Volume 1"
        folder.mkdir()
        (folder / "01 - An Old Title.m4a").write_bytes(b"stale")
        (folder / "notes.txt").write_text("mine")
        entries = _tones(tmp)
        result = _with_entries(entries, lambda: export.export_chapters(Path("/vault"), "Book", "text", [], 1,
                                                                        destination=folder))
        check("only this export's files and the note remain", sorted(p.name for p in folder.iterdir()),
              ["01 - Chapter 1.m4a", "02 - Chapter 2.m4a", "notes.txt"])
        check("reported paths are in the folder", [Path(f["path"]).parent for f in result["files"]], [folder, folder])
        check("no staging folder left", [p.name for p in tmp.iterdir() if p.name.startswith(".")], [])

        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        broken = entries + [{"label": "3", "title": "Chapter 3", "path": tmp / "missing.wav", "seconds": 2.0}]
        try:
            _with_entries(broken, lambda: export.export_chapters(Path("/vault"), "Book", "text", [], 1,
                                                                  destination=folder))
        except export.ExportError:
            pass
        else:
            failures.append("  a chapter export with a failed file did not raise")
        check("a failed export leaves the folder as it was", {p.name: p.read_bytes() for p in folder.iterdir()}, before)
        check("and no staging folder", [p.name for p in tmp.iterdir() if p.name.startswith(".")], [])


def test_correct_marks_survive_a_long_last_clip():
    """Issue #74: the drift check guessed the last clip's length from the gap
    between the two clips before it, so a 2 s clip followed by a 20 s one
    "predicted" a ~4 s file and threw away marks that were exactly right.
    Real wavs and the real pacing walk; only the unit lookups are stubbed."""
    import tempfile
    import wave
    import numpy as np
    import narration
    import pacing

    tmp = Path(tempfile.mkdtemp())

    def tone(path, seconds):
        t = np.arange(int(24000 * seconds)) / 24000
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes((0.3 * np.sin(2 * np.pi * 220 * t) * 32767).astype(np.int16).tobytes())

    tone(tmp / "0000.wav", 2.0)
    tone(tmp / "0001.wav", 20.0)
    units = [{"index": 0, "text": "The end of one.", "character": "NARRATOR", "chapter_start": None},
             {"index": 1, "text": "Chapter Two opens.", "character": "NARRATOR",
              "chapter_start": {"index": 2, "title": "Chapter Two"}}]
    clips = {0: tmp / "0000.wav", 1: tmp / "0001.wav"}
    file_seconds = pacing.assemble([clips[0], clips[1]], units, tmp / "chapter.wav")["seconds"]

    saved = {name: getattr(narration, name) for name in (
        "_read_script", "_registered_voices", "resolve_chapter_units", "rendered_clip_paths", "_local_output_dir")}
    narration._read_script = lambda *a, **k: []
    narration._registered_voices = lambda *a, **k: set()
    narration.resolve_chapter_units = lambda *a, **k: {"units": units}
    narration.rendered_clip_paths = lambda *a, **k: clips
    narration._local_output_dir = lambda *a, **k: tmp / "no-normalized-copies"
    try:
        marks = export._marks_from_control_lines(tmp, "Book", {"label": "1-2"}, [], "Chapter One",
                                                 file_seconds=file_seconds)
    finally:
        for name, fn in saved.items():
            setattr(narration, name, fn)
    check("the correct mark survives the drift check", [title for _, title in marks], ["Chapter Two"])
    check("it sits where the second clip starts",
          marks and round(marks[0][0], 2) == round(pacing.chunk_offsets([clips[0], clips[1]], units)[1], 2), True)


def test_a_volume_with_no_rendered_audio_refuses():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        try:
            _run_export(tmp, [])
        except export.ExportError:
            return
        raise AssertionError("exported a volume that has no audio")


if __name__ == "__main__":
    raise SystemExit(main())

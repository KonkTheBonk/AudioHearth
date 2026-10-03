"""Stage 6: package finished chapter audio for delivery.

Two shapes, from the same finished audio and the same chapter marks:

  * One .m4b per volume. An MP4 container (the `ipod` muxer) holding AAC
    audio, embedded chapter markers and cover art -- what every audiobook
    player expects, and what makes 16 hours navigable instead of one
    undifferentiated file.
  * One .m4a per chapter, in a folder. How serialised fiction is usually
    listened to, and the only shape a player with no chapter support can
    navigate. Cut at exactly the marks the m4b would have embedded, so the
    two can never disagree about where a chapter begins.

Three things this deliberately does NOT do:

  * Re-normalize. Chapter wavs were loudness-normalized when they were
    assembled (audio_mastering, ACX-style mean/peak targets). Doing it again
    on the concatenated result would work from already-adjusted material.
  * Re-render anything. Export reads finished chapter wavs and nothing else,
    so it can never be the reason audio changes.
  * Guess at metadata. Volume titles are derived from source filenames at
    ingest, which produces things like "The Forgotten Faithful (Jez Cajiao)
    (z-library.sk, 1lib.sk, z-lib.sk)". That is fine as provenance and
    unacceptable on a finished product, so the title, author and the rest
    are stored separately and edited by the user.
"""
import contextlib
import json
import os
import re
import shutil
import subprocess
import wave
from pathlib import Path

import character_modeling
import fileio

# 24 kHz mono speech. 64k AAC is the audiobook convention and comfortably
# above what this source carries -- the wavs are 16-bit 24 kHz mono, so the
# encoder is not the limiting factor on quality at this rate.
DEFAULT_BITRATE = "64k"

COVER_SUFFIXES = {".jpg", ".jpeg", ".png"}


class ExportError(RuntimeError):
    """Something went wrong packaging a volume. Message is user-facing."""


def _probe_seconds(path: Path) -> float:
    """Duration in seconds. Reads the wav header directly where it can.

    Chapter audio is PCM, whose header states the duration outright -- so
    spawning ffprobe for it is 61 subprocesses to learn something already on
    disk, which is most of what made the export panel slow to load. ffprobe
    stays as the fallback for anything that is not a plain wav.
    """
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as handle:
            rate = handle.getframerate()
            if rate:
                return handle.getnframes() / float(rate)
    except (wave.Error, EOFError, OSError):
        pass
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True)
    try:
        return float(result.stdout.strip())
    except ValueError:
        raise ExportError(f"Couldn't read the duration of {path.name} -- is it a valid wav?")


def _clean_heading(heading: str) -> str:
    """A unit's heading, tidied into something a player can show.

    Detected headings carry the matched line plus whatever followed it on
    the same line ("Chapter One" followed by stray text), and merged units join theirs with
    " + ". Keep the first line of each part, which is the heading itself.
    """
    parts = [part.strip() for part in (heading or "").split(" + ")]
    titles = []
    for part in parts:
        first = part.split("\n")[0].strip()
        first = re.sub(r"\s+", " ", first)
        if first:
            titles.append(first)
    return " + ".join(titles)


def volume_chapters(vault_path: Path, book_name: str, text: str, chapters: list, volume: int,
                    characters: list = None, by_source_chapter: bool = True,
                    with_positions: bool = True) -> list:
    """Every finished chapter wav in one volume, in reading order, with the
    marker positions a player should show.

    Returns [{label, title, path, seconds, marks}] where `marks` is
    [(offset_seconds_within_this_file, title)] -- usually one at 0, but more
    when a file contains several of the book's own chapters.

    Markers follow the BOOK's chapters, not our extraction units. Those are
    not the same thing and the difference is visible to a listener: units
    merge short chapters and split long ones, so book 2's audio came out as
    31 markers for 38 real chapters, with names like "Chapter One (part 2) +
    Chapter Two (part 1)". Jumping to "Chapter Two" landed wherever
    processing happened to cut.

    A chapter boundary that coincides with a unit boundary is free. One that
    falls mid-unit is placed by locating the chapter's opening text among
    that unit's chunks and asking pacing where that chunk starts in the
    assembled audio -- the same anchored matching used for paragraph breaks.
    If it cannot be placed, the marker falls back to the unit's own start
    rather than guessing an offset.
    """
    import narration
    units = character_modeling.merge_short_chapters(chapters, text=text)
    in_volume = [c for c in chapters if (c.get("volume") or 1) == volume
                 and not character_modeling.is_skipped(c)]
    entries = []

    for unit in units:
        if (unit.get("volume") or 1) != volume:
            continue
        path = narration._chapter_wav_path(vault_path, book_name, unit["label"])
        if not path.is_file():
            continue
        entry = {
            "label": unit["label"],
            "title": _clean_heading(unit.get("heading")) or f"Chapter {unit['label']}",
            "path": path,
            "seconds": _probe_seconds(path),
            "marks": [],
        }

        # What this file OPENS in the middle of, if anything -- the last
        # chapter that began before it. A file that resumes a chapter still
        # wants a marker at 0 so a player can seek to it, but naming it after
        # that chapter again produces two identical contents entries.
        carried = None
        for chapter in in_volume:
            if chapter["start"] < unit["start"]:
                carried = chapter
        carried_title = (_clean_heading(carried.get("heading")) if carried else "") or entry["title"]

        if not by_source_chapter:
            marks = []
        elif with_positions:
            marks = _marks_from_control_lines(vault_path, book_name, unit, characters or [], carried_title,
                                              file_seconds=entry["seconds"])
        else:
            # Names only. Computing real positions decodes every clip in the
            # book -- ~15,000 wavs, 32 seconds -- which is far too expensive
            # for a panel that loads on every visit. The status panel only
            # needs to say WHICH chapters will be marked; where they land is
            # settled at export time.
            marks = [(0.0, _clean_heading(c.get("heading")) or f"Chapter {c['index']}")
                     for c in in_volume if unit["start"] <= c["start"] < unit["end"]]
            if not marks:
                marks = [(0.0, entry["title"])]
        if not marks:
            # No trustworthy placement for this file. Describe what it holds
            # rather than claiming a position: "(cont.)" would be a lie about
            # a file that does open a chapter, and we no longer know which.
            marks = [(0.0, entry["title"])]
        elif marks[0][0] > 0.5:
            marks.insert(0, (0.0, f"{carried_title} (cont.)" if carried else entry["title"]))
        entry["marks"] = marks
        entries.append(entry)
    return entries


# How far the reconstructed timeline may diverge from the real file before its
# mid-file markers are discarded. Offsets are rebuilt from the clips that
# currently resolve; if a chapter's audio was assembled from a DIFFERENT set
# (book 1 was rendered under an older chunk window, and only ~110 of one
# chapter's 336 chunks still hash-match) the reconstruction is far shorter
# than the audio, and every marker after the first lands minutes early.
# Measured: book 2 reconstructs within 0.6s, book 1 by as much as 24 minutes.
MARKER_DRIFT_TOLERANCE = 0.02   # 2% of the file
MARKER_DRIFT_FLOOR = 5.0        # ...but always allow a few seconds


def _marks_from_control_lines(vault_path: Path, book_name: str, unit: dict,
                              characters: list, carried_title: str,
                              file_seconds: float = None) -> list:
    """[(seconds into this file, title)] from the chapter-start control lines
    recorded in the script.

    No text matching here: the control lines already say which chunk opens
    which chapter, and pacing.timeline says where that chunk begins in
    the assembled audio -- walking the same trim and gap rules as assemble(),
    so a marker cannot drift from what a player hears.
    """
    import narration
    import pacing
    try:
        lines = narration._read_script(vault_path, book_name, unit["label"])
        registered = narration._registered_voices()
        chunks = narration.resolve_chapter_units(book_name, unit["label"], lines, characters, registered)["units"]
        clips = narration.rendered_clip_paths(vault_path, book_name, unit["label"], chunks)
        ordered = [c for c in chunks if c["index"] in clips]
        if not ordered:
            return []
        normalized_dir = narration._local_output_dir(book_name, unit["label"]) / "normalized"
        paths = [normalized_dir / clips[c["index"]].name for c in ordered]
        paths = [p if p.is_file() else clips[c["index"]] for p, c in zip(paths, ordered)]
        times, end = pacing.timeline(paths, ordered, pacing.load_settings(vault_path, book_name))
    except Exception:
        return []

    # Walk ALL chunks, not just the rendered ones. A chapter's opening chunk
    # may have no clip -- book 1 was rendered under a different chunk window,
    # so only 110 of its 336 chunks still hash-match -- and dropping the
    # marker because that exact chunk is missing loses the chapter from the
    # contents entirely. Falling forward to the next rendered chunk puts the
    # marker slightly late rather than not at all.
    offset_by_index = {chunk["index"]: offset for chunk, offset in zip(ordered, times) if offset is not None}
    rendered_indexes = sorted(offset_by_index)
    marks = []
    for chunk in chunks:
        mark = chunk.get("chapter_start")
        if not mark:
            continue
        at = next((i for i in rendered_indexes if i >= chunk["index"]), None)
        if at is None:
            continue
        marks.append((offset_by_index[at], mark.get("title") or f"Chapter {mark.get('index')}"))
    marks.sort(key=lambda m: m[0])

    # Sanity-check the reconstruction against the file it describes. A marker
    # is a promise about where something is; one that is minutes out is worse
    # than a chapter missing from the contents, so an untrustworthy timeline
    # is dropped rather than published.
    # Compared on where the reconstructed timeline ENDS, walked with the same
    # rules as the offsets. It used to be the last clip's start plus a guess
    # at that clip's length (the gap between the two clips before it), so a
    # short clip followed by a long last one predicted a file far too short
    # and correct marks were thrown away (issue #74).
    if file_seconds and rendered_indexes:
        allowed = max(MARKER_DRIFT_FLOOR, file_seconds * MARKER_DRIFT_TOLERANCE)
        if abs(end - file_seconds) > allowed:
            return []
    return marks


# Playback speed applied at export (2026-10-03): Breeze reads this book
# noticeably slower than Qwen did, and a listener's player speed is not
# something the file can rely on. ffmpeg's atempo stretches time WITHOUT moving
# pitch, so voices keep their identity; pauses scale with the speech, which is
# what "speed" means to a listener. One atempo stage covers 0.5-2.0. Applied
# only here, at the last step -- the rendered chapters are never touched, so a
# different speed is just another export.
SPEED_RANGE = (0.5, 2.0)


def check_speed(speed) -> float:
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        raise ExportError("The narration speed must be a number, e.g. 1.1.")
    lo, hi = SPEED_RANGE
    if not lo <= speed <= hi:
        raise ExportError(f"The narration speed must be between {lo} and {hi}.")
    return round(speed, 3)


def _tempo_args(speed: float) -> list:
    return [] if speed == 1.0 else ["-filter:a", f"atempo={speed}"]


def _escape_metadata(value: str) -> str:
    """ffmetadata escaping: = ; # \\ and newline all need a backslash."""
    return re.sub(r"([=;#\\\n])", r"\\\1", str(value))


def build_ffmetadata(entries: list, tags: dict, speed: float = 1.0) -> str:
    """An ffmetadata document: global tags plus one [CHAPTER] per entry.

    Chapter boundaries are cumulative durations in milliseconds. They are
    derived from the actual files rather than from anything the pipeline
    recorded, so a marker can never point somewhere the audio does not.
    `speed` is the export's playback speed: every time is divided by it, as
    the audio's is.
    """
    lines = [";FFMETADATA1"]
    for key, value in tags.items():
        if value:
            lines.append(f"{key}={_escape_metadata(value)}")

    # Flatten every file's marks into one timeline. A marker's END is the
    # next marker's START, so a file holding three of the book's chapters
    # produces three markers rather than one -- which is the whole point.
    marks = []
    file_start_ms = 0
    for entry in entries:
        for offset, title in (entry.get("marks") or [(0.0, entry["title"])]):
            marks.append((file_start_ms + int(round(offset * 1000 / speed)), title))
        file_start_ms += int(round(entry["seconds"] * 1000 / speed))

    for i, (start_ms, title) in enumerate(marks):
        end_ms = marks[i + 1][0] if i + 1 < len(marks) else file_start_ms
        if end_ms <= start_ms:
            continue  # a zero-length marker is worse than no marker
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start_ms}", f"END={end_ms}",
                  f"title={_escape_metadata(title)}"]
    return "\n".join(lines) + "\n"


def export_volume(vault_path: Path, book_name: str, text: str, chapters: list, volume: int, *,
                  destination: Path, tags: dict = None, cover: Path = None, characters: list = None,
                  bitrate: str = DEFAULT_BITRATE, speed: float = 1.0, progress_callback=None,
                  cancel_event=None) -> dict:
    """Package one volume into a single .m4b at `speed` (SPEED_RANGE).
    Returns a summary dict; its `seconds` is the length of the file written."""
    speed = check_speed(speed)
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    entries = volume_chapters(vault_path, book_name, text, chapters, volume, characters=characters)
    if not entries:
        raise ExportError(f"Volume {volume} has no rendered chapter audio to export.")

    # The length of what is written: ffmpeg's progress reports output time.
    total_seconds = sum(e["seconds"] for e in entries) / speed
    report(f"Packaging {len(entries)} chapter(s), {total_seconds / 3600:.2f}h, at {bitrate}"
           + (f", {speed:g}x speed" if speed != 1.0 else "") + "...", current=0, total=100)

    destination.parent.mkdir(parents=True, exist_ok=True)
    work = destination.parent / f".{destination.stem}.tmp"
    work.mkdir(parents=True, exist_ok=True)
    # ffmpeg writes HERE, and the file takes the real name only once ffmpeg
    # has exited 0. Writing to the destination directly meant `-y` truncated
    # the previous, complete export the moment a re-export started, and a
    # cancel or failure left a partial .m4b that the Export step then listed
    # (and served) as exported (issue #60).
    partial = work / f"partial{destination.suffix or '.m4b'}"
    concat_list = work / "chapters.txt"
    metadata_file = work / "chapters.ffmeta"

    # The concat demuxer needs paths escaped for its own quoting rules.
    concat_list.write_text(
        "".join("file '{}'\n".format(str(e["path"]).replace("'", "'\\''")) for e in entries),
        encoding="utf-8")
    metadata_file.write_text(build_ffmetadata(entries, tags or {}, speed), encoding="utf-8")

    command = ["ffmpeg", "-y", "-hide_banner", "-nostdin",
               "-f", "concat", "-safe", "0", "-i", str(concat_list),
               "-i", str(metadata_file)]
    if cover is not None:
        command += ["-i", str(cover)]
    command += ["-map", "0:a", "-map_metadata", "1"]
    if cover is not None:
        command += ["-map", "2:v", "-disposition:v", "attached_pic", "-c:v", "copy"]
    command += _tempo_args(speed)
    command += ["-c:a", "aac", "-b:a", bitrate,
                # Force a millisecond movie timescale. Without it the muxer
                # inherits the audio's sample rate (24000 here) for the movie
                # header AND the chapter track, and a player that assumes
                # chapter marks are in milliseconds reads every timestamp 24x
                # too small. Cozy does exactly that: a 40-minute chapter shows
                # as 1:41 and the final marker swallows the remaining 17 hours.
                # ffprobe and VLC read the same file correctly, so this is
                # interop rather than corruption -- but a file only some
                # players can navigate is not a finished audiobook.
                "-movie_timescale", "1000",
                "-movflags", "+faststart",
                "-f", "ipod", "-progress", "pipe:1", "-loglevel", "error", str(partial)]

    # stderr goes to a FILE, not a pipe. Reading stdout in a loop while
    # leaving stderr on an undrained pipe deadlocks the moment ffmpeg writes
    # more than the 64KB pipe buffer -- it blocks on write, we block on read,
    # and the encode hangs forever with no error. -loglevel error keeps it
    # quiet in the normal case, but "usually quiet" is not a guarantee worth
    # betting a 17-hour encode on.
    stderr_path = work / "ffmpeg.stderr"
    last_percent = -1
    with stderr_path.open("w", encoding="utf-8") as stderr_file:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=stderr_file, text=True)
        for line in process.stdout:
            if cancel_event is not None and cancel_event.is_set():
                process.kill()
                process.stdout.close()
                process.wait()
                shutil.rmtree(work, ignore_errors=True)
                raise ExportError("Export cancelled.")
            if line.startswith("out_time_ms="):
                try:
                    done = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                percent = min(99, int(done / total_seconds * 100)) if total_seconds else 0
                if percent > last_percent:
                    last_percent = percent
                    report(f"Encoding... {percent}% ({done / 3600:.2f}h of {total_seconds / 3600:.2f}h)",
                           current=percent, total=100)
        process.stdout.close()
        process.wait()

    if process.returncode != 0:
        detail = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        shutil.rmtree(work, ignore_errors=True)
        raise ExportError(f"ffmpeg failed: {detail[-400:] or 'no output'}")

    os.replace(partial, destination)
    shutil.rmtree(work, ignore_errors=True)

    size = destination.stat().st_size
    report(f"Wrote {destination.name} -- {size / 1e6:.0f} MB, {len(entries)} chapter(s), "
           f"{total_seconds / 3600:.2f}h.", current=100, total=100)
    markers = [title for e in entries for _, title in (e.get("marks") or [(0.0, e["title"])])]
    return {"volume": volume, "path": str(destination), "bytes": size,
            "chapters": len(entries), "markers": len(markers), "seconds": total_seconds,
            "speed": speed, "titles": markers}


# -- one file per chapter -----------------------------------------------------
# The other shape an audiobook ships in, and the one an episodic serial wants:
# a folder of numbered files rather than a single navigable m4b. Same finished
# chapter audio, same encoder settings, cut at the same chapter marks the m4b
# would have embedded -- so the two exports can never disagree about where a
# chapter starts.

# A marker landing within a few seconds of the one before it is an artifact of
# reconstruction, not a chapter. Emitting it would produce a file of a few
# seconds sitting between two real ones.
MIN_SEGMENT_SECONDS = 5.0

# Zero-padded so a plain alphabetical listing is reading order. That is the
# only ordering some older players offer, and the reason to number at all.
def _safe_name(title: str, fallback: str) -> str:
    safe = "".join(ch for ch in (title or "") if ch.isalnum() or ch in " -_.,'()").strip()
    # Trailing dots and spaces are legal here and invalid on other filesystems
    # the folder may later be copied to.
    return safe.rstrip(" .") or fallback


# What chapter_filename produces: "07 - Title.m4a". Only files of this shape
# are ever removed from an export folder.
_CHAPTER_FILE = re.compile(r"^\d{2,} - .+\.m4a$")


def _swap_in_chapter_files(staging: Path, destination: Path) -> int:
    """Move a finished set of chapter files from `staging` into
    `destination`, then remove the files there that an earlier export wrote
    and this one did not. Returns how many were removed. Anything in the
    folder that is not named like a chapter file is left alone."""
    new = {f.name for f in staging.iterdir()}
    for name in sorted(new):
        os.replace(staging / name, destination / name)
    staging.rmdir()
    stale = [f for f in destination.iterdir()
             if f.is_file() and f.name not in new and _CHAPTER_FILE.match(f.name)]
    for f in stale:
        f.unlink()
    return len(stale)


def chapter_filename(position: int, title: str, total: int) -> str:
    width = max(2, len(str(total)))
    return f"{position:0{width}d} - {_safe_name(title, f'Chapter {position}')}.m4a"


def chapter_segments(entries: list) -> list:
    """[{path, start, duration, title}] -- one per chapter, across every unit.

    A unit wav can hold several of the book's chapters (short ones are merged
    into one extraction unit), so each `marks` entry becomes its own segment.
    When the marks could not be trusted, volume_chapters has already collapsed
    them to a single mark at 0 -- and this then emits the whole unit as one
    file, which is the right answer rather than a guess at where to cut.
    """
    segments = []
    for entry in entries:
        marks = entry.get("marks") or [(0.0, entry["title"])]
        bounds = []
        for offset, title in marks:
            # Drop a mark that sits on top of the previous one; keep the
            # earlier title, which is the one that opened the section.
            if bounds and offset - bounds[-1][0] < MIN_SEGMENT_SECONDS:
                continue
            bounds.append((max(0.0, float(offset)), title))
        if not bounds:
            bounds = [(0.0, entry["title"])]
        for index, (offset, title) in enumerate(bounds):
            end = bounds[index + 1][0] if index + 1 < len(bounds) else entry["seconds"]
            duration = end - offset
            if duration <= 0:
                continue
            segments.append({"path": entry["path"], "start": offset, "duration": duration,
                             "title": title or entry["title"], "label": entry["label"]})
    return segments


def export_chapters(vault_path: Path, book_name: str, text: str, chapters: list, volume: int, *,
                    destination: Path, tags: dict = None, cover: Path = None,
                    characters: list = None, bitrate: str = DEFAULT_BITRATE, speed: float = 1.0,
                    progress_callback=None, cancel_event=None) -> dict:
    """Write one .m4a per chapter into `destination`, at `speed`. Returns a
    summary dict; its lengths are those of the files written.

    Every file carries the album/artist tags and the cover, and a track number
    out of the total, because that is what makes a folder of files read as one
    audiobook in a player rather than as loose tracks.
    """
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    entries = volume_chapters(vault_path, book_name, text, chapters, volume, characters=characters)
    if not entries:
        raise ExportError(f"Volume {volume} has no rendered chapter audio to export.")
    segments = chapter_segments(entries)
    if not segments:
        raise ExportError(f"Volume {volume} produced no chapter segments to write.")

    tags = tags or {}
    speed = check_speed(speed)
    total_seconds = sum(s["duration"] for s in segments) / speed
    # Every file is written into a hidden sibling folder first and moved in
    # only when the whole set succeeded (see _swap_in_chapter_files). Writing
    # straight into the destination left a partial file on a failed encode,
    # and every earlier export's files beside the new ones (issue #61).
    destination.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}.tmp"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    report(f"Writing {len(segments)} chapter file(s), {total_seconds / 3600:.2f}h, at {bitrate}"
           + (f", {speed:g}x speed" if speed != 1.0 else "") + "...", current=0, total=len(segments))

    album = tags.get("album") or tags.get("title") or book_name
    written, failures = [], []
    for position, segment in enumerate(segments, start=1):
        if cancel_event is not None and cancel_event.is_set():
            shutil.rmtree(staging, ignore_errors=True)
            raise ExportError("Export cancelled.")
        out = staging / chapter_filename(position, segment["title"], len(segments))

        # -ss BEFORE -i, with -t for the length: the source is PCM, so the
        # seek is sample-accurate and there is nothing to be gained by
        # decoding from the start of the file.
        command = ["ffmpeg", "-y", "-hide_banner", "-nostdin",
                   "-ss", f"{segment['start']:.3f}", "-t", f"{segment['duration']:.3f}",
                   "-i", str(segment["path"])]
        if cover is not None:
            command += ["-i", str(cover)]
        command += ["-map", "0:a"]
        if cover is not None:
            command += ["-map", "1:v", "-disposition:v", "attached_pic", "-c:v", "copy"]
        # -ss/-t above cut the SOURCE; the tempo filter then shortens the cut.
        command += _tempo_args(speed)
        command += ["-c:a", "aac", "-b:a", bitrate]
        for key, value in {
            "title": segment["title"],
            "album": album,
            "artist": tags.get("artist", ""),
            "album_artist": tags.get("album_artist", ""),
            "date": tags.get("date", ""),
            "genre": tags.get("genre", "Audiobook"),
            "comment": tags.get("comment", ""),
            "track": f"{position}/{len(segments)}",
        }.items():
            if value:
                command += ["-metadata", f"{key}={value}"]
        command += ["-movflags", "+faststart", "-loglevel", "error", str(out)]

        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            detail = (result.stderr or "").strip()[-300:]
            failures.append({"file": out.name, "error": detail})
            report(f"FAILED {out.name}: {detail or 'no output'}", current=position, total=len(segments))
            continue
        seconds = segment["duration"] / speed
        written.append({"path": str(destination / out.name), "title": segment["title"],
                        "seconds": seconds, "bytes": out.stat().st_size})
        report(f"{out.name} ({seconds / 60:.1f} min)",
               current=position, total=len(segments))

    if failures:
        # All or nothing: a folder that is part this export and part the last
        # one is not an audiobook. The previous export stays as it was.
        shutil.rmtree(staging, ignore_errors=True)
        raise ExportError(f"{len(failures)} of {len(segments)} chapter file(s) failed to encode, so the folder "
                          f"was left as it was. First: {failures[0]['file']}: {failures[0]['error'] or 'no output'}")
    removed = _swap_in_chapter_files(staging, destination)

    size = sum(f["bytes"] for f in written)
    report(f"Wrote {len(written)} file(s) to {destination.name} -- {size / 1e6:.0f} MB, "
           f"{total_seconds / 3600:.2f}h."
           + (f" Removed {removed} file(s) left from an earlier export." if removed else ""),
           current=len(segments), total=len(segments))
    return {"volume": volume, "directory": str(destination), "files": written,
            "chapters": len(written), "failed": failures, "bytes": size,
            "seconds": total_seconds, "speed": speed, "titles": [f["title"] for f in written]}


# -- cover art ---------------------------------------------------------------
# Almost every ebook already carries its cover, so asking the user to find and
# upload one is asking them to redo work the file has already done. Extraction
# is best-effort by design: a missing or unreadable cover is not an error, it
# just means the panel offers an upload instead.

_EPUB_COVER_META = re.compile(r'<meta[^>]*name=["\']cover["\'][^>]*content=["\']([^"\']+)["\']', re.I)
_EPUB_ITEM = re.compile(r'<item\b[^>]*>', re.I)
_ATTR = re.compile(r'(\w[\w:-]*)\s*=\s*["\']([^"\']*)["\']')


def _zip_member(archive, wanted: str):
    """Case/prefix-tolerant lookup -- epub hrefs are relative to the OPF."""
    names = archive.namelist()
    wanted = wanted.lstrip("./")
    for name in names:
        if name == wanted or name.lower() == wanted.lower():
            return name
    tail = wanted.rsplit("/", 1)[-1].lower()
    for name in names:
        if name.rsplit("/", 1)[-1].lower() == tail:
            return name
    return None


def _epub_cover_member(archive) -> str:
    """The cover image inside an epub, by the three conventions in the wild."""
    opfs = [n for n in archive.namelist() if n.lower().endswith(".opf")]
    for opf in opfs:
        try:
            raw = archive.read(opf).decode("utf-8", "replace")
        except Exception:
            continue
        base = opf.rsplit("/", 1)[0] + "/" if "/" in opf else ""
        items = []
        for tag in _EPUB_ITEM.findall(raw):
            attrs = dict(_ATTR.findall(tag))
            if attrs.get("href"):
                items.append(attrs)

        # 1. EPUB 3: the manifest item declares properties="cover-image".
        for attrs in items:
            if "cover-image" in (attrs.get("properties") or ""):
                member = _zip_member(archive, base + attrs["href"])
                if member:
                    return member

        # 2. EPUB 2: <meta name="cover" content="<manifest id>">.
        match = _EPUB_COVER_META.search(raw)
        if match:
            cover_id = match.group(1)
            for attrs in items:
                if attrs.get("id") == cover_id:
                    member = _zip_member(archive, base + attrs["href"])
                    if member:
                        return member

    # 3. Neither declared: fall back to the largest image called "cover",
    #    then to the largest image at all. Largest because a thumbnail and a
    #    full cover often both ship, and the small one is never the one wanted.
    images = [i for i in archive.infolist()
              if Path(i.filename).suffix.lower() in COVER_SUFFIXES]
    if not images:
        return None
    named = [i for i in images if "cover" in i.filename.lower()]
    return max(named or images, key=lambda i: i.file_size).filename


def extract_cover(source: Path, destination: Path) -> Path | None:
    """Pull the cover out of an ebook, or find one sitting beside it.

    Returns the written path, or None when there is nothing to find. Never
    raises -- a malformed archive is a missing cover, not a failed export.
    """
    import zipfile
    if source is None or not source.is_file():
        return None
    try:
        if zipfile.is_zipfile(source):
            with zipfile.ZipFile(source) as archive:
                member = _epub_cover_member(archive)
                if member:
                    suffix = Path(member).suffix.lower()
                    target = destination.with_suffix(suffix if suffix in COVER_SUFFIXES else ".jpg")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(member))
                    return target
        # Not an archive (pdf, txt): look for a sibling image, either named
        # after the book or generically "cover".
        for candidate in sorted(source.parent.glob("*")):
            if candidate.suffix.lower() not in COVER_SUFFIXES:
                continue
            stem = candidate.stem.lower()
            if stem == "cover" or stem == source.stem.lower():
                target = destination.with_suffix(candidate.suffix.lower())
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(candidate.read_bytes())
                return target
    except Exception:
        return None
    return None


# -- per-volume metadata the user edits --------------------------------------

def metadata_path(output_dir: Path, book_name: str) -> Path:
    return output_dir / f"{book_name}.export.json"


def read_metadata(output_dir: Path, book_name: str) -> dict:
    path = metadata_path(output_dir, book_name)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def write_metadata(output_dir: Path, book_name: str, volume: int, values: dict) -> dict:
    stored = read_metadata(output_dir, book_name)
    stored[str(volume)] = {**stored.get(str(volume), {}), **values}
    fileio.atomic_write_text(metadata_path(output_dir, book_name), json.dumps(stored, indent=2, ensure_ascii=False))
    return stored


# Appended to the comment of everything a Breeze project exports: Breeze TTS 2's
# weights are under the BreezeBlue Research and Non-Commercial License, which
# covers the audio they produce. Said in the file itself, because the file is
# what gets passed around.
BREEZE_NOTICE = ("Narrated with Breeze TTS 2 -- research and non-commercial use only "
                 "(BreezeBlue Research and Non-Commercial License).")


def tags_for(values: dict, fallback_title: str, backend: str = "qwen") -> dict:
    """The ffmetadata global tags for one volume, from edited values. A Breeze
    export always carries BREEZE_NOTICE in its comment, whatever was typed."""
    title = (values.get("title") or "").strip() or fallback_title
    tags = {
        "title": title,
        "album": (values.get("series") or "").strip() or title,
        "artist": (values.get("author") or "").strip(),
        "album_artist": (values.get("author") or "").strip(),
        "date": (values.get("year") or "").strip(),
        "genre": "Audiobook",
        "comment": (values.get("comment") or "").strip(),
    }
    index = (values.get("series_index") or "").strip() if isinstance(values.get("series_index"), str) else values.get("series_index")
    if index:
        tags["track"] = str(index)
    if backend == "breeze" and BREEZE_NOTICE not in tags["comment"]:
        tags["comment"] = f"{tags['comment']} {BREEZE_NOTICE}".strip()
    return {k: v for k, v in tags.items() if v}

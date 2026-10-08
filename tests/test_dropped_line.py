"""A line that drops out of a chapter must not shift its audio (issue #55).

    .venv/bin/python tests/test_dropped_line.py

When a line disappears (its speaker stops resolving, a rewrite blanks it)
every later unit is renumbered and its clip is relocated -- nothing new to
synthesize. The manifest used to be written only after a synthesized batch,
so it kept each index's OLD hash while the files had moved: every later
render copied the wrong clip one place further along, and the chapter wav
was never rebuilt, so the dropped line stayed audible. Built on
tests/test_breeze_narration.py's stubbed Breeze project (temp directories only);
the fake TTS makes each clip's length say which line it holds.
"""
import json
import re
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import test_breeze_narration as tb   # noqa: E402  (pins env and stubs before lib imports)
import numpy as np                   # noqa: E402
import breeze_tts                    # noqa: E402
import narration                     # noqa: E402
import projects                      # noqa: E402

SPEAKERS = ["Narrator", "Anna", "Bo"]


def _seconds_for(text: str) -> float:
    return 0.3 + 0.05 * int(re.search(r"Line (\d+)", text).group(1))


def _fake_tts(project):
    out = projects.audio_dir(project, "breeze")

    def render(items, base_url=None):
        for item in items:
            seconds = _seconds_for(item["text"])
            t = np.arange(int(24000 * seconds)) / 24000
            path = out / f"{item['output_path']}.wav"
            path.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes((0.3 * np.sin(2 * np.pi * 220 * t) * 32767).astype(np.int16).tobytes())
        return {"clips": [{"seconds": _seconds_for(i["text"]), "truncated": False} for i in items]}
    breeze_tts.synthesize_items = render


def _lines(skip=()):
    return [tb._line(SPEAKERS[k % 3], f"Line {k}.", "neutral", "Calm.") for k in range(6) if k not in skip]


def _write_script(project, lines):
    (projects.llm_dir(project, tb.BOOK) / "script" / "Chapter 1.json").write_text(json.dumps(lines), encoding="utf-8")


def _check_clips(project, label):
    """Every unit's clip holds that unit's line, and the chapter wav is what a
    fresh re-assembly of those clips gives."""
    lines = narration._read_script(project, tb.BOOK, "1")
    units = narration.resolve_chapter_units(tb.BOOK, "1", lines, tb.CAST, narration._registered_voices())["units"]
    clips = narration.rendered_clip_paths(project, tb.BOOK, "1", units)
    assert sorted(clips) == [u["index"] for u in units], f"{label}: clips {sorted(clips)}"
    for unit in units:
        with wave.open(str(clips[unit["index"]]), "rb") as w:
            got = w.getnframes() / 24000
        assert abs(got - _seconds_for(unit["text"])) < 0.01, f"{label}: unit {unit['index']} ({unit['text']}) holds {got:.2f}s"
    chapter = narration._chapter_wav_path(project, tb.BOOK, "1")
    built = chapter.read_bytes()
    narration.reassemble_chapters(project, tb.BOOK, tb.CAST, ["1"], skip_finished=False)
    assert chapter.read_bytes() == built, f"{label}: the chapter wav still holds the old clips"
    status = narration.chapter_status(project, tb.BOOK, "1", tb.CAST)["status"]
    assert status == "done", f"{label}: chapter status {status}"


def test_a_dropped_line_on_the_generate_button_path():
    with tb._project(_lines()) as (project, _requests):
        _fake_tts(project)
        assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
        _check_clips(project, "first render")
        _write_script(project, _lines(skip={1}))
        for render in ("render after the drop", "render after that"):
            assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
            _check_clips(project, render)


def test_a_dropped_line_on_the_pooled_path():
    with tb._project(_lines()) as (project, _requests):
        _fake_tts(project)
        assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
        _write_script(project, _lines(skip={1}))
        for render in ("pooled render after the drop", "pooled render after that"):
            work = narration._prepare_chapter_work(project, tb.BOOK, "1", tb.CAST, narration._registered_voices(),
                                                   narration.TEMPERATURE_DEFAULT)
            assert not work["todo_units"], "only relocations here -- nothing to synthesize"
            assert narration._assemble_chapter(project, tb.BOOK, work)["status"] == "done"
            _check_clips(project, render)


def test_a_redesigned_voice_shows_its_lines_as_needing_a_render():
    """The booth read a finished manifest as "done" without checking voices,
    so a redesigned character's chapters still looked finished while the next
    run was going to re-render their lines (2026-10-08)."""
    import os
    import time
    import voice_paths
    with tb._project(_lines()) as (project, _requests):
        _fake_tts(project)
        narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)
        before = narration.chapter_status(project, tb.BOOK, "1", tb.CAST)
        assert before["status"] == "done" and not before.get("voice_changed"), before
        lines = narration._read_script(project, tb.BOOK, "1")
        units = narration.resolve_chapter_units(tb.BOOK, "1", lines, tb.CAST, narration._registered_voices())["units"]
        anna = next(u["voice_name"] for u in units if "/Anna/" in u["voice_name"])
        root = voice_paths.root()
        meta, wav = root / f"{anna}.meta.json", root / f"{anna}.wav"
        target = meta if meta.is_file() else wav            # what voice_fingerprint reads
        target.write_bytes(target.read_bytes() + b" ")      # the voice redesigned
        os.utime(target, ns=(time.time_ns(), time.time_ns()))
        after = narration.chapter_status(project, tb.BOOK, "1", tb.CAST)
        annas = sum(1 for u in units if u["voice_name"] == anna)
        assert after["status"] == "partial" and after["voice_changed"] == ["Anna"], after
        assert after["done_chunks"] == after["total_chunks"] - annas, after


def test_a_redesigned_voice_unfinishes_a_finished_chapter_and_generate_all_rerenders_it():
    """Chapters marked finished kept a redesigned character's old voice:
    Generate all skips finished chapters (2026-10-08). A redesign now makes
    the mark out of date, as a script change does, and the next run
    re-renders that voice's lines."""
    import os
    import time
    import voice_paths
    with tb._project(_lines()) as (project, _requests):
        _fake_tts(project)
        narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)
        narration.set_accepted(project, tb.BOOK, "1", True)
        assert narration.accepted_state(project, tb.BOOK, "1") == narration.ACCEPTED_YES
        lines = narration._read_script(project, tb.BOOK, "1")
        units = narration.resolve_chapter_units(tb.BOOK, "1", lines, tb.CAST, narration._registered_voices())["units"]
        anna = next(u["voice_name"] for u in units if "/Anna/" in u["voice_name"])
        root = voice_paths.root()
        target = root / f"{anna}.meta.json" if (root / f"{anna}.meta.json").is_file() else root / f"{anna}.wav"
        target.write_bytes(target.read_bytes() + b" ")
        os.utime(target, ns=(time.time_ns(), time.time_ns()))
        assert narration.accepted_state(project, tb.BOOK, "1") == narration.ACCEPTED_STALE
        assert narration.voices_changed(project, tb.BOOK, "1") == ["Anna"]
        raw = narration._local_output_dir(tb.BOOK, "1") / "raw"
        stamps = {u["index"]: (raw / f"{u['index']:04d}.wav").stat().st_mtime_ns for u in units}
        time.sleep(0.01)
        assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
        assert narration.voices_changed(project, tb.BOOK, "1") == [], "re-rendered in the new voice"
        redone = {u["index"] for u in units if (raw / f"{u['index']:04d}.wav").stat().st_mtime_ns != stamps[u["index"]]}
        assert redone == {u["index"] for u in units if u["voice_name"] == anna}, "Anna's lines, and only hers"


def test_the_pooled_path_rerenders_a_redesigned_voices_lines_and_only_those():
    import os
    import time
    import voice_paths
    with tb._project(_lines()) as (project, _requests):
        _fake_tts(project)
        narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)
        lines = narration._read_script(project, tb.BOOK, "1")
        units = narration.resolve_chapter_units(tb.BOOK, "1", lines, tb.CAST, narration._registered_voices())["units"]
        anna = next(u["voice_name"] for u in units if "/Anna/" in u["voice_name"])
        root = voice_paths.root()
        target = root / f"{anna}.meta.json" if (root / f"{anna}.meta.json").is_file() else root / f"{anna}.wav"
        target.write_bytes(target.read_bytes() + b" ")
        os.utime(target, ns=(time.time_ns(), time.time_ns()))
        work = narration._prepare_chapter_work(project, tb.BOOK, "1", tb.CAST, narration._registered_voices(),
                                               narration.TEMPERATURE_DEFAULT)
        assert sorted(u["index"] for u in work["todo_units"]) == sorted(u["index"] for u in units if u["voice_name"] == anna)


def test_an_unchanged_chapter_is_not_rebuilt():
    with tb._project(_lines()) as (project, _requests):
        _fake_tts(project)
        narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)
        chapter = narration._chapter_wav_path(project, tb.BOOK, "1")
        before = chapter.stat().st_mtime_ns
        narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)
        assert chapter.stat().st_mtime_ns == before, "a chapter with nothing changed was re-assembled"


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

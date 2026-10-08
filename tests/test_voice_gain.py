"""Per-voice volume (lib/voice_gain.py): stored per project and backend by the
voice's folder, applied in the per-clip levelling, and part of what a chapter
records it was built from -- so a changed gain rebuilds that chapter, and no
gain rebuilds nothing.

    .venv/bin/python tests/test_voice_gain.py

Real ffmpeg on generated tones. AUDIOBOOK_PROJECT is pinned to a temporary
project, never the user's loaded one.
"""
import math
import os
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

BOOKS = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_STATE_DIR"] = str(Path(tempfile.mkdtemp()))
os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(BOOKS)

import audio_mastering  # noqa: E402
import narration  # noqa: E402
import projects  # noqa: E402
import voice_gain  # noqa: E402

PROJECT = projects.create(BOOKS, "Gain Book")
os.environ["AUDIOBOOK_PROJECT"] = str(PROJECT)


def _tone(path: Path, amplitude: float, seconds: float = 1.5, rate: int = 24000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(amplitude * 32767 * math.sin(2 * math.pi * 220 * i / rate)))
                               for i in range(int(seconds * rate))))
    return path


def _mean(path: Path) -> float:
    return audio_mastering._measure_volume(path)["mean_volume"]


def test_a_gain_is_stored_per_backend_by_the_voices_folder():
    assert voice_gain.set_gain(PROJECT, "breeze", "Gain Book/main_characters/Aurel/neutral", 4.3) == 4.5, "0.5 dB steps"
    assert voice_gain.load(PROJECT, "breeze") == {"Gain Book/main_characters/Aurel": 4.5}
    assert voice_gain.load(PROJECT, "qwen") == {}, "the other tree's voice of the same name is another voice"
    assert voice_gain.of_clip("Gain Book/main_characters/Aurel/angry", voice_gain.load(PROJECT, "breeze")) == 4.5
    voice_gain.set_gain(PROJECT, "breeze", "Gain Book/main_characters/Aurel", 0)
    assert voice_gain.load(PROJECT, "breeze") == {}, "0 removes it"
    for bad in (13, -12.5, "loud"):
        try:
            voice_gain.set_gain(PROJECT, "breeze", "Gain Book/main_characters/Aurel", bad)
            raise AssertionError(f"{bad!r} accepted")
        except voice_gain.GainError:
            pass


def test_levelling_adds_the_gain_and_redoes_only_the_clips_whose_gain_changed():
    work = Path(tempfile.mkdtemp())
    a, b = _tone(work / "0001.wav", 0.5), _tone(work / "0002.wav", 0.05)
    out = work / "normalized"
    first = audio_mastering.normalize_batch([a, b], out, gains=[0.0, 6.0])
    assert abs(_mean(first[0]) - audio_mastering.TARGET_MEAN_DB) < 0.6, _mean(first[0])
    assert abs(_mean(first[1]) - (audio_mastering.TARGET_MEAN_DB + 6)) < 0.6, _mean(first[1])
    stamps = [p.stat().st_mtime_ns for p in first]
    time.sleep(0.05)
    again = audio_mastering.normalize_batch([a, b], out, gains=[0.0, 6.0])
    assert [p.stat().st_mtime_ns for p in again] == stamps, "nothing changed: nothing redone"
    time.sleep(0.05)
    changed = audio_mastering.normalize_batch([a, b], out, gains=[0.0, 3.0])
    assert changed[0].stat().st_mtime_ns == stamps[0] and changed[1].stat().st_mtime_ns != stamps[1]
    assert abs(_mean(changed[1]) - (audio_mastering.TARGET_MEAN_DB + 3)) < 0.6
    # Without gains (every caller before this existed): the old behaviour, and the record is cleared.
    audio_mastering.normalize_batch([a, b], out)
    assert not (out / ".gains.json").exists()


def test_a_changed_gain_changes_what_a_chapter_was_built_from_and_no_gain_changes_nothing():
    chunks = [{"index": 0, "hash": "h0", "status": "done", "voice_name": "Gain Book/main_characters/Aurel/neutral"},
              {"index": 1, "hash": "h1", "status": "done", "voice_name": "Gain Book/narrator/Narrator/neutral"},
              {"index": 2, "hash": "h2", "status": "failed", "voice_name": "Gain Book/main_characters/Aurel/neutral"}]
    assert narration._built_from(chunks, {}) == narration._done_hashes(chunks) == ["h0", "h1"], \
        "a chapter assembled before gains existed is not rebuilt"
    assert narration._built_from(chunks, {"Gain Book/main_characters/Aurel": 4.5}) == ["h0@+4.5dB", "h1"]
    old = [{"index": 0, "hash": "h0", "status": "done"}]          # a manifest from before voice_name was recorded
    assert narration._built_from(old, {"Gain Book/main_characters/Aurel": 4.5}) == ["h0"]


if __name__ == "__main__":
    if subprocess.run(["ffmpeg", "-version"], capture_output=True).returncode:
        sys.exit("ffmpeg is needed")
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

"""Noise at the end of a Breeze clip: a short burst right at the cut, after a dip.

    .venv/bin/python tests/test_clip_ending.py

The rule (lib/clip_ending.py) was set by ear, 2026-10-14: it matched all ten of
the user's verdicts on one book and all six on the other. Synthetic audio here;
no model, no server.
"""
import math
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import clip_ending  # noqa: E402

RATE = 24000


def tone(seconds, level=0.3, hz=150):
    t = np.arange(int(RATE * seconds)) / RATE
    return (level * 32767 * np.sin(2 * math.pi * hz * t)).astype(np.int16)


def quiet(seconds):
    return np.zeros(int(RATE * seconds), dtype=np.int16)


def clip(*parts):
    return np.concatenate(parts)


def test_a_burst_after_the_line_at_the_cut_is_junk():
    found = clip_ending.junk_tail(clip(tone(1.2), quiet(0.3), tone(0.06, hz=90)), RATE)
    assert found and 50 <= found["burst_ms"] <= 70 and found["dip_ms"] >= 280, found
    # Quieter than the line still counts: the user heard -20 dB ones as "minor".
    assert clip_ending.junk_tail(clip(tone(1.2), quiet(0.3), tone(0.04, level=0.03)), RATE)


def test_what_is_not_junk():
    cases = {
        "a clean ending, silence to the cut": clip(tone(1.2), quiet(0.4)),
        "a shout that runs loud to the cut (no dip before it)": tone(1.5, level=0.8),
        "a word after a pause, longer than a burst": clip(tone(1.0), quiet(0.3), tone(0.4)),
        "a burst followed by silence (not at the cut)": clip(tone(1.0), quiet(0.3), tone(0.05), quiet(0.3)),
        "silence": quiet(1.0),
        "nothing before it -- the piece is the line itself": clip(quiet(0.5), tone(0.2)),
    }
    for name, samples in cases.items():
        assert clip_ending.junk_tail(samples, RATE) is None, name


def test_a_file_is_read_and_a_bad_one_is_no_answer():
    folder = Path(tempfile.mkdtemp())
    path = folder / "c.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(clip(tone(1.2), quiet(0.3), tone(0.06)).tobytes())
    assert clip_ending.check_file(path)
    (folder / "bad.wav").write_bytes(b"not a wav")
    assert clip_ending.check_file(folder / "bad.wav") is None
    assert clip_ending.check_file(folder / "missing.wav") is None


def test_the_qc_pass_lists_them_on_breeze_only():
    import audio_backend
    import qc
    folder = Path(tempfile.mkdtemp())
    paths = {}
    for index, samples in ((0, clip(tone(1.2), quiet(0.4))), (1, clip(tone(1.2), quiet(0.3), tone(0.06)))):
        paths[index] = folder / f"{index:04d}.wav"
        with wave.open(str(paths[index]), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(samples.tobytes())
    ctx = {"units": [{"index": 0, "text": "Fine."}, {"index": 1, "text": "Noisy."}, {"index": 2, "text": "Unrendered."}],
           "clip_path_for": paths.get}
    saved = audio_backend.active
    try:
        audio_backend.active = lambda *a, **k: "breeze"
        found = qc._check_clip_endings(ctx)
        assert found["count"] == 1 and found["items"][0]["index"] == 1, found
        audio_backend.active = lambda *a, **k: "qwen"
        assert qc._check_clip_endings(ctx) is None, "measured on Breeze clips, repaired by Breeze only"
    finally:
        audio_backend.active = saved
    assert any(c["id"] == "clip_endings" for c in qc.describe())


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

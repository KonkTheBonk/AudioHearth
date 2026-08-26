"""Loudness normalization must land every clip at the same level.

    .venv/bin/python tests/test_audio_mastering.py

The failure this exists for was heard before it was measured: a finished
book where some lines were noticeably louder than others. The cause was the
gain CAP -- the level was chosen so a clip's peak never moved, which lets one
hot transient decide the level of the whole clip. Measured on that book, 75%
of clips were capped and landed a median 2.0 dB (worst 6.3 dB) below target,
for an 8.6 dB spread in perceived loudness.

The fix is not EBU R128. loudnorm was tried, rejected, and re-tested on a
second book: 34% of its clips are under 3 seconds, and loudnorm put 23% of
those more than 1 LU off target with every one reporting LRA=0.00. See the
module header. What changed is the peak handling only.
"""
import math
import struct
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import audio_mastering  # noqa: E402


def _tone(path: Path, amplitude: float, seconds: float = 1.0, spike: bool = False) -> None:
    """A steady tone, optionally with one full-scale sample in the middle --
    the transient that used to decide a whole clip's level."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(24000 * seconds)
    frames = [struct.pack("<h", int(amplitude * 32767 * math.sin(i / 8.0))) for i in range(n)]
    if spike:
        frames[n // 2] = struct.pack("<h", 32000)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"".join(frames))


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def test_a_quiet_clip_reaches_the_target():
    d = _tmp()
    _tone(d / "in.wav", 0.05)
    audio_mastering.normalize_loudness(d / "in.wav", d / "out.wav")
    mean = audio_mastering._measure_volume(d / "out.wav")["mean_volume"]
    assert abs(mean - audio_mastering.TARGET_MEAN_DB) < 1.0, mean


def test_one_hot_transient_no_longer_holds_the_whole_clip_down():
    """The bug, pinned. Capping the gain at (ceiling - peak) left this clip
    ~17 dB below target because of a single sample."""
    d = _tmp()
    _tone(d / "in.wav", 0.05, spike=True)
    audio_mastering.normalize_loudness(d / "in.wav", d / "out.wav")
    stats = audio_mastering._measure_volume(d / "out.wav")
    assert abs(stats["mean_volume"] - audio_mastering.TARGET_MEAN_DB) < 1.0, stats
    # ...and the ceiling still holds.
    assert stats["max_volume"] <= audio_mastering.PEAK_CEILING_DB + 0.1, stats


def test_two_clips_at_different_levels_end_up_matched():
    """What the listener actually notices: not the absolute level, the jump
    between one line and the next."""
    d = _tmp()
    _tone(d / "in" / "quiet.wav", 0.03)
    _tone(d / "in" / "loud.wav", 0.40)
    out = audio_mastering.normalize_batch(
        [d / "in" / "quiet.wav", d / "in" / "loud.wav"], d / "out")
    means = [audio_mastering._measure_volume(p)["mean_volume"] for p in out]
    assert max(means) - min(means) < 1.0, means


def test_the_sample_rate_is_preserved():
    """The limiter chain must not resample: a normalized clip is concatenated
    with the rest of the chapter, and a rate change there is a rebuild."""
    d = _tmp()
    _tone(d / "in.wav", 0.1)
    audio_mastering.normalize_loudness(d / "in.wav", d / "out.wav")
    with wave.open(str(d / "out.wav"), "rb") as w:
        assert w.getframerate() == 24000, w.getframerate()


def test_output_from_an_older_method_is_redone():
    """The mtime check only notices a re-rendered SOURCE, not new code. With
    no method stamp, changing normalization would apply to new books only and
    leave every finished one uneven."""
    d = _tmp()
    _tone(d / "in" / "a.wav", 0.05)
    out = d / "out"
    audio_mastering.normalize_batch([d / "in" / "a.wav"], out)
    stamp = out / ".method"
    assert stamp.read_text(encoding="utf-8").strip() == audio_mastering.METHOD_VERSION

    produced = (out / "a.wav").stat().st_mtime_ns
    # Unchanged method: the clip is left alone.
    audio_mastering.normalize_batch([d / "in" / "a.wav"], out)
    assert (out / "a.wav").stat().st_mtime_ns == produced, "re-normalized for no reason"

    # An older stamp means everything here predates the current method.
    stamp.write_text("v1-capped", encoding="utf-8")
    audio_mastering.normalize_batch([d / "in" / "a.wav"], out)
    assert (out / "a.wav").stat().st_mtime_ns != produced, "stale output was kept"
    assert stamp.read_text(encoding="utf-8").strip() == audio_mastering.METHOD_VERSION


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

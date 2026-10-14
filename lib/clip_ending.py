"""Junk at the end of a Breeze clip: a short burst right at the cut.

Breeze sometimes ends a clip with sound the script never asked for, after the
line is over -- a thump, a "vinyl record skipping", a cut-off yelp
(2026-10-14). Pacing keeps it: anything above 2% of a clip's peak counts as
speech. It is in the raw output, so neither stitching, the pause gate nor the
export adds it.

What marks it is WHERE it sits, not what it sounds like: the clip's last
piece of sound reaches the cut, comes after a dip, and is short. A pitch or
spectrum rule missed four of the user's five confirmed cases (a junk thump
can be pitched); this rule matched all ten of their verdicts on one book
(seven junk, a laugh and two shouts that are fine -- speech that runs loud to
the cut has no dip before its end) and all six on the other, where it flags
6.4% of clips against 2.0%. A clip that stops mid-word fails it too, which is
a defect of its own.
"""
import wave
from pathlib import Path

import numpy as np

FRAME_S = 0.010
END_MS = 50          # the burst reaches this close to the cut
MIN_DIP_MS = 30      # after at least this much quiet
MAX_BURST_MS = 250   # and is no longer than this
SPEECH_PERCENTILE = 90
QUIET_BELOW_SPEECH_DB = 30
QUIET_FLOOR_DB = -45.0


def junk_tail(samples: np.ndarray, rate: int):
    """{"burst_ms", "dip_ms", "burst_at", "burst_db_vs_speech"} when the clip
    ends in a short burst after a dip, else None. `samples`: mono int16."""
    x = np.asarray(samples, dtype=np.float32) / 32768
    f = int(rate * FRAME_S)
    frames = x[: len(x) // f * f].reshape(-1, f)
    if not len(frames):
        return None
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-9)
    heard = db[db > -60]
    if heard.size < 8:
        return None
    speech = float(np.percentile(heard, SPEECH_PERCENTILE))
    on = db > max(QUIET_FLOOR_DB, speech - QUIET_BELOW_SPEECH_DB)
    sound = np.flatnonzero(on)
    if not sound.size or (len(db) - 1 - sound[-1]) * FRAME_S * 1000 >= END_MS:
        return None
    min_dip = round(MIN_DIP_MS / 1000 / FRAME_S)
    end = start = int(sound[-1])
    quiet, i = 0, end - 1
    while i >= 0:
        if on[i]:
            start, quiet = i, 0
        else:
            quiet += 1
            if quiet >= min_dip:
                break
        i -= 1
    before = np.flatnonzero(on[: start - min_dip + 1]) if i >= 0 else np.array([], dtype=int)
    if not before.size:
        return None                    # nothing before it: that piece is the line itself
    length = end - start + 1
    if length * FRAME_S * 1000 > MAX_BURST_MS:
        return None
    return {"burst_ms": int(round(length * FRAME_S * 1000)),
            "dip_ms": int(round((start - int(np.flatnonzero(on[:start])[-1]) - 1) * FRAME_S * 1000)),
            "burst_at": round(start * FRAME_S, 2),
            "burst_db_vs_speech": round(float(db[start:end + 1].max() - speech), 1)}


def check_file(path: Path):
    """junk_tail() of a 16-bit wav; None for one that cannot be read."""
    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2:
                return None
            rate, channels = w.getframerate(), w.getnchannels()
            samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    except (OSError, EOFError, wave.Error):
        return None
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return junk_tail(samples, rate)

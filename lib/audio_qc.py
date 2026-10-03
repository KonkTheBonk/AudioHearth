"""Post-generation quality checks on rendered narration clips.

Currently one check: a clip that says its text TWICE. Found by ear on
`'Ummmm….'` -- one word, rendered as two near-identical bursts -- and the
reason it needs its own detector is that narration's runaway cap cannot see
it by construction. That cap asks "did this clip run into its length
ceiling", and a doubled short line does not: `'Ummmm….'` came in at 2.56s
against a 6.77s cap, i.e. 0.38x. Doubling a small number leaves a small
number.

The check combines two signals, and deliberately requires both:

  1. more voiced bursts than the text's punctuation can justify -- a single
     unbroken word producing two separate bursts of speech
  2. duration at or beyond ~2x the corpus-fitted expectation

Either alone is a bad detector. Natural prosody pauses mid-phrase without
punctuation, so bursts alone flags ordinary speech (measured: 69 of 1,578
short clips, mostly fine). And plenty of clips are legitimately slow, so
duration alone flags stat blocks and emphatic delivery. Requiring both, on
the corpus this was built from, flagged exactly one clip out of 1,578 -- the
one a human had already identified, with nothing else.

REPORTING ONLY. Nothing here regenerates or rewrites anything.

Precision has since been measured at corpus scale (7,635 rendered chunks
across 28 chapters, 1,460 of them short enough to check):

  multi-burst clips                 424   (29% of short clips)
  clips at/over the duration ratio    7
  BOTH, i.e. flagged                  1   -- the known positive

Every gate is load-bearing, which the near-misses show better than the
totals do. Of the 7 clips slow enough to qualify, five had their extra burst
justified by punctuation ('Ah, ah!' at 3.35x, 'Yeah, why?' at 2.5x). The
sixth is the interesting one: 'Did you say something?' ran 3.36x expected
with 2 bursts against 1 justified segment -- it cleared BOTH of the first
two gates and was rejected only by burst similarity (0.48, just under the
0.5 floor), because its two bursts are very different lengths: a mid-phrase
pause, not the same words twice. Drop that third condition and the detector
would report a false positive louder than its one true one.

Still deliberately report-only. One confirmed positive is enough to trust
the rule's shape, not enough to let it spend GPU time on its own say-so: a
single true positive means precision is bounded below by nothing useful, and
a false positive that silently triggered a regeneration would cost real time
while looking like normal operation.
"""
import contextlib
import re
import wave

import numpy as np

# Fitted over 8,292 rendered clips (least squares, clips <=300 chars):
# duration ~= 0.47s + 0.0554 * chars. Used as the "how long should this have
# taken" baseline rather than a per-character ratio, for the same reason
# narration's cap is affine -- short clips carry a fixed overhead that makes
# a pure ratio meaningless.
_EXPECTED_BASE_SECONDS = 0.47
_EXPECTED_SECONDS_PER_CHAR = 0.0554

# p99 of actual/expected across clips <=40 chars. Below this, "slow" is
# ordinary; the distribution's own tail is the threshold rather than a
# guessed number.
_DURATION_RATIO_THRESHOLD = 2.07

# A real repeat has two bursts of *similar length* -- the same words twice.
# A breath, a stutter or a trailing sigh does not, so this rejects them.
_BURST_SIMILARITY_MIN = 0.5

# Envelope analysis. 8% of peak separates speech from room tone on these
# clips; 120ms is long enough that ordinary intra-word gaps don't split a
# burst, short enough to catch the pause between two utterances.
_HOP_MS = 10
_VOICED_FRACTION_OF_PEAK = 0.08
_GAP_MS = 120
_MIN_BURST_SECONDS = 0.12

# Only short clips are checked. Doubling a long line would blow through the
# runaway cap and be caught there, and burst counting gets unreliable once a
# clip has many legitimate sentences.
MAX_CHARS_CHECKED = 40


def expected_seconds(text: str) -> float:
    return _EXPECTED_BASE_SECONDS + _EXPECTED_SECONDS_PER_CHAR * len(text)


def text_segments(text: str) -> int:
    """How many separate utterances the text can justify.

    Splitting on sentence and clause punctuation, so `'Ah, ah!'` legitimately
    accounts for two bursts while `'Ummmm….'` accounts for one. Always at
    least 1.
    """
    parts = [p for p in re.split(r"[,;.!?…/\n]+|\s+-\s+", text) if p.strip()]
    return max(1, len(parts))


def voiced_bursts(path) -> list:
    """Lengths in seconds of each run of speech separated by >= _GAP_MS of
    quiet. Returns [] if the clip is unreadable or silent."""
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as w:
            if w.getsampwidth() != 2 or w.getnframes() == 0:
                return []
            rate = w.getframerate()
            audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
            if w.getnchannels() == 2:
                audio = audio.reshape(-1, 2).mean(axis=1)
    except Exception:
        return []

    hop = max(1, int(rate * _HOP_MS / 1000))
    usable = audio[:len(audio) - len(audio) % hop]
    if usable.size < hop * 5:
        return []
    envelope = np.sqrt((usable.reshape(-1, hop) ** 2).mean(axis=1))
    if envelope.max() <= 0:
        return []

    fps = rate / hop
    voiced = envelope > envelope.max() * _VOICED_FRACTION_OF_PEAK
    idx = np.flatnonzero(voiced)
    if idx.size < 5:
        return []

    bursts, start, quiet_run = [], int(idx[0]), 0
    for i in range(int(idx[0]), int(idx[-1]) + 1):
        if voiced[i]:
            if start is None:
                start = i
            quiet_run = 0
        else:
            quiet_run += 1
            if start is not None and quiet_run * 1000 / fps >= _GAP_MS:
                bursts.append((i - quiet_run - start + 1) / fps)
                start = None
    if start is not None:
        bursts.append((int(idx[-1]) - start + 1) / fps)
    return [b for b in bursts if b > _MIN_BURST_SECONDS]


def inspect_clip(path, text: str) -> dict | None:
    """Analyse one rendered clip against its source text.

    Returns None when the clip is too long to check or unreadable; otherwise
    a dict with the measurements and a `doubled` verdict.
    """
    if len(text) > MAX_CHARS_CHECKED:
        return None
    bursts = voiced_bursts(path)
    if len(bursts) < 2:
        return None

    try:
        with contextlib.closing(wave.open(str(path), "rb")) as w:
            seconds = w.getnframes() / float(w.getframerate())
    except Exception:
        return None

    expected = expected_seconds(text)
    ratio = seconds / expected if expected else 0.0
    justified = text_segments(text)
    similarity = min(bursts) / max(bursts) if max(bursts) else 0.0

    return {
        "seconds": round(seconds, 2),
        "expected_seconds": round(expected, 2),
        "duration_ratio": round(ratio, 2),
        "bursts": len(bursts),
        "text_segments": justified,
        "burst_similarity": round(similarity, 2),
        "doubled": (
            len(bursts) > justified
            and similarity >= _BURST_SIMILARITY_MIN
            and ratio >= _DURATION_RATIO_THRESHOLD
        ),
    }


def find_doubled(units: list, clip_path_for) -> list:
    """Check every unit's rendered clip, returning only the flagged ones.

    `units` are narration's resolved units (each with `index` and `text`);
    `clip_path_for(index)` resolves the rendered wav. Missing clips are
    skipped rather than reported -- a chunk that never rendered is a
    different problem, already visible as a failed chunk.
    """
    flagged = []
    for unit in units:
        # A Breeze line (it carries `instruction`) with an inline vocal event --
        # "(laughs) Yes!" -- is a burst and seconds more than its words, which
        # is exactly what this check reads as doubling. Not judged.
        if "instruction" in unit and "(" in unit["text"]:
            continue
        path = clip_path_for(unit["index"])
        if path is None or not path.is_file():
            continue
        result = inspect_clip(path, unit["text"])
        if result and result["doubled"]:
            flagged.append({"index": unit["index"], "text": unit["text"], **result})
    return flagged

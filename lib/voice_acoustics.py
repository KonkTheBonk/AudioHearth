"""Gender acoustic-plausibility check for a generated neutral voice clip,
via parselmouth (Praat in Python). F0 (fundamental frequency) is the single
most reliable acoustic correlate of perceived gender -- unlike age, where
jitter/shimmer/HNR correlate with voice quality/roughness far more loosely,
and this project's model appears to have the same kind of training-data
gap for age as it does for accent/non-human voice quality (see
PROJECT_PLAN.md) -- so this gate is deliberately scoped to sex only.

Motivated by a real, confirmed-live bug: certain voice_seed values make
VoiceDesign ignore the sex portion of the instruct entirely regardless of
wording (e.g. seed 1018; seeds 9109/9110, the generic_middleage_female_1/_2
archetypes, which kept rendering male on every "Regenerate" click since
generation is fully deterministic and the seed never changed on its own).

Known, honest limitation (found while calibrating F0_RANGE_HZ below against
this project's own real cast): F0 alone doesn't fully capture perceived
gender -- generic_middleage_female_2's 116Hz clearly reads as male and this
gate catches it, but generic_middleage_female_1 measured 210Hz, squarely
inside a normal female range, despite also being reported as sounding
male. Timbre/formant structure also drives gender perception and this
module doesn't check that. Treat a "plausible" result as "not an obvious
mismatch," not as "confirmed correct."
"""
from pathlib import Path

import parselmouth

# Calibrated empirically against this project's own already-generated,
# known-correct cast clips (Narrator/Adrian West/Jack Sanguis/The Baron
# Sanguis/Seneschal for male: 88-134Hz; Oracle/Xiao for female: 175-246Hz)
# -- not blindly trusted from general speech-science literature, since F0
# register depends on this specific TTS model/voice-design schema.
# Deliberately generous margins beyond the measured samples (a wide band,
# not a tight one): the goal is only to catch a genuinely wrong-register
# clip (a stuck seed), not to police normal within-gender variance. Redo
# this calibration (mean_f0() against a fresh batch of known-correct
# clips) if the underlying TTS model ever changes.
F0_RANGE_HZ = {
    "male": (75, 180),
    "female": (150, 280),
}

# What the gate actually applies (2026-10-03), after the first Breeze cast
# failed five correct voices three times each. A wrong-SEX render shows on ONE
# side -- a female voice too low, a male voice too high -- while a voice that is
# simply high or low for its sex is what the design asked for. Measured on
# Zenith's Breeze cast (34 voices): adult men 102-191 Hz (Lucius, "commanding",
# at 191), adult women 168-255, teenagers 282-371 whatever their sex, a
# "high-pitched" young woman 369. The Qwen calibration above is still inside
# these bounds (men 88-134, women 175-246), and still catches what it was built
# for: generic_middleage_female_2 at 116 Hz.
#   female        150 Hz and up     (450 = no voice; a measurement error)
#   male, adult   up to 200 Hz
#   male, teen    up to 320 Hz      (an unbroken or breaking voice is high)
#   child         not judged        (children's voices overlap whatever their sex)
_FEMALE_MIN, _FEMALE_MAX = 150, 450
_MALE_MIN, _MALE_MAX, _MALE_TEEN_MAX = 75, 200, 320


def plausible_range(sex: str, age_bucket: str = None) -> tuple | None:
    """(low, high) Hz a clip's mean F0 must fall in, or None = not judged."""
    if age_bucket == "child":
        return None
    if sex == "female":
        return _FEMALE_MIN, _FEMALE_MAX
    if sex == "male":
        return _MALE_MIN, _MALE_TEEN_MAX if age_bucket == "teenager" else _MALE_MAX
    return None


def mean_f0(wav_path) -> float | None:
    """Mean fundamental frequency (Hz) of a wav file, or None if pitch
    extraction found no voiced frames at all (e.g. a corrupt/silent clip).
    """
    sound = parselmouth.Sound(str(wav_path))
    pitch = sound.to_pitch()
    mean = parselmouth.praat.call(pitch, "Get mean", 0, 0, "Hertz")
    return None if mean != mean else mean  # Praat returns NaN (mean != mean), not None, for "no voiced frames"


def is_plausible_for_sex(wav_path: Path, sex: str, age_bucket: str = None) -> bool | None:
    """Whether the clip's mean F0 falls within plausible_range(sex, age).
    Returns None (not True/False) when there is nothing to judge -- a sex
    other than "male"/"female", a child, or F0 extraction failed -- callers
    should treat None as "can't judge," never as a failure to react to.
    """
    bounds = plausible_range(sex, age_bucket)
    if bounds is None:
        return None
    f0 = mean_f0(wav_path)
    if f0 is None:
        return None
    low, high = bounds
    return low <= f0 <= high

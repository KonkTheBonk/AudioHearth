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


def mean_f0(wav_path) -> float | None:
    """Mean fundamental frequency (Hz) of a wav file, or None if pitch
    extraction found no voiced frames at all (e.g. a corrupt/silent clip).
    """
    sound = parselmouth.Sound(str(wav_path))
    pitch = sound.to_pitch()
    mean = parselmouth.praat.call(pitch, "Get mean", 0, 0, "Hertz")
    return None if mean != mean else mean  # Praat returns NaN (mean != mean), not None, for "no voiced frames"


def is_plausible_for_sex(wav_path: Path, sex: str) -> bool | None:
    """Whether the clip's mean F0 falls within the expected range for
    `sex`. Returns None (not True/False) when `sex` isn't "male"/"female"
    (nothing to check against, e.g. a non-binary/unknown-sex character) or
    F0 extraction failed -- callers should treat None as "can't judge,"
    never as a failure to react to.
    """
    if sex not in F0_RANGE_HZ:
        return None
    f0 = mean_f0(wav_path)
    if f0 is None:
        return None
    low, high = F0_RANGE_HZ[sex]
    return low <= f0 <= high

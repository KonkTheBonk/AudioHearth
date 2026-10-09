"""Does a designed Breeze voice sound like its character's sex? (2026-10-09)

The check used to be the clip's mean F0 against a range per sex (men up to
200 Hz). Breeze casting designs fast, loud or excited voices, and those push
F0 up on their own: on a fresh book, six men the listener judged believable
averaged 207-321 Hz and were rejected, while the one take that did sound
wrong (253 Hz) sat between two right ones (248, 257) -- no limit separates them.

CAMPPlus speaker embeddings (the Breeze server's /v1/similarity) carry sex and
ignore speed and loudness: on that cast every woman sat closer to the women
and every man closer to the men, and the wrong take was the man nearest the
women. So a clip is compared with eight shipped reference voices
(breeze_sex_reference/: four men, four women, young to old, calm to lively --
designed with Breeze for this, kept only where they were unambiguous) and
judged by its LEAN, mean similarity to the men minus to the women:

  lean >= +MARGIN  -> sounds male      lean <= -MARGIN -> sounds female
  in between       -> no verdict; the caller falls back to the F0 range

Calibrated on that book against these references (44 clips, the listener's 14
verdicts): women -0.38..-0.11 plus one at +0.009, men +0.06..+0.25. The one
wrong take sat at +0.074, above an approved man (+0.061), so the lean alone
cannot judge the band near zero -- there the F0 range does (253 Hz: wrong;
144 Hz: right; the +0.009 woman at 228 Hz: right). Outside it, F0 is ignored:
that is what passes a shouting man at 248 Hz or a frantic one at 321 Hz.
The references are copied into the project's Breeze output tree once, so the
server -- or a worker's mirror -- can read them by name.
"""
import shutil
import statistics
from pathlib import Path

import audio_backend
import breeze_tts

REFERENCE_DIR = Path(__file__).with_name("breeze_sex_reference")
FOLDER = "_sex_reference"
MARGIN = 0.10


def _references() -> list:
    """The reference clips' names under the Breeze output tree, copied there
    when missing or different."""
    out = audio_backend.mount_root("breeze", "output") / FOLDER
    out.mkdir(parents=True, exist_ok=True)
    names = []
    for src in sorted(REFERENCE_DIR.glob("*.wav")):
        dest = out / src.name
        if not dest.is_file() or dest.stat().st_size != src.stat().st_size:
            shutil.copyfile(src, dest)
        names.append(f"{FOLDER}/{src.name}")
    return names


def lean(clip_name: str, base_url: str = None) -> float:
    """Mean CAMPPlus similarity of `clip_name` (a name the Breeze server
    resolves under /voices or /output) to the male references minus to the
    female ones. Raises breeze_tts.BreezeTTSError when the server cannot say."""
    refs = _references()
    clip = clip_name if clip_name.endswith(".wav") else f"{clip_name}.wav"
    scores = {}
    for pair in breeze_tts.similarity([clip] + refs, base_url=base_url):
        if clip in (pair["a"], pair["b"]):
            scores[pair["b"] if pair["a"] == clip else pair["a"]] = pair["score"]
    men = [s for name, s in scores.items() if Path(name).name.startswith("male_")]
    women = [s for name, s in scores.items() if Path(name).name.startswith("female_")]
    return statistics.mean(men) - statistics.mean(women)


def verdict(clip_name: str, sex: str, base_url: str = None):
    """(True / False / None, lean): whether the clip sounds like `sex`; None
    when the lean is inside the margin, the sex is neither male nor female, or
    the server could not be asked (lean None then)."""
    sex = (sex or "").strip().lower()
    if sex not in ("male", "female"):
        return None, None
    try:
        value = lean(clip_name, base_url)
    except breeze_tts.BreezeTTSError:
        return None, None
    if abs(value) < MARGIN:
        return None, value
    return (value > 0) == (sex == "male"), value

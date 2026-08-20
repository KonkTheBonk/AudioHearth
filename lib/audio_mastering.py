"""Deterministic audio post-processing (stage 7): loudness normalization so
every clip in a stitched-together chapter lands at the same perceived
level, not just whatever level it happened to render at. Independently
generated clips (different text, different emotion, different clone
reference) can differ audibly in level once concatenated -- confirmed by
ear on a real generated chapter.

Mean-volume (RMS) normalization via ffmpeg's `volumedetect` + a linear
`volume` gain -- not EBU R128 `loudnorm`. loudnorm was tried first and
rejected: two-pass linear mode's measurement algorithm is built around
longer broadcast-length content and is unreliable under ~3 seconds,
confirmed directly (19% of a real chapter's clips landed more than 1 LUFS
off target, all short single-utterance clips with LRA=0.00, silently
falling back to a dynamic mode that undershot the target). A large share of
this pipeline's clips are exactly that short (single-line interjections,
narrator attribution tags), so the failure mode isn't a rare edge case here.
RMS normalization is a plain linear gain from a simple mean-volume
measurement, with no duration-dependent gating logic to misbehave -- and
ACX's own audiobook submission spec is itself expressed in RMS terms
(-23dB to -18dB), not LUFS, so this is arguably the more directly
applicable standard for this content anyway.
"""
import re
import subprocess
from pathlib import Path

TARGET_MEAN_DB = -20.0  # ACX's RMS guidance is -23 to -18; -20 sits in the middle
PEAK_CEILING_DB = -3.0  # ACX's hard peak ceiling -- gain is capped so max_volume never exceeds this

_MEAN_RE = re.compile(r"mean_volume:\s*(-?\d+\.?\d*)\s*dB")
_MAX_RE = re.compile(r"max_volume:\s*(-?\d+\.?\d*)\s*dB")


def _measure_volume(input_path: Path) -> dict:
    result = subprocess.run(
        ["ffmpeg", "-i", str(input_path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    stderr = result.stderr
    mean = _MEAN_RE.search(stderr)
    peak = _MAX_RE.search(stderr)
    if not mean or not peak:
        raise RuntimeError(f"Could not parse volumedetect output for {input_path}:\n{stderr}")
    return {"mean_volume": float(mean.group(1)), "max_volume": float(peak.group(1))}


def normalize_loudness(
    input_path: Path, output_path: Path,
    target_mean_db: float = TARGET_MEAN_DB, peak_ceiling_db: float = PEAK_CEILING_DB,
) -> None:
    """Measure a clip's mean and peak volume, then apply the linear gain
    that brings mean_volume to target_mean_db -- capped so max_volume never
    crosses peak_ceiling_db, so a clip with an already-hot peak gets a
    smaller (not zero, not erratic) boost instead of clipping or falling
    back to an opaque dynamic-processing mode.
    """
    stats = _measure_volume(input_path)
    gain = target_mean_db - stats["mean_volume"]
    max_gain = peak_ceiling_db - stats["max_volume"]
    gain = min(gain, max_gain)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(input_path), "-af", f"volume={gain}dB", str(output_path)],
        check=True, capture_output=True,
    )


def normalize_batch(input_paths: list, output_dir: Path) -> list:
    """normalize_loudness() over a list of clips, writing each to output_dir
    under its own filename. Returns the list of output paths in the same
    order -- callers doing a later concat should use these, not the originals.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for input_path in input_paths:
        input_path = Path(input_path)
        output_path = output_dir / input_path.name
        # Skip a clip already normalized from this exact source. Each one
        # costs two ffmpeg calls (measure, then apply), so re-assembling a
        # 190-clip chapter to change its PACING would otherwise re-run ~380
        # subprocesses to reproduce files that already exist byte-for-byte.
        # Keyed on mtime rather than existence, so a regenerated clip is
        # still re-normalized.
        if output_path.is_file() and output_path.stat().st_mtime >= input_path.stat().st_mtime:
            outputs.append(output_path)
            continue
        normalize_loudness(input_path, output_path)
        outputs.append(output_path)
    return outputs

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

That finding was re-tested on a second book (2026-08-26) and still holds:
34% of its clips are under 3 seconds, and loudnorm put 23% of those more
than 1 LU off target with every single one reporting LRA=0.00 -- the exact
failure described above.

What DID have to change is the peak handling. Capping the gain so the peak
never moves means a clip with one hot transient is held down across its
whole duration: measured on a finished book, 75% of clips were capped and
landed a median 2.0 dB (worst 6.3 dB) below target, leaving an 8.6 dB spread
in perceived loudness that was audible as some lines being much louder than
others. The gain now goes to whatever the target needs and a true-peak
LIMITER holds the ceiling instead. alimiter works in the sample domain with
no gating and no duration dependence, so it does not reintroduce the problem
loudnorm was rejected for -- measured after the change, the spread is 2.2 dB
(under 3s) and 1.1 dB (3s and over), with true peak at -2.7 dBFS.
"""
import re
import subprocess
from pathlib import Path

TARGET_MEAN_DB = -20.0  # ACX's RMS guidance is -23 to -18; -20 sits in the middle
PEAK_CEILING_DB = -3.0  # ACX's hard peak ceiling -- gain is capped so max_volume never exceeds this

# Bumped whenever normalization changes in a way that makes existing output
# stale. v2: gain no longer capped by the peak; a true-peak limiter instead.
METHOD_VERSION = "v2-limiter"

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
    """Bring a clip's mean_volume to target_mean_db, with a true-peak limiter
    holding peak_ceiling_db.

    The gain is NOT capped to protect the peak -- see the module header. A
    cap makes one loud transient decide the level of the whole clip, which is
    what left a finished book audibly uneven. The limiter shapes only the
    samples that would exceed the ceiling.
    """
    stats = _measure_volume(input_path)
    gain = target_mean_db - stats["mean_volume"]
    limit = 10 ** (peak_ceiling_db / 20.0)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(input_path), "-af",
         # level=disabled: alimiter otherwise applies its own auto-levelling
         # on top, which would undo the gain just calculated.
         f"volume={gain}dB,alimiter=limit={limit:.6f}:level=disabled",
         # loudnorm-style filters resample internally; pin the rate so a
         # normalized clip still concatenates with the rest.
         "-ar", str(_sample_rate(input_path)), str(output_path)],
        check=True, capture_output=True,
    )


def _sample_rate(path: Path) -> int:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=sample_rate", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True,
    )
    try:
        return int(result.stdout.strip())
    except ValueError:
        return 24000


def normalize_batch(input_paths: list, output_dir: Path) -> list:
    """normalize_loudness() over a list of clips, writing each to output_dir
    under its own filename. Returns the list of output paths in the same
    order -- callers doing a later concat should use these, not the originals.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    # Whether what is already in here was made by the CURRENT method. The
    # mtime check below only notices a re-rendered source, not new code, so
    # without this a change to normalization would silently apply to new
    # books only and leave every finished one uneven.
    stamp = _stamp_path(output_dir)
    current_method = stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == METHOD_VERSION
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
        if current_method and output_path.is_file() and \
                output_path.stat().st_mtime >= input_path.stat().st_mtime:
            outputs.append(output_path)
            continue
        normalize_loudness(input_path, output_path)
        outputs.append(output_path)
    stamp.write_text(METHOD_VERSION, encoding="utf-8")
    return outputs


def _stamp_path(output_dir: Path) -> Path:
    return Path(output_dir) / ".method"

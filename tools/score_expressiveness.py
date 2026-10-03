"""Score how much emotional expression survived a voice conversion.

The problem this measures (seed_VC.md section 9.5, quantified further on
2026-08-14): conversion regresses prosody toward the target, so the three
emotions in the experiment pack arrive at the character almost on top of
each other. Measured on the shipped config, identity-normalized:

    source performances   furious +8.38 / tense -7.01 / despairing -5.58 st
    after conversion      furious -0.56 / tense +0.31 / despairing -0.48 st
    separation            15.39 st  ->  0.87 st   (6% retained, order inverted)

The headline number here is SEPARATION: how many semitones apart the three
emotions sit. It needs no anchor clip and no listening, so any candidate
config -- a different similarity_cfg_rate, a more expressive neutral anchor,
a different VC model entirely -- can be scored in seconds.

It is a necessary-not-sufficient test. High separation does not prove a clip
sounds good, and it says nothing about timbre; it proves only that the
emotions did not collapse into each other. Identity is reported alongside
(distance from the target's own pitch) precisely because the trivial way to
win on separation is to stop converting at all.

NOISE FLOOR -- measured, and large. Two conversions at *identical* settings
scored 0.28 and 1.59 semitones on this three-emotion set: seed-vc's diffusion
sampling alone moves the number by ~1.3 st. **Differences smaller than that
are unreadable on three clips**, which invalidated an earlier ranking of six
configs whose whole spread was 0.39-1.15 st. Only a result several times the
current ~1 st is evidence of anything; to resolve smaller effects, score more
emotions (the full fifteen gave a stable 15.39 st source vs 1.02 st converted)
or average repeated runs.

    python tools/score_expressiveness.py <folder-of-converted-clips>
    python tools/score_expressiveness.py <folder> --target path/to/neutral.wav

Filenames need only CONTAIN the emotion name (furious/tense/despairing),
so whatever the HF space names its downloads will usually just work.
"""
import argparse
import sys
from pathlib import Path

import numpy as np
import parselmouth

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import vault  # noqa: E402

PACK = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "expressiveness_pack"
EMOTIONS = ("furious", "tense", "despairing")

# Baselines measured on the shipped pipeline, for comparison.
BASELINE = {
    "source performances": {"furious": 8.38, "tense": -7.01, "despairing": -5.58},
    "current (seed-vc v2, sim_cfg 0.7)": {"furious": -0.56, "tense": 0.31, "despairing": -0.48},
}


def f0_stats(path: Path):
    snd = parselmouth.Sound(str(path))
    f0 = snd.to_pitch().selected_array["frequency"]
    f0 = f0[f0 > 0]
    if f0.size < 20:
        return None
    inten = snd.to_intensity().values.T.flatten()
    return {
        "f0_mean": float(np.mean(f0)),
        "f0_std": float(np.std(f0)),
        "dyn_range": float(np.percentile(inten, 95) - np.percentile(inten, 5)),
        "seconds": float(snd.get_total_duration()),
    }


def find(folder: Path, emotion: str):
    hits = [p for p in folder.rglob("*.wav") if emotion in p.stem.lower()]
    return sorted(hits)[0] if hits else None


def score(folder: Path, target: Path = None, label: str = None):
    found = {e: find(folder, e) for e in EMOTIONS}
    missing = [e for e, p in found.items() if p is None]
    if missing:
        print(f"  !! no clip found for: {', '.join(missing)}")
    stats = {e: f0_stats(p) for e, p in found.items() if p}
    stats = {e: s for e, s in stats.items() if s}
    if len(stats) < 2:
        print("  !! need at least two emotions to measure separation")
        return None

    # Semitone offset from the mean of these clips -- anchor-free, so it does
    # not depend on having a neutral rendered in the same run.
    mean_f0 = float(np.mean([s["f0_mean"] for s in stats.values()]))
    offsets = {e: 12 * np.log2(s["f0_mean"] / mean_f0) for e, s in stats.items()}
    separation = max(offsets.values()) - min(offsets.values())

    print(f"\n=== {label or folder.name} ===")
    print(f"  {'emotion':<13}{'F0 mean':>9}{'st vs set mean':>16}{'F0 std':>9}{'dyn range':>11}{'len':>7}")
    for e in EMOTIONS:
        if e not in stats:
            continue
        s = stats[e]
        print(f"  {e:<13}{s['f0_mean']:>9.1f}{offsets[e]:>+16.2f}{s['f0_std']:>9.1f}"
              f"{s['dyn_range']:>11.1f}{s['seconds']:>7.1f}s")
    print(f"  SEPARATION: {separation:.2f} semitones")

    src = BASELINE["source performances"]
    src_sep = max(src.values()) - min(src.values())
    print(f"    vs source performances : {src_sep:.2f} st  ({100*separation/src_sep:.0f}% retained)")
    cur = BASELINE["current (seed-vc v2, sim_cfg 0.7)"]
    cur_sep = max(cur.values()) - min(cur.values())
    print(f"    vs current pipeline    : {cur_sep:.2f} st  ({separation/cur_sep:.1f}x)")

    # Ordering matters as much as spread: the current pipeline's residual is
    # anti-correlated with the source, i.e. noise rather than a faint signal.
    common = [e for e in EMOTIONS if e in offsets]
    if len(common) >= 3:
        r = np.corrcoef([src[e] for e in common], [offsets[e] for e in common])[0, 1]
        print(f"    ordering vs source     : r = {r:+.2f}"
              f"   ({'preserved' if r > 0.5 else 'lost' if r > -0.5 else 'INVERTED'})")

    if target and target.is_file():
        t = f0_stats(target)
        if t:
            drift = 12 * np.log2(mean_f0 / t["f0_mean"])
            print(f"    identity check         : {drift:+.2f} st from the target's own pitch"
                  f"   ({'in range' if abs(drift) < 2 else 'DRIFTED -- may not sound like the character'})")
    return separation


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folders", nargs="*", type=Path,
                    help="folder(s) of converted clips; default compares the pack's own source vs current")
    ap.add_argument("--target", type=Path,
                    default=PACK / "target_identity" / "TARGET_Jack_Sanguis_neutral.wav")
    args = ap.parse_args()

    folders = args.folders or [PACK / "source_performances", PACK / "current_converted"]
    for f in folders:
        if not f.is_dir():
            print(f"!! not a folder: {f}", file=sys.stderr)
            continue
        score(f, args.target)
    print()


if __name__ == "__main__":
    main()

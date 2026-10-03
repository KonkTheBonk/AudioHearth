"""Sweep seed-vc conversion parameters and score how much emotion survives.

Motivated by a hosted-space session that found two things the local defaults
contradict: **more diffusion steps made output worse** (words mangling at
100, which is exactly what `V2_DEFAULTS` ships), and **Auto F0 adjust
flattened the performance** -- the latter being the collapse measured in
tools/score_expressiveness.py, confirmed from the other direction.

`diffusion_steps=100` was chosen as "v2's measured working value" (seed_VC.md
section 9) alongside the note that more steps costs expression for no
identity gain. It was never tested from below, and the upstream UI's own
default is 10.

Converts the three highest-drift emotions from the experiment pack under
each config and scores them, so a config can be ranked without listening --
then writes the clips out anyway, because the score is necessary and not
sufficient.

    python tools/vc_param_sweep.py                 # the default grid
    python tools/vc_param_sweep.py --steps 10 25   # narrow it
"""
import argparse
import itertools
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed_vc  # noqa: E402
import vault  # noqa: E402
from score_expressiveness import f0_stats, EMOTIONS, BASELINE  # noqa: E402

BOOK = "Brightblade-Jez Cajiao"
# Server-side paths: inputs resolve under /voices, outputs under /output.
SOURCE_DIR = f"{BOOK}/emotion_references/Generic Male"
TARGET = f"{BOOK}/main_characters/Jack Sanguis/neutral.wav"
OUT_HOST = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "vc_sweep"
OUT_SERVER = "vc_sweep"


def score(paths: dict):
    stats = {e: f0_stats(p) for e, p in paths.items() if p and Path(p).is_file()}
    stats = {e: s for e, s in stats.items() if s}
    if len(stats) < 2:
        return None
    mean = float(np.mean([s["f0_mean"] for s in stats.values()]))
    off = {e: 12 * np.log2(s["f0_mean"] / mean) for e, s in stats.items()}
    sep = max(off.values()) - min(off.values())
    src = BASELINE["source performances"]
    common = [e for e in EMOTIONS if e in off]
    r = (float(np.corrcoef([src[e] for e in common], [off[e] for e in common])[0, 1])
         if len(common) >= 3 else float("nan"))
    return {"separation": sep, "ordering_r": r, "offsets": off, "mean_f0": mean,
            "f0_std": {e: s["f0_std"] for e, s in stats.items()}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--steps", type=int, nargs="*", default=[10, 25, 50, 100])
    ap.add_argument("--similarity", type=float, nargs="*", default=[0.7])
    ap.add_argument("--extra-similarity", type=float, nargs="*", default=[0.3, 0.5],
                    help="also swept, at the best-scoring step count")
    args = ap.parse_args()

    target_f0 = f0_stats(vault.env_path("AUDIOBOOK_TTS_VOICES", "/mnt/SteamSSD/ai-tts/voices") / TARGET)
    OUT_HOST.mkdir(parents=True, exist_ok=True)
    sources = [f"{SOURCE_DIR}/{e}.wav" for e in EMOTIONS]
    results = []

    def run(steps, sim):
        tag = f"steps{steps:03d}_sim{int(round(sim * 100)):03d}"  # no dots: the server inserts its index before the last one
        try:
            seed_vc.convert_batch(sources, TARGET, f"{OUT_SERVER}/{tag}",
                                  diffusion_steps=steps, similarity_cfg_rate=sim)
        except Exception as e:
            print(f"  {tag}: FAILED -- {e}")
            return
        produced = sorted(OUT_HOST.glob(f"{tag}*.wav"))
        paths = {e: str(p) for e, p in zip(EMOTIONS, produced)}
        for e, p in paths.items():                       # rename so the scorer finds them
            new = OUT_HOST / f"{tag}__{e}.wav"
            Path(p).rename(new)
            paths[e] = str(new)
        s = score(paths)
        if not s:
            print(f"  {tag}: could not score")
            return
        drift = 12 * np.log2(s["mean_f0"] / target_f0["f0_mean"]) if target_f0 else float("nan")
        s.update({"steps": steps, "similarity_cfg_rate": sim, "tag": tag, "identity_drift_st": drift})
        results.append(s)
        print(f"  {tag}:  separation {s['separation']:5.2f} st   ordering r {s['ordering_r']:+.2f}   "
              f"identity {drift:+.2f} st")

    print(f"baseline: current pipeline separation 0.99 st, ordering r -0.84\n")
    print("diffusion-steps sweep (similarity_cfg_rate held):")
    for steps, sim in itertools.product(args.steps, args.similarity):
        run(steps, sim)

    if results and args.extra_similarity:
        best = max(results, key=lambda r: r["separation"])
        print(f"\nsimilarity sweep at steps={best['steps']} (best separation so far):")
        for sim in args.extra_similarity:
            run(best["steps"], sim)

    json.dump(results, (OUT_HOST / "results.json").open("w"), indent=2)
    print("\n--- ranked by separation (identity drift under ~2 st is the constraint) ---")
    for r in sorted(results, key=lambda r: -r["separation"]):
        ok = "ok" if abs(r["identity_drift_st"]) < 2 else "DRIFTED"
        print(f"  {r['tag']:<22} sep {r['separation']:5.2f} st   r {r['ordering_r']:+.2f}   "
              f"identity {r['identity_drift_st']:+5.2f} st [{ok}]")
    print(f"\n-> {OUT_HOST}")


if __name__ == "__main__":
    main()

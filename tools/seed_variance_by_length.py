"""Does text length decide how much the seed controls the rendition?

Motivating observation, from the round-4 blind A/B: the transform/seed ratio
across 14 short lines had a median of 0.29 -- the random seed moved the
delivery roughly three times as much as any text transform did. Every A/B in
roadmap #4 was therefore trying to read a signal a third the size of its own
noise, which is exactly why nothing replicated across seeds.

The hypothesis this tests, in the user's words: "the longer the text the more
influence structure and reference emotions have on the rendition; for short
clips it's just random luck."

Method: hold voice, emotion and text constant; vary ONLY the seed; sweep text
length. Report the coefficient of variation of duration per line. If CV falls
with length, short lines really are seed-dominated and no per-line text rule
can ever be reliable for them -- which would mean the fix is seed selection,
not text rewriting.

Duration is a proxy for prosodic variability, not a measure of quality. It
cannot tell you whether a reading is good. It can tell you how much freedom
the model is taking, which is the question here.

    python tools/seed_variance_by_length.py [--seeds 8]
"""
import argparse
import json
import os
import statistics as st
import sys
import wave
import contextlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import narration  # noqa: E402
import tts  # noqa: E402

from vault import default_vault

VAULT = default_vault()
BOOK = "Brightblade-Jez Cajiao"
OUT_HOST = Path(os.environ.get("SV_OUT_HOST", "/mnt/SteamSSD/ai-tts/output/seed_variance"))
OUT_SERVER = os.environ.get("SV_OUT_SERVER", "seed_variance")
PICKS = Path("/tmp/claude-1000/-mnt-SteamSSD-ai-audiobook/"
             "807d61f1-3be3-4975-8d97-143655cba701/scratchpad/length_sweep.json")


def duration(p):
    try:
        with contextlib.closing(wave.open(str(p), "rb")) as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=8)
    args = ap.parse_args()

    picks = json.loads(PICKS.read_text())
    characters = json.loads((VAULT / BOOK / "characters.json").read_text(encoding="utf-8"))
    registered = {v["name"] for v in tts.list_voices()}
    OUT_HOST.mkdir(parents=True, exist_ok=True)

    results = []
    for chars, _dur, _cap, label, index, text in picks:
        lines = narration._read_script(VAULT, BOOK, label)
        units = {u["index"]: u for u in
                 narration.resolve_chapter_units(BOOK, label, lines, characters, registered)["units"]}
        u = units.get(index)
        if u is None:
            print(f"!! {label} #{index} unresolved, skipped")
            continue
        base = u["seed"]
        durations = []
        for s in range(args.seeds):
            stem = f"len{chars:04d}_seed{base + s}"
            params = {"seed": base + s, "max_new_tokens": narration._token_cap(text)}
            if u.get("temperature") is not None:
                params["temperature"] = u["temperature"]
            try:
                tts.synthesize(text, u["voice_name"], output_path=f"{OUT_SERVER}/{stem}", **params)
            except Exception as e:
                print(f"  FAILED {stem}: {e}")
                continue
            d = duration(OUT_HOST / f"{stem}.wav")
            if d:
                durations.append(d)
        if len(durations) < 3:
            continue
        mean, sd = st.mean(durations), st.pstdev(durations)
        results.append({"chars": chars, "voice": u["voice_name"], "text": text,
                        "mean": mean, "sd": sd, "cv": sd / mean,
                        "spread": max(durations) - min(durations), "durations": durations})
        print(f"  {chars:4d}ch  mean {mean:6.2f}s  sd {sd:5.3f}  CV {sd/mean:6.3f}  "
              f"spread {max(durations)-min(durations):5.2f}s  {u['voice_name'].split('/')[-2:]}")

    json.dump(results, (OUT_HOST / "results.json").open("w"), indent=2, ensure_ascii=False)
    print("\n--- seed-driven variability vs text length ---")
    print(f"{'chars':>6} {'CV':>8} {'spread as % of mean':>22}")
    for r in sorted(results, key=lambda r: r["chars"]):
        print(f"{r['chars']:6d} {r['cv']:8.3f} {100*r['spread']/r['mean']:21.1f}%")
    if len(results) >= 4:
        short = [r["cv"] for r in results if r["chars"] <= 60]
        long_ = [r["cv"] for r in results if r["chars"] >= 120]
        if short and long_:
            print(f"\nmedian CV, <=60 chars: {st.median(short):.3f}")
            print(f"median CV, >=120 chars: {st.median(long_):.3f}")
            print("A falling CV supports 'short lines are seed-dominated'.")
    print(f"\n-> {OUT_HOST}")


if __name__ == "__main__":
    main()

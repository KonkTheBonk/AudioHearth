"""Repackage a blind A/B run into a few short forced-choice files.

The first blind round produced 156 individual clips, which is statistically
sound and useless in practice -- nobody keeps their judgement sharp past the
tenth file, and a listening test the listener cannot finish measures nothing.

This regenerates nothing. It stitches clips that already exist into ONE file
per line: every variant at a SINGLE seed, in shuffled order, separated by a
short silence. That inversion is what makes it cheap to judge:

  within a file   only the text transform differs (seed is held constant),
                  so a preference is a preference about the transform
  across files    both the line and the seed differ, so a transform that
                  wins in every file won on merit rather than on one lucky
                  draw -- which is the confound the blind round exists for

Listen to a file, say "the second one", move on. Nine files, ~90 seconds.

    python tools/short_line_compare.py [--per-defect 3] [--seed-slot 0]
"""
import argparse
import json
import random
import subprocess
import sys
import wave
import contextlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import vault  # noqa: E402

SRC = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "short_line_ab2"
OUT = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "short_line_compare"
GAP_SECONDS = 0.7


def duration(p):
    with contextlib.closing(wave.open(str(p), "rb")) as w:
        return w.getnframes() / float(w.getframerate())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-defect", type=int, default=3, help="lines per defect (fewer = shorter session)")
    ap.add_argument("--seed-slot", type=int, default=0,
                    help="which seed to hold constant within a file (0 = the character's own)")
    args = ap.parse_args()

    key = json.loads((SRC / "key.json").read_text(encoding="utf-8"))
    if OUT.exists():
        for f in OUT.iterdir():
            f.unlink()
    OUT.mkdir(parents=True, exist_ok=True)

    silence = OUT / "_gap.wav"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
                    f"anullsrc=r=24000:cl=mono:d={GAP_SECONDS}", "-sample_fmt", "s16", str(silence)],
                   capture_output=True, check=True)

    by_defect = {}
    for folder in sorted(key):
        defect = folder.split("_", 2)[2]
        by_defect.setdefault(defect, []).append(folder)

    answer_key, sheet = {}, ["# Short-line comparison -- forced choice", "",
                             "One file per line. Inside each file you hear the SAME line several times,",
                             "same voice and same seed, differing only in the text transform, separated",
                             f"by {GAP_SECONDS}s of silence. Note which position you prefer (\"2nd\"), and why.",
                             "", "`answers.json` maps positions back to transforms -- open it afterwards.", ""]

    made = 0
    for defect, folders in by_defect.items():
        sheet.append(f"## {defect}")
        sheet.append("")
        for folder in folders[:args.per_defect]:
            entries = key[folder]
            seeds = sorted({v["seed"] for v in entries.values()})
            if args.seed_slot >= len(seeds):
                continue
            seed = seeds[args.seed_slot]
            picks = [(f, v) for f, v in entries.items() if v["seed"] == seed]
            if len(picks) < 2:
                continue
            random.shuffle(picks)

            made += 1
            name = f"cmp_{made:02d}_{defect}.wav"
            listfile = OUT / "_list.txt"
            parts = []
            for i, (fname, _) in enumerate(picks):
                parts.append(SRC / folder / fname)
                if i != len(picks) - 1:
                    parts.append(silence)
            listfile.write_text("".join(f"file '{p}'\n" for p in parts))
            subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
                            "-c", "copy", str(OUT / name)], capture_output=True, check=True)

            total = duration(OUT / name)
            original = next(iter(entries.values()))["text"]
            sheet.append(f"- **{name}** ({total:.0f}s, {len(picks)} versions) -- `{original}`")
            answer_key[name] = {
                "line": folder, "seed": seed,
                "positions": {str(i + 1): {"variant": v["variant"], "text": v["text"]}
                              for i, (f, v) in enumerate(picks)},
            }
        sheet.append("")

    (OUT / "_list.txt").unlink(missing_ok=True)
    silence.unlink(missing_ok=True)
    json.dump(answer_key, (OUT / "answers.json").open("w"), indent=2, ensure_ascii=False)
    (OUT / "README.md").write_text("\n".join(sheet), encoding="utf-8")

    total = sum(duration(p) for p in OUT.glob("cmp_*.wav"))
    print(f"{made} comparison files, {total:.0f}s of audio total")
    print(f"-> {OUT}")


if __name__ == "__main__":
    main()

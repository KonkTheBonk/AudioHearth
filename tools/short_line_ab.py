"""A/B harness for short-line delivery defects (PROJECT_PLAN roadmap #4).

Every test line here is a REAL line from the book that a human listening pass
marked as defective, together with the voice and seed it was actually
rendered with -- not synthetic phrases. The defects, from two rounds of
listening over 140 clips:

  under_pause   a comma or semicolon after a leading interjection is in the
                text and the model ignores it ("No, land there." delivered
                as one breath). The most common defect by far.
  flat_question a question mark is present and gets no rising inflection.
  repeat_char   "NOOOOOOOO!!!!" is collapsed to a single "o".

Note what is NOT being tested: adding punctuation that isn't there. Checking
the source text showed the marks are almost always already present -- the
model under-renders them -- so the variants below EXAGGERATE or RESTRUCTURE
existing punctuation instead.

Each variant is generated on N seeds because a single draw proves nothing
about a sampling model; the character's own seed is always one of them, so
one column is directly comparable to the shipped audio.

Writes clips plus a README table to ai-tts/output/short_line_ab/. Judgement
is by ear -- duration is reported because it is cheap and occasionally
diagnostic (a variant that doubles the duration is a repeat, not a pause),
but it cannot tell you whether a question sounds like a question.

    python tools/short_line_ab.py [--seeds 2] [--dry-run]
"""
import argparse
import os
import json
import re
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
OUT_HOST = Path(os.environ.get("AB_OUT_HOST", "/mnt/SteamSSD/ai-tts/output/short_line_ab"))
OUT_SERVER = os.environ.get("AB_OUT_SERVER", "short_line_ab")  # relative to the server's /output

# (chapter label, unit index, defect) -- resolved to text/voice/seed at runtime
# so a line always matches what the pipeline would actually send.
CASES = [
    ("B1 25.02-26.01", 27,  "under_pause"),    # 'No, land there.'
    ("B1 6.02-7.01",  385,  "under_pause"),    # 'Feck, that was lucky!'
    ("B1 6.02-7.01",  277,  "under_pause"),    # 'I agree; now slap me!'
    ("B1 3.03-4.01",   28,  "under_pause"),    # 'Aye, Tommy had them too. Why?'
    ("B1 1.02-2.01",  345,  "under_pause"),    # 'Huh, fair point.'
    ("B2 1-3",        151,  "flat_question"),  # 'Really? Well now, there's a rare gift.'
    ("B1 19.02-20.01", 332, "flat_exclaim"),   # 'JAX! Incoming!'
    ("B1 21.02-22.01", 254, "repeat_char"),    # 'NOOOOOOOO!!!!'
]


def variants(text: str, defect: str) -> dict:
    """Transforms to try, keyed by a short name. 'raw' is always included and
    is the baseline -- it is what currently ships."""
    out = {"raw": text}

    if defect == "under_pause":
        # The break the model skips is after the first clause. Three ways of
        # asking for it more loudly, weakest first.
        out["ellipsis"] = re.sub(r"^([^,;]{1,12})[,;]\s*", r"\1… ", text, count=1)
        out["emdash"] = re.sub(r"^([^,;]{1,12})[,;]\s*", r"\1 — ", text, count=1)
        # A hard sentence break is the strongest signal available, at the cost
        # of changing the punctuation the reader would see. Capitalized after
        # the new full stop -- "No. land there." is not a sentence, and a
        # model trained on prose has no reason to read it as one.
        out["hardstop"] = re.sub(r"^([^,;]{1,12})[,;]\s*(.)",
                                 lambda m: f"{m.group(1)}. {m.group(2).upper()}", text, count=1)

    elif defect == "flat_exclaim":
        # No question mark to lean on -- the ask is a longer final syllable.
        out["triple_excl"] = re.sub(r"!(?=\s*$)", "!!!", text)
        out["stretch_last"] = re.sub(r"([A-Za-z])([A-Za-z])(!*\s*)$", r"\1\2\2\2\3", text)
        out["ellipsis_before"] = re.sub(r"\s+(\S+)$", r"… \1", text)

    elif defect == "flat_question":
        out["double_q"] = text.replace("?", "??")
        out["q_ellipsis"] = text.replace("?", "…?")
        out["excl_q"] = text.replace("?", "?!")

    elif defect == "repeat_char":
        # The model collapses a long run of one letter. Try shorter runs and
        # explicit separation.
        out["short_run"] = re.sub(r"([A-Za-z])\1{3,}", r"\1\1\1", text)
        out["spaced"] = re.sub(r"([A-Za-z])\1{3,}",
                               lambda m: m.group(0)[0] + "-".join(m.group(0)[1:]), text)
        out["single_excl"] = re.sub(r"!{2,}", "!", text)

    return {k: v for k, v in out.items() if v and (k == "raw" or v != text)}


def duration(path: Path):
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return None


def safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s)[:34].strip("_") or "x"


# Round 2 of listening retired some variants and promoted others; a
# confirmation round should spend its clips on the survivors rather than
# re-testing what was already ruled out. See PROJECT_PLAN roadmap #4.
CONFIRM_VARIANTS = {
    "under_pause": ("raw", "ellipsis", "hardstop"),      # emdash only ever tied
    "flat_exclaim": ("raw", "ellipsis_before", "triple_excl"),
    "flat_question": ("raw", "q_ellipsis"),
    # repeat_char is deliberately absent: no variant beat the original by ear,
    # and "spaced" -- the biggest duration gain in round 1 -- was the worst of
    # the batch ("no o o o"). Parked as a model limitation.
}

AUTO_PATTERNS = {
    "under_pause": re.compile(r"^[A-Za-z']{2,12}[,;]\s+\S"),
    "flat_exclaim": re.compile(r"!\s*$"),
    "flat_question": re.compile(r"\?\s*$"),
}


def auto_select(rows, per_defect, exclude):
    """Pick fresh real lines per defect, so a rule is not validated on the
    same handful of lines that suggested it."""
    picked = {}
    for defect, pat in AUTO_PATTERNS.items():
        sel = [r for r in rows
               if 8 <= r[0] <= 45 and pat.search(r[5]) and (r[3], r[4]) not in exclude]
        if defect == "flat_exclaim":
            sel = [r for r in sel if "?" not in r[5]]
        if defect == "flat_question":
            sel = [r for r in sel if not AUTO_PATTERNS["under_pause"].search(r[5])]
        # spread across chapters so one chapter's voice/emotion doesn't dominate
        seen_ch, out = set(), []
        for r in sel:
            if r[3] in seen_ch and len(seen_ch) < per_defect:
                continue
            seen_ch.add(r[3])
            out.append(r)
            if len(out) == per_defect:
                break
        picked[defect] = out
    return picked


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=2, help="seeds per variant (character's own, then +1, ...)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, generate nothing")
    ap.add_argument("--auto", type=int, metavar="N",
                    help="confirmation round: N fresh lines per defect, surviving variants only")
    ap.add_argument("--blind", action="store_true",
                    help="name files a/b/c per line and write key.json separately, so the "
                         "filename can't bias the listening")
    args = ap.parse_args()

    characters = json.loads((VAULT / BOOK / "characters.json").read_text(encoding="utf-8"))
    registered = {v["name"] for v in tts.list_voices()}

    cases = CASES
    keep = None
    if args.auto:
        joined = Path("/tmp/claude-1000/-mnt-SteamSSD-ai-audiobook/"
                      "807d61f1-3be3-4975-8d97-143655cba701/scratchpad/clip_join.json")
        rows = json.loads(joined.read_text())
        picked = auto_select(rows, args.auto, exclude={(c[0], c[1]) for c in CASES})
        cases = [(r[3], r[4], defect) for defect, rs in picked.items() for r in rs]
        keep = CONFIRM_VARIANTS

    plan = []
    for label, index, defect in cases:
        lines = narration._read_script(VAULT, BOOK, label)
        units = {u["index"]: u for u in
                 narration.resolve_chapter_units(BOOK, label, lines, characters, registered)["units"]}
        u = units.get(index)
        if u is None:
            print(f"!! {label} #{index} did not resolve -- skipped")
            continue
        vs = variants(u["text"], defect)
        if keep is not None:
            vs = {k: v for k, v in vs.items() if k in keep.get(defect, ())}
        for vname, vtext in vs.items():
            for s in range(args.seeds):
                plan.append({
                    "defect": defect, "label": label, "index": index,
                    "variant": vname, "text": vtext, "original": u["text"],
                    "voice": u["voice_name"], "seed": u["seed"] + s,
                    "temperature": u.get("temperature"),
                })

    print(f"{len(plan)} clips: {len(cases)} lines x variants x {args.seeds} seeds")
    if args.dry_run:
        for p in plan:
            if p["seed"] == plan[0]["seed"] or True:
                pass
        seen = set()
        for p in plan:
            k = (p["label"], p["index"], p["variant"])
            if k in seen:
                continue
            seen.add(k)
            print(f"  [{p['defect']:<13}] {p['variant']:<12} {p['text']!r}")
        return

    OUT_HOST.mkdir(parents=True, exist_ok=True)

    # Blind mode: one folder per line, clips named a/b/c... in shuffled order.
    # Round 2's notes kept saying "might just be luck" -- a filename that
    # announces the transform makes that impossible to rule out, since you
    # cannot un-know which one you are supposed to prefer.
    blind_names = {}
    if args.blind:
        import random
        by_line = {}
        for p in plan:
            by_line.setdefault((p["defect"], p["label"], p["index"]), []).append(p)
        for li, (key, items) in enumerate(sorted(by_line.items()), 1):
            random.shuffle(items)
            for slot, p in enumerate(items):
                blind_names[id(p)] = (f"line_{li:02d}_{key[0]}", f"{chr(97 + slot)}.wav")

    rows = []
    for n, p in enumerate(plan, 1):
        if args.blind:
            folder, fname = blind_names[id(p)]
            (OUT_HOST / folder).mkdir(parents=True, exist_ok=True)
            stem = f"{folder}/{fname[:-4]}"
        else:
            stem = f"{p['defect']}__{safe(p['original'])}__{p['variant']}__seed{p['seed']}"
        params = {"seed": p["seed"], "max_new_tokens": narration._token_cap(p["text"])}
        if p["temperature"] is not None:
            params["temperature"] = p["temperature"]
        try:
            tts.synthesize(p["text"], p["voice"], output_path=f"{OUT_SERVER}/{stem}", **params)
        except Exception as e:
            print(f"  [{n}/{len(plan)}] FAILED {stem}: {e}")
            rows.append({**p, "file": stem, "seconds": None})
            continue
        d = duration(OUT_HOST / f"{stem}.wav") or duration(OUT_HOST / f"{stem}_000.wav")
        print(f"  [{n}/{len(plan)}] {stem}  {d if d is None else round(d, 2)}s")
        rows.append({**p, "file": stem, "seconds": d})

    if args.blind:
        # The listening sheet names the line but never the transform; the key
        # is written beside it and is only useful after the notes exist.
        md = ["# Blind short-line A/B", "",
              "One folder per line. Inside, `a.wav`/`b.wav`/... are the same line with",
              "different text transforms and seeds, shuffled. Note which letters you",
              "prefer and why; `key.json` maps them back afterwards.", ""]
        for folder in sorted({blind_names[id(p)][0] for p in plan}):
            first = next(p for p in plan if blind_names[id(p)][0] == folder)
            n_clips = sum(1 for p in plan if blind_names[id(p)][0] == folder)
            md.append(f"- **{folder}/** ({n_clips} clips) -- `{first['original']}`")
        (OUT_HOST / "README.md").write_text("\n".join(md), encoding="utf-8")
        key = {}
        for p in plan:
            folder, fname = blind_names[id(p)]
            key.setdefault(folder, {})[fname] = {"variant": p["variant"], "seed": p["seed"], "text": p["text"]}
        json.dump(key, (OUT_HOST / "key.json").open("w"), indent=2, ensure_ascii=False)
    else:
        md = ["# Short-line A/B", "",
              "`raw` is what currently ships. Same voice and seed as the real render,",
              "so the raw column is directly comparable to the book audio.", ""]
        for defect in dict.fromkeys(r["defect"] for r in rows):
            md += [f"## {defect}", "", "| original | variant | text sent | seed | seconds |", "|---|---|---|---|---|"]
            for r in [r for r in rows if r["defect"] == defect]:
                secs = "FAILED" if r["seconds"] is None else f"{r['seconds']:.2f}"
                md.append(f"| `{r['original']}` | {r['variant']} | `{r['text']}` | {r['seed']} | {secs} |")
            md.append("")
        (OUT_HOST / "README.md").write_text("\n".join(md), encoding="utf-8")
    json.dump(rows, (OUT_HOST / "results.json").open("w"), indent=2, ensure_ascii=False)
    print(f"\n-> {OUT_HOST}")


if __name__ == "__main__":
    main()

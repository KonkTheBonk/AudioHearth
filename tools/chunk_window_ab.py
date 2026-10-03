"""Re-narrate one chapter twice, differing only in the chunk-length minimum.

Test A (min_chars=0)  -- current behaviour: consecutive sentences merge only
                         when speaker AND emotion both match.
Test B (min_chars=50) -- a stub may also absorb across an EMOTION change
                         (never a speaker change) while it is still under
                         50 characters. See text_chunking.chunk_script_lines.

Both runs regenerate from scratch with the same code, so the comparison is
not confounded by the original render having been produced by an older
build. Everything else -- voices, seeds, temperature, mastering -- is
identical; only where one synthesis call ends and the next begins moves.

Deletes the chapter's raw clips and manifest before each run so nothing is
reused. Back up first (tools does not do it for you) and confirm no job is
running for this book in the web UI, since the per-book lock is in-process
and cannot see this script.

    python tools/chunk_window_ab.py --label "B1 24.02"
"""
import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from vault import default_vault
import vault

VAULT = default_vault()
BOOK = "Brightblade-Jez Cajiao"
OUT_ROOT = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "narration" / BOOK
DEST = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "chunk_window_test"


def clear(label):
    """Remove everything derived, so a run cannot silently reuse a clip."""
    tree = OUT_ROOT / label
    if tree.exists():
        shutil.rmtree(tree)
    for p in (VAULT / BOOK / "narration" / f"Chapter {label}.manifest.json",
              VAULT / BOOK / "narration" / f"Chapter {label}.wav"):
        p.unlink(missing_ok=True)


def run(label, min_chars, tag):
    # The floor is resolved per call now (env -> loaded project -> 50), so
    # setting the env var is enough and the re-import is only to drop
    # text_chunking's own state between runs.
    os.environ["AUDIOBOOK_MIN_CHUNK_CHARS"] = str(min_chars)
    for mod in ("narration", "text_chunking"):
        sys.modules.pop(mod, None)
    import narration  # noqa: E402
    assert narration.min_chunk_chars() == min_chars, "env var did not take effect"

    characters = json.loads((VAULT / BOOK / "characters.json").read_text(encoding="utf-8"))
    clear(label)

    started = time.time()
    print(f"\n=== {tag}: min_chars={min_chars} ===", flush=True)
    result = narration.generate_chapter_narration(
        VAULT, BOOK, label, characters,
        progress_callback=lambda e: print("   " + str(e.get("message", e))[:130], flush=True),
    )
    elapsed = time.time() - started

    dest = DEST / tag
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    tree = OUT_ROOT / label
    if tree.exists():
        shutil.copytree(tree, dest / "output_tree")
    for p in (VAULT / BOOK / "narration" / f"Chapter {label}.manifest.json",
              VAULT / BOOK / "narration" / f"Chapter {label}.wav"):
        if p.is_file():
            shutil.copy2(p, dest / p.name)

    summary = {"tag": tag, "min_chars": min_chars, "label": label,
               "seconds": round(elapsed, 1), "result": result}
    (dest / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"   -> {dest}  ({elapsed/60:.1f} min)", flush=True)
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="B1 24.02")
    ap.add_argument("--only", choices=["A", "B"], help="run just one side")
    args = ap.parse_args()

    out = []
    if args.only in (None, "A"):
        out.append(run(args.label, 0, "A_same_speaker_same_emotion"))
    if args.only in (None, "B"):
        out.append(run(args.label, 50, "B_same_speaker_any_emotion"))

    print("\n--- summary ---")
    for s in out:
        r = s["result"] or {}
        print(f"  {s['tag']:<32} min_chars={s['min_chars']:<3} "
              f"chunks={r.get('total_units', '?')} done={r.get('done', '?')} "
              f"failed={len(r.get('failed', []) or [])} {s['seconds']/60:.1f} min")


if __name__ == "__main__":
    main()

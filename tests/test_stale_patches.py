"""An accepted rewrite that can no longer apply must be visible.

    .venv/bin/python tests/test_stale_patches.py

script_enhancement.flatten() refuses to apply a patch entry whose line no
longer hashes to what it was computed against. That refusal is correct --
patch entries are keyed by line INDEX, and applying by index alone after a
re-chunk would rewrite the wrong line.

The refusal was also silent. flatten's stale list was discarded at
narration._read_script, the one chokepoint every consumer reads through, so
the chapter fell back to its pristine text, rendered without error, and
reported done. The rewrite pass simply had no effect and nothing said so.

This is not hypothetical: inserting a single line into a script during the
chapter-marker work shifted every index after it and silently reverted 28 of
61 chapters, which is how the failure mode was found.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import narration  # noqa: E402
import qc  # noqa: E402
import script_enhancement as se  # noqa: E402

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"  {name}: expected {want!r}, got {got!r}")


LINES = [
    {"speaker": "NARRATOR", "text": "The room had gone cold.", "emotion": "neutral"},
    {"speaker": "OREN", "text": "Feck, that was lucky!", "emotion": "amused"},
    {"speaker": "NARRATOR", "text": "He turned away.", "emotion": "neutral"},
]


def _book(tmp: Path, lines):
    book = tmp / "Book"
    (book / "script").mkdir(parents=True, exist_ok=True)
    (book / "script" / "Chapter 1.json").write_text(json.dumps(lines), encoding="utf-8")
    return book


def _patch(before: str, after: str, index: int):
    return {"changes": {str(index): {"base_sha": se._text_sha(before), "before": before, "after": after}}}


def main() -> int:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        _book(tmp, LINES)
        patch = _patch("Feck, that was lucky!", "Darn, that was lucky!", 1)

        # 1. Applies cleanly while the line still matches.
        out, stale = se.flatten([dict(l) for l in LINES], patch)
        check("edit applied", out[1]["text"], "Darn, that was lucky!")
        check("nothing stale", stale, [])

        # 2. Insert a line ahead of it -- exactly what re-chunking does to
        #    positional indices -- and the entry can no longer apply.
        shifted = [{"speaker": "NARRATOR", "text": "A door closed somewhere.", "emotion": "neutral"}] + \
                  [dict(l) for l in LINES]
        out, stale = se.flatten(shifted, patch)
        check("edit refused after a shift", out[1]["text"], "The room had gone cold.")
        check("refusal reported by flatten", stale, [1])
        check("original text survives, not a wrong rewrite",
              [l["text"] for l in out], [l["text"] for l in shifted])

        # 3. The refusal reaches the status layer instead of vanishing.
        narration._STALE_PATCHES.clear()
        narration._STALE_PATCHES[("v", "Book", "1")] = [1]
        status = {"label": "1", "status": "done", "stale_patch": [1]}
        found = qc._check_stale_patch(status)
        check("qc reports it", bool(found), True)
        check("qc counts it", found["count"] if found else 0, 1)
        check("qc explains re-rendering will not help",
              "re-rendering will not fix it" in (found["detail"] if found else ""), True)

        # 4. A clean chapter reports nothing.
        check("clean chapter is silent", qc._check_stale_patch({"stale_patch": []}), None)
        check("missing field is silent", qc._check_stale_patch({}), None)

        # 5. The check is registered, so it runs in a real pass.
        ids = [c["id"] for c in qc.describe()]
        check("registered in the QC pass", "stale_patch" in ids, True)
        severity = next(c["severity"] for c in qc.describe() if c["id"] == "stale_patch")
        check("reported as a problem, not a note", severity, "warn")

    total = 12
    print(f"{total - len(failures)}/{total} passed")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

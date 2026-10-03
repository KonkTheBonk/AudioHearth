"""The QC pass blames missing text on what removed it (issue #48).

    .venv/bin/python tests/test_coverage_blame.py

Coverage was measured on the narrated (flattened) script, so words an
accepted rewrite dropped read as the chunker's gap, and the report offered
Re-chunk -- the one action that discards every accepted rewrite and speaker
fix while the rewrite pass puts the damage straight back. On Brightblade all
6 findings were rewrites. The chunker's gap is now measured on its own
script; a rewrite's loss is a separate finding with no Re-chunk. Temp
directories only, AUDIOBOOK_PROJECT pinned to a non-project.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import qc                        # noqa: E402
import script_enhancement as se  # noqa: E402
import validation                # noqa: E402

BOOK = "Book"
SPELLS = "Fireball, Ice Lance, Stone Skin, Haste, Shield, Blink, Mend, Light, Ward and Chain Lightning"
SOURCE = (f"The room had gone cold. \"I know {SPELLS}, and every one of them is yours,\" said Oren. "
          "He turned away from the window.")
LINES = [
    {"speaker": "NARRATOR", "text": "The room had gone cold.", "emotion": "neutral"},
    {"speaker": "OREN", "text": f"I know {SPELLS}, and every one of them is yours.", "emotion": "calm"},
    {"speaker": "NARRATOR", "text": "said Oren. He turned away from the window.", "emotion": "neutral"},
]


def _vault(lines, patch=None):
    vault = Path(tempfile.mkdtemp())
    (vault / BOOK / "script").mkdir(parents=True)
    (vault / BOOK / "script" / "Chapter 1.json").write_text(json.dumps(lines), encoding="utf-8")
    if patch:
        path = se._patch_file(vault, BOOK, "accepted", "1", "both")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(patch), encoding="utf-8")
    return vault


def _patch(index, after):
    before = LINES[index]["text"]
    return {"changes": {str(index): {"base_sha": se._text_sha(before), "before": before, "after": after}}}


def _findings(vault):
    status = {"label": "1", "status": "done", **qc.measure_coverage(vault, BOOK, "1", SOURCE)}
    return {c["id"]: c["run"](status) for c in qc.GATE_CHECKS if c["id"] in ("script_coverage", "rewrite_coverage")}


def test_a_complete_script_with_no_rewrites_is_silent():
    assert _findings(_vault(LINES)) == {"script_coverage": None, "rewrite_coverage": None}


def test_a_gap_the_chunker_left_is_its_own_and_offers_rechunk():
    short = [dict(LINES[0]), {**LINES[1], "text": "and every one of them is yours."}, dict(LINES[2])]
    found = _findings(_vault(short))
    assert found["rewrite_coverage"] is None, found
    assert found["script_coverage"] and found["script_coverage"]["action"] == "rechunk", found
    assert "fireball" in found["script_coverage"]["detail"].lower()


def test_words_a_rewrite_removed_are_not_blamed_on_the_chunker():
    """#46 keeps such an edit out of flatten(); with that guard off -- the
    net this check is -- the loss must still land on the rewrite."""
    saved = validation.rewrite_problems
    validation.rewrite_problems = lambda *a, **k: []
    try:
        found = _findings(_vault(LINES, _patch(1, "I know every one of them, and they are yours.")))
    finally:
        validation.rewrite_problems = saved
    assert found["script_coverage"] is None, f"blamed on the chunker: {found['script_coverage']}"
    lost = found["rewrite_coverage"]
    assert lost and "action" not in lost, f"a rewrite's loss must not offer Re-chunk: {lost}"
    assert "fireball" in lost["detail"].lower() and "rewrite" in lost["detail"], lost


def test_a_rewrite_that_replaces_words_loses_nothing():
    """Spelling a line out differently is what a rewrite is for."""
    found = _findings(_vault(LINES, _patch(1, "I know Fire Ball, Ice Lance, Stone Skin, Haste, Shield, Blink, "
                                                 "Mend, Light, Ward and Chain Lightning; every single one is yours.")))
    assert found == {"script_coverage": None, "rewrite_coverage": None}, found


def test_the_rewrite_check_is_registered_and_does_not_block_audio_checks():
    entry = next(c for c in qc.GATE_CHECKS if c["id"] == "rewrite_coverage")
    assert entry["blocks_audio_checks"] is False
    assert "rewrite_coverage" in [c["id"] for c in qc.describe()]


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            failures += 1
            print(f"  ERROR {name}: {e!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

"""Narration must gate speakers on the same presence map every other stage uses.

    .venv/bin/python tests/test_narration_presence.py

speaker_matching.match_speaker trusts only its exact tier unconditionally;
containment and fuzzy matches are gated by build_presence, which refuses a
match naming someone who never appears in that chapter. That map has to be
Phase A's chapters_present PLUS the exact speaker matches found in the script,
because Phase A alone is incomplete -- measured at 9 of 46 characters on a real
book speaking in a chapter it never recorded.

narration.py was the only module building it WITHOUT the script. That made it
the strictest reader of the same data: it refused matches every other stage
accepted and dropped those lines silently, and the "Auto-assign fallback
voices" button could not repair them, because the reader behind that button
passes the script and so did not consider them unmatched at all.

Found live: the booth reported 7 lines skipped across 2 labels while
auto-assign reported 2 lines across 1.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import narration  # noqa: E402
import speaker_matching  # noqa: E402

# Phase A never recorded the Elite Soldier in chapter 27, but the script has
# him speaking there under his full name -- so the bare "SOLDIER" label in the
# same chapter is a containment match with real evidence behind it.
CAST = [
    {"name": "Narrator", "aliases": [], "chapters_present": ["Book 1 27"]},
    {"name": "The Elite Soldier", "aliases": ["the elite"], "chapters_present": ["Book 1 28"]},
]
LINES = [
    {"speaker": "NARRATOR", "text": "The corridor turned.", "emotion": "neutral"},
    {"speaker": "THE ELITE SOLDIER", "text": "Hold the line.", "emotion": "tense"},
    {"speaker": "SOLDIER", "text": "Lucius!", "emotion": "tense"},
    {"speaker": "SOLDIER", "text": "Where are you, you bloody fool!", "emotion": "tense"},
]


def book(lines, label="Book 1 27"):
    v = Path(tempfile.mkdtemp())
    d = v / "book" / "script"
    d.mkdir(parents=True)
    (d / f"Chapter {label}.json").write_text(json.dumps(lines, indent=2), encoding="utf-8")
    return v


def test_phase_a_alone_drops_lines_the_script_vouches_for():
    """The state this fixes -- kept as a test so the difference is visible
    rather than asserted."""
    phase_a_only = speaker_matching.build_presence(CAST)
    dropped = narration.unmatched_speakers(LINES, CAST, None, "Book 1 27", phase_a_only)
    assert dropped == {"SOLDIER": 2}, dropped


def test_the_script_enriched_map_keeps_them():
    v = book(LINES)
    enriched = speaker_matching.build_presence(CAST, v / "book" / "script")
    assert narration.unmatched_speakers(LINES, CAST, None, "Book 1 27", enriched) == {}


def test_the_gate_never_validates_itself():
    """Only EXACT matches feed the presence map. If the containment match could
    add its own evidence, the gate would approve anything it was asked about."""
    lines = [l for l in LINES if l["speaker"] != "THE ELITE SOLDIER"]
    v = book(lines)
    enriched = speaker_matching.build_presence(CAST, v / "book" / "script")
    assert "Book 1 27" not in (enriched.get("The Elite Soldier") or set()), enriched
    assert narration.unmatched_speakers(lines, CAST, None, "Book 1 27", enriched) == {"SOLDIER": 2}


def test_narration_builds_the_enriched_map_by_default():
    """A caller that passes no presence must get the CORRECT map, not the
    incomplete one. The incomplete map is not a cheaper approximation of the
    right answer -- it is a different answer."""
    v = book(LINES)
    original = narration.vault.default_vault
    narration.vault.default_vault = lambda: v
    try:
        got = narration.unmatched_speakers(LINES, CAST, None, "Book 1 27", None, "book")
    finally:
        narration.vault.default_vault = original
    assert got == {}, got


def test_a_genuinely_unmatched_label_is_still_reported():
    """The fix must not turn the gate off. A label naming nobody stays skipped
    -- silently narrating it in the wrong voice is worse than dropping it."""
    lines = LINES + [{"speaker": "GUARD", "text": "Halt.", "emotion": "tense"}]
    v = book(lines)
    enriched = speaker_matching.build_presence(CAST, v / "book" / "script")
    assert narration.unmatched_speakers(lines, CAST, None, "Book 1 27", enriched) == {"GUARD": 1}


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
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

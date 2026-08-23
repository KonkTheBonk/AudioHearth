"""characters.json and Characters/*.md must describe the same cast.

Phase B2 writes both from one consolidated profile, so they are 1:1 by
construction and any divergence is stale state rather than a model failure.

Every case below was found on a live book whose cast had accumulated across
three labelling generations: 6 entries with no note, 52 notes with no entry,
and two pairs of names differing only by a curly apostrophe.
"""
import sys
import json
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import validation  # noqa: E402
import character_modeling as cm  # noqa: E402

STEM = cm._safe_filename


def test_clean_cast_reports_nothing():
    names = ["Oracle", "Xiao", "Jax Sanguis"]
    assert validation.cast_notes(names, [STEM(n) for n in names], STEM) == []


def test_entry_without_a_note_is_reported():
    problems = validation.cast_notes(["Oracle", "Fenir"], [STEM("Oracle")], STEM)
    assert len(problems) == 1, problems
    assert "Fenir" in problems[0]


def test_note_without_an_entry_is_reported():
    """The dangerous direction: skip_existing resurrects it by name."""
    problems = validation.cast_notes(["Oracle"], [STEM("Oracle"), STEM("Jax")], STEM)
    assert len(problems) == 1, problems
    assert "Jax" in problems[0] and "skip_existing" in problems[0]


def test_narrator_is_exempt():
    """ensure_narrator pins a default the extraction phases never derive, so
    it has no note by design and must not be reported forever."""
    assert validation.cast_notes(["Narrator", "Oracle"], [STEM("Oracle")], STEM,
                                 exempt=("Narrator",)) == []


def test_apostrophe_variants_are_one_person():
    problems = validation.name_variants(["T'lek", "T’lek"])
    assert len(problems) == 1, problems
    assert "T'lek" in problems[0]


def test_different_granularity_is_not_a_variant():
    """"Jax" and "Jax Sanguis" may both be legitimate -- not this check's job."""
    assert validation.name_variants(["Jax", "Jax Sanguis", "Oracle"]) == []


def test_case_and_spacing_variants():
    assert len(validation.name_variants(["Adrian West", "adrian  west"])) == 1


def test_helper_reads_both_sides_off_disk():
    v = Path(tempfile.mkdtemp())
    book = v / "book"
    (book / "Characters").mkdir(parents=True)
    (book / "Characters" / "Oracle.md").write_text("x", encoding="utf-8")
    (book / "Characters" / "Ghost.md").write_text("x", encoding="utf-8")
    (book / "characters.json").write_text(
        '[{"name": "Narrator"}, {"name": "Oracle"}, {"name": "Fenir"}]', encoding="utf-8")
    issues = cm.cast_note_issues(v, "book")
    joined = " | ".join(issues)
    assert "Fenir" in joined, issues          # entry with no note
    assert "Ghost" in joined, issues          # note with no entry
    assert "Narrator" not in joined, issues   # exempt by design


def test_helper_is_silent_before_any_cook():
    v = Path(tempfile.mkdtemp())
    (v / "book").mkdir(parents=True)
    assert cm.cast_note_issues(v, "book") == []


def test_auto_assigned_stubs_are_not_reported_as_leftovers():
    """resolve_orphan_speakers mints archetype-voiced stubs for walk-on labels
    WITHOUT a note, by design -- they are never consolidated identities. The
    report names a specific cause ("carried forward from an earlier run") that
    is false for them: one press of Auto-assign fallback voices created 23 of
    them in the run that was then told they predated it."""
    v = Path(tempfile.mkdtemp())
    book = v / "book"
    (book / "Characters").mkdir(parents=True)
    (book / "Characters" / "Oracle.md").write_text("x", encoding="utf-8")
    (book / "characters.json").write_text(json.dumps([
        {"name": "Narrator"},
        {"name": "Oracle"},
        {"name": "Bartender", "voice_mode": "archetype", "archetype": "generic_middleage_male_1"},
        {"name": "Rich Kid", "voice_mode": "archetype", "archetype": "generic_kid_1"},
    ]), encoding="utf-8")
    assert cm.cast_note_issues(v, "book") == [], cm.cast_note_issues(v, "book")


def test_a_real_missing_note_is_still_reported_next_to_the_stubs():
    """The exemption must not swallow the case the check exists for. An
    enriched, individually-voiced character with no note is real rot."""
    v = Path(tempfile.mkdtemp())
    book = v / "book"
    (book / "Characters").mkdir(parents=True)
    (book / "characters.json").write_text(json.dumps([
        {"name": "Bartender", "voice_mode": "archetype", "archetype": "generic_middleage_male_1"},
        {"name": "Fenir", "voice_description": "a low, gravelled voice"},
    ]), encoding="utf-8")
    issues = cm.cast_note_issues(v, "book")
    joined = " | ".join(issues)
    assert "Fenir" in joined, issues
    assert "Bartender" not in joined, issues


def test_entry_and_note_differing_only_by_apostrophe_pair_up():
    """One identity split in two, not an unrelated ghost plus an unrelated
    orphan -- reporting it as two problems points away from the cause."""
    problems = validation.cast_notes(["Cai'Amanth a-Ull"], ["Cai\u2019Amanth a-Ull"], STEM)
    assert len(problems) == 1, problems
    assert "same name written differently" in problems[0], problems
    assert "no cast entry" not in problems[0], problems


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

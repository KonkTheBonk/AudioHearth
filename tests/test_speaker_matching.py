"""Speaker-label resolution regression tests.

No pytest in this venv on purpose -- the project has no test dependency and
this needs none. Run it directly:

    .venv/bin/python tests/test_speaker_matching.py

Every case below is a REAL label from a real book's script files, with the
behaviour that was measured before and after the token-matching fix. The
wrong answers here were all shipped audio at one point: 27 lines of a
one-scene grandfather narrated as a baron who is not in the chapter.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import speaker_matching as sm  # noqa: E402

CAST = [
    {"name": "The Baron Sanguis", "aliases": ["the Baron", "father", "Daddy dearest"]},
    {"name": "Jack Sanguis", "aliases": ["Jack", "rider", "slave aspirant", "kid"]},
    {"name": "Adrian West", "aliases": ["the guard captain", "bodyguard", "west", "lad"]},
    {"name": "Asshole", "aliases": ["west", "mate"]},
    {"name": "Bane", "aliases": ["bodyguard", "mate"]},
    {"name": "Brother Parvus", "aliases": []},
    {"name": "Bird Dude", "aliases": []},
    {"name": "Amaat", "aliases": ["bird man"]},
    {"name": "The Mage", "aliases": []},
    {"name": "Yulin", "aliases": ["the insane mage", "drow"]},
    {"name": "SporeMother", "aliases": ["the creature of power", "the creature"]},
    {"name": "Ashrag", "aliases": ["the creature"]},
    {"name": "Sir Edvard Tunnik", "aliases": []},
    {"name": "Oracle", "aliases": ["miniature woman", "girl"]},
    {"name": "Wena", "aliases": ["the slight elven girl"]},
    {"name": "Kayt", "aliases": ["the small elven girl"]},
]

CASES = [
    # (label, expected, why)
    ("JACK SANGUIS", "Jack Sanguis", "exact name"),
    ("jack sanguis", "Jack Sanguis", "case-insensitive"),
    ("JACK SAN GUIS", "Jack Sanguis", "spacing drift -- squashed exact match"),
    ("JACK", "Jack Sanguis", "whole-token containment, the reason this tier exists"),
    ("PARVUS", "Brother Parvus", "bare surname inside a two-token name"),
    ("EDVARD", "Sir Edvard Tunnik", "given name inside a three-token name"),

    # The bug this fix exists for: letters contained, words not.
    ("DRIDER", None, "'rider' is a tail of 'drider' -- a different word entirely"),
    ("THE GRANDFATHER", None, "'father' is a tail of 'grandfather' -- 27 real lines misvoiced"),

    # A genuine contained word still resolves.
    ("THE RIDER", "Jack Sanguis", "'rider' as a whole token IS his alias"),
    ("ASPIRANT", "Jack Sanguis", "whole token inside 'slave aspirant'"),
    ("THE DROW", "Yulin", "whole token inside the alias"),

    # A character's own NAME outranks an alias collision.
    ("WEST", "Adrian West", "'west' collides as an alias but is a token of his name"),

    # Alias claimed by two characters, and no name match: unresolvable.
    ("CREATURE", None, "'the creature' is claimed by two characters"),

    # Several distinct characters match: unresolvable, not first-wins.
    ("ELVEN GIRL", None, "fits Wena and Kayt"),

    # Name precedence resolves what would otherwise look ambiguous.
    ("BIRD", "Bird Dude", "name 'Bird Dude' outranks alias 'bird man'"),
    ("MAGE", "The Mage", "name 'The Mage' outranks alias 'the insane mage'"),

    # Two spellings of the same role must agree with each other.
    ("GUARD", "Adrian West", "must agree with THE GUARD, not resolve via 'bodyguard'"),
    ("THE GUARD", "Adrian West", "the other half of that pair"),

    # Fuzzy tier: long strings only.
    ("SIR EDVARD TUNNIKK", "Sir Edvard Tunnik", "typo on a long name -- fuzzy still applies"),
    ("BARON", "The Baron Sanguis", "whole token inside the name"),

    # Generic/pronoun labels never resolve to a character.
    ("HE", None, "pronoun"),
    ("MY LORD", None, "generic honorific"),
    ("", None, "empty"),
]


def main() -> int:
    index = sm.build_alias_index(CAST)
    failures = []
    for label, expected, why in CASES:
        got = sm.match_speaker(label, index)
        if got != expected:
            failures.append(f"  {label!r}: expected {expected!r}, got {got!r}  ({why})")

    # A plain dict (no token data) must degrade to exact+fuzzy rather than
    # silently falling back to the character-substring behaviour this fixes.
    assert sm.match_speaker("DRIDER", dict(index)) is None, "plain-dict path must not guess"

    print(f"{len(CASES) - len(failures)}/{len(CASES)} label cases passed")
    for f in failures:
        print(f)

    # The table above is the original shape of this file. Later behaviour is
    # expressed as test_* functions, which main() did not run -- they were
    # defined, never executed, and passed vacuously. Scanned here so adding one
    # actually tests something.
    fn_failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            fn_failures += 1
            print(f"  FAIL {name}: {e}")
    return 1 if (failures or fn_failures) else 0


# -- presence gate on inexact matches ---------------------------------------
#
# Every tier below the exact one infers from partial evidence, and its failure
# is silent: the label resolves, nothing surfaces it for review, and the lines
# render in the wrong voice.
#
# Found live. "GUARD" -- Jax working the door in Book 1 1 -- matched Adrian
# West through his alias "the guard captain", because `guard` is a whole token
# of it. Adrian West does not appear until Book 1 3. Four lines were set to
# render in his voice with nothing reporting it.

GATE_CAST = [
    {"name": "Adrian West", "aliases": ["the guard captain", "West"],
     "chapters_present": ["Book 1 3", "Book 1 4"]},
    {"name": "Jax Sanguis", "aliases": ["Jack"], "chapters_present": ["Book 1 1", "Book 1 3"]},
]


def test_inexact_match_into_a_chapter_the_character_is_absent_from_is_refused():
    idx = sm.build_alias_index(GATE_CAST)
    pres = sm.build_presence(GATE_CAST)
    assert sm.match_speaker("GUARD", idx) == "Adrian West"          # ungated, the bug
    assert sm.match_speaker("GUARD", idx, "Book 1 1", pres) is None  # gated


def test_the_same_inexact_match_is_kept_where_the_character_does_appear():
    """The gate must not cost a correct match."""
    idx = sm.build_alias_index(GATE_CAST)
    pres = sm.build_presence(GATE_CAST)
    assert sm.match_speaker("GUARD", idx, "Book 1 3", pres) == "Adrian West"


def test_an_exact_match_is_never_gated():
    """An exact name or alias stands on its own, and chapters_present may be
    incomplete -- gating it would drop correct matches on missing data."""
    idx = sm.build_alias_index(GATE_CAST)
    pres = sm.build_presence(GATE_CAST)
    assert sm.match_speaker("Adrian West", idx, "Book 1 99", pres) == "Adrian West"
    assert sm.match_speaker("WEST", idx, "Book 1 99", pres) == "Adrian West"


def test_a_character_with_no_recorded_chapters_is_not_gated():
    """Missing data is not evidence of absence."""
    cast = [{"name": "Ghost", "aliases": ["the ghostly figure"], "chapters_present": []}]
    idx = sm.build_alias_index(cast)
    pres = sm.build_presence(cast)
    assert sm.match_speaker("GHOSTLY FIGURE", idx, "Book 1 1", pres) == "Ghost"


def test_omitting_the_unit_keeps_the_old_behaviour():
    """Callers that cannot say which unit they are in must be unaffected."""
    idx = sm.build_alias_index(GATE_CAST)
    pres = sm.build_presence(GATE_CAST)
    assert sm.match_speaker("GUARD", idx, None, pres) == "Adrian West"
    assert sm.match_speaker("GUARD", idx, "Book 1 1", None) == "Adrian West"


# -- short labels against a character's own name ----------------------------
#
# The containment tier required the LABEL to be >= 4 characters, so "JAX" (3)
# never reached it, even though `jax` is a leading whole token of `jaxsanguis`.
# On a real book that left 210 lines of the protagonist unresolved -- and a
# 210-occurrence label overflows the model's context outright (~71,700 tokens
# against a 60,000 slot), so the second pass could not rescue it either.

SHORT_CAST = [
    {"name": "Jax Sanguis", "aliases": ["Jack"], "chapters_present": ["Book 1 1"]},
    {"name": "Adrian West", "aliases": ["the guard captain"], "chapters_present": ["Book 1 1"]},
]


def test_a_short_label_matches_a_character_s_own_name():
    idx = sm.build_alias_index(SHORT_CAST)
    pres = sm.build_presence(SHORT_CAST)
    assert sm.match_speaker("JAX", idx, "Book 1 1", pres) == "Jax Sanguis"


def test_a_short_label_still_cannot_match_through_an_alias():
    """Aliases are where the junk lives -- "the guard captain" contributing
    `guard`. Only a character's own name earns the shorter floor."""
    idx = sm.build_alias_index(SHORT_CAST)
    pres = sm.build_presence(SHORT_CAST)
    # 'guard' is 5 chars so it clears both floors; what must NOT happen is a
    # sub-4 alias token resolving. Use a 3-char alias token to prove the floor.
    cast = [{"name": "Someone Else", "aliases": ["the cap man"], "chapters_present": ["Book 1 1"]}]
    i2 = sm.build_alias_index(cast)
    assert sm.match_speaker("CAP", i2, "Book 1 1", sm.build_presence(cast)) is None


def test_the_short_name_match_is_still_presence_gated():
    """The relaxed floor must not slip past the gate that catches GUARD."""
    cast = [{"name": "Jax Sanguis", "aliases": [], "chapters_present": ["Book 1 5"]}]
    idx = sm.build_alias_index(cast)
    pres = sm.build_presence(cast)
    assert sm.match_speaker("JAX", idx, "Book 1 5", pres) == "Jax Sanguis"
    assert sm.match_speaker("JAX", idx, "Book 1 1", pres) is None


def test_an_ambiguous_short_name_still_refuses():
    """Two characters whose names both contain the token is not a decision."""
    cast = [{"name": "Jax Sanguis", "chapters_present": ["Book 1 1"]},
            {"name": "Jax Thorne", "chapters_present": ["Book 1 1"]}]
    idx = sm.build_alias_index(cast)
    assert sm.match_speaker("JAX", idx, "Book 1 1", sm.build_presence(cast)) is None


def test_two_character_labels_are_still_refused():
    """The floor is three, not one -- a bare initial decides nothing."""
    cast = [{"name": "Jo Smith", "chapters_present": ["Book 1 1"]}]
    idx = sm.build_alias_index(cast)
    assert sm.match_speaker("JO", idx, "Book 1 1", sm.build_presence(cast)) is None


def test_presence_folds_in_the_script_not_just_phase_a():
    """chapters_present alone is not sufficient evidence.

    Measured on a real book, 9 of 46 characters speak in a chapter Phase A
    never recorded. Hephaestus is named outright in the script of Book 1 21 and
    his chapters_present omits it -- so a gate reading only Phase A would reject
    the correct answer there while admitting a wrong one.
    """
    import json as _json, tempfile
    cast = [{"name": "Hephaestus", "aliases": ["Heph"], "chapters_present": ["Book 1 20"]}]
    d = Path(tempfile.mkdtemp()) / "script"
    d.mkdir(parents=True)
    (d / "Chapter Book 1 21.json").write_text(
        _json.dumps([{"speaker": "HEPHAESTUS", "text": "What kinda question is that!"}]),
        encoding="utf-8")
    assert "Book 1 21" not in sm.build_presence(cast)["Hephaestus"]
    assert "Book 1 21" in sm.build_presence(cast, d)["Hephaestus"]


def test_script_evidence_counts_exact_matches_only():
    """Not circular: only the exact tier contributes, and that tier never
    consults the gate, so nothing here depends on the answer being checked."""
    import json as _json, tempfile
    cast = [{"name": "Adrian West", "aliases": ["the guard captain"],
             "chapters_present": ["Book 1 3"]}]
    d = Path(tempfile.mkdtemp()) / "script"
    d.mkdir(parents=True)
    (d / "Chapter Book 1 1.json").write_text(
        _json.dumps([{"speaker": "GUARD", "text": "Closing time!"}]), encoding="utf-8")
    # "GUARD" would only reach Adrian West through the inexact tier, so it must
    # NOT put him in Book 1 1 -- otherwise the gate would validate itself.
    assert "Book 1 1" not in sm.build_presence(cast, d)["Adrian West"]


if __name__ == "__main__":
    raise SystemExit(main())

"""Names and descriptors are different kinds of thing (issue #20).

`characters.json` recorded both in one `aliases` list. A NAME is exclusive --
exactly one character answers to "Jax", so matching on it is safe. A
DESCRIPTOR is not: "the tiny form" is true of both Oracle and Seneschal, and
in a book with a race of small blue people it would be true of dozens.
Matching on one identifies nobody.

Descriptors are still worth keeping, which is why they are separated rather
than dropped. Identity in prose is conjunctive: one property fits many,
several together fit few, and the scene settles the rest.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import speaker_matching as sm  # noqa: E402

CAST = [
    {"name": "Oracle", "aliases": ["the wisp", "wisp", "librarian", "sir"]},
    {"name": "Seneschal", "aliases": ["the wisp", "the tower keeper"]},
    {"name": "Jack Sanguis", "aliases": ["Jax", "Lord Jax"]},
]


def test_a_word_two_characters_answer_to_is_a_descriptor():
    split = sm.classify_aliases(CAST)
    assert "the wisp" in split["Oracle"]["descriptors"]
    assert "the wisp" in split["Seneschal"]["descriptors"]


def test_an_exclusive_word_stays_a_name():
    split = sm.classify_aliases(CAST)
    assert "Jax" in split["Jack Sanguis"]["names"]
    assert split["Jack Sanguis"]["descriptors"] == []


def test_articles_do_not_split_one_word_across_both_buckets():
    """"wisp" and "the wisp" are one word wearing different hats. Comparing
    them literally made "the wisp" shared (descriptor) while "wisp" looked
    exclusive (name) -- for the same character."""
    split = sm.classify_aliases(CAST)
    assert "wisp" in split["Oracle"]["descriptors"], split["Oracle"]
    assert "wisp" not in split["Oracle"]["names"]


def test_generic_aliases_are_neither():
    """"sir" is true of nearly everyone and narrows nothing."""
    split = sm.classify_aliases(CAST)
    assert "sir" not in split["Oracle"]["names"]
    assert "sir" not in split["Oracle"]["descriptors"]


def test_an_explicit_descriptors_field_wins():
    """B2 judged it with the character's whole note set in view; the
    collision heuristic is only a floor for casts written before that."""
    cast = [{"name": "Solo", "aliases": ["the tall one"], "descriptors": ["the tall one"]}]
    split = sm.classify_aliases(cast)
    assert split["Solo"]["descriptors"] == ["the tall one"]
    assert split["Solo"]["names"] == []


def test_conjunction_narrows_where_one_descriptor_cannot():
    cast = [
        {"name": "A", "aliases": ["the tiny one", "the blue one"]},
        {"name": "B", "aliases": ["the tiny one"]},
        {"name": "C", "aliases": ["the blue one"]},
    ]
    assert sorted(sm.characters_matching_all(cast, ["the tiny one"])) == ["A", "B"]
    assert sm.characters_matching_all(cast, ["the tiny one", "the blue one"]) == ["A"]


def test_no_match_returns_nothing_rather_than_a_guess():
    assert sm.characters_matching_all(CAST, ["the enormous dragon"]) == []
    assert sm.characters_matching_all(CAST, []) == []


def test_several_survivors_are_all_returned_so_the_caller_can_refuse():
    """The caller must treat this as 'not identified'. Returning one would
    put one character's words in another's voice."""
    assert len(sm.characters_matching_all(CAST, ["the wisp"])) == 2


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

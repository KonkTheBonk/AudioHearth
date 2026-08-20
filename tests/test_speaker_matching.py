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

    print(f"{len(CASES) - len(failures)}/{len(CASES)} passed")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

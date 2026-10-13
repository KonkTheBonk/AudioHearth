"""Breeze casting (lib/breeze_casting.py): a Breeze voice designed in Breeze's
own form, checked against the profile it comes with.

    .venv/bin/python tests/test_breeze_casting.py

No model: answers are written here. AUDIOBOOK_PROJECT is pinned to a
non-project so nothing resolves into the user's loaded book.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ["AUDIOBOOK_PROJECT"] = tempfile.mkdtemp()

import breeze_casting as bc  # noqa: E402
import llm                   # noqa: E402

YULA = {"name": "Yula", "aliases": ["Yu", "the fishing woman"], "sex": "female", "age": "twenty-something-year-old",
        "voice_description": "Sharp and expressive voice.", "accent": None,
        "character_arc": "A helpful but easily panicked fishing woman who shelters Ronald, then runs the party's logistics.",
        "chapters_present": ["1"] * 17}
GOOD = {"is_human": True, "sex": "female", "age": "mid 20s", "age_bucket": "young_adult", "age_number": 25,
        "age_override": None, "accent": None, "accent_invented": False, "same_origin_as": None,
        "timbre": ["sharp", "bright"], "pitch": "high", "pace": "quick", "energy": "high energy",
        "manner": ["earnest", "warm"], "role": "fishing-village helper",
        "design": "Female, mid 20s. Sharp, bright voice, high pitch. Quick pace, high energy. "
                  "Earnest, warm manner. Fishing-village helper turned party quartermaster."}


def check(answer, character=YULA, others=(), stated="young_adult"):
    """The validated answer, or None when it is rejected (for a reason)."""
    try:
        return bc._validate(json.dumps(answer), character, list(others), stated)
    except llm.Rejected:
        return None


def test_a_design_in_breezes_form_is_accepted_whole():
    r = check(GOOD)
    assert r and r["design"] == GOOD["design"] and r["manner"] == ["earnest", "warm"], r
    assert r["role"] == "fishing-village helper" and r["accent"] is None and r["accent_invented"] is False


def test_the_text_must_say_what_the_profile_says():
    for bad, why in [
        ({"age_bucket": "middle_aged", "age_number": 42,
          "design": GOOD["design"].replace("mid 20s", "early 40s")}, "ignored the stated age, no reason"),
        ({"design": GOOD["design"].replace("mid 20s", "early 40s")}, "the text says another age than the profile"),
        ({"design": GOOD["design"].replace("Female", "Male")}, "the text says another sex"),
        ({"design": GOOD["design"].replace("Female, mid 20s.", "Non-human, mid 20s.")}, "the sex left unsaid"),
        ({"sex": "male", "design": GOOD["design"].replace("Female", "Male")}, "another sex than the identity"),
        ({"design": GOOD["design"] + " Speaks with a soft Cornish accent."}, "an accent in the text, none in the profile"),
        ({"design": GOOD["design"].replace("Fishing-village helper", "Yula, fishing-village helper")}, "a name"),
        ({"role": "Yula's own crew"}, "a name in the role"),
        ({"design": GOOD["design"] + " " + "Very " * 30}, "too long"),
        ({"design": "Female, mid 20s."}, "too short"),
        ({"design": GOOD["design"].replace("mid 20s", "young_adult")}, "a field name for an age"),
        ({"design": GOOD["design"].replace("Sharp, bright voice", "Sweet, song-like voice")}, "Breeze would sing it"),
        ({"design": GOOD["design"].replace("Sharp, bright voice", "Clear, melodic voice")}, "Breeze would sing it"),
        ({"design": GOOD["design"].replace("mid 20s.", "mid 20s, plain English.")}, "no accent, said in words"),
    ]:
        assert check({**GOOD, **bad}) is None, why


def test_a_rejection_says_why():
    try:
        bc._validate(json.dumps({**GOOD, "design": GOOD["design"].replace("Fishing-village", "Yula, fishing-village")}),
                     YULA, [], "young_adult")
    except llm.Rejected as e:
        assert "names the character ('Yula')" in str(e), e
    else:
        raise AssertionError("not rejected")


def test_a_name_built_like_a_title_is_not_a_personal_name():
    """Seen on a real book (0.3.6): all three answers for "The Intern of The
    System" were rejected -- the role said "Intern of The System"."""
    intern = {"name": "The Intern of The System", "sex": "female", "age": "unknown"}
    answer = {**GOOD, "design": "Female, early 20s. A bright, crisp voice, quick and chatty. Eager manner. Intern of The System.",
              "role": "Intern of The System"}
    assert check(answer, character=intern, stated=None)
    assert bc._name_tokens({"name": "Yula Frostweaver"}) == {"Yula", "Frostweaver"}


def test_the_two_zenith_characters_that_failed_every_retry():
    """2026-10-14, from the job log: "Female Voice" (an unnamed speaker) could
    never pass, because its design must say "Female"; and Publius, a man in
    his eighties, was refused "shaky" -- an old voice's resting tremor."""
    voice = {"name": "Female Voice", "sex": "female", "age": "unknown"}
    answer = {**GOOD, "design": "Female, late 20s. Clear, warm voice. Steady manner. Village resident.",
              "role": "village resident"}
    assert check(answer, character=voice, stated=None), "the sex is not the character's name"
    assert bc._name_tokens({"name": "Female Voice"}) == set() and bc._name_tokens({"name": "Old Man Jenkins"}) == {"Jenkins"}

    publius = {"name": "Publius", "sex": "male", "age": "eighties"}
    old = {**GOOD, "sex": "male", "age": "eighties", "age_bucket": "senior", "age_number": 85, "pitch": "high",
           "manner": ["humble", "devoted"], "role": "devoted elder",
           "design": "Male, eighties. A shaky, raspy voice with a high-pitched register. Humble and devoted. Devoted elder."}
    assert check(old, character=publius, stated="senior"), "a senior's tremor is his resting voice"
    assert check({**old, "design": old["design"].replace("shaky", "trembling")}, character=publius, stated="senior")
    young = {**old, "age": "mid 20s", "age_bucket": "young_adult", "age_number": 25,
             "design": old["design"].replace("eighties", "mid 20s")}
    assert check(young, character={**publius, "age": "mid 20s"}, stated="young_adult") is None, "in a young voice it is a moment"
    assert check({**old, "design": old["design"].replace("shaky", "sobbing")}, character=publius, stated="senior") is None


def test_a_name_that_is_an_ordinary_noun_may_be_the_role():
    scout = {"name": "Scout", "sex": "male", "age": "unknown"}
    answer = {**GOOD, "sex": "male", "design": "Male, early 20s. A light, breathy, high voice. Alert manner. Forest scout.",
              "role": "forest scout"}
    assert check(answer, character=scout, stated=None), "the role uses it as a noun"
    assert check({**answer, "role": "Scout of the forest"}, character=scout, stated=None) is None


def test_a_design_is_a_resting_voice_never_a_moment():
    """The clip bakes in whatever it is given: a sobbing design sobs on every line."""
    assert check({**GOOD, "manner": ["tearful"]}) is None
    assert check({**GOOD, "design": GOOD["design"].replace("Earnest, warm", "Panicked, shaking")}) is None
    assert check({**GOOD, "design": GOOD["design"].replace("Quick pace", "Hushed, whispering delivery")}) is None
    assert check({**GOOD, "manner": ["warm when moved"]}) is None, "a condition is no resting manner"


def test_another_age_needs_a_reason():
    older = {**GOOD, "age": "early 40s", "age_bucket": "middle_aged", "age_number": 42,
             "design": GOOD["design"].replace("mid 20s", "early 40s")}
    assert check(older) is None
    assert check({**older, "age_override": "Has run the guild's stores for twenty years."})
    assert check(older, stated=None), "nothing stated: the model's call"


def test_accents_follow_the_text_or_are_invented_only_once_per_group():
    from_text = {**YULA, "accent": "a broad Yorkshire accent"}
    assert check(GOOD, character=from_text) is None, "dropped the accent the text gives"
    yorkshire = {**GOOD, "accent": "broad Yorkshire", "design": GOOD["design"].replace("mid 20s.", "mid 20s, broad Yorkshire accent.")}
    assert check(yorkshire, character=from_text)
    cornish = {**GOOD, "accent": "soft Cornish", "accent_invented": True,
               "design": GOOD["design"].replace("mid 20s.", "mid 20s, soft Cornish accent.")}
    assert check(cornish)["accent_invented"] is True
    sister = {"name": "Mira", "breeze": {"design": "Female, early 20s, Cornish accent. Airy voice.",
                                         "profile": {"accent": "Cornish"}}}
    assert check(cornish, others=[sister]) is None, "a listed voice already has that accent"
    assert check({**cornish, "same_origin_as": "Mira"}, others=[sister]), "unless they share an origin"


def test_the_prompt_carries_the_stated_age_and_the_group():
    prompts = []
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: prompts.append(prompt) or None
    try:
        bc.cast_character(YULA, [{"name": "Mira", "breeze": {"design": "Female, early 20s. Airy voice."}}], "Book")
    finally:
        llm.chat_with_retry = saved
    assert "age: twenty-something-year-old (age_bucket young_adult)" in prompts[0]
    assert "- Mira: Female, early 20s. Airy voice." in prompts[0]
    assert "appears in: 17 chapter(s)" in prompts[0]


def test_versions_say_which_designs_must_be_redone():
    old = {"breeze": {"design": "A woman in her early forties with a sharp voice.", "seed": 4,
                      "invented": {"design": "x", "accent": "y"}}}
    none = {"breeze": {"seed": 4}}
    new = {"breeze": bc.breeze_fields(old, check(GOOD))}
    assert new["breeze"]["seed"] == 4 and "invented" not in new["breeze"], "seed kept, old invention dropped"
    assert (bc.design_version(old), bc.design_version(new), bc.design_version(none)) == (1, bc.CAST_VERSION, 0)
    assert bc.is_outdated(old) and not bc.is_outdated(new) and not bc.is_outdated(none)
    assert bc.needs_cast(old) and bc.needs_cast(none) and not bc.needs_cast(new)
    assert new["breeze"]["profile"]["cast_from"] == {"age": None, "sex": None}
    moved = {**new, "age": "elderly"}
    assert bc.needs_cast(moved), "the identity it was cast from changed"
    assert bc.voice_outdated({"backend": "breeze"}) and not bc.voice_outdated({"backend": "breeze", "design_version": 2})
    assert not bc.voice_outdated({"backend": "qwen"}) and not bc.voice_outdated(None)
    assert bc.age_fields(new) == ("young_adult", 25, True)
    assert bc.age_fields({"age_bucket": "senior", "age_number": 70}) == ("senior", 70, True)


def test_a_group_is_cast_biggest_part_first_and_each_call_sees_the_ones_before():
    cast = [{"name": "Narrator", "sex": "male", "age": "unknown"},
            {"name": "Minor", "sex": "female", "age": "early twenties", "chapters_present": ["1"]},
            {"name": "Lead", "sex": "female", "age": "twenty-something", "chapters_present": ["1", "2", "3"]},
            {"name": "Extra", "sex": "female", "age": "in her 20s", "chapters_present": ["1", "2"], "voice_mode": "archetype"},
            {"name": "Elder", "sex": "female", "age": "elderly"}]
    plan = bc.cast_plan(cast, set(range(len(cast))))
    by_first = {cast[order[0]]["name"]: ([cast[i]["name"] for i in members], [cast[i]["name"] for i in order])
                for members, order in plan}
    assert by_first["Lead"] == (["Lead", "Minor"], ["Lead", "Extra", "Minor"]), by_first
    assert by_first["Narrator"] == (["Narrator"], ["Narrator"]) and by_first["Elder"] == (["Elder"], ["Elder"])

    path = Path(tempfile.mkdtemp()) / "characters.json"
    path.write_text(json.dumps(cast))
    seen = {}
    saved = bc.cast_character
    def fake(character, others, *a, **k):
        seen[character["name"]] = [o["name"] for o in others]
        return {**GOOD, "design": GOOD["design"].replace("Fishing-village helper", f"Role of {character['name'].lower()}")}
    bc.cast_character = fake
    try:
        result = bc.cast_all(path, "Book", cast, set(range(len(cast))), workers=2)
    finally:
        bc.cast_character = saved
    assert result == {"cast": 5, "failed": []}, result
    assert seen["Lead"] == [] and seen["Minor"] == ["Lead"], seen
    written = json.loads(path.read_text())
    assert all(c["breeze"]["design_version"] == bc.CAST_VERSION for c in written)
    assert written[1]["breeze"]["profile"]["role"] == "fishing-village helper"


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

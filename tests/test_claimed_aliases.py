"""A name the user gave a character is that character's.

    .venv/bin/python tests/test_claimed_aliases.py

2026-12-28, on a real book: "Hank" was merged into Quindolin while one
chapter's note had also put "Hank" on Ronald's aliases. Two owners = ambiguous,
so all 19 HANK lines matched nobody and would have been skipped; attaching the
label by hand could not fix it either.
"""
import json
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

import character_modeling as cm  # noqa: E402
import server  # noqa: E402
import speaker_matching as sm  # noqa: E402
import speaker_resolution as sr  # noqa: E402

UNIT = "Book 1 1"


def who(cast, label):
    return sm.match_speaker(label, sm.build_alias_index(cast), unit=UNIT, presence={})


@contextmanager
def book(cast, lines=()):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "Book"
        (root / "script").mkdir(parents=True)
        path = root / "characters.json"
        path.write_text(json.dumps(cast), encoding="utf-8")
        (root / "script" / f"Chapter {UNIT}.json").write_text(json.dumps(
            [{"speaker": s, "text": f"Line {n}."} for n, s in enumerate(lines)]), encoding="utf-8")
        with patch.object(server.config, "book_name", return_value="Book"), \
                patch.object(server.config, "vault_path", return_value=Path(d)), \
                patch.object(server, "_characters_path", return_value=path), \
                patch.object(server, "_chunked_labels", return_value=[UNIT]), \
                patch.object(server.jobs, "active_for_book", return_value=[]), \
                patch.object(server.projects, "active_project", return_value=None):
            yield path


def cast_of(path):
    return json.loads(path.read_text(encoding="utf-8"))


def merge(path, a, b, **extra):
    names = [c["name"] for c in cast_of(path)]
    server.merge_characters(server.MergeRequest(
        indices=[names.index(a), names.index(b)], names=[a, b], merged={"name": a, **extra}))


def assign(speaker, target="", mode="alias"):
    return server.assign_speaker(server.AssignSpeakerRequest(speaker=speaker, target=target, mode=mode))


HANK = [{"name": "Quindolin", "aliases": ["Hank"]}, {"name": "Ronald", "aliases": ["Hank", "Ron"]}, {"name": "Hank", "aliases": []}]


def test_a_merged_name_stays_with_who_it_was_merged_into():
    with book(HANK) as path:
        assert who(cast_of(path), "HANK") == "Hank"
        merge(path, "Quindolin", "Hank", aliases=["Hank"])
        cast = cast_of(path)
        assert who(cast, "HANK") == "Quindolin", cast
        assert "Hank" in cast[1]["aliases"], "the other character's own data is not edited"


def test_two_extracted_aliases_still_match_nobody():
    assert who(HANK[:2], "HANK") is None


def test_attaching_a_contested_label_works_and_the_latest_choice_wins():
    with book(HANK[:2]) as path:
        assign("HANK", "Quindolin")
        assert who(cast_of(path), "HANK") == "Quindolin"
        assert cast_of(path)[0]["aliases"] == ["Hank"], "no second spelling of the same alias"
        assign("HANK", "Ronald")
        assert who(cast_of(path), "HANK") == "Ronald"


def test_removing_the_alias_withdraws_the_choice():
    with book(HANK[:2]) as path:
        assign("HANK", "Quindolin")
        server.update_character(0, {"aliases": []})
        assert who(cast_of(path), "HANK") == "Ronald"


def test_a_choice_survives_a_later_merge_and_an_extraction():
    with book(HANK[:2] + [{"name": "Sira"}]) as path:
        assign("HANK", "Quindolin")
        merge(path, "Sira", "Quindolin", aliases=["Hank"])
        cast = cast_of(path)
        assert who(cast, "HANK") == "Sira", cast
        sira = next(c for c in cast if c["name"] == "Sira")
        entry, _ = cm.freeze_merge(sira, {"name": "Sira", "aliases": ["The Goddess"]}, [], fresh=True)
        assert who([entry if c is sira else c for c in cast], "HANK") == "Sira"
        assignment, _ = cm.assign_to_frozen([{"character": "Hank", "chapter": UNIT, "aliases": []}], cast, None)
        assert assignment == {0: "Sira"}, "a new chapter's Hank notes go to the same person"


def test_a_merged_title_keeps_its_lines():
    """"The Captain" is on the generic stoplist as an alias, but was a name."""
    with book([{"name": "Roger"}, {"name": "The Captain"}]) as path:
        merge(path, "Roger", "The Captain")
        assert who(cast_of(path), "THE CAPTAIN") == "Roger"


def test_a_name_in_the_cast_still_beats_a_choice():
    cast = [{"name": "Quindolin", "aliases": ["Hank"], sm.CLAIMED: ["Hank"]}, {"name": "Hank"}]
    assert who(cast, "HANK") == "Hank"


STAND_IN = {"name": "Man In Coveralls", "aliases": ["MAN IN COVERALLS"], "voice_mode": "archetype", "archetype": "a"}


def test_giving_a_stand_ins_lines_to_someone_takes_effect():
    """Its own name beat the alias: the button said done and nothing changed."""
    with book([{"name": "Roger"}, STAND_IN], ["MAN IN COVERALLS"]) as path:
        assign("MAN IN COVERALLS", "Roger")
        assert who(cast_of(path), "MAN IN COVERALLS") == "Roger"
        assert [c["name"] for c in cast_of(path)] == ["Roger"]
        assert list(path.parent.glob("characters.json.*.backup")), "the cast is backed up first"


def test_a_stand_ins_voice_can_be_changed():
    other = sorted(server.generic_cast.ARCHETYPES)[0]
    with book([STAND_IN]) as path:
        assign("MAN IN COVERALLS", other, "archetype")
        assert [c["archetype"] for c in cast_of(path)] == [other]


def test_a_real_character_is_never_removed_as_a_stand_in():
    real = {**STAND_IN, "voice_description": "gruff"}
    with book([{"name": "Roger"}, real]) as path:
        assign("MAN IN COVERALLS", "Roger")
        assert len(cast_of(path)) == 2


def test_apply_leaves_a_line_whose_label_changed_since_the_review():
    with book(HANK[:2], ["HANK", "RONALD"]) as path:
        r = server.apply_speaker_resolutions(server.ApplyResolutionsRequest(
            resolutions=[[UNIT, 0, "Quindolin", "HANK"], [UNIT, 1, "Quindolin", "HANK"]]))
        assert r["changed"]["lines"] == 1, r
        script = json.loads((path.parent / "script" / f"Chapter {UNIT}.json").read_text())
        assert [l["speaker"] for l in script] == ["Quindolin", "RONALD"]


def test_the_model_may_answer_with_an_alias():
    """Asked about line #35 it said "Hank", Quindolin's alias; it was thrown away."""
    cast = [{"name": "Quindolin", "aliases": ["Hank"], "chapters_present": [UNIT]}]
    saved = sr.llm.chat_with_retry
    occurrence = {"speaker": "THE BIKER", "unit": UNIT, "index": 0,
                  "lines": [{"index": 0, "speaker": "THE BIKER", "text": "Yep!", "marked": True}]}
    try:
        for name, expected in (("Hank", "Quindolin"), ("Nobody", None)):
            sr.llm.chat_with_retry = lambda *a, **k: [{"line": 0, "name": name, "confidence": 95}]
            out = sr.resolve_occurrence(occurrence, cast)["resolved"].get((UNIT, 0))
            assert (out and out[0]) == expected, (name, out)
    finally:
        sr.llm.chat_with_retry = saved


def test_the_screen_gets_every_line_and_who_shares_the_name():
    with book(HANK[:2], ["HANK", "RONALD", "HANK", "SHE"]):
        labels = {l["speaker"]: l for l in _summary()["labels"]}
        assert [x["index"] for x in labels["HANK"]["lines"]] == [0, 2], labels
        assert labels["SHE"]["generic"] and not labels["HANK"]["generic"]
        row = _identity()["unresolved"][0]
        assert row["contested"] == ["Quindolin", "Ronald"], row


def _route(path):
    return next(r.endpoint for r in server.app.routes if getattr(r, "path", "") == path)


def _summary():
    return _route("/api/speakers/unresolved")()


def _identity():
    return _route("/api/characters/unresolved-speakers")()


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except Exception as e:
            failures += 1
            print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

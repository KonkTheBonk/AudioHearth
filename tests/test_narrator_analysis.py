"""The Narrator treated as a character (lib/narrator_analysis.py, 2026-10-13).

    .venv/bin/python tests/test_narrator_analysis.py

Off by default, and off must be byte-for-byte the old behaviour; on, the
narration is read per unit (checked against first-person pronouns outside the
quotes), the narrator is decided once, applied to an unvoiced Narrator or
proposed for a voiced one, and a separate pass rewrites `direction` on NARRATOR
lines and nothing else. The model is stubbed; temp dirs only.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))
TMP = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(TMP)
os.environ["AUDIOBOOK_PROJECT"] = str(TMP / "Loaded")
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()

import cast_proposals  # noqa: E402
import character_modeling  # noqa: E402
import llm  # noqa: E402
import narrator_analysis as na  # noqa: E402
import scene_chunking  # noqa: E402

llm.parallel_slots = lambda *a, **k: 2      # never the live servers
llm.assert_model_available = lambda *a, **k: None

FIRST = ("I woke before dawn. My hands were cold, and I told myself the tower could wait. "
         "\"You're late,\" Mara said. I shrugged; I always was. ") * 40
THIRD = ("He woke before dawn. His hands were cold, and he told himself the tower could wait. "
         "\"I'm late,\" he said. \"I know.\" She shrugged. ") * 40

KAEL = {"name": "Kael", "aliases": ["the apprentice"], "sex": "male", "age": "young adult",
        "voice_description": "A quick, dry young man."}
MARA = {"name": "Mara", "aliases": [], "sex": "female", "age": "adult"}


def _narrator(**extra):
    return {**character_modeling.default_narrator_profile(), **extra}


def _book(units, cast):
    """A vault with characters.json; `units` = [(label, text)] (patched in)."""
    v = Path(tempfile.mkdtemp())
    (v / "book").mkdir()
    path = v / "book" / "characters.json"
    path.write_text(json.dumps(cast), encoding="utf-8")
    na.units = lambda text, chapters: units
    return v, path


class Model:
    """chat_with_retry, answering per label: parse_fn sees a JSON reply as if
    the model wrote it, so the module's own validation runs."""

    def __init__(self, readings=None, profile=None, directions=None):
        self.readings, self.profile, self.directions = readings or {}, profile, directions
        self.calls = []

    def __call__(self, prompt, max_tokens, retries, label, parse_fn, **kw):
        self.calls.append(label)
        if label == "read_narration":
            part = prompt.split("PART: ", 1)[1].split("\n", 1)[0]
            answers = self.readings[part]
        elif label == "consolidate_narrator":
            answers = self.profile
        elif label == "direct_narration":
            shown = [int(line.split(".", 1)[0]) for line in prompt.split("LINES:\n", 1)[1].splitlines()
                     if line[:1].isdigit()]
            return parse_fn(json.dumps([{"i": i, "direction": f"Wry and quick ({i})."} for i in shown]
                                       + [{"i": 999, "direction": "x"}]))
        else:
            raise AssertionError(label)
        for answer in answers if isinstance(answers, list) else [answers]:
            try:
                result = parse_fn(json.dumps(answer))
            except llm.Rejected:
                continue
            if result is not None:
                return result
        return None


def _stub(model):
    llm.chat_with_retry = model
    return model


def test_dialogue_is_removed_and_first_person_counted():
    text = "I ran. “I can't,” she said. 'I won't,' he said. The boys' dog barked. \"Me neither.\""
    narration = na.narration_only(text)
    assert "can't" not in narration and "won't" not in narration and "Me neither" not in narration, narration
    assert "boys' dog" in narration, "an apostrophe is not a quote"
    assert na.first_person_rate(na.narration_only(FIRST)) >= na.FIRST_PERSON_AT_LEAST
    assert na.first_person_rate(na.narration_only(THIRD)) < na.THIRD_PERSON_AT_MOST, "quoted I's do not count"


def test_a_reading_is_checked_against_the_pronouns():
    names = na._name_index([_narrator(), KAEL, MARA])
    good = {"pov": "first", "narrator": "the apprentice", "focal": "Mara", "timing": "immediate",
            "tone": "dry and quick", "evidence": "I woke"}
    r = na._validate_reading(json.dumps(good), 40.0, names)
    assert (r["narrator"], r["focal"], r["timing"]) == ("Kael", None, "immediate"), r
    unknown = na._validate_reading(json.dumps({**good, "narrator": "Someone Else"}), 40.0, names)
    assert unknown["narrator"] is None and unknown["named"] == "Someone Else", "never a guess"
    for answer, rate in (({**good}, 0.5), ({**good, "pov": "third_limited"}, 40.0), ({**good, "pov": "sideways"}, 40.0)):
        try:
            na._validate_reading(json.dumps(answer), rate, names)
        except llm.Rejected:
            continue
        raise AssertionError(f"accepted {answer['pov']} at {rate}")
    third = na._validate_reading(json.dumps({**good, "pov": "third_limited"}), 8.0, names)
    assert third["narrator"] is None and third["focal"] == "Mara" and third["timing"] is None, third


def test_the_book_mode_is_decided_by_code():
    r = lambda pov, who=None, timing=None: {"pov": pov, "narrator": who if pov == "first" else None,
                                            "focal": who if pov != "first" else None, "timing": timing, "tone": "x"}
    single = na.book_mode([r("first", "Kael", "retrospective")] * 5 + [r("first", "Mara")])
    assert single["mode"] == "first_person" and single["narrators"] == [("Kael", 5)], single
    assert "looking back" in single["text"], "a one-part narrator in a long book is a letter, not a POV"
    multi = na.book_mode([r("first", "Kael")] * 3 + [r("first", "Mara")] * 3)
    assert multi["mode"] == "first_person_multi", multi
    assert na.book_mode([r("third_limited", "Mara")] * 4 + [r("first", "Kael")])["mode"] == "third_person"
    assert na.book_mode([r("first", "Kael")] * 2 + [r("third_omniscient")] * 2)["mode"] == "mixed"


def test_off_changes_nothing_in_chunking():
    v, path = _book([("1", FIRST)], [_narrator(), KAEL])
    assert na.chunking_context(v, "book", json.loads(path.read_text()), "1", FIRST) is None
    seen = []

    def chat(prompt, *a, **k):
        seen.append(prompt)
        return [{"speaker": "NARRATOR", "text": "Dawn.", "emotion": "neutral", "sentence_emotions": ["neutral"]}]
    llm.chat_with_retry = chat
    scene_chunking.run_chunk("Dawn.", [KAEL], "1", [])
    scene_chunking.run_chunk("Dawn.", [KAEL], "1", [], narration=None)
    scene_chunking.run_chunk("Dawn.", [KAEL], "1", [], narration="HOW THIS BOOK IS NARRATED: by Kael.")
    assert seen[0] == seen[1], "no narration = the old prompt, byte for byte"
    assert "HOW THIS BOOK IS NARRATED: by Kael." in seen[2] and seen[2] != seen[0]


READING = {"pov": "first", "narrator": "Kael", "focal": None, "timing": "retrospective",
           "tone": "wry, self-deprecating and conversational", "evidence": "I woke"}
PROFILE = {"sex": "male", "age": "middle-aged", "summary": "Told in the first person by Kael, looking back; wry.",
           "voice_description": "A middle-aged man telling his own story: wry, quick, self-deprecating, conversational."}


def test_an_unvoiced_narrator_takes_the_reading_and_is_cast_again():
    narrator = _narrator(treat_as_character=True, breeze={"design": "Stoic narrator.", "design_version": 2,
                                                          "profile": {"role": "narrator"}})
    v, path = _book([("1", FIRST), ("2", FIRST)], [narrator, KAEL, MARA])
    model = _stub(Model(readings={"1": [{**READING, "pov": "third_limited"}, READING], "2": READING},
                        profile=[{**PROFILE, "sex": "female"}, PROFILE]))
    result = na.analyse(path, v, "book", "", [])
    assert result["outcome"] == "applied" and result["read"] == 2, result
    assert model.calls.count("read_narration") == 2, "the third-person answer was retried, not stored"
    entry = na.narrator_entry(json.loads(path.read_text()))
    assert (entry["sex"], entry["age"]) == ("male", "middle-aged"), "the teller's age, Kael's sex"
    assert "breeze" not in entry and "age_bucket" not in entry, "design and enrichment dropped: Enrich casts it again"
    assert entry[na.TOGGLE] is True and entry["name"] == "Narrator"
    assert result["profile"]["mode"] == "first_person"

    # Resumed: nothing re-read, the same answer is "unchanged".
    model.calls.clear()
    assert na.analyse(path, v, "book", "", [])["outcome"] == "unchanged"
    assert "read_narration" not in model.calls

    # A unit whose text changed is read again.
    na.units = lambda text, chapters: [("1", FIRST), ("2", FIRST + " More.")]
    model.calls.clear()
    na.analyse(path, v, "book", "", [])
    assert model.calls.count("read_narration") == 1


def test_a_voiced_narrator_gets_a_proposal_instead():
    narrator = _narrator(treat_as_character=True, breeze={"seed": 7, "design": "Stoic narrator.", "design_version": 2})
    v, path = _book([("1", FIRST)], [narrator, KAEL])
    before = path.read_text()
    _stub(Model(readings={"1": READING}, profile=PROFILE))
    assert na.analyse(path, v, "book", "", [])["outcome"] == "proposed"
    assert path.read_text() == before, "a voiced narrator is never changed by the analysis"
    [proposal] = cast_proposals.open_ones(v, "book")
    assert proposal["kind"] == "narrator" and proposal["proposed"]["sex"] == "male", proposal
    # A newer reading replaces the open one.
    cast_proposals.add(v, "book", [{**proposal, "proposed": {**proposal["proposed"], "age": "elderly"}}])
    assert [p["proposed"]["age"] for p in cast_proposals.open_ones(v, "book")] == ["elderly"]


def test_the_directions_pass_touches_narrator_lines_only():
    narrator = _narrator(treat_as_character=True)
    v, path = _book([("1", FIRST)], [narrator, KAEL])
    _stub(Model(readings={"1": READING}, profile=PROFILE))
    na.analyse(path, v, "book", "", [])
    script = v / "book" / "script" / "Chapter 1.json"
    script.parent.mkdir()
    lines = [{"speaker": "NARRATOR", "text": "I woke.", "emotion": "neutral", "direction": "Plain."},
             {"speaker": "MARA", "text": "You're late.", "emotion": "amused", "direction": "Teasing."},
             {"speaker": "NARRATOR", "text": "I shrugged.", "emotion": "neutral", "sentence_emotions": ["neutral"]}]
    script.write_text(json.dumps(lines))
    characters = json.loads(path.read_text())
    status = na.status(v, "book", "", [], characters)
    assert status["directions"] == {"chapters": 1, "lines": 2}, status

    result = na.direct_narration(v, "book", "", [], characters)
    after = json.loads(script.read_text())
    assert [l["direction"] for l in after] == ["Wry and quick (0).", "Teasing.", "Wry and quick (2)."], after
    assert [{k: v for k, v in l.items() if k != "direction"} for l in after] == \
        [{k: v for k, v in l.items() if k != "direction"} for l in lines], "nothing but direction changes"
    assert result["chapters"] == 1 and na.status(v, "book", "", [], characters)["directions"]["chapters"] == 0

    # Chunking under the same narration records the chapter as directed; a new reading reopens it.
    context = na.chunking_context(v, "book", characters, "1", FIRST)
    assert "narrated by Kael" in context[0] and "looking back" in context[0], context
    na._update(na.path(v, "book"), lambda d: d["readings"]["1"].__setitem__("tone", "solemn"))
    assert na.status(v, "book", "", [], characters)["directions"]["chapters"] == 1
    na.record_directed(v, "book", "1", na.chunking_context(v, "book", characters, "1", FIRST)[1])
    assert na.status(v, "book", "", [], characters)["directions"]["chapters"] == 0

    # Off: no context, nothing to redo.
    off = [{**c, na.TOGGLE: False} if c["name"] == "Narrator" else c for c in characters]
    assert na.chunking_context(v, "book", off, "1", FIRST) is None and na.directions_plan(v, "book", "", [], off) == []


def test_the_server_routes():
    import config
    import projects
    import server
    from fastapi.testclient import TestClient
    projects.create(TMP, "Loaded")
    config.save({**config.load(), "book_name": "Loaded"})
    client = TestClient(server.app)
    path = server._characters_path("Loaded")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([KAEL]))
    server._book_text_path("Loaded").parent.mkdir(parents=True, exist_ok=True)
    server._book_text_path("Loaded").write_text(FIRST)
    server._read_chapters = lambda name: []
    na.units = lambda text, chapters: [("1", FIRST)]

    assert client.post("/api/narrator/analyse").status_code == 409, "off: refused"
    status = client.post("/api/narrator/toggle", json={"on": True}).json()
    assert status["enabled"] is True and status["readings"] == {"current": 0, "total": 1}, status
    cast = json.loads(path.read_text())
    assert cast[0]["name"] == "Narrator" and cast[0][na.TOGGLE] is True, "the toggle pins a Narrator if missing"

    # The extraction job's narrator step: on runs it, a failure is not fatal.
    calls = []
    saved = na.analyse
    na.analyse = lambda *a, **k: calls.append(1)
    try:
        server._narrator_step("Loaded", FIRST, [], lambda e: None, None, "low")
        na.analyse = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("model down"))
        events = []
        server._narrator_step("Loaded", FIRST, [], events.append, None, "low")
    finally:
        na.analyse = saved
    assert calls == [1] and "the cast is kept" in events[0]["message"], events

    # Applying a narrator proposal: identity in, design out, voice regenerated by the user.
    cast[0]["breeze"] = {"seed": 7, "design": "Stoic narrator.", "design_version": 2}
    path.write_text(json.dumps(cast))
    cast_proposals.add(config.vault_path(), "Loaded", [{"kind": "narrator", "name": "Narrator",
                                                        "proposed": {k: PROFILE[k] for k in na.IDENTITY},
                                                        "current": {}, "summary": "x"}])
    [proposal] = client.get("/api/characters/proposals").json()["proposals"]
    response = client.post(f"/api/characters/proposals/{proposal['id']}/apply")
    assert response.status_code == 200, response.text
    narrator = json.loads(path.read_text())[0]
    assert narrator["breeze"] == {"seed": 7} and narrator["sex"] == "male", narrator
    assert client.post("/api/narrator/toggle", json={"on": False}).json()["enabled"] is False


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

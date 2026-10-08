"""The Breeze fields in the shared text data: `accent`, the Breeze voice design,
the per-line `direction`, the "Extend to Breeze" passes, and the Breeze-only
rewrite layer.

    .venv/bin/python tests/test_breeze_fields.py

No LLM and no TTS server: every model call is stubbed, and everything runs in
temp directories. The tests worth reading first are the two that guard data
already on disk -- a note without an accent hashes exactly as before (or every
finished book re-clusters), and the extend pass writes `direction` and nothing
else (or narration's positional unit indices shift).
"""
import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import audio_backend        # noqa: E402
import breeze_extend        # noqa: E402
import character_modeling   # noqa: E402
import llm                  # noqa: E402
import narration            # noqa: E402
import projects             # noqa: E402
import scene_chunking       # noqa: E402
import script_enhancement   # noqa: E402
import validation           # noqa: E402
import voice_enrichment     # noqa: E402

BOOK = "Book"


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


# -- accent ------------------------------------------------------------------

def test_an_absent_accent_normalizes_to_none_and_a_wrong_type_is_rejected():
    for absent in (None, "", "none", "None.", "unknown", "N/A", "no accent", "standard"):
        assert validation.normalize_accent(absent) is None, absent
    assert validation.normalize_accent("  thick   Scottish brogue ") == "thick Scottish brogue"
    try:
        validation.normalize_accent(["Scottish"])
    except ValueError:
        pass
    else:
        raise AssertionError("a list is a malformed response, not an accent")
    assert validation.extracted_characters([{"name": "Ana", "accent": {"x": 1}}])
    assert not validation.extracted_characters([{"name": "Ana", "accent": "faint French accent"}])
    assert validation.consolidated_profile({"name": "Ana", "accent": 3})


def test_a_note_without_an_accent_hashes_exactly_as_before():
    """The B1 checkpoint and every B2 page are keyed on this hash. If notes
    written before `accent` existed hashed differently now, upgrading would
    silently re-cluster every finished book."""
    def old_hash(notes):
        payload = sorted(
            (character_modeling._note_identity(n), n.get("character"), n.get("chapter"),
             tuple(n.get("aliases") or []), n.get("age"), n.get("sex"),
             n.get("voice_description"), n.get("evolving_traits"))
            for n in notes)
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()

    note = {"note_path": "/x/Chapter 1/Ana.md", "character": "Ana", "chapter": "1", "aliases": ["Ana"],
            "age": "30", "sex": "female", "voice_description": "warm", "evolving_traits": "grows"}
    assert character_modeling._hash_notes([note]) == old_hash([note]), \
        "the hash formula itself must be unchanged for a note with no accent"
    assert character_modeling._hash_notes([{**note, "accent": None}]) == character_modeling._hash_notes([note])
    assert character_modeling._hash_notes([{**note, "accent": "Welsh"}]) != character_modeling._hash_notes([note]), \
        "a new accent is new content and must invalidate"


def test_a_note_round_trips_its_accent():
    vault = _tmp()
    path = character_modeling.write_character_note(vault, BOOK, "1", {
        "name": "Ana", "aliases": ["Ana"], "age": "30", "sex": "female",
        "voice_description": "warm", "accent": "lilting Welsh", "evolving_traits": "grows"})
    assert character_modeling._parse_note(path)["accent"] == "lilting Welsh"
    path = character_modeling.write_character_note(vault, BOOK, "2", {
        "name": "Bo", "aliases": ["Bo"], "accent": "none"})
    assert character_modeling._parse_note(path)["accent"] is None


def test_the_fallback_merge_keeps_the_first_recorded_accent():
    notes = [{"character": "Ana", "aliases": [], "accent": None},
             {"character": "Ana", "aliases": [], "accent": "lilting Welsh"},
             {"character": "Ana", "aliases": [], "accent": "Welsh"}]
    assert character_modeling._naive_merge(notes)["accent"] == "lilting Welsh"
    assert character_modeling._naive_merge(notes[:1])["accent"] is None


# -- voice design ------------------------------------------------------------

def _qwen_fields(**over):
    return {"is_human": True, "age_bucket": "senior", "age_number": 81, "pitch": "low",
            "pitch_source": "default", "characteristics": ["husky"], "vocal_trait": None, **over}


def _cast(path: Path, characters: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(characters))
    return path


def test_enrichment_routes_each_character_and_keeps_qwen_fields_on_extend():
    """A character with no fields gets the full call (both halves); one
    enriched before Breeze gets the extend call, which must not move its Qwen
    fields -- they made a voice that already exists."""
    vault = _tmp()
    old = {"name": "Old Tom", "sex": "male", "voice_description": "creaky", **_qwen_fields(),
           "breeze": {"seed": 77}}
    new = {"name": "Ana", "sex": "female"}
    done = {"name": "Done", **_qwen_fields(), "breeze": {"design": "A calm voice.", "seed": 5}}
    path = _cast(vault / BOOK / "characters.json", [old, new, done])
    calls = []
    saved = (voice_enrichment.enrich_character, voice_enrichment.extend_character,
             voice_enrichment.resource_monitor.ensure_tts_not_loaded)
    voice_enrichment.resource_monitor.ensure_tts_not_loaded = lambda: None
    voice_enrichment.enrich_character = lambda c, **kw: calls.append(("full", c["name"])) or {
        **_qwen_fields(age_bucket="young_adult", age_number=25, pitch="slightly_high",
                       characteristics=["sweet"]),
        "breeze_design": "A young woman with a bright, clear voice."}
    voice_enrichment.extend_character = lambda c, **kw: calls.append(("extend", c["name"])) or {
        "accent": "broad Yorkshire", "breeze_design": "An old man with a creaky, husky voice and a broad Yorkshire accent."}
    try:
        result = voice_enrichment.enrich_cast(vault, BOOK, progress_callback=lambda e: None, workers=1)
    finally:
        (voice_enrichment.enrich_character, voice_enrichment.extend_character,
         voice_enrichment.resource_monitor.ensure_tts_not_loaded) = saved
    assert sorted(calls) == [("extend", "Old Tom"), ("full", "Ana")], calls
    assert result["enriched"] == 2 and result["already"] == 1, result
    tom, ana, untouched = json.loads(path.read_text())
    assert {k: tom[k] for k in _qwen_fields()} == _qwen_fields(), "extend moved a Qwen field"
    assert tom["accent"] == "broad Yorkshire"
    assert tom["breeze"] == {"seed": 77, "design": "An old man with a creaky, husky voice and a broad Yorkshire accent."}, \
        "a Breeze seed already on the character must survive"
    assert ana["age_bucket"] == "young_adult" and ana["breeze"]["design"].startswith("A young woman")
    assert "breeze_design" not in ana, "the raw response field is stored under `breeze`, not beside it"
    assert untouched == done


def test_extend_only_leaves_unenriched_characters_alone():
    vault = _tmp()
    path = _cast(vault / BOOK / "characters.json", [{"name": "Ana", "sex": "female"}])
    saved = voice_enrichment.resource_monitor.ensure_tts_not_loaded
    voice_enrichment.resource_monitor.ensure_tts_not_loaded = lambda: None
    try:
        result = voice_enrichment.enrich_cast(vault, BOOK, progress_callback=lambda e: None,
                                              workers=1, extend_only=True)
    finally:
        voice_enrichment.resource_monitor.ensure_tts_not_loaded = saved
    assert result["enriched"] == 0
    assert json.loads(path.read_text()) == [{"name": "Ana", "sex": "female"}]


# -- differentiation (Breeze only) --------------------------------------------

def _member(name, chapters, **over):
    return {"name": name, "sex": "male", "chapters_present": [str(i) for i in range(chapters)],
            **_qwen_fields(age_bucket="middle_aged", age_number=45, pitch="low"),
            "breeze": {"design": f"A man in his forties with a low voice ({name})."}, **over}


def test_only_crowded_groups_are_differentiated_and_their_lead_is_left_alone():
    cast = [
        {**_member("Narrator", 99)},                                   # never touched
        _member("Lead", 30),                                           # most prominent -> keeps its design
        _member("Second", 10, pitch="slightly_low"),                   # same pitch BAND as "low"
        _member("Scot", 20, accent="soft Scottish burr"),              # the text gives an accent
        _member("Extra", 5, voice_mode="archetype"),                   # voiced by an archetype
        _member("Done", 4, breeze={"design": "x.", "invented": {"design": "y."}}),
        _member("Alone", 8, sex="female"),                             # nobody sounds like her
        _member("Young", 8, age_bucket="young_adult"),
    ]
    plan = voice_enrichment.differentiation_plan(cast)
    assert len(plan) == 1, plan
    members, todo = plan[0]
    names = lambda idx: [cast[i]["name"] for i in idx]
    assert names(members) == ["Lead", "Scot", "Second", "Done"], names(members)
    assert names(todo) == ["Second"], "the lead, an accented member and a done one are not redone"
    # One plain member next to an accented one is not a crowd.
    assert voice_enrichment.differentiation_plan([_member("A", 3), _member("B", 2, accent="faint Irish lilt")]) == []


def test_a_differentiated_voice_is_stored_apart_from_the_evidence():
    vault = _tmp()
    cast = [_member("Lead", 30), _member("Bram", 10), _member("Cole", 5)]
    path = _cast(vault / BOOK / "characters.json", cast)
    seen = []
    def answer(prompt):
        seen.append(prompt)
        return voice_enrichment._validate_differentiate(json.dumps(
            {"accent": "faint Irish lilt" if "Bram" in prompt.split("VOICES ALREADY")[0] else None,
             "texture": "quick and clipped", "design": "A man in his forties, low, quick and clipped."}))
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: answer(prompt)
    try:
        result = voice_enrichment.differentiate_cast(path, BOOK, cast, progress_callback=lambda e: None, workers=1)
    finally:
        llm.chat_with_retry = saved
    assert result == {"differentiated": 2, "failed": []}, result
    lead, bram, cole = json.loads(path.read_text())
    assert "invented" not in lead["breeze"]
    assert bram["breeze"]["invented"]["accent"] == "faint Irish lilt"
    assert "accent" not in bram, "the top-level accent stays what the text says"
    assert bram["breeze"]["design"] == "A man in his forties with a low voice (Bram).", "evidence design kept"
    assert voice_enrichment.breeze_design_for(bram) == "A man in his forties, low, quick and clipped."
    # In order within the group: Cole's call sees Bram's NEW voice.
    assert "(accent: faint Irish lilt)" in seen[1] and "- Bram:" in seen[1], seen[1]
    assert cole["breeze"]["invented"]["among"] == ["Lead", "Bram"]


def test_a_differentiation_answer_must_add_something():
    v = voice_enrichment._validate_differentiate
    assert v(json.dumps({"accent": None, "texture": None, "design": "A voice."})) is None
    assert v(json.dumps({"accent": "none", "texture": "", "design": "A voice."})) is None
    assert v(json.dumps({"accent": None, "texture": "breathy", "design": ""})) is None
    assert v(json.dumps({"accent": None, "texture": " ".join(["x"] * 16), "design": "A voice."})) is None
    assert v(json.dumps({"accent": None, "texture": "breathy", "design": "A voice."}))["texture"] == "breathy"


def test_a_repeated_accent_in_the_group_is_refused_unless_shared_with_kin():
    v = voice_enrichment._validate_differentiate
    gaius = _member("Gaius", 9, breeze={"design": "x.", "invented": {"accent": "soft Received Pronunciation"}})
    volesus = _member("Volesus King", 9)
    answer = lambda **f: json.dumps({"texture": "gravelly", "design": "A deep voice.", **f})
    assert v(answer(accent="clear, formal RP"), [gaius]) is None, "a reworded repeat"
    assert v(answer(accent="crisp Received Pronunciation", same_origin_as="Gaius"), [gaius])["same_origin_as"] == "Gaius"
    assert v(answer(accent="soft Scottish burr"), [gaius])["accent"] == "soft Scottish burr"
    assert v(answer(accent="soft Scottish burr", same_origin_as="Volesus King"), [volesus]) is None, \
        "a brother of an unaccented voice gets none"
    assert v(answer(accent=None, same_origin_as="Volesus King"), [volesus])["accent"] is None
    assert v(answer(accent="RP", same_origin_as="Nobody"), [gaius]) is None, "an unknown name is no excuse"


def test_a_situational_voice_is_refused():
    assert validation.breeze_design("A deep voice that can shift between pride and shock.")
    assert validation.breeze_design("A deep voice, with a slight stammer when moved.")
    assert not validation.breeze_design("A deep, unhurried bass with a faint Irish lilt.")
    base = {**_qwen_fields(), "breeze_design": "A deep voice."}
    assert voice_enrichment._validate(json.dumps({**base, "vocal_trait": "He occasionally stammers."})) is None
    assert voice_enrichment._validate(json.dumps({**base, "vocal_trait": "He speaks with a faint lisp."}))


def test_an_age_override_is_a_reason_or_nothing():
    """The voice's age may differ from the profile's only with a stated reason
    (shown beside the age); an answer without the field still validates."""
    base = {**_qwen_fields(), "breeze_design": "A deep voice."}
    assert voice_enrichment._validate(json.dumps(base))["age_override"] is None
    assert voice_enrichment._validate(json.dumps({**base, "age_override": None}))["age_override"] is None
    reason = "  Captains a ship throughout the story although others call him boy. "
    assert voice_enrichment._validate(json.dumps({**base, "age_override": reason}))["age_override"] == reason.strip()
    assert voice_enrichment._validate(json.dumps({**base, "age_override": "  "})) is None
    assert voice_enrichment._validate(json.dumps({**base, "age_override": 45})) is None


def test_the_enrichment_prompt_keeps_past_lives_out_of_the_age():
    text = (ROOT / "AI Prompts" / "prompt_to_enrich_voice_profile").read_text()
    assert "Only the story's PRESENT counts" in text and "reincarnat" in text
    assert '"age_override"' in text


def test_a_new_evidence_design_drops_the_invented_one_built_on_the_old():
    c = {"breeze": {"design": "Old.", "seed": 3, "invented": {"design": "Old, Irish."}}}
    assert voice_enrichment._with_breeze_design(c, "Old.") == c["breeze"], "same design: keep it"
    assert voice_enrichment._with_breeze_design(c, "New.") == {"design": "New.", "seed": 3}


def test_a_design_must_be_a_short_description():
    assert validation.breeze_design("")
    assert validation.breeze_design(None)
    assert validation.breeze_design("word " * 200)
    assert not validation.breeze_design("A man in his forties with a warm baritone.")
    draft = voice_enrichment.draft_breeze_design({"sex": "male", **_qwen_fields(), "accent": "broad Yorkshire"})
    assert "81" in draft and "broad Yorkshire" in draft, draft
    # Fields the Qwen builder refuses fall back to the description, not a crash.
    odd = voice_enrichment.draft_breeze_design({**_qwen_fields(age_bucket="ancient"), "voice_description": "creaky"})
    assert odd == "creaky", odd


# -- direction ---------------------------------------------------------------

def test_the_qwen_script_hash_ignores_direction_and_the_breeze_one_does_not():
    """Filling directions into a script must not make every Qwen chapter's
    manifest shortcut miss -- but for Breeze the direction is the delivery."""
    lines = [{"speaker": "A", "text": "Hi.", "emotion": "joyful"}]
    directed = [{**lines[0], "direction": "Bright and quick."}]
    assert narration._script_content_hash(lines, "qwen") == narration._script_content_hash(directed, "qwen")
    assert narration._script_content_hash(lines, "breeze") != narration._script_content_hash(directed, "breeze")


def test_a_bad_direction_is_dropped_not_retried():
    lines = [{"speaker": "A", "text": "x", "direction": "word " * 60},
             {"speaker": "B", "text": "y", "direction": 5},
             {"speaker": "C", "text": "z", "direction": "Quietly."}]
    scene_chunking._drop_bad_directions(lines)
    assert "direction" not in lines[0] and "direction" not in lines[1]
    assert lines[2]["direction"] == "Quietly."


def test_a_draft_direction_reads_the_tags():
    assert breeze_extend.draft_direction({"sentence_emotions": ["neutral", "neutral"]}) == ""
    assert breeze_extend.draft_direction({"sentence_emotions": ["tense", "tense", "pensive"]}) == \
        "Tense and urgent, voice kept low, then thoughtful and unhurried."
    assert breeze_extend.draft_direction({"emotion": "furious"}) == "Furious, barely controlled."


def _script(vault: Path, label: str, lines: list) -> Path:
    path = breeze_extend.script_path(vault, BOOK, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lines))
    return path


def _with_model(answer_fn, check):
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: answer_fn(prompt)
    try:
        check()
    finally:
        llm.chat_with_retry = saved


def test_extending_a_script_writes_direction_and_nothing_else():
    vault = _tmp()
    lines = [{"speaker": "NARRATOR", "text": "Night fell.", "emotion": "neutral", "sentence_emotions": ["neutral"]},
             {"speaker": "ANA", "text": "Run!", "emotion": "fearful", "sentence_emotions": ["fearful"]},
             {"speaker": "BO", "text": "Why?", "emotion": "surprised", "sentence_emotions": ["surprised"]},
             {"speaker": "ANA", "text": "Already directed.", "emotion": "tense", "direction": "keep"}]
    path = _script(vault, "1", lines)

    def answer(prompt):
        # Line 0 answered, line 1 answered, line 2 skipped (keeps its draft),
        # plus an index the model was never shown and a rewrite attempt.
        assert "3." not in prompt.split("LINES:")[1], "an already-directed line was sent again"
        return [{"i": 0, "direction": ""}, {"i": 1, "direction": "A panicked shout.", "text": "CHANGED"},
                {"i": 99, "direction": "stray"}]

    def check():
        result = breeze_extend.extend_scripts(vault, BOOK, ["1"], workers=1)
        assert result["lines"] == 3 and result["drafted"] == 1, result
    _with_model(answer, check)
    after = json.loads(path.read_text())
    assert len(after) == len(lines)
    for before, now in zip(lines, after):
        assert {k: v for k, v in now.items() if k != "direction"} == \
               {k: v for k, v in before.items() if k != "direction"}, "only `direction` may change"
    assert [l["direction"] for l in after] == ["", "A panicked shout.", "Surprised, quick.", "keep"]
    assert breeze_extend.status(vault, BOOK, ["1"])["lines_missing"] == 0


def test_a_batch_with_no_usable_answer_is_left_for_the_next_run():
    """Writing every draft would mark the lines done and they would never be
    checked by the model."""
    vault = _tmp()
    path = _script(vault, "1", [{"speaker": "ANA", "text": "Run!", "emotion": "fearful"}])

    def check():
        result = breeze_extend.extend_scripts(vault, BOOK, ["1"], workers=1)
        assert result["lines"] == 0
    _with_model(lambda prompt: None, check)
    assert "direction" not in json.loads(path.read_text())[0]
    assert breeze_extend.status(vault, BOOK, ["1"])["lines_missing"] == 1


def test_a_line_rechunked_meanwhile_is_not_written():
    vault = _tmp()
    path = _script(vault, "1", [{"speaker": "ANA", "text": "Run!", "emotion": "fearful"}])

    def answer(prompt):
        path.write_text(json.dumps([{"speaker": "BO", "text": "Something else", "emotion": "neutral"}]))
        return [{"i": 0, "direction": "A panicked shout."}]

    _with_model(answer, lambda: breeze_extend.extend_scripts(vault, BOOK, ["1"], workers=1))
    assert "direction" not in json.loads(path.read_text())[0], "a direction landed on a line the model never saw"


# -- the Breeze-only rewrite layer -------------------------------------------

def test_breeze_rewrites_stack_on_the_shared_layer_and_reach_only_breeze():
    project = projects.create(_tmp(), "P")
    path = projects.llm_dir(project, BOOK) / "script" / "Chapter 1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps([
        {"speaker": "JOHN", "text": "Yes!", "emotion": "joyful"},
        {"speaker": "NARRATOR", "text": "he said, laughing.", "emotion": "neutral"}]))
    script_enhancement.add_prompt(project, BOOK, "Say aye instead of yes.")
    script_enhancement.add_prompt(project, BOOK, script_enhancement.VOCAL_EVENTS_PROMPT, scope="breeze")
    seen = {}

    def fake_batch(lines, batch, instruction, reasoning_effort, model, scope="both"):
        seen.setdefault("instructions", []).append(instruction)
        text = lines[0]["text"]
        after = "Aye!" if "aye" in instruction else f"(laugh) {text}"
        return {"0": {"base_sha": script_enhancement._text_sha(text), "before": text, "after": after,
                      "speaker": "JOHN"}}, None, []

    saved = script_enhancement._run_batch
    script_enhancement._run_batch = fake_batch
    try:
        script_enhancement.run_all(project, BOOK, ["1"])
        script_enhancement.accept(project, BOOK)
        script_enhancement.run_all(project, BOOK, ["1"], scope="breeze")
        script_enhancement.accept(project, BOOK, "breeze")
    finally:
        script_enhancement._run_batch = saved
    assert "aye" in seen["instructions"][0] and "Vocal events" not in seen["instructions"][0]
    assert "Vocal events" in seen["instructions"][1] and "aye" not in seen["instructions"][1], \
        "a run must use only its own layer's prompts"
    assert (projects.llm_dir(project, BOOK) / "script" / "patches" / "breeze" / "accepted" / "Chapter 1.json").is_file()

    import os
    saved_env = os.environ.get("AUDIOBOOK_PROJECT")
    os.environ["AUDIOBOOK_PROJECT"] = str(project)
    try:
        assert narration._read_script(project, BOOK, "1", "qwen")[0]["text"] == "Aye!", \
            "Qwen must never see the Breeze layer -- it would read '(laugh)' out loud"
        assert narration._read_script(project, BOOK, "1", "breeze")[0]["text"] == "(laugh) Aye!", \
            "the Breeze layer is computed on, and applied over, the shared rewrite"
        assert script_enhancement.status(project, BOOK, ["1"])["breeze"]["accepted"]["lines"] == 1
    finally:
        os.environ.pop("AUDIOBOOK_PROJECT", None) if saved_env is None else \
            os.environ.__setitem__("AUDIOBOOK_PROJECT", saved_env)


def test_a_batch_sees_its_neighbours_but_cannot_edit_them():
    """Batches do not overlap: "he said, laughing" as the last line of one and
    the line it describes as the first of the next were invisible to each
    other. Each batch now shows CONTEXT_LINES either side, read only."""
    lines = [{"speaker": "NARRATOR", "text": f"line {i}"} for i in range(10)]
    lines[3]["text"] = "he said, laughing."
    seen = []

    def answer(prompt):
        seen.append(prompt)
        return [{"i": 3, "text": "(laugh) hijacked"}, {"i": 4, "text": "(laugh) Yes!"}]
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: answer(prompt)
    try:
        changes, refusal, _ = script_enhancement._run_batch(lines, [4, 5, 6], "vocal events", "none", None)
    finally:
        llm.chat_with_retry = saved
    assert "3. [NARRATOR] he said, laughing." in seen[-1] and "CONTEXT before" in seen[-1], seen[-1]
    assert "7. [NARRATOR] line 7" in seen[-1] and "CONTEXT after" in seen[-1]
    assert set(changes) == {"4"}, f"a context line was edited: {changes}"


def test_a_breeze_edit_adding_an_unknown_event_is_dropped():
    """Breeze voices whatever is in parentheses as an event; one it has no
    working sound for -- "(amused)", "(sobs)" -- must never reach it."""
    lines = [{"speaker": "JOHN", "text": "Yes!"}, {"speaker": "JOHN", "text": "No."},
             {"speaker": "JOHN", "text": "Fine (they said so)."}, {"speaker": "JOHN", "text": "Well."}]
    answer = [{"i": 0, "text": "(laugh) Yes!"}, {"i": 1, "text": "(amused) No."},
              {"i": 2, "text": "Fine (they said so). (Sigh)"}, {"i": 3, "text": "(sobs) Well."}]
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: answer
    try:
        breeze, _, _ = script_enhancement._run_batch(lines, [0, 1, 2, 3], "x", "none", None, scope="breeze")
        both, _, _ = script_enhancement._run_batch(lines, [0, 1, 2, 3], "x", "none", None, scope="both")
    finally:
        llm.chat_with_retry = saved
    assert set(breeze) == {"0", "2"}, breeze     # the book's own "(they said so)" is not the edit's
    assert set(both) == {"0", "1", "2", "3"}, "the guard is for the Breeze layer only"


def test_prompts_saved_before_scopes_reach_every_narration():
    assert script_enhancement.prompt_scope({"text": "x"}) == "both"
    assert script_enhancement.prompt_scope({"text": "x", "scope": "breeze"}) == "breeze"
    assert script_enhancement.prompt_scope({"text": "x", "scope": "garbage"}) == "both"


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

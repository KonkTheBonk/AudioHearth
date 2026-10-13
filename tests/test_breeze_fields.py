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


def test_enrichment_runs_the_prompt_of_the_projects_engine():
    """Each engine has its own prompt (2026-10-09): a Qwen project resolves the
    Qwen fields and never touches a Breeze design; a Breeze project casts the
    characters whose Breeze design is missing or older than the current
    version, and never touches a Qwen field."""
    import breeze_casting
    current = {"design": "Female, mid-20s. A bright, quick voice. Earnest manner. Apprentice.",
               "design_version": breeze_casting.CAST_VERSION, "seed": 5}
    old = {"name": "Old Tom", "sex": "male", "age": "elderly", "voice_description": "creaky", **_qwen_fields(),
           "breeze": {"design": "An old man with a creaky voice.", "seed": 77}}
    new = {"name": "Ana", "sex": "female"}
    done = {"name": "Done", "sex": "female", **_qwen_fields(), "breeze": current}
    saved = (voice_enrichment.enrich_character, breeze_casting.cast_character, audio_backend.active,
             voice_enrichment.resource_monitor.ensure_tts_not_loaded)
    voice_enrichment.resource_monitor.ensure_tts_not_loaded = lambda: None
    calls = []
    voice_enrichment.enrich_character = lambda c, **kw: calls.append(("qwen", c["name"])) or {
        **_qwen_fields(age_bucket="young_adult", age_number=25, pitch="slightly_high", characteristics=["sweet"]),
        "age_override": None}
    def cast(c, others, *a, **kw):
        calls.append(("breeze", c["name"]))
        return {"is_human": True, "sex": c.get("sex") or "unknown", "age": "late 60s", "age_bucket": "senior",
                "age_number": 68, "age_override": None, "accent": None, "accent_invented": False,
                "same_origin_as": None, "timbre": ["creaky"], "pitch": "low", "pace": None, "energy": None,
                "manner": ["gruff"], "role": "village elder", "design": "Male, late 60s. A low, creaky voice. Gruff manner. Village elder."}
    breeze_casting.cast_character = cast
    try:
        vault = _tmp()
        path = _cast(vault / BOOK / "characters.json", [old, new, done])
        audio_backend.active = lambda *a, **k: "qwen"
        voice_enrichment.enrich_cast(vault, BOOK, progress_callback=lambda e: None, workers=1)
        assert calls == [("qwen", "Ana")], calls
        tom, ana, untouched = json.loads(path.read_text())
        assert tom["breeze"] == old["breeze"] and "breeze" not in ana and untouched == done

        calls.clear()
        audio_backend.active = lambda *a, **k: "breeze"
        voice_enrichment.enrich_cast(vault, BOOK, progress_callback=lambda e: None, workers=1)
        assert sorted(calls) == [("breeze", "Ana"), ("breeze", "Old Tom")], calls
        tom, ana, untouched = json.loads(path.read_text())
        assert {k: tom[k] for k in _qwen_fields()} == _qwen_fields(), "casting moved a Qwen field"
        assert tom["breeze"]["seed"] == 77 and tom["breeze"]["design_version"] == breeze_casting.CAST_VERSION
        assert tom["breeze"]["profile"]["role"] == "village elder" and untouched == done
    finally:
        (voice_enrichment.enrich_character, breeze_casting.cast_character, audio_backend.active,
         voice_enrichment.resource_monitor.ensure_tts_not_loaded) = saved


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


def test_an_age_text_states_a_bucket_only_when_it_plainly_does():
    """Yula (2026-10-09): identity "twenty-something-year-old", enriched as
    middle_aged / 42 with no reason. Vague or address-like ages state none."""
    states = __import__("voice_instruct").age_bucket_of
    for text, bucket in [("twenty-something-year-old", "young_adult"), ("in her early twenties", "young_adult"),
                         ("around 40", "middle_aged"), ("late thirties", "middle_aged"), ("early thirties", "young_adult"),
                         ("in her 60s", "senior"), ("elderly", "senior"), ("middle-aged", "middle_aged"),
                         ("sixteen", "teenager"), ("a teenager", "teenager"), ("an eight-year-old girl", "child"),
                         ("child", "child")]:
        assert states(text) == bucket, (text, states(text))
    for text in ("unknown", "adult", "young", "kid", "middle-aged or elderly", "early teens (12-16)",
                 "5000 years old", "over 1,000 years", None, ""):
        assert states(text) is None, (text, states(text))


def test_enrichment_must_follow_a_stated_age_or_say_why_not():
    base = {**_qwen_fields(age_bucket="middle_aged", age_number=42), "breeze_design": "A woman in her early forties."}
    assert voice_enrichment._validate(json.dumps(base), "young_adult") is None, "ignored the age, no reason: retry"
    assert voice_enrichment._validate(json.dumps({**base, "age_override": "Runs the guild's logistics for years."}), "young_adult")
    assert voice_enrichment._validate(json.dumps({**base, "age_bucket": "young_adult", "age_number": 24}), "young_adult")
    assert voice_enrichment._validate(json.dumps(base)), "no stated bucket: as before"
    prompts = []
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: prompts.append(prompt) or {}
    try:
        voice_enrichment.enrich_character({"name": "Yula", "sex": "female", "age": "twenty-something-year-old"})
    finally:
        llm.chat_with_retry = saved
    assert "age: twenty-something-year-old (age_bucket young_adult)" in prompts[0]


def test_enriched_fields_are_redone_when_the_identity_they_came_from_changed():
    yula = {"name": "Yula", "sex": "female", "age": "twenty-something-year-old",
            **_qwen_fields(age_bucket="middle_aged", age_number=42)}
    assert voice_enrichment.enriched_age_is_stale(yula), "enriched before the basis was recorded, contradicts its age"
    assert not voice_enrichment.enriched_age_is_stale({**yula, "age_override": "Runs the guild for decades."})
    assert not voice_enrichment.enriched_age_is_stale({**yula, "age": "adult"}), "a vague age is the model's call"
    basis = {"enriched_from": {"age": "twenty-something-year-old", "sex": "female"}}
    assert not voice_enrichment.enriched_age_is_stale({**yula, **basis}), "the recorded basis is what counts"
    assert voice_enrichment.enriched_age_is_stale({**yula, **basis, "age": "around 50"}), "re-extraction changed the age"
    assert voice_enrichment.enriched_age_is_stale({**yula, **basis, "sex": "male"})

    vault = _tmp()
    ok = {"name": "Ok", "sex": "female", "age": "elderly", **_qwen_fields(), "breeze": {"design": "An old voice.", "seed": 9}}
    path = _cast(vault / BOOK / "characters.json", [{**yula, "breeze": {"design": "A woman in her early forties.", "seed": 4}}, ok])
    calls = []
    saved = (voice_enrichment.enrich_character, voice_enrichment.resource_monitor.ensure_tts_not_loaded)
    voice_enrichment.resource_monitor.ensure_tts_not_loaded = lambda: None
    voice_enrichment.enrich_character = lambda c, **kw: calls.append(c["name"]) or {
        **_qwen_fields(age_bucket="young_adult", age_number=26, pitch="slightly_high", characteristics=["crisp"]),
        "breeze_design": "A woman in her mid-twenties with a sharp, crisp voice.", "age_override": None}
    active, audio_backend.active = audio_backend.active, lambda *a, **k: "qwen"   # never the loaded project's
    try:
        voice_enrichment.enrich_cast(vault, BOOK, progress_callback=lambda e: None, workers=1)
    finally:
        voice_enrichment.enrich_character, voice_enrichment.resource_monitor.ensure_tts_not_loaded = saved
        audio_backend.active = active
    assert calls == ["Yula"], calls
    redone, untouched = json.loads(path.read_text())
    assert (redone["age_bucket"], redone["age_number"]) == ("young_adult", 26)
    assert redone["enriched_from"] == {"age": "twenty-something-year-old", "sex": "female"}
    assert redone["breeze"] == {"design": "A woman in her early forties.", "seed": 4}, \
        "a Qwen project's enrichment never touches the Breeze casting"
    assert untouched == ok


def test_the_enrichment_prompt_keeps_past_lives_out_of_the_age():
    text = (ROOT / "AI Prompts" / "prompt_to_enrich_voice_profile").read_text()
    assert "Only the story's PRESENT counts" in text and "reincarnat" in text
    assert '"age_override"' in text


def test_a_design_must_be_a_short_description():
    assert validation.breeze_design("")
    assert validation.breeze_design(None)
    assert validation.breeze_design("word " * 200)
    assert not validation.breeze_design("A man in his forties with a warm baritone.")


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
    assert breeze_extend.draft_direction({"sentence_emotions": ["neutral", "neutral"]}) == "Natural and unhurried.", \
        "an all-neutral line still gets a direction"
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
    lines = [{"speaker": "NARRATOR", "text": "Night fell.", "emotion": "neutral", "sentence_emotions": ["neutral"],
              "direction": ""},                       # older chunking's "nothing to direct" counts as missing
             {"speaker": "ANA", "text": "Run!", "emotion": "fearful", "sentence_emotions": ["fearful"]},
             {"speaker": "BO", "text": "Why?", "emotion": "surprised", "sentence_emotions": ["surprised"]},
             {"speaker": "ANA", "text": "Already directed.", "emotion": "tense", "direction": "keep"}]
    path = _script(vault, "1", lines)

    def answer(prompt):
        # Line 0 answered "" (refused: keeps its draft), line 1 answered, line 2
        # skipped (keeps its draft), plus an index the model was never shown
        # and a rewrite attempt.
        shown = prompt.split("LINES:")[1]
        assert "0. [NARRATOR]" in shown, "a line with direction \"\" was not sent"
        assert "3." not in shown, "an already-directed line was sent again"
        return [{"i": 0, "direction": ""}, {"i": 1, "direction": "A panicked shout.", "text": "CHANGED"},
                {"i": 99, "direction": "stray"}]

    def check():
        result = breeze_extend.extend_scripts(vault, BOOK, ["1"], workers=1)
        assert result["lines"] == 3 and result["drafted"] == 2, result
    _with_model(answer, check)
    after = json.loads(path.read_text())
    assert len(after) == len(lines)
    for before, now in zip(lines, after):
        assert {k: v for k, v in now.items() if k != "direction"} == \
               {k: v for k, v in before.items() if k != "direction"}, "only `direction` may change"
    assert [l["direction"] for l in after] == ["Natural and unhurried.", "A panicked shout.", "Surprised, quick.", "keep"]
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

    def fake_batch(lines, batch, instruction, reasoning_effort, model, scope="both", **_):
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
        changes, refusal, _ = script_enhancement._run_batch(lines, [4, 5, 6], "vocal events", "none", None,
                                                             scope="breeze")
    finally:
        llm.chat_with_retry = saved
    assert "3. [NARRATOR] he said, laughing." in seen[-1] and "CONTEXT before" in seen[-1], seen[-1]
    assert "7. [NARRATOR] line 7" in seen[-1] and "CONTEXT after" in seen[-1]
    assert set(changes) == {"4"}, f"a context line was edited: {changes}"


def test_an_edit_adding_an_unknown_event_is_refused():
    """Breeze voices whatever is in parentheses as an event; one it has no
    working sound for -- "(amused)", "(sobs)" -- must never reach it. The
    shared layer refuses every added bracket: Qwen reads it aloud, and Breeze
    reads the shared layer too (2026-10-13, rewrite guard 1)."""
    lines = [{"speaker": "JOHN", "text": "Yes!"}, {"speaker": "JOHN", "text": "No."},
             {"speaker": "JOHN", "text": "Fine (they said so)."}, {"speaker": "JOHN", "text": "Well."}]
    answer = [{"i": 0, "text": "(laugh) Yes!"}, {"i": 1, "text": "(amused) No."},
              {"i": 2, "text": "Fine (they said so). (Sigh)"}, {"i": 3, "text": "(sobs) Well."}]
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: answer
    try:
        breeze, _, breeze_rejected = script_enhancement._run_batch(lines, [0, 1, 2, 3], "x", "none", None, scope="breeze")
        both, _, both_rejected = script_enhancement._run_batch(lines, [0, 1, 2, 3], "x", "none", None, scope="both")
    finally:
        llm.chat_with_retry = saved
    assert set(breeze) == {"0", "2"}, breeze     # the book's own "(they said so)" is not the edit's
    assert sorted(r["index"] for r in breeze_rejected) == [1, 3], "refused and counted, not silently dropped"
    assert "(amused)" in breeze_rejected[0]["problem"], breeze_rejected
    assert both == {} and len(both_rejected) == 4, both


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

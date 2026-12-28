"""The vocal-events pass: Breeze sounds put exactly where the model said, never
anywhere else, never too many, never seen by Qwen.

    .venv/bin/python tests/test_vocal_events.py

No LLM: the model's answers are stubbed.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
# Hermetic: never the user's loaded project (see tests/test_voice_packs.py).
import os as _os  # noqa: E402
_os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import llm                  # noqa: E402
import narration            # noqa: E402
import script_enhancement   # noqa: E402
import vocal_events as ve   # noqa: E402

BOOK = "Book"


def _line(speaker, text):
    return {"speaker": speaker, "text": text, "emotion": "neutral", "sentence_emotions": ["neutral"]}


def _vault(lines) -> Path:
    vault = Path(tempfile.mkdtemp())
    path = vault / BOOK / "script" / "Chapter 1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(lines), encoding="utf-8")
    return vault


def test_a_tag_goes_exactly_before_the_quoted_words_or_nowhere():
    assert ve.insert("Yes. I suppose so.", "(sigh)", "I suppose so.") == "Yes. (sigh) I suppose so."
    assert ve.insert("Yes!", "(laugh)", "") == "(laugh) Yes!"
    assert ve.insert("Yes!", "(laugh)", "Yes!") == "(laugh) Yes!"
    assert ve.insert("“Well, fine.”", "(sigh)", "Well") == "“(sigh) Well, fine.”"
    assert ve.insert("Yes. I suppose so.", "(sigh)", "I guess") is None, "words not in the line: dropped"
    # Inside a word is not a boundary: "so" in "also" must not be matched.
    assert ve.insert("I also know so.", "(sigh)", "so.") == "I also know (sigh) so."


def test_only_usable_answers_survive():
    lines = [_line("NARRATOR", "he said, laughing."), _line("JOHN", "Yes!"),
             _line("JOHN", "(laugh) Again!"), _line("ANNA", "Fine."), _line("ANNA", "Go.")]
    answers = [
        {"i": 0, "tag": "(laugh)", "before": "", "source": "narration"},       # narrator line
        {"i": 1, "tag": "(laugh)", "before": "", "source": "narration", "strength": 3},
        {"i": 1, "tag": "(sigh)", "before": ""},                               # second on one line
        {"i": 2, "tag": "(sigh)", "before": ""},                               # already has one
        {"i": 3, "tag": "(amused)", "before": ""},                             # not an event
        {"i": 4, "tag": "(SIGH)", "before": "Gone"},                           # words not there
        {"i": 9, "tag": "(sigh)", "before": ""},                               # outside the batch
    ]
    got = ve.candidates(lines, [0, 1, 2, 3, 4], answers)
    assert [(c["i"], c["tag"], c["after"]) for c in got] == [(1, "(laugh)", "(laugh) Yes!")], got


def test_implied_events_are_capped_and_spaced_narration_ones_are_not():
    lines = [_line("JOHN" if i % 2 else "ANNA", f"Line {i}.") for i in range(30)]   # 30 dialogue lines
    found = [{"i": i, "tag": "(sigh)", "source": "implied", "strength": 3 if i == 9 else 1, "after": "x"}
             for i in range(30)]
    found += [{"i": 0, "tag": "(laugh)", "source": "narration", "strength": 3, "after": "x"},
              {"i": 2, "tag": "(laugh)", "source": "narration", "strength": 3, "after": "x"}]
    found = [c for c in found if not (c["source"] == "implied" and c["i"] in (0, 2))]
    chosen = ve.select(lines, found)
    narr = [c["i"] for c in chosen if c["source"] == "narration"]
    implied = [c["i"] for c in chosen if c["source"] == "implied"]
    assert narr == [0, 2], "narration events are never capped"
    assert len(implied) == 30 // ve.IMPLIED_PER_DIALOGUE_LINES, implied
    assert 9 in implied, "the strongest implied moment is kept first"
    for i in implied:
        same = [j for j in range(30) if lines[j]["speaker"] == lines[i]["speaker"]]
        k = same.index(i)
        neighbours = same[max(0, k - 1):k] + same[k + 1:k + 2]
        assert not any(j in narr + [x for x in implied if x != i] for j in neighbours), (i, chosen)


def test_a_narration_claim_the_narration_does_not_make_is_counted_as_implied():
    """Zenith: 32 of 111 "narration" events had no such sound nearby, and
    narration events skip the cap."""
    lines = [_line("NARRATOR", "the man praised loudly."), _line("JOHN", "Oho!"),
             _line("NARRATOR", "Anna sighed heavily."), _line("ANNA", "Fine.")]
    got = ve.candidates(lines, [0, 1, 2, 3], [
        {"i": 1, "tag": "(laugh)", "before": "", "source": "narration", "strength": 3},
        {"i": 3, "tag": "(sigh)", "before": "", "source": "narration", "strength": 3}])
    assert [(c["i"], c["source"]) for c in got] == [(1, "implied"), (3, "narration")], got


def test_a_speaker_gets_each_implied_sound_once_per_chapter():
    lines = [_line("JOHN", f"Line {i}.") if i % 3 == 0 else _line("ANNA", f"Line {i}.") for i in range(60)]
    found = [{"i": i, "tag": "(sigh)", "source": "implied", "strength": 2, "after": "x"} for i in (0, 9, 18, 27)]
    found.append({"i": 36, "tag": "(chuckles)", "source": "implied", "strength": 1, "after": "x"})
    chosen = ve.select(lines, found)
    assert [(c["i"], c["tag"]) for c in chosen] == [(0, "(sigh)"), (36, "(chuckles)")], chosen


def test_humming_is_not_added_to_a_line_that_already_hums():
    lines = [_line("NARRATOR", "Marcus hummed."), _line("MARCUS", "Hm. My last question, then."),
             _line("NARRATOR", "She hummed a tune."), _line("ANNA", "La la, lovely day.")]
    got = ve.candidates(lines, [0, 1, 2, 3], [
        {"i": 1, "tag": "(humming)", "before": "", "source": "narration"},
        {"i": 3, "tag": "(humming)", "before": "", "source": "narration"}])
    assert [c["i"] for c in got] == [3], got


def test_the_model_is_told_a_number_not_just_rare():
    lines = [_line("JOHN", f"Line {i}.") for i in range(60)]
    prompt = ve._prompt(lines, list(range(60)))
    assert "at most 4 \"implied\"" in prompt and "(laugh) -- laughing" in prompt, prompt[:1500]
    assert ve.budget([_line("NARRATOR", "x")] * 5, list(range(5))) == 0


def test_the_layer_reaches_breeze_only_and_goes_stale_when_the_text_changes():
    lines = [_line("NARRATOR", "He laughed."), _line("JOHN", "Yes!"), _line("ANNA", "Fine.")]
    vault = _vault(lines)
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda *a, **k: [{"i": 1, "tag": "(laugh)", "before": "", "source": "narration",
                                           "strength": 3}]
    try:
        result = ve.run(vault, BOOK, ["1"], workers=1)
    finally:
        llm.chat_with_retry = saved
    assert result["events"] == 1 and result["chapters"] == 1, result
    assert narration._read_script(vault, BOOK, "1", "breeze")[1]["text"] == "(laugh) Yes!"
    assert narration._read_script(vault, BOOK, "1", "qwen")[1]["text"] == "Yes!", "Qwen must never see it"
    assert ve.chapter_status(vault, BOOK, "1") == "done"

    # The line changes underneath (a rewrite accepted): the event is refused,
    # not put on whatever the line now says, and that line is due again.
    lines[1]["text"] = "No!"
    (vault / BOOK / "script" / "Chapter 1.json").write_text(json.dumps(lines), encoding="utf-8")
    assert narration._read_script(vault, BOOK, "1", "breeze")[1]["text"] == "No!"
    assert ve.chapter_status(vault, BOOK, "1") == "reworded"
    # Re-chunked (another line count): the whole chapter is redone.
    (vault / BOOK / "script" / "Chapter 1.json").write_text(json.dumps(lines + [_line("JOHN", "More.")]),
                                                           encoding="utf-8")
    assert ve.chapter_status(vault, BOOK, "1") == "stale"


def test_a_chapter_with_a_failed_batch_is_not_written():
    vault = _vault([_line("JOHN", "Yes!")])
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda *a, **k: None
    try:
        result = ve.run(vault, BOOK, ["1"], workers=1)
    finally:
        llm.chat_with_retry = saved
    assert result["failed"] == ["1"] and result["chapters"] == 0, result
    assert ve.chapter_status(vault, BOOK, "1") == "missing", "a failed chapter must be retried, not marked done"


def _accept(vault, scope, label, index, before, after, speaker):
    path = script_enhancement._patch_file(vault, BOOK, "accepted", label, scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"base_sha": script_enhancement._text_sha(before), "before": before, "after": after, "speaker": speaker}
    path.write_text(json.dumps({"label": label, "changes": {str(index): entry}}), encoding="utf-8")


def test_the_review_view_shows_what_breeze_reads_and_which_layer_did_it():
    """The Vocal events tab's chapter diff (2026-10-13): the user hears noise at
    the end of some Breeze clips since events were added and had no way to see
    what the script had become. Every layer, as narration applies it."""
    lines = [_line("NARRATOR", "He laughed."), _line("JOHN", "Yes!"), _line("ANNA", "Fine, then."),
             _line("NARRATOR", "Silence.")]
    vault = _vault(lines)
    _accept(vault, "both", "1", 3, "Silence.", "Silence fell.", "NARRATOR")
    _accept(vault, "breeze", "1", 2, "Fine, then.", "Fine, then. (sigh)", "ANNA")
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda *a, **k: [{"i": 1, "tag": "(laugh)", "before": "", "source": "narration",
                                           "strength": 3}]
    try:
        ve.run(vault, BOOK, ["1"], workers=1)
    finally:
        llm.chat_with_retry = saved

    diff = ve.chapter_diff(vault, BOOK, "1")
    rows = {r["index"]: r for r in diff["rows"]}
    assert sorted(rows) == [1, 2, 3] and diff["stale"] == 0, diff
    assert rows[1]["before"] == "Yes!" and rows[1]["after"] == "(laugh) Yes!" and rows[1]["layers"] == ["event"]
    assert rows[1]["event"] == {"tag": "(laugh)", "source": "narration", "strength": 3}
    assert rows[2]["layers"] == ["breeze rewrite"] and rows[2]["at_end"] and "event" not in rows[2]
    assert rows[3]["layers"] == ["rewrite"] and not rows[1]["at_end"]
    assert [r["after"] for r in diff["rows"]] == [narration._read_script(vault, BOOK, "1", "breeze")[i]["text"]
                                                  for i in (1, 2, 3)], "exactly what narration reads"

    [chapter] = ve.chapters(vault, BOOK, ["1"])
    assert chapter == {"label": "1", "status": "done", "events": 1, "implied": 0, "reworded": 0, "at_end": 1}, chapter
    status = ve.status(vault, BOOK, ["1", "2"])
    assert (status["done"], status["missing"], status["events"]) == (1, 1, 1), status
    assert [c["label"] for c in status["chapters"]] == ["1", "2"]

    # The line under an event changes: the event is no longer narrated, and the
    # view says so instead of showing it.
    lines[1]["text"] = "No!"
    (vault / BOOK / "script" / "Chapter 1.json").write_text(json.dumps(lines), encoding="utf-8")
    diff = ve.chapter_diff(vault, BOOK, "1")
    assert 1 not in {r["index"] for r in diff["rows"]} and diff["stale"] == 1, diff
    row = ve.chapters(vault, BOOK, ["1"])[0]
    assert (row["status"], row["reworded"], row["events"]) == ("reworded", 1, 0), row


def test_a_sound_at_the_end_of_a_line():
    assert ve.ends_on_event("Fine. (sigh)") and ve.ends_on_event("“Fine. (Sigh)”") and ve.ends_on_event("Go (laugh)!")
    assert not ve.ends_on_event("(sigh) Fine.") and not ve.ends_on_event("Fine (see page 3)")
    assert not ve.ends_on_event("") and not ve.ends_on_event(None)


def _stub(answer_for):
    """llm.chat_with_retry answering from `answer_for(prompt)`; records prompts."""
    asked = []

    def chat(prompt, *a, **k):
        asked.append(prompt)
        return answer_for(prompt)
    return chat, asked


def _run(vault, answer_for, **kw):
    saved = llm.chat_with_retry
    llm.chat_with_retry, asked = _stub(answer_for)
    try:
        return ve.run(vault, BOOK, ["1"], workers=1, **kw), asked
    finally:
        llm.chat_with_retry = saved


def _layer(vault):
    return script_enhancement.read_events_layer(vault, BOOK, "1")


def test_a_rewrite_afterwards_asks_again_about_its_lines_only():
    """Reluctantly Isekai'd (2026-10-15): rewrites accepted after the events made
    26 chapters "changed since" -- one changed line redid a whole chapter and
    re-picked every implied event. Now only the reworded line is asked about;
    every other event stays exactly as it was."""
    lines = [_line("JOHN" if i % 2 else "ANNA", f"Line number {i}.") for i in range(200)]
    vault = _vault(lines)
    events = {11: "(sigh)", 150: "(laugh)"}
    _run(vault, lambda prompt: [{"i": i, "tag": t, "before": "", "source": "implied", "strength": 3}
                                for i, t in events.items() if f"\n{i}. [" in "\n" + prompt])
    before = _layer(vault)
    assert sorted(before["changes"]) == ["11", "150"], before["changes"].keys()
    assert len(before["line_shas"]) == 200 and before["density"] == before["asked"] == "normal"

    _accept(vault, "both", "1", 100, "Line number 100.", "Line one hundred, reworded.", "ANNA")
    state = ve._state(vault, BOOK, "1", "normal")
    assert (state["status"], state["changed"]) == ("reworded", [100]), state["status"]
    assert [e["i"] for e in state["kept"]] == [11, 150]

    result, asked = _run(vault, lambda prompt: [{"i": 100, "tag": "(gasps)", "before": "", "source": "implied",
                                                 "strength": 3}])
    assert len(asked) == 1 and "100. [ANNA]" in asked[0] and "11. [" not in asked[0], "one small window"
    after = _layer(vault)
    assert sorted(after["changes"], key=int) == ["11", "100", "150"], after["changes"].keys()
    assert all(after["changes"][k] == before["changes"][k] for k in ("11", "150")), "kept exactly"
    assert ve.chapter_status(vault, BOOK, "1") == "done"


def test_a_layer_from_before_line_hashes():
    """The layers on disk on 2026-10-15 carry only the chapter's hash: the lines
    a rewrite touched are asked again; an event that no longer fits a line no
    rewrite touched means the script changed under it -- whole chapter."""
    lines = [_line("JOHN" if i % 2 else "ANNA", f"Line number {i}.") for i in range(40)]
    vault = _vault(lines)
    _run(vault, lambda prompt: [{"i": 5, "tag": "(sigh)", "before": "", "source": "implied", "strength": 3}])
    layer = _layer(vault)
    for key in ("line_shas", "density", "asked"):
        layer.pop(key)
    path = script_enhancement.events_layer_file(vault, BOOK, "1")
    path.write_text(json.dumps(layer), encoding="utf-8")
    assert ve.chapter_status(vault, BOOK, "1") == "done"
    _accept(vault, "both", "1", 20, "Line number 20.", "Line twenty, reworded.", "ANNA")
    state = ve._state(vault, BOOK, "1", "normal")
    assert (state["status"], state["changed"], [e["i"] for e in state["kept"]]) == ("reworded", [20], [5]), state
    # A later pass RETRACTED an edit the events were placed on: the line is back
    # to the script's words, no rewrite touches it, its event no longer fits.
    # Still a reworded line, not a re-chunk (Reluctantly Isekai'd, 4 chapters).
    lines[5]["text"] = "Line five, as the script had it."
    (vault / BOOK / "script" / "Chapter 1.json").write_text(json.dumps(lines), encoding="utf-8")
    state = ve._state(vault, BOOK, "1", "normal")
    assert (state["status"], state["changed"], state["kept"]) == ("reworded", [5, 20], []), state

    # Re-chunked: most of its events (2+) no longer fit -- the whole chapter.
    vault = _vault(lines)
    _run(vault, lambda prompt: [{"i": i, "tag": "(sigh)", "before": "", "source": "implied", "strength": 3}
                                for i in (5, 30)])
    layer = _layer(vault)
    layer.pop("line_shas")
    script_enhancement.events_layer_file(vault, BOOK, "1").write_text(json.dumps(layer), encoding="utf-8")
    shifted = [_line("NARRATOR", "A new opening.")] + lines[:-1]
    (vault / BOOK / "script" / "Chapter 1.json").write_text(json.dumps(shifted), encoding="utf-8")
    assert ve.chapter_status(vault, BOOK, "1") == "stale"


def test_density_down_is_a_re_pick_and_up_asks_again_keeping_what_is_there():
    lines = [_line("JOHN" if i % 2 else "ANNA", f"Line number {i}.") for i in range(60)]
    vault = _vault(lines)
    proposals = [{"i": i, "tag": t, "before": "", "source": "implied", "strength": s}
                 for i, t, s in ((1, "(sigh)", 3), (20, "(laugh)", 2), (41, "(gasps)", 1), (50, "(scoffs)", 1))]
    _run(vault, lambda prompt: proposals)
    assert sorted(_layer(vault)["changes"], key=int) == ["1", "20", "41", "50"]   # 60 // 15 = 4

    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model call"))
    try:
        r = ve.set_density(vault, BOOK, ["1"], "few")                              # 60 // 30 = 2
        assert (r["reselected"], r["need_run"]) == (1, 0), r
        assert sorted(_layer(vault)["changes"], key=int) == ["1", "20"], "the strongest kept"
        r = ve.set_density(vault, BOOK, ["1"], "normal")                           # back up to what was asked
        assert sorted(_layer(vault)["changes"], key=int) == ["1", "20", "41", "50"], r
        assert ve.density_of(vault) == "normal"
    finally:
        llm.chat_with_retry = saved

    r = ve.set_density(vault, BOOK, ["1"], "extreme")
    assert r["need_run"] == 1 and ve.chapter_status(vault, BOOK, "1") == "below", r
    before = _layer(vault)["changes"]
    _, asked = _run(vault, lambda prompt: [{"i": 30, "tag": "(sigh)", "before": "", "source": "implied",
                                            "strength": 2}])
    assert len(asked) == 1 and 'at most 15 "implied"' in asked[0], "asked at the new density: 60 lines // 4"
    after = _layer(vault)
    assert all(after["changes"][k] == v for k, v in before.items()) and "30" in after["changes"], after["changes"]
    assert after["asked"] == after["density"] == "extreme"


def test_remove_all_takes_both_kinds_and_nothing_else():
    """"Off" keeps the events the text names; this takes those too. The
    accepted rewrite underneath stays, and the choice is remembered until the
    pass runs again."""
    lines = [_line("NARRATOR", "He laughed."), _line("JOHN", "Yes!"), _line("ANNA", "Fine."), _line("JOHN", "Good.")]
    vault = _vault(lines)
    _accept(vault, "both", "1", 2, "Fine.", "Fine, then.", "ANNA")
    answers = lambda prompt: [{"i": 1, "tag": "(laugh)", "before": "", "source": "narration", "strength": 3}]
    ve.set_density(vault, BOOK, ["1"], "few")
    _run(vault, answers)
    folder = script_enhancement.events_layer_file(vault, BOOK, "1").parent
    (folder / "Chapter 9.json").write_text("{}")          # a chapter skipped since
    assert ve.remove_all(vault, BOOK) == {"chapters": 2, "events": 1}
    heard = [l["text"] for l in narration._read_script(vault, BOOK, "1", "breeze")]
    assert heard == ["He laughed.", "Yes!", "Fine, then.", "Good."], heard
    status = ve.status(vault, BOOK, ["1"])
    assert status["removed"] and status["missing"] == 1 and status["density"] == "few", status
    assert ve.remove_all(vault, BOOK) == {"chapters": 0, "events": 0}, "twice is harmless"
    _run(vault, answers)
    status = ve.status(vault, BOOK, ["1"])
    assert not status["removed"] and status["events"] == 1, status


def test_off_asks_for_none_and_extreme_lets_a_speaker_repeat():
    lines = [_line("JOHN" if i % 2 else "ANNA", f"Line {i}.") for i in range(60)]
    prompt = ve._prompt(lines, list(range(60)), "off")
    assert 'at most 0 "implied"' in prompt and 'answer with "narration" events only' in prompt, prompt[:2000]
    assert ve.select(lines, [{"i": 1, "tag": "(sigh)", "source": "implied", "strength": 3, "after": "x"}], "off") == []
    found = [{"i": i, "tag": "(sigh)", "source": "implied", "strength": 2, "after": "x"} for i in (1, 9, 17)]
    assert len(ve.select(lines, found, "more")) == 1, "one sigh per speaker per chapter"
    assert len(ve.select(lines, found, "extreme")) == 3
    for density in ve.DENSITY:
        text = ve._prompt(lines, list(range(60)), density)
        assert "{" not in text.split("LINES:")[0].replace("{\"i\"", ""), (density, text[:400])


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

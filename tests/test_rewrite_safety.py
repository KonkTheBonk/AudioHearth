"""The rewrite pass must never lose text it was not asked to change.

    .venv/bin/python tests/test_rewrite_safety.py

Two ways it did:
  * #71 -- accepting a CANCELLED run deleted the accepted edits of every chapter
    the run never reached, because every targeted chapter was recorded as
    covered before the first was processed. A chapter whose batches failed or
    were refused was "covered" too.
  * #46 -- an accepted rewrite that dropped words (a truncated answer, two
    sentences spliced) or answered for the neighbouring line was applied as is.
    The cases below are the real ones from Brightblade. Temp directories only;
    the LLM is stubbed.
"""
import json
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import llm                     # noqa: E402
import script_enhancement as se  # noqa: E402

BOOK = "Book"


def _project(chapters: dict) -> Path:
    vault = Path(tempfile.mkdtemp())
    script = vault / BOOK / "script"
    script.mkdir(parents=True)
    for label, texts in chapters.items():
        lines = [{"speaker": "NARRATOR", "text": t, "emotion": "neutral"} for t in texts]
        (script / f"Chapter {label}.json").write_text(json.dumps(lines), encoding="utf-8")
    se.add_prompt(vault, BOOK, "Say darn instead of feck.")
    return vault


def _accepted(vault, label, before, after, index=0):
    path = se.patch_dir(vault, BOOK, "accepted") / f"Chapter {label}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"changes": {str(index): {"base_sha": se._text_sha(before), "before": before,
                                                          "after": after}}}), encoding="utf-8")
    return path


def _stub_batches(fn):
    saved = se._run_batch
    se._run_batch = fn
    return lambda: setattr(se, "_run_batch", saved)


def test_accepting_a_cancelled_run_keeps_the_chapters_it_never_reached():
    vault = _project({"1": ["Feck, one."], "2": ["Feck, two."]})
    kept = _accepted(vault, "2", "Feck, two.", "Darn, two.")
    cancel = threading.Event()

    def batch(lines, b, instruction, effort, model, scope="both", **_):
        cancel.set()                      # cancelled while chapter 1 is being processed
        text = lines[0]["text"]
        return {"0": {"base_sha": se._text_sha(text), "before": text, "after": text.replace("Feck", "Darn")}}, None, []
    restore = _stub_batches(batch)
    try:
        se.run_all(vault, BOOK, ["1", "2"], cancel_event=cancel)
    finally:
        restore()
    assert se.read_covered(vault, BOOK) == ["1"], se.read_covered(vault, BOOK)
    result = se.accept(vault, BOOK)
    assert result == {"accepted": 1, "retracted": 0}, result
    assert kept.is_file(), "the unvisited chapter's accepted edit was deleted"


def test_a_chapter_with_a_failed_or_refused_batch_is_left_as_it_was():
    for failure in ("raise", "refuse"):
        # A fresh book each time: the second run would otherwise skip chapter
        # 2, already applied by the first (the incremental rewrite pass).
        vault = _project({"1": ["Feck, one."], "2": ["Feck, two."]})
        kept = _accepted(vault, "1", "Feck, one.", "Darn, one.")

        def batch(lines, b, instruction, effort, model, scope="both", failure=failure, **_):
            if lines[0]["text"] == "Feck, one.":
                if failure == "raise":
                    raise RuntimeError("the LLM server went away")
                return {}, "I can't help with that.", []
            return {}, None, []           # chapter 2: completed, nothing to change
        restore = _stub_batches(batch)
        try:
            result = se.run_all(vault, BOOK, ["1", "2"])
        finally:
            restore()
        assert result["incomplete"] == ["1"], (failure, result)
        assert se.read_covered(vault, BOOK) == ["2"], (failure, se.read_covered(vault, BOOK))
        se.accept(vault, BOOK)
        assert kept.is_file(), f"{failure}: a chapter that got no answer lost its accepted edit"


def test_a_failed_batch_is_retried_after_the_others_with_thinking_on():
    """The user's rule (2026-10-15): a batch with no usable answer does not hold
    the run up; it is set aside and retried once, thinking on, after every
    other batch. Only a second failure leaves its chapter as it was."""
    for passes_on_retry in (True, False):
        vault = _project({"1": ["Feck, one."], "2": ["Feck, two."]})
        calls = []

        def batch(lines, b, instruction, effort, model, scope="both", **_):
            text = lines[0]["text"]
            calls.append((text, effort))
            if text == "Feck, one." and (effort == "none" or not passes_on_retry):
                raise se.BatchFailed("no usable answer for lines 0-0 -- enhance: response did not parse")
            return {"0": {"base_sha": se._text_sha(text), "before": text, "after": text.replace("Feck", "Darn"),
                          "speaker": "NARRATOR"}}, None, []
        restore = _stub_batches(batch)
        try:
            result = se.run_all(vault, BOOK, ["1", "2"], reasoning_effort="none")
        finally:
            restore()
        assert calls == [("Feck, one.", "none"), ("Feck, two.", "none"), ("Feck, one.", "low")], calls
        if passes_on_retry:
            assert result["incomplete"] == [] and result["total_changes"] == 2, result
        else:
            assert result["incomplete"] == ["1"] and result["total_changes"] == 1, result
            assert result["incomplete_reasons"]["1"].startswith("failed again on the retry (thinking low): "
                                                                "no usable answer"), result["incomplete_reasons"]


def test_a_completed_chapter_with_no_changes_still_retracts():
    vault = _project({"1": ["Feck, one."]})
    old = _accepted(vault, "1", "Feck, one.", "Darn, one.")
    restore = _stub_batches(lambda lines, b, *a, **k: ({}, None, []))
    try:
        se.run_all(vault, BOOK, ["1"])
    finally:
        restore()
    assert se.accept(vault, BOOK) == {"accepted": 0, "retracted": 1}
    assert not old.is_file(), "a chapter the run really examined keeps retraction"


TRUNCATED = ("PRISTINE: DarkSpore-Possessed Shir. This creature was once a living, breathing inhabitant of this "
             "realm, but no longer. It has been infected with a parasitic DarkSpore. Level: 6. HP: 140. Mana: 0.")
LINES = [
    {"speaker": "NARRATOR", "text": TRUNCATED},
    {"speaker": "NARRATOR", "text": "My notifications window started flashing, and I pulled it up, knowing what I'd see."},
    {"speaker": "NARRATOR", "text": "Congratulations! You have reached Level 1 in a new skill: Lockpicking!"},
    {"speaker": "NARRATOR", "text": "Level: 6. HP: 140."},
]


def test_lossy_rewrites_are_refused_at_generation():
    answer = [{"i": 0, "text": "Level: six. Hit Points: one hundred and forty. Mana: zero."},       # truncated
              {"i": 1, "text": "Congratulations! You have reached Level one in a new skill: Lockpicking!"},  # off by one
              {"i": 3, "text": "Level: six. Hit Points: one hundred and forty."}]                   # legitimate
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: answer
    try:
        changes, refusal, rejected = se._run_batch(LINES, [0, 1, 2, 3], "numbers as words", "none", None)
    finally:
        llm.chat_with_retry = saved
    assert set(changes) == {"3"}, changes
    assert sorted(r["index"] for r in rejected) == [0, 1], rejected


def test_an_edit_that_adds_brackets_is_refused():
    """Rewrite guard 1 (2026-10-13): a span the line did not have reaches Qwen
    read aloud and Breeze as an unknown sound. An edit inside a span the line
    already had -- a LitRPG box -- is not an addition."""
    ab = se.added_brackets
    assert ab("Yes.", "Yes. (quietly)") == ["(quietly)"]
    assert ab("Level up!", "[Level up!]") == ["[Level up!]"]
    assert ab("[STR. 10] gained.", "[Strength 10] gained.") == [], "an edit inside the line's own box"
    assert ab("[STR. 10]", "Strength ten.") == [], "removing one is not adding one"
    assert ab("Fine (they said so).", "Fine (they said so), yes.") == []
    assert ab("Wait.", "Wait (") == ["a lone bracket"]
    assert ab("Yes!", "(laugh) Yes!") == ["(laugh)"], "the shared layer takes no event either"
    assert ab("Yes!", "(laugh) Yes!", events=True) == [] and ab("Yes!", "(amused) Yes!", events=True) == ["(amused)"]
    lines = [{"speaker": "MARA", "text": "Hello."}, {"speaker": "MARA", "text": "[Skill: Fireball] acquired."}]
    answer = [{"i": 0, "text": "Hello. (warmly)"}, {"i": 1, "text": "[Skill: Fire Ball] acquired."}]
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: answer
    try:
        changes, refusal, rejected = se._run_batch(lines, [0, 1], "x", "none", None)
    finally:
        llm.chat_with_retry = saved
    assert set(changes) == {"1"} and [r["index"] for r in rejected] == [0], (changes, rejected)
    assert "(warmly)" in rejected[0]["problem"], rejected


def test_an_accepted_edit_is_read_without_an_echoed_speaker_name():
    """Rewrite guard 2 (2026-10-13): patches accepted before the bare-name rule
    can still say "RONALD Get down!" -- read without it, files untouched."""
    lines = [{"speaker": "RONALD", "text": "Get down."}, {"speaker": "RONALD", "text": "Ronald, get down."},
             {"speaker": "MARA", "text": "Fine."}, {"speaker": "MARA", "text": "Go."}]

    def entry(i, after):
        return {"base_sha": se._text_sha(lines[i]["text"]), "before": lines[i]["text"], "after": after,
                "speaker": lines[i]["speaker"]}
    patch = {"changes": {"0": entry(0, "RONALD Get down!"), "1": entry(1, "Ronald, get down!"),
                         "2": entry(2, "[MARA] Fine!  "), "3": entry(3, "Go!  ")}}
    out, stale = se.flatten(lines, patch)
    assert stale == [] and [l["text"] for l in out] == ["Get down!", "Ronald, get down!", "Fine!", "Go!  "], out
    # "Go!  " keeps its spaces: any change to an untouched edit's text would
    # change its chunk hash and re-render a line that was fine.

    vault = _project({"1": ["x"]})
    path = se.patch_dir(vault, BOOK, "accepted") / "Chapter 1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"label": "1", "changes": patch["changes"]}), encoding="utf-8")
    stored = path.read_text(encoding="utf-8")
    assert se.status(vault, BOOK, ["1"])["accepted"]["echoed"] == 2
    assert [r["after"] for r in se.diff(vault, BOOK, "accepted")["rows"]] == ["Get down!", "Ronald, get down!",
                                                                            "Fine!", "Go!  "]
    assert path.read_text(encoding="utf-8") == stored, "read time only -- the patch file is never rewritten"


def test_a_batch_with_no_usable_answer_counts_as_failed():
    """chat_with_retry returns None when every attempt failed (a 400, a dead
    server, prose instead of JSON). That came back as {} -- "nothing to
    change" -- so a pass where every call failed reported 0 lines rewritten
    and counted every chapter done. Found live: requests were sent with no
    model at all and every one was refused."""
    lines = [{"speaker": "NARRATOR", "text": f"Line {i}.", "emotion": "neutral"} for i in range(5)]
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: None
    try:
        result = se.enhance_lines(lines, "Do something.")
    finally:
        llm.chat_with_retry = saved
    assert result["failed_batches"] == result["batches"] >= 1, result
    assert result["changes"] == {}


def test_an_empty_answer_is_still_no_changes():
    lines = [{"speaker": "NARRATOR", "text": f"Line {i}.", "emotion": "neutral"} for i in range(5)]
    saved = llm.chat_with_retry
    llm.chat_with_retry = lambda prompt, *a, **kw: []
    try:
        result = se.enhance_lines(lines, "Do something.")
    finally:
        llm.chat_with_retry = saved
    assert result["failed_batches"] == 0 and result["changes"] == {}, result


def test_the_next_chapter_starts_while_a_slow_batch_is_still_out():
    """One queue for the whole run: with chapter 1's second batch still
    running, chapter 2 gets the free slot. The old per-chapter pool waited for
    that batch first -- here it would time out instead of passing."""
    vault = _project({"1": [f"Feck {i}." for i in range(se.BATCH_LINES + 1)], "2": ["Feck, two."]})
    chapter_two_started = threading.Event()

    def batch(lines, b, instruction, effort, model, scope="both", **_):
        if lines[0]["text"] == "Feck, two.":
            chapter_two_started.set()
        elif b[0] == se.BATCH_LINES:          # chapter 1's second batch: the slow one
            assert chapter_two_started.wait(5), "chapter 2 waited for chapter 1's slowest batch"
        return {}, None, []
    restore = _stub_batches(batch)
    try:
        result = se.run_all(vault, BOOK, ["1", "2"], workers=2)
    finally:
        restore()
    assert result["incomplete"] == [] and sorted(c["label"] for c in result["chapters"]) == ["1", "2"], result
    assert sorted(se.read_covered(vault, BOOK)) == ["1", "2"]


def test_a_refused_instruction_stops_the_whole_run():
    vault = _project({str(n): [f"Feck {n}."] for n in range(1, 7)})
    calls = []

    def batch(lines, b, *a, **k):
        calls.append(lines[0]["text"])
        return {}, "I can't help with that.", []
    restore = _stub_batches(batch)
    try:
        result = se.run_all(vault, BOOK, [str(n) for n in range(1, 7)], workers=1)
    finally:
        restore()
    assert result["refused"] is True and result["refusal_text"] == "I can't help with that.", result
    assert len(calls) == se.REFUSAL_ABORT_AFTER, calls
    assert se.read_covered(vault, BOOK) == []


def _answer(answer):
    saved = llm.chat_with_retry

    def chat(prompt, max_tokens, retries, label, parse, **kw):
        return parse(answer)
    llm.chat_with_retry = chat
    return lambda: setattr(llm, "chat_with_retry", saved)


def test_instructions_that_reach_the_scaffold_are_undone():
    """Think-off run, 2026-10-10, prompt "remove square brackets, parenthesis,
    quotation marks": the model dropped the opening quote of its own JSON
    strings and echoed "[RONALD]" without its brackets."""
    lines = [{"speaker": "RONALD", "text": "Correct?"},
             {"speaker": "RONALD", "text": "Yes, that is [Yula]."},
             {"speaker": "RONALD", "text": "Ronald here, HP 3/10."},
             {"speaker": "NARRATOR", "text": "He waved."}]
    restore = _answer('```json [ {"i": 0, "text": Correct?"}, {"i": 1, "text": "RONALD Yes, that is Yula."}, '
                      '{"i": 2, "text": "Ronald here, HP three out of ten."}, {"i": 3, "text": "NARRATOR: He waved!"} ]```')
    try:
        changes, refusal, rejected = se._run_batch(lines, [0, 1, 2, 3], "remove brackets", "none", None)
    finally:
        restore()
    assert refusal is None and not rejected, (refusal, rejected)
    assert {i: c["after"] for i, c in changes.items()} == {
        "1": "Yes, that is Yula.",
        "2": "Ronald here, HP three out of ten.",      # the line itself starts with the name: kept
        "3": "He waved!",
    }, changes


def test_text_values_that_lost_both_quotes_are_still_read():
    """Reluctantly Isekai'd, 2026-10-15: one batch answered twice with values
    missing one or both of their quotes; the chapter failed with no reason
    shown. Read object by object -- but never a cut-off answer."""
    lines = [{"speaker": "KID", "text": "\u201cThat was our pet!\u201d"},
             {"speaker": "NARRATOR", "text": "\u201cone of the kids yelled at me.\u201d"},
             {"speaker": "KID", "text": "We were playing!"}]
    answer = ('```json [ {"i": 0, "text": That was our pet!"}, {"i": 1, "text": one of the kids yelled at me.}, '
              '{"i": 2, "text": "We were playing!"} ]```')
    restore = _answer(answer)
    try:
        changes, refusal, rejected = se._run_batch(lines, [0, 1, 2], "remove quotation marks", "none", None)
    finally:
        restore()
    assert refusal is None and not rejected, (refusal, rejected)
    assert {i: c["after"] for i, c in changes.items()} == {
        "0": "That was our pet!", "1": "one of the kids yelled at me."}, changes
    assert se._salvage_edits(answer[:answer.index('{"i": 2')]) is None, "a cut-off answer stays a failure"
    assert se._salvage_edits('[{"i": 3, "text": "He said \\"no\\"."}]') == [{"i": 3, "text": 'He said "no".'}]


def test_a_failed_batch_says_why():
    """The summary said only "part of them failed"; the reason is now carried."""
    lines = [{"speaker": "KID", "text": "Hi."}]
    restore = _answer("Sure! Here you go: nothing parseable")
    try:
        try:
            se._run_batch(lines, [0], "remove quotation marks", "none", None)
            assert False, "must fail"
        except se.BatchFailed as e:
            assert "no usable answer for lines 0-0" in str(e), e
    finally:
        restore()
    chapter = se._Chapter(lines, "x")

    class Failed:
        def result(self):
            raise se.BatchFailed("no usable answer for lines 0-0 -- enhance: response did not parse")
    chapter.add(Failed())
    assert chapter.result()["errors"] == ["no usable answer for lines 0-0 -- enhance: response did not parse"]


def test_an_already_accepted_lossy_rewrite_is_not_applied():
    lines = [dict(line) for line in LINES]
    patch = {"changes": {
        "0": {"base_sha": se._text_sha(TRUNCATED), "after": "Level: six. Hit Points: one hundred and forty."},
        "3": {"base_sha": se._text_sha("Level: 6. HP: 140."), "after": "Level: six. Hit Points: one hundred and forty."},
    }}
    out, stale = se.flatten(lines, patch)
    assert stale == [0], stale
    assert out[0]["text"] == TRUNCATED, "the line keeps its own words"
    assert out[3]["text"] == "Level: six. Hit Points: one hundred and forty."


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
        except Exception as e:
            failures += 1
            print(f"  ERROR {name}: {e!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

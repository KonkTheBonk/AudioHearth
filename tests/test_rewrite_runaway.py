"""Issue #80: a rewrite answer that runs away after its JSON is not lost.

    .venv/bin/python tests/test_rewrite_runaway.py

The model wrote a correct array of edits, then kept going in prose until the
24,000-token cap ("Wait, I apologize. I see I missed the name change on line
289 because..."), with more brackets. The parser took the span from the first
"[" to the last "]", which was no JSON, so the answer at the start of the
response was thrown away and the same prompt retried at full cost -- 6 of 37
chapters of a Zenith pass lost a batch that way. Now the first complete array
is taken; an answer that hit the cap with nothing usable is not retried
unchanged, and the rewrite batch is split instead. The LLM is stubbed.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import llm                       # noqa: E402
import script_enhancement as se  # noqa: E402

RUNAWAY = ('```json\n[{"i": 1, "text": "Hello there, friend!"}, {"i": 2, "text": "It is late, isn\'t it?"}]\n```\n\n'
           'Wait, I apologize. I see I missed the name change on line [289] because the speaker was '
           '"Ronald" [sic]. Let me re-state: ```json\n[{"i": 289, "text": "Ronald said'      # cut off at the cap
           )

LINES = [{"speaker": "NARRATOR", "text": "Night fell."},
         {"speaker": "MARA", "text": "Hello there, friend."},
         {"speaker": "KAEL", "text": "It is late, isn't it."},
         {"speaker": "NARRATOR", "text": "The fire crackled."}]


def test_a_complete_array_followed_by_rambling_is_the_answer():
    assert llm.parse_json_array(RUNAWAY) == [{"i": 1, "text": "Hello there, friend!"},
                                             {"i": 2, "text": "It is late, isn't it?"}]
    # Brackets in the prose BEFORE the answer are not the answer.
    assert llm.parse_json_array('Looking at line [289] first. [{"i": 3, "text": "x"}] done') == [{"i": 3, "text": "x"}]
    # Prose brackets are never an answer: taken as one, a runaway would read as
    # "nothing to change" and the chapter would count as done (#71).
    assert llm.parse_json_array("Let me check line [1] and [2] again...") is None
    assert llm.parse_json_array("[]\n\nWait, I missed line [289] -- let me redo it") is None
    # What the old first-to-last span parsed still parses.
    assert llm.parse_json_array("Answer: [1, 2]") == [1, 2]
    assert llm.parse_json_object('{"pov": "first"}\n\nActually, on reflection {"pov": "third"') == {"pov": "first"}
    assert llm.parse_json_array('[{"i": 1, "text": "Ronald said') is None, "a cut-off array is still no answer"


class Chat:
    """llm.chat, answering in turn; `capped` marks answers that hit max_tokens."""

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, prompt, max_tokens=None, label=None, **kw):
        self.prompts.append(prompt)
        text, capped = self.answers.pop(0)
        llm._last_call.hit_cap = capped
        return text


def _patched(chat):
    saved = (llm.chat, llm.assert_model_available, llm.resolve_max_tokens)
    llm.chat, llm.assert_model_available = chat, lambda *a, **k: None
    llm.resolve_max_tokens = lambda prompt, model, ceiling, base_url=None: ceiling
    return lambda: setattr(llm, "chat", saved[0]) or setattr(llm, "assert_model_available", saved[1]) \
        or setattr(llm, "resolve_max_tokens", saved[2])


def test_a_capped_answer_with_nothing_usable_is_not_retried_unchanged():
    chat = Chat(("Let me think about every line [1] [2] ...", True), ("[]", False))
    restore = _patched(chat)
    try:
        outcome = {}
        assert llm.chat_with_retry("p", 100, 2, "t", llm.parse_json_array, stop_on_truncation=True, outcome=outcome) is None
        assert len(chat.prompts) == 1 and outcome["truncated"] is True and "100-token cap" in outcome["error"], outcome
        # Without the option every stage keeps its old retry.
        chat = Chat(("Let me think [1] [2]", True), ("[]", False))
        llm.chat = chat
        assert llm.chat_with_retry("p", 100, 2, "t", llm.parse_json_array) == []
        assert len(chat.prompts) == 2
    finally:
        restore()


def test_a_batch_that_never_parses_says_why():
    """The rewrite pass reported "part of them failed" and nothing more
    (Reluctantly Isekai'd, 2026-10-15); the reason now reaches BatchFailed."""
    chat = Chat(("I cannot format this.", False), ("Still not JSON.", False))
    restore = _patched(chat)
    try:
        outcome = {}
        assert llm.chat_with_retry("p", 100, 2, "t", llm.parse_json_array, outcome=outcome) is None
        assert "did not parse on attempt 2/2 -- Still not JSON." in outcome["error"], outcome
        llm.chat = Chat(("not json", False), ("still not", False))
        try:
            se._run_batch(LINES, [0, 1], "Make the questions questions.", "none", None)
            assert False, "must fail"
        except se.BatchFailed as e:
            assert "did not parse on attempt 2/2 -- still not" in str(e), e
    finally:
        restore()


def test_the_rewrite_pass_keeps_a_runaway_answer():
    chat = Chat((RUNAWAY, True))
    restore = _patched(chat)
    try:
        changes, refusal, rejected = se._run_batch(LINES, [0, 1, 2, 3], "Make the questions questions.", "none", None)
    finally:
        restore()
    assert refusal is None and len(chat.prompts) == 1, "one call, not a full-cost retry"
    assert {k: v["after"] for k, v in changes.items()} == {"1": "Hello there, friend!", "2": "It is late, isn't it?"}
    assert "289" not in changes, "an index outside the batch never reaches a line"


def test_a_batch_that_ran_away_with_no_answer_is_split():
    chat = Chat(("Wait, let me reconsider line [1]... and [2]...", True),
                ('[{"i": 1, "text": "Hello there, friend!"}]', False),
                ('[{"i": 2, "text": "It is late, isn\'t it?"}]', False))
    restore = _patched(chat)
    try:
        changes, refusal, rejected = se._run_batch(LINES, [0, 1, 2, 3], "Make the questions questions.", "none", None)
    finally:
        restore()
    assert len(chat.prompts) == 3, "one runaway, then each half -- never the same prompt twice"
    assert chat.prompts[1] != chat.prompts[0] and chat.prompts[2] != chat.prompts[1]
    assert sorted(changes) == ["1", "2"] and refusal is None, changes

    # A single line that runs away again has nowhere to go: the batch fails, as before.
    chat = Chat(("[[[ endless", True), ("[[[ endless", True))
    restore = _patched(chat)
    try:
        se._run_batch(LINES, [1, 2], "x", "none", None)
    except se.BatchFailed:
        pass
    else:
        raise AssertionError("a batch with no answer must fail, not count as 'nothing to change'")
    finally:
        restore()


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

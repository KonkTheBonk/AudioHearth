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

    def batch(lines, b, instruction, effort, model, scope="both"):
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
    vault = _project({"1": ["Feck, one."], "2": ["Feck, two."]})
    kept = _accepted(vault, "1", "Feck, one.", "Darn, one.")
    for failure in ("raise", "refuse"):
        def batch(lines, b, instruction, effort, model, scope="both", failure=failure):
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

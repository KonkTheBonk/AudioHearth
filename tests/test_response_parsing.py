"""Parsing model responses: tolerate packaging, refuse to invent content.

Scene chunking kept splitting chunks in half after "repeated failure". Two
distinct causes hid behind that one message.

The first was truncation: a 10,000-token output cap against a 100,096-token
slot, so thinking consumed the budget and the JSON was cut off mid-array.
Fixed by deriving the budget from the slot, and made visible by reading
finish_reason.

The second is what remained: responses that are complete but not *only* JSON.
Strict parsing requires the entire response to parse, so one line of preamble
discards an otherwise perfect answer -- and the retry tends to produce the
same shape, so the stage splits and redoes the work for nothing.

Neither was diagnosable at the time, because a parse failure logged nothing
at all. The response was discarded and the attempt retried, and the only
visible consequence appeared much later and in a different stage.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import llm  # noqa: E402


def test_clean_json_is_unaffected():
    assert llm.parse_json_array('[{"speaker": "NARRATOR"}]') == [{"speaker": "NARRATOR"}]
    assert llm.parse_json_object('{"ok": true}') == {"ok": True}


def test_code_fences_are_stripped():
    assert llm.parse_json_array('```json\n[1, 2]\n```') == [1, 2]


def test_a_preamble_no_longer_throws_the_answer_away():
    assert llm.parse_json_array('Here is the JSON:\n[{"a": 1}]') == [{"a": 1}]
    assert llm.parse_json_object('Sure thing:\n{"a": 1}') == {"a": 1}


def test_trailing_commentary_is_tolerated():
    raw = 'Sure!\n[{"a": 1}]\nLet me know if you want changes.'
    assert llm.parse_json_array(raw) == [{"a": 1}]


def test_prose_with_no_json_still_fails():
    """Tolerance must not become invention -- a refusal has to stay a failure
    so the caller retries or reports, rather than proceeding with nothing."""
    assert llm.parse_json_array("I'm sorry, I can't help with that.") is None
    assert llm.parse_json_object("I'm sorry, I can't help with that.") is None


def test_wrong_container_type_still_fails():
    """An object where an array is required is not the answer, however valid."""
    assert llm.parse_json_array('{"a": 1}') is None
    assert llm.parse_json_object('[1, 2]') is None


def test_truncated_json_still_fails():
    """The truncation case must NOT be rescued into half an answer: a chunk
    cut off mid-array would silently drop the lines that never arrived."""
    assert llm.parse_json_array('[{"a": 1}, {"b": ') is None


def test_empty_response_fails_cleanly():
    assert llm.parse_json_array("") is None
    assert llm.parse_json_object("") is None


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

"""Incomplete narrator directions must remain retryable, even after valid partial writes."""
# hardening-gate: isolated
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = tempfile.TemporaryDirectory(prefix="narrator-completion-")
os.environ.update(AUDIOBOOK_STATE_DIR=SCRATCH.name, AUDIOBOOK_PROJECT=str(Path(SCRATCH.name) / "project"))
sys.path.insert(0, str(ROOT / "lib"))
import llm
import narrator_analysis as na

LINES = [{"speaker": "NARRATOR", "text": "I woke.", "direction": "Plain."},
         {"speaker": "NARRATOR", "text": "I ran.", "direction": "Plain."}]
GOOD = [{"i": i, "direction": "Urgent and quick."} for i in range(2)]


def test_incomplete_answers_retry_before_returning_a_complete_batch():
    for partial in ([], GOOD[:1], [{"i": 0, "direction": ""}, GOOD[1]],
                    [{"i": 0, "direction": "word " * 100}, GOOD[1]]):
        with patch.object(llm, "assert_model_available"), \
             patch.object(llm, "resolve_max_tokens", side_effect=lambda *a, ceiling, **k: ceiling), \
             patch.object(llm, "chat", side_effect=[json.dumps(partial), json.dumps(GOOD)]) as chat:
            assert na._direct_batch(LINES, [0, 1], "context", "low", None) == {0: "Urgent and quick.", 1: "Urgent and quick."}
            assert chat.call_count == 2


def test_an_exhausted_partial_answer_never_records_a_completed_chapter():
    root = Path(SCRATCH.name)
    script = root / "script.json"
    script.write_text(json.dumps(LINES))
    plan = [("1", "context", "context-sha", [0, 1])]
    with patch.object(na, "directions_plan", return_value=plan), \
         patch.object(na.breeze_extend, "script_path", return_value=script), \
         patch.object(llm, "assert_model_available"), \
             patch.object(llm, "resolve_max_tokens", side_effect=lambda *a, ceiling, **k: ceiling), \
         patch.object(llm, "chat", return_value=json.dumps(GOOD[:1])), \
         patch.object(na, "record_directed") as complete:
        result = na.direct_narration(root, "book", "", [], [], workers=1)
        assert result["failed"] == ["1"] and result["chapters"] == 0
        complete.assert_not_called()
        assert json.loads(script.read_text()) == LINES


def test_a_script_change_before_write_leaves_the_chapter_pending():
    root = Path(SCRATCH.name)
    script = root / "script.json"
    script.write_text(json.dumps(LINES))
    def answer(*args):
        script.write_text(json.dumps([LINES[0], {**LINES[1], "text": "Changed."}]))
        return {0: "Urgent.", 1: "Urgent."}
    with patch.object(na, "directions_plan", return_value=[("1", "context", "sha", [0, 1])]), \
         patch.object(na.breeze_extend, "script_path", return_value=script), \
         patch.object(na, "_direct_batch", side_effect=answer), \
         patch.object(na, "record_directed") as complete:
        result = na.direct_narration(root, "book", "", [], [], workers=1)
        assert result["lines"] == 1 and result["failed"] == ["1"] and result["chapters"] == 0
        complete.assert_not_called()


def test_cancellation_does_not_count_a_partly_written_chapter_as_complete():
    import threading
    root = Path(SCRATCH.name)
    script = root / "cancel-script.json"
    lines = [dict(LINES[0]) for _ in range(na.DIRECT_BATCH_LINES + 1)]
    script.write_text(json.dumps(lines))
    cancel = threading.Event()
    def report(event):
        if event.get("current") == 1:
            cancel.set()
    with patch.object(na, "directions_plan", return_value=[("1", "context", "sha", list(range(len(lines))))]), \
         patch.object(na.breeze_extend, "script_path", return_value=script), \
         patch.object(na, "_direct_batch", side_effect=lambda lines, batch, *a: {i: "Urgent." for i in batch}), \
         patch.object(na, "record_directed") as complete:
        result = na.direct_narration(root, "book", "", [], [], workers=1,
                                     progress_callback=report, cancel_event=cancel)
        assert result["cancelled"] and result["lines"] == na.DIRECT_BATCH_LINES
        assert result["chapters"] == 0
        complete.assert_not_called()


if __name__ == "__main__":
    tests = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"{len(tests)} narrator completion checks passed")

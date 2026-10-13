"""A finished rewrite pass is reviewable even when it changed no line.

    .venv/bin/python tests/test_rewrite_review.py

PR #82 review: the incremental pass records completed chapters in the pending
`_applied.json`, and they count as applied only once accepted -- but the UI
showed Accept only when lines had changed. A pass that found nothing to
change could never be accepted, so every later run redid it. Nor may it be
accepted silently: accepting a completed chapter with no edits RETRACTS its
earlier accepted edits.

Covers the status the UI reads and the UI's own decision
(web/static/v2/js/rewrite_review.js, run in node). LLM stubbed; temp dirs.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import script_enhancement as se  # noqa: E402

BOOK = "Book"
MODULE = ROOT / "web" / "static" / "v2" / "js" / "rewrite_review.js"


def _project(text="Nothing to change here."):
    vault = Path(tempfile.mkdtemp())
    (vault / BOOK / "script").mkdir(parents=True)
    lines = [{"speaker": "NARRATOR", "text": text, "emotion": "neutral"}]
    (vault / BOOK / "script" / "Chapter 1.json").write_text(json.dumps(lines))
    return vault


def _run(vault, changes=None):
    saved = se._run_batch
    se._run_batch = lambda lines, batch, *a, **k: (changes or {}, None, [])
    try:
        se.run_all(vault, BOOK, ["1"])
    finally:
        se._run_batch = saved


def _review(pending, accepted):
    """reviewState() from the real module, in node."""
    script = (f"import {{ reviewState }} from {json.dumps(MODULE.as_uri())};"
              f"console.log(JSON.stringify(reviewState({json.dumps(pending)}, {json.dumps(accepted)})));")
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_an_empty_completed_pass_is_reported_and_accepting_it_records_it():
    vault = _project()
    se.add_prompt(vault, BOOK, "Say darn.")
    _run(vault)
    status = se.status(vault, BOOK, ["1"])
    assert status["pending"] == {"chapters": [], "lines": 0, "echoed": 0, "completed": ["1"], "retracts": []}, status["pending"]
    assert status["incremental"]["to_run"] == 1, "not applied until accepted"
    se.accept(vault, BOOK)
    status = se.status(vault, BOOK, ["1"])
    assert status["incremental"]["to_run"] == 0 and status["pending"]["completed"] == []


def test_an_empty_pass_says_which_accepted_edits_it_would_retract():
    vault = _project("Feck, one.")
    prompt = se.add_prompt(vault, BOOK, "Say darn.")
    _run(vault, {"0": {"base_sha": se._text_sha("Feck, one."), "before": "Feck, one.", "after": "Darn, one."}})
    se.accept(vault, BOOK)
    se.update_prompt(vault, BOOK, prompt["id"], text="Say heck.")
    _run(vault)                                   # this time the model changes nothing
    pending = se.status(vault, BOOK, ["1"])["pending"]
    assert pending["lines"] == 0 and pending["retracts"] == ["1"], pending


def test_the_ui_offers_review_for_an_empty_completed_pass():
    if shutil.which("node") is None:
        print("  SKIP test_the_ui_offers_review_for_an_empty_completed_pass: node not found")
        return
    empty = {"chapters": [], "lines": 0, "completed": ["1"], "retracts": ["1"]}
    state = _review(empty, {"chapters": ["1"], "lines": 3})
    assert state["reviewable"] is True and state["blocksRun"] is False, state
    assert state["diff"] == "accepted" and state["retracts"] == 1, state

    edited = _review({"chapters": ["1"], "lines": 2, "completed": ["1"], "retracts": []}, {"lines": 0})
    assert edited["reviewable"] and edited["blocksRun"] and edited["diff"] == "pending", edited

    nothing = _review({"chapters": [], "lines": 0, "completed": [], "retracts": []}, {"lines": 0})
    assert not nothing["reviewable"] and nothing["diff"] is None, nothing
    # A status from before `completed` existed still reads as it used to.
    assert _review({"chapters": [], "lines": 0}, {})["reviewable"] is False


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except (AssertionError, subprocess.CalledProcessError) as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

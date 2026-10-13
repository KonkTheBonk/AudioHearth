"""An Apply prompts run redoes only what changed since the pass was applied.

    .venv/bin/python tests/test_incremental_rewrite.py

A whole-book think-on pass costs about an hour, and it used to rerun every
chapter the prompts cover even when nothing had changed. Each scope keeps a
ledger (`_applied.json`) of the instruction and source text every finished
chapter was rewritten from; a covered chapter whose accepted entry matches
both is skipped. Temp directories only; the LLM is stubbed.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import script_enhancement as se  # noqa: E402

BOOK = "Book"
LABELS = ["1", "2", "3"]


def _project(chapters: dict = None) -> Path:
    vault = Path(tempfile.mkdtemp())
    script = vault / BOOK / "script"
    script.mkdir(parents=True)
    for label, texts in (chapters or {lab: [f"Feck, {lab}."] for lab in LABELS}).items():
        _write_script(vault, label, texts)
    return vault


def _write_script(vault, label, texts):
    lines = [{"speaker": "NARRATOR", "text": t, "emotion": "neutral"} for t in texts]
    (vault / BOOK / "script" / f"Chapter {label}.json").write_text(json.dumps(lines), encoding="utf-8")


class _Calls:
    """A stub LLM batch: replaces "Feck" with the last word of the LAST
    instruction, so a changed prompt changes the text, and records which
    chapters it was asked about (by their first line)."""

    def __init__(self):
        self.seen = []

    def __call__(self, lines, batch, instruction, effort, model, scope="both", **_):
        self.seen.append(lines[batch[0]]["text"])
        if scope == "breeze":
            return {}, None, []
        word = instruction.splitlines()[-1].rstrip(".").split()[-1]
        changes = {}
        for i in batch:
            text = lines[i]["text"]
            if "Feck" in text:
                changes[str(i)] = {"base_sha": se._text_sha(text), "before": text,
                                   "after": text.replace("Feck", word.capitalize())}
        return changes, None, []


def _run(vault, scope="both", rerun_all=False, labels=LABELS):
    calls = _Calls()
    saved = se._run_batch
    se._run_batch = calls
    try:
        result = se.run_all(vault, BOOK, labels, scope=scope, rerun_all=rerun_all)
    finally:
        se._run_batch = saved
    return calls.seen, result


def _chapters(seen):
    """Which chapters a run sent batches for, from 'Feck, 2.' / 'Darn, 2.'."""
    return sorted({text.split(", ")[1].rstrip(".") for text in seen})


def test_a_second_run_with_nothing_changed_submits_no_batch():
    vault = _project({"1": ["Feck, 1."], "2": ["Nothing to change, 2."], "3": ["Feck, 3."]})
    se.add_prompt(vault, BOOK, "Say darn.")
    seen, _ = _run(vault)
    assert _chapters(seen) == LABELS
    applied = se.read_applied(vault, BOOK, "pending")
    assert sorted(applied) == LABELS, "a chapter with no changes is recorded as applied too"
    se.accept(vault, BOOK)
    assert se.plan(vault, BOOK, LABELS)["to_run"] == []

    seen, result = _run(vault)
    assert seen == [], f"nothing changed, yet batches were sent for {seen}"
    assert result["skipped"] == 3 and result["chapters"] == []
    # The skipped chapters' accepted edits survive accepting the empty run.
    accepted = se.patch_dir(vault, BOOK, "accepted")
    se.accept(vault, BOOK)
    assert sorted(p.name for p in accepted.glob("Chapter *.json")) == ["Chapter 1.json", "Chapter 3.json"]


def test_editing_one_prompt_reruns_exactly_the_chapters_it_covers():
    vault = _project()
    se.add_prompt(vault, BOOK, "Say darn.")
    scoped = se.add_prompt(vault, BOOK, "Expand abbreviations.")
    se.update_prompt(vault, BOOK, scoped["id"], span={"from": "2", "to": "2"})
    _run(vault)
    se.accept(vault, BOOK)

    se.update_prompt(vault, BOOK, scoped["id"], text="Expand every abbreviation.")
    assert se.plan(vault, BOOK, LABELS)["to_run"] == ["2"]
    seen, result = _run(vault)
    assert _chapters(seen) == ["2"], seen
    assert result["skipped"] == 2
    se.accept(vault, BOOK)

    # Moving the span changes which prompts a chapter gets: the chapter it
    # left and the chapter it reached both rerun.
    se.update_prompt(vault, BOOK, scoped["id"], span={"from": "3", "to": "3"})
    assert se.plan(vault, BOOK, LABELS)["to_run"] == ["2", "3"]


def test_a_changed_script_reruns_that_chapter_only():
    vault = _project()
    se.add_prompt(vault, BOOK, "Say darn.")
    _run(vault)
    se.accept(vault, BOOK)
    _write_script(vault, "2", ["Feck, 2.", "A line the re-chunk added."])
    seen, _ = _run(vault)
    assert _chapters(seen) == ["2"], seen


def test_rerun_all_reruns_everything():
    vault = _project()
    se.add_prompt(vault, BOOK, "Say darn.")
    _run(vault)
    se.accept(vault, BOOK)
    seen, result = _run(vault, rerun_all=True)
    assert _chapters(seen) == LABELS and result["skipped"] == 0


def test_a_chapter_never_rewritten_runs_and_a_new_book_runs_in_full():
    vault = _project()
    se.add_prompt(vault, BOOK, "Say darn.")
    assert se.plan(vault, BOOK, LABELS)["to_run"] == LABELS, "no ledger yet: a full run"
    _run(vault, labels=["1", "2"])
    se.accept(vault, BOOK)
    assert se.plan(vault, BOOK, LABELS)["to_run"] == ["3"]


def test_reject_and_discard_leave_no_ledger_that_skips_unapplied_work():
    vault = _project()
    prompt = se.add_prompt(vault, BOOK, "Say darn.")
    _run(vault)
    se.reject(vault, BOOK)
    assert se.read_applied(vault, BOOK, "pending") == {}
    assert se.plan(vault, BOOK, LABELS)["to_run"] == LABELS, "a rejected run applied nothing"
    assert se.read_covered(vault, BOOK) == [], "a stale _covered.json would make a later Accept retract"

    _run(vault)
    se.accept(vault, BOOK)
    se.update_prompt(vault, BOOK, prompt["id"], text="Say heck.")
    _run(vault)
    se.reject(vault, BOOK)
    assert se.plan(vault, BOOK, LABELS)["to_run"] == LABELS, "the accepted ledger is still the old prompt's"

    # A run that is replaced before review: its pending entries go with it.
    _run(vault)
    assert se.plan(vault, BOOK, LABELS)["to_run"] == LABELS, "pending is not applied until Accept"

    se.accept(vault, BOOK)
    se.discard_all(vault, BOOK)
    se.add_prompt(vault, BOOK, "Say heck.")
    assert se.plan(vault, BOOK, LABELS)["to_run"] == LABELS, "discard clears every ledger"
    for scope in se.SCOPES:
        for state in ("pending", "accepted"):
            assert se.read_applied(vault, BOOK, state, scope) == {}


def test_the_breeze_ledger_follows_the_shared_layer():
    vault = _project()
    se.add_prompt(vault, BOOK, "Say darn.")
    se.add_prompt(vault, BOOK, "Add vocal events.", scope="breeze")
    _run(vault)
    se.accept(vault, BOOK)
    _run(vault, scope="breeze")
    se.accept(vault, BOOK, scope="breeze")
    assert se.plan(vault, BOOK, LABELS, scope="breeze")["to_run"] == []
    assert sorted(se.read_applied(vault, BOOK, "accepted", "breeze")) == LABELS

    # A new shared layer is new input for the Breeze pass, chapter by chapter.
    extra = se.add_prompt(vault, BOOK, "Then say heck.")
    se.update_prompt(vault, BOOK, extra["id"], span={"from": "1", "to": "1"})
    seen, _ = _run(vault)
    assert _chapters(seen) == ["1"], seen
    assert se.plan(vault, BOOK, LABELS, scope="breeze")["to_run"] == [], \
        "pending shared edits do not reach Breeze until accepted"
    se.accept(vault, BOOK)
    assert se.plan(vault, BOOK, LABELS, scope="breeze")["to_run"] == ["1"]
    seen, _ = _run(vault, scope="breeze")
    assert seen == ["Heck, 1."], f"Breeze reads the accepted shared text: {seen}"


def test_status_reports_the_count_per_scope():
    vault = _project()
    se.add_prompt(vault, BOOK, "Say darn.")
    _run(vault, labels=["1"])
    se.accept(vault, BOOK)
    status = se.status(vault, BOOK, LABELS)
    assert status["incremental"] == {"covered": 3, "to_run": 2, "applied": 1}, status["incremental"]
    assert status["breeze"]["incremental"] == {"covered": 0, "to_run": 0, "applied": 0}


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

"""A resumed stage states its baseline, so the job bar measures this run's work.

    .venv/bin/python tests/test_progress_baseline.py

The bar used to count finished units from 0, so one new chapter of 32 opened
at 97% and sat there for the whole chapter -- read as a freeze. Every stage
that resumes now says on its start event how many units were already done
(`skipped`, counted in current/total), tags its in-flight units' own steps
with `unit`, and names the unit each completion finishes (`unit_done`).
web/static/v2/js/jobs.js does the arithmetic. Temp dirs only; no servers.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
# Narration resolves audio paths into the loaded project otherwise (CLAUDE.md).
os.environ["AUDIOBOOK_PROJECT"] = tempfile.mkdtemp()

import narration  # noqa: E402
import scene_chunking as sc  # noqa: E402
import script_enhancement as se  # noqa: E402

PARAGRAPH = "Paragraph. " + "word " * 200


def _start(events):
    start = next((e for e in events if "skipped" in e), None)
    assert start is not None, "no event states the baseline (`skipped`)"
    return start


def _chunk(vault, text, chapters):
    events = []
    saved_chunk, saved_guard = sc.run_chunk, sc.resource_monitor.ensure_tts_not_loaded
    sc.run_chunk = lambda *a, **k: [{"speaker": "NARRATOR", "text": "Hello.", "emotion": "neutral"}]
    sc.resource_monitor.ensure_tts_not_loaded = lambda *a, **k: None
    try:
        sc.run_phase_4(text, chapters, [], vault, "book", progress_callback=events.append, workers=1)
    finally:
        sc.run_chunk, sc.resource_monitor.ensure_tts_not_loaded = saved_chunk, saved_guard
    return events


def test_resumed_chunking_states_its_baseline():
    pieces = ["\n\n".join([PARAGRAPH] * 12) for _ in range(3)]
    text = "\n\n".join(pieces)
    chapters, cursor = [], 0
    for i, piece in enumerate(pieces, start=1):
        chapters.append({"index": i, "heading": f"Chapter {i}", "start": cursor, "end": cursor + len(piece),
                         "word_count": len(piece.split())})
        cursor += len(piece) + 2
    vault = Path(tempfile.mkdtemp())
    (vault / "book" / "script").mkdir(parents=True)
    first = _chunk(vault, text, chapters)
    assert first[0]["skipped"] == 0 and first[0]["total"] == 3, first[0]

    (vault / "book" / "script" / "Chapter 3.json").unlink()
    events = _chunk(vault, text, chapters)
    start = _start(events)
    assert (start["current"], start["total"], start["skipped"]) == (2, 3, 2), start
    steps = [e for e in events if e.get("unit") == "3"]
    assert steps and all(e["done"] == e["current"] - 1 for e in steps), steps
    finished = [e for e in events if e.get("unit_done") == "3"]
    assert finished and finished[-1]["current"] == 3, finished


def test_the_rewrite_pass_counts_applied_chapters_in_its_baseline():
    vault = Path(tempfile.mkdtemp())
    (vault / "Book" / "script").mkdir(parents=True)
    for label in ("1", "2"):
        lines = [{"speaker": "NARRATOR", "text": f"Feck, {label}."}]
        (vault / "Book" / "script" / f"Chapter {label}.json").write_text(json.dumps(lines))
    se.add_prompt(vault, "Book", "Say darn.")
    saved = se._run_batch
    se._run_batch = lambda lines, batch, *a, **k: ({}, None, [])
    try:
        se.run_all(vault, "Book", ["1"])
        se.accept(vault, "Book")
        events = []
        se.run_all(vault, "Book", ["1", "2"], progress_callback=events.append)
    finally:
        se._run_batch = saved
    start = _start(events)
    assert (start["current"], start["total"], start["skipped"]) == (1, 2, 1), start
    done = [e for e in events if e.get("unit_done")]
    assert [(e["unit_done"], e["current"], e["total"]) for e in done] == [("2", 2, 2)], done


def test_batch_narration_measures_only_the_chapters_it_renders():
    statuses = {"1": {"status": "done"}, "2": {"status": "partial"}, "3": {"status": "done"},
                "4": {"status": "not_chunked"}}

    def render(vault, book, label, characters, progress_callback=None, cancel_event=None):
        progress_callback({"message": "resolved", "current": 0, "total": 4})
        progress_callback({"message": "batch", "current": 4, "total": 4})
        return {"status": "done", "done_chunks": 4, "total_chunks": 4}

    saved = (narration.chapter_status, narration.generate_chapter_narration,
             narration._try_pooled_run, narration.accepted_state)
    narration.chapter_status = lambda vault, book, label, characters: statuses[label]
    narration.generate_chapter_narration = render
    narration._try_pooled_run = lambda *a, **k: None
    narration.accepted_state = lambda *a, **k: None
    chapters = [{"index": i, "heading": f"Chapter {i}", "start": (i - 1) * 3000, "end": i * 3000,
                 "word_count": 3000} for i in range(1, 5)]
    events = []
    try:
        narration.generate_all_chapters_narration(
            "x" * 12000, chapters, [], Path(tempfile.mkdtemp()), "Book", progress_callback=events.append)
    finally:
        (narration.chapter_status, narration.generate_chapter_narration,
         narration._try_pooled_run, narration.accepted_state) = saved

    start = _start(events)
    assert (start["current"], start["total"], start["skipped"]) == (2, 4, 2), start
    chunk_steps = [e for e in events if e.get("unit")]
    assert [e["unit"] for e in chunk_steps] == ["2", "2"], "a chapter's chunk counts are its own share"
    done = [(e["unit_done"], e["current"]) for e in events if e.get("unit_done")]
    assert done == [("2", 3), ("4", 4)], done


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

"""Phase A keeps every worker busy: no batch barrier.

    .venv/bin/python tests/test_phase_a_rolling.py

It used to run a batch of `workers` units, wait for ALL of them, then start
the next batch. With two cards of different speed in the LLM pool, the faster
one sat idle at every batch boundary (measured 2026-10-02: the 4070 idled
about a third of each batch). Now the next unit starts the moment any one
finishes -- and it still sees the characters found before it.

No LLM: extraction is stubbed with timed answers.
"""
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling as cm  # noqa: E402

BOOK = "Book"


def _run(delays: dict, workers: int):
    """Run Phase A over units named after `delays` (label -> seconds the
    stubbed extraction takes). Returns (start order, the known characters
    each unit was given, results)."""
    vault = Path(tempfile.mkdtemp())
    labels = list(delays)
    text = "".join(f"[{label}]" for label in labels)
    units, pos = [], 0
    for label in labels:
        units.append({"label": label, "start": pos, "end": pos + len(label) + 2})
        pos += len(label) + 2
    started, seen, lock = [], {}, threading.Lock()

    def extract(unit_text, known, **kw):
        label = unit_text.strip("[]")
        with lock:
            started.append(label)
            seen[label] = known
        time.sleep(delays[label])
        return [{"name": f"Person {label}", "aliases": [], "age": "unknown", "sex": "male",
                 "voice_description": "plain", "evolving_traits": "x"}]

    saved = (cm.merge_short_chapters, cm.extract_chapter_characters, cm.resource_monitor.ensure_tts_not_loaded)
    cm.merge_short_chapters = lambda chapters, text=None, **kw: units
    cm.extract_chapter_characters = extract
    cm.resource_monitor.ensure_tts_not_loaded = lambda *a, **k: None
    try:
        results = cm.run_phase_a(text, [], BOOK, vault, progress_callback=lambda e: None,
                                 skip_existing=False, workers=workers)
    finally:
        cm.merge_short_chapters, cm.extract_chapter_characters, cm.resource_monitor.ensure_tts_not_loaded = saved
    return started, seen, results


def test_a_slow_unit_does_not_hold_the_others_back():
    """Two workers; A is slow. In batches, C waited for A. Rolling, C, D and E
    all run on the second worker while A is still going."""
    t = time.monotonic()
    started, seen, results = _run({"A": 1.2, "B": 0.1, "C": 0.1, "D": 0.1, "E": 0.1}, workers=2)
    elapsed = time.monotonic() - t
    assert started == ["A", "B", "C", "D", "E"], started
    assert all(results[label] for label in "ABCDE"), results
    # Batched: (A|B) 1.2 + (C|D) 0.1 + E 0.1 = 1.4 s. Rolling: A's 1.2 s, the
    # rest alongside it.
    assert elapsed < 1.35, f"took {elapsed:.2f}s -- the second worker waited for the slow unit"


def test_a_later_unit_sees_the_characters_found_before_it():
    started, seen, _ = _run({"A": 0.05, "B": 0.3, "C": 0.05}, workers=2)
    assert "Person A" not in seen["A"]
    assert "Person A" in seen["C"], "C started after A finished but was not told about A's character"
    assert "Person B" not in seen["C"], "B was still running when C started"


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

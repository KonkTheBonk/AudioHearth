"""A unit cancelled mid-way must be discarded, never written.

    .venv/bin/python tests/test_cancel_partial_unit.py

Scene chunking writes each unit's script together with a hash of its SOURCE
span, and `_unit_done` accepts any unit whose hash matches and whose lines
carry an `emotion`. A half-finished unit satisfies every one of those.

So writing a cancelled unit marks a truncated chapter permanently done, and
resume skips it: most of a chapter silently missing from the finished book,
with a green tick against it. Losing the in-flight work is the cheap outcome.

Found before it bit: five units were in flight on a real run and the operator
was about to press Cancel.
"""
import json
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import scene_chunking as sc  # noqa: E402

TEXT = "\n\n".join(f"Paragraph {i}. " + ("word " * 200) for i in range(40))
UNIT = {"label": "Book 1 1", "start": 0, "end": len(TEXT)}
CHAPTERS = [{"index": 0, "heading": "Chapter One", "start": 0, "end": len(TEXT),
             "volume": 1, "word_count": len(TEXT.split())}]


def fake_chunk(*a, **k):
    return [{"speaker": "Oracle", "text": "Hello.", "emotion": "neutral"}]


def run(cancel_after):
    """Run chunking into a temp vault, tripping cancel after N chunk calls."""
    v = Path(tempfile.mkdtemp())
    (v / "book" / "script").mkdir(parents=True)
    ev = threading.Event()
    calls = {"n": 0}
    original = sc.run_chunk

    def counting(*a, **k):
        calls["n"] += 1
        if calls["n"] >= cancel_after:
            ev.set()
        return fake_chunk()

    # run_phase_4 refuses to start while the TTS server has a model resident,
    # which is correct in production and makes this test depend on whether the
    # machine happens to be narrating. It failed for exactly that reason during
    # a real narration run -- a red suite that said nothing about the code.
    original_guard = sc.resource_monitor.ensure_tts_not_loaded
    sc.resource_monitor.ensure_tts_not_loaded = lambda *a, **k: None
    sc.run_chunk = counting
    try:
        sc.run_phase_4(TEXT, CHAPTERS, [{"name": "Oracle", "aliases": []}], v, "book",
                       progress_callback=lambda e: None, cancel_event=ev, workers=1)
    finally:
        sc.run_chunk = original
        sc.resource_monitor.ensure_tts_not_loaded = original_guard
    return v, calls["n"]


def test_cancelled_unit_writes_nothing():
    v, _ = run(cancel_after=2)
    script_dir = v / "book" / "script"
    scripts = list(script_dir.glob("Chapter *.json"))
    assert scripts == [], f"a cancelled unit was written: {[p.name for p in scripts]}"


def test_cancelled_unit_leaves_no_hash_sidecar():
    """The hash is what makes a partial script look done. It must not exist."""
    v, _ = run(cancel_after=2)
    hashes = list((v / "book" / "script").glob("*.hash"))
    assert hashes == [], f"a cancelled unit left a hash: {[p.name for p in hashes]}"


def test_cancelled_unit_is_not_done_on_resume():
    v, _ = run(cancel_after=2)
    status = sc.phase_4_status(TEXT, CHAPTERS, v, "book")
    assert [u["status"] for u in status] == ["pending"], status


def test_an_uncancelled_run_still_writes():
    """Proves the assertions above are about cancellation, not a broken run."""
    v, n = run(cancel_after=10_000)
    scripts = list((v / "book" / "script").glob("Chapter *.json"))
    assert len(scripts) == 1, [p.name for p in scripts]
    assert json.loads(scripts[0].read_text()), "wrote an empty script"
    status = sc.phase_4_status(TEXT, CHAPTERS, v, "book")
    assert [u["status"] for u in status] == ["done"], status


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

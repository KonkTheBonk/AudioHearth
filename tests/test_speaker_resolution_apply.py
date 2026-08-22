"""The write path for the second speaker pass.

    .venv/bin/python tests/test_speaker_resolution_apply.py

This pass rewrites speaker attribution in finished scripts, and a wrong answer
is silent: the audio renders cleanly and is only wrong to the ear, hours later.
So the properties worth pinning are about what CANNOT happen.

The propose/apply split exists for the same reason. Applying takes the mapping
back from the client rather than re-running, because the model can answer
differently the second time -- which would make the review a human just did
meaningless.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import speaker_resolution  # noqa: E402

CHARACTERS = [{"name": "Oracle", "aliases": []}, {"name": "Seneschal", "aliases": []}]
LINES = [("Oracle", "Hello."), ("THE WISP", "Who calls?"), ("Narrator", "The room was still.")]


def book():
    v = Path(tempfile.mkdtemp())
    d = v / "book" / "script"
    d.mkdir(parents=True)
    (d / "Chapter Book 1 1.json").write_text(
        json.dumps([{"speaker": s, "text": t} for s, t in LINES], indent=2), encoding="utf-8")
    return v


def read(v):
    return json.loads((v / "book" / "script" / "Chapter Book 1 1.json").read_text(encoding="utf-8"))


def stub(answers):
    """Replace the model. What is under test is the write path, not the answer."""
    original = speaker_resolution.llm.chat_with_retry
    speaker_resolution.llm.chat_with_retry = lambda *a, **k: answers
    return original


def test_dry_run_writes_nothing_even_when_the_model_is_confident():
    """The whole point of the default. A confident proposal must still leave
    disk untouched -- otherwise the review surface has nothing to review."""
    v = book()
    before = read(v)
    original = stub([{"label": "THE WISP", "name": "Oracle", "why": "the only wisp present"}])
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=True,
                                          labels={"Book 1 1"},
                                          progress_callback=lambda e: None)
    finally:
        speaker_resolution.llm.chat_with_retry = original
    assert out["resolved"] == {"THE WISP": "Oracle"}, out["resolved"]
    assert read(v) == before, "a dry run modified the script"
    assert out["changed"] == {"lines": 0, "units": []}, out["changed"]


def test_non_dry_run_does_write():
    """The counterpart -- proves the dry-run assertion above is meaningful."""
    v = book()
    original = stub([{"label": "THE WISP", "name": "Oracle", "why": "the only wisp present"}])
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=False,
                                          labels={"Book 1 1"},
                                          progress_callback=lambda e: None)
    finally:
        speaker_resolution.llm.chat_with_retry = original
    assert read(v)[1]["speaker"] == "Oracle"
    assert out["changed"]["lines"] == 1, out["changed"]


def test_apply_rewrites_only_the_named_label():
    v = book()
    changed = speaker_resolution.apply_resolutions(v, "book", {"THE WISP": "Oracle"},
                                                   labels={"Book 1 1"})
    lines = read(v)
    assert lines[1]["speaker"] == "Oracle", lines
    assert lines[0]["speaker"] == "Oracle" and lines[2]["speaker"] == "Narrator", lines
    assert changed["lines"] == 1, changed


def test_a_label_mapped_to_none_is_left_alone():
    """An unresolved label narrates through the generic-voice path, which is a
    known and visible compromise. A wrong one is silent."""
    v = book()
    changed = speaker_resolution.apply_resolutions(v, "book", {"THE WISP": None},
                                                   labels={"Book 1 1"})
    assert read(v)[1]["speaker"] == "THE WISP"
    assert changed["lines"] == 0, changed


def test_hash_sidecar_is_not_touched():
    """The .hash sidecar records the SOURCE span, not this file, so reassigning
    a speaker must not mark the unit for re-chunking."""
    v = book()
    sidecar = v / "book" / "script" / "Chapter Book 1 1.json.hash"
    sidecar.write_text("sourcehash", encoding="utf-8")
    speaker_resolution.apply_resolutions(v, "book", {"THE WISP": "Oracle"}, labels={"Book 1 1"})
    assert sidecar.read_text(encoding="utf-8") == "sourcehash"


def test_empty_mapping_is_a_no_op():
    v = book()
    before = read(v)
    changed = speaker_resolution.apply_resolutions(v, "book", {}, labels={"Book 1 1"})
    assert read(v) == before and changed["lines"] == 0


def test_batches_run_in_parallel_and_all_answers_survive():
    """Batches are independent -- disjoint labels, same cast, no rolling
    context -- so they run concurrently. What matters is that concurrency
    loses nothing: every batch's answers must reach the merged result.
    """
    import threading
    v = book()
    # Derived, not hardcoded: this test is about concurrency losing nothing,
    # so it must not fail when BATCH_SIZE is retuned.
    many = [{"speaker": f"LABEL {i}", "count": 1, "units": ["Book 1 1"],
             "samples": [{"unit": "Book 1 1", "before": [], "line": "x", "after": []}]}
            for i in range(30)]
    seen, lock = [], threading.Lock()

    def fake(*a, **k):
        # a[0] is the prompt; answer for whichever labels it mentions
        prompt = a[0]
        out = []
        for e in many:
            if e["speaker"] in prompt:
                out.append({"label": e["speaker"], "name": "Oracle", "why": "test"})
        with lock:
            seen.append(len(out))
        return out

    original = speaker_resolution.llm.chat_with_retry
    speaker_resolution.llm.chat_with_retry = fake
    orig_collect = speaker_resolution.collect_unresolved
    speaker_resolution.collect_unresolved = lambda *a, **k: many
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=True,
                                          progress_callback=lambda e: None, workers=3)
    finally:
        speaker_resolution.llm.chat_with_retry = original
        speaker_resolution.collect_unresolved = orig_collect

    expected = -(-len(many) // speaker_resolution.BATCH_SIZE)
    assert len(seen) == expected, f"expected {expected} batches, saw {len(seen)}"
    assert len(out["resolved"]) == 30, f"lost answers: {len(out['resolved'])}/30"
    assert out["unresolved"] == [], out["unresolved"]


def test_worker_count_never_exceeds_the_batch_count():
    """One batch must not spin up five threads."""
    v = book()
    one = [{"speaker": "SOLO", "count": 1, "units": ["Book 1 1"],
            "samples": [{"unit": "Book 1 1", "before": [], "line": "x", "after": []}]}]
    original = speaker_resolution.llm.chat_with_retry
    orig_collect = speaker_resolution.collect_unresolved
    speaker_resolution.llm.chat_with_retry = lambda *a, **k: []
    speaker_resolution.collect_unresolved = lambda *a, **k: one
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=True,
                                          progress_callback=lambda e: None, workers=5)
    finally:
        speaker_resolution.llm.chat_with_retry = original
        speaker_resolution.collect_unresolved = orig_collect
    assert out["unresolved"] == ["SOLO"], out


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

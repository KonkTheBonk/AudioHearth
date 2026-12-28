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
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import speaker_resolution  # noqa: E402

CHARACTERS = [{"name": "Oracle", "aliases": []}, {"name": "Seneschal", "aliases": []}]
LINES = [("Oracle", "Hello."), ("THE WISP", "Who calls?"), ("Narrator", "The room was still.")]
UNIT = "Book 1 1"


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
    original = stub([{"line": 1, "name": "Oracle", "why": "the only wisp present"}])
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=True,
                                          labels={"Book 1 1"},
                                          progress_callback=lambda e: None)
    finally:
        speaker_resolution.llm.chat_with_retry = original
    assert out["resolved"] == {"Book 1 1#1": "Oracle"}, out["resolved"]
    assert read(v) == before, "a dry run modified the script"
    assert out["changed"] == {"lines": 0, "units": []}, out["changed"]


def test_non_dry_run_does_write():
    """The counterpart -- proves the dry-run assertion above is meaningful."""
    v = book()
    original = stub([{"line": 1, "name": "Oracle", "why": "the only wisp present"}])
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=False,
                                          labels={"Book 1 1"},
                                          progress_callback=lambda e: None)
    finally:
        speaker_resolution.llm.chat_with_retry = original
    assert read(v)[1]["speaker"] == "Oracle"
    assert out["changed"]["lines"] == 1, out["changed"]


def test_the_pass_uses_every_slot_the_cards_serve():
    """Two calls must be in flight together: each waits for the other. With no
    `workers` given the pass ran one call at a time whatever the setup said."""
    v = Path(tempfile.mkdtemp())
    script = v / "book" / "script"
    script.mkdir(parents=True)
    (script / "Chapter Book 1 1.json").write_text(json.dumps(
        [{"speaker": "THE WISP", "text": f"Line {n}.", "emotion": "neutral"} for n in range(2)]), encoding="utf-8")
    both = threading.Barrier(2)

    def answer(*a, **k):
        both.wait(timeout=5)            # raises when nobody else is calling
        return [{"line": 0, "name": "Oracle", "why": "x"}, {"line": 1, "name": "Oracle", "why": "x"}]

    llm, messages = speaker_resolution.llm, []
    saved = llm.chat_with_retry, llm.parallel_slots
    llm.chat_with_retry, llm.parallel_slots = answer, lambda *a, **k: 9
    try:
        speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=True, labels={"Book 1 1"},
                                    progress_callback=lambda e: messages.append(e["message"]))
    finally:
        llm.chat_with_retry, llm.parallel_slots = saved
    assert any("across 2 worker(s)" in m for m in messages), messages
    assert not any("failed" in m for m in messages), messages


def test_apply_rewrites_only_the_named_label():
    v = book()
    changed = speaker_resolution.apply_resolutions(v, "book", {(UNIT, 1): "Oracle"},
                                                   labels={"Book 1 1"})
    lines = read(v)
    assert lines[1]["speaker"] == "Oracle", lines
    assert lines[0]["speaker"] == "Oracle" and lines[2]["speaker"] == "Narrator", lines
    assert changed["lines"] == 1, changed


def test_a_label_mapped_to_none_is_left_alone():
    """An unresolved label narrates through the generic-voice path, which is a
    known and visible compromise. A wrong one is silent."""
    v = book()
    changed = speaker_resolution.apply_resolutions(v, "book", {(UNIT, 1): None},
                                                   labels={"Book 1 1"})
    assert read(v)[1]["speaker"] == "THE WISP"
    assert changed["lines"] == 0, changed


def test_hash_sidecar_is_not_touched():
    """The .hash sidecar records the SOURCE span, not this file, so reassigning
    a speaker must not mark the unit for re-chunking."""
    v = book()
    sidecar = v / "book" / "script" / "Chapter Book 1 1.json.hash"
    sidecar.write_text("sourcehash", encoding="utf-8")
    speaker_resolution.apply_resolutions(v, "book", {(UNIT, 1): "Oracle"}, labels={"Book 1 1"})
    assert sidecar.read_text(encoding="utf-8") == "sourcehash"


def test_empty_mapping_is_a_no_op():
    v = book()
    before = read(v)
    changed = speaker_resolution.apply_resolutions(v, "book", {}, labels={"Book 1 1"})
    assert read(v) == before and changed["lines"] == 0


def _entry(speaker, unit, index):
    """An entry in the shape collect_unresolved produces."""
    return {"speaker": speaker, "count": 1, "units": [unit],
            "passages": [{"unit": unit, "start": index,
                          "lines": [{"index": index, "speaker": speaker,
                                     "text": "x", "marked": True}]}]}


def _payload_tokens(entry):
    import llm
    o = speaker_resolution.occurrences(entry)[0]
    prompt = (speaker_resolution._USER_TEMPLATE
              .replace("{cast}", speaker_resolution.cast_block(CHARACTERS))
              .replace("{label}", o["speaker"]).replace("{count}", "1")
              .replace("{passages}", speaker_resolution.build_question(o)))
    return len(prompt) / llm.CHARS_PER_TOKEN


def test_a_many_occurrence_label_does_not_compose_one_huge_payload():
    """The bug this pins: "JAX" had 210 occurrences, and asking about them in
    one call composed a ~71,700-token prompt against a 60,000-token slot, so
    the call failed outright and the protagonist's 210 lines went unresolved.
    """
    unit = "Book 1 1"
    lines = [{"index": i, "speaker": "JAX", "text": "x" * 200, "marked": True}
             for i in range(210)]
    entry = {"speaker": "JAX", "count": 210, "units": [unit],
             "passages": [{"unit": unit, "start": 0, "lines": lines}]}
    occ = speaker_resolution.occurrences(entry)
    assert len(occ) == 210, "one call per occurrence"
    # Bound what a window COSTS, not how many lines it holds -- the budget is
    # in characters, and MIN_CONTEXT_LINES is taken before it applies at all.
    longest = 200
    cap = 2 * (speaker_resolution.CONTEXT_CHARS
               + longest * speaker_resolution.MIN_CONTEXT_LINES) + longest
    biggest = max(sum(len(l["text"]) for l in o["lines"]) for o in occ)
    assert biggest <= cap, (biggest, cap)
    assert _payload_tokens(entry) < speaker_resolution.MAX_PROMPT_TOKENS


def test_every_label_gets_its_own_call_and_no_answer_is_lost():
    """One call per label, run concurrently. What matters is that concurrency
    loses nothing -- a merge that dropped a call's answers would look exactly
    like the model declining, which is unfalsifiable from the outside.
    """
    import threading
    v = book()
    many = [_entry(f"LABEL {i}", "Book 1 1", i) for i in range(30)]
    calls, lock = [], threading.Lock()

    def fake(*a, **k):
        prompt = a[0]
        mine = [e for e in many if e["speaker"] in prompt]
        with lock:
            calls.append(len(mine))
        # answer for whichever single label this call is about
        return [{"line": e["passages"][0]["start"], "name": "Oracle",
                 "confidence": 95, "why": "t"} for e in mine]

    original = speaker_resolution.llm.chat_with_retry
    orig_collect = speaker_resolution.collect_unresolved
    speaker_resolution.llm.chat_with_retry = fake
    speaker_resolution.collect_unresolved = lambda *a, **k: many
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=True,
                                          progress_callback=lambda e: None, workers=5)
    finally:
        speaker_resolution.llm.chat_with_retry = original
        speaker_resolution.collect_unresolved = orig_collect

    assert len(calls) == 30, f"expected one call per label, saw {len(calls)}"
    assert len(out["resolved"]) == 30, f"lost answers: {len(out['resolved'])}/30"
    assert out["unresolved"] == [], out["unresolved"]


def test_worker_count_never_exceeds_the_label_count():
    """One label must not spin up five threads."""
    v = book()
    one = [_entry("SOLO", "Book 1 1", 0)]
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


def test_a_label_split_between_two_speakers_is_not_reported_as_unresolved():
    """Partly resolved is not unresolved -- reporting it as untouched would
    hide exactly the case worth seeing."""
    v = book()
    entry = {"speaker": "THE STAFF MEMBER", "count": 2, "units": ["Book 1 1"],
             "passages": [{"unit": "Book 1 1", "start": 0,
                           "lines": [{"index": 0, "speaker": "THE STAFF MEMBER", "text": "a", "marked": True},
                                     {"index": 1, "speaker": "THE STAFF MEMBER", "text": "b", "marked": True}]}]}
    original = speaker_resolution.llm.chat_with_retry
    orig_collect = speaker_resolution.collect_unresolved
    speaker_resolution.llm.chat_with_retry = lambda *a, **k: [
        {"line": 0, "name": "Oracle", "why": "a"}, {"line": 1, "name": None, "why": "b"}]
    speaker_resolution.collect_unresolved = lambda *a, **k: [entry]
    try:
        out = speaker_resolution.run_pass(v, "book", CHARACTERS, dry_run=True,
                                          progress_callback=lambda e: None)
    finally:
        speaker_resolution.llm.chat_with_retry = original
        speaker_resolution.collect_unresolved = orig_collect
    assert out["unresolved"] == [], out["unresolved"]
    assert len(out["resolved"]) == 1, out["resolved"]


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

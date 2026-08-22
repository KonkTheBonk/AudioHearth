"""Second pass over speaker labels the first chunking pass could not resolve.

Issue #21. Chunking sees a ~250-word chunk and three lines of rolling tail.
Measured over the 81 unresolved lines of a real two-book run, the identifying
name was in that window 41% of the time and only in a +/-10 line window 56% of
the time -- so for most of them no prompt wording could have helped. This pass
gives them the whole cast and lines on both sides.

The tests below stub the model. What matters here is not whether it answers
well, but that a bad answer cannot rename anyone: a hallucinated character, a
label nobody asked about, or a decline must all leave the script untouched.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import speaker_resolution as sr  # noqa: E402

# Oracle deliberately does NOT list "the tiny form": that is the whole point.
# The label is a description the cast cannot match, which is what makes it
# reach this pass at all.
CAST = [
    {"name": "Oracle", "aliases": ["wisp"], "chapters_present": ["1"]},
    {"name": "Jack Sanguis", "aliases": ["Jax"], "chapters_present": ["1"]},
    {"name": "Narrator", "aliases": [], "chapters_present": ["1"]},
]

SCRIPT = [
    {"speaker": "JACK SANGUIS", "text": "Who is there?"},
    {"speaker": "THE TINY FORM", "text": "Only me."},
    {"speaker": "NARRATOR", "text": "Oracle folded her arms."},
]


def book():
    v = Path(tempfile.mkdtemp())
    d = v / "book" / "script"
    d.mkdir(parents=True)
    (d / "Chapter 1.json").write_text(json.dumps(SCRIPT))
    return v


def test_unresolved_labels_are_collected_with_context_both_ways():
    found = sr.collect_unresolved(book(), "book", CAST)
    labels = {e["speaker"] for e in found}
    assert "THE TINY FORM" in labels, labels
    entry = next(e for e in found if e["speaker"] == "THE TINY FORM")
    sample = entry["samples"][0]
    assert any("Who is there" in b for b in sample["before"]), "needs the line before"
    assert any("Oracle folded her arms" in a for a in sample["after"]), \
        "needs the line AFTER -- prose names a speaker after they speak at least as often"


def test_resolved_labels_are_not_collected():
    found = sr.collect_unresolved(book(), "book", CAST)
    assert "JACK SANGUIS" not in {e["speaker"] for e in found}


def test_one_question_per_label_not_per_line():
    """A label appearing 11 times is one question. Asking per line invites
    the same character being resolved differently in different places."""
    v = Path(tempfile.mkdtemp())
    d = v / "book" / "script"; d.mkdir(parents=True)
    (d / "Chapter 1.json").write_text(json.dumps(
        [{"speaker": "THE MAN", "text": f"line {i}"} for i in range(11)]))
    found = sr.collect_unresolved(v, "book", CAST)
    entry = next(e for e in found if e["speaker"] == "THE MAN")
    assert entry["count"] == 11
    assert len(found) == 1


def test_the_cast_block_separates_names_from_descriptors():
    block = sr.cast_block(CAST)
    assert "also called" in block and "Oracle" in block


def stub(answers):
    original = sr.llm.chat_with_retry
    sr.llm.chat_with_retry = lambda *a, **k: answers
    return original


def test_a_confident_answer_is_accepted():
    original = stub([{"label": "THE TINY FORM", "name": "Oracle", "why": "the only wisp present"}])
    try:
        entries = sr.collect_unresolved(book(), "book", CAST)
        got = sr.resolve_batch([e for e in entries if e["speaker"] == "THE TINY FORM"], CAST)
        assert got == {"THE TINY FORM": "Oracle"}, got
    finally:
        sr.llm.chat_with_retry = original


def test_a_declined_answer_changes_nothing():
    original = stub([{"label": "THE TINY FORM", "name": None, "why": "two wisps fit"}])
    try:
        entries = sr.collect_unresolved(book(), "book", CAST)
        assert sr.resolve_batch(entries, CAST) == {}
    finally:
        sr.llm.chat_with_retry = original


def test_a_hallucinated_character_is_rejected():
    """Accepting it would create a speaker matching nothing -- the exact
    failure this pass exists to remove."""
    original = stub([{"label": "THE TINY FORM", "name": "Gandalf", "why": "vibes"}])
    try:
        entries = sr.collect_unresolved(book(), "book", CAST)
        assert sr.resolve_batch(entries, CAST) == {}
    finally:
        sr.llm.chat_with_retry = original


def test_an_answer_about_a_label_nobody_asked_about_is_ignored():
    original = stub([{"label": "SOMEONE ELSE", "name": "Oracle", "why": "unasked"}])
    try:
        entries = sr.collect_unresolved(book(), "book", CAST)
        assert sr.resolve_batch(entries, CAST) == {}
    finally:
        sr.llm.chat_with_retry = original


def test_applying_rewrites_only_the_resolved_label():
    v = book()
    changed = sr.apply_resolutions(v, "book", {"THE TINY FORM": "Oracle"})
    assert changed["lines"] == 1
    lines = json.loads((v / "book" / "script" / "Chapter 1.json").read_text())
    assert [l["speaker"] for l in lines] == ["JACK SANGUIS", "Oracle", "NARRATOR"]


def test_applying_nothing_touches_nothing():
    v = book()
    before = (v / "book" / "script" / "Chapter 1.json").read_text()
    sr.apply_resolutions(v, "book", {})
    assert (v / "book" / "script" / "Chapter 1.json").read_text() == before


def test_dry_run_proposes_without_writing():
    v = book()
    original = stub([{"label": "THE TINY FORM", "name": "Oracle", "why": "the only wisp"}])
    try:
        before = (v / "book" / "script" / "Chapter 1.json").read_text()
        result = sr.run_pass(v, "book", CAST, dry_run=True)
        assert result["resolved"] == {"THE TINY FORM": "Oracle"}
        assert (v / "book" / "script" / "Chapter 1.json").read_text() == before
    finally:
        sr.llm.chat_with_retry = original


def test_rejects_a_character_who_is_not_in_that_chapter():
    """A real cast member placed in a chapter they never appear in.

    Observed live: "GIRL" in Book 1 4 was resolved to Jenny because "Marie is
    identified as the blonde, so the redhead must be Jenny" -- none of which
    appeared in the context shown. Jenny is a real character, so the
    hallucinated-name check passed her; she only appears in Book 1 6.01 and
    6.02-7. The reasoning is the part that cannot be trusted, so the check has
    to be on the data.
    """
    cast = [{"name": "Jenny", "chapters_present": ["Book 1 6.01", "Book 1 6.02-7"]},
            {"name": "Jax Sanguis", "chapters_present": ["Book 1 4"]}]
    entries = [{"speaker": "GIRL", "count": 1, "units": ["Book 1 4"],
                "samples": [{"unit": "Book 1 4", "before": [], "line": "x", "after": []}]}]
    original = stub([{"label": "GIRL", "name": "Jenny", "why": "the redhead must be Jenny"}])
    try:
        out = sr.resolve_batch(entries, cast)
    finally:
        sr.llm.chat_with_retry = original
    assert out == {}, out


def test_accepts_a_character_who_is_in_that_chapter():
    """The counterpart -- the guard must not reject a correct answer."""
    cast = [{"name": "Jenny", "chapters_present": ["Book 1 6.01"]},
            {"name": "Jax Sanguis", "chapters_present": ["Book 1 4"]}]
    entries = [{"speaker": "GIRL", "count": 1, "units": ["Book 1 4"],
                "samples": [{"unit": "Book 1 4", "before": [], "line": "x", "after": []}]}]
    original = stub([{"label": "GIRL", "name": "Jax Sanguis", "why": "the narrator"}])
    try:
        out = sr.resolve_batch(entries, cast)
    finally:
        sr.llm.chat_with_retry = original
    assert out == {"GIRL": "Jax Sanguis"}, out


def test_empty_chapters_present_is_not_treated_as_absence():
    """Missing data is not evidence. A character Phase A recorded nothing for
    must not be rejected everywhere."""
    cast = [{"name": "Ghost", "chapters_present": []}]
    entries = [{"speaker": "SOMEONE", "count": 1, "units": ["Book 1 4"],
                "samples": [{"unit": "Book 1 4", "before": [], "line": "x", "after": []}]}]
    original = stub([{"label": "SOMEONE", "name": "Ghost", "why": "named in the next line"}])
    try:
        out = sr.resolve_batch(entries, cast)
    finally:
        sr.llm.chat_with_retry = original
    assert out == {"SOMEONE": "Ghost"}, out


def _entry(speaker, count, n_samples):
    return {"speaker": speaker, "count": count, "units": ["Book 1 1"],
            "samples": [{"unit": "Book 1 1", "before": [], "line": f"{speaker}: line {i}",
                         "after": []} for i in range(n_samples)]}


def test_a_partial_view_of_a_label_is_disclosed():
    """The answer is applied to every line carrying the label, so the model
    must be told when it is only seeing some of them.

    Found live: "THE STAFF MEMBER" had six occurrences and was two people --
    Jax for the first three, Jonno for the last three. Exactly the first three
    were shown, the model answered "Jax", and it was right about every line it
    saw. The answer was then applied to three lines of Jonno's dialogue that
    were never in the prompt.
    """
    q = sr.build_question(_entry("THE STAFF MEMBER", 6, 3))
    assert "showing 3 of 6" in q, q.splitlines()[:2]
    assert "applied to ALL 6" in q, q.splitlines()[:2]
    assert "null" in q, q.splitlines()[:2]


def test_a_complete_view_says_nothing_extra():
    """No warning when every occurrence is present -- a note on every question
    is a note nobody reads."""
    q = sr.build_question(_entry("BARTENDER", 5, 5))
    assert "showing" not in q, q.splitlines()[:2]


def test_all_occurrences_are_collected_up_to_the_cap():
    """The cap was 3 while answers were applied to all N. It is now high enough
    that the great majority of labels are shown whole."""
    assert sr.MAX_SAMPLES_PER_LABEL >= 6, sr.MAX_SAMPLES_PER_LABEL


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

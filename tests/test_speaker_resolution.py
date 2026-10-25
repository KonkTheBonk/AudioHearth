"""Reading the script for a second pass over unresolved speakers.

    .venv/bin/python tests/test_speaker_resolution.py

The pass asks ONE label per call and answers PER LINE. Both were learned the
hard way:

  * Batching six labels into one call spliced six unrelated scenes into one
    context, and because labels cluster, each question's context contained the
    other labels being asked about -- rendered identically to resolved
    speakers, so a label was simultaneously an established fact and the
    question. The batching existed to amortise the cast block, which measured
    at ~5% of the prompt.

  * One answer per label cannot describe a label that covers two speakers, and
    "THE STAFF MEMBER" was Jax three times and Jonno three times inside one
    conversation.

These tests stub the model. What is under test is the question we ask and what
we do with the reply, not whether the model is any good.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import speaker_resolution as sr  # noqa: E402

CAST = [
    {"name": "Oracle", "aliases": ["the little one"], "descriptors": ["wisp"],
     "chapters_present": ["Book 1 1"]},
    {"name": "Jonno", "aliases": [], "chapters_present": ["Book 1 1"]},
]


def book(lines, label="Book 1 1"):
    v = Path(tempfile.mkdtemp())
    d = v / "book" / "script"
    d.mkdir(parents=True)
    (d / f"Chapter {label}.json").write_text(json.dumps(lines, indent=2), encoding="utf-8")
    return v


def line(speaker, text="..."):
    return {"speaker": speaker, "text": text}


def stub(answers):
    original = sr.llm.chat_with_retry
    sr.llm.chat_with_retry = lambda *a, **k: answers
    return original


# -- what we ask ------------------------------------------------------------

def test_context_is_collected_on_both_sides():
    """Prose names a speaker after they speak at least as often as before, so a
    backward-only tail is structurally unable to resolve half the cases."""
    lines = [line("Oracle", f"b{i}") for i in range(3)] + [line("THE WISP", "who?")] \
            + [line("Oracle", f"a{i}") for i in range(3)]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    got = [l["text"] for l in e[0]["passages"][0]["lines"]]
    assert "b0" in got and "a2" in got, got


def test_a_pronoun_label_is_asked_about_line_by_line_but_a_first_person_one_is_not():
    """"SHE" lines were skipped by narration while every tool, this pass
    included, ignored pronoun labels (2026-10-09). This pass decides each LINE
    from its passage, so it takes them; "I" goes to the Narrator anyway."""
    lines = [line("Oracle", "hello"), line("SHE", "Who are you?"), line("Jonno", "Me."),
             line("I", "I thought."), line("SIR", "Yes?")]
    asked = sorted(e["speaker"] for e in sr.collect_unresolved(book(lines), "book", CAST))
    assert asked == ["SHE", "SIR"], asked


def test_overlapping_occurrences_become_one_passage():
    """Six occurrences inside fourteen lines rendered the same passage 3.7
    times under separate headers, which reads as separate evidence."""
    lines = [line("NARRATOR")] * 5 + [line("THE WISP", f"x{i}") for i in range(6)] + [line("NARRATOR")] * 5
    e = sr.collect_unresolved(book(lines), "book", CAST)
    assert len(e[0]["passages"]) == 1, [len(p["lines"]) for p in e[0]["passages"]]
    assert e[0]["count"] == 6


def test_distant_occurrences_stay_separate():
    """Merging must not invent a passage that is not in the book.

    The gap is measured in the budget's own unit. Counting lines here would
    stop testing anything the day the window stopped counting them: 30 lines of
    "..." is 90 characters, well inside one window.
    """
    filler = "n" * 100
    far = 2 * (sr.CONTEXT_CHARS // len(filler) + sr.MIN_CONTEXT_LINES) + 2
    lines = ([line("THE WISP", "one")] + [line("NARRATOR", filler)] * far
             + [line("THE WISP", "two")])
    e = sr.collect_unresolved(book(lines), "book", CAST)
    assert len(e[0]["passages"]) == 2, len(e[0]["passages"])


def test_short_lines_reach_further_than_long_ones():
    """The whole point of budgeting in characters: a window over clipped
    dialogue should span more turns than one over dense narration, because the
    evidence per line is thinner. A fixed line count cannot do this."""
    def span(filler):
        lines = ([line("NARRATOR", filler)] * 40 + [line("THE WISP", "who?")]
                 + [line("NARRATOR", filler)] * 40)
        e = sr.collect_unresolved(book(lines), "book", CAST)
        return len(sr.occurrences(e[0])[0]["lines"])

    assert span("Yes.") > span("d" * 300), (span("Yes."), span("d" * 300))


def test_one_huge_neighbour_cannot_starve_the_window():
    """The inverse pathology. A 400-word narration line next to the unresolved
    one exhausts the budget by itself; without a floor the model would be left
    reasoning from a single turn of alternation."""
    wall = "w" * (sr.CONTEXT_CHARS * 2)
    lines = ([line("Jonno", "anchor")] * 3 + [line("NARRATOR", wall)]
             + [line("THE WISP", "who?")]
             + [line("NARRATOR", wall)] + [line("Jonno", "anchor")] * 3)
    e = sr.collect_unresolved(book(lines), "book", CAST)
    got = sr.occurrences(e[0])[0]["lines"]
    assert len(got) >= 2 * sr.MIN_CONTEXT_LINES + 1, len(got)
    assert any(l["text"] == "anchor" for l in got), "the floor must reach past the wall"


def test_only_the_asked_lines_are_marked():
    """A marked line is the question; an unmarked one is an anchor. Rendering
    them alike is how a label became its own context."""
    lines = [line("Jonno", "anchor"), line("THE WISP", "ask me"), line("Jonno", "anchor")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    rendered = sr.build_question(sr.occurrences(e[0])[0])
    assert ">>>" in rendered
    assert sum(1 for l in rendered.splitlines() if l.startswith(">>>")) == 1, rendered


def test_resolved_speakers_are_shown_as_anchors():
    """Jonno is named in the same scene the label appears in. He is the answer,
    so he has to be visible."""
    lines = [line("Jonno", "You're an idiot, lad"), line("THE WISP", "sorry")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    assert "Jonno" in sr.build_question(sr.occurrences(e[0])[0])


def test_resolved_labels_are_not_asked_about():
    lines = [line("Oracle", "hi"), line("the little one", "an alias")]
    assert sr.collect_unresolved(book(lines), "book", CAST) == []


def test_one_call_per_label():
    """Not a batch. Two labels are two questions, never one context."""
    lines = [line("THE WISP", "a"), line("NARRATOR"), line("THE FIGURE", "b")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    assert len(e) == 2, [x["speaker"] for x in e]
    for x in e:
        assert all(p["unit"] == "Book 1 1" for p in x["passages"])


def test_the_cast_block_separates_names_from_descriptors():
    block = sr.cast_block(CAST)
    assert "Oracle" in block and "wisp" in block


# -- what we accept ---------------------------------------------------------

def test_a_label_can_resolve_to_two_speakers():
    """The case the whole rewrite exists for: one label, two people, so each
    occurrence is asked and answered separately."""
    lines = [line("THE STAFF MEMBER", "mine"), line("NARRATOR"), line("THE STAFF MEMBER", "his")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    occ = sr.occurrences(e[0])
    assert len(occ) == 2, occ
    got = {}
    for o, answer in zip(occ, [("Oracle", "a"), ("Jonno", "b")]):
        original = stub([{"line": o["index"], "name": answer[0], "why": answer[1]}])
        try:
            got.update(sr.resolve_occurrence(o, CAST)["resolved"])
        finally:
            sr.llm.chat_with_retry = original
    assert got == {("Book 1 1", 0): ("Oracle", "THE STAFF MEMBER"),
                   ("Book 1 1", 2): ("Jonno", "THE STAFF MEMBER")}, got


def test_one_call_per_line_not_per_label():
    """A label with many occurrences must not compose one enormous payload --
    "JAX" had 210 occurrences and built a ~71,700-token prompt that could never
    fit a 60,000-token slot."""
    lines = [line("THE WISP", f"x{i}") for i in range(12)]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    assert e[0]["count"] == 12
    assert len(sr.occurrences(e[0])) == 12, "a label must be split into one call per line"


def test_each_call_still_sees_its_neighbours():
    """Splitting must not cost context: the window around one occurrence still
    contains the others, which is what shows an alternating conversation."""
    lines = [line("NARRATOR")] * 3 + [line("THE WISP", f"x{i}") for i in range(4)] + [line("NARRATOR")] * 3
    e = sr.collect_unresolved(book(lines), "book", CAST)
    first = sr.occurrences(e[0])[0]
    marked = [l for l in first["lines"] if l["marked"]]
    assert len(marked) == 1, "exactly one line is the question"
    assert len(first["lines"]) > 1, "its neighbours are still shown as context"


def test_a_declined_line_is_left_alone():
    lines = [line("THE WISP", "?")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    original = stub([{"line": 0, "name": None, "why": "two wisps fit"}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], CAST)["resolved"] == {}
    finally:
        sr.llm.chat_with_retry = original


def test_a_name_not_in_the_cast_is_rejected():
    lines = [line("THE WISP", "?")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    original = stub([{"line": 0, "name": "Gandalf", "why": "invented"}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], CAST)["resolved"] == {}
    finally:
        sr.llm.chat_with_retry = original


def test_a_line_nobody_asked_about_is_rejected():
    lines = [line("THE WISP", "?"), line("Oracle", "not a question")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    original = stub([{"line": 1, "name": "Jonno", "why": "unasked"}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], CAST)["resolved"] == {}
    finally:
        sr.llm.chat_with_retry = original


def test_rejects_a_character_who_is_not_in_that_chapter():
    """Observed live: "GIRL" in Book 1 4 resolved to Jenny because "Marie is
    the blonde, so the redhead must be Jenny" -- none of which was in the
    passage shown. Jenny is a real cast member, so the name check passed her;
    she only appears in Book 1 6.01. The reasoning is the untrustworthy part,
    so the check is on the data."""
    cast = [{"name": "Jenny", "chapters_present": ["Book 1 6.01"]}]
    lines = [line("GIRL", "my lord")]
    e = sr.collect_unresolved(book(lines, "Book 1 4"), "book", cast)
    original = stub([{"line": 0, "name": "Jenny", "why": "the redhead must be Jenny"}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], cast)["resolved"] == {}
    finally:
        sr.llm.chat_with_retry = original


def test_empty_chapters_present_is_not_treated_as_absence():
    """Missing data is not evidence."""
    cast = [{"name": "Ghost", "chapters_present": []}]
    lines = [line("SOMEONE", "?")]
    e = sr.collect_unresolved(book(lines), "book", cast)
    original = stub([{"line": 0, "name": "Ghost", "why": "named next line"}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], cast)["resolved"] == {("Book 1 1", 0): ("Ghost", "SOMEONE")}
    finally:
        sr.llm.chat_with_retry = original


def test_a_low_confidence_answer_becomes_a_choice_not_an_answer():
    """An answer the model scores low must not be applied on its own -- but it
    is still a narrowing worth showing, so it goes to the human as an option
    rather than being thrown away."""
    lines = [line("THE WISP", "?")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    original = stub([{"line": 0, "name": "Oracle", "confidence": 40, "why": "might be"}])
    try:
        out = sr.resolve_occurrence(sr.occurrences(e[0])[0], CAST)
    finally:
        sr.llm.chat_with_retry = original
    assert out["resolved"] == {}, out["resolved"]
    assert out["choice"] and [o["name"] for o in out["choice"]["options"]] == ["Oracle"], out["choice"]


def test_a_confident_answer_is_accepted():
    lines = [line("THE WISP", "?")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    original = stub([{"line": 0, "name": "Oracle", "confidence": 90, "why": "named next line"}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], CAST)["resolved"] == {("Book 1 1", 0): ("Oracle", "THE WISP")}
    finally:
        sr.llm.chat_with_retry = original


def test_an_answer_without_confidence_still_works():
    """The field is optional -- an older or terser reply must not be discarded."""
    lines = [line("THE WISP", "?")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    original = stub([{"line": 0, "name": "Oracle", "why": "named next line"}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], CAST)["resolved"] == {("Book 1 1", 0): ("Oracle", "THE WISP")}
    finally:
        sr.llm.chat_with_retry = original


def test_alternatives_do_not_become_an_answer():
    """Offering two candidates is a way of declining, not of picking one."""
    lines = [line("THE WISP", "?")]
    e = sr.collect_unresolved(book(lines), "book", CAST)
    original = stub([{"line": 0, "name": None, "confidence": 0, "why": "either wisp",
                      "alternatives": [{"name": "Oracle", "confidence": 55},
                                       {"name": "Jonno", "confidence": 40}]}])
    try:
        assert sr.resolve_occurrence(sr.occurrences(e[0])[0], CAST)["resolved"] == {}
    finally:
        sr.llm.chat_with_retry = original


def test_the_cast_block_lists_chapters_and_marks_this_one():
    """"appears in 4 chapter(s)" is not actionable -- it says a character is
    minor, not whether they could be in THIS scene."""
    cast = [{"name": "Oracle", "chapters_present": ["Book 1 1", "Book 1 9"]}]
    block = sr.cast_block(cast, here="Book 1 9")
    assert "Book 1 1, Book 1 9" in block, block
    assert "ALSO IN THIS CHAPTER" in block, block
    assert "chapter(s)" not in block, block
    assert "ALSO IN THIS CHAPTER" not in sr.cast_block(cast, here="Book 1 4")


def test_the_narrator_is_not_a_candidate():
    """Every marked line is dialogue -- collect_unresolved skips narration --
    so answering "Narrator" gives a character's spoken words the narrating
    voice.

    It has to be absent from the cast block, not merely unchosen: the
    script-derived presence map puts NARRATOR in every chapter, so its row
    showed as "ALSO IN THIS CHAPTER" on every call and became the most
    plausible-looking name in the list. THE WARRIOR and THE STAFF MEMBER were
    both pulled off correct answers onto it.
    """
    cast = [{"name": "Narrator", "chapters_present": ["Book 1 1"]},
            {"name": "Jax Sanguis", "chapters_present": ["Book 1 1"]}]
    block = sr.cast_block(cast, here="Book 1 1")
    assert "Narrator" not in block, block
    assert "Jax Sanguis" in block, block


def test_an_answer_of_narrator_is_rejected():
    cast = [{"name": "Narrator", "chapters_present": ["Book 1 1"]},
            {"name": "Jax Sanguis", "chapters_present": ["Book 1 1"]}]
    lines = [line("THE WARRIOR", "Catch!")]
    e = sr.collect_unresolved(book(lines), "book", cast)
    original = stub([{"line": 0, "name": "Narrator", "confidence": 95, "why": "the I of the passage"}])
    try:
        out = sr.resolve_occurrence(sr.occurrences(e[0])[0], cast)
    finally:
        sr.llm.chat_with_retry = original
    assert out["resolved"] == {}, out["resolved"]



def test_a_label_answered_two_ways_in_one_unit_is_reported():
    # #27, the JAILOR case: two lines resolved, four declined, in one chapter.
    todo = [{"unit": "Book 1 28-29", "index": i, "speaker": "JAILOR"} for i in (182, 186, 188, 190)] + \
           [{"unit": "Book 1 28-29", "index": 200, "speaker": "GUARD"},
            {"unit": "Book 1 30", "index": 5, "speaker": "JAILOR"},
            {"unit": "Book 1 31", "index": 7, "speaker": "CREW MEMBER"},
            {"unit": "Book 1 31", "index": 9, "speaker": "CREW MEMBER"}]
    resolved = {("Book 1 28-29", 182): ("The Elite Soldier", "JAILOR"),
                ("Book 1 28-29", 186): ("The Elite Soldier", "JAILOR"),
                ("Book 1 30", 5): ("The Elite Soldier", "JAILOR"),
                ("Book 1 31", 7): ("Barrett", "CREW MEMBER")}
    choices = [{"unit": "Book 1 31", "index": 9, "label": "CREW MEMBER", "options": []}]
    found = sr.splits(todo, resolved, choices)
    assert found == [
        {"unit": "Book 1 28-29", "label": "JAILOR", "lines": [
            {"index": 182, "name": "The Elite Soldier"}, {"index": 186, "name": "The Elite Soldier"},
            {"index": 188, "name": None}, {"index": 190, "name": None}]},
        {"unit": "Book 1 31", "label": "CREW MEMBER", "lines": [{"index": 7, "name": "Barrett"}, {"index": 9, "name": "?"}]},
    ], found
    agreed = sr.splits(todo[:2], resolved, [])
    assert agreed == [], "every line the same way is not a split"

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

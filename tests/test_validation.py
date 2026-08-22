"""Semantic validation of model output.

Issue #17. Every silent failure this project has hit produced output that
parsed cleanly and was wrong, so type checking never had a chance at any of
them. These cases are built from the real failures rather than invented:

* a chunking response that dropped a 13-word narration clause while returning
  valid JSON with plausible speakers and sensible emotions (found by running
  the pipeline's own prompt through a frontier model, `local/benchmark/`);
* the same failure at scale in the pipeline's own output -- 13 of 58 units
  missing runs of 10 to 29 consecutive prose words, entire speeches gone;
* Phase B1 returning 501 clusters for 501 notes, a correct partition that
  merged nothing and produced a cast of 539 entries for 116 people.

The thresholds are calibrated, not chosen: across a real 58-unit book the
median longest missing run is 2 words (punctuation and normalisation noise)
while genuine dropped dialogue ran 18-29.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import validation as v  # noqa: E402

SOURCE = ("I liked these assholes, I decided. I tapped a drunk on the shoulder. "
          "\"Here, mate. Come on, wakey, wakey!\" He blinked up at me blearily "
          "before yawning and hauling himself to his feet. \"What time is it?\" "
          "he slurred at me, weaving a little unsteadily as he tried to focus.")


def lines(*pairs):
    return [{"speaker": s, "text": t} for s, t in pairs]


def test_faithful_output_passes():
    payload = lines(("NARRATOR", SOURCE))
    assert v.chunk_lines(payload, SOURCE) == []


def test_a_dropped_clause_is_caught():
    """The real haiku failure: everything except the final clause."""
    kept = SOURCE.replace(" he slurred at me, weaving a little unsteadily as he tried to focus.", "")
    problems = v.chunk_lines(lines(("NARRATOR", kept)), SOURCE)
    assert problems, "a dropped clause must be reported"
    assert any("consecutive words missing" in p for p in problems), problems
    assert any("he slurred at me" in p for p in problems), "report should quote the missing text"


def test_notation_expanded_into_speech_is_not_a_violation():
    """The prompt asks for what the voice SAYS, so "600s 68/100" becoming
    "six hundred seconds, sixty eight out of one hundred" is correct. Real
    output does this constantly; flagging it would fail most units."""
    src = "His timer read 600s and his focus sat at 68/100 before the fight."
    spoken = ("His timer read six hundred seconds and his focus sat at "
              "sixty eight out of one hundred before the fight.")
    assert v.chunk_lines(lines(("NARRATOR", spoken)), src) == []


def test_small_rewording_is_tolerated():
    """Sonnet rewrote a pronoun into a name. No content is lost, and a check
    strict enough to catch it would fire on ordinary punctuation handling."""
    reworded = SOURCE.replace("he slurred at me", "the drunk slurred at me")
    assert v.chunk_lines(lines(("NARRATOR", reworded)), SOURCE) == []


def test_missing_speaker_or_text_is_caught():
    assert any("no speaker" in p for p in v.chunk_lines([{"speaker": "", "text": "hi"}], "hi"))
    assert any("no text" in p for p in v.chunk_lines([{"speaker": "JACK", "text": "  "}], "hi"))


def test_wrong_shapes_are_caught():
    assert v.chunk_lines({"speaker": "JACK"}, SOURCE)
    assert v.chunk_lines(["just a string"], SOURCE)
    assert v.chunk_lines([], SOURCE), "an empty list for a real chunk is a failure"


def test_empty_source_is_not_a_failure():
    assert v.chunk_lines([], "   ") == []


def test_wholesale_loss_is_caught_even_without_one_long_run():
    """Coverage catches death by a thousand cuts, where no single gap trips
    the run check but most of the passage is gone."""
    words = SOURCE.split()
    every_other = " ".join(words[::2])
    assert v.chunk_lines(lines(("NARRATOR", every_other)), SOURCE)


# --------------------------------------------------------------- clustering

def notes(n, distinct):
    return [{"character": f"person{i % distinct}"} for i in range(n)]


def test_one_cluster_per_note_is_rejected():
    """The exact B1 failure: 501 clusters for 501 notes."""
    n = notes(501, 116)
    degenerate = [{"canonical_name": f"c{i}", "members": [i]} for i in range(501)]
    problems = v.cluster_partition(degenerate, n)
    assert problems and "nothing was merged" in problems[0], problems


def test_a_real_clustering_passes():
    n = notes(501, 116)
    healthy = [{"canonical_name": f"person{i}",
                "members": [j for j in range(501) if j % 116 == i]} for i in range(116)]
    assert v.cluster_partition(healthy, n) == []


def test_out_of_range_members_are_caught():
    n = notes(10, 5)
    assert v.cluster_partition([{"canonical_name": "x", "members": [99]}], n)


def test_small_casts_are_not_penalised():
    """A five-note book where nobody repeats is legitimate, not degenerate --
    the degeneracy rule must not fire on tiny inputs."""
    n = notes(5, 5)
    singles = [{"canonical_name": f"c{i}", "members": [i]} for i in range(5)]
    assert v.cluster_partition(singles, n) == []


# ------------------------------------------------- extraction and profiles

def test_empty_extraction_is_valid_not_a_failure():
    """Load-bearing. run_phase_a must be able to tell "no characters here"
    from "every attempt failed" -- it writes a done-marker for the first and
    deliberately none for the second. Conflating them once cached five failed
    units as done, skipping them on every later run."""
    assert v.extracted_characters([]) == []


def test_extraction_shape_problems_are_caught():
    assert v.extracted_characters({"name": "Jack"})
    assert any("no name" in p for p in v.extracted_characters([{"age": 40}]))
    assert v.extracted_characters(["Jack"])


def test_the_same_character_twice_in_one_response_is_caught():
    """Enumerating mentions rather than characters -- the duplicates become
    separate notes and separate B1 clusters."""
    problems = v.extracted_characters([{"name": "Jack"}, {"name": "jack"}])
    assert problems and "more than once" in problems[0], problems


def test_a_profile_needs_a_name():
    """write_final_character_note keys the page on it, so an unnamed profile
    becomes None.md or collides with another character's page."""
    assert any("no name" in p for p in v.consolidated_profile({"age": "40"}))
    assert v.consolidated_profile({"name": "Jack Sanguis"}) == []


def test_a_profile_with_malformed_aliases_is_caught():
    assert v.consolidated_profile({"name": "Jack", "aliases": "Jax"})
    assert v.consolidated_profile({"name": "Jack", "aliases": ["Jax"]}) == []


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

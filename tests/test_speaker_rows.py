"""What the Speakers tab says about an unplaced name (speaker_rows.js, in node).

    .venv/bin/python tests/test_speaker_rows.py

The case it was rebuilt for: HANK, 19 lines, 18 answered "Quindolin", one not
answered. The old screen said "0 left as they are", promised that one a generic
voice (narration skips it), tagged lines "split", and still listed HANK as
unmatched below.
"""
import json
import subprocess
import sys
from pathlib import Path

MODULE = Path(__file__).resolve().parent.parent / "web" / "static" / "v2" / "js" / "speaker_rows.js"


def rows(labels, proposal=None, identity=None, picks=None):
    summary = {"labels": [{"speaker": s, "units": ["1"], "generic": s == "SHE",
                           "lines": [{"unit": "1", "index": i, "text": "x"} for i in idx]} for s, idx in labels.items()]}
    script = (f"import {{ speakerRows, lineResolutions, lineKey }} from {json.dumps(MODULE.as_uri())};"
              f"const r = speakerRows({json.dumps(summary)}, {json.dumps(identity or {})}, {json.dumps(proposal)});"
              f"const picks = new Map({json.dumps(picks or [])}.map(([i, n]) => [lineKey('1', i), n]));"
              f"console.log(JSON.stringify(r.map(x => ({{...x, save: lineResolutions(x, picks)}}))));")
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def said(label, **answers):
    return {"resolved_keys": [["1", int(k[1:]), n, label] for k, n in answers.items()], "choices": [], "unresolved": []}


def test_one_person_and_an_unanswered_line_offers_the_whole_name():
    [r] = rows({"HANK": [1, 2, 3]}, said("HANK", _1="Quindolin", _2="Quindolin"))
    assert r["only"] == "Quindolin" and r["unanswered"] == 1 and r["count"] == 3, r
    assert r["save"] == [["1", 1, "Quindolin", "HANK"], ["1", 2, "Quindolin", "HANK"]], r


def test_two_people_are_never_given_away_whole():
    [r] = rows({"CREW": [1, 2, 3]}, said("CREW", _1="Smit", _2="Barrett", _3="Smit"))
    assert r["only"] is None
    assert r["people"] == [{"name": "Smit", "count": 2}, {"name": "Barrett", "count": 1}], r


def test_an_undecided_line_between_others_blocks_the_whole_name():
    p = said("CREW", _1="Smit")
    for options, only in ((["Barrett", "Oracle"], None), (["Smit", "Oracle"], "Smit")):
        p["choices"] = [{"unit": "1", "index": 2, "label": "CREW", "options": [{"name": o} for o in options]}]
        [r] = rows({"CREW": [1, 2]}, p)
        assert r["only"] == only and r["undecided"] == 1 and r["unanswered"] == 0, r


def test_a_name_placed_since_takes_its_suggestions_with_it():
    p = said("HANK", _1="Quindolin")
    assert rows({}, p) == []
    [r] = rows({"SHE": [1]}, p)
    assert not r["suggested"] and r["save"] == [] and r["generic"], "line 1 is another label now"


def test_a_name_asked_about_with_no_answer_says_so():
    [r] = rows({"HANK": [1, 2]}, {"resolved_keys": [], "choices": [], "unresolved": ["HANK"]})
    assert r["suggested"] and r["unanswered"] == 2 and r["only"] is None, r


def test_a_pick_overrides_the_suggestion_and_blank_leaves_the_line():
    [r] = rows({"HANK": [1, 2, 3]}, said("HANK", _1="Quindolin", _2="Quindolin"), picks=[[1, ""], [3, "Ronald"]])
    assert r["save"] == [["1", 2, "Quindolin", "HANK"], ["1", 3, "Ronald", "HANK"]], r


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except Exception as e:
            failures += 1
            print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

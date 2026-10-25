"""Chapter-label renaming: no stranded state, no collateral rewrites.

    .venv/bin/python tests/test_series_migration.py

Two failures are reproduced here as tests rather than described:

  * The two-phase rename (needed when a target is also a source, e.g.
    removing book 1 of 3 maps B2->B1 AND B3->B2) validated phase 2's targets
    only AFTER phase 1 had renamed every path to __mig__N. Phase 2 checks
    against a different `sources` set, so a pre-existing final target that
    phase 1 legitimately excused becomes a conflict there -- and the raise
    landed with the whole book under __mig__ names and no way back.

  * Label rewriting replaced every occurrence of the quoted label anywhere in
    a file. A single-chapter unit's label is a bare number, so a 40-chapter
    book migrating "40" -> "B1 40" would also rewrite a character whose `age`
    is the string "40". This cast has three such characters.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

# Audio paths resolve into the LOADED project otherwise (CLAUDE.md): pin a
# non-project so a rename here can never reach a real tree.
os.environ["AUDIOBOOK_PROJECT"] = tempfile.mkdtemp()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import series_migration as sm  # noqa: E402

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"  {name}: expected {want!r}, got {got!r}")


def _book(tmp: Path, labels) -> Path:
    book = tmp / "Book"
    for sub in ("script", "narration"):
        (book / sub).mkdir(parents=True, exist_ok=True)
    for label in labels:
        (book / f"Chapter {label}").mkdir(parents=True, exist_ok=True)
        (book / "script" / f"Chapter {label}.json").write_text("[]", encoding="utf-8")
    return book


def test_conflict_leaves_everything_at_its_original_name():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        book = _book(tmp, ["B2 1", "B3 1"])
        (book / "Chapter B1 1").mkdir()          # a final target that is NOT a source
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        try:
            sm.apply_label_map(tmp, "Book", {"B2 1": "B1 1", "B3 1": "B2 1"})
            check("conflicting map raises", False, True)
        except RuntimeError:
            pass
        stranded = sorted(p.name for p in book.glob("Chapter __mig__*"))
        check("no __mig__ directories left behind", stranded, [])
        check("originals still present",
              sorted(p.name for p in book.glob("Chapter B*")),
              ["Chapter B1 1", "Chapter B2 1", "Chapter B3 1"])


def test_two_phase_rename_succeeds():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        book = _book(tmp, ["B2 1", "B3 1"])
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        sm.apply_label_map(tmp, "Book", {"B2 1": "B1 1", "B3 1": "B2 1"})
        check("renumbered cleanly",
              sorted(p.name for p in book.glob("Chapter B*")),
              ["Chapter B1 1", "Chapter B2 1"])
        check("no __mig__ residue", sorted(p.name for p in book.glob("Chapter __mig__*")), [])


def test_label_rewrite_does_not_touch_unrelated_fields():
    note = "\n".join([
        "---",
        'character: "Rikka"',
        'aliases: ["4872", "the kid"]',
        'age: "40"',
        'chapters_present: ["40", "12"]',
        "---",
        "",
        "## Appears in",
        "- [[Chapter 40/Rikka]]",
    ])
    out = sm._rewrite_labels_in_text(note, {"40": "B1 40", "12": "B1 12"})
    check("chapters_present rewritten", 'chapters_present: ["B1 40", "B1 12"]' in out, True)
    check("wikilink rewritten", "[[Chapter B1 40/Rikka]]" in out, True)
    check("age left alone", 'age: "40"' in out, True)
    check("alias left alone", '"4872"' in out, True)


def test_json_rewrite_is_structural():
    doc = json.dumps([{"name": "Rikka", "age": "40", "aliases": ["4872"],
                       "chapters_present": ["40", "12"]}])
    out = json.loads(sm._rewrite_labels_in_json(doc, {"40": "B1 40", "12": "B1 12"}))
    check("chapters_present mapped", out[0]["chapters_present"], ["B1 40", "B1 12"])
    check("age untouched", out[0]["age"], "40")
    check("alias untouched", out[0]["aliases"], ["4872"])


def test_relabel_moves_every_rewrite_layer():
    """Seen live: a crawl append relabelled "Book 1 43-44" -> "43-45" and moved
    the notes, script and narration, but every accepted rewrite and vocal
    event stayed under the old label, where nothing reads it any more."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        book = _book(tmp, ["Book 1 43-44", "Book 1 42"])
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        patches = book / "script" / "patches"
        layers = [patches / "accepted", patches / "pending", patches / "events",
                  patches / "breeze" / "accepted", patches / "breeze" / "pending", book / "script" / "enhanced"]
        for layer in layers:
            layer.mkdir(parents=True, exist_ok=True)
            for label in ("Book 1 43-44", "Book 1 42"):
                (layer / f"Chapter {label}.json").write_text(
                    json.dumps({"label": label, "changes": {"0": {"text": "x"}}}), encoding="utf-8")
        for pending in (patches / "pending", patches / "breeze" / "pending"):
            (pending / "_covered.json").write_text(json.dumps(["Book 1 42", "Book 1 43-44"]))
        ledgers = [layer / "_applied.json" for layer in layers[:2] + layers[3:5]]
        for ledger in ledgers:
            ledger.write_text(json.dumps({"Book 1 42": {"source_sha": "a"}, "Book 1 43-44": {"source_sha": "b"}}))
        (book / "enhancement_prompts.json").write_text(json.dumps([
            {"id": "a", "text": "t", "span": {"from": "Book 1 43-44", "to": None}},
            {"id": "b", "text": "t", "span": {"from": "Book 1 42", "to": "Book 1 43-44"}},
            {"id": "c", "text": "t", "span": None},
        ]))

        sm.apply_label_map(tmp, "Book", {"Book 1 43-44": "Book 1 43-45"})

        for layer in layers:
            where = str(layer.relative_to(book))
            check(f"{where}: old label gone", (layer / "Chapter Book 1 43-44.json").exists(), False)
            moved = layer / "Chapter Book 1 43-45.json"
            check(f"{where}: moved", moved.is_file(), True)
            if moved.is_file():
                check(f"{where}: own label rewritten", json.loads(moved.read_text())["label"], "Book 1 43-45")
            check(f"{where}: untouched unit keeps its own label",
                  json.loads((layer / "Chapter Book 1 42.json").read_text())["label"], "Book 1 42")
        for pending in (patches / "pending", patches / "breeze" / "pending"):
            check(f"{pending.relative_to(book)}/_covered.json",
                  json.loads((pending / "_covered.json").read_text()), ["Book 1 42", "Book 1 43-45"])
        for ledger in ledgers:
            check(f"{ledger.relative_to(book)} keys", json.loads(ledger.read_text()),
                  {"Book 1 42": {"source_sha": "a"}, "Book 1 43-45": {"source_sha": "b"}})
        spans = [p["span"] for p in json.loads((book / "enhancement_prompts.json").read_text())]
        check("prompt spans follow the label", spans,
              [{"from": "Book 1 43-45", "to": None}, {"from": "Book 1 42", "to": "Book 1 43-45"}, None])


def test_relabel_refuses_a_rewrite_layer_target_that_exists():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        book = _book(tmp, ["1-2"])
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        accepted = book / "script" / "patches" / "accepted"
        accepted.mkdir(parents=True)
        (accepted / "Chapter 1-2.json").write_text("{}")
        (accepted / "Chapter 1-3.json").write_text("{}")
        try:
            sm.apply_label_map(tmp, "Book", {"1-2": "1-3"})
            check("an existing patch at the target is a conflict", False, True)
        except RuntimeError:
            pass
        check("nothing moved", (book / "script" / "Chapter 1-2.json").is_file(), True)


def main() -> int:
    # Scans globals() rather than calling a hardcoded list. The list version
    # ran every test it named -- but silently ignored any test added
    # afterwards, and the fabricated `total` could not notice: a deliberately
    # failing probe appended to this file reported "30/30 passed", exit 0.
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
        except AssertionError as e:
            failures.append(f"  {name}: {e}")
    print(f"{'FAILED' if failures else 'OK'} -- {len(failures)} failure(s)")
    for f in failures:
        print(f)
    return 1 if failures else 0



def _json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_finished_flags_follow_a_relabel():
    # #70: the finished-chapter flags stayed under the old labels, so a
    # renumbered chapter lost its mark. A flag already under a target label
    # belongs to a chapter that is gone: the moved one wins.
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        _book(tmp, ["B2 1", "B3 1"])
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        flags = sm._audio_trees(tmp, "Book")[0][0] / ".accepted.json"
        _json(flags, {"B2 1": "h2", "B3 1": None, "B1 1": "gone"})
        sm.apply_label_map(tmp, "Book", {"B2 1": "B1 1", "B3 1": "B2 1"})
        check("finished flags renamed", _read(flags), {"B1 1": "h2", "B2 1": None})
        _json(flags, ["B2 1", "B9 9"])                     # the original list shape
        sm.apply_label_map(tmp, "Book", {"B2 1": "B4 1"})
        check("list-shaped flags renamed", _read(flags), ["B4 1", "B9 9"])


def test_removing_a_volume_then_renumbering_keeps_the_next_ones_state():
    # #70: deleting a volume left its rewrites and label-keyed entries behind,
    # so renumbering the next volume onto those labels either refused (a patch
    # file "already exists") or inherited the removed chapter's state.
    import script_enhancement as se
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        _book(tmp, ["B1 1", "B2 1"])
        sm.NARRATION_OUTPUT_ROOT = tmp / "out"
        accepted = se.patch_dir(tmp, "Book", "accepted", "both")
        for label, marker in (("B1 1", "one"), ("B2 1", "two")):
            _json(accepted / f"Chapter {label}.json", {"label": label, "marker": marker})
        ledger = se._applied_path(tmp, "Book", "accepted", "both")
        _json(ledger, {"B1 1": {"sha": 1}, "B2 1": {"sha": 2}})
        covered = se._covered_path(tmp, "Book", "both")
        _json(covered, ["B1 1", "B2 1"])
        flags = sm._audio_trees(tmp, "Book")[0][0] / ".accepted.json"
        _json(flags, {"B1 1": "h1", "B2 1": "h2"})

        sm.delete_volume_artifacts(tmp, "Book", ["B1 1"])
        check("removed chapter's rewrite gone", (accepted / "Chapter B1 1.json").exists(), False)
        check("removed chapter's flag gone", _read(flags), {"B2 1": "h2"})
        check("removed chapter's ledger entry gone", _read(ledger), {"B2 1": {"sha": 2}})
        check("removed chapter's coverage gone", _read(covered), ["B2 1"])

        sm.apply_label_map(tmp, "Book", {"B2 1": "B1 1"})     # used to refuse: the old patch was in the way
        check("renumbered rewrite", _read(accepted / "Chapter B1 1.json"), {"label": "B1 1", "marker": "two"})
        check("renumbered flag", _read(flags), {"B1 1": "h2"})
        check("renumbered ledger", _read(ledger), {"B1 1": {"sha": 2}})

if __name__ == "__main__":
    raise SystemExit(main())

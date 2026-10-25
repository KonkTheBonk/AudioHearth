"""An established character survives re-extraction: name, voice and identity.

    .venv/bin/python tests/test_frozen_cast.py

Phase B used to recompute the cast from the notes on every run, keeping the
existing one only through after-the-fact guards. Both failed live:

  * Brightblade: "Jack Sanguis" became "Jax Sanguis".
  * Reluctantly Isekai'd (2026-10-10): a duplicate "Yula Frostweaver" (aliases:
    Yula) existed beside the voiced "Yula" (Breeze seed 1003). Re-clustering
    put all of Yula's notes under "Yula Frostweaver", "Yula" was dropped, her
    seed and design were not carried, and her voice folder was orphaned.

Every character in characters.json is now frozen (character_modeling
assign_to_frozen / freeze_merge); what a run would have changed instead is a
proposal (lib/cast_proposals.py). B1 and B2 are stubbed; temp dirs only.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
# has_voice looks for clips in the loaded project's voices tree otherwise.
os.environ["AUDIOBOOK_PROJECT"] = tempfile.mkdtemp()

import breeze_casting  # noqa: E402
import cast_proposals  # noqa: E402
import character_modeling as cm  # noqa: E402

cm.llm.parallel_slots = lambda *a, **k: 2   # never the live servers


def _book(notes: dict, cast: list) -> Path:
    """`notes` = {chapter label: [(name, aliases, extra frontmatter)]}."""
    v = Path(tempfile.mkdtemp())
    for label, entries in notes.items():
        d = v / "book" / f"Chapter {label}"
        d.mkdir(parents=True)
        for name, aliases, extra in entries:
            fields = {"character": name, "aliases": aliases, "age": "unknown", "sex": "female",
                      "voice_description": f"{name}'s voice", **extra}
            body = "\n".join(f"{k}: {json.dumps(val)}" for k, val in fields.items())
            (d / f"{cm._safe_filename(name)}.md").write_text(f"---\n{body}\n---\nThey spoke.\n", encoding="utf-8")
    (v / "book" / "characters.json").write_text(json.dumps(cast), encoding="utf-8")
    return v


class Stubs:
    """B1 and B2 without a model. B2 answers with the first note's name (as a
    model renaming the character would) and the notes' own age/sex."""

    def __init__(self, clusters=None, profile=None):
        self.b1_calls, self.b2_calls = [], []
        self.clusters, self.profile = clusters, profile or {}

    def cluster(self, notes, *a, **k):
        self.b1_calls.append([n["character"] for n in notes])
        if self.clusters is not None:
            return self.clusters(notes)
        return cm.default_clusters(notes)

    def consolidate(self, member_notes, *a, **k):
        self.b2_calls.append(sorted(n["character"] for n in member_notes))
        first = member_notes[0]
        return {"name": first["character"], "aliases": sorted({a for n in member_notes for a in n.get("aliases") or []}),
                "age": first.get("age"), "sex": first.get("sex"), "voice_description": "consolidated",
                "character_arc": "arc", **self.profile}

    def run(self, v):
        saved = cm.cluster_aliases, cm.consolidate_character, cm.resource_monitor.ensure_tts_not_loaded
        cm.cluster_aliases, cm.consolidate_character = self.cluster, self.consolidate
        cm.resource_monitor.ensure_tts_not_loaded = lambda *a, **k: None
        events = []
        try:
            cm.run_phase_b(v, "book", progress_callback=events.append, skip_existing=True)
        finally:
            cm.cluster_aliases, cm.consolidate_character, cm.resource_monitor.ensure_tts_not_loaded = saved
        return {c["name"]: c for c in json.loads((v / "book" / "characters.json").read_text())}, events


YULA = {"name": "Yula", "aliases": [], "sex": "female", "age": "young adult", "voice_mode": "main",
        "breeze": {"seed": 1003, "design": "A young woman, bright and quick."}, "vocal_trait": "breathy"}
FROSTWEAVER = {"name": "Yula Frostweaver", "aliases": ["Yula"], "sex": "female", "age": "young adult",
               "voice_mode": "supporting"}


def test_the_yula_reproduction():
    v = _book({"1": [("Yula", [], {})], "2": [("Yula Frostweaver", ["Yula"], {})]}, [YULA, FROSTWEAVER])
    stubs = Stubs()
    cast, _ = stubs.run(v)
    assert set(cast) == {"Yula", "Yula Frostweaver"}, sorted(cast)
    assert cast["Yula"]["breeze"] == YULA["breeze"], "Yula's seed and design must survive"
    assert cast["Yula"]["voice_mode"] == "main" and cast["Yula"]["vocal_trait"] == "breathy"
    assert stubs.b1_calls == [], f"every note belongs to an established character: {stubs.b1_calls}"
    open_ = cast_proposals.open_ones(v, "book")
    assert [(p["kind"], p["names"]) for p in open_] == [("duplicate", ["Yula", "Yula Frostweaver"])], open_

    # A second run finds the same thing and does not propose it twice.
    stubs.run(v)
    assert len(cast_proposals.read(v, "book")) == 1


def test_a_merge_keeping_the_unvoiced_character_adopts_the_voice():
    kept = dict(FROSTWEAVER)
    donor = cm.adopt_voice(kept, [YULA, FROSTWEAVER])
    assert donor == "Yula"
    assert kept["breeze"] == YULA["breeze"] and kept["breeze"] is not YULA["breeze"]
    assert kept["voice_mode"] == "main"

    kept_voiced = dict(YULA)
    assert cm.adopt_voice(kept_voiced, [YULA, FROSTWEAVER]) is None, "a voiced character keeps its own"
    assert kept_voiced == YULA


def test_a_merge_closes_the_proposal():
    v = _book({"1": [("Yula", [], {})], "2": [("Yula Frostweaver", ["Yula"], {})]}, [YULA, FROSTWEAVER])
    Stubs().run(v)
    assert cast_proposals.resolve_merged(v, "book", ["Yula", "Yula Frostweaver"]) == 1
    assert cast_proposals.open_ones(v, "book") == []


def test_jack_stays_jack_and_gains_the_new_name_as_an_alias():
    jack = {"name": "Jack Sanguis", "aliases": ["Jack"], "sex": "male", "age": "adult", "voice_seed": 4242}
    v = _book({"1": [("Jack Sanguis", ["Jack"], {"sex": "male", "age": "adult"})],
               "2": [("Jax Sanguis", ["Jack"], {"sex": "male", "age": "adult"})]}, [jack])
    stubs = Stubs(profile={"name": "Jax Sanguis"})
    cast, events = stubs.run(v)
    assert list(cast) == ["Jack Sanguis"], list(cast)
    assert "Jax Sanguis" in cast["Jack Sanguis"]["aliases"], cast["Jack Sanguis"]["aliases"]
    assert cast["Jack Sanguis"]["voice_seed"] == 4242
    assert stubs.b1_calls == []
    page = (v / "book" / "Characters" / "Jack Sanguis.md")
    assert page.is_file() and not (v / "book" / "Characters" / "Jax Sanguis.md").exists()


def test_a_different_age_is_proposed_and_does_not_recast():
    character = {"name": "Mira", "aliases": [], "sex": "female", "age": "child",
                 "breeze": {"seed": 7, "design": "A small girl.", "design_version": breeze_casting.CURRENT_VERSION,
                            "profile": {"cast_from": {"age": "child", "sex": "female"}}}}
    v = _book({"1": [("Mira", [], {"age": "young adult"})]}, [character])
    cast, _ = Stubs().run(v)
    assert cast["Mira"]["age"] == "child", "the frozen age is kept"
    assert breeze_casting.needs_cast(cast["Mira"]) is False
    open_ = cast_proposals.open_ones(v, "book")
    assert [(p["kind"], p["field"], p["current"], p["proposed"]) for p in open_] == \
        [("identity", "age", "child", "young adult")], open_
    applied = {**cast["Mira"], "age": open_[0]["proposed"]}
    assert breeze_casting.needs_cast(applied) is True, "applying it is what re-casts the voice"


def test_a_missing_value_is_filled_while_there_is_no_voice_yet():
    v = _book({"1": [("Ode", [], {"age": "elderly"})]}, [{"name": "Ode", "aliases": [], "sex": "female", "age": "unknown"}])
    cast, _ = Stubs().run(v)
    assert cast["Ode"]["age"] == "elderly" and cast_proposals.open_ones(v, "book") == []


def test_a_frozen_character_with_no_notes_is_kept_untouched():
    ghost = {"name": "Ghost", "aliases": ["the shade"], "sex": "male", "age": "adult", "voice_seed": 9,
             "chapters_present": ["1"], "voice_description": "hollow"}
    v = _book({"1": [("Anna", [], {})]}, [ghost])
    cast, _ = Stubs().run(v)
    assert cast["Ghost"] == ghost, cast["Ghost"]
    assert list(cast) == ["Ghost", "Anna"], "frozen first, in their order; new characters after"


def test_rederive_unfreezes_for_exactly_one_run():
    character = {"name": "Kell", "aliases": [], "sex": "male", "age": "child", "voice_seed": 3,
                 cm.REDERIVE_KEY: True}
    v = _book({"1": [("Kell", [], {"sex": "female", "age": "adult"})]}, [character])
    cast, _ = Stubs().run(v)
    assert (cast["Kell"]["sex"], cast["Kell"]["age"]) == ("female", "adult"), cast["Kell"]
    assert cm.REDERIVE_KEY not in cast["Kell"], "the flag is spent"
    assert cast["Kell"]["voice_seed"] == 3, "re-deriving the identity never touches the voice"
    assert cast_proposals.open_ones(v, "book") == []

    # The next run is frozen again: a changed note is a proposal, not a change.
    note = v / "book" / "Chapter 1" / "Kell.md"
    note.write_text(note.read_text().replace('"adult"', '"elderly"'))
    cast, _ = Stubs().run(v)
    assert cast["Kell"]["age"] == "adult"
    assert [p["proposed"] for p in cast_proposals.open_ones(v, "book")] == ["elderly"]


def test_rederive_survives_a_run_that_did_not_reach_the_character():
    # Spent only by a FINISHED run, and never on a character whose own
    # consolidation failed or was dropped by a cancel (review 2026-10-13).
    kell = {"name": "Kell", "aliases": [], "sex": "male", "age": "child", "voice_seed": 3, cm.REDERIVE_KEY: True}
    idle = {"name": "Idle", "aliases": [], "sex": "male", "age": "adult", cm.REDERIVE_KEY: True}   # no notes

    class Failing(Stubs):
        def consolidate(self, member_notes, *a, **k):
            if member_notes[0]["character"] == "Kell":
                raise RuntimeError("model gave up")
            return super().consolidate(member_notes, *a, **k)

    v = _book({"1": [("Kell", [], {"sex": "female"}), ("Anna", [], {})]}, [kell, idle])
    cast, _ = Failing().run(v)
    assert cast["Kell"].get(cm.REDERIVE_KEY) is True, "its consolidation failed: the next run re-derives it"
    assert (cast["Kell"]["sex"], cast["Kell"]["age"]) == ("male", "child")
    assert cm.REDERIVE_KEY not in cast["Idle"], "a finished run spends it on a character with no notes"

    # Cancelled during B2: nothing is spent but what was consolidated.
    import threading
    cancel = threading.Event()

    class Cancelling(Stubs):
        def consolidate(self, member_notes, *a, **k):
            cancel.set()
            return super().consolidate(member_notes, *a, **k)

    v = _book({"1": [("Kell", [], {"sex": "female"})]}, [dict(kell), dict(idle)])
    stubs = Cancelling()
    saved = cm.cluster_aliases, cm.consolidate_character, cm.resource_monitor.ensure_tts_not_loaded
    cm.cluster_aliases, cm.consolidate_character = stubs.cluster, stubs.consolidate
    cm.resource_monitor.ensure_tts_not_loaded = lambda *a, **k: None
    try:
        cm.run_phase_b(v, "book", progress_callback=lambda e: None, skip_existing=True, cancel_event=cancel)
    finally:
        cm.cluster_aliases, cm.consolidate_character, cm.resource_monitor.ensure_tts_not_loaded = saved
    cast = {c["name"]: c for c in json.loads((v / "book" / "characters.json").read_text())}
    assert cast["Idle"].get(cm.REDERIVE_KEY) is True, "a cancelled run is not 'the next extraction'"


def test_a_shared_surname_is_not_a_duplicate():
    john = {"name": "John Smith", "aliases": ["Smith"], "sex": "male", "age": "adult", "voice_seed": 1}
    mary = {"name": "Mary Smith", "aliases": ["Smith"], "sex": "female", "age": "adult", "voice_seed": 2}
    notes = [{"character": "John Smith", "aliases": ["Smith"], "chapter": "1"},
             {"character": "Mary Smith", "aliases": ["Smith"], "chapter": "1"}]
    assignment, duplicates = cm.assign_to_frozen(notes, [john, mary])
    assert assignment == {0: "John Smith", 1: "Mary Smith"}, assignment
    assert duplicates == [], duplicates
    # One owner of the alias is still evidence (the Yula case).
    yula = [{"character": "Yula", "aliases": [], "chapter": "1"}]
    _, duplicates = cm.assign_to_frozen(yula, [YULA, FROSTWEAVER])
    assert [d["names"] for d in duplicates] == [["Yula", "Yula Frostweaver"]], duplicates


QUINDOLIN = {"name": "Quindolin", "aliases": ["Goddess", "Quin"], "sex": "female", "age": "adult", "voice_seed": 3}
SIRA = {"name": "Sira", "aliases": ["Ass. Goddess", "Assistant Goddess"], "sex": "female", "age": "adult", "voice_seed": 4}
GODDESS = {"name": "The Goddess", "aliases": [], "sex": "female", "age": "adult"}


def test_only_the_notes_subject_is_paired_and_a_borrowed_alias_needs_two_chapters():
    """Reluctantly Isekai'd, 2026-10-14: one chapter's Quindolin note listed
    "Ass. Goddess" (Sira's) beside "the Goddess" (a character of its own then).
    It proposed Quindolin+Sira from that one slip, and Sira+The Goddess -- two
    characters the note only mentioned. The Quindolin+The Goddess pair was real."""
    ch1 = {"character": "Quindolin", "aliases": ["The Goddess", "Goddess"], "chapter": "1"}
    ch35 = {"character": "Quindolin", "aliases": ["goddess", "Quin", "the Goddess", "Ass. Goddess"], "chapter": "35"}
    _, duplicates = cm.assign_to_frozen([ch1, ch35], [QUINDOLIN, SIRA, GODDESS])
    assert [d["names"] for d in duplicates] == [["Quindolin", "The Goddess"]], duplicates
    # The same borrowed alias in a second chapter is a pattern, not a slip.
    _, duplicates = cm.assign_to_frozen([ch35, {**ch35, "chapter": "40"}], [QUINDOLIN, SIRA])
    assert [d["names"] for d in duplicates] == [["Quindolin", "Sira"]], duplicates
    assert "35" in duplicates[0]["evidence"] and "40" in duplicates[0]["evidence"]
    # A note about someone not in the cast still pairs the characters it names.
    rex = {"character": "Rex", "aliases": ["Quindolin", "Sira"], "chapter": "2"}
    _, duplicates = cm.assign_to_frozen([rex], [QUINDOLIN, SIRA])
    assert [d["names"] for d in duplicates] == [["Quindolin", "Sira"]], duplicates


def test_a_new_alias_never_takes_another_characters_name_or_alias():
    """The same slip also put "Ass. Goddess" on Quindolin for good, after which
    the alias named nobody (ambiguous). An alias the character already has
    stays; a generic one ("she") is nobody's to take."""
    taken = cm.taken_names([QUINDOLIN, SIRA, GODDESS])
    note = {"character": "Quindolin", "aliases": ["Ass. Goddess", "Quinny", "Sira", "she"], "chapter": "35"}
    profile = {"name": "Quindolin", "aliases": ["Ass. Goddess", "Quinny", "The Goddess"]}
    entry, _ = cm.freeze_merge({**QUINDOLIN, "aliases": ["Goddess", "Quin", "Assistant Goddess"]}, profile, [note],
                               fresh=True, taken=taken["Quindolin"])
    assert entry["aliases"] == ["Goddess", "Quin", "Assistant Goddess", "Quinny"], entry["aliases"]
    assert "ass. goddess" in taken["Quindolin"] and "quindolin" not in taken["Quindolin"]
    # Without the guard (no `taken`), it would have been added -- the old behaviour.
    entry, _ = cm.freeze_merge(QUINDOLIN, profile, [note], fresh=True)
    assert "Ass. Goddess" in entry["aliases"]


def test_only_leftover_notes_reach_b1_and_a_lookalike_is_a_link_proposal():
    jack = {"name": "Jack Sanguis", "aliases": [], "sex": "male", "age": "adult", "voice_seed": 1}
    v = _book({"1": [("Jack Sanguis", [], {}), ("Jax Sanguis", [], {}), ("Orin", [], {})]}, [jack])
    stubs = Stubs()
    cast, _ = stubs.run(v)
    assert stubs.b1_calls == [["Jax Sanguis", "Orin"]], stubs.b1_calls
    assert set(cast) == {"Jack Sanguis", "Jax Sanguis", "Orin"}, "never joined silently"
    links = [(p["name"], p["candidate"]) for p in cast_proposals.open_ones(v, "book") if p["kind"] == "link"]
    assert links == [("Jax Sanguis", "Jack Sanguis")], links

    # Nothing new: B1 is not asked again, and the established pages are reused.
    stubs = Stubs()
    stubs.run(v)
    assert stubs.b1_calls == [] and stubs.b2_calls == [], (stubs.b1_calls, stubs.b2_calls)


def test_a_new_cluster_named_after_a_frozen_character_is_kept_apart():
    jack = {"name": "Jack Sanguis", "aliases": [], "sex": "male", "voice_seed": 1}
    v = _book({"1": [("Jack Sanguis", [], {}), ("the stranger", [], {})]}, [jack])
    stubs = Stubs(clusters=lambda notes: [{"canonical_name": "Jack Sanguis", "members": list(range(len(notes)))}])
    cast, _ = stubs.run(v)
    assert set(cast) == {"Jack Sanguis", "the stranger"}, sorted(cast)
    assert cast["Jack Sanguis"]["voice_seed"] == 1
    assert any(p["kind"] == "link" and p["candidate"] == "Jack Sanguis" for p in cast_proposals.open_ones(v, "book"))


def test_a_judgment_merge_in_the_last_clustering_is_kept():
    """B1 once put "the old man" in Elder Marn's cluster by judgment. With no
    page to say so, the still-valid checkpoint is the record of it."""
    marn = {"name": "Elder Marn", "aliases": [], "sex": "male", "age": "elderly", "voice_seed": 8}
    v = _book({"1": [("Elder Marn", [], {}), ("the old man", [], {})]}, [marn])
    notes = cm.read_character_notes(v, "book")
    cm._save_clusters_checkpoint(v, "book", notes, [{"canonical_name": "Elder Marn", "members": [0, 1]}],
                                 cm.CLUSTERS_FROM_LLM)
    stubs = Stubs()
    cast, _ = stubs.run(v)
    assert list(cast) == ["Elder Marn"], list(cast)
    assert stubs.b1_calls == [] and stubs.b2_calls == [["Elder Marn", "the old man"]], stubs.b2_calls
    assert "the old man" in cast["Elder Marn"]["aliases"]


def test_a_dismissed_proposal_stays_dismissed():
    v = _book({"1": [("Mira", [], {"age": "adult"})]},
              [{"name": "Mira", "aliases": [], "sex": "female", "age": "child", "voice_seed": 5}])
    Stubs().run(v)
    proposal = cast_proposals.open_ones(v, "book")[0]
    cast_proposals.set_status(v, "book", proposal["id"], "dismissed")
    note = v / "book" / "Chapter 1" / "Mira.md"
    note.write_text(note.read_text().replace("They spoke.", "They spoke again."))
    Stubs().run(v)
    assert cast_proposals.open_ones(v, "book") == []


def test_the_latest_reading_replaces_an_older_open_one_even_when_dismissed():
    v = Path(tempfile.mkdtemp())
    (v / "book").mkdir()
    reading = lambda value, field="sex": {"kind": "identity", "name": "Mira", "field": field,
                                          "current": "unknown", "proposed": value}
    cast_proposals.add(v, "book", [reading("male")])
    cast_proposals.set_status(v, "book", cast_proposals.open_ones(v, "book")[0]["id"], "dismissed")
    cast_proposals.add(v, "book", [reading("female"), reading("adult", "age")])
    first = {p["field"]: p for p in cast_proposals.open_ones(v, "book")}
    assert first["sex"]["proposed"] == "female", first

    cast_proposals.add(v, "book", [reading("female")])          # the same reading again: the same entry
    assert {p["id"] for p in cast_proposals.open_ones(v, "book")} == {p["id"] for p in first.values()}

    cast_proposals.add(v, "book", [reading("male")])            # latest = the value the user dismissed
    assert [p["field"] for p in cast_proposals.open_ones(v, "book")] == ["age"], cast_proposals.open_ones(v, "book")


# Reluctantly Isekai'd (2026-10-23): a 55-year-old reborn in a young body. Every
# chapter append re-consolidated him, worded his age afresh, and brought back
# both the age proposal and the age/sex review the user had already settled.
RONALD = {"name": "Ronald", "aliases": [], "sex": "male", "age": "twenty-something-year-old", "voice_seed": 7}


def _append(v, label, name, extra):
    """A new chapter's note for `name`, as a crawl append and extraction add."""
    d = v / "book" / f"Chapter {label}"
    d.mkdir(parents=True)
    fields = {"character": name, "aliases": [], "age": "unknown", "sex": "male", "voice_description": "v", **extra}
    body = "\n".join(f"{k}: {json.dumps(val)}" for k, val in fields.items())
    (d / f"{cm._safe_filename(name)}.md").write_text(f"---\n{body}\n---\nThey spoke.\n", encoding="utf-8")


def test_a_reworded_or_mixed_age_is_not_proposed_on_every_append():
    v = _book({"1": [("Ronald", [], {"sex": "male", "age": "young"})]}, [RONALD])
    for label, age in [("2", "in his twenties"), ("3", "55 (previously) / 20s (current body)"),
                       ("4", "a young adult"), ("5", "an older man trapped in a younger body")]:
        _append(v, label, "Ronald", {"age": age})
        cast, _ = Stubs(profile={"age": age}).run(v)
        assert cast["Ronald"]["age"] == RONALD["age"], cast["Ronald"]["age"]
        assert cast_proposals.read(v, "book") == [], (age, cast_proposals.read(v, "book"))


def test_a_dismissed_age_stays_dismissed_however_it_is_worded():
    v = _book({"1": [("Mira", [], {"age": "child"})]},
              [{"name": "Mira", "aliases": [], "sex": "female", "age": "child", "voice_seed": 5}])
    Stubs(profile={"age": "elderly"}).run(v)
    proposal = cast_proposals.open_ones(v, "book")[0]
    assert proposal["proposed"] == "elderly", proposal
    cast_proposals.set_status(v, "book", proposal["id"], "dismissed")
    _append(v, "2", "Mira", {"age": "an old woman", "sex": "female"})
    Stubs(profile={"age": "an old woman"}).run(v)
    assert cast_proposals.open_ones(v, "book") == [], cast_proposals.open_ones(v, "book")
    _append(v, "3", "Mira", {"age": "a teenager", "sex": "female"})
    Stubs(profile={"age": "a teenager"}).run(v)
    assert [p["proposed"] for p in cast_proposals.open_ones(v, "book")] == ["a teenager"], "another bucket is new"


def test_a_resolved_age_disagreement_stays_resolved_after_an_append():
    resolved = {**RONALD, "age_disagreement": False, "age_values": ["young", "middle-aged"]}
    unresolved = {"name": "Kell", "aliases": [], "sex": "male", "age": "adult", "voice_seed": 8}
    v = _book({"1": [("Ronald", [], {"sex": "male", "age": "young"}), ("Kell", [], {"sex": "male", "age": "young"})],
               "2": [("Ronald", [], {"sex": "male", "age": "middle-aged"}), ("Kell", [], {"sex": "male", "age": "old"})]},
              [resolved, unresolved])
    cast, _ = Stubs().run(v)
    assert cast["Ronald"]["age_disagreement"] is False, "the user's answer stands"
    assert cast["Kell"]["age_disagreement"] is True, "one never reviewed still follows the notes"


def test_identity_classes():
    age = lambda v: cast_proposals.identity_class("age", v)
    assert [age(v) for v in ("twenty-something-year-old", "in his twenties", "55 (previously) / 20s (current body)",
                             "adult", "young", "elderly", "a grown child")] == \
        ["young_adult", "young_adult", None, "adult", None, "senior", "child"]
    differs = lambda current, proposed: cast_proposals.casts_differently("age", current, proposed)
    assert not differs("twenty-something", "in his twenties") and not differs("middle-aged", "adult")
    assert differs("child", "adult") and differs("adult", "elderly") and differs("unknown", "adult")
    assert cast_proposals.identity_class("sex", "female (in a male body)") is None
    assert not cast_proposals.casts_differently("sex", "male", "Male") and cast_proposals.casts_differently("sex", "male", "female")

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

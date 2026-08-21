"""Phase B1 clustering: name grouping, index expansion, and the fallback.

Reproduced from a real failure. A cook produced 501 per-chapter notes for a
cast of 122 people. B1's single clustering call failed every retry, returned
nothing, and the caller silently fell back to `default_clusters`, which
emitted one cluster per note. B2 then "consolidated" 501 one-note clusters in
15 seconds and wrote 539 rows to characters.json -- 'Jax Sanguis' alone came
back as 47 separate characters, each overwriting Characters/Jax Sanguis.md.

Nothing reported a failure. The only visible symptom was a cast several times
too large, which reads as a bad book rather than a failed call.

Two changes are covered here: notes sharing an exact name are grouped before
the call (so the model clusters ~122 candidates, not 501 notes), and the
fallback groups by name instead of emitting singletons.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling as cm  # noqa: E402


def notes_for(spec):
    """spec: {name: chapter_count} -> the flat note list Phase A would write."""
    notes = []
    for name, count in spec.items():
        for c in range(count):
            notes.append({"character": name, "aliases": [f"{name} alias {c}"], "chapter": f"{c + 1}"})
    return notes


REAL_SHAPE = {"Jax Sanguis": 47, "Oracle": 40, "Bob": 27, "Barrett": 21, "Lydia": 21}


def test_notes_are_grouped_by_exact_name():
    notes = notes_for(REAL_SHAPE)
    groups = cm.group_notes_by_name(notes)
    assert len(notes) == 156
    assert len(groups) == 5, f"expected one group per name, got {len(groups)}"
    assert len(groups["Jax Sanguis"]) == 47


def test_fallback_groups_by_name_instead_of_emitting_singletons():
    """The regression. One cluster per note is what produced 47 Jax Sanguis
    entries; one cluster per name is the same information, correctly merged."""
    notes = notes_for(REAL_SHAPE)
    clusters = cm.default_clusters(notes)
    assert len(clusters) == 5, f"expected 5 clusters, got {len(clusters)}"
    assert sum(len(c["members"]) for c in clusters) == len(notes), "every note must survive"
    jax = next(c for c in clusters if c["canonical_name"] == "Jax Sanguis")
    assert len(jax["members"]) == 47


def test_fallback_is_still_a_true_partition():
    """No note may appear in two clusters, and none may be dropped."""
    notes = notes_for({"A": 3, "B": 1, "C": 5})
    seen = [i for c in cm.default_clusters(notes) for i in c["members"]]
    assert sorted(seen) == list(range(len(notes)))


def test_cluster_members_expand_from_groups_back_to_notes(monkeypatch=None):
    """The model clusters GROUPS; members must come back as note indices.

    Off-by-one here would be silent and catastrophic: notes would attach to
    the wrong character and consolidate into someone else's profile.
    """
    notes = notes_for({"Torin": 3, "The Captain": 2, "Bob": 1})
    # The model merges group 0 (Torin) with group 1 (The Captain).
    fake = [{"canonical_name": "Torin", "members": [0, 1]},
            {"canonical_name": "Bob", "members": [2]}]
    original = cm._cluster_call
    cm._cluster_call = lambda *a, **k: fake
    try:
        clusters = cm.cluster_aliases(notes)
    finally:
        cm._cluster_call = original
    torin = next(c for c in clusters if c["canonical_name"] == "Torin")
    assert sorted(torin["members"]) == [0, 1, 2, 3, 4], f"got {torin['members']}"
    bob = next(c for c in clusters if c["canonical_name"] == "Bob")
    assert bob["members"] == [5]
    assert sum(len(c["members"]) for c in clusters) == len(notes)


def test_two_clusters_with_the_same_canonical_name_are_merged():
    """Whatever the model intended, one name is one person by the exact-name
    rule -- otherwise they consolidate into the same page and overwrite."""
    notes = notes_for({"Bob": 2, "Bobby": 1})
    fake = [{"canonical_name": "Bob", "members": [0]},
            {"canonical_name": "Bob", "members": [1]}]
    original = cm._cluster_call
    cm._cluster_call = lambda *a, **k: fake
    try:
        clusters = cm.cluster_aliases(notes)
    finally:
        cm._cluster_call = original
    assert len(clusters) == 1, f"expected one Bob, got {len(clusters)}"
    assert sorted(clusters[0]["members"]) == [0, 1, 2]


def test_failed_call_returns_empty_so_the_caller_can_report_it():
    notes = notes_for({"A": 2})
    original = cm._cluster_call
    cm._cluster_call = lambda *a, **k: None
    try:
        assert cm.cluster_aliases(notes) == []
    finally:
        cm._cluster_call = original


def test_no_notes_is_not_an_error():
    assert cm.cluster_aliases([]) == []
    assert cm.default_clusters([]) == []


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

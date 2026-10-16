"""Volume edits cannot bless shifted cluster indexes or stale profiles (#69)."""
# hardening-gate: isolated
import json
import os
from pathlib import Path
import sys
import tempfile
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = tempfile.TemporaryDirectory(prefix="volume-clusters-")
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
os.environ.update(AUDIOBOOK_STATE_DIR=str(Path(SCRATCH.name) / "state"),
                  AUDIOBOOK_PROJECT=str(Path(SCRATCH.name) / "no-project"),
                  AUDIOBOOK_ENDPOINTS=str(Path(SCRATCH.name) / "endpoints.json"))
sys.path.insert(0, str(ROOT / "lib"))
import character_modeling as cm
import series_migration as sm

BOOK = "Book"


@contextmanager
def fixture(labels=("Book 1 1", "Book 2 1", "Book 3 1")):
    with tempfile.TemporaryDirectory(dir=SCRATCH.name) as directory:
        vault = Path(directory)
        book = vault / BOOK
        cast = []
        for label, name in zip(labels, ("Alice", "Bob", "Cara")):
            cm.write_character_note(vault, BOOK, label, {
                "name": name, "aliases": [name], "sex": "female", "age": "adult",
                "voice_description": name + " synthetic voice", "evolving_traits": "Synthetic note.",
            })
            cast.append({"name": name, "aliases": [name], "sex": "female", "age": "adult",
                         "voice_mode": "main", "voice_seed": 100 + len(cast),
                         "breeze": {"seed": 200 + len(cast), "design": name + " voice"}})
        (book / "characters.json").write_text(json.dumps(cast))
        notes = cm.read_character_notes(vault, BOOK)
        clusters = [{"canonical_name": n["character"], "profile_name": n["character"],
                     "members": [i], "frozen": True} for i, n in enumerate(notes)]
        cm._save_clusters_checkpoint(vault, BOOK, notes, clusters, leftovers={
            "notes_hash": cm._hash_notes(notes), "source": cm.CLUSTERS_FROM_LLM,
            "clusters": clusters,
        })
        for n in notes:
            cm.write_final_character_note(vault, BOOK, {
                "name": n["character"], "aliases": n["aliases"], "sex": n["sex"],
                "age": n["age"], "voice_description": n["voice_description"],
                "chapters_present": [n["chapter"]],
            }, [n])
        trees = [(vault / backend / "narration", vault / backend / "clips")
                 for backend in ("qwen", "breeze")]
        for narration, clips in trees:
            narration.mkdir(parents=True)
            for label in labels:
                (narration / f"Chapter {label}.manifest.json").write_text("{}")
                (clips / label).mkdir(parents=True)
                (clips / label / "0000.wav").write_bytes(b"synthetic clip")
        voices = [vault / backend / "voices" / "Alice.wav" for backend in ("qwen", "breeze")]
        for voice in voices:
            voice.parent.mkdir(parents=True)
            voice.write_bytes(b"synthetic voice")
        with patch.object(sm, "_audio_trees", return_value=trees):
            yield SimpleNamespace(vault=vault, book=book, notes=notes, cast=cast, trees=trees, voices=voices,
                                  checkpoint=cm._clusters_checkpoint_path(vault, BOOK))


def profile_hash(f, name):
    return cm._parse_final_note(f.book / "Characters" / f"{name}.md")["member_notes_hash"]


def assert_invalidated(f):
    notes = cm.read_character_notes(f.vault, BOOK)
    assert not f.checkpoint.exists(), "unsafe whole/leftover checkpoint survived"
    assert cm._load_clusters_checkpoint(f.vault, BOOK, notes) is None


def test_removing_first_or_middle_volume_never_reassigns_surviving_notes():
    for removed, mapping in [("Book 1 1", {"Book 2 1": "Book 1 1", "Book 3 1": "Book 2 1"}),
                             ("Book 2 1", {"Book 3 1": "Book 2 1"})]:
        with fixture() as f:
            cast_before = (f.book / "characters.json").read_bytes()
            hashes = {name: profile_hash(f, name) for name in ("Alice", "Bob", "Cara")}
            sm.delete_volume_artifacts(f.vault, BOOK, [removed])
            assert_invalidated(f)
            assert (f.book / "characters.json").read_bytes() == cast_before
            # The volume-removal route renumbers one surviving volume at a
            # time, freeing the next target before moving that volume.
            for old, new in mapping.items():
                sm.apply_label_map(f.vault, BOOK, {old: new})
            assert_invalidated(f)
            for name, old_hash in hashes.items():
                assert profile_hash(f, name) == old_hash, "deletion blessed a profile against different notes"
            for voice in f.voices:
                assert voice.read_bytes() == b"synthetic voice"
            for narration, clips in f.trees:
                assert (clips / "Book 1 1" / "0000.wav").exists()


def test_removing_last_volume_invalidates_even_without_any_relabel():
    with fixture() as f:
        sm.delete_volume_artifacts(f.vault, BOOK, ["Book 3 1"])
        assert_invalidated(f)


def test_deletion_invalidates_before_a_file_operation_can_fail():
    with fixture() as f, patch.object(sm.shutil, "rmtree", side_effect=OSError("synthetic disk failure")):
        try:
            sm.delete_volume_artifacts(f.vault, BOOK, ["Book 1 1"])
        except OSError:
            pass
        else:
            raise AssertionError("synthetic deletion failure was hidden")
        assert_invalidated(f)
        assert (f.book / "Chapter Book 1 1").exists()


def test_a_stale_checkpoint_cannot_be_restamped_by_a_later_rename():
    with fixture() as f:
        # Simulate a pre-existing deletion outside the helper: before/after
        # hashing must also prevent a rename from laundering this old cache.
        stale = f.checkpoint.read_bytes()
        sm.delete_volume_artifacts(f.vault, BOOK, ["Book 1 1"])
        f.checkpoint.write_bytes(stale)  # cache left by the pre-fix deletion path
        old = profile_hash(f, "Alice")
        sm.apply_label_map(f.vault, BOOK, {"Book 2 1": "Book 1 1"})
        assert_invalidated(f)
        assert profile_hash(f, "Alice") == old


def test_a_trusted_rename_preserves_membership_and_reuse_when_order_changes():
    with fixture(("9", "2")) as f:
        # Bob's note sorts before Alice's before this rename, then after it.
        old_clusters = json.loads(f.checkpoint.read_text())["clusters"]
        assert old_clusters[0]["canonical_name"] == "Bob"
        sm.apply_label_map(f.vault, BOOK, {"9": "1"})
        notes = cm.read_character_notes(f.vault, BOOK)
        clusters = cm._load_clusters_checkpoint(f.vault, BOOK, notes)
        assert clusters is not None, "trusted pure rename lost reusable clustering"
        for cluster in clusters:
            members = [notes[i] for i in cluster["members"]]
            assert {n["character"] for n in members} == {cluster["canonical_name"]}, cluster
            assert profile_hash(f, cluster["profile_name"]) == cm._hash_notes(members)
        assert "leftovers" not in json.loads(f.checkpoint.read_text()), "relative-index subcache was blindly restamped"


def test_an_already_stale_profile_is_not_made_reusable_by_rename():
    with fixture(("1",)) as f:
        path = f.book / "Characters/Alice.md"
        path.write_text(path.read_text().replace(profile_hash(f, "Alice"), "stale-profile"))
        sm.apply_label_map(f.vault, BOOK, {"1": "Book 1 1"})
        notes = cm.read_character_notes(f.vault, BOOK)
        assert cm._load_clusters_checkpoint(f.vault, BOOK, notes) is not None
        assert profile_hash(f, "Alice") == "stale-profile"


def test_untrusted_or_invalid_membership_is_not_promoted_by_rename():
    for changes in ({"source": cm.CLUSTERS_FROM_FALLBACK}, {"source": None},
                    {"clusters": [{"canonical_name": "Alice", "members": [999]}]},
                    {"clusters": [{"canonical_name": "Alice", "members": [True]}]}):
        with fixture(("1",)) as f:
            data = json.loads(f.checkpoint.read_text())
            data.update(changes)
            f.checkpoint.write_text(json.dumps(data))
            sm.apply_label_map(f.vault, BOOK, {"1": "Book 1 1"})
            assert_invalidated(f)


def test_note_content_changes_during_a_rename_invalidate_instead_of_refreshing():
    with fixture(("1",)) as f:
        original = sm._rewrite_note_chapter_field
        def change_note(path, mapping):
            rewritten = original(path, mapping)
            path.write_text(path.read_text().replace("Alice synthetic voice", "Changed synthetic voice"))
            return rewritten
        with patch.object(sm, "_rewrite_note_chapter_field", side_effect=change_note):
            sm.apply_label_map(f.vault, BOOK, {"1": "Book 1 1"})
        assert_invalidated(f)


def test_profile_name_keeps_reuse_for_a_page_with_a_different_canonical_name():
    with fixture(("1",)) as f:
        old_page = f.book / "Characters/Alice.md"
        page = f.book / "Characters/Established Alice.md"
        page.write_text(old_page.read_text().replace('character: "Alice"', 'character: "Established Alice"'))
        old_page.unlink()
        data = json.loads(f.checkpoint.read_text())
        data["clusters"][0]["profile_name"] = "Established Alice"
        f.checkpoint.write_text(json.dumps(data))
        sm.apply_label_map(f.vault, BOOK, {"1": "Book 1 1"})
        notes = cm.read_character_notes(f.vault, BOOK)
        assert profile_hash(f, "Established Alice") == cm._hash_notes(notes)
        assert cm._load_clusters_checkpoint(f.vault, BOOK, notes)[0]["profile_name"] == "Established Alice"


def test_conflicting_rename_keeps_checkpoint_and_files_untouched():
    with fixture(("1", "2")) as f:
        before = f.checkpoint.read_bytes()
        try:
            sm.apply_label_map(f.vault, BOOK, {"1": "2"})
        except RuntimeError:
            pass
        else:
            raise AssertionError("conflicting rename succeeded")
        assert f.checkpoint.read_bytes() == before
        assert (f.book / "Chapter 1/Alice.md").exists()


def test_phase_b_resume_after_removal_preserves_frozen_cast_and_voice_identity():
    with fixture() as f:
        sm.delete_volume_artifacts(f.vault, BOOK, ["Book 1 1"])
        for old, new in (("Book 2 1", "Book 1 1"), ("Book 3 1", "Book 2 1")):
            sm.apply_label_map(f.vault, BOOK, {old: new})
        consolidated = []
        def consolidate(notes, **kwargs):
            consolidated.append([n["character"] for n in notes])
            return {"name": notes[0]["character"], "aliases": [], "sex": "female", "age": "adult",
                    "voice_description": "Synthetic revised profile", "character_arc": "Synthetic arc"}
        with patch.object(cm.resource_monitor, "ensure_tts_not_loaded"), \
             patch.object(cm.llm, "parallel_slots", return_value=1), \
             patch.object(cm, "has_voice", return_value=True), \
             patch.object(cm, "cluster_aliases", side_effect=AssertionError("frozen notes were reclustered")), \
             patch.object(cm, "consolidate_character", side_effect=consolidate):
            cm.run_phase_b(f.vault, BOOK, progress_callback=lambda event: None, skip_existing=True)
        cast = json.loads((f.book / "characters.json").read_text())
        assert [c["name"] for c in cast] == [c["name"] for c in f.cast]
        for before, after in zip(f.cast, cast):
            for key in ("voice_mode", "voice_seed", "breeze"):
                assert after[key] == before[key], (before["name"], key)
        assert sorted(consolidated) == [["Bob"], ["Cara"]], consolidated
        notes = cm.read_character_notes(f.vault, BOOK)
        clusters = cm._load_clusters_checkpoint(f.vault, BOOK, notes)
        assert clusters is not None
        for c in clusters:
            assert {notes[i]["character"] for i in c["members"]} == {c["canonical_name"]}


if __name__ == "__main__":
    tests = [f for name, f in list(globals().items()) if name.startswith("test_") and callable(f)]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"{len(tests)} volume membership checks passed")

"""Narrator self-healing is locked; merge and classification preserve the cast."""
import json
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

import server  # noqa: E402


@contextmanager
def _cast(characters):
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "characters.json"
        path.write_text(json.dumps(characters, indent=4, ensure_ascii=False), encoding="utf-8")
        with patch.object(server.config, "book_name", return_value="Book"), \
                patch.object(server.config, "vault_path", return_value=path.parent), \
                patch.object(server, "_characters_path", return_value=path), \
                patch.object(server, "_character_stats", return_value={}), \
                patch.object(server.jobs, "active_for_book", return_value=[]), \
                patch.object(server.projects, "active_project", return_value=None):
            yield path


def test_a_merge_by_stale_positions_is_refused():
    """The same request sent twice: the second time its positions are other people."""
    with _cast([{"name": n} for n in ("Ogre", "Haylee", "Vinney", "Kohi")]) as path:
        request = dict(indices=[0, 1], names=["Ogre", "Haylee"], merged={"name": "Haylee"})
        server.merge_characters(server.MergeRequest(**request))
        before = path.read_bytes()
        try:
            server.merge_characters(server.MergeRequest(**request))
        except server.HTTPException as e:
            assert e.status_code == 409, e
        else:
            raise AssertionError("a stale merge was applied")
        assert path.read_bytes() == before
        assert [c["name"] for c in json.loads(before)] == ["Haylee", "Vinney", "Kohi"]


def test_narrator_self_heal_holds_the_lock_during_read_and_write():
    with _cast([{"name": "Alice", "voice_seed": 1234}]) as path:
        original_read = Path.read_text
        original_write = server.fileio.atomic_write_text
        lock = server.fileio.path_lock(path)
        operations = []

        def read(target, *args, **kwargs):
            if target == path:
                assert lock.locked(), "characters.json was read outside its lock"
                operations.append("read")
            return original_read(target, *args, **kwargs)

        def write(target, *args, **kwargs):
            assert lock.locked(), "narrator self-heal wrote outside its lock"
            operations.append("write")
            return original_write(target, *args, **kwargs)

        with patch.object(Path, "read_text", new=read), \
                patch.object(server.fileio, "atomic_write_text", side_effect=write):
            result = server.get_characters()
        assert operations == ["read", "write"], operations
        assert any(c["name"] == server.character_modeling.NARRATOR_NAME for c in result["characters"])
        assert next(c for c in result["characters"] if c["name"] == "Alice")["voice_seed"] == 1234
        assert json.loads(path.read_text()) == result["characters"]


def test_successive_merges_keep_separate_exact_backups():
    with _cast([{"name": "Alice"}, {"name": "Bob"}, {"name": "Carol"}]) as path:
        original = path.read_bytes()
        server.merge_characters(server.MergeRequest(indices=[0, 1], merged={"name": "Alice and Bob"}))
        first_result = path.read_bytes()
        server.merge_characters(server.MergeRequest(indices=[0, 1], merged={"name": "Everyone"}))
        backups = sorted(path.parent.glob("characters.json.*.backup"))
        assert len(backups) == 2, backups
        assert backups[0].read_bytes() == original
        assert backups[1].read_bytes() == first_result
        assert json.loads(path.read_text()) == [{"name": "Everyone", "aliases": ["Alice and Bob", "Carol"],
                                                 "claimed_aliases": ["Alice and Bob", "Carol"]}], \
            "every merged-away name becomes an alias, in a field-by-field merge too"


def test_an_invalid_merge_neither_rewrites_nor_backs_up():
    with _cast([{"name": "Alice"}, {"name": "Bob"}]) as path:
        original = path.read_bytes()
        try:
            server.merge_characters(server.MergeRequest(indices=[0, 2], merged={"name": "Merged"}))
        except server.HTTPException as e:
            assert e.status_code == 404
        else:
            raise AssertionError("an invalid merge was accepted")
        assert path.read_bytes() == original
        assert not list(path.parent.glob("*.backup"))


def test_classification_keeps_one_snapshot_before_its_first_patch():
    characters = [{"name": server.character_modeling.NARRATOR_NAME},
                  {"name": "Alice", "voice_mode": "archetype", "archetype": "old"},
                  {"name": "Bob", "voice_mode": "individual"}]
    with _cast(characters) as path:
        original = path.read_bytes()
        patch_character = server.characters_store.patch_character

        def apply(*args, **kwargs):
            backups = list(path.parent.glob("characters.json.*.backup"))
            assert len(backups) == 1, "the cast must be backed up once before the first patch"
            assert backups[0].read_bytes() == original
            return patch_character(*args, **kwargs)

        with patch.object(server, "_chunking_completeness", return_value={"complete": True}), \
                patch.object(server, "_chunked_labels", return_value=["1", "2"]), \
                patch.object(server.speaker_matching, "tally_speaking_lines", return_value={
                    "counts": {"Alice": 50, "Bob": 1}, "chars": {"Alice": 5000, "Bob": 100},
                    "chapters": {"Alice": 3, "Bob": 1},
                }), \
                patch.object(server.generic_cast, "resolve_archetype", return_value="generic"), \
                patch.object(server.characters_store, "patch_character", side_effect=apply):
            server.classify_cast(server.ClassifyCastRequest(threshold=10))
        updated = json.loads(path.read_text())
        assert updated[0] == characters[0]
        assert updated[1]["voice_mode"] == "individual" and updated[1]["archetype"] is None
        assert updated[2]["voice_mode"] == "archetype" and updated[2]["archetype"] == "generic"


def test_a_failed_backup_prevents_the_merge_write():
    with _cast([{"name": "Alice"}, {"name": "Bob"}]) as path:
        original = path.read_bytes()
        with patch.object(server.shutil, "copyfile", side_effect=OSError("backup failed")):
            try:
                server.merge_characters(server.MergeRequest(indices=[0, 1], merged={"name": "Merged"}))
            except OSError:
                pass
            else:
                raise AssertionError("merge continued after its backup failed")
        assert path.read_bytes() == original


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

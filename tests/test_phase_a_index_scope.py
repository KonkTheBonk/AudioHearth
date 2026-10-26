"""Phase A's known-characters list stops growing with a series (#14).

    .venv/bin/python tests/test_phase_a_index_scope.py

Every extraction call got every character ever found: ~7k tokens by book 5,
~14k by book 10, and hundreds of long-gone candidates the prompt invites the
model to fold a new character into. In a series a unit now sees characters
seen in its own book and the ones beside it, the main cast from any book, and
entries with no record. A one-book project gets exactly what it got before.
No LLM: extraction is stubbed.
"""
# hardening-gate: isolated
import json
import os
import sys
import tempfile
from pathlib import Path

# delete_volume_artifacts resolves audio folders through the loaded project:
# pin a non-project, or a run would delete a real book's files (CLAUDE.md).
os.environ["AUDIOBOOK_PROJECT"] = tempfile.mkdtemp()
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling as cm  # noqa: E402

BOOK = "Book"


def _person(name):
    return {"name": name, "aliases": [], "age": "adult", "sex": "male", "voice_description": f"{name}'s voice",
            "evolving_traits": "x"}


def _run(units, vault, cast=None):
    """Phase A over `units` ({label, volume?}); each finds "<label> Person".
    Returns {label: the known-characters text it was given}."""
    text = "".join(f"[{u['label']}]" for u in units)
    pos = 0
    for u in units:
        u["start"], u["end"] = pos, pos + len(u["label"]) + 2
        pos = u["end"]
    if cast is not None:
        (vault / BOOK).mkdir(parents=True, exist_ok=True)
        (vault / BOOK / "characters.json").write_text(json.dumps(cast), encoding="utf-8")
    seen = {}

    def extract(unit_text, known, **kw):
        label = unit_text.strip("[]")
        seen[label] = known
        return [_person(f"{label} Person")]

    saved = (cm.merge_short_chapters, cm.extract_chapter_characters, cm.resource_monitor.ensure_tts_not_loaded)
    cm.merge_short_chapters = lambda chapters, text=None, **kw: units
    cm.extract_chapter_characters = extract
    cm.resource_monitor.ensure_tts_not_loaded = lambda *a, **k: None
    try:
        cm.run_phase_a(text, [], BOOK, vault, progress_callback=lambda e: None, skip_existing=False, workers=1)
    finally:
        cm.merge_short_chapters, cm.extract_chapter_characters, cm.resource_monitor.ensure_tts_not_loaded = saved
    return seen


def test_one_book_sees_everyone_as_before():
    vault = Path(tempfile.mkdtemp())
    seen = _run([{"label": str(i)} for i in range(1, 6)], vault)
    assert all(f"{i} Person" in seen["5"] for i in range(1, 5)), seen["5"]
    assert not (vault / BOOK / "Characters.seen.json").exists(), "a single book keeps no record"
    assert cm.read_character_index(vault, BOOK) == cm.read_character_index(vault, BOOK, None, set())


def test_a_series_sees_its_neighbourhood_and_the_main_cast():
    vault = Path(tempfile.mkdtemp())
    units = [{"label": f"Book {v} 1", "volume": v} for v in range(1, 6)]
    cast = [{"name": "Book 1 1 Person", "aliases": [], "voice_mode": "main"},
            {"name": "Book 2 1 Person", "aliases": [], "voice_mode": "archetype"}]
    seen = _run(units, vault, cast)
    book5 = seen["Book 5 1"]
    assert "Book 4 1 Person" in book5, "the book before it"
    assert "Book 1 1 Person" in book5, "the main cast, from any book"
    assert "Book 2 1 Person" not in book5 and "Book 3 1 Person" not in book5, book5
    assert "Book 2 1 Person" in seen["Book 3 1"], "two books later is still beside it from book 3"


def test_entries_without_a_record_are_always_sent():
    vault = Path(tempfile.mkdtemp())
    cm.update_character_index(vault, BOOK, [_person("Old Friend")])             # before #14: no volume
    cm.update_character_index(vault, BOOK, [_person("Far Away")], volume=1)
    index = cm.read_character_index(vault, BOOK, volume=9, main_cast=set())
    assert "Old Friend" in index and "Far Away" not in index, index


def test_a_character_seen_again_counts_for_the_later_book_too():
    vault = Path(tempfile.mkdtemp())
    cm.update_character_index(vault, BOOK, [_person("Returner")], volume=1)
    cm.update_character_index(vault, BOOK, [_person("Returner")], volume=6)
    assert "Returner" in cm.read_character_index(vault, BOOK, volume=7, main_cast=set())
    assert json.loads((vault / BOOK / "Characters.seen.json").read_text()) == {"Returner": [1, 6]}


def test_reset_and_volume_removal_drop_the_record():
    import series_migration
    vault = Path(tempfile.mkdtemp())
    cm.update_character_index(vault, BOOK, [_person("A")], volume=1)
    series_migration.delete_volume_artifacts(vault, BOOK, ["Book 1 1"])
    assert not cm._seen_path(vault, BOOK).exists(), "volumes renumber: the record would name the wrong book"
    cm.update_character_index(vault, BOOK, [_person("A")], volume=1)
    cm.reset_book(vault, BOOK)
    assert not cm._seen_path(vault, BOOK).exists()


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

"""Audio under chapter labels the book no longer has is reported (#53).

    .venv/bin/python tests/test_stranded_audio.py

Labels are recomputed, never stored: when the labelling changed, everything
rendered under the old labels stayed on disk, reached by nothing and reported
by nothing (8.67 GB, half of one project). It is reported now, and removed
only on request, per engine and label, judged again at removal. `_pooled`
(staging, empty between runs) and a skipped chapter's audio are never listed.
Temp projects root, project and state dir.
"""
# hardening-gate: isolated
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
TMP = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(TMP / "books")
os.environ["AUDIOBOOK_PROJECT"] = str(TMP / "books" / "Loaded")
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()
# The project's own audio layout, per engine: overrides (the release gate sets
# them) would point every engine at one folder, or make the vault a non-project.
for key in ("AUDIOBOOK_READ_ONLY", "AUDIOBOOK_PASSWORD", "AUDIOBOOK_LINK_TOKEN", "AUDIOBOOK_VAULT",
            "AUDIOBOOK_TTS_ROOT", "AUDIOBOOK_TTS_OUTPUT", "AUDIOBOOK_BREEZE_OUTPUT",
            "AUDIOBOOK_TTS_VOICES", "AUDIOBOOK_BREEZE_VOICES"):
    os.environ.pop(key, None)

import config  # noqa: E402
import projects  # noqa: E402
import series_migration  # noqa: E402
import server  # noqa: E402
import stranded_audio  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

projects.create(TMP / "books", "Loaded")
config.save({**config.load(), "book_name": "Loaded"})
TEXT = "Chapter 1\n" + "It begins. " * 400 + "\nChapter 2\n" + "It goes on. " * 400 + "\nChapter 3\n" + "It ends. " * 400
starts = [TEXT.index(f"Chapter {n}") for n in (1, 2, 3)] + [len(TEXT)]
(server._book_dir("Loaded") / "Loaded.txt").write_text(TEXT, encoding="utf-8")
CHAPTERS = [{"index": n, "start": starts[n - 1], "end": starts[n], "heading": f"Chapter {n}", "word_count": 1200}
            for n in (1, 2, 3)]
server._book_chapters_path("Loaded").write_text(json.dumps(CHAPTERS), encoding="utf-8")
client = TestClient(server.app)
VAULT = config.vault_path()


def _render(backend: str, label: str, clips=2, chapter=True):
    """What a render leaves for `label` in `backend`'s tree."""
    tree = next(t for t in series_migration.audio_trees_by_backend(VAULT, "Loaded") if t[0] == backend)
    _, narration, rendered = tree
    for i in range(clips):
        path = rendered / label / "raw" / f"{i:04d}.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 1000)
    if chapter:
        narration.mkdir(parents=True, exist_ok=True)
        (narration / f"Chapter {label}.wav").write_bytes(b"y" * 5000)
        (narration / f"Chapter {label}.manifest.json").write_text("{}", encoding="utf-8")
    return narration, rendered


def test_old_labels_are_reported_and_live_ones_are_not():
    live = server._live_unit_labels("Loaded")
    assert live, "the fixture has units"
    label = sorted(live)[0]
    _render("qwen", label)
    narration, rendered = _render("qwen", "B2 7")
    _render("breeze", "B2 7", chapter=False)
    (rendered / "_pooled" / "raw").mkdir(parents=True)          # staging, empty between runs
    report = client.get("/api/audio/leftovers").json()
    got = {(i["backend"], i["label"]): (i["files"], i["bytes"]) for i in report["items"]}
    assert got == {("qwen", "B2 7"): (4, 2 * 1000 + 5000 + 2), ("breeze", "B2 7"): (2, 2000)}, got
    assert report["bytes"] == sum(b for _, b in got.values())


def test_removal_is_per_engine_and_label_and_judged_again():
    r = client.post("/api/audio/leftovers/remove", json={"items": [{"backend": "qwen", "label": "B2 7"},
                                                                    {"backend": "qwen", "label": sorted(server._live_unit_labels("Loaded"))[0]}]})
    assert r.status_code == 200 and r.json()["removed"] == 1, r.text
    left = {(i["backend"], i["label"]) for i in client.get("/api/audio/leftovers").json()["items"]}
    assert left == {("breeze", "B2 7")}, "the unticked engine's copy stays"
    live = sorted(server._live_unit_labels("Loaded"))[0]
    tree = next(t for t in series_migration.audio_trees_by_backend(VAULT, "Loaded") if t[0] == "qwen")
    assert (tree[1] / f"Chapter {live}.wav").is_file(), "a live label is never removed, even when asked"
    assert (tree[2] / "_pooled").is_dir(), "the staging folder is never touched"


def test_a_skipped_chapter_is_still_live():
    import character_modeling
    chapters = [dict(c) for c in CHAPTERS]
    hidden_before = {u["label"] for u in character_modeling.merge_short_chapters(chapters, text=TEXT)}
    chapters[2]["skip"] = True
    server._book_chapters_path("Loaded").write_text(json.dumps(chapters), encoding="utf-8")
    try:
        assert hidden_before <= server._live_unit_labels("Loaded"), "skipping is undone in one click"
    finally:
        server._book_chapters_path("Loaded").write_text(json.dumps(CHAPTERS), encoding="utf-8")


def test_without_a_chapter_list_nothing_is_judged():
    assert stranded_audio.find(VAULT, "Loaded", set()) == []
    assert stranded_audio.remove(VAULT, "Loaded", set(), {("breeze", "B2 7")}) == {"removed": 0, "bytes": 0}


if __name__ == "__main__":
    # In name order: the removal test works on what the report test rendered.
    failures = 0
    for name, fn in [(n, globals()[n]) for n in sorted(globals()) if n.startswith("test_")]:
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

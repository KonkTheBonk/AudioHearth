"""The Cast tab's proposals and merge, through the server.

    .venv/bin/python tests/test_cast_proposals_api.py

A merge that keeps an unvoiced character adopts the absorbed one's voice and
closes the duplicate proposal between them; an identity proposal is applied
(or dismissed) on request only. Temp projects root, project and state dir.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
TMP = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(TMP)
os.environ["AUDIOBOOK_PROJECT"] = str(TMP / "Loaded")
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()

import cast_proposals  # noqa: E402
import character_modeling  # noqa: E402
import config  # noqa: E402
import jobs  # noqa: E402
import projects  # noqa: E402
import server  # noqa: E402
import voice_packs  # noqa: E402
import voice_paths  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

projects.create(TMP, "Loaded")
# The config (which book is loaded) lives in the pinned temp state dir.
assert str(config.CONFIG_PATH).startswith(os.environ["AUDIOBOOK_STATE_DIR"]), config.CONFIG_PATH
config.save({**config.load(), "book_name": "Loaded"})
client = TestClient(server.app)

YULA = {"name": "Yula", "aliases": [], "sex": "female", "age": "young adult", "voice_mode": "main",
        "breeze": {"seed": 1003, "design": "A young woman, bright and quick."}}
FROSTWEAVER = {"name": "Yula Frostweaver", "aliases": ["Yula"], "sex": "female", "age": "young adult"}


def _cast(characters):
    path = server._characters_path(config.book_name())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(characters), encoding="utf-8")
    cast_proposals.path(config.vault_path(), config.book_name()).unlink(missing_ok=True)
    shutil.rmtree(voice_paths.folder(config.book_name(), voice_paths.MAIN_CHARACTERS, "x").parent, ignore_errors=True)
    shutil.rmtree(character_modeling.vault.book_dir(config.vault_path(), config.book_name()) / "Characters",
                  ignore_errors=True)
    return path


def _clips(name):
    folder = voice_paths.folder(config.book_name(), voice_paths.MAIN_CHARACTERS, name)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "neutral.wav").write_bytes(b"RIFF")
    return folder


def _page(name):
    character_modeling.write_final_character_note(config.vault_path(), config.book_name(), {
        "name": name, "aliases": [], "age": "young adult", "sex": "female", "voice_description": "x"}, [])
    return character_modeling.vault.book_dir(config.vault_path(), config.book_name()) / "Characters" / f"{name}.md"


class _Busy:
    """Another job holding the book (a narration, say) while the test runs."""

    def __init__(self, kind="narration_batch"):
        self.kind = kind

    def __enter__(self):
        self.release = threading.Event()
        self.job = jobs.start(lambda progress_callback, cancel_event: self.release.wait(10),
                              book_name=config.book_name(), kind=self.kind)
        return self

    def __exit__(self, *exc):
        self.release.set()
        _wait(self.job)


def _wait(job_id):
    for _ in range(200):
        if jobs.get(job_id).status != "running":
            return jobs.get(job_id)
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never finished")


def _snapshot(path, *extra):
    return [path.read_bytes(), cast_proposals.path(config.vault_path(), config.book_name()).read_bytes(),
            *[(p, p.exists()) for p in extra]]


def test_a_busy_book_refuses_the_merge_before_anything_changes():
    """PR #82 review: the merge wrote the cast, folded the pages and closed the
    proposal, THEN found the book busy -- clips never followed."""
    path = _cast([YULA, FROSTWEAVER])
    _clips("Yula")
    pages = [_page("Yula"), _page("Yula Frostweaver")]
    cast_proposals.add(config.vault_path(), config.book_name(),
                       [{"kind": "duplicate", "names": ["Yula", "Yula Frostweaver"], "evidence": "test"}])
    destination = voice_paths.folder(config.book_name(), voice_paths.MAIN_CHARACTERS, "Yula Frostweaver")
    before = _snapshot(path, *pages, destination)
    with _Busy():
        response = client.post("/api/characters/merge", json={"indices": [0, 1], "merged": dict(FROSTWEAVER)})
    assert response.status_code == 409, response.text
    assert _snapshot(path, *pages, destination) == before, "a refused merge changed something"
    assert len(client.get("/api/characters/proposals").json()["proposals"]) == 1


def test_a_busy_book_refuses_the_fold_before_anything_changes():
    path = _cast([FROSTWEAVER])
    _clips("Yula")
    page = _page("Yula")
    assert "Yula" in character_modeling.orphan_pages(config.vault_path(), config.book_name())
    destination = voice_paths.folder(config.book_name(), voice_paths.MAIN_CHARACTERS, "Yula Frostweaver")
    before = [path.read_bytes(), page.exists(), destination.exists()]
    with _Busy():
        response = client.post("/api/characters/fold-page", json={"page": "Yula", "into": "Yula Frostweaver"})
    assert response.status_code == 409, response.text
    assert [path.read_bytes(), page.exists(), destination.exists()] == before


def test_no_cast_edit_while_extraction_would_overwrite_it():
    """Review 2026-10-13: Phase B writes the cast it read when it started after
    every character, so a merge made meanwhile came undone -- its absorbed
    characters back. Clip-less edits are refused while such a job runs, and
    still allowed beside any other job."""
    anna = {"name": "Anna", "aliases": [], "sex": "female", "age": "adult"}
    path = _cast([dict(FROSTWEAVER), anna])
    page = _page("Yula")
    before = [path.read_bytes(), page.exists()]
    with _Busy("extract"):
        merged = client.post("/api/characters/merge", json={"indices": [0, 1], "merged": dict(anna)})
        folded = client.post("/api/characters/fold-page", json={"page": "Yula", "into": "Anna"})
        edited = client.patch("/api/characters/1", json={"age": "elderly"})
    for response in (merged, folded, edited):
        assert response.status_code == 409 and "Character extraction" in response.text, response.text
    assert [path.read_bytes(), page.exists()] == before, "a refused edit changed something"

    with _Busy("narration_batch"):
        assert client.patch("/api/characters/1", json={"age": "elderly"}).status_code == 200
        assert client.post("/api/characters/merge", json={"indices": [0, 1], "merged": dict(anna)}).status_code == 200


def test_a_failed_voice_transfer_is_recorded_and_can_be_retried():
    path = _cast([YULA, FROSTWEAVER])
    _clips("Yula")
    calls = []

    def failing(*a, **k):
        calls.append(a)
        raise RuntimeError("the TTS server went away")
    saved = voice_packs.import_pack
    voice_packs.import_pack = failing
    try:
        response = client.post("/api/characters/merge", json={"indices": [0, 1], "merged": dict(FROSTWEAVER)})
        assert response.status_code == 200, response.text
        assert _wait(response.json()["job_id"]).status == "failed"
        kept = json.loads(path.read_text())[0]
        assert kept["name"] == "Yula Frostweaver" and kept["breeze"] == YULA["breeze"], "the merge itself stands"
        marker = kept[server.PENDING_VOICE]
        assert marker["from"] == "Yula" and marker["status"] == "failed" and "went away" in marker["error"], marker

        voice_packs.import_pack = lambda *a, **k: calls.append(a) or {"copied": True}
        response = client.post("/api/characters/voice-transfer/retry", json={"name": "Yula Frostweaver"})
        assert response.status_code == 200, response.text
        assert _wait(response.json()["job_id"]).status == "done"
    finally:
        voice_packs.import_pack = saved
    assert server.PENDING_VOICE not in json.loads(path.read_text())[0], "a finished transfer clears its marker"
    assert [(c[3], c[6]) for c in calls] == [("Yula", "Yula Frostweaver")] * 2, calls
    assert client.post("/api/characters/voice-transfer/retry", json={"name": "Yula Frostweaver"}).status_code == 404


def test_merging_into_the_unvoiced_duplicate_adopts_the_voice_and_closes_the_proposal():
    path = _cast([YULA, FROSTWEAVER])
    cast_proposals.add(config.vault_path(), config.book_name(),
                       [{"kind": "duplicate", "names": ["Yula", "Yula Frostweaver"], "evidence": "test"}])
    response = client.post("/api/characters/merge", json={"indices": [0, 1], "merged": dict(FROSTWEAVER)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["adopted_voice_from"] == "Yula" and body["job_id"] is None, "no clips on disk to copy"
    cast = json.loads(path.read_text())
    assert [c["name"] for c in cast] == ["Yula Frostweaver"]
    assert cast[0]["breeze"] == YULA["breeze"], cast[0]
    assert client.get("/api/characters/proposals").json()["proposals"] == []


def test_an_identity_proposal_is_applied_only_when_asked():
    path = _cast([{"name": "Mira", "aliases": [], "sex": "female", "age": "child"}])
    cast_proposals.add(config.vault_path(), config.book_name(), [
        {"kind": "identity", "name": "Mira", "field": "age", "current": "child", "proposed": "adult"},
        {"kind": "identity", "name": "Mira", "field": "sex", "current": "female", "proposed": "male"}])
    open_ = client.get("/api/characters/proposals").json()["proposals"]
    assert len(open_) == 2 and json.loads(path.read_text())[0]["age"] == "child"
    by_field = {p["field"]: p for p in open_}

    response = client.post(f"/api/characters/proposals/{by_field['age']['id']}/apply")
    assert response.status_code == 200, response.text
    assert json.loads(path.read_text())[0]["age"] == "adult"
    response = client.post(f"/api/characters/proposals/{by_field['sex']['id']}/dismiss")
    assert response.status_code == 200, response.text
    assert json.loads(path.read_text())[0]["sex"] == "female"
    assert client.get("/api/characters/proposals").json()["proposals"] == []
    assert client.post(f"/api/characters/proposals/{by_field['sex']['id']}/apply").status_code == 404


def test_a_duplicate_is_not_applied_without_choosing_who_is_kept():
    _cast([YULA, FROSTWEAVER])
    cast_proposals.add(config.vault_path(), config.book_name(),
                       [{"kind": "duplicate", "names": ["Yula", "Yula Frostweaver"], "evidence": "test"}])
    proposal = client.get("/api/characters/proposals").json()["proposals"][0]
    assert client.post(f"/api/characters/proposals/{proposal['id']}/apply").status_code == 400


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except AssertionError as e:
                failures += 1
                print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

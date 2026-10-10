"""The Cast tab's proposals and merge, through the server.

    .venv/bin/python tests/test_cast_proposals_api.py

A merge that keeps an unvoiced character adopts the absorbed one's voice and
closes the duplicate proposal between them; an identity proposal is applied
(or dismissed) on request only. Temp projects root, project and state dir.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
TMP = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(TMP)
os.environ["AUDIOBOOK_PROJECT"] = str(TMP / "Loaded")
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()

import cast_proposals  # noqa: E402
import config  # noqa: E402
import projects  # noqa: E402
import server  # noqa: E402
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
    return path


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

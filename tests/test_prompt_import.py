"""Rewrite prompts import from another project, one by one (#50).

    .venv/bin/python tests/test_prompt_import.py

Only the instruction comes across: for the whole book (never the other
book's chapter span), switched on, without the other book's pre-flight
verdict or edits. The same text and scope already here is skipped. Temp
projects root, project and state dir.
"""
# hardening-gate: isolated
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
for key in ("AUDIOBOOK_READ_ONLY", "AUDIOBOOK_PASSWORD", "AUDIOBOOK_LINK_TOKEN"):
    os.environ.pop(key, None)

import config  # noqa: E402
import projects  # noqa: E402
import script_enhancement as se  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

loaded = projects.create(TMP / "books", "Loaded")
projects.save(loaded, {"source": {"title": "Loaded"}})
config.save({**config.load(), "book_name": "Loaded"})
other = projects.create(TMP / "books", "Older Series")
projects.save(other, {"source": {"title": "Older Book"}})
se.write_prompts(other, "Older Book", [
    {"id": "abbrev", "text": "Replace STR. with Strength.", "enabled": True, "scope": "both",
     "span": {"from": "Book 1 3", "to": "Book 1 9"}, "check": {"verdict": "ok", "text_sha": "x"}},
    {"id": "laughs", "text": "Move (laughing) onto the speaker's line.", "enabled": False, "scope": "breeze"},
    {"id": "tic", "text": "Drop the author's 'he said, grimly'.", "enabled": True},
])
client = TestClient(server.app)


def test_other_projects_prompts_are_offered_in_full():
    sources = client.get("/api/enhancements/import-sources").json()["sources"]
    assert [s["project"] for s in sources] == ["Older Series"], "the loaded project is not a source"
    offered = {p["id"]: p for p in sources[0]["prompts"]}
    assert offered["abbrev"]["text"] == "Replace STR. with Strength." and offered["laughs"]["scope"] == "breeze"
    assert offered["tic"]["scope"] == "both", "a prompt saved before scopes existed is all narration"


def test_only_the_instruction_comes_across_and_a_repeat_is_skipped():
    r = client.post("/api/enhancements/import", json={"project": "Older Series", "ids": ["abbrev", "laughs"]}).json()
    assert r["added"] == 2 and r["skipped"] == 0, r
    mine = {p["text"]: p for p in se.read_prompts(config.vault_path(), "Loaded")}
    abbrev = mine["Replace STR. with Strength."]
    assert "span" not in abbrev and "check" not in abbrev, "another book's chapters and verdict stay there"
    assert abbrev["enabled"] and abbrev["imported_from"] == "Older Series" and abbrev["id"] != "abbrev"
    assert mine["Move (laughing) onto the speaker's line."]["scope"] == "breeze"
    again = client.post("/api/enhancements/import", json={"project": "Older Series", "ids": ["abbrev"]}).json()
    assert again["added"] == 0 and again["skipped"] == 1
    accepted = se.patch_dir(config.vault_path(), "Loaded", "accepted", "both")
    assert not list(accepted.glob("*.json")) if accepted.is_dir() else True, "no edits copied"


def test_unknown_project_or_prompt_is_refused():
    assert client.post("/api/enhancements/import", json={"project": "Nope", "ids": ["abbrev"]}).status_code == 404
    assert client.post("/api/enhancements/import", json={"project": "Older Series", "ids": ["gone"]}).status_code == 400


if __name__ == "__main__":
    # In name order: the repeat check relies on the import before it.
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

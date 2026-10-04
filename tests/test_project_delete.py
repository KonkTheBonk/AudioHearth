"""Deleting a project removes its folder, and nothing it must not.

    .venv/bin/python tests/test_project_delete.py

Everything happens under a temp projects root, pinned with
AUDIOBOOK_PROJECTS_ROOT; AUDIOBOOK_PROJECT pins the "loaded" project to one
of the temp ones, so the user's real project is never the one asked about.
"""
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

import projects  # noqa: E402
import server    # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

projects.create(TMP, "Loaded")
client = TestClient(server.app)


def _project(name: str) -> Path:
    path = projects.create(TMP, name)
    (path / name / "Chapter 1").mkdir(parents=True)
    (path / name / "Chapter 1" / "Someone.md").write_text("x" * 100)
    return path


def test_a_project_is_removed_and_its_size_reported():
    path = _project("Gone")
    usage = projects.delete(path)
    assert not path.exists(), "the folder is still there"
    assert usage["files"] >= 2 and usage["bytes"] >= 100, usage
    assert not (TMP / f".Gone{projects.DELETING_SUFFIX}").exists(), "the renamed folder was left behind"


def test_a_folder_that_holds_something_in_use_is_refused():
    path = _project("Mounted")
    try:
        projects.delete(path, protected=[path / "qwen" / "voices"])
        raise AssertionError("deleted a project whose voices are mounted")
    except ValueError:
        pass
    try:
        projects.delete(TMP, protected=[TMP])
        raise AssertionError("deleted the projects root")
    except ValueError:
        pass
    assert path.exists()


def test_a_plain_folder_is_not_a_project_to_delete():
    plain = TMP / "Just a folder"
    plain.mkdir()
    try:
        projects.delete(plain)
        raise AssertionError("deleted a folder with no manifest")
    except ValueError:
        pass
    assert plain.exists()


def test_a_half_deleted_project_is_not_listed():
    path = _project("Half")
    os.rename(path, path.with_name(f".Half{projects.DELETING_SUFFIX}"))
    names = [p["name"] for p in projects.discover(TMP)]
    assert "Half" not in names, names


def test_the_endpoint_wants_the_typed_name():
    path = _project("Typed")
    r = client.post("/api/projects/delete", json={"path": str(path), "confirm": "typed"})
    assert r.status_code == 400 and path.exists(), (r.status_code, r.text)
    info = client.get("/api/projects/delete-info", params={"path": str(path)}).json()
    assert info["name"] == "Typed" and info["files"] >= 2, info
    r = client.post("/api/projects/delete", json={"path": str(path), "confirm": "Typed"})
    assert r.status_code == 200 and not path.exists(), (r.status_code, r.text)


def test_the_loaded_project_is_refused():
    loaded = TMP / "Loaded"
    r = client.post("/api/projects/delete", json={"path": str(loaded), "confirm": "Loaded"})
    assert r.status_code == 409 and loaded.exists(), (r.status_code, r.text)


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
        except Exception as e:
            failures += 1
            print(f"  ERROR {name}: {e!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

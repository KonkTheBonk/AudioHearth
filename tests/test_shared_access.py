"""What a shared (password, link, read-only) instance gives away.

    .venv/bin/python tests/test_shared_access.py

Issue #35: read-only mode returned this machine's absolute paths (home folder,
projects root) from six endpoints, and the folder pickers' directory listing
answered visitors. Issue #36: nothing slowed down guessing the password or
link token. Issue #37: a read-only visitor could start the QC pass, a job that
holds the book. Issue #43: the QC report lived only in the job's memory.
Temp projects root, project and state dir.
"""
# hardening-gate: isolated
import base64
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
TMP = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(TMP / "books")
os.environ["AUDIOBOOK_PROJECT"] = str(TMP / "books" / "Loaded")
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()
for key in ("AUDIOBOOK_READ_ONLY", "AUDIOBOOK_PASSWORD", "AUDIOBOOK_LINK_TOKEN"):
    os.environ.pop(key, None)

import access  # noqa: E402
import config  # noqa: E402
import projects  # noqa: E402
import qc  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

projects.create(TMP / "books", "Loaded")
config.save({**config.load(), "book_name": "Loaded"})
TEXT = "Chapter 1\nIt begins."
(server._book_dir("Loaded") / "Loaded.txt").write_text(TEXT, encoding="utf-8")
server._book_chapters_path("Loaded").write_text(json.dumps(
    [{"index": 1, "start": 0, "end": len(TEXT), "heading": "Chapter 1", "word_count": 4}]), encoding="utf-8")
client = TestClient(server.app)

# Every GET found returning a host path in read-only mode (2026-10-25).
PATH_GETS = ["/api/config", "/api/projects", "/api/projects/settings", "/api/export/status",
             "/api/audio-backend", "/api/voices/packs/available"]


def test_read_only_shows_no_host_path():
    with patch.object(access, "READ_ONLY", False):
        assert str(TMP) in client.get("/api/projects").text, "the control: a local run shows its paths"
    with patch.object(access, "READ_ONLY", True):
        for path in PATH_GETS:
            r = client.get(path)
            assert r.status_code < 500, (path, r.status_code)
            assert str(TMP) not in r.text, (path, r.text[:300])
        listed = client.get("/api/projects").json()
        assert "Loaded" in json.dumps(listed), "a path is cut to its folder's name, not dropped"


def test_read_only_does_not_list_folders():
    with patch.object(access, "READ_ONLY", True):
        assert client.get("/api/browse").status_code == 403
        assert client.get("/api/browse", params={"path": str(TMP)}).status_code == 403


def test_only_host_paths_are_cut():
    top = next(iter(access._HOST_TOP))
    data = {"path": f"/{top}/someone/Books/Zenith", "url": "/api/narration/audio?label=1",
            "ui": "/ui/js/core.js", "name": "Zenith", "list": [f"/{top}/x/y.wav", "/nonexistent-top/z"], "n": 3}
    assert access.redact_paths(data) == {"path": "Zenith", "url": "/api/narration/audio?label=1",
                                         "ui": "/ui/js/core.js", "name": "Zenith", "list": ["y.wav", "/nonexistent-top/z"],
                                         "n": 3}


def test_failed_logins_are_throttled_and_a_success_resets_the_count():
    def basic(password):
        return {"Authorization": "Basic " + base64.b64encode(f"reader:{password}".encode()).decode()}

    guesser, other = {"cf-connecting-ip": "203.0.113.5"}, {"cf-connecting-ip": "198.51.100.7"}
    with patch.object(access, "PASSWORD", "right"), patch.object(access, "DENY_DELAY_S", 0), \
         patch.object(access, "_failures", {}):
        for _ in range(access.MAX_FAILURES - 1):
            assert client.get("/api/config", headers={**guesser, **basic("wrong")}).status_code == 401
        assert client.get("/api/config", headers={**guesser, **basic("right")}).status_code == 200
        for _ in range(access.MAX_FAILURES):
            assert client.get("/api/config", headers={**guesser, **basic("wrong")}).status_code == 401, \
                "the success started the count again"
        locked = client.get("/api/config", headers={**guesser, **basic("right")})
        assert locked.status_code == 429, "locked out before the credentials are looked at"
        assert int(locked.headers["Retry-After"]) > 0
        assert client.get("/api/config", headers={**other, **basic("right")}).status_code == 200, "per client"
        bare = client.get("/api/identity", headers=guesser)
        assert bare.status_code == 401, "no credential, no guess: the desktop's probe still sees a locked server"


def test_requests_without_credentials_are_never_throttled():
    with patch.object(access, "PASSWORD", "right"), patch.object(access, "DENY_DELAY_S", 5), \
         patch.object(access, "_failures", {}):
        for _ in range(access.MAX_FAILURES * 2):
            assert client.get("/api/identity", headers={"cf-connecting-ip": "192.0.2.9"}).status_code == 401
        assert access._failures == {}, "nothing counted, and the 5 s delay never ran"


def test_a_failed_login_waits():
    import time
    with patch.object(access, "PASSWORD", "right"), patch.object(access, "DENY_DELAY_S", 0.3), \
         patch.object(access, "_failures", {}):
        started = time.monotonic()
        wrong = {"Authorization": "Basic " + base64.b64encode(b"reader:wrong").decode()}
        assert client.get("/api/config", headers={"cf-connecting-ip": "192.0.2.1", **wrong}).status_code == 401
        assert time.monotonic() - started >= 0.3


def test_a_read_only_visitor_cannot_start_the_qc_pass():
    with patch.object(access, "READ_ONLY", True):
        assert client.post("/api/narration/qc-pass").status_code == 403
        assert client.get("/api/narration/qc-report").status_code == 200, "the saved report is readable"


def test_the_qc_report_is_saved_and_a_repair_updates_it():
    vault = config.vault_path()
    assert client.get("/api/narration/qc-report").json() == {"report": None}
    ending = {"check": "clip_endings", "label": "Clip endings", "severity": "warn", "count": 3, "detail": "3 clips"}
    result = {"summary": {"chapters": 2, "excluded_finished": 0, "clean": 0, "flagged": 2, "informational": 0,
                          "by_check": {"clip_endings": 2}},
              "chapters": [{"label": "1", "problems": [dict(ending)]}, {"label": "2", "problems": [dict(ending)]}]}
    qc.save_report(vault, "Loaded", result)
    saved = client.get("/api/narration/qc-report").json()["report"]
    assert saved["chapters"] == result["chapters"] and saved["finished_at"], saved

    assert qc.apply_repair(vault, "Loaded", {"fixed": 5, "found": 6, "kept": [{"label": "2", "index": 4}]})
    report = qc.load_report(vault, "Loaded")
    assert report["chapters"][0]["problems"] == [], "chapter 1's endings were all fixed"
    assert report["chapters"][1]["problems"][0]["count"] == 1 and report["chapters"][1]["problems"][0]["kept"]
    assert report["summary"]["flagged"] == 1 and report["summary"]["clean"] == 1, report["summary"]
    assert report["summary"]["by_check"] == {"clip_endings": 1} and report["repaired_at"]
    assert not qc.apply_repair(vault, "Loaded", {"cancelled": True, "kept": []}), "a cancelled repair changes nothing"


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

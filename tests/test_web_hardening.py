"""What a visitor's browser can be made to do, and what a read can reach.

    .venv/bin/python tests/test_web_hardening.py

Issue #30: every response carries a Content-Security-Policy that lets no
injected markup run script, and the classic UI (which rendered LLM output
unescaped) is not served unless asked for. Issue #57: a GET's `?name=` is
one plain book name -- `../..` made folders and read .txt excerpts outside the
project, for a visitor holding only a read-only link. Temp projects root,
project and state dir. Issue #33: with nothing loaded, a book endpoint is a 400.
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
os.environ.pop("AUDIOBOOK_CLASSIC_UI", None)

import config  # noqa: E402
import projects  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

project = projects.create(TMP / "books", "Loaded")
assert str(config.CONFIG_PATH).startswith(os.environ["AUDIOBOOK_STATE_DIR"]), config.CONFIG_PATH
config.save({**config.load(), "book_name": "Loaded"})
TEXT = "Chapter 1\nIt begins."
(server._book_dir("Loaded") / "Loaded.txt").write_text(TEXT, encoding="utf-8")
server._book_chapters_path("Loaded").write_text(json.dumps(
    [{"index": 1, "start": 0, "end": len(TEXT), "heading": "Chapter 1", "word_count": 4}]), encoding="utf-8")
SECRET = TMP / "private.txt"
SECRET.write_text("my bank login is at https://bank.example.com/login and the pin is 4417\n", encoding="utf-8")
client = TestClient(server.app)

GETS = [("/api/export/status", {}), ("/api/hygiene", {}), ("/api/volumes", {}), ("/api/book/status", {}),
        ("/api/pacing", {}), ("/api/export/cover", {"volume": 1}), ("/api/export/download", {"volume": 1})]


def _tree():
    return sorted(str(p) for p in TMP.rglob("*"))


def test_a_name_that_leaves_the_project_is_refused_and_creates_nothing():
    before = _tree()
    for path, query in GETS:
        for name in ("../../../private", "../made-by-a-GET", "..", "a/b", "a\\b", "x\0y"):
            r = client.get(path, params={**query, "name": name})
            assert r.status_code == 400, (path, name, r.status_code, r.text[:200])
            assert "4417" not in r.text, (path, name)
    assert _tree() == before, sorted(set(_tree()) - set(before))


def test_another_book_must_exist_and_the_loaded_one_still_answers():
    before = _tree()
    for path in ("/api/export/status", "/api/hygiene", "/api/volumes", "/api/pacing"):
        for params, status in (({"name": "Nobody"}, 404), ({"name": "Loaded"}, 200), ({}, 200)):
            r = client.get(path, params=params)
            assert r.status_code == status, (path, params, r.status_code, r.text[:200])
    # The inventory is asked about a name BEFORE its book exists: an answer, not a 404.
    r = client.get("/api/book/status?name=Nobody")
    assert r.status_code == 200 and r.json()["has_text"] is False, r.text
    assert client.get("/api/book/status?name=Loaded").json()["has_text"] is True
    assert _tree() == before, sorted(set(_tree()) - set(before))



def test_nothing_loaded_is_a_400_not_a_traceback():
    # #33: a fresh install, before its first project. Six of the book GETs the
    # interface loads answered 500 with a traceback (config.book_name()).
    saved = config.load()
    config.save({**saved, "book_name": None})
    try:
        for path in ("/api/pacing", "/api/characters", "/api/chapters", "/api/narration/status",
                     "/api/export/status", "/api/hygiene"):
            r = client.get(path)
            assert r.status_code == 400, (path, r.status_code, r.text[:200])
            assert "No book is loaded" in r.json()["detail"], (path, r.text[:200])
    finally:
        config.save(saved)

def test_every_response_says_no_script_but_our_own():
    for path in ("/", "/api/config", "/ui/js/main.js", "/api/no-such-route", "/v2"):
        r = client.get(path)
        csp = r.headers.get("content-security-policy", "")
        directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
        assert directives.get("script-src") == "'self'", (path, csp)
        assert directives.get("object-src") == "'none'" and directives.get("frame-ancestors") == "'none'", (path, csp)
        assert r.headers.get("x-content-type-options") == "nosniff", path


def test_the_ui_needs_no_inline_script():
    """script-src 'self' blocks inline <script> and on*= attributes; the UI
    must keep working under it."""
    import re
    html = (ROOT / "web/static/v2/index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline <script> in index.html"
    for path in sorted((ROOT / "web/static/v2").rglob("*.js")) + [ROOT / "web/static/v2/index.html"]:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\son[a-z]+\s*=\s*[\"'`$]", text), f"on*= handler attribute in {path.name}"
        assert not re.search(r"\beval\(|new Function\(|javascript:", text), f"eval/javascript: in {path.name}"


def test_the_classic_ui_is_not_served_by_default():
    assert not server.CLASSIC_UI
    r = client.get("/v2")
    assert r.status_code == 404 and "not part of this build" in r.text
    assert client.get("/static/app.js").status_code == 404
    assert client.get("/").status_code == 200


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

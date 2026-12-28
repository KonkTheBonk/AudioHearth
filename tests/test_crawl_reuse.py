"""Adding the chapters a check for updates found does not crawl again.

    .venv/bin/python tests/test_crawl_reuse.py

"Add them to the book" walked the whole serial a second time for the 2
chapters the check had just listed (2026-12-28). Drives the real endpoints on a
throwaway project; the crawler itself is a stub that writes its zip and counts
how often it was run. No network.
"""
# hardening-gate: isolated
import json
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import projects  # noqa: E402
import server  # noqa: E402

server.jobs._release_gpu_when_idle = lambda: None      # no model server is ever asked
URL = "https://example.com/fiction/12/slug"


class _Serial:
    """A serial on a site, and a project that imported its first 3 chapters."""

    def __init__(self):
        self.folder = Path(tempfile.mkdtemp())
        self.runs, self.edits = 0, {}
        self.zip = self.folder / "Serial.json.zip"
        self.upstream = 3
        self.open_project("P")
        server.crawler.crawl = self.crawl
        server.crawler.available = lambda: True
        server.crawler.canonical_url = lambda url, **kw: url

    def open_project(self, name):
        project = projects.create(self.folder, name)
        os.environ["AUDIOBOOK_PROJECT"] = str(project)
        self.crawl_for_import()

    def write(self):
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("meta.json", json.dumps({"title": "Serial", "authors": "A", "url": URL, "volumes": [{"id": "v", "serial": 1}]}))
            for n in range(1, self.upstream + 1):
                body = self.edits.get(n, f"Text of chapter {n}. " + "word " * 50)
                z.writestr(f"c/{n}.json", json.dumps({"serial": n, "title": f"{n}. Title {n}", "id": str(n), "volume_id": "v",
                                                      "url": f"{URL}/chapter/{n}", "is_done": True, "content": f"<div><p>{body}</p></div>"}))

    def crawl(self, url, progress_callback=None, cancelled=None, timeout=None):
        self.runs += 1
        self.write()
        return {"artifact": self.zip, "url": URL, "log": []}

    def crawl_for_import(self):
        self.write()
        text, records, _ = server.crawler.assemble(server.crawler.read_artifact(self.zip))
        project = projects.active_project()
        projects.save(project, {"source": {"title": "Serial"}, "crawl": {"url": URL}})
        server._book_text_path("Serial").parent.mkdir(parents=True, exist_ok=True)
        server._book_text_path("Serial").write_text(text, encoding="utf-8")
        server._book_chapters_path("Serial").write_text(json.dumps(records), encoding="utf-8")

    def headings(self):
        return [c["heading"] for c in json.loads(server._book_chapters_path("Serial").read_text())]


def _done(response):
    job = server.jobs._jobs[response["job_id"]]
    deadline = time.monotonic() + 20
    while job.status == "running" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.status == "done", (job.status, job.error)
    return job.result


def _check():
    return _done(server.crawl_check(server.CrawlRequest()))


def _apply(checked):
    return _done(server.crawl_apply(server.CrawlApplyRequest(checked=checked)))


def test_adding_what_a_check_found_does_not_crawl_again():
    serial = _Serial()
    serial.upstream = 5
    found = _check()
    assert len(found["new"]) == 2 and serial.runs == 1
    serial.upstream = 6                  # published meanwhile: not what was shown
    assert _apply(found["checked"])["applied"] == 2
    assert serial.runs == 1, "a second crawl"
    assert len(serial.headings()) == 5
    text = server._book_text_path("Serial").read_text()
    for n, c in enumerate(json.loads(server._book_chapters_path("Serial").read_text()), 1):
        assert f"Text of chapter {n}." in text[c["start"]:c["end"]]
    assert (server._book_dir("Serial") / "_uploads" / serial.zip.name).is_file()
    assert _apply(found["checked"])["applied"] == 0, "the same click twice adds nothing twice"


def test_get_latest_uses_the_check_too():
    serial = _Serial()
    serial.edits = {1: "Rewritten one.", 2: "Rewritten two."}
    found = _check()
    assert [c["index"] for c in found["edited"]] == [1, 2]
    for index in (1, 2):
        assert _done(server.crawl_refresh_chapter(index, server.CrawlRequest(checked=found["checked"])))["changed"]
    assert serial.runs == 1
    text = server._book_text_path("Serial").read_text()
    assert "Rewritten one." in text and "Rewritten two." in text and "Text of chapter 3." in text


def test_it_crawls_when_the_checks_fetch_cannot_be_used():
    def fresh():
        serial = _Serial()
        serial.upstream = 5
        return serial, _check()["checked"]

    serial, _ = fresh()
    assert _apply("")["applied"] == 2 and serial.runs == 2, "no check named (an older page)"

    serial, _ = fresh()
    assert _apply("0" * 32)["applied"] == 2 and serial.runs == 2, "a check from before a restart"

    serial, checked = fresh()
    serial.upstream = 4
    serial.write()                       # another crawl of this novel replaced the file
    assert _apply(checked)["applied"] == 1 and serial.runs == 2

    serial, checked = fresh()
    serial.zip.unlink()
    assert _apply(checked)["applied"] == 2 and serial.runs == 2

    serial, checked = fresh()
    serial.upstream = 3
    serial.open_project("Q")             # the page still holds the other project's check
    serial.upstream = 4
    assert _apply(checked)["applied"] == 1 and serial.runs == 2


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as e:
                failures += 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

"""A book added to a project starts its chapters on their headings (issue #73).

    .venv/bin/python tests/test_volume_append_offsets.py

Adding a book strips the newlines its text starts with, but its chapters were
found in the text BEFORE the strip -- so every boundary landed that many
characters into the book: two leading newlines made the first chapter start
at "apter One", and every unit's span (and hash) was off by as much. Replacing
a book went through the same strip in _rebuild_book. Drives both endpoints on
a throwaway project (AUDIOBOOK_PROJECT pinned); the converted text is stubbed
so the leading newlines are certainly there.
"""
import io
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

import projects  # noqa: E402

BOOK = "B"
WORDS = " ".join(["word"] * 3000)


def _text(*headings):
    return "\n\n".join(f"{h}\n\n{WORDS}" for h in headings)


class _Project:
    def __enter__(self):
        import config
        import server
        self.config, self.server = config, server
        project = projects.create(Path(tempfile.mkdtemp()), "P")
        self.saved = os.environ.get("AUDIOBOOK_PROJECT"), config.book_name, server._convert_upload
        os.environ["AUDIOBOOK_PROJECT"] = str(project)
        config.book_name = lambda: BOOK
        text = _text("Chapter One", "Chapter Two")
        server._book_text_path(BOOK).parent.mkdir(parents=True, exist_ok=True)
        server._book_text_path(BOOK).write_text(text, encoding="utf-8")
        found = server.chapters.build_chapters(text)
        assert [c["heading"] for c in found] == ["Chapter One", "Chapter Two"], found
        server._book_chapters_path(BOOK).write_text(json.dumps(found), encoding="utf-8")
        return server

    def __exit__(self, *exc):
        env, self.config.book_name, self.server._convert_upload = self.saved
        if env is None:
            os.environ.pop("AUDIOBOOK_PROJECT", None)
        else:
            os.environ["AUDIOBOOK_PROJECT"] = env


def _upload(server, name, text):
    server._convert_upload = lambda dest: (text, None, [])
    return server.UploadFile(file=io.BytesIO(text.encode()), filename=name)


def _check_headings(server, volume, headings):
    text = server._book_text_path(BOOK).read_text(encoding="utf-8")
    chapters = [c for c in json.loads(server._book_chapters_path(BOOK).read_text()) if c.get("volume") == volume]
    assert len(chapters) == len(headings), chapters
    for chapter, heading in zip(chapters, headings):
        span = text[chapter["start"]:chapter["end"]]
        assert span.startswith(heading), f"book {volume} chapter starts {span[:15]!r}, not {heading!r}"
        assert chapter["heading"] == heading
    for volume_entry in json.loads(server._book_volumes_path(BOOK).read_text()):
        piece = text[volume_entry["char_start"]:volume_entry["char_end"]]
        if volume_entry["volume"] == volume:
            assert piece.startswith(headings[0]), piece[:15]
    return text, chapters


def test_appending_text_with_leading_newlines():
    with _Project() as server:
        server.append_volume(_upload(server, "two.txt", "\n\n" + _text("Chapter One", "Chapter Two")), title=None)
        text, chapters = _check_headings(server, 2, ["Chapter One", "Chapter Two"])
        assert chapters[-1]["end"] == len(text)
        _check_headings(server, 1, ["Chapter One", "Chapter Two"])
        assert text.startswith(_text("Chapter One", "Chapter Two")), "book 1 moved"


def test_replacing_a_book_with_text_with_leading_newlines():
    with _Project() as server:
        server.append_volume(_upload(server, "two.txt", _text("Chapter One", "Chapter Two")), title=None)
        server.replace_volume(2, _upload(server, "three.txt", "\n\n\n" + _text("Part A", "Part B", "Part C")),
                              title=None)
        text, chapters = _check_headings(server, 2, ["Part A", "Part B", "Part C"])
        assert chapters[-1]["end"] == len(text)
        _check_headings(server, 1, ["Chapter One", "Chapter Two"])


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

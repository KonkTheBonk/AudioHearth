"""EPUB chapter extraction follows the spine and matches complete TOC paths."""
import sys
import tempfile
from pathlib import Path

from ebooklib import epub

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import chapters  # noqa: E402


def _epub(root, paths, insertion_order=(1, 0), toc_order=(0, 1), fragments=False):
    book = epub.EpubBook()
    book.set_identifier("chapter-regression")
    book.set_title("Chapter regression")
    book.set_language("en")
    items = [epub.EpubHtml(uid=f"chapter{i}", title=f"Chapter {i + 1}", file_name=path,
                          content=f'<h1 id="opening">Chapter {i + 1}</h1><p>Body {i + 1} belongs here.</p>')
             for i, path in enumerate(paths)]
    for i in insertion_order:
        book.add_item(items[i])
    extra = epub.EpubHtml(uid="unused", title="Unused", file_name="unused.xhtml",
                         content="<p>UNUSED DOCUMENT MUST NOT BE READ</p>")
    book.add_item(extra)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = items
    book.toc = [epub.Link(paths[i] + ("#opening" if fragments else ""),
                          f"Chapter {i + 1}", f"toc{i}") for i in toc_order]
    target = root / "book.epub"
    epub.write_epub(str(target), book)
    return target


def _check_chapters(text, found):
    assert [c["heading"] for c in found] == ["Chapter 1", "Chapter 2"], found
    assert text.index("Body 1") < text.index("Body 2"), text
    for i, record in enumerate(found, start=1):
        span = text[record["start"]:record["end"]]
        assert f"Body {i}" in span, span
        assert f"Body {3 - i}" not in span, span
    assert "UNUSED DOCUMENT" not in text, text


def test_reading_order_comes_from_the_spine_not_manifest_or_toc_order():
    with tempfile.TemporaryDirectory() as d:
        source = _epub(Path(d), ["one.xhtml", "two.xhtml"], toc_order=(1, 0))
        _check_chapters(*chapters.extract_epub(str(source)))


def test_nested_toc_paths_keep_both_chapter_boundaries():
    with tempfile.TemporaryDirectory() as d:
        source = _epub(Path(d), ["Text/one.xhtml", "Text/two.xhtml"])
        _check_chapters(*chapters.extract_epub(str(source)))


def test_identical_basenames_in_different_folders_remain_distinct():
    with tempfile.TemporaryDirectory() as d:
        source = _epub(Path(d), ["Volume1/chapter.xhtml", "Volume2/chapter.xhtml"])
        _check_chapters(*chapters.extract_epub(str(source)))


def test_toc_fragments_still_match_the_full_document_path():
    with tempfile.TemporaryDirectory() as d:
        source = _epub(Path(d), ["Text/one.xhtml", "Text/two.xhtml"], fragments=True)
        _check_chapters(*chapters.extract_epub(str(source)))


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

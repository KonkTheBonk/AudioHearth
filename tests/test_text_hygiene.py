"""Import-time text checks: what would be read aloud that shouldn't be.

    .venv/bin/python tests/test_text_hygiene.py

Two rules here have a history of eating real content, and both are pinned
against the shape that fooled them:

  * `page_number_line` matched 159 lines in a real book, every one a LitRPG
    stat value ("Agility" / "8" / "Governs dodge"). Real page numbers ascend
    through a document; stat values do not.
  * `front_matter` must catch a table of contents without catching those same
    stat blocks, which are also runs of very short lines. The distinguishing
    signal is that a contents entry is chapter-heading-SHAPED.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import text_hygiene as th  # noqa: E402

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"  {name}: expected {want!r}, got {got!r}")


def hits(rule_id, text):
    return th._line_hits(th.RULES_BY_ID[rule_id], text.split("\n"))


FRONT_MATTER = "\n".join([
    "The Forgotten Faithful", "Book Two of the UnderVerse", "By Jez Cajiao",
    "Contents", "Prologue", "Chapter One", "Chapter Two", "Chapter Three",
    "Chapter Four", "Epilogue",
    "Copyright 2020 by the author", "All rights reserved.",
    "",
    "Thomas sat back with a groan as the wagon bumped over yet another rut in the road, "
    "and he wondered how much further it could possibly be.",
])

STAT_BLOCK = "\n".join([
    "Agility", "8", "Governs dodge and movement.", "Average speed -20%", "0/100",
    "Charisma", "9", "Governs likely success to charm.", "Success chance -10%", "0/100",
    "Rarity", "Magical", "1) Cure Disease", "2) ?", "3) ?",
])


def test_front_matter_is_caught():
    found = hits("front_matter", FRONT_MATTER)
    lines = FRONT_MATTER.split("\n")
    flagged = {lines[i] for i in found}
    check("contents heading caught", "Contents" in flagged, True)
    check("chapter list caught", "Chapter Three" in flagged, True)
    check("prologue caught", "Prologue" in flagged, True)
    check("copyright caught", "All rights reserved." in flagged, True)
    check("prose left alone", any(len(lines[i]) > 90 for i in found), False)


def test_stat_blocks_are_not_front_matter():
    # The trap: a stat block is also a run of very short lines.
    check("stat block untouched", hits("front_matter", STAT_BLOCK), [])


def test_a_lone_chapter_heading_is_not_a_contents_list():
    # A chapter heading doing its job, surrounded by prose, is not front matter.
    body = "\n".join([
        "He closed the door behind him and did not look back at the house.",
        "Chapter Seven",
        "The rain had not let up in three days, and the road was a river of mud.",
        "She waited until the sound of hooves faded before speaking again.",
    ])
    check("single heading in prose ignored", hits("front_matter", body), [])


def test_page_numbers_need_to_ascend():
    ascending = "\n".join(f"Some prose on page {i}.\n{i}" for i in range(1, 30))
    check("ascending page numbers caught", len(hits("page_number_line", ascending)) > 20, True)
    check("stat values not caught", hits("page_number_line", STAT_BLOCK), [])


def test_urls_and_emails_do_not_eat_each_other():
    text = "Write to a@b.com or visit www.example.com for more."
    cleaned, applied = th.apply(text, ["email", "url"])
    check("email removed whole", "a@" not in cleaned, True)
    check("url removed", "example.com" not in cleaned, True)
    check("counts", (applied["email"], applied["url"]), (1, 1))


def main() -> int:
    # Scans globals() rather than calling a hardcoded list. The list version
    # ran every test it named -- but silently ignored any test added
    # afterwards, and the fabricated `total` could not notice: a deliberately
    # failing probe appended to this file reported "30/30 passed", exit 0.
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
        except AssertionError as e:
            failures.append(f"  {name}: {e}")
    print(f"{'FAILED' if failures else 'OK'} -- {len(failures)} failure(s)")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

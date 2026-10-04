"""The "suspicious cast" signal counts only the main cast.

    .venv/bin/python tests/test_cast_stats.py

A thin character -- no description, at most one alias, seen in at most one
chapter -- is the sign of an extraction flooded with stand-ins. A supporting
character (voice_mode "archetype") is thin by definition: it was demoted for
appearing too little. Counting those turned tiering's expected outcome into a
warning (43 of Zenith's 84 walk-ons). AUDIOBOOK_PROJECT is pinned to a
non-project; no book text is needed.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import server  # noqa: E402

THIN = {"voice_description": "", "aliases": [], "chapters_present": ["3"]}
FULL = {"voice_description": "A low, steady voice.", "aliases": ["Bo", "Bobby"], "chapters_present": ["1", "2", "5"]}


def test_a_thin_main_character_counts():
    chars = [{"name": "A", **THIN}, {"name": "B", **FULL}]
    stats = server._character_stats(chars, "no-such-book")
    assert stats["thin"] == 1 and stats["thin_indices"] == [0], stats


def test_a_thin_supporting_character_does_not():
    chars = [{"name": "A", **THIN, "voice_mode": "archetype", "archetype": "generic_kid_1"},
             {"name": "B", **THIN, "voice_mode": "individual"}, {"name": "C", **FULL}]
    stats = server._character_stats(chars, "no-such-book")
    assert stats["thin_indices"] == [1], stats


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

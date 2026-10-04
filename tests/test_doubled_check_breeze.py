"""Step 5's "Check doubled" works in a Breeze project.

    .venv/bin/python tests/test_doubled_check_breeze.py

GET /api/narration/doubled asked qwen3-tts for its voice registry directly,
so in a Breeze project -- whose Qwen servers are stopped -- every check
answered 502 "Cannot reach the TTS server at :8090" (found live on Zenith,
2026-10-03). It must read the active backend's registry, as the QC pass
does. Built on tests/test_breeze_narration.py's stubbed Breeze project,
which fails any call to the Qwen server.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import test_breeze_narration as tb   # noqa: E402  (pins env and stubs before lib imports)
import config                        # noqa: E402
import narration                     # noqa: E402
import server                        # noqa: E402


def test_check_doubled_reads_the_breeze_registry():
    lines = [tb._line("NARRATOR", "The wind rose over the hills."), tb._line("ANNA", "Hello.", "happy", "Bright.")]
    with tb._project(lines) as (project, _requests):
        assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
        saved = config.book_name, config.vault_path
        config.book_name, config.vault_path = (lambda: tb.BOOK), (lambda: project)
        try:
            result = server.narration_doubled("1")
        finally:
            config.book_name, config.vault_path = saved
        assert result["total_units"] == 2, result
        assert result["checked"] == 2, f"the rendered clips were not found: {result}"
        assert result["flagged"] == [], result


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

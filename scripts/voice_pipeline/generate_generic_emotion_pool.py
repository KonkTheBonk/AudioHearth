"""Stage 5b CLI wrapper -- real logic lives in lib/generic_pool.py so the
web backend can import it too (same split voice_enrichment.py/
voice_generation.py already use). See that module's docstring for why this
is a separate, project-wide asset rather than per-book/per-character.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import generic_pool  # noqa: E402


def _print_event(event: dict) -> None:
    print(event.get("message", ""))


def main():
    result = generic_pool.generate_all_missing_pool_clips(progress_callback=_print_event)
    print()
    print(f"Generated: {len(result['generated'])}")
    print(f"Failed: {len(result['failed'])} -- {result['failed']}")


if __name__ == "__main__":
    main()

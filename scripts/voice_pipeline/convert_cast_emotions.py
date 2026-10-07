"""Stage 5c CLI wrapper -- real logic lives in lib/emotion_conversion.py so
the web backend can import it too (same split voice_enrichment.py/
voice_generation.py already use). See that module's docstring for the
full per-character algorithm.
"""
from pathlib import Path

import sys
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import emotion_conversion  # noqa: E402
import seed_vc  # noqa: E402

from vault import default_vault  # noqa: E402

VAULT = default_vault()
BOOK = "The High Crusade (TEST)"


def _print_event(event: dict) -> None:
    print(event.get("message", ""))


def main():
    if not seed_vc.is_available():
        raise SystemExit(
            "seed-vc server isn't reachable at :8091 -- start it first:\n"
            "  seed-vc Setup on the Voices step, or COMPOSE_PROFILES=vc podman-compose up -d seed-vc in the stack folder"
        )

    pool_info = emotion_conversion.pool_status()
    if not pool_info["ready"]:
        raise SystemExit(
            f"Generic pool incomplete -- male missing {pool_info['male']['missing']}, "
            f"female missing {pool_info['female']['missing']}. Run generate_generic_emotion_pool.py first."
        )

    characters_path = VAULT / BOOK / "characters.json"
    result = emotion_conversion.generate_all_emotion_packs(characters_path, progress_callback=_print_event)

    print()
    print(f"Converted: {len(result['generated'])}")
    print(f"Already done (skipped): {len(result['already'])}")
    print(f"No neutral anchor yet: {len(result['no_anchor'])} -- {result['no_anchor']}")
    print(f"Failed: {len(result['failed'])} -- {result['failed']}")


if __name__ == "__main__":
    main()

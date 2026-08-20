"""One-off migration: back-fills age_values/age_disagreement/sex_values/
sex_disagreement onto every already-consolidated character in a book whose
Phase B2 run predates character_modeling.compute_disagreement. Re-derives
everything from the still-on-disk Phase A notes + the B1 clustering
checkpoint (.clusters.json) -- no LLM call, no re-extraction.

Not part of the normal pipeline loop; only needed once per book that was
extracted before this feature existed. See character_modeling.
backfill_disagreement_flags for the real logic.

Usage: backfill_disagreement_flags.py "<book name>"
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling  # noqa: E402

from vault import default_vault  # noqa: E402

VAULT = default_vault()


def main():
    if len(sys.argv) < 2:
        print("Usage: backfill_disagreement_flags.py \"<book name>\"")
        raise SystemExit(1)
    book_name = sys.argv[1]

    result = character_modeling.backfill_disagreement_flags(VAULT, book_name)
    if result["clusters_stale"]:
        print("B1 checkpoint (.clusters.json) is missing or stale for the current notes -- rerun Phase B1 first.")
        raise SystemExit(1)

    print(f"Updated: {len(result['updated'])}")
    for name in result["updated"]:
        print(f"  {name}")
    if result["unmatched"]:
        print(f"\nUnmatched clusters (no exact-name match in characters.json): {len(result['unmatched'])}")
        for name in result["unmatched"]:
            print(f"  {name}")


if __name__ == "__main__":
    main()

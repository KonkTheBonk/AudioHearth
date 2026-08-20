import sys
"""Stage 5a CLI wrapper -- the real logic lives in lib/voice_enrichment.py
(enrich_cast()) so the web backend can import it too. See that module's
docstring for the full explanation of what this resolves and why.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from voice_enrichment import enrich_cast  # noqa: E402

from vault import default_vault  # noqa: E402

VAULT = default_vault()
BOOK = "The High Crusade (TEST)"


def main():
    enrich_cast(VAULT, BOOK)


if __name__ == "__main__":
    main()

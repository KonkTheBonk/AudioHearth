"""Stage 5a CLI wrapper -- the real logic lives in lib/voice_enrichment.py
(enrich_cast()) so the web backend can import it too. See that module's
docstring for the full explanation of what this resolves and why.
"""
from pathlib import Path

from voice_enrichment import enrich_cast

from vault import default_vault

VAULT = default_vault()
BOOK = "The High Crusade (TEST)"


def main():
    enrich_cast(VAULT, BOOK)


if __name__ == "__main__":
    main()

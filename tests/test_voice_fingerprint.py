"""Reuse must notice when a voice's audio has been replaced.

Run directly (no pytest in this venv):

    .venv/bin/python tests/test_voice_fingerprint.py

The bug: _hash_chunk covers text, voice NAME, seed and temperature -- nothing
about what the reference clip contains. Regenerating a character's emotion
pack writes new audio under the same registry name at the same seed, so every
hash input is unchanged and every rendered chunk is reused. The chapter keeps
the voice you just replaced, silently.

The constraint: fixing it by adding the clip's identity to _hash_chunk would
change every hash and invalidate ~8,700 already-rendered chunks. So the
fingerprint is recorded ALONGSIDE the hash, and an entry that predates it is
grandfathered. Those two behaviours are what these tests pin down.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import narration  # noqa: E402

UNITS = [
    {"index": 0, "text": "Hello.", "voice_name": "VoiceA/neutral", "seed": 1, "temperature": 0.7},
    {"index": 1, "text": "Goodbye.", "voice_name": "VoiceB/neutral", "seed": 2, "temperature": 0.7},
]


def _hash(unit):
    return narration._hash_chunk(unit["text"], unit["voice_name"], unit["seed"], unit["temperature"])


def main() -> int:
    fps = {"VoiceA/neutral": "AAAA1111", "VoiceB/neutral": "BBBB2222"}
    narration.voice_fingerprint = lambda name: fps[name]

    legacy = [{"index": u["index"], "hash": _hash(u), "status": "done"} for u in UNITS]
    stamped = [{**e, "voice_name": u["voice_name"], "voice_fp": fps[u["voice_name"]]}
               for e, u in zip(legacy, UNITS)]

    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"  {name}: expected {want}, got {got}")

    check("legacy entries reuse", len(narration.reusable_prior(legacy, UNITS)), 2)
    check("stamped, voices unchanged", len(narration.reusable_prior(stamped, UNITS)), 2)

    fps["VoiceA/neutral"] = "REGENERATED"
    keep = narration.reusable_prior(stamped, UNITS)
    check("stamped, one voice regenerated", len(keep), 1)
    check("regenerated voice's chunk dropped", _hash(UNITS[0]) not in keep, True)
    check("untouched voice's chunk kept", _hash(UNITS[1]) in keep, True)

    # The grandfathering trade, stated as a test so it cannot be "fixed" by
    # accident: a chunk with no recorded fingerprint stays reusable even when
    # its voice has demonstrably changed. That is the price of not
    # invalidating a whole book's audio, and it must be a deliberate choice.
    check("legacy entries survive a voice change", len(narration.reusable_prior(legacy, UNITS)), 2)

    # A failed chunk is never reusable regardless of fingerprints.
    failed = [{**stamped[1], "status": "failed"}]
    check("failed entries never reuse", len(narration.reusable_prior(failed, UNITS)), 0)

    total = 7
    print(f"{total - len(failures)}/{total} passed")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

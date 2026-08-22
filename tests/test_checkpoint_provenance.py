"""A B1 checkpoint records how it was produced, and only a real one is reused.

Issue #16, from a failure that cost two runs in one afternoon.

B1's model name was stale, so every clustering call failed and the caller
fell back to `default_clusters`. That fallback's output was saved as the
checkpoint. The root cause was then fixed and the server restarted -- and the
next run found a checkpoint whose `notes_hash` still matched, skipped B1
entirely, and spent hours consolidating the poisoned clusters. The fix
appeared to do nothing.

The hash covers the INPUT. Nothing recorded whether the output was worth
keeping, so a record of a failure was indistinguishable from a result.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling as cm  # noqa: E402

NOTES = [{"character": f"person{i}", "chapter": "1", "aliases": []} for i in range(5)]
CLUSTERS = [{"canonical_name": f"person{i}", "members": [i]} for i in range(5)]


def vault():
    d = Path(tempfile.mkdtemp())
    (d / "book").mkdir()
    return d


def test_a_real_clustering_is_reused():
    v = vault()
    cm._save_clusters_checkpoint(v, "book", NOTES, CLUSTERS, cm.CLUSTERS_FROM_LLM)
    assert cm._load_clusters_checkpoint(v, "book", NOTES) == CLUSTERS


def test_a_fallback_checkpoint_is_never_reused():
    """The regression. Reusing it means the failure outlives its own fix."""
    v = vault()
    cm._save_clusters_checkpoint(v, "book", NOTES, CLUSTERS, cm.CLUSTERS_FROM_FALLBACK)
    assert cm._load_clusters_checkpoint(v, "book", NOTES) is None


def test_a_checkpoint_without_provenance_is_not_trusted():
    """Every checkpoint written before this field existed dates from the
    period when B1 was silently failing, so 'unknown' is treated as
    unsuitable. Recomputing costs one call; being wrong costs a whole cast."""
    v = vault()
    path = cm._clusters_checkpoint_path(v, "book")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"notes_hash": cm._hash_notes(NOTES), "clusters": CLUSTERS}))
    assert cm._load_clusters_checkpoint(v, "book", NOTES) is None


def test_changed_notes_still_invalidate_regardless_of_source():
    """The original guard must keep working: new notes mean the clustering
    is out of date whoever produced it."""
    v = vault()
    cm._save_clusters_checkpoint(v, "book", NOTES, CLUSTERS, cm.CLUSTERS_FROM_LLM)
    more = NOTES + [{"character": "newcomer", "chapter": "2", "aliases": []}]
    assert cm._load_clusters_checkpoint(v, "book", more) is None


def test_discarding_is_reported():
    """Silent discard would be its own version of the bug -- a run that
    quietly recomputes looks identical to one that quietly reuses."""
    v = vault()
    cm._save_clusters_checkpoint(v, "book", NOTES, CLUSTERS, cm.CLUSTERS_FROM_FALLBACK)
    seen = []
    cm._load_clusters_checkpoint(v, "book", NOTES, progress_callback=seen.append)
    assert seen and "discarding" in seen[0]["message"], seen


def test_missing_checkpoint_is_not_an_error():
    assert cm._load_clusters_checkpoint(vault(), "book", NOTES) is None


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

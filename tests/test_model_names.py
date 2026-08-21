"""Configured preset names must exist on the router.

Reproduced from a six-day silent failure. `BIG_CONTEXT_MODEL` named
"Gemma 4 12B (QAT) - Big Context MTP". On 2026-08-15 the preset was renamed
to "Gemma 4 12B (QAT) - MTP - Big Context MTP" when the MTP build replaced the
non-MTP one, and the constant was not updated.

Every Phase B1 and B2 call then failed all of its retries and fell back
silently -- clustering degraded to one cluster per note, consolidation to
`_naive_merge`. The visible result was a cast of 539 entries for 116 people
and a Phase B2 that "finished" in 15 seconds. Nothing reported an error.

It stayed hidden because B1's result is checkpointed and reused whenever the
note set is unchanged, so the broken call was skipped entirely on every run
for six days, replaying clusters computed before the rename. The first
re-cook that changed the notes exposed it instantly.

The lesson is not "check this string" -- it is that a stale model name is
indistinguishable from a flaky server at the call site, so it has to be
distinguished before the retries start.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import llm  # noqa: E402


def with_presets(presets):
    """Swap list_presets for a fixture, clearing the memo."""
    original = llm.list_presets
    llm.list_presets = lambda base_url=None: [{"id": p} for p in presets]
    llm._served_cache.clear()
    return original


SERVED = [
    "Gemma 4 12B (QAT) - MTP - 3 Workers Max Context",
    "Gemma 4 12B (QAT) - MTP - Big Context MTP",
    "Qwen3.5 9B - MTP",
]


def test_the_exact_rename_that_broke_phase_b_is_caught():
    original = with_presets(SERVED)
    try:
        try:
            llm.assert_model_available("Gemma 4 12B (QAT) - Big Context MTP")
        except llm.ModelNotServedError as e:
            assert "Big Context MTP" in str(e), "the error should name a near match"
            return
        raise AssertionError("a name the router does not serve must raise")
    finally:
        llm.list_presets = original
        llm._served_cache.clear()


def test_a_served_name_passes():
    original = with_presets(SERVED)
    try:
        for name in SERVED:
            llm.assert_model_available(name)
    finally:
        llm.list_presets = original
        llm._served_cache.clear()


def test_the_configured_constants_are_checked_against_one_another():
    """Guards the two names the pipeline actually depends on."""
    original = with_presets(SERVED + [llm.DEFAULT_MODEL, llm.BIG_CONTEXT_MODEL])
    try:
        llm.assert_model_available(llm.DEFAULT_MODEL)
        llm.assert_model_available(llm.BIG_CONTEXT_MODEL)
    finally:
        llm.list_presets = original
        llm._served_cache.clear()


def test_no_model_requested_is_not_an_error():
    """Most calls do not name a preset and take the router's default."""
    original = with_presets(SERVED)
    try:
        llm.assert_model_available(None)
        llm.assert_model_available("")
    finally:
        llm.list_presets = original
        llm._served_cache.clear()


def test_an_unreachable_router_does_not_block_the_call():
    """A lookup failure means the server is down, which the normal error path
    already reports. This check must not turn that into a different error."""
    original = llm.list_presets
    llm.list_presets = lambda base_url=None: (_ for _ in ()).throw(OSError("connection refused"))
    llm._served_cache.clear()
    try:
        llm.assert_model_available("anything at all")
    finally:
        llm.list_presets = original
        llm._served_cache.clear()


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

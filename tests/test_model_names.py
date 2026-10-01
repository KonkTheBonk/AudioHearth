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


def test_a_stale_default_model_is_caught_before_the_retries():
    """The same failure as above, in the form it actually came back in.

    chat() defaults its `model` argument to DEFAULT_MODEL, so a caller naming
    no preset is still asking for a specific one -- but chat_with_retry handed
    the bare None to the guard, which returns immediately for "no model
    requested". The name almost every stage runs on was the one name never
    checked.

    Found live on 2026-09-09: DEFAULT_MODEL had been left pointing at a preset
    renamed on the router. Instead of one ModelNotServedError, every
    orphan-speaker inference failed separately and reported "every retry
    returned an invalid response" -- a config error wearing the costume of a
    model that could not make up its mind, across every label including ones
    as easy as "woman".
    """
    original = with_presets(SERVED)          # deliberately does NOT serve it
    saved_model, saved_chat = llm.DEFAULT_MODEL, llm.chat
    llm.DEFAULT_MODEL = "Gemma 4 12B (QAT) - a preset nobody serves"

    def _must_not_reach_the_server(*args, **kwargs):
        # If the guard ever regresses, this test would otherwise fire a REAL
        # request -- and on a machine that is mid-render, that loads a second
        # model into VRAM beside the TTS one and can take the render down with
        # it. A failing assertion is the only acceptable way for this to fail.
        raise AssertionError("the guard let a call through to the server")

    llm.chat = _must_not_reach_the_server
    try:
        try:
            # Raises before any request: the guard is the first thing it does.
            llm.chat_with_retry("hi", 10, 3, "probe", lambda response: response)
        except llm.ModelNotServedError:
            return
        raise AssertionError("a stale DEFAULT_MODEL must raise before spending retries")
    finally:
        llm.DEFAULT_MODEL, llm.chat = saved_model, saved_chat
        llm.list_presets = original
        llm._served_cache.clear()


def test_the_configured_constants_are_served_right_now():
    """The two names the pipeline depends on, checked against the REAL router.

    This used to stub list_presets with `SERVED + [DEFAULT_MODEL,
    BIG_CONTEXT_MODEL]` and then assert those two were available -- which is
    true by construction and could never fail, including on the day
    DEFAULT_MODEL went stale.

    Skipped rather than failed when the router is unreachable: a laptop with
    no llama.cpp running is not a broken configuration.
    """
    try:
        served = {p["id"] for p in llm.list_presets()}
    except Exception:
        print("  (router unreachable -- constants not checked)")
        return
    if not served:
        print("  (router served no presets -- constants not checked)")
        return
    for label, name in (("DEFAULT_MODEL", llm.DEFAULT_MODEL),
                        ("BIG_CONTEXT_MODEL", llm.BIG_CONTEXT_MODEL),
                        ("SEQUENTIAL_MODEL", llm.SEQUENTIAL_MODEL)):
        assert name in served, (
            f"{label} is {name!r}, which this router does not serve. "
            f"Served: {sorted(served)}")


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

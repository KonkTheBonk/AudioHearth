"""Output budgets are derived from the slot, not hand-tuned per stage.

Two real failures motivate this.

Scene chunking ran with a 10,000-token cap against a 100,096-token slot and a
prompt under 1,000 tokens. Every failing call landed on exactly 10,000:
thinking consumed the budget, the JSON was cut off, the parse failed, and the
chunk was split in half and redone -- while ~96k of the slot sat unused.

And the mirror image, not yet hit but reachable: CLUSTER_MAX_TOKENS is
124,000, which fits Phase B1's 256k slot and is *impossible* on a 60,160 one.
Run B1 on a many-worker preset and every call fails before generating a token.

So a stage's constant is a ceiling -- its own tolerance for how long one call
may take -- and the slot is the hard limit. The budget is the smaller of the
two.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import llm  # noqa: E402

PROMPT = "x" * 3500  # ~1,000 tokens at CHARS_PER_TOKEN


def with_slot(ctx_per_slot, model="M"):
    original = llm.list_presets
    llm.list_presets = lambda base_url=None: [{"id": model, "ctx_per_slot": ctx_per_slot}]
    return original


def test_ceiling_wins_when_the_slot_is_roomy():
    original = with_slot(100096)
    try:
        assert llm.resolve_max_tokens(PROMPT, "M", ceiling=32000) == 32000
    finally:
        llm.list_presets = original


def test_slot_wins_when_the_ceiling_could_never_fit():
    """The B1-on-a-small-preset case: 124,000 into a 60,160 slot."""
    original = with_slot(60160)
    try:
        budget = llm.resolve_max_tokens(PROMPT, "M", ceiling=124000)
        assert budget < 60160, f"budget {budget} must fit the slot"
        assert budget == 60160 - 1000 - llm.OUTPUT_MARGIN_TOKENS, budget
    finally:
        llm.list_presets = original


def test_a_long_prompt_reduces_the_budget():
    """Budget is what is left AFTER the prompt, not a fixed slice of the slot."""
    original = with_slot(60160)
    try:
        short = llm.resolve_max_tokens("x" * 3500, "M", ceiling=124000)
        long = llm.resolve_max_tokens("x" * 350000, "M", ceiling=124000)
        assert long < short, f"long prompt should leave less room: {long} vs {short}"
    finally:
        llm.list_presets = original


def test_never_returns_a_uselessly_small_budget():
    """A prompt that nearly fills the slot should not be clamped to something
    that cannot hold an answer -- better to fail on the response than to
    silently request 12 tokens."""
    original = with_slot(60160)
    try:
        budget = llm.resolve_max_tokens("x" * 300000, "M", ceiling=124000)
        assert budget >= llm.MIN_OUTPUT_TOKENS, budget
    finally:
        llm.list_presets = original


def test_unknown_slot_falls_back_to_the_ceiling():
    """An unreachable router or an unlisted preset must not block the call --
    the existing error path already reports that properly."""
    original = llm.list_presets
    llm.list_presets = lambda base_url=None: (_ for _ in ()).throw(OSError("down"))
    try:
        assert llm.resolve_max_tokens(PROMPT, "M", ceiling=9000) == 9000
    finally:
        llm.list_presets = original


def test_default_ceiling_is_a_latency_bound_not_a_size_guess():
    """Documents intent: at the ~85 tok/s measured on this hardware the
    default ceiling is about six minutes for one stalled call."""
    assert llm.DEFAULT_RUNAWAY_CEILING == 32000
    minutes = llm.DEFAULT_RUNAWAY_CEILING / 85 / 60
    assert 4 < minutes < 8, f"{minutes:.1f} minutes -- revisit the ceiling or this test"


# A ceiling has to be sized for GENERATION, and generation on this model is
# mostly reasoning -- measured at 89-101% of tokens produced at
# reasoning_effort="low". A ceiling set to roughly the answer's size therefore
# guarantees an empty completion: the model spends the whole budget thinking.
#
# Hit for real on the speaker-resolution pass, whose ceiling was 4000 -- about
# what a batch of twelve answers costs. First live call: "4000 tokens in 52.0s
# ... reasoning ~3981 (100%) -- TRUNCATED: hit the 4000-token output cap",
# then an empty response and a parse failure. The 4000 was not a latency
# tolerance, it was a guess at the answer size, which is the one thing a
# ceiling must never be.
REASONING_MULTIPLE = 10   # generation / answer, from the measured share

STAGE_CEILINGS = {
    "scene_chunking.CHUNK_MAX_TOKENS": 32000,
    "speaker_resolution.RESOLVE_MAX_TOKENS": 32000,
}


def test_stage_ceilings_leave_room_for_reasoning():
    """Each stage's ceiling must exceed its answer size by the reasoning
    multiple, or the answer never gets written."""
    import scene_chunking, speaker_resolution
    actual = {
        "scene_chunking.CHUNK_MAX_TOKENS": scene_chunking.CHUNK_MAX_TOKENS,
        "speaker_resolution.RESOLVE_MAX_TOKENS": speaker_resolution.RESOLVE_MAX_TOKENS,
    }
    for name, expected in STAGE_CEILINGS.items():
        assert actual[name] == expected, f"{name} is {actual[name]}, expected {expected}"


def test_a_ceiling_at_answer_size_is_the_bug_this_pins():
    """The failure, stated as arithmetic: an answer needing 1,500 tokens costs
    ~15,000 to generate, so a 4,000 ceiling truncates every time."""
    answer_tokens = 1500
    needed = answer_tokens * REASONING_MULTIPLE
    assert 4000 < needed, "the old ceiling would have been adequate, so this test is wrong"
    import speaker_resolution
    assert speaker_resolution.RESOLVE_MAX_TOKENS >= needed, (
        f"ceiling {speaker_resolution.RESOLVE_MAX_TOKENS} < {needed} needed to generate "
        f"a {answer_tokens}-token answer with reasoning on")


def test_the_raised_ceiling_still_fits_a_real_slot():
    """Raising a ceiling must not create the mirror failure -- a ceiling the
    slot can never serve, which fails before generating a token."""
    import speaker_resolution
    original = with_slot(60000)
    try:
        prompt = "x" * int(20843 * llm.CHARS_PER_TOKEN)   # the real measured prefill
        budget = llm.resolve_max_tokens(prompt, "M", ceiling=speaker_resolution.RESOLVE_MAX_TOKENS)
        assert budget > 4000, budget
        assert budget + 20843 <= 60000, f"budget {budget} + prompt exceeds the slot"
    finally:
        llm.list_presets = original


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

"""The GPU handoff between the pooled LLM and TTS, and the slot sizes it
depends on -- both broken by the move to the R9700 + 4070 stack (2026-10-01).

Two failures, both silent until they cost something:

  * list_presets read ctx-size/parallel from ai-stack's config.ini, which was
    retired on 2026-09-19. With every slot unknown, resolve_max_tokens could
    not clamp, so Phase B's 124k ceiling went raw to a 60k slot -- a
    context-exceeded error, treated as permanent, after which B1 falls back to
    one cluster per note. Flash-Next's presets live in a different file
    altogether and could never have been sized that way.

  * wait_until_llm_unloaded only WAITED, 60 s, for an idle timer the stack had
    raised to 7200 s. Every voice/emotion/narration job started within two
    hours of an LLM stage raised TimeoutError. Measured: a loaded Gemma 12B
    puts ~4.5 GB on the 4070 TTS renders on, so proceeding was not an option
    either -- the fix is to unload.

No real server is touched: httpx and the llm helpers are stubbed throughout.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import llm  # noqa: E402
import resource_monitor  # noqa: E402


class _Response:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise llm.httpx.HTTPStatusError("err", request=None, response=None)


# Trimmed from the real router's /v1/models on 2026-10-01.
ROUTER_MODELS = {"data": [
    {"id": "Gemma 4 12B QAT Q4_K_XL - 60k x5 - MTP",
     "status": {"value": "unloaded", "args": [
         "/app/llama-server", "--alias", "Gemma 4 12B QAT Q4_K_XL - 60k x5 - MTP",
         "--ctx-size", "300000", "--cache-type-k", "q8_0", "--parallel", "5"]}},
    {"id": "Qwen3.8 Flash Next 125B - 256k - Custom Build",
     "status": {"value": "unloaded", "args": [
         "/app/llama-server", "--ctx-size", "262144", "--parallel", "1"]}},
]}


def _with_get(fn, test):
    """Stub HTTP and pin ONE backend -- list_presets pools every configured
    backend, so a fixture served by all of them would be counted once each."""
    saved = (llm.httpx.get, llm.backend_urls)
    llm.httpx.get = fn
    llm.backend_urls = lambda: ["http://router.test/v1"]
    llm._PRESET_CACHE.update(key=None, value=None)
    try:
        test()
    finally:
        llm.httpx.get, llm.backend_urls = saved
        llm._PRESET_CACHE.update(key=None, value=None)


def test_slot_sizes_come_from_the_server_not_a_config_file():
    """Flash-Next 'Custom Build' is served from config-flashnext.ini, which the
    file-based reader never opened. The server knows every preset's argv."""
    saved_path = llm.LLAMA_CONFIG_PATH
    llm.LLAMA_CONFIG_PATH = Path("/nonexistent/config.ini")   # the retired file
    try:
        def check():
            by_id = {p["id"]: p for p in llm.list_presets()}
            gemma = by_id["Gemma 4 12B QAT Q4_K_XL - 60k x5 - MTP"]
            assert (gemma["parallel"], gemma["ctx_per_slot"]) == (5, 60000), gemma
            flash = by_id["Qwen3.8 Flash Next 125B - 256k - Custom Build"]
            assert flash["ctx_per_slot"] == 262144, flash
        _with_get(lambda url, timeout=None, headers=None: _Response(ROUTER_MODELS), check)
    finally:
        llm.LLAMA_CONFIG_PATH = saved_path


def test_phase_b_ceiling_is_clamped_to_the_slot():
    """The consequence that mattered: B1's 124k ceiling must fit a 60k slot."""
    saved_path = llm.LLAMA_CONFIG_PATH
    llm.LLAMA_CONFIG_PATH = Path("/nonexistent/config.ini")
    try:
        def check():
            budget = llm.resolve_max_tokens("x" * 23_584, "Gemma 4 12B QAT Q4_K_XL - 60k x5 - MTP",
                                            ceiling=124_000)
            assert budget < 60_000, f"unclamped: {budget} would overflow a 60k slot"
            assert budget > 40_000, f"over-clamped: {budget}"
        _with_get(lambda url, timeout=None, headers=None: _Response(ROUTER_MODELS), check)
    finally:
        llm.LLAMA_CONFIG_PATH = saved_path


def test_a_sleeping_model_still_counts_as_resident():
    """A slept llama.cpp instance drops its weights but keeps its prompt cache."""
    payload = {"data": [{"id": "a", "status": {"value": "sleeping"}},
                        {"id": "b", "status": {"value": "unloaded"}},
                        {"id": "c", "status": {"value": "loaded"}}]}
    _with_get(lambda url, timeout=None, headers=None: _Response(payload),
              lambda: _assert_equal(llm.loaded_models(), ["a", "c"]))


def _assert_equal(got, want):
    assert got == want, f"{got!r} != {want!r}"


class _FakeRouter:
    """Scripted resident/inflight states, recording every unload."""

    def __init__(self, resident, inflight_sequence):
        self.resident, self.inflight = list(resident), list(inflight_sequence)
        self.unloaded = []

    def install(self):
        saved = (llm.loaded_models, llm.router_inflight, llm.unload, resource_monitor.time.sleep)
        llm.loaded_models = lambda base_url=None: list(self.resident)
        llm.router_inflight = lambda base_url=None: self.inflight.pop(0) if len(self.inflight) > 1 else self.inflight[0]
        def _unload(model, base_url=None):
            assert not self.inflight[0], "unloaded while an answer was still in flight"
            self.unloaded.append(model)
            self.resident.remove(model)
            return True
        llm.unload = _unload
        resource_monitor.time.sleep = lambda s: None
        return saved

    @staticmethod
    def restore(saved):
        llm.loaded_models, llm.router_inflight, llm.unload, resource_monitor.time.sleep = saved


def test_handoff_unloads_every_resident_model_not_just_ours():
    """An OpenCode session's 27B blocks TTS as surely as the pipeline's Gemma."""
    router = _FakeRouter(["Gemma 4 12B QAT Q4_K_XL - 60k x5 - MTP", "Qwen3.8 27B - 256k"], [0])
    saved = router.install()
    try:
        resource_monitor.wait_until_llm_unloaded(timeout=5)
        assert sorted(router.unloaded) == sorted(["Gemma 4 12B QAT Q4_K_XL - 60k x5 - MTP",
                                                  "Qwen3.8 27B - 256k"]), router.unloaded
    finally:
        _FakeRouter.restore(saved)


def test_handoff_waits_for_answers_in_flight_before_unloading():
    """model-router's rule: never cut an answer off."""
    router = _FakeRouter(["Qwen3.8 27B - 256k"], [2, 1, 0])
    saved = router.install()
    try:
        resource_monitor.wait_until_llm_unloaded(timeout=5)
        assert router.unloaded == ["Qwen3.8 27B - 256k"]
    finally:
        _FakeRouter.restore(saved)


def test_handoff_gives_up_rather_than_killing_a_long_answer():
    router = _FakeRouter(["Qwen3.8 27B - 256k"], [1])     # never drains
    saved = router.install()
    try:
        try:
            resource_monitor.wait_until_llm_unloaded(timeout=0)
        except TimeoutError as e:
            assert "not cutting them off" in str(e), e
            assert router.unloaded == [], "must not unload a model mid-answer"
            return
        raise AssertionError("an answer that never finishes must raise, not proceed")
    finally:
        _FakeRouter.restore(saved)


def test_handoff_with_nothing_loaded_does_nothing():
    router = _FakeRouter([], [3])                # inflight is irrelevant if nothing is resident
    saved = router.install()
    try:
        resource_monitor.wait_until_llm_unloaded(timeout=0)
        assert router.unloaded == []
    finally:
        _FakeRouter.restore(saved)



# -- the two-card pool (2026-10-01) ------------------------------------------

POOL = "Gemma 4 12B QAT - Audiobook"
NV, AMD, ROUTER = "http://127.0.0.1:8092/v1", "http://127.0.0.1:8093/v1", "http://localhost:8080/v1"


def _with_backends(per_backend, test):
    """per_backend: {url: [(model id, ctx, parallel)]}; stubs discovery only."""
    saved = (llm.backend_urls, llm._backend_presets)
    llm.backend_urls = lambda: list(per_backend)
    llm._backend_presets = lambda url: [{"id": m, "parallel": par, "ctx_size": ctx,
                                         "ctx_per_slot": ctx // par} for m, ctx, par in per_backend[url]]
    llm._PRESET_CACHE.update(key=None, value=None)
    try:
        test()
    finally:
        llm.backend_urls, llm._backend_presets = saved
        llm._PRESET_CACHE.update(key=None, value=None)


def test_one_id_on_two_backends_is_one_pool():
    """The two one-card instances must read as ONE 10-slot preset, or every
    stage sizes itself for 5 workers and half the slots sit idle."""
    def check():
        pool = next(p for p in llm.list_presets() if p["id"] == POOL)
        assert pool["parallel"] == 10, pool
        assert pool["ctx_per_slot"] == 60000, pool
        assert [b["url"] for b in pool["backends"]] == [NV, AMD], pool
        assert llm.parallel_slots(POOL) == 10
        big = next(p for p in llm.list_presets() if p["id"] == "Qwen3.8 27B - 256k")
        assert big["parallel"] == 1 and [b["url"] for b in big["backends"]] == [ROUTER]
    _with_backends({NV: [(POOL, 300000, 5)], AMD: [(POOL, 300000, 5)],
                    ROUTER: [("Qwen3.8 27B - 256k", 262144, 1)]}, check)


def test_ten_workers_land_five_per_card():
    def check():
        llm._inflight.clear()
        picks = [llm._acquire_backend(POOL) for _ in range(10)]
        try:
            assert picks.count(NV) == 5 and picks.count(AMD) == 5, picks
        finally:
            for u in picks:
                llm._release_backend(u)
        assert not any(llm._inflight.values()), llm._inflight
    _with_backends({NV: [(POOL, 300000, 5)], AMD: [(POOL, 300000, 5)]}, check)


def test_a_small_stage_spreads_over_unequal_cards():
    """5 + 15 slots: five calls must not all go to the bigger card."""
    def check():
        llm._inflight.clear()
        picks = [llm._acquire_backend(POOL) for _ in range(20)]
        try:
            assert sorted([picks[:6].count(NV), picks[:6].count(AMD)]) == [3, 3], picks[:6]
            assert picks.count(NV) == 5 and picks.count(AMD) == 15, picks
        finally:
            for u in picks:
                llm._release_backend(u)
    _with_backends({NV: [(POOL, 300000, 5)], AMD: [(POOL, 900000, 15)]}, check)


LAPTOP, FAST = "http://laptop/v1", "http://worker/s/llm-amd0/v1"
TWO = [{"url": LAPTOP, "parallel": 5}, {"url": FAST, "parallel": 5}]


import tempfile as _tempfile
_LEARNED = Path(_tempfile.mkdtemp()) / "llm_speeds.json"
llm._learned_path = lambda: _LEARNED        # never the real state folder


def _pool_state(speed=None, running=None, waiting=None, length=None):
    """Set the balancer's learned state: running = {url: [(seconds ago, tokens), ...]}."""
    now = llm.time.monotonic()
    llm._learned["loaded"] = True              # nothing read back from disk unless a test asks
    _LEARNED.unlink(missing_ok=True)
    llm._speed.clear(); llm._speed.update(speed or {})
    llm._length.clear(); llm._length.update(length or {})
    llm._waiting.clear(); llm._waiting.update(waiting or {})
    llm._running.clear()
    llm._inflight.clear()
    for url, calls in (running or {}).items():
        llm._running[url] = {object(): (now - ago, tokens) for ago, tokens in calls}
        llm._inflight[url] = len(calls)
    return now


def _clean(fn):
    """The balancer's learned state is module-wide: reset it after the test,
    passed or failed, so no other test inherits speeds it never measured."""
    def run():
        try:
            fn()
        finally:
            _pool_state()
    run.__name__ = fn.__name__
    return run


@_clean
def test_the_last_call_of_a_stage_waits_for_the_fast_card_instead_of_starting_on_the_slow_one():
    """Laptop 57 tok/s alone, idle; worker card 120 alone, busy with a call due
    in ~2 s. Starting on the laptop takes ~140 s; waiting ~2 s and running at
    120 takes ~69 s."""
    now = _pool_state(speed={LAPTOP: {1: 57.0}, FAST: {1: 120.0}}, length={"chunk": 8000},
                      running={FAST: [(64.0, 8000)]})
    assert llm._plan(TWO, "chunk", now) == ("wait", FAST)


@_clean
def test_a_long_queue_puts_the_slow_card_to_work():
    """Ten calls already waiting for the fast card: the laptop finishes one
    long before the fast card would reach it."""
    now = _pool_state(speed={LAPTOP: {1: 57.0}, FAST: {1: 120.0}}, length={"chunk": 8000},
                      running={FAST: [(10.0, 8000)]}, waiting={FAST: 10})
    assert llm._plan(TWO, "chunk", now) == ("start", LAPTOP)


@_clean
def test_an_idle_card_before_a_second_call_on_a_busy_one():
    """The chunking run's numbers: the 4070 at ~131 tok/s per call with two
    running and ~150 alone, the R9700 ~126 alone. Two calls arriving together:
    the second goes to the idle R9700 -- seen live: both on the 4070 while the
    R9700 sat idle."""
    nv, amd = "http://worker/s/llm-nvidia0/v1", FAST
    pool = [{"url": nv, "parallel": 4}, {"url": amd, "parallel": 5}]
    now = _pool_state(speed={nv: {1: 150.0, 2: 131.0}, amd: {1: 126.0}}, length={"chunk": 8000},
                      running={nv: [(1.0, 8000)]})
    assert llm._plan(pool, "chunk", now) == ("start", amd)


@_clean
def test_a_card_far_past_its_estimate_stops_being_worth_waiting_for():
    now = _pool_state(speed={LAPTOP: {1: 57.0}, FAST: {1: 120.0}}, length={"chunk": 8000},
                      running={FAST: [(900.0, 8000)]})     # due after ~67 s, running for 15 min
    assert llm._plan(TWO, "chunk", now) == ("start", LAPTOP)


@_clean
def test_a_card_never_measured_is_tried_when_idle_and_counts_as_the_slowest_while_busy():
    now = _pool_state(speed={FAST: {1: 120.0}})
    assert llm._plan(TWO, "chunk", now) == ("start", LAPTOP), "idle and unmeasured: try it"
    now = _pool_state(speed={FAST: {1: 120.0}}, running={LAPTOP: [(5.0, 4000)]})
    assert llm._plan(TWO, "chunk", now) == ("start", FAST)


@_clean
def test_a_waiting_call_starts_as_soon_as_the_fast_card_frees_up():
    """The real acquire: it blocks while waiting is cheaper, and a release wakes it."""
    import threading
    def check():
        _pool_state(speed={NV: {1: 57.0}, AMD: {1: 120.0}}, length={"chat": 8000})
        first = llm._acquire_backend(POOL, "chat")             # the fast card
        assert first == AMD
        got = []
        t = threading.Thread(target=lambda: got.append(llm._acquire_backend(POOL, "chat")))
        t.start()
        t.join(0.5)
        assert t.is_alive() and not got, "should be waiting for the fast card, not starting on the slow one"
        llm._release_backend(AMD)
        t.join(5)
        assert got == [AMD], got
        _pool_state()
    _with_backends({NV: [(POOL, 300000, 5)], AMD: [(POOL, 300000, 5)]}, check)


@_clean
def test_what_was_learned_survives_a_restart():
    """A stage that sends every call at once places them before any answer: a
    restarted app must start from what earlier runs measured."""
    _pool_state(running={FAST: [(1.0, 4000)]})
    llm._note_speed(FAST, 120.0, 7000, "extract")
    assert _LEARNED.is_file()
    llm._speed.clear(); llm._length.clear()           # the restart
    llm._learned["loaded"] = False
    now = llm.time.monotonic()
    llm._running.clear(); llm._inflight.clear()
    llm._running[LAPTOP] = {object(): (now, 7000)}; llm._inflight[LAPTOP] = 1    # laptop busy, not measured
    assert llm._plan(TWO, "extract", now) == ("start", FAST)
    assert llm._speed[FAST] == {1: 120.0} and llm._length["extract"] == 7000
    _LEARNED.write_text("not json")
    llm._speed.clear(); llm._learned["loaded"] = False
    llm._plan(TWO, "extract", now)                      # unreadable: ignored, no error


@_clean
def test_an_answer_teaches_the_card_speed_and_the_stage_length():
    _pool_state(running={FAST: [(1.0, 4000), (2.0, 4000)]})
    llm._note_speed(FAST, 50.0, 6000, "chunk")
    assert llm._speed[FAST] == {2: 50.0}, "measured at the load it ran at"
    assert round(llm._per_call(FAST, 1), 1) == 81.2, "alone, until measured: 50 * 2**0.7"
    assert round(llm._per_call(FAST, 3), 1) == round(50 * (2 / 3) ** 0.7, 1)
    assert llm._length["chunk"] == 6000 and llm._expected_tokens("chunk") == 6000
    assert llm._expected_tokens("enrich") == 6000, "a stage not seen yet: the average of those seen"
    _pool_state()


def test_a_force_stop_ends_the_retries_instead_of_returning_none():
    """None means "the model could not answer", and B2 writes a fallback page
    for it -- a force-stop must raise instead, mid-call or between retries."""
    import httpx
    from openai import APIConnectionError
    saved = (llm.chat, llm.assert_model_available, llm.resolve_max_tokens)
    calls = []

    def dying_chat(*a, **k):
        calls.append(1)
        llm.abort_inflight()                      # the button, pressed during the call
        raise APIConnectionError(request=httpx.Request("POST", "http://x"))
    llm.chat, llm.assert_model_available = dying_chat, lambda *a, **k: None
    llm.resolve_max_tokens = lambda prompt, model, ceiling, base_url=None: ceiling
    try:
        llm.chat_with_retry("p", 100, 3, "test", lambda r: r)
    except llm.Aborted:
        pass
    else:
        raise AssertionError("a force-stopped call returned instead of raising")
    finally:
        llm.chat, llm.assert_model_available, llm.resolve_max_tokens = saved
    assert calls == [1], f"retried {len(calls) - 1} time(s) after the stop"


def test_a_mismatched_slot_budgets_to_the_smaller_one():
    """A call may land on either card, so its output budget must fit both."""
    def check():
        assert llm.slot_size(POOL) == 30000
    _with_backends({NV: [(POOL, 150000, 5)], AMD: [(POOL, 300000, 5)]}, check)


def _with_residents(state, inflight, test):
    """state: {url: [model ids]}, mutated by unload."""
    saved = (llm._backend_residents, llm.resident_models, llm.router_inflight, llm.unload, llm.time.sleep)
    unloaded = []
    llm._backend_residents = lambda url: list(state.get(url, []))
    llm.resident_models = lambda base_url=None: [(u, m) for u, ms in state.items() for m in ms]
    llm.router_inflight = lambda base_url=None: inflight.pop(0) if len(inflight) > 1 else inflight[0]
    def _unload(model, base_url=None):
        assert not inflight[0], "unloaded while an answer was in flight"
        state[base_url].remove(model); unloaded.append((base_url, model)); return True
    llm.unload = _unload
    llm.time.sleep = lambda s: None
    try:
        test(unloaded)
    finally:
        llm._backend_residents, llm.resident_models, llm.router_inflight, llm.unload, llm.time.sleep = saved


def test_make_room_evicts_the_router_but_not_the_other_half_of_the_pool():
    """Loading on the 4070 must not unload the same model on the R9700."""
    state = {NV: [], AMD: [POOL], ROUTER: ["Qwen3.8 27B - 256k"]}
    def check(unloaded):
        llm.make_room(NV, POOL, progress_callback=lambda e: None)
        assert unloaded == [(ROUTER, "Qwen3.8 27B - 256k")], unloaded
        assert state[AMD] == [POOL]
    _with_residents(state, [0], check)


def test_make_room_waits_for_a_router_answer_before_evicting():
    state = {NV: [], ROUTER: ["Qwen3.8 27B - 256k"]}
    def check(unloaded):
        llm.make_room(NV, POOL, progress_callback=lambda e: None)
        assert unloaded == [(ROUTER, "Qwen3.8 27B - 256k")]
    _with_residents(state, [1, 1, 0], check)


def test_make_room_gives_up_rather_than_cutting_off_an_answer():
    state = {NV: [], ROUTER: ["Qwen3.8 27B - 256k"]}
    def check(unloaded):
        try:
            llm.make_room(NV, POOL, progress_callback=lambda e: None, timeout=0)
        except RuntimeError as e:
            assert "not cutting them" in str(e) and unloaded == [], (e, unloaded)
            return
        raise AssertionError("must raise, not evict a model mid-answer")
    _with_residents(state, [1], check)


def test_make_room_is_free_once_the_model_is_resident():
    state = {NV: [POOL], ROUTER: ["Qwen3.8 27B - 256k"]}
    def check(unloaded):
        llm.make_room(NV, POOL)
        assert unloaded == [], "a resident model needs no room made"
    _with_residents(state, [0], check)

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

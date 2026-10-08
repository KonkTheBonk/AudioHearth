"""A long LLM answer is not cut off by the client (issue #31).

    .venv/bin/python tests/test_llm_timeout.py

The OpenAI client was built with the SDK defaults: a 600 s timeout for every
call and two retries of its own. The slowest real calls decode at ~36 tok/s,
so a chunking call allowed 32,000 tokens needs ~15 minutes and a B1/B2 call
far longer -- killed at 600 s, retried twice by the SDK, then by
chat_with_retry, and B1 fell back to one cluster per note: a bad cast, not a
reported failure. No real server is touched: the client class is stubbed.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import httpx  # noqa: E402
import llm    # noqa: E402
from openai import APIConnectionError, APIStatusError  # noqa: E402

SLOWEST_MEASURED_TOK_S = 36


class _Client:
    built = []

    def __init__(self, **kwargs):
        _Client.built.append(kwargs)
        self.chat = self
        self.completions = self

    def create(self, **kwargs):
        raise APIConnectionError(request=httpx.Request("POST", "http://x"))


def _stubbed(fn):
    saved = (llm.OpenAI, llm.assert_model_available, llm.resolve_max_tokens, llm._acquire_backend,
             llm._release_backend, llm.make_room, llm.time.sleep)
    sleeps = []
    llm.OpenAI = _Client
    llm.assert_model_available = lambda *a, **k: None
    llm.resolve_max_tokens = lambda prompt, model, ceiling, base_url=None: ceiling
    llm._acquire_backend = lambda model, label="chat": "http://x/v1"
    llm._release_backend = lambda url: None
    llm.make_room = lambda *a, **k: None
    llm.time.sleep = sleeps.append
    _Client.built.clear()
    try:
        return fn(sleeps)
    finally:
        (llm.OpenAI, llm.assert_model_available, llm.resolve_max_tokens, llm._acquire_backend,
         llm._release_backend, llm.make_room, llm.time.sleep) = saved


def test_the_timeout_outlasts_the_longest_legitimate_answer():
    for max_tokens in (400, 32000, 56000, 124000):
        prompt = "x" * 200000
        seconds = llm.call_timeout(prompt, "system", max_tokens)
        assert seconds >= max_tokens / SLOWEST_MEASURED_TOK_S + 60, (max_tokens, seconds)
    assert llm.call_timeout("short", None, 400) < 300, "a small call should still give up within minutes"


def test_the_client_has_no_retries_of_its_own_and_the_sized_timeout():
    def run(sleeps):
        llm.chat_with_retry("p" * 7000, 32000, 3, "probe", lambda r: r)
        assert len(_Client.built) == 3, f"{len(_Client.built)} calls for 3 attempts"
        for kwargs in _Client.built:
            assert kwargs["max_retries"] == 0, kwargs
            timeout = kwargs["timeout"]
            assert timeout.read == llm.call_timeout("p" * 7000, None, 32000), timeout
            assert timeout.read > 32000 / SLOWEST_MEASURED_TOK_S, timeout
            assert timeout.connect == llm.CONNECT_TIMEOUT
        return sleeps
    sleeps = _stubbed(run)
    assert sleeps == [llm.CONNECTION_BACKOFF_SECONDS, 2 * llm.CONNECTION_BACKOFF_SECONDS], \
        f"a lost connection retried without waiting: {sleeps}"


def test_a_context_exceeded_error_is_not_retried():
    class Exceeded(_Client):
        def create(self, **kwargs):
            response = httpx.Response(500, request=httpx.Request("POST", "http://x"))
            raise APIStatusError("the request exceeds the available context size", response=response,
                                 body={"error": {"message": "the request exceeds the available context size"}})

    def run(sleeps):
        llm.OpenAI = Exceeded
        assert llm.chat_with_retry("p", 100, 3, "probe", lambda r: r) is None
        assert len(_Client.built) == 1 and not sleeps, (len(_Client.built), sleeps)
    _stubbed(run)


def test_an_explicit_none_model_asks_for_the_default():
    """Stages pass their request's `model` through, which is None since LLM
    Setup replaced the per-stage dropdowns. Sent as-is, the request had no
    model and the server answered 400 "model name is missing"."""
    asked = []

    class Capture(_Client):
        def create(self, **kwargs):
            asked.append(kwargs.get("model"))
            raise APIConnectionError(request=httpx.Request("POST", "http://x"))

    def run(sleeps):
        llm.OpenAI = Capture
        llm.chat_with_retry("p", 100, 1, "probe", lambda r: r, model=None)
        assert asked == [llm.DEFAULT_MODEL], asked
    _stubbed(run)


def test_a_retry_failure_is_reported_to_the_job_not_just_the_terminal():
    def run(sleeps):
        events = []
        llm.chat_with_retry("p", 100, 2, "probe", lambda r: r, progress_callback=events.append)
        assert [e.get("api_error") for e in events] == [True, True], events
    _stubbed(run)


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
        except Exception as e:
            failures += 1
            print(f"  ERROR {name}: {e!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

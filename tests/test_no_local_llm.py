"""A computer that runs no LLM says so (#25).

    .venv/bin/python tests/test_no_local_llm.py

An 8 GB card cannot hold the LLM's weights, so setup lists no LLM for such a
computer and it uses a worker's. Every call used to go to the built-in default
address instead, burning its retries on "connection refused". Also the LLM
Setup floor: below 45k context most calls fail (#25). Temp state only.
"""
# hardening-gate: isolated
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
STATE = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_STATE_DIR"] = str(STATE)
os.environ["AUDIOBOOK_ENDPOINTS"] = str(STATE / "endpoints.json")
os.environ["AUDIOBOOK_PROJECT"] = str(STATE / "no-project")
os.environ.pop("AUDIOBOOK_LLM_URL", None)

import endpoints  # noqa: E402
import llm  # noqa: E402
import llm_setup  # noqa: E402

FILE = Path(os.environ["AUDIOBOOK_ENDPOINTS"])


def _write(data):
    FILE.write_text(json.dumps(data), encoding="utf-8")


def test_setup_without_an_llm_card_means_none():
    _write({"llm": {"backends": []}, "breeze": {"backends": [{"base_url": "http://fixture.invalid:9", "enabled": True}]}})
    assert endpoints.none_enabled("llm") and not endpoints.none_enabled("breeze")
    assert llm.backend_urls() == [], "unloading and the status panels see no LLM"
    for call in (lambda: llm.assert_model_available("Gemma"), lambda: llm.chat("hi", model="Gemma")):
        try:
            call()
        except llm.NoBackend as e:
            assert "Workers" in str(e), e
        else:
            raise AssertionError("a call with no LLM went somewhere")


def test_every_llm_card_off_is_none_too():
    _write({"llm": {"backends": [{"base_url": "http://llm-nvidia0:8080/v1", "enabled": False}]}})
    assert endpoints.none_enabled("llm") and llm.backend_urls() == []


def test_a_worker_or_a_card_or_an_override_is_an_llm():
    _write({"llm": {"backends": [{"base_url": "http://192.0.2.5:8700/s/llm-amd0/v1", "enabled": True}]}})
    assert not endpoints.none_enabled("llm") and llm.backend_urls() == ["http://192.0.2.5:8700/s/llm-amd0/v1"]
    _write({"llm": {"backends": []}})
    os.environ["AUDIOBOOK_LLM_URL"] = "http://fixture.invalid:9/v1"
    try:
        assert not endpoints.none_enabled("llm"), "an override names one"
    finally:
        del os.environ["AUDIOBOOK_LLM_URL"]


def test_a_checkout_without_an_llm_entry_keeps_the_default():
    _write({"tts": {"backends": []}})
    assert not endpoints.none_enabled("llm")
    assert llm.backend_urls() == [endpoints.SERVICES["llm"]["default"]]
    FILE.unlink()
    assert not endpoints.none_enabled("llm")


def test_the_context_floor_is_45k():
    assert llm_setup.MIN_CTX == 45_000
    for ctx, ok in ((40_000, False), (44_999, False), (45_000, True)):
        try:
            llm_setup.validate({"ctx_per_worker": ctx, "cards": {}})
        except llm_setup.SetupError as e:
            # No card here: past the context rule, the "one card" rule refuses.
            assert ("Context per worker" in str(e)) != ok, (ctx, str(e))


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

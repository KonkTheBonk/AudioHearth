"""/api/status asks only the active backend's servers, briefly (2026-10-14).

    .venv/bin/python tests/test_status_probe.py

In a Breeze project it asked the stopped Qwen container, whose name no longer
resolves: every status call waited 2.5-5 s, the UI's 3 s poll stacked them (7
in flight, up to 21 s each), they filled the browser's request slots for the
server, and voice samples and chapters stopped playing. Model servers stubbed.
"""
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import server  # noqa: E402


def _patched(backend, **fns):
    saved = {"active": server.audio_backend.active, "servers": server.breeze_tts.servers,
             "breeze_loaded": server.breeze_tts.loaded_model, "tts_loaded": server.tts.loaded_model,
             "seed_vc": server.seed_vc.is_available}
    server.audio_backend.active = lambda *a, **k: backend
    server.breeze_tts.servers = fns.get("servers", lambda: [])
    server.breeze_tts.loaded_model = fns.get("breeze_loaded", lambda *a, **k: None)
    server.tts.loaded_model = fns.get("tts_loaded", lambda *a, **k: None)
    server.seed_vc.is_available = fns.get("seed_vc", lambda *a, **k: False)

    def restore():
        server.audio_backend.active = saved["active"]
        server.breeze_tts.servers = saved["servers"]
        server.breeze_tts.loaded_model = saved["breeze_loaded"]
        server.tts.loaded_model = saved["tts_loaded"]
        server.seed_vc.is_available = saved["seed_vc"]
    return restore


def test_a_breeze_project_never_asks_qwen_or_seed_vc():
    asked, timeouts = [], []

    def never(*a, **k):
        raise AssertionError("a Breeze project's status asked a Qwen or seed-vc server")

    def breeze(url, timeout=None):
        asked.append(url)
        timeouts.append(timeout)
        if url.endswith("down"):
            raise server.breeze_tts.BreezeTTSError("unreachable")
        return "breeze-tts-2" if url.endswith("b") else None
    restore = _patched("breeze", servers=lambda: ["http://down", "http://a", "http://b"], breeze_loaded=breeze,
                       tts_loaded=never, seed_vc=never)
    try:
        assert server._audio_status() == {"tts_model": "breeze-tts-2", "seed_vc_available": None}
    finally:
        restore()
    assert asked == ["http://down", "http://a", "http://b"], "an unreachable card is skipped, not fatal"
    assert set(timeouts) == {server.STATUS_PROBE_TIMEOUT} and server.STATUS_PROBE_TIMEOUT <= 3


def test_a_qwen_project_asks_its_own_servers_briefly():
    timeouts = []

    def tts_loaded(timeout=None):
        timeouts.append(timeout)
        return "qwen3-tts"

    def seed_vc(timeout=None):
        timeouts.append(timeout)
        return True
    restore = _patched("qwen", tts_loaded=tts_loaded, seed_vc=seed_vc)
    try:
        assert server._audio_status() == {"tts_model": "qwen3-tts", "seed_vc_available": True}
    finally:
        restore()
    assert timeouts == [server.STATUS_PROBE_TIMEOUT] * 2


def test_the_ui_never_stacks_status_calls():
    for path in ("web/static/v2/js/shell.js", "web/classic/app.js"):
        text = (ROOT / path).read_text()
        body = re.search(r"async function pollStatus\(\) \{(.*?)\n\}", text, re.S).group(1)
        assert "if (statusOut) return;" in body and "statusOut = false" in body.split("finally")[-1], path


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

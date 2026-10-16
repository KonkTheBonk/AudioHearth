"""A worker's cards in the main machine's LLM and TTS Setup (lib/worker_setup.py,
lib/llm_setup.py, lib/audio_setup.py), against a fake worker agent.

    .venv/bin/python tests/test_worker_setup.py

The fake agent answers /status and /setup as web/worker_agent.py does and
records what /setup/llm and /setup/services were sent. The point of each test:
a worker's cards show up keyed by the worker, are stored with the project only
once the user applies them, reach the worker with exactly the project's
choices, and a worker that is off costs a note, never the local setup.
"""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

TOKEN = "s" * 32
MODEL = "Gemma 4 12B QAT - Audiobook"
STATE = Path(tempfile.mkdtemp())
BOOKS = Path(tempfile.mkdtemp())
LLM_DIR = Path(tempfile.mkdtemp())
sent = []

# This machine: one card, nothing running on it (addresses that refuse).
(STATE / "cards.json").write_text(json.dumps({
    "schema": 1, "cards": [{"id": "nvidia0", "label": "RTX 3080 Ti Laptop GPU", "vendor": "nvidia"}],
    "services": [{"kind": "llm", "card": "nvidia0", "service": "llm-nvidia0", "url": "http://127.0.0.1:9/v1"},
                 {"kind": "breeze", "card": "nvidia0", "service": "breeze-tts-nvidia0", "url": "http://127.0.0.1:9"},
                 {"kind": "tts", "card": "nvidia0", "service": "qwen3-tts-nvidia0", "url": "http://127.0.0.1:9"}]}))
(LLM_DIR / "presets-nvidia0.ini").write_text(f"[{MODEL}]\nm = /models/x.gguf\nctx-size = 300000\nparallel = 5\n")
os.symlink("presets-nvidia0.ini", LLM_DIR / "active-nvidia0.ini")
os.environ.update(AUDIOBOOK_STATE_DIR=str(STATE), AUDIOBOOK_PROJECTS_ROOT=str(BOOKS), AUDIOBOOK_LLM_PRESETS=str(LLM_DIR))

WORKER_SERVICES = [
    {"service": "llm-nvidia0", "kind": "llm", "card": "nvidia0", "label": "RTX 4070 Ti SUPER", "vendor": "nvidia"},
    {"service": "breeze-tts-nvidia0", "kind": "breeze", "card": "nvidia0", "label": "RTX 4070 Ti SUPER", "vendor": "nvidia",
     "batch": [32, 8500]},
    {"service": "llm-amd0", "kind": "llm", "card": "amd0", "label": "Radeon AI PRO R9700", "vendor": "amd"},
    {"service": "breeze-tts-amd0", "kind": "breeze", "card": "amd0", "label": "Radeon AI PRO R9700", "vendor": "amd"},
    {"service": "qwen3-tts-amd0", "kind": "tts", "card": "amd0", "label": "Radeon AI PRO R9700", "vendor": "amd"},
]


class FakeAgent(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, body, status=200):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("authorization") != f"Bearer {TOKEN}":
            return self._json({"detail": "token"}, 401)
        if self.path == "/status":
            return self._json({"app": "audiobook-worker", "in_flight": 2, "gpus": [
                {"vendor": "nvidia", "total": 16 * 2**30, "used": 3 * 2**30}],
                "services": [{**s, "path": f"/s/{s['service']}", "in_flight": 2 if s["kind"] == "llm" else 0,
                              "served": 7} for s in WORKER_SERVICES]})
        if self.path == "/setup":
            return self._json({"app": "audiobook-worker", "controls": True, "services": [
                {**s, "running": s["kind"] != "tts", "total_mib": 16376, "used_mib": 3000,
                 **({"workers": 4, "ctx_per_worker": 60000, "resident": False} if s["kind"] == "llm" else {})}
                for s in WORKER_SERVICES]})
        return self._json({"detail": "no"}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        sent.append((self.path, body))
        if self.path == "/setup/llm":
            return self._json({"cards": [{"service": s, "enabled": e["enabled"], "workers": e["workers"],
                                          "restarted": True, "measured_mib": 9000} for s, e in body["cards"].items()]})
        if self.path == "/setup/services":
            return self._json({"started": body["start"], "stopped": body["stop"]})
        if self.path == "/setup/restart":
            return self._json({"restarted": [s["service"] for s in WORKER_SERVICES if (s["kind"] == "llm") == (body["kind"] == "llm")]})
        return self._json({"detail": "no"}, 404)


agent = ThreadingHTTPServer(("127.0.0.1", 0), FakeAgent)
threading.Thread(target=agent.serve_forever, daemon=True).start()
ADDRESS = f"http://127.0.0.1:{agent.server_port}"
KEY = f"127.0.0.1:{agent.server_port}"

import audio_backend  # noqa: E402
import audio_setup  # noqa: E402
import endpoints  # noqa: E402
import llm_setup  # noqa: E402
import projects  # noqa: E402
import worker_setup  # noqa: E402
import workers  # noqa: E402

PROJECT = projects.create(BOOKS, "Book One")
os.environ["AUDIOBOOK_PROJECT"] = str(PROJECT)
workers.add(ADDRESS, TOKEN)


def _reset():
    sent.clear()
    projects.save(PROJECT, {"llm": {}, "audio": {}})


def test_a_workers_cards_are_keyed_by_the_worker_and_reach_it_through_the_agent():
    llm = worker_setup.remote_cards("llm")
    assert [c["service"] for c in llm] == [f"{KEY}/llm-nvidia0", f"{KEY}/llm-amd0"]
    assert llm[0]["url"] == f"{ADDRESS}/s/llm-nvidia0/v1" and llm[0]["remote"] == "llm-nvidia0"
    breeze = {c["remote"]: c for c in worker_setup.remote_cards("breeze")}
    assert breeze["breeze-tts-nvidia0"]["batch"] == (32, 8500), "the worker's own batch"
    assert breeze["breeze-tts-amd0"]["batch"] == (48, 11000), "else the vendor's"


def test_the_llm_popup_shows_a_workers_cards_as_the_worker_runs_them_until_the_project_stores_them():
    _reset()
    assert all("/" not in s for s in llm_setup.current(PROJECT)["cards"]), "nothing stored: nothing to send"
    d = llm_setup.describe(PROJECT)
    remote = {c["service"]: c for c in d["cards"] if c.get("worker")}
    assert remote[f"{KEY}/llm-nvidia0"]["workers"] == 4 and remote[f"{KEY}/llm-nvidia0"]["total_mib"] == 16376
    assert remote[f"{KEY}/llm-nvidia0"]["reachable"] is True
    local = [c for c in d["cards"] if not c.get("worker")]
    assert [c["service"] for c in local] == ["llm-nvidia0"], "the local card is still there, first"


def test_applying_the_llm_setup_sends_each_worker_its_cards_with_the_projects_context():
    _reset()
    setup = llm_setup.validate({"ctx_per_worker": 60000, "cards": {
        "llm-nvidia0": {"enabled": True, "workers": 5},
        f"{KEY}/llm-nvidia0": {"enabled": True, "workers": 3}, f"{KEY}/llm-amd0": {"enabled": False, "workers": 5}}})
    results = worker_setup.apply_llm(setup)
    assert sent == [("/setup/llm", {"ctx_per_worker": 60000, "measure": True, "cards": {
        "llm-nvidia0": {"enabled": True, "workers": 3}, "llm-amd0": {"enabled": False, "workers": 5}}})], sent
    by = {r["service"]: r for r in results}
    assert by[f"{KEY}/llm-nvidia0"]["measured_mib"] == 9000 and by[f"{KEY}/llm-nvidia0"]["label"].endswith("on 127.0.0.1")
    # Stored, the project's setup now carries them -- and the off card leaves this machine's pool.
    projects.save(PROJECT, {"llm": setup})
    assert set(llm_setup.current(PROJECT)["cards"]) == {"llm-nvidia0", f"{KEY}/llm-nvidia0", f"{KEY}/llm-amd0"}
    worker_setup.set_enabled("llm", setup["cards"])
    pool = {b["base_url"]: b["enabled"] for b in endpoints.backends("llm")}
    assert pool[f"{ADDRESS}/s/llm-nvidia0/v1"] is True and pool[f"{ADDRESS}/s/llm-amd0/v1"] is False


def test_a_worker_key_never_carries_over_to_a_local_card():
    # A project made on a machine whose LLM is llm-4070: its local entry
    # carries over to llm-nvidia0; the worker's llm-nvidia0 must not compete.
    _reset()
    projects.save(PROJECT, {"llm": {"ctx_per_worker": 60000, "cards": {
        "llm-4070": {"enabled": True, "workers": 2}, f"{KEY}/llm-nvidia0": {"enabled": True, "workers": 3}}}})
    cards = llm_setup.current(PROJECT)["cards"]
    assert cards["llm-nvidia0"] == {"enabled": True, "workers": 2}, cards


def test_an_unknown_card_is_refused_and_one_the_popup_left_out_is_left_alone():
    _reset()
    try:
        llm_setup.validate({"ctx_per_worker": 60000, "cards": {"10.0.0.9:8700/llm-nvidia0": {"enabled": True}}})
        raise AssertionError("an unknown worker card was accepted")
    except llm_setup.SetupError:
        pass
    setup = llm_setup.validate({"ctx_per_worker": 60000, "cards": {"llm-nvidia0": {"enabled": True, "workers": 2}}})
    assert set(setup["cards"]) == {"llm-nvidia0"}


def test_audio_cards_on_a_worker_are_on_by_default_and_narration_batches_to_them():
    _reset()
    cards = audio_setup.current(PROJECT, "breeze")["cards"]
    assert cards[f"{KEY}/breeze-tts-nvidia0"] == {"enabled": True} and cards[f"{KEY}/breeze-tts-amd0"] == {"enabled": True}
    limits = audio_setup.batch_limits(PROJECT)
    assert limits[f"{ADDRESS}/s/breeze-tts-amd0"] == (48, 11000)
    assert limits[f"{ADDRESS}/s/qwen3-tts-amd0"] == (audio_setup.DEFAULT_LINES, audio_setup.DEFAULT_LINES * audio_setup.CHARS_PER_LINE)


def test_a_breeze_project_runs_the_workers_breeze_servers_and_stops_its_qwen():
    _reset()
    audio_backend.set_active(PROJECT, "breeze")
    projects.save(PROJECT, {"audio": {"breeze": {"cards": {"breeze-tts-nvidia0": {"enabled": True},
                                                           f"{KEY}/breeze-tts-amd0": {"enabled": False}}}}})
    assert audio_setup.push_workers(PROJECT) == []
    calls = [body for path, body in sent if path == "/setup/services"]
    assert {"start": ["breeze-tts-nvidia0"], "stop": ["breeze-tts-amd0"]} in calls, calls
    assert {"start": [], "stop": ["qwen3-tts-amd0"]} in calls, "the other backend's server is stopped"


GONE = {"id": "10.0.0.9", "address": "http://127.0.0.1:9", "token": TOKEN, "label": "gone",
        "services": [{"service": "llm-nvidia0", "kind": "llm", "label": "RTX", "vendor": "nvidia", "path": "/s/llm-nvidia0"},
                     {"service": "breeze-tts-nvidia0", "kind": "breeze", "label": "RTX", "vendor": "nvidia",
                      "path": "/s/breeze-tts-nvidia0"}]}


def test_a_worker_that_is_off_is_offline_not_a_problem():
    # 2026-10-13: the workstation's app was closed, and the studio's start
    # stopped on eight copies of "connection refused". Offline is a state.
    _reset()
    saved = workers.load()
    workers._save(saved + [GONE])
    found = []
    worker_setup.on_missed, hook = (lambda: found.append(1)), worker_setup.on_missed
    try:
        key = "127.0.0.1:9/llm-nvidia0"
        results = worker_setup.apply_llm({"ctx_per_worker": 60000, "cards": {key: {"enabled": True, "workers": 2}}})
        assert len(results) == 1 and results[0]["offline"] is True and "error" not in results[0], results
        results += worker_setup.apply_services("breeze", {"127.0.0.1:9/breeze-tts-nvidia0": {"enabled": True}})
        assert worker_setup.summarize(results) == [], "offline is not a problem"
        assert worker_setup.missed() == ["http://127.0.0.1:9"] and found == [1], "catch-up started once"
        d = llm_setup.describe(PROJECT)
        card = next(c for c in d["cards"] if c["service"] == key)
        assert card["reachable"] is False and card["offline"] is True and card["error"] is None, card
        machine = next(m for m in worker_setup.topology(__import__("cards").load(), [], {})["machines"]
                       if m["address"] == "http://127.0.0.1:9")
        assert (machine["reachable"], machine["offline"], machine["error"]) == (False, True, None), machine
    finally:
        worker_setup.on_missed = hook
        worker_setup._mark("http://127.0.0.1:9", False)
        workers._save(saved)


def test_a_worker_that_answers_with_an_error_is_one_line_per_error():
    results = [{"label": f"{card} on ws", "error": "the worker at ws runs an older AudioHearth"}
               for card in ("RTX", "Radeon", "RTX", "Radeon")] + [{"label": "RTX on other", "offline": True}]
    assert worker_setup.summarize(results) == ["RTX on ws, Radeon on ws: the worker at ws runs an older AudioHearth"]


def test_a_worker_that_comes_back_gets_the_projects_setup():
    import server
    pushed = []
    saved = (server.WORKER_CATCH_UP_SECONDS, server._push_workers, worker_setup.answers)
    server.WORKER_CATCH_UP_SECONDS = 0
    def successful_push(path, only=None):
        pushed.append(only)
        worker_setup._mark(only, False)  # _push_workers reconciles the complete push
        return []
    server._push_workers = successful_push
    worker_setup.answers = lambda address: address == "http://w1"
    worker_setup._mark("http://w1", True)
    worker_setup._mark("http://w2", True)
    try:
        done = threading.Event()

        def run():
            server._catch_up_workers()
            done.set()
        threading.Thread(target=run, daemon=True).start()
        for _ in range(200):
            if pushed:
                break
            done.wait(0.01)
        assert pushed and set(pushed) == {"http://w1"}, "only the worker that answers, only to it"
        assert worker_setup.missed() == ["http://w2"]
        worker_setup._mark("http://w2", False)
        assert done.wait(2), "the loop ends when nothing is missing"
    finally:
        server.WORKER_CATCH_UP_SECONDS, server._push_workers, worker_setup.answers = saved
        worker_setup._mark("http://w1", False)
        worker_setup._mark("http://w2", False)


def test_the_topology_shows_every_computer_its_cards_and_what_each_server_is_doing():
    _reset()
    import cards
    t = worker_setup.topology(cards.load(), [], {})
    here, worker = t["machines"]
    assert here["name"] == "This computer" and [s["running"] for s in here["cards"][0]["services"]] == [False, False, False]
    assert worker["reachable"] and worker["in_flight"] == 2
    by_card = {c["label"]: c for c in worker["cards"]}
    assert set(by_card) == {"RTX 4070 Ti SUPER", "Radeon AI PRO R9700"}
    llm = next(s for s in by_card["RTX 4070 Ti SUPER"]["services"] if s["kind"] == "llm")
    assert llm["running"] is True and llm["in_flight"] == 2 and llm["served"] == 7
    qwen = next(s for s in by_card["Radeon AI PRO R9700"]["services"] if s["kind"] == "tts")
    assert qwen["running"] is False
    assert by_card["RTX 4070 Ti SUPER"]["total_mib"] == 16384


def test_the_emergency_stop_reaches_every_worker_and_one_that_is_off_is_only_reported():
    _reset()
    gone = {"id": "x", "address": "http://127.0.0.1:9", "token": TOKEN, "label": "gone", "services": []}
    saved = workers.load()
    workers._save(saved + [gone])
    try:
        out = {r["worker"]: r for r in worker_setup.emergency_stop("llm")}
        assert out[ADDRESS]["restarted"] == ["llm-nvidia0", "llm-amd0"], out
        assert "offline" in out["http://127.0.0.1:9"]["error"]
        assert ("/setup/restart", {"kind": "llm"}) in sent
    finally:
        workers._save(saved)


def test_test_connection_counts_servers_switched_off_on_purpose_as_fine():
    _reset()
    r = worker_setup.test_connection(ADDRESS, None, ("llm", "breeze"))
    by = {s["service"]: s for s in r["services"]}
    assert r["ms"] is not None and by["qwen3-tts-amd0"]["ok"] is False and by["qwen3-tts-amd0"]["off"] is True
    assert r["ok"] is True, "the Qwen server is stopped because the project is on Breeze: not a fault"
    r = worker_setup.test_connection(ADDRESS, None, ("llm", "tts", "seed_vc"))
    assert r["ok"] is False, "a Qwen project expects it running"
    assert "not a worker" in worker_setup.test_connection("http://10.9.9.9:8700")["error"]


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

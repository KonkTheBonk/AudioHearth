"""The main machine's side of a worker (lib/workers.py), end to end against a
real worker agent (web/worker_agent.py) with a fake model server behind it.

    .venv/bin/python tests/test_workers.py

The fake server does what the real ones do with a request's `project`: reads
the voice from <mirror>/<project>/Data/TTS_Data/<backend>/Voices and writes the
clip to .../Clips. The point of each test: the app's own clients, unchanged at
their call sites, get a worker's clip into THIS project's Clips/ as a local
server would have left it -- the voices sent once, the token always.
"""
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

TOKEN = "w" * 32
MIRROR = Path(tempfile.mkdtemp())
STATE = Path(tempfile.mkdtemp())          # the main machine's state (workers.json, endpoints.json)
BOOKS = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_STATE_DIR"] = str(STATE)
os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(BOOKS)
# These fixtures exercise the endpoint lists they write and their own local
# fake agent. Deployment/release model URL overrides must not mask those lists.
for service in ("LLM", "TTS", "SEED_VC", "BREEZE"):
    os.environ.pop(f"AUDIOBOOK_{service}_URL", None)
requests_seen = []


class FakeModelServer(BaseHTTPRequestHandler):
    """Breeze's /v1/synthesize_items, Qwen's /v1/voice_clone and seed-vc's
    /v1/convert, reduced to their file behaviour."""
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
        self._json({"status": "ok", "voices": []})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["content-length"])))
        requests_seen.append((self.path, req, self.headers.get("authorization")))
        backend = "Breeze2" if self.path == "/v1/synthesize_items" else "Qwen"
        tree = MIRROR / req["project"] / "Data" / "TTS_Data" / backend
        if self.path == "/v1/convert":
            items = [{"voice": req["target"], "reads": req["source"], "output_path": req["output_path"]}]
        else:
            items = req.get("items") or [req]
        clips = []
        for item in items:
            voice = tree / "Voices" / f"{item['voice']}.wav"
            if not voice.is_file() or (backend == "Qwen" and self.path == "/v1/voice_clone"
                                        and not voice.with_suffix("").with_suffix(".reference.txt").exists()
                                        and not (tree / "Voices" / f"{item['voice']}.reference.txt").exists()):
                return self._json({"detail": f"Voice {item['voice']!r} not registered"}, 404)
            for extra in item.get("reads", []):
                found = (tree / "Voices" / f"{extra}.wav").is_file() or (tree / "Clips" / f"{extra}.wav").is_file()
                if not found:
                    return self._json({"detail": f"no audio at {extra}"}, 404)
            out = tree / "Clips" / f"{item['output_path']}.wav"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"RIFF-rendered-from-" + voice.read_bytes()[:32])
            clips.append({"path": str(out), "rel": f"{item['output_path']}.wav", "seconds": 1.0})
        self._json({"clips": clips})


fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeModelServer)
threading.Thread(target=fake.serve_forever, daemon=True).start()
worker_state = Path(tempfile.mkdtemp())
(worker_state / "cards.json").write_text(json.dumps({
    "schema": 1, "cards": [{"id": "nvidia0", "label": "RTX 3080 Ti Laptop GPU", "vendor": "nvidia"}],
    "services": [{"kind": k, "card": "nvidia0", "service": s, "url": f"http://127.0.0.1:{fake.server_port}"}
                 for k, s in (("breeze", "breeze-tts-nvidia0"), ("tts", "qwen3-tts-nvidia0"), ("seed_vc", "seed-vc-nvidia0"))]}))
os.environ.update(WORKER_TOKEN=TOKEN, WORKER_MIRROR=str(MIRROR), WORKER_CARDS=str(worker_state / "cards.json"))

import uvicorn  # noqa: E402
import resource_monitor  # noqa: E402
resource_monitor.query_gpus = lambda: []   # /status belongs to the fake agent, not this host
import worker_agent  # noqa: E402

agent_socket = socket.socket()
agent_socket.bind(("127.0.0.1", 0))
AGENT_PORT = agent_socket.getsockname()[1]
allowed_listeners = getattr(sys, "_hardening_fixture_listeners", set())
allowed_listeners.add(agent_socket)
server = uvicorn.Server(uvicorn.Config(worker_agent.app, host="127.0.0.1", port=AGENT_PORT, log_level="warning"))
server_thread = threading.Thread(target=server.run, kwargs={"sockets": [agent_socket]}, daemon=True)
server_thread.start()
deadline = time.monotonic() + 5
while not server.started:
    assert server_thread.is_alive() and time.monotonic() < deadline, "fake worker did not start"
    time.sleep(0.01)
ADDRESS = f"http://127.0.0.1:{AGENT_PORT}"

import breeze_tts  # noqa: E402
import endpoints  # noqa: E402
import projects  # noqa: E402
import seed_vc  # noqa: E402
import tts  # noqa: E402
import workers  # noqa: E402

PROJECT = projects.create(BOOKS, "Book One")
os.environ["AUDIOBOOK_PROJECT"] = str(PROJECT)


def _voice(backend, name, data, transcript="Hello there."):
    root = projects.voices_dir(PROJECT, backend)
    (root / f"{name}.wav").parent.mkdir(parents=True, exist_ok=True)
    (root / f"{name}.wav").write_bytes(data)
    (root / f"{name}.reference.txt").write_text(transcript)


def test_adding_a_worker_puts_its_servers_in_the_pools_and_removing_takes_them_out():
    endpoints.set_backends("breeze", [{"base_url": "http://127.0.0.1:7860", "enabled": True, "label": "local"}])
    worker = workers.add(f"127.0.0.1:{AGENT_PORT}", TOKEN)
    assert worker["address"] == ADDRESS
    urls = endpoints.enabled_base_urls("breeze")
    assert urls == ["http://127.0.0.1:7860", f"{ADDRESS}/s/breeze-tts-nvidia0"], urls
    assert f"{ADDRESS}/s/qwen3-tts-nvidia0" in endpoints.enabled_base_urls("tts")
    assert workers.headers(urls[1]) == {"Authorization": f"Bearer {TOKEN}"} and workers.headers(urls[0]) == {}
    workers.remove(f"127.0.0.1:{AGENT_PORT}")
    assert endpoints.enabled_base_urls("breeze") == ["http://127.0.0.1:7860"], "only the local server is left"
    assert workers.load() == [] and workers.headers(urls[1]) == {}
    try:
        workers.add(ADDRESS, "wrong-token-wrong-token")
    except workers.WorkerError as e:
        assert "refused the token" in str(e)
    else:
        raise AssertionError("a wrong token was accepted")


def test_breeze_narration_uses_a_worker_whose_mirror_holds_fewer_voices_than_the_project():
    # The project has voices; the worker's mirror has none yet (they are sent
    # per request). Counting them skipped every worker card as "bound to a
    # different project" (found on the laptop, 2026-10-08).
    import audio_backend
    import breeze_narration
    audio_backend.set_active(PROJECT, "breeze")
    _voice("breeze", "Book One/main/Ada/neutral", b"RIFF-ada")
    endpoints.set_backends("breeze", [])
    workers.add(ADDRESS, TOKEN)
    try:
        messages = []
        chosen = breeze_narration.pool(lambda p: messages.append(p["message"]))
        assert chosen == [f"{ADDRESS}/s/breeze-tts-nvidia0"], (chosen, messages)
    finally:
        workers.remove(ADDRESS)


def test_a_breeze_batch_on_a_worker_leaves_its_clips_in_this_project():
    workers.add(ADDRESS, TOKEN)
    url = f"{ADDRESS}/s/breeze-tts-nvidia0"
    _voice("breeze", "Book One/main_characters/Jax/neutral", b"JAX-VOICE-" * 50)
    requests_seen.clear()
    items = [{"text": "Hi.", "voice": "Book One/main_characters/Jax/neutral", "seed": 1, "output_path": "narration/Book One/1/0000"},
             {"text": "Yes.", "voice": "Book One/main_characters/Jax/neutral", "seed": 1, "output_path": "narration/Book One/1/0001"}]
    result = breeze_tts.synthesize_items(items, base_url=url)
    clips = projects.audio_dir(PROJECT, "breeze")
    for clip, item in zip(result["clips"], items):
        local = clips / f"{item['output_path']}.wav"
        assert local.read_bytes() == b"RIFF-rendered-from-" + (b"JAX-VOICE-" * 50)[:32], local
        assert clip["path"] == str(local), "the clip's path is this machine's copy"
    mirrored = MIRROR / "Book One/Data/TTS_Data/Breeze2/Voices/Book One/main_characters/Jax"
    assert (mirrored / "neutral.wav").is_file() and (mirrored / "neutral.reference.txt").read_text() == "Hello there."
    assert requests_seen[-1][2] is None, "the model server never sees the token"


def test_a_voice_is_sent_once_and_again_only_when_it_changes():
    workers.add(ADDRESS, TOKEN)
    url = f"{ADDRESS}/s/qwen3-tts-nvidia0"
    _voice("qwen", "Book One/main_characters/Ana/neutral", b"ANA-1" * 40)
    mirrored = MIRROR / "Book One/Data/TTS_Data/Qwen/Voices/Book One/main_characters/Ana/neutral.wav"
    tts.synthesize("Line one.", voice="Book One/main_characters/Ana/neutral", output_path="n/a0", base_url=url)
    first = mirrored.stat().st_mtime_ns
    time.sleep(0.02)
    tts.synthesize("Line two.", voice="Book One/main_characters/Ana/neutral", output_path="n/a1", base_url=url)
    assert mirrored.stat().st_mtime_ns == first, "unchanged: not sent again"
    _voice("qwen", "Book One/main_characters/Ana/neutral", b"ANA-2" * 40)     # regenerated under the same name
    tts.synthesize("Line three.", voice="Book One/main_characters/Ana/neutral", output_path="n/a2", base_url=url)
    assert mirrored.read_bytes() == b"ANA-2" * 40, "a changed voice replaces the worker's copy"
    assert (projects.audio_dir(PROJECT, "qwen") / "n/a2.wav").read_bytes().endswith((b"ANA-2" * 40)[:32])


def test_seed_vc_reads_sources_from_clips_and_the_target_from_voices():
    workers.add(ADDRESS, TOKEN)
    url = f"{ADDRESS}/s/seed-vc-nvidia0"
    _voice("qwen", "Book One/main_characters/Ana/neutral", b"ANA-T" * 40)
    pool = projects.audio_dir(PROJECT, "qwen") / "_pool/angry.wav"
    pool.parent.mkdir(parents=True, exist_ok=True)
    pool.write_bytes(b"ANGRY" * 40)
    rels = seed_vc.convert_batch(["_pool/angry"], "Book One/main_characters/Ana/neutral", "packs/Ana/angry", base_url=url)
    assert rels == ["packs/Ana/angry.wav"]
    assert (projects.audio_dir(PROJECT, "qwen") / "packs/Ana/angry.wav").is_file()
    assert (MIRROR / "Book One/Data/TTS_Data/Qwen/Clips/_pool/angry.wav").read_bytes() == b"ANGRY" * 40


def test_a_worker_that_is_gone_fails_like_a_server_that_is_down():
    workers.add(ADDRESS, TOKEN)
    stored = workers.load()
    stored[0]["address"] = "http://127.0.0.1:9"            # nothing listens there
    workers._save(stored)
    try:
        # The transport failure is synthetic: port 9 need not be unused.
        with patch.object(workers.httpx, "post", side_effect=workers.httpx.ConnectError("synthetic offline")):
            breeze_tts.synthesize_items([{"text": "x", "voice": "Book One/main_characters/Jax/neutral", "seed": 1, "output_path": "o"}],
                                        base_url="http://127.0.0.1:9/s/breeze-tts-nvidia0")
    except breeze_tts.BreezeTTSError as e:
        assert "worker" in str(e).lower(), e
    else:
        raise AssertionError("no error")
    finally:
        workers._save([])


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
    server.should_exit = True
    server_thread.join(5)
    allowed_listeners.discard(agent_socket)
    agent_socket.close()
    fake.shutdown()
    fake.server_close()
    assert not server_thread.is_alive(), "fake worker did not stop"
    sys.exit(1 if failures else 0)

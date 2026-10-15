"""Interrupted voice transfers retain their marker and can finish after restart.

Run with .venv/bin/python tests/test_voice_transfer_recovery.py.
Synthetic projects/state, fresh in-memory job registries, stubbed TTS and
GPU cleanup, and an outbound-socket guard keep this off live installations.
The inspector checks execute the real text.js with its imports stubbed in Node.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))   # lib first, as before
SCRATCH = tempfile.TemporaryDirectory(prefix="voice-transfer-recovery-")
TMP = Path(SCRATCH.name)
# Do not inherit a real vault, endpoints file, worker settings or access mode.
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
os.environ.update({
    "AUDIOBOOK_PROJECTS_ROOT": str(TMP / "projects"),
    "AUDIOBOOK_PROJECT": str(TMP / "projects" / "Synthetic"),
    "AUDIOBOOK_STATE_DIR": str(TMP / "state"),
    "AUDIOBOOK_TTS_ROOT": str(TMP / "tts"),
    "AUDIOBOOK_ENDPOINTS": str(TMP / "state" / "endpoints.json"),
})


def _no_connection(*args, **kwargs):
    raise AssertionError("Transfer fixtures must never open a network connection")


socket.socket.connect = _no_connection
socket.socket.connect_ex = _no_connection

import config  # noqa: E402
import jobs  # noqa: E402
import projects  # noqa: E402
import server  # noqa: E402
import tts  # noqa: E402
import voice_packs  # noqa: E402
import voice_paths  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

projects.create(TMP / "projects", "Synthetic")
config.save({**config.load(), "book_name": "Synthetic"})
assert config.CONFIG_PATH.is_relative_to(TMP)
assert config.vault_path().is_relative_to(TMP)
assert voice_paths.root().is_relative_to(TMP)
client = TestClient(server.app)
SOURCE, TARGET = "Source", "Kept"
IDENTITY = {"name": TARGET, "aliases": [SOURCE], "voice_seed": 1007,
            "breeze": {"seed": 1007, "design": "Synthetic voice design."}}

# A completed job otherwise tries to unload every configured model server.
jobs._release_gpu_when_idle = lambda: None


def _wait(job_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = jobs.get(job_id)
        if job.status != "running":
            return job
        time.sleep(0.01)
    raise AssertionError(f"Fixture job {job_id} did not finish")


@contextmanager
def _pending(status="pending", donor=True):
    # A new registry reproduces the state after the server process exited.
    with tempfile.TemporaryDirectory(dir=TMP) as fixture, \
            patch.object(jobs, "_jobs", {}):
        path = Path(fixture) / "characters.json"
        marker = {"from": SOURCE, "status": status}
        if status == "failed":
            marker["error"] = "RuntimeError: synthetic registration failure"
        path.write_text(json.dumps([
            {"name": server.character_modeling.NARRATOR_NAME},
            {**IDENTITY, server.PENDING_VOICE: marker},
        ]), encoding="utf-8")
        clips = Path(fixture) / "voices"
        with patch.object(server, "_characters_path", return_value=path), \
                patch.object(voice_paths, "root", return_value=clips):
            if donor:
                source = voice_paths.folder(config.book_name(), voice_paths.MAIN_CHARACTERS, SOURCE)
                source.mkdir(parents=True)
                (source / "neutral.wav").write_bytes(b"RIFF synthetic source")
                (source / "neutral.reference.txt").write_text("Synthetic spoken words.")
            try:
                yield path
            finally:
                assert not jobs.active_for_book(config.book_name()), "fixture left a live job"


def _marker():
    response = client.get("/api/characters")
    assert response.status_code == 200, response.text
    character = next(c for c in response.json()["characters"] if c["name"] == TARGET)
    return character.get(server.PENDING_VOICE)


def _retry():
    return client.post("/api/characters/voice-transfer/retry", json={"name": TARGET})


def test_persisted_pending_with_fresh_registry_is_retryable_without_rewriting_it():
    with _pending() as path:
        before = path.read_bytes()
        assert jobs.running() == []
        assert _marker() == {"from": SOURCE, "status": "pending", "retryable": True}
        assert path.read_bytes() == before, "reading recovery state must retain the persisted marker"


def test_retry_repairs_partial_clips_and_reregisters_them_before_clearing_marker():
    with _pending() as path:
        source = voice_paths.folder(config.book_name(), voice_paths.MAIN_CHARACTERS, SOURCE)
        (source / "furious.wav").write_bytes(b"RIFF synthetic furious")
        destination = voice_paths.folder(config.book_name(), voice_paths.MAIN_CHARACTERS, TARGET)
        destination.mkdir(parents=True)
        (destination / "neutral.wav").write_bytes(b"incomplete old copy")
        (destination / "stray.wav").write_bytes(b"unrelated old voice")
        registered = []

        def register(name, audio_path, reference_text):
            assert _marker()["retryable"] is False
            assert server.PENDING_VOICE in json.loads(path.read_text())[1]
            registered.append(name)
            Path(audio_path).with_suffix(".reference.txt").write_text(reference_text)

        with patch.object(tts, "is_available", return_value=False), \
                patch.object(tts, "register_voice", side_effect=register):
            response = _retry()
            assert response.status_code == 200, response.text
            assert _wait(response.json()["job_id"]).status == "done"
        assert _marker() is None
        kept = json.loads(path.read_text())[1]
        assert kept == IDENTITY, "retry must preserve the adopted identity, seed and design"
        assert (destination / "neutral.wav").read_bytes() == (source / "neutral.wav").read_bytes()
        assert (destination / "furious.wav").read_bytes() == (source / "furious.wav").read_bytes()
        assert not (destination / "stray.wav").exists()
        assert set(registered) == {voice_paths.registry_name(config.book_name(), voice_paths.MAIN_CHARACTERS, TARGET, e)
                                   for e in ("neutral", "furious")}
        assert _retry().status_code == 404, "a finished transfer cannot be started again"


def test_active_transfer_refuses_duplicate_retry_without_changing_pending_marker():
    with _pending() as path:
        entered, release = threading.Event(), threading.Event()
        calls = []

        def copying(*args, **kwargs):
            calls.append(args)
            entered.set()
            assert release.wait(5), "fixture did not release transfer"
            return {"copied": True}

        with patch.object(voice_packs, "import_pack", side_effect=copying):
            response = _retry()
            assert response.status_code == 200, response.text
            job_id = response.json()["job_id"]
            try:
                assert entered.wait(5)
                before = path.read_bytes()
                assert _marker()["retryable"] is False
                assert _retry().status_code == 409
                assert path.read_bytes() == before
                assert len(calls) == 1
            finally:
                release.set()
                assert _wait(job_id).status == "done"
        assert _marker() is None


def test_an_unrelated_book_job_blocks_retry_before_any_mutation():
    with _pending(status="failed") as path:
        release = threading.Event()
        job_id = jobs.start(lambda **kwargs: release.wait(5), book_name=config.book_name(), kind="extract")
        try:
            before = path.read_bytes()
            assert _marker()["retryable"] is False
            with patch.object(voice_packs, "import_pack") as copying:
                assert _retry().status_code == 409
                copying.assert_not_called()
            assert path.read_bytes() == before
        finally:
            release.set()
            _wait(job_id)
        assert _marker()["retryable"] is True


def test_a_failed_recovery_retains_its_error_and_can_be_retried_successfully():
    with _pending() as path:
        with patch.object(voice_packs, "import_pack", side_effect=RuntimeError("synthetic registration failure")):
            response = _retry()
            assert response.status_code == 200, response.text
            assert _wait(response.json()["job_id"]).status == "failed"
        assert _marker() == {"from": SOURCE, "status": "failed",
                             "error": "RuntimeError: synthetic registration failure", "retryable": True}
        with patch.object(voice_packs, "import_pack", return_value={"copied": True}):
            response = _retry()
            assert response.status_code == 200, response.text
            assert _wait(response.json()["job_id"]).status == "done"
        assert json.loads(path.read_text())[1] == IDENTITY


def test_missing_source_retains_marker_and_releases_the_failed_reservation():
    with _pending(donor=False) as path:
        before = path.read_bytes()
        with patch.object(voice_packs, "import_pack") as copying:
            response = _retry()
            assert response.status_code == 409, response.text
            assert "no clips left" in response.json()["detail"]
            copying.assert_not_called()
        assert path.read_bytes() == before
        assert jobs.running() == []
        assert _marker()["retryable"] is True


def test_retry_reads_current_marker_after_reservation_instead_of_recreating_a_completed_transfer():
    with _pending() as path:
        start_job = server._start_job

        def completed_before_reservation(*args, **kwargs):
            # Another request finished after this request arrived, before it
            # could reserve the book. A pre-reservation read would be stale.
            server._set_voice_transfer(config.book_name(), TARGET, None)
            return start_job(*args, **kwargs)

        with patch.object(server, "_start_job", side_effect=completed_before_reservation), \
                patch.object(voice_packs, "import_pack") as copying:
            assert _retry().status_code == 404
            copying.assert_not_called()
        assert json.loads(path.read_text())[1] == IDENTITY
        assert jobs.running() == []


def test_pending_marker_write_happens_under_the_book_reservation_and_cast_lock():
    with _pending(status="failed") as path:
        write = server.fileio.atomic_write_text
        observations = []

        def checked_write(target, content, *args, **kwargs):
            if target == path and '"pending"' in content:
                assert server.fileio.path_lock(path).locked()
                active = jobs.active_for_book(config.book_name())
                assert len(active) == 1 and active[0].kind == "voice_import"
                observations.append(active[0].id)
            return write(target, content, *args, **kwargs)

        with patch.object(server.fileio, "atomic_write_text", side_effect=checked_write), \
                patch.object(voice_packs, "import_pack", return_value={"copied": True}):
            response = _retry()
            assert response.status_code == 200, response.text
            assert _wait(response.json()["job_id"]).status == "done"
        assert observations == [response.json()["job_id"]]


def test_inspector_offers_idle_pending_retry_and_refreshes_on_job_completion():
    # Evaluate the complete page module with UI dependencies stubbed. This
    # renders the actual inspector templates, rather than duplicating their rule.
    script = r'''
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const events = {};
// The real markup helpers (html``, esc, raw, joinHtml): the inspector is built with them.
const core = vm.createContext({EventTarget, CustomEvent});
vm.runInContext(fs.readFileSync(process.argv[2], "utf8").replace(/^export /gm, ""), core);
const context = vm.createContext({
  app: {backend: "qwen"}, document: {addEventListener() {}},
  esc: core.esc, html: vm.runInContext("html", core), raw: vm.runInContext("raw", core),
  joinHtml: core.joinHtml, I: vm.runInContext("I", core),
  avatar: () => "", on: (name, fn) => {events[name] = fn;},
});
const page = fs.readFileSync(process.argv[1], "utf8").replace(/^import .*;\s*$/gm, "").replace(/^export /gm, "");
vm.runInContext(page, context);
const render = marker => {
  context.marker = marker;
  return String(vm.runInContext('cast.characters = [{name: "Kept", voice_transfer: marker}]; inspector(0)', context));
};
let html = render({from: "Source", status: "pending", retryable: true});
assert(html.includes('id="insp-transfer-retry"'));
assert(html.includes("No job is running"));
assert(!html.includes("are being copied"));
html = render({from: "Source", status: "pending", retryable: false});
assert(!html.includes('id="insp-transfer-retry"'));
assert(html.includes("while a job is running"));
html = render({from: "<Source>", status: "failed", error: "<error>", retryable: true});
assert(html.includes('id="insp-transfer-retry"'));
assert(html.includes("&lt;Source&gt;") && html.includes("&lt;error&gt;"));
assert(!render({from: "Source", status: "failed", retryable: false}).includes('id="insp-transfer-retry"'));
assert(!render(null).includes('id="insp-transfer-retry"'));
vm.runInContext('root = {isConnected: true}; let refreshed = 0; BUILT.cast.refresh = async () => {refreshed++;}; draw = () => {};', context);
(async () => {
  render({from: "Source", status: "pending", retryable: false});
  await events["job-done"]({kind: "voice_import"});
  await events["job-done"]({kind: "narration"});
  assert.equal(vm.runInContext("refreshed", context), 2);
  render(null);
  await events["job-done"]({kind: "voice_import"});
  assert.equal(vm.runInContext("refreshed", context), 2);
  console.log("Inspector recovery checks passed");
})().catch(error => {console.error(error); process.exitCode = 1;});
'''
    result = subprocess.run(["node", "-e", script, str(ROOT / "web/static/v2/js/pages/text.js"),
                             str(ROOT / "web/static/v2/js/core.js")],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "Inspector recovery checks passed" in result.stdout


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except Exception as error:
                failures += 1
                print(f"  FAIL {name}: {type(error).__name__}: {error}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

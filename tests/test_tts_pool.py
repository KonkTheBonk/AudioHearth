"""Narration across several TTS servers (issue #9): the 4070's qwen3-tts plus
the same server on the R9700.

What has to hold, and what breaks silently if it does not:

  * Every batch is rendered exactly once, by whichever server is free, and
    lands under the same name either way -- both servers write into one
    directory, and a clip is renamed in place by the thread that received it.
  * A server that goes away hands its batch to the others; a fault that is
    wrong for every server (an unregistered voice) still stops the run.
  * Manifest writes (on_batch_done) never run concurrently.
  * An extra server bound to another project is not used: it would write its
    clips into the old project's audio folder.
  * The 4070's VRAM reading is never applied to another card's server.
  * #62: the pooled "Generate all" waits for the LLM, and one chapter's
    assembly error does not abort the rest.

No server is touched: tts, endpoints and the GPU probes are stubbed.
"""
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
# Hermetic: never the user's loaded project. Its settings -- the audio
# backend above all -- would otherwise decide which tree this file reads
# and writes: with Zenith switched to Breeze it wrote 90 test clips into
# the real ai-tts/breeze-voices (2026-10-02).
import os as _os, tempfile as _tempfile  # noqa: E401,E402
_os.environ["AUDIOBOOK_PROJECT"] = str(Path(_tempfile.mkdtemp()) / "no-project")

import narration  # noqa: E402
import tts  # noqa: E402

PRIMARY, EXTRA = "http://127.0.0.1:8090", "http://127.0.0.1:8094"


def _units(n, voices=("A", "B", "C")):
    return [{"index": i, "text": f"Line {i}.", "voice_name": voices[i % len(voices)],
             "seed": 1, "temperature": 0.7} for i in range(n)]


class _FakeServers:
    """tts.synthesize stand-in: writes each clip where the real server would,
    under /output, and records which server rendered which batch."""

    def __init__(self, root, dead=(), fail_with=None, delay=0.01):
        self.root, self.dead, self.fail_with, self.delay = root, set(dead), fail_with, delay
        self.calls = []
        self.lock = threading.Lock()

    def synthesize(self, text, voice, output_path=None, base_url=None, **params):
        url = base_url or PRIMARY
        if url in self.dead:
            raise tts.TTSError(f"Cannot reach the TTS server at {url} -- is the ai-tts container up? (refused)")
        if self.fail_with:
            raise tts.TTSError(self.fail_with)
        time.sleep(self.delay)   # long enough that both threads get a turn
        with self.lock:
            self.calls.append((url, output_path, tuple(text)))
        base = self.root / output_path
        base.parent.mkdir(parents=True, exist_ok=True)
        for i in range(len(text)):
            name = f"{base.name}.wav" if len(text) == 1 else f"{base.name}_{i:04d}.wav"
            (base.parent / name).write_bytes(text[i].encode())
        return {"clips": [{"duration": 1.0} for _ in text]}


def _run(servers, units, backends, **kwargs):
    saved = (narration._OUTPUT_MOUNT_ROOT, tts.synthesize, narration._qwen_tts_vram_mib, tts.unload)
    narration._OUTPUT_MOUNT_ROOT = servers.root
    tts.synthesize = servers.synthesize
    narration._qwen_tts_vram_mib = lambda: None
    tts.unload = lambda base_url=None: True
    try:
        # batch_size=2 so a handful of units makes several batches to share
        return narration._generate_units_batched(units, "narration/Book/1/raw", batch_size=2,
                                                 backends=backends, **kwargs)
    finally:
        narration._OUTPUT_MOUNT_ROOT, tts.synthesize, narration._qwen_tts_vram_mib, tts.unload = saved


def _with_tmp(check):
    tmp = Path(tempfile.mkdtemp())
    try:
        check(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_two_servers_split_the_batches_and_render_each_once():
    def check(tmp):
        servers = _FakeServers(tmp)
        units = _units(24)
        inside, overlap = [0], []

        def on_batch_done(entries):
            inside[0] += 1
            if inside[0] > 1:
                overlap.append(entries)
            time.sleep(0.002)
            inside[0] -= 1

        results = _run(servers, units, [PRIMARY, EXTRA], on_batch_done=on_batch_done)
        assert [r["index"] for r in results] == list(range(24)), "results must come back in unit order"
        assert all(r["status"] == "done" for r in results), results
        used = {url for url, _, _ in servers.calls}
        assert used == {PRIMARY, EXTRA}, f"both servers should take batches, used {used}"
        names = [path for _, path, _ in servers.calls]
        assert len(names) == len(set(names)), "a batch was rendered twice"
        rendered = sorted(t for _, _, texts in servers.calls for t in texts)
        assert rendered == sorted(u["text"] for u in units), "every line exactly once"
        raw = tmp / "narration/Book/1/raw"
        for u in units:
            assert (raw / f"{u['index']:04d}.wav").read_bytes() == u["text"].encode(), \
                f"clip {u['index']} holds the wrong line"
        assert not overlap, "on_batch_done ran concurrently -- manifest writes would interleave"
    _with_tmp(check)


def test_each_server_cuts_batches_at_its_own_size():
    """The TTS Setup's lines per batch: the R9700 can take far bigger batches
    than the 4070, and each server must get batches of its own size."""
    def check(tmp):
        servers = _FakeServers(tmp)
        units = _units(60, voices=("A",))
        results = _run(servers, units, [PRIMARY, EXTRA], limits={PRIMARY: (3, 600), EXTRA: (10, 2000)})
        assert all(r["status"] == "done" for r in results)
        sizes = {url: {len(texts) for u, _, texts in servers.calls if u == url} for url in (PRIMARY, EXTRA)}
        assert max(sizes[PRIMARY]) <= 3, f"4070 got batches of {sizes[PRIMARY]}"
        assert max(sizes[EXTRA]) == 10, f"R9700 got batches of {sizes[EXTRA]}"
        assert sorted(t for _, _, texts in servers.calls for t in texts) == sorted(u["text"] for u in units)
    _with_tmp(check)


def test_one_server_batches_exactly_as_before():
    """No limits and one server: the same batches _plan_batches has always made."""
    def check(tmp):
        servers = _FakeServers(tmp, delay=0)
        units = _units(30, voices=("A", "B"))
        for u in units:
            u["text"] = "x" * (40 + 7 * u["index"])
        _run(servers, units, None)
        got = sorted(tuple(sorted(texts)) for _, _, texts in servers.calls)
        expected = []
        for voice in ("A", "B"):
            group = [u for u in units if u["voice_name"] == voice]
            expected += [tuple(sorted(u["text"] for u in b)) for b in narration._plan_batches(group, 2, narration.BATCH_CHAR_BUDGET)]
        assert got == sorted(expected), "single-server batching changed"
    _with_tmp(check)


def test_one_server_runs_in_the_callers_thread():
    def check(tmp):
        servers = _FakeServers(tmp, delay=0)
        threads = set()
        original = servers.synthesize

        def recording(*a, **k):
            threads.add(threading.current_thread())
            return original(*a, **k)
        servers.synthesize = recording
        results = _run(servers, _units(6), None)
        assert all(r["status"] == "done" for r in results)
        assert threads == {threading.current_thread()}, "one server must behave exactly as before"
        assert {url for url, _, _ in servers.calls} == {PRIMARY}
    _with_tmp(check)


def test_a_dead_server_hands_its_batch_to_the_other():
    def check(tmp):
        servers = _FakeServers(tmp, dead={EXTRA})
        messages = []
        results = _run(servers, _units(10), [PRIMARY, EXTRA],
                       progress_callback=lambda e: messages.append(e.get("message", "")))
        assert all(r["status"] == "done" for r in results), results
        assert {url for url, _, _ in servers.calls} == {PRIMARY}
        assert any("stopped answering" in m for m in messages), messages
    _with_tmp(check)


def test_the_last_server_going_away_still_fails_the_run():
    def check(tmp):
        servers = _FakeServers(tmp, dead={PRIMARY, EXTRA})
        try:
            _run(servers, _units(4), [PRIMARY, EXTRA])
        except tts.TTSError as e:
            assert "Cannot reach" in str(e)
            return
        raise AssertionError("with no server left the run must fail, not report success")
    _with_tmp(check)


def test_an_unregistered_voice_stops_the_run_on_any_server():
    def check(tmp):
        servers = _FakeServers(tmp, fail_with="/v1/voice_clone failed (404): voice 'A' not registered")
        try:
            _run(servers, _units(6), [PRIMARY, EXTRA])
        except tts.TTSError as e:
            assert "not registered" in str(e)
            return
        raise AssertionError("a fault common to every server must not be retried on the next one")
    _with_tmp(check)


def test_cancel_stops_both_servers():
    def check(tmp):
        servers = _FakeServers(tmp)
        cancel = threading.Event()
        done = []

        def on_batch_done(entries):
            done.extend(entries)
            cancel.set()
        results = _run(servers, _units(20), [PRIMARY, EXTRA], cancel_event=cancel, on_batch_done=on_batch_done)
        assert len(servers.calls) < 10, f"{len(servers.calls)} of 10 batches ran after cancel"
        assert {r["index"] for r in results} == {e["index"] for e in done}, \
            "a cancelled run returns what was rendered, nothing more"
    _with_tmp(check)


def _with_endpoints(urls, voices, check, missing_model=()):
    """Stub the pieces tts_pool asks: the endpoint list and each server."""
    saved = (narration.endpoints.enabled_base_urls, tts.list_voices, tts.unload, tts.require_model)
    unloaded = []

    def list_voices(base_url=None):
        n = voices[base_url]
        if n is None:
            raise tts.TTSError(f"Cannot reach the TTS server at {base_url}")
        return [{"name": f"v{i}"} for i in range(n)]

    def require_model(model_type, base_url=None):
        if base_url in missing_model:
            raise tts.TTSError("No base model is downloaded on the TTS server.")

    narration.endpoints.enabled_base_urls = lambda service: list(urls)
    tts.list_voices = list_voices
    tts.unload = lambda base_url=None: unloaded.append(base_url) or True
    tts.require_model = require_model
    try:
        check(unloaded)
    finally:
        narration.endpoints.enabled_base_urls, tts.list_voices, tts.unload, tts.require_model = saved


def test_pool_uses_every_healthy_server_and_unloads_each():
    def check(unloaded):
        assert narration.tts_pool() == [PRIMARY, EXTRA]
        assert unloaded == [PRIMARY, EXTRA], "each server's model must be released before narrating"
    _with_endpoints([PRIMARY, EXTRA], {PRIMARY: 40, EXTRA: 40}, check)


def test_pool_skips_a_server_bound_to_another_project():
    def check(unloaded):
        messages = []
        pool = narration.tts_pool(lambda e: messages.append(e["message"]))
        assert pool == [PRIMARY], "a server serving another project's voices would write into its audio"
        assert any("different project" in m for m in messages), messages
    _with_endpoints([PRIMARY, EXTRA], {PRIMARY: 40, EXTRA: 12}, check)


def test_pool_skips_a_down_or_modelless_extra():
    def check(unloaded):
        assert narration.tts_pool() == [PRIMARY], "an extra card can only add speed, never stop a run"
    _with_endpoints([PRIMARY, EXTRA], {PRIMARY: 40, EXTRA: None}, check)                   # down
    _with_endpoints([PRIMARY, EXTRA], {PRIMARY: 40, EXTRA: 40}, check, missing_model=(EXTRA,))


def test_a_down_primary_still_fails_loudly():
    def unload(base_url=None):
        raise tts.TTSError(f"Cannot reach the TTS server at {base_url}")

    def check(unloaded):
        tts.unload = unload          # _with_endpoints restores the original afterwards
        try:
            narration.tts_pool()
        except tts.TTSError:
            return
        raise AssertionError("the primary registers voices -- without it narration must not start")
    _with_endpoints([PRIMARY, EXTRA], {PRIMARY: 40, EXTRA: 40}, check)


def test_the_4070_vram_reading_is_not_applied_to_other_servers():
    saved = narration.endpoints.base_url
    narration.endpoints.base_url = lambda service: PRIMARY
    try:
        assert narration._vram_is_measured(None)
        assert narration._vram_is_measured(PRIMARY)
        assert not narration._vram_is_measured(EXTRA), \
            "the R9700's server would be unloaded for the 4070's memory pressure"
    finally:
        narration.endpoints.base_url = saved


def test_unload_budget_is_per_server():
    narration._reset_unload_budget()
    assert narration._claim_unload_budget(PRIMARY)
    assert not narration._claim_unload_budget(PRIMARY)
    assert narration._claim_unload_budget(EXTRA), "one server's runaway must not spend the other's unload"
    narration._reset_unload_budget()
    assert narration._claim_unload_budget(PRIMARY)
    narration._reset_unload_budget()


def test_rocm_out_of_memory_is_recognised():
    assert narration._is_oom_error("/v1/voice_clone failed (507): Out of GPU memory: HIP out of memory.")
    assert narration._is_oom_error("HIP out of memory. Tried to allocate 2.00 GiB")


RESTARTING = ("/v1/voice_clone failed (507): Out of GPU memory: CUDA out of memory. "
              "-- the TTS server is restarting to release it")


class _OomOnce(_FakeServers):
    """The first call on `url` fails with the server's restart-announcing 507."""

    def __init__(self, root, url):
        super().__init__(root)
        self.oom_url, self.fired = url, False

    def synthesize(self, text, voice, output_path=None, base_url=None, **params):
        if (base_url or PRIMARY) == self.oom_url and not self.fired:
            self.fired = True
            raise tts.TTSError(RESTARTING)
        return super().synthesize(text, voice, output_path=output_path, base_url=base_url, **params)


def _with_restart(comes_back, check):
    saved = tts.wait_for_restart
    waited = []
    tts.wait_for_restart = lambda base_url=None, timeout=180.0: waited.append(base_url) or comes_back
    try:
        check(waited)
    finally:
        tts.wait_for_restart = saved


def test_an_oom_restart_is_waited_out_and_the_batch_retried():
    """The server exits after an OOM so a clean process replaces it (it used to
    keep ~13 GB no unload freed). Narration waits for the new process, then
    splits the batch as for any OOM -- and does not unload a fresh process."""
    def batch(tmp):
        servers = _OomOnce(tmp, PRIMARY)

        def run(waited):
            results = _run(servers, _units(6), [PRIMARY])
            assert all(r["status"] == "done" for r in results), results
            assert waited == [PRIMARY], waited
        _with_restart(True, run)

    def single_line(tmp):
        servers, unloads = _OomOnce(tmp, PRIMARY), []
        saved = (narration._OUTPUT_MOUNT_ROOT, tts.synthesize, narration._qwen_tts_vram_mib, tts.unload)
        narration._OUTPUT_MOUNT_ROOT, tts.synthesize = tmp, servers.synthesize
        narration._qwen_tts_vram_mib = lambda: None
        tts.unload = lambda base_url=None: unloads.append(base_url) or True
        try:
            def run(waited):
                local = tmp / "narration/raw"
                local.mkdir(parents=True)
                entries = narration._synthesize_batch_with_backoff(
                    _units(1), "A", 1, 0.7, local, "narration/raw/_batch_0000", base_url=PRIMARY)
                assert [e["status"] for e in entries] == ["done"], entries
                assert waited == [PRIMARY], waited
            _with_restart(True, run)
        finally:
            narration._OUTPUT_MOUNT_ROOT, tts.synthesize, narration._qwen_tts_vram_mib, tts.unload = saved
        assert unloads == [], f"unloaded a process that had just started: {unloads}"

    _with_tmp(batch)
    _with_tmp(single_line)


def test_a_server_that_does_not_come_back_hands_its_batch_on():
    def check(tmp):
        servers = _OomOnce(tmp, EXTRA)
        messages = []

        def run(waited):
            results = _run(servers, _units(10), [PRIMARY, EXTRA],
                           progress_callback=lambda e: messages.append(e.get("message", "")))
            assert all(r["status"] == "done" for r in results), results
            assert waited == [EXTRA], waited
        _with_restart(False, run)
        assert any("restarting" in m for m in messages), messages
        assert any("stopped answering" in m for m in messages), "the extra must leave the pool"
    _with_tmp(check)


def test_wait_for_restart_tells_the_new_process_from_the_old():
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    def waits(answers, timeout=10):
        """answers: `started` values /health returns in turn; None = down."""
        replies = iter(answers)

        def get(path, base_url=None):
            started = next(replies, answers[-1])
            if started is None:
                raise tts.TTSError("Cannot reach the TTS server")
            return {"status": "ok", "started": started}
        saved = tts._get, tts.time
        tts._get, tts.time = get, Clock()
        try:
            return tts.wait_for_restart(PRIMARY, timeout=timeout)
        finally:
            tts._get, tts.time = saved

    assert waits([1.0, 1.0, 2.0]), "the old process answering first must not end the wait early"
    assert waits([None, None, 2.0]), "anything answering after the server was down is the new one"
    assert waits([1.0, None, 1.5])
    assert not waits([1.0]), "the old process still answering is not a restart"
    assert not waits([None]), "a server that stays down is reported, not waited on forever"
    assert tts.is_restarting(RESTARTING) and narration._is_oom_error(RESTARTING)
    assert not tts.is_restarting("/v1/voice_clone failed (507): Out of GPU memory: CUDA out of memory.")


def test_pooled_run_waits_for_the_llm_and_survives_one_bad_chapter():
    """#62: the pooled path skipped the LLM wait, and one chapter's assembly
    error failed the job with every later chapter left unassembled."""
    names = ("_registered_voices", "read_accepted", "_prepare_chapter_work", "_chapter_wav_path",
             "_pooled_batch_narration", "_assemble_chapter")
    saved = {n: getattr(narration, n) for n in names}
    saved_wait, saved_seed, saved_pool = (narration.resource_monitor.wait_until_llm_unloaded,
                                          narration.seed_vc.unload, narration.tts_pool)
    waited, assembled = [], []

    def assemble(vault_path, book_name, work, progress_callback=None):
        if work["label"] == "2":
            raise ValueError("Every clip was silent")
        assembled.append(work["label"])
        return {"status": "done", "done_chunks": 1, "total_chunks": 1}

    narration._registered_voices = lambda: set()
    narration.read_accepted = lambda vault_path, book_name: set()
    narration._prepare_chapter_work = lambda vp, bn, label, *a: {"label": label, "todo_units": [{"index": 0}]}
    narration._chapter_wav_path = lambda vp, bn, label: Path("/nonexistent")
    narration._pooled_batch_narration = lambda *a, **k: None
    narration._assemble_chapter = assemble
    narration.resource_monitor.wait_until_llm_unloaded = lambda **k: waited.append(True)
    narration.seed_vc.unload = lambda *a, **k: True
    narration.tts_pool = lambda progress_callback=None: [PRIMARY]
    try:
        result = narration._try_pooled_run(Path("/v"), "Book", ["1", "2", "3", "4"], [])
    finally:
        for n, fn in saved.items():
            setattr(narration, n, fn)
        narration.resource_monitor.wait_until_llm_unloaded = saved_wait
        narration.seed_vc.unload = saved_seed
        narration.tts_pool = saved_pool
    assert waited, "the pooled path must wait for the LLM to release the card"
    assert result["failed_chapters"] == ["2"], result
    assert assembled == ["1", "3", "4"], "chapters after the broken one must still be assembled"
    assert result["done"] == ["1", "3", "4"], result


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

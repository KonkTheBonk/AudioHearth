"""Synthetic failure, skip, timeout and inherited-worker acceptance for H7."""
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import textwrap
from unittest.mock import patch
from contextlib import redirect_stdout

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hardening_runner", ROOT / "scripts" / "run_hardening_tests.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def _aggregate(body, *, imports="sys", timeout=10, inherited=None, baseline=("test_fixture.py",)):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "tests").mkdir()
        (root / "tests" / "test_fixture.py").write_text(textwrap.dedent(body))
        with redirect_stdout(io.StringIO()), patch.object(runner, "ROOT", root), patch.object(runner, "BASELINE", baseline), \
                patch.object(runner, "IMPORTS", imports), patch.dict(os.environ, inherited or {}):
            status = runner.main(["--suite", "python", "--timeout", str(timeout), "--report-dir", str(root / "report")])
        summary = json.loads((root / "report" / "summary.json").read_text())
        return status, summary


def test_failure_reaches_aggregate_exit_and_summary():
    status, report = _aggregate('raise SystemExit(7)')
    assert status == 1
    assert report["results"][-1]["exit_code"] == 7
    assert report["results"][-1]["status"] == "failed"
    assert report["passed"] == 1 and report["not_passed"] == 1


def test_failing_aggregate_exits_nonzero_in_a_real_process():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "tests").mkdir()
        (root / "tests" / "test_fixture.py").write_text("raise SystemExit(13)")
        source = f'''
            import importlib.util, pathlib, sys
            spec = importlib.util.spec_from_file_location("gate", {str(ROOT / "scripts" / "run_hardening_tests.py")!r})
            gate = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(gate)
            gate.ROOT = pathlib.Path({str(root)!r})
            gate.BASELINE = ("test_fixture.py",)
            gate.IMPORTS = "sys"
            sys.exit(gate.main(["--suite", "python", "--report-dir", {str(root / "report")!r}]))
        '''
        result = subprocess.run([sys.executable, "-c", textwrap.dedent(source)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
        report = json.loads((root / "report" / "summary.json").read_text())
        assert report["results"][-1]["exit_code"] == 13


def test_missing_required_script_cannot_pass():
    status, report = _aggregate("pass", baseline=("test_missing.py",))
    assert status == 1 and report["results"][-1]["status"] == "unavailable"


def test_success_is_not_confused_by_failure_word_in_diagnostic():
    status, report = _aggregate('print("expected failure handled successfully")')
    assert status == 0 and report["not_passed"] == 0


def test_skip_is_visible_and_cannot_pass_required_gate():
    status, report = _aggregate('print("  SKIP fixture: unavailable")')
    assert status == 1 and report["results"][-1]["status"] == "skipped"
    assert not runner.skipped("# skipped 0\n")
    assert runner.skipped("ok 4 - case # SKIP missing prerequisite\n")
    assert runner.skipped("# todo 1\n")
    assert runner.skipped("ℹ skipped 1\n")
    assert not runner.skipped("ℹ skipped 0\n")
    assert not runner.skipped("# todo 0\n"), "node prints this on every run"
    assert runner.skipped("not ok 2 - case # TODO later\n")
    assert not runner.skipped("  Skipping 3 chapters marked finished\n"), "ordinary log text"


def _node_check(source, root):
    """A real `node --test` run through run_check, in the runner's own isolation."""
    test = root / "fixture.test.js"
    test.write_text(source)
    (root / "env").mkdir()
    env = runner.isolated_env(root / "env", sys.executable)
    with redirect_stdout(io.StringIO()):
        return runner.run_check("desktop-like", ["node", "--test", str(test)], root, env, 30, root)


def test_a_passing_node_suite_passes_and_real_node_skips_are_seen():
    """The gate's desktop step is node --test output, whose summary always
    carries "# todo 0" / "# skipped 0". A green suite must read as passed --
    it read as skipped, so the gate could never go green."""
    cases = {"": "passed",
             'test("later", { skip: "no fixture" }, () => {});\n': "skipped",
             'test("later", { todo: true }, () => {});\n': "skipped"}
    for extra, expected in cases.items():
        with tempfile.TemporaryDirectory() as directory:
            source = 'const test = require("node:test");\ntest("passes", () => {});\n' + extra
            result = _node_check(source, Path(directory))
            assert result["status"] == expected, (extra, result, Path(result["log"]).read_text())


def test_missing_dependency_blocks_checks_and_fails():
    status, report = _aggregate('raise AssertionError("must never run")', imports="h7_nonexistent_dependency")
    assert status == 1
    assert report["results"][-1]["status"] == "unavailable"
    assert report["results"][0]["exit_code"] != 0


def test_timeout_kills_a_child_that_inherits_the_output_pipe():
    status, report = _aggregate('''
        import subprocess, sys
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    ''', timeout=1)
    assert status == 1 and report["results"][-1]["status"] == "timeout"
    assert report["results"][-1]["seconds"] < 5


def test_inherited_worker_configuration_never_contacts_sentinel():
    # This sentinel is synthetic, not a worker. A regression would reach it.
    with tempfile.TemporaryDirectory() as directory, socket.socket() as sentinel:
        sentinel.bind(("127.0.0.1", 0))
        sentinel.listen()
        sentinel.settimeout(0.1)
        address = f"http://127.0.0.1:{sentinel.getsockname()[1]}"
        root = Path(directory)
        (root / "workers.json").write_text(json.dumps([{"address": address, "token": "synthetic"}]))
        endpoints = root / "endpoints.json"
        endpoints.write_text(json.dumps({"tts": {"base_url": address}}))
        inherited = {"AUDIOBOOK_STATE_DIR": str(root), "AUDIOBOOK_ENDPOINTS": str(endpoints),
                     "AUDIOBOOK_TTS_URL": address, "AUDIOBOOK_LLM_URL": address,
                     "AUDIOBOOK_PROJECT": str(root), "HTTP_PROXY": address, "OPENAI_API_KEY": "synthetic",
                     "NODE_OPTIONS": "--require=/synthetic/not-a-real-module.cjs"}
        status, report = _aggregate(f'''
            import json, os, sys
            from pathlib import Path
            sys.path.insert(0, {str(ROOT / "lib")!r})
            import workers, endpoints
            assert workers.load() == [], workers.load()
            assert str(workers.FILE).startswith(os.environ["HARDENING_TEMP_ROOT"])
            assert os.environ["AUDIOBOOK_TTS_URL"] == "http://fixture.invalid:9"
            assert "HTTP_PROXY" not in os.environ and "OPENAI_API_KEY" not in os.environ
            import socket
            # Even a caught explicit call to an inherited loopback address fails
            # the aggregate through its isolation violation log.
            try:
                socket.create_connection(("127.0.0.1", {sentinel.getsockname()[1]}))
            except RuntimeError:
                pass
        ''', inherited=inherited)
        assert status == 1 and report["results"][-1]["status"] == "isolation-failed", report
        try:
            connection, _ = sentinel.accept()
        except TimeoutError:
            pass
        else:
            connection.close()
            raise AssertionError("inherited worker settings reached the sentinel")


def test_registered_fixture_listener_is_allowed_but_closed_socket_is_not():
    status, report = _aggregate("""
        import socket, sys
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        address = listener.getsockname()
        sys._hardening_fixture_listeners.add(listener)
        with socket.create_connection(address, timeout=1) as client:
            accepted, _ = listener.accept()
            accepted.close()
        listener.close()
        # Keeping a closed object registered must not authorize the old port.
        try:
            socket.create_connection(address, timeout=1)
        except RuntimeError:
            pass
        else:
            raise AssertionError("closed fixture authorized a connection")
    """)
    result = report["results"][-1]
    assert status == 1 and result["exit_code"] == 0, report
    assert result["status"] == "isolation-failed", result


def test_discovery_requires_convention_and_retains_missing_required_files():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "tests").mkdir()
        for name, content in {"test_hardening_new.py": "", "test_voice_transfer_recovery.py": "",
                              "test_identity_boundary.py": runner.MARKER,
                              "test_live_gpu.py": "# never selected"}.items():
            (root / "tests" / name).write_text(content)
        names = {p.name for p in runner.discover(root)}
        assert set(runner.BASELINE).issubset(names)
        assert {"test_hardening_new.py", "test_voice_transfer_recovery.py", "test_identity_boundary.py"} <= names
        assert "test_live_gpu.py" not in names


def test_node_blocks_network_and_real_engine_but_reports_caught_errors():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env = runner.isolated_env(root, sys.executable)
        # No packet can be sent to TEST-NET-1; net.connect is stopped synchronously.
        source = 'try { require("node:net").connect({host:"192.0.2.1",port:9}); } catch {}'
        with redirect_stdout(io.StringIO()):
            result = runner.run_check("node-network", ["node", "-e", source], ROOT, env, 10, root)
        assert result["status"] == "isolation-failed", result
        source = 'try { require("node:child_process").spawnSync("/usr/bin/podman", ["ps"]); } catch {}'
        with redirect_stdout(io.StringIO()):
            result = runner.run_check("node-engine", ["node", "-e", source], ROOT, env, 10, root)
        assert result["status"] == "isolation-failed", result
        with redirect_stdout(io.StringIO()):
            result = runner.run_check("fallback-engine", ["podman", "ps"], ROOT, env, 10, root)
        assert result["status"] == "isolation-failed" and result["exit_code"] == 97, result


def test_fixture_job_cleanup_does_not_call_model_unloaders():
    # These spies never reach transport, even if the runner's jobs guard
    # regresses. The production cleanup path would call all four.
    status, report = _aggregate(f"""
        import sys
        sys.path.insert(0, {str(ROOT / 'lib')!r})
        sys.path.insert(0, {str(ROOT / 'web')!r})
        import jobs, tts, seed_vc, breeze_tts, llm
        calls = []
        tts.unload_all = lambda: calls.append('qwen')
        seed_vc.unload_all = lambda: calls.append('seed-vc')
        breeze_tts.unload_all = lambda: calls.append('breeze')
        llm.release_dedicated = lambda: calls.append('llm')
        jobs._release_gpu_when_idle()
        assert calls == [], calls
    """)
    assert status == 0 and report["not_passed"] == 0, report


if __name__ == "__main__":
    failures = 0
    for name, function in sorted(globals().copy().items()):
        if name.startswith("test_") and callable(function):
            try:
                function()
                print(f"  PASS {name}")
            except Exception:
                import traceback
                traceback.print_exc()
                failures += 1
                print(f"  FAIL {name}")
    raise SystemExit(1 if failures else 0)

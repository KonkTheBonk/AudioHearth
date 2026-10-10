#!/usr/bin/env python3
"""Run audited, isolated CPU fixtures; never discover the whole Python suite."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "hardening_guard"
BASELINE = (
    "test_frozen_cast.py", "test_cast_reconciliation.py", "test_cast_mutations.py",
    "test_cast_proposals_api.py", "test_incremental_rewrite.py", "test_rewrite_review.py",
    "test_progress_baseline.py", "test_unit_boundaries.py", "test_chapter_start_chunking.py",
    "test_volume_append_offsets.py", "test_identity.py", "test_origin_gate.py",
)
MARKER = "# hardening-gate: isolated"
IMPORTS = "httpx, fastapi, openai, numpy, parselmouth, yaml, bs4, lxml, ebooklib, multipart"


def discover(root=None):
    root = root or ROOT
    selected = set(BASELINE)
    for file in (root / "tests").glob("test_*.py"):
        if file.name.startswith(("test_hardening_", "test_voice_transfer")) or MARKER in file.read_text():
            selected.add(file.name)
    return [root / "tests" / name for name in sorted(selected)]


def isolated_env(directory: Path, python: str, node=None):
    """Construct a fresh child environment, rather than blacklist host secrets."""
    env = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONUNBUFFERED": "1",
           "PYTHONDONTWRITEBYTECODE": "1", "HARDENING_ISOLATED": "1"}
    for name in ("tmp", "state", "projects", "project", "vault", "voices", "audio", "presets",
                 "runtime", "config", "cache", "data", "bin"):
        (directory / name).mkdir()
    env.update({"TMPDIR": str(directory / "tmp"), "TMP": str(directory / "tmp"),
                "TEMP": str(directory / "tmp"), "XDG_RUNTIME_DIR": str(directory / "runtime"),
                "XDG_CONFIG_HOME": str(directory / "config"), "XDG_CACHE_HOME": str(directory / "cache"),
                "XDG_DATA_HOME": str(directory / "data"), "HARDENING_TEMP_ROOT": str(directory),
                "HARDENING_VIOLATIONS": str(directory / "violations.log"),
                "HARDENING_FAKE_ENGINES": str(ROOT / "desktop" / "test" / "fixtures"),
                "PYTHONPATH": str(GUARD), "NODE_OPTIONS": f'--require="{GUARD / "node.cjs"}"'})
    for key, name in {"STATE_DIR": "state", "PROJECTS_ROOT": "projects", "PROJECT": "project",
                      "VAULT": "vault", "TTS_ROOT": "project", "TTS_VOICES": "voices",
                      "BREEZE_VOICES": "voices", "TTS_OUTPUT": "audio", "BREEZE_OUTPUT": "audio",
                      "LLM_PRESETS": "presets", "ALLOWED_ROOTS": "tmp"}.items():
        env["AUDIOBOOK_" + key] = str(directory / name)
    env["AUDIOBOOK_ENDPOINTS"] = str(directory / "state" / "endpoints.json")
    env["AUDIOBOOK_CONTROLLER"] = "unix://" + str(directory / "runtime" / "absent.sock")
    env["AUDIOBOOK_LLAMA_CONFIG"] = str(directory / "presets" / "empty.ini")
    for service in ("LLM", "TTS", "SEED_VC", "BREEZE"):
        env[f"AUDIOBOOK_{service}_URL"] = "http://fixture.invalid:9"
    # projects.DEFAULT_PROJECTS_ROOT uses Path.home(). Feed its saved config,
    # without changing the user's HOME or reading the user's configuration.
    web = directory / "state" / "web"
    web.mkdir()
    (web / "config.json").write_text(json.dumps({"projects_root": str(directory / "projects"),
        "vault_path": str(directory / "vault"), "current_project": str(directory / "project"),
        "output_dir": str(directory / "audio"), "book_name": None}))
    (directory / "state" / "workers.json").write_text("[]")
    for config_name in ("npm-user.conf", "npm-global.conf"):
        (directory / "config" / config_name).write_text("")
    env.update({"NPM_CONFIG_USERCONFIG": str(directory / "config" / "npm-user.conf"),
                "NPM_CONFIG_GLOBALCONFIG": str(directory / "config" / "npm-global.conf"),
                "NPM_CONFIG_CACHE": str(directory / "cache" / "npm"),
                "NPM_CONFIG_UPDATE_NOTIFIER": "false"})
    # Resolve only ordinary tools, without inheriting injected executable paths.
    env["PATH"] = os.pathsep.join([str(directory / "bin"), "/usr/local/bin", "/usr/bin", "/bin"])
    # compose.test.js invokes python3; make it the selected interpreter too.
    (directory / "bin" / "python3").symlink_to(python)
    if node:
        (directory / "bin" / "node").symlink_to(node)
    for engine in ("docker", "podman", "docker-compose", "podman-compose"):
        file = directory / "bin" / engine
        file.write_text('#!/bin/sh\nprintf "hardening isolation blocked container engine\\n" >> "$HARDENING_VIOLATIONS"\nexit 97\n')
        file.chmod(0o755)
    return env


# What counts as a skipped check. node --test always ends with "# skipped 0" and
# "# todo 0": a directive only counts on a test result line, a summary only when
# non-zero -- the first version matched "# todo 0" on every node run, so a fully
# passing desktop suite reported "skipped" and the gate could never go green.
SKIP_MARKERS = (
    re.compile(r"^\s*SKIP\b", re.M),                                    # a standalone script's own SKIP line
    re.compile(r"^\s*(?:not )?ok\b.*?#\s*(?:SKIP|TODO)\b", re.M | re.I),  # TAP directive on a result line
    re.compile(r"^# (?:skipped|todo) [1-9]\d*\b", re.M),                # node --test TAP summary
    re.compile(r"^\s*ℹ (?:skipped|todo) [1-9]\d*\b", re.M),             # node --test spec summary
    re.compile(r"^OK \(skipped=[1-9]", re.M),                           # unittest
)


def skipped(output):
    return any(marker.search(output) for marker in SKIP_MARKERS)


def run_check(name, command, cwd, env, timeout, logs):
    started = time.monotonic()
    result = {"name": name, "command": command, "status": "failed", "exit_code": None}
    violations = Path(env["HARDENING_VIOLATIONS"])
    violations.unlink(missing_ok=True)
    output = ""
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            output, _ = process.communicate(timeout=timeout)
            result["exit_code"] = process.returncode
            result["status"] = "passed" if process.returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            output, _ = process.communicate()
            result["status"] = "timeout"
        finally:
            # Kill ordinary descendants still in the aggregate's process group.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except OSError as error:
        result["status"] = "unavailable"
        output = str(error)
    if skipped(output):
        result["skips"] = True
        if result["status"] == "passed":
            result["status"] = "skipped"
    if violations.exists() and violations.stat().st_size:
        result["status"] = "isolation-failed"
        output += "\n" + violations.read_text()
    result["seconds"] = round(time.monotonic() - started, 3)
    logfile = logs / (re.sub(r"[^a-zA-Z0-9_.-]", "_", name) + ".log")
    logfile.write_text(output)
    result["log"] = str(logfile)
    print(f"{result['status'].upper():18} {name} ({result['seconds']:.2f}s)", flush=True)
    if result["status"] != "passed":
        print(output[-12000:], flush=True)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default=sys.executable, help="interpreter with Studio locked dependencies")
    parser.add_argument("--node", default="node", help="Node >=22.12 executable")
    parser.add_argument("--npm", help="npm executable; defaults to npm beside selected Node, then PATH")
    parser.add_argument("--suite", choices=("all", "python", "desktop"), default="all")
    parser.add_argument("--timeout", type=float, default=180, help="seconds per script / desktop aggregate")
    parser.add_argument("--report-dir", type=Path, help="keep JSON and full subprocess logs here")
    parser.add_argument("--list", action="store_true", help="list selected checks without running them")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    python = shutil.which(args.python)
    node = shutil.which(args.node)
    adjacent_npm = Path(node).parent / "npm" if node else None
    npm = shutil.which(args.npm) if args.npm else (str(adjacent_npm) if adjacent_npm and adjacent_npm.is_file() else shutil.which("npm"))
    files = discover() if args.suite != "desktop" else []
    if args.list:
        print("\n".join(str(p.relative_to(ROOT)) for p in files))
        if args.suite != "python":
            print("desktop: npm test (desktop/test/*.test.js fixtures)")
        return 0
    report = (args.report_dir or Path(tempfile.mkdtemp(prefix="hardening-report-"))).resolve()
    report.mkdir(parents=True, exist_ok=True)
    print(f"Fixture gate only; GPU/package/clean-machine acceptance NOT RUN. Reports: {report}", flush=True)
    results = []
    with tempfile.TemporaryDirectory(prefix="hardening-run-") as tmp:
        base = Path(tmp)

        def check(name, cmd, cwd=ROOT):
            directory = base / str(len(results))
            directory.mkdir()
            env = isolated_env(directory, python or sys.executable, node)
            result = run_check(name, cmd, cwd, env, args.timeout, report)
            results.append(result)
            return result["status"] == "passed"

        # Probe in the same isolated environment as tests. No optional dependency
        # means no green gate; report the missing prerequisite explicitly.
        ready = bool(python) and check("prerequisites", [python, "-c",
            f"import sys; assert sys.version_info >= (3, 11); assert getattr(sys, '_hardening_guard', False); import {IMPORTS}"])
        if not python:
            results.append({"name": "prerequisites", "status": "unavailable", "reason": "Python not found"})
            print("UNAVAILABLE        prerequisites: Python not found")
        if ready:
            for file in files:
                if not file.is_file():
                    results.append({"name": file.name, "status": "unavailable", "reason": "required script missing"})
                    print(f"UNAVAILABLE        {file.name}: required script missing")
                    continue
                check(file.name, [python, str(file)])
            if args.suite != "python":
                node_ready = bool(node) and check("node-prerequisite", [node, "-e",
                    'const v=process.versions.node.split(".").map(Number); if(v[0]<22 || (v[0]===22 && v[1]<12)) { console.error("Desktop fixtures require Node >=22.12.0; use --node"); process.exit(1); }'])
                if node_ready and npm:
                    check("desktop", [npm, "test"], ROOT / "desktop")
                else:
                    results.append({"name": "desktop", "status": "unavailable", "reason": "Node >=22.12 or npm unavailable"})
                    print("UNAVAILABLE        desktop: Node >=22.12 or npm unavailable")
        else:
            for name in [p.name for p in files] + (["desktop"] if args.suite != "python" else []):
                results.append({"name": name, "status": "unavailable", "reason": "prerequisites failed"})
                print(f"UNAVAILABLE        {name}: prerequisites failed")
    passed = sum(r["status"] == "passed" for r in results)
    failed = len(results) - passed
    (report / "summary.json").write_text(json.dumps({"scope": "isolated CPU fixtures",
        "acceptance_not_run": ["GPU", "packaged AppImage", "clean-machine installation"],
        "passed": passed, "not_passed": failed, "results": results}, indent=2) + "\n")
    print(f"Aggregate: {passed} passed, {failed} not passed. Summary: {report / 'summary.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

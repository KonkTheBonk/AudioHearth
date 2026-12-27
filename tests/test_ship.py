"""The one-command release (servers/tools/ship.py): what it plans to do.

    .venv/bin/python tests/test_ship.py

plan() is pure: it reads a facts dict, so every case here is a synthetic repo
state -- no git, podman, npm or registry is touched. The order is the point:
machines are offered a release the moment the channel is published, so the
channel must come after every image push and the AppImage build, and nothing
may run from a dirty or stale checkout.
"""
# hardening-gate: isolated
import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "servers" / "tools"))

import ship  # noqa: E402


def facts(**over):
    base = {"branch": "main", "dirty": "", "behind": False, "release_now": "0.4.1", "app_now": "0.3.5",
            "app_pushed": "0.3.5", "app_changed": [], "stale_images": ["studio"], "tags": ["v0.4.1"]}
    base.update(over)
    return base


def names(p):
    return [name for name, _ in p["steps"]]


def refused(f, **kw):
    try:
        ship.plan(f, **kw)
    except SystemExit as e:
        return str(e)
    raise AssertionError("plan() should have refused")


def test_a_containers_only_release_keeps_the_appimage():
    p = ship.plan(facts())
    assert (p["release"], p["app"], p["new_app"], p["images"]) == ("0.4.2", "0.3.5", False, ["studio"]), p
    assert names(p) == ["preflight", "tests", "build", "check", "push", "write", "commit", "publish", "record", "git-push", "github"], names(p)


def test_a_desktop_change_bumps_and_builds_the_appimage_before_the_channel():
    p = ship.plan(facts(app_changed=["desktop/src/main.js"]))
    assert (p["app"], p["new_app"]) == ("0.3.6", True), p
    n = names(p)
    assert n.index("version") < n.index("write") < n.index("commit") < n.index("appimage") < n.index("publish") < n.index("git-push") < n.index("github"), n
    assert n.index("push") < n.index("publish"), "images are pushed before machines are told about them"


def test_a_run_stopped_after_the_version_commit_still_builds_the_appimage():
    # The bump is committed (no desktop change since it), but 0.3.6 was never pushed.
    p = ship.plan(facts(release_now="0.4.2", app_now="0.3.6", app_pushed="0.3.5", stale_images=[]), release="0.4.2")
    assert p["resuming"] and p["new_app"] and p["app"] == "0.3.6", p
    assert "version" not in names(p) and "appimage" in names(p), names(p)


def test_explicit_versions_and_no_app():
    assert ship.plan(facts(), release="0.5.0", app="0.4.0")["app"] == "0.4.0"
    kept = ship.plan(facts(app_changed=["desktop/src/main.js"]), no_app=True)
    assert (kept["app"], kept["new_app"]) == ("0.3.5", False), kept
    assert "older" in refused(facts(), release="0.4.0")
    assert "older" in refused(facts(), app="0.3.4")
    assert "contradict" in refused(facts(), app="0.3.6", no_app=True)


def test_nothing_ships_from_a_wrong_dirty_or_stale_checkout():
    why = refused(facts(branch="claude", dirty=" M lib/llm.py", behind=True))
    assert "ship from main" in why and "Uncommitted" in why and "pull first" in why, why


def test_an_interrupted_run_resumes_with_the_same_command():
    # Review 2026-10-13: the slow Docker Hub push gets interrupted, and the
    # rerun refused the tree it had left dirty itself.
    mid_push = facts(dirty=" M servers/images.json", stale_images=["llm-cuda"])
    p = ship.plan(mid_push)
    assert (p["release"], p["images"], p["uncommitted"]) == ("0.4.2", ["llm-cuda"], True), p

    # Every image pushed, stopped before `write`: nothing is stale, still not "nothing changed".
    p = ship.plan(facts(dirty=" M servers/images.json", stale_images=[]))
    assert p["release"] == "0.4.2" and not p["images"] and "commit" in names(p), p

    # Stopped after `write`: the untagged release is the default, not the next number.
    p = ship.plan(facts(dirty=" M servers/images.json", release_now="0.4.2", stale_images=[]))
    assert p["release"] == "0.4.2" and p["resuming"] and p["uncommitted"], p

    # Committed but never tagged/pushed: the same.
    assert ship.plan(facts(release_now="0.4.2", stale_images=[]))["release"] == "0.4.2"

    # The version step ran: the rerun keeps that bump, it does not bump again.
    bumped = facts(dirty=" M desktop/package.json\n M servers/images.json", app_tree="0.3.6",
                   app_changed=["desktop/src/main.js"])
    p = ship.plan(bumped)
    assert (p["app"], p["new_app"]) == ("0.3.6", True) and "version" in names(p), p
    assert "interrupted run" in refused(bumped, no_app=True)

    # git() strips its output: the first line has lost its leading space.
    assert ship.dirty_paths("M servers/images.json\n M desktop/package.json\n?? x y.txt\nR  a -> b") == \
        ["servers/images.json", "desktop/package.json", "x y.txt", "b"]
    assert ship.plan(facts(dirty="M servers/images.json", stale_images=[]))["uncommitted"]

    # Anything else uncommitted is still refused.
    assert "Uncommitted" in refused(facts(dirty=" M servers/images.json\n M lib/llm.py"))


def test_nothing_changed_is_refused_unless_resuming_or_asked():
    assert "Nothing changed" in refused(facts(stale_images=[]))
    assert ship.plan(facts(stale_images=[]), release="0.4.1")["resuming"]
    assert ship.plan(facts(stale_images=[]), images=["studio"])["images"] == ["studio"]
    assert "Unknown image" in refused(facts(), images=["nope"])


def test_skip_tests_and_version_helpers():
    assert "tests" not in names(ship.plan(facts(), skip_tests=True))
    assert ship.next_patch("0.4.9") == "0.4.10" and ship.version_key("0.4.10") > ship.version_key("0.4.9")
    text = '{\n  "name": "audiobook-studio",\n  "version": "0.3.5",\n  "dependencies": {\n    "version": "x"\n  }\n}\n'
    assert ship.set_app_version(text, "0.3.6") == text.replace('"version": "0.3.5"', '"version": "0.3.6"')


def test_the_commit_message_follows_the_release_convention():
    saved = ship.im.remote_tag
    ship.im.remote_tag = lambda image: "docker.io/x/audiobook-studio:studio-abc1234"
    try:
        p = ship.plan(facts())
        assert ship.commit_message(p, "scene breaks are pauses") == \
            "Release 0.4.2: scene breaks are pauses (studio-abc1234, containers only, app stays 0.3.5)"
        p = ship.plan(facts(app_changed=["desktop/src/main.js"], stale_images=[]))
        assert ship.commit_message(p, "role each launch") == "Release 0.4.2: role each launch (app 0.3.6)"
    finally:
        ship.im.remote_tag = saved


def test_the_github_release_reads_like_the_earlier_ones():
    p = ship.plan(facts())
    assert ship.release_body(p, "scene breaks are pauses", None, False) == \
        "Containers-only release (app stays 0.3.5); update with Check for updates.\n\n- scene breaks are pauses\n"
    app = ship.plan(facts(app_changed=["desktop/src/main.js"]))
    body = ship.release_body(app, "one line", "- Each launch asks the role.\n- Setup checks space.\n", True)
    assert body.startswith("App 0.3.6 and containers. Update with Check for updates") and "- Setup checks space." in body, body
    assert "one line" not in body, "a notes file replaces the one-line --notes"


def test_only_releases_below_1_0_0_are_github_prereleases():
    def command(release, **kw):
        p = ship.plan(facts(), release=release, **kw)
        c = ship.github_release_command(p, "notes.md", "AudioHearth.AppImage")
        said = "--prerelease" in dict(p["steps"])["github"]
        assert said == ("--prerelease" in c), "the plan must say what the command does"
        assert c[3] == f"v{release}" and c[-1] == "AudioHearth.AppImage", c
        return c
    assert "--prerelease" in command("0.5.7") and "--prerelease" in command("0.10.0")
    assert "--prerelease" not in command("1.0.0") and "--prerelease" not in command("1.0.1")
    assert "--prerelease" in command("1.1.0", prerelease=True)
    p = ship.plan(facts(), release="1.0.0")
    assert ship.github_release_command(p, "notes.md")[-1] == "notes.md", "no AppImage, nothing attached"


def test_a_normal_release_always_carries_the_appimage():
    # A containers-only 1.0.1 becomes GitHub's "Latest": without the app attached,
    # someone new to AudioHearth finds nothing there to download.
    with tempfile.TemporaryDirectory() as directory:
        old_of, ship.appimage_of = ship.appimage_of, lambda p: Path(directory) / f"AudioHearth-{p['app']}.AppImage"
        try:
            normal, pre = ship.plan(facts(), release="1.0.1"), ship.plan(facts())
            file = ship.appimage_of(normal)
            channel = {"appimage": {"version": "0.3.5", "sha256": hashlib.sha256(b"the app").hexdigest()}}
            file.write_bytes(b"the app")
            assert ship.appimage_to_attach(normal, [file.name], channel) == (file, False)
            assert ship.appimage_to_attach(normal, [], channel) == (file, True)
            assert ship.appimage_to_attach(pre, [file.name], channel) == (None, False)
            assert ship.appimage_to_attach(pre, [], channel) == (file, True)
            for broken in ("rebuilt", "missing"):
                file.write_bytes(b"other bytes") if broken == "rebuilt" else file.unlink()
                assert ship.appimage_to_attach(pre, [], channel) == (None, False), broken
                try:
                    ship.appimage_to_attach(normal, [], channel)
                except SystemExit as e:
                    assert file.name in str(e), e
                else:
                    raise AssertionError(f"a normal release went out with the AppImage {broken}")
        finally:
            ship.appimage_of = old_of


def test_a_release_shipped_before_the_github_step_gets_its_page_by_resuming():
    # 0.4.2 itself: everything published, only the GitHub page missing.
    p = ship.plan(facts(release_now="0.4.2", app_now="0.3.6", app_pushed="0.3.6", stale_images=[]), release="0.4.2")
    assert p["resuming"] and not p["new_app"] and not p["images"], p
    assert names(p)[-1] == "github" and "appimage" not in names(p) and "build" not in names(p), names(p)


def test_the_tests_step_runs_the_whole_python_suite():
    # 0.4.3 shipped a failing test_entrypoints: the gate ran 3 Python files only.
    assert "every tests/test_*.py" in dict(ship.plan(facts())["steps"])["tests"]

    class Result:
        def __init__(self, code):
            self.returncode, self.stdout, self.stderr = code, "OK -- 0 failure(s)" if not code else "boom", ""
    seen, states = [], []
    inherited = {"PATH": "/bin", "AUDIOBOOK_STATE_DIR": "/real/state",
                 "AUDIOBOOK_PROJECT": "/real/book", "AUDIOBOOK_ENDPOINTS": "/real/endpoints.json",
                 "AUDIOBOOK_TTS_URL": "http://localhost:8090"}

    def run(argv, **kw):
        seen.append(Path(argv[1]).name)
        env = kw["env"]
        assert env["PATH"] == "/bin" and kw["timeout"] == ship.SUITE_TIMEOUT_S
        assert "AUDIOBOOK_PROJECT" not in env
        assert Path(env["AUDIOBOOK_ENDPOINTS"]).read_text() == "{}\n"
        assert env["AUDIOBOOK_STATE_DIR"] not in states and env["AUDIOBOOK_STATE_DIR"] != "/real/state"
        states.append(env["AUDIOBOOK_STATE_DIR"])
        for service in ("LLM", "TTS", "SEED_VC", "BREEZE"):
            assert env[f"AUDIOBOOK_{service}_URL"] == "http://fixture.invalid:9"
        if len(seen) == 1:
            # Exercise production idle cleanup in a fresh interpreter with
            # exactly this child's environment. Stub HTTP before any cleanup;
            # even a regression can never contact a service in this test.
            source = f"""
import sys, socket
sys.path.insert(0, {str(ROOT / 'lib')!r})
sys.path.insert(0, {str(ROOT / 'web')!r})
import httpx, jobs
seen = []
def blocked(url, *args, **kwargs):
    seen.append(url)
    raise httpx.ConnectError('synthetic offline')
httpx.get = httpx.post = blocked
def no_socket(*args, **kwargs):
    raise AssertionError('cleanup bypassed fake HTTP')
socket.socket.connect = no_socket
jobs._release_gpu_when_idle()
assert len(seen) >= 4, seen
assert all(url.startswith('http://fixture.invalid:9/') for url in seen), seen
"""
            child = ship.subprocess.run([sys.executable, "-c", source], cwd=ROOT, env=env,
                                        capture_output=True, text=True, timeout=20)
            assert child.returncode == 0, child.stdout + child.stderr
        if argv[1].endswith("test_ship.py"):
            raise ship.subprocess.TimeoutExpired(argv, 1)
        return Result(1 if argv[1].endswith("test_entrypoints.py") else 0)

    printed = []
    failed = ship.full_suite("python", inherited, run=run, echo=lambda *a, **k: printed.append(a[0]))
    assert len(seen) == len(list((ROOT / "tests").glob("test_*.py"))) and "test_frozen_cast.py" in seen, seen
    assert failed == ["test_entrypoints.py", "test_ship.py"], failed
    assert "  FAIL test_entrypoints.py" in printed and "boom" in printed, printed
    assert inherited["AUDIOBOOK_TTS_URL"] == "http://localhost:8090", "caller environment was mutated"
    assert all(not Path(state).parent.exists() for state in states), "test state leaked"

    # The running-job check, without a socket (the hardening gate blocks them).
    def refused(url, timeout):
        raise OSError("connection refused")

    class Answer:
        def __init__(self, body):
            self.body = json.dumps(body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return self.body

    assert ship.studio_jobs(urlopen=refused) == [], "nothing answering is not a running job"
    busy = {"app": "audiobook-studio", "jobs": ["narration_batch"], "busy": None}
    assert ship.studio_jobs(urlopen=lambda url, timeout: Answer(busy)) == ["narration_batch"]
    other = {"app": "something-else", "jobs": ["x"]}
    assert ship.studio_jobs(urlopen=lambda url, timeout: Answer(other)) == []


def test_release_keeps_both_test_steps_and_stops_before_build_on_failure():
    from unittest.mock import patch
    p = {"steps": [("tests", "fixtures and full suite"), ("build", "must not build")],
         "images": [], "release": "fixture", "app": "fixture"}
    order = []
    def gate(argv, **kwargs):
        order.append("gate")
        assert argv[1:] == ["scripts/run_hardening_tests.py", "--python", argv[0]]
    def suite(*args):
        order.append("full-suite")
        return ["fixture.py"]
    with patch.object(ship, "studio_jobs", return_value=[]), \
         patch.object(ship, "sh", side_effect=gate), \
         patch.object(ship, "full_suite", side_effect=suite), patch.object(ship.im, "build") as build:
        try:
            ship.execute(p, "fixture")
        except SystemExit as error:
            assert "fixture.py" in str(error)
        else:
            raise AssertionError("failed full suite was ignored")
        build.assert_not_called()
    assert order == ["gate", "full-suite"], order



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

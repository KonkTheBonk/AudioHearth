#!/usr/bin/env python3
"""Ship a release in one command: test, build and push the container images
that changed, build the AppImage when the desktop app changed, publish the
channel installed machines check, then commit, tag, push and make the GitHub
release (a pre-release below 1.0.0, a normal one from there on; its notes from
servers/releases/<release>.md when that file exists). A new AppImage is attached;
a normal release always carries the current one, because GitHub's "Latest" is
where new users look for the download.

    python servers/tools/ship.py --notes "what changed"            the next patch release
    python servers/tools/ship.py 0.5.0 --notes "what changed"      a release number of your own
    python servers/tools/ship.py --notes "..." --dry-run           the plan and every step, nothing run

Options:
    --app X        the AppImage's version (default: the next patch when desktop/
                   changed since the last AppImage, else the AppImage stays)
    --no-app       keep the current AppImage even though desktop/ changed
    --images ID..  images to rebuild (default: every one whose build inputs
                   changed since the tag images.json records; see images.py)
    --notes-file F the GitHub release's notes, Markdown (default:
                   servers/releases/<release>.md if it exists, else --notes).
                   Kept under servers/ on purpose: docs/ is a studio image
                   input, so a notes file there would make the image stale.
    --prerelease   mark this GitHub release a pre-release although it is 1.0.0 or
                   later (installed machines are offered it all the same)
    --skip-tests   do not run the tests first (the hardening gate, then the
                   whole Python suite in a clean environment)
    --yes          do not ask before starting

It runs images.py's steps in the order its docstring gives (push the images,
`write --release X`, commit, build the AppImage -- it bundles images.json --,
then `release`) and adds the checks around them. Run from the main checkout on
`main`, clean and not behind origin, logged in to Docker Hub with podman.
Installed machines see the release once the channel is published (step
"publish"): the desktop app's quiet launch check or Check for updates offers it.

Every step can be re-run: an interrupted run is resumed by running the same
command again (a release with no tag yet is the default; or give its number).
A run stopped before its release commit leaves images.json and package.json
changed -- that is the record of what it did, so leave them: the rerun keeps
the version it bumped and pushes only the images still missing. Images already
pushed keep their tag, a commit with nothing to commit is skipped, the AppImage
is pushed only once per version (servers/channel.json), a GitHub release that
exists is left alone. A release shipped before the GitHub step existed gets its page the
same way: run it again with its own number.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import images as im  # noqa: E402

REPO_ROOT = im.REPO_ROOT
PACKAGE_JSON = REPO_ROOT / "desktop" / "package.json"
RELEASE_NOTES = REPO_ROOT / "servers" / "releases"
# What the AppImage is built from. Tests, docs and the server images are not in it
# (images.json is, but a newer one reaches machines through the channel anyway).
APP_INPUTS = ["desktop", ":!desktop/test", ":!desktop/README.md"]
# The files a ship run itself writes before its release commit: `version` bumps
# package.json, `push` records each digest in images.json as it goes, `write`
# stamps the release. A run stopped before that commit leaves only these
# changed, and running the same command again finishes it.
OWN_OUTPUTS = ("servers/images.json", "desktop/package.json")


def version_key(v):
    if not re.fullmatch(r"\d+(\.\d+)*", str(v or "")):
        sys.exit(f"Not a release number: {v!r} (use digits and dots, like 0.4.2).")
    return tuple(int(p) for p in str(v).split("."))


def next_patch(v):
    parts = list(version_key(v))
    parts[-1] += 1
    return ".".join(map(str, parts))


def is_prerelease(release, asked=False):
    """0.x releases are GitHub pre-releases; from 1.0.0 on they are normal ones
    (GitHub then shows the newest as "Latest") unless --prerelease asks."""
    return bool(asked) or version_key(release)[0] < 1


def git(*args, check=True):
    r = subprocess.run(["git", *args], cwd=REPO_ROOT, text=True, capture_output=True)
    if check and r.returncode:
        sys.exit(f"git {' '.join(args)} failed:\n{r.stderr.strip()}")
    return r.stdout.strip()


def dirty_paths(porcelain):
    """Paths in `git status --porcelain` output. By pattern, not column: git()
    strips its output, so the first line has lost its leading space."""
    return [re.sub(r"^\s*\S{1,2}\s+", "", line).split(" -> ")[-1].strip('"')
            for line in porcelain.splitlines() if line.strip()]


def only_own_outputs(porcelain):
    """Whether every uncommitted change is one an interrupted ship run made."""
    return all(path in OWN_OUTPUTS for path in dirty_paths(porcelain))


def facts(args):
    """Everything the plan depends on, read without changing anything."""
    data = im.load()
    # The committed version is the one shipped; a different one in the working
    # tree is an interrupted run's bump (plan() takes it up).
    app_now = json.loads(git("show", "HEAD:desktop/package.json"))["version"]
    app_tree = json.loads(PACKAGE_JSON.read_text())["version"]
    last_app_commit = git("log", "-1", "--format=%H", "-G", '"version"', "--", "desktop/package.json")
    app_diff = git("diff", "--name-only", f"{last_app_commit}..HEAD", "--", *APP_INPUTS) if last_app_commit else "(no earlier AppImage)"
    tags = {e["id"]: e.get("tag") for e in data["images"]}
    dirty = git("status", "--porcelain")
    # remote_tag refuses uncommitted build inputs; plan() reports a dirty tree
    # itself. Neither of a ship run's own outputs is an image's build input, so
    # an interrupted run's tree still says which images are left to push.
    stale = [] if dirty and not only_own_outputs(dirty) else \
        [i["id"] for i in im.IMAGES if tags.get(i["id"]) != im.remote_tag(i).rsplit(":", 1)[1]]
    channel = json.loads(im.CHANNEL_JSON.read_text()) if im.CHANNEL_JSON.exists() else {}
    return {
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": dirty,
        "behind": subprocess.run(["git", "merge-base", "--is-ancestor", "origin/main", "HEAD"], cwd=REPO_ROOT).returncode != 0,
        "release_now": data.get("release"),
        "app_now": app_now,
        "app_tree": app_tree,
        "app_pushed": (channel.get("appimage") or {}).get("version"),
        "app_changed": [line for line in app_diff.splitlines() if line],
        "stale_images": stale,
        "tags": git("tag", "--list", "v*").split(),
    }


def plan(f, release=None, app=None, no_app=False, images=None, skip_tests=False, prerelease=False):
    """The release to make, from facts(f): pure, so it is tested without git or podman.
    Returns {release, app, new_app, images, prerelease, steps: [(name, description)]} or exits with why not."""
    problems = []
    if f["branch"] != "main":
        problems.append(f"On branch {f['branch']}: ship from main.")
    if f["dirty"] and not only_own_outputs(f["dirty"]):
        problems.append(f"Uncommitted changes -- commit or stash them first:\n{f['dirty']}")
    if f["behind"]:
        problems.append("Behind origin/main: pull first.")
    # A release with no tag yet is one a run has not finished (its `write` or
    # its commit happened, its push did not): the default is to finish it, not
    # to start the next number.
    unfinished = f"v{f['release_now']}" not in f["tags"]
    release = release or (f["release_now"] if unfinished else next_patch(f["release_now"]))
    if version_key(release) < version_key(f["release_now"]):
        problems.append(f"Release {release} is older than the published {f['release_now']}.")
    resuming = release == f["release_now"]
    if app and no_app:
        problems.append("--app and --no-app contradict each other.")
    pending_bump = f.get("app_tree") not in (None, f["app_now"])
    if pending_bump and no_app:
        problems.append(f"desktop/package.json has the uncommitted version {f['app_tree']} from an interrupted run; "
                        f"drop it (git checkout desktop/package.json) to keep the AppImage at {f['app_now']}.")
    if app:
        if version_key(app) < version_key(f["app_now"]):
            problems.append(f"App {app} is older than the current {f['app_now']}.")
    elif pending_bump and not no_app:
        app = f["app_tree"]                 # bumped by the interrupted run: never bumped twice
    elif f["app_changed"] and not no_app:
        app = next_patch(f["app_now"])
    else:
        app = f["app_now"]
    bump = app != f["app_now"]
    # Built and pushed once per version. A run stopped after the version commit
    # sees no desktop change since it, but the AppImage was never pushed.
    new_app = bump or app != f["app_pushed"]
    wanted = images if images is not None else f["stale_images"]
    known = {i["id"] for i in im.IMAGES}
    if set(wanted) - known:
        problems.append(f"Unknown image(s) {sorted(set(wanted) - known)}; known: {sorted(known)}")
    # Images pushed but the run stopped before its commit: their digests are
    # only in the working tree, so "nothing stale" does not mean nothing to do.
    interrupted = bool(f["dirty"]) and only_own_outputs(f["dirty"])
    if not wanted and not new_app and not resuming and not interrupted:
        problems.append("Nothing changed since the last release: no image's inputs and no desktop file. "
                        "Pass --images or --app to ship anyway.")
    if problems:
        sys.exit("Cannot ship:\n- " + "\n- ".join(problems))
    prerelease = is_prerelease(release, prerelease)
    steps = [("preflight", "podman, node, npm and gh present; podman logged in to docker.io, gh to GitHub")]
    if not skip_tests:
        steps.append(("tests", "scripts/run_hardening_tests.py (isolated fixtures + the desktop suite), "
                               "then every tests/test_*.py in a clean environment"))
    if bump:
        steps.append(("version", f"desktop/package.json version {f['app_now']} -> {app}"))
    if wanted:
        steps += [("build", f"images.py build {' '.join(wanted)}"),
                  ("check", f"images.py check {' '.join(wanted)} (every locked package at its version)"),
                  ("push", f"images.py push {' '.join(wanted)} (digests into images.json)")]
    steps += [("write", f"images.py write --release {release} (app_version {app})"),
              ("commit", f"git commit servers/images.json{' desktop/package.json' if bump else ''}: Release {release}")]
    if new_app:
        steps.append(("appimage", f"cd desktop && npm ci (if needed) && npm run dist -- --publish never -> AudioHearth-{app}-x86_64.AppImage (verified by the build)"))
    steps += [("publish", f"images.py release: {'push the AppImage ' + app + ', then ' if new_app else ''}publish channel -> release {release}"),
              ("record", "git commit servers/channel.json (the AppImage pushed), if it changed"),
              ("git-push", f"git tag v{release}; git push origin HEAD:main v{release}"),
              ("github", f"gh release create v{release}{' --prerelease' if prerelease else ''} ({'the AppImage attached if no release has it yet' if prerelease else 'the AppImage always attached'})")]
    return {"release": release, "app": app, "new_app": new_app, "images": wanted, "resuming": resuming,
            "prerelease": prerelease, "uncommitted": interrupted, "steps": steps}


def set_app_version(text, version):
    """package.json's top-level "version", formatting kept."""
    new, n = re.subn(r'^(  "version":\s*")[^"]*(")', rf"\g<1>{version}\g<2>", text, count=1, flags=re.M)
    if n != 1:
        sys.exit("desktop/package.json has no top-level \"version\" line.")
    return new


def commit_message(p, notes):
    studio = next((i for i in im.IMAGES if i["id"] == "studio"), None)
    what = []
    if studio and "studio" in p["images"]:
        what.append(im.remote_tag(studio).rsplit(":", 1)[1])
    what.append(f"app {p['app']}" if p["new_app"] else f"containers only, app stays {p['app']}")
    return f"Release {p['release']}: {notes} ({', '.join(what)})"


def release_body(p, notes, notes_text, with_app):
    """The GitHub release's text: its notes file as written (someone new reads the
    page from the top), else the one-line --notes under a line on how to update."""
    if (notes_text or "").strip():
        return notes_text.strip() + "\n"
    header = (f"App {p['app']} and containers. Update with Check for updates: the app replaces itself, then updates "
              "the containers." if with_app else f"Containers-only release (app stays {p['app']}); update with Check for updates.")
    return f"{header}\n\n- {notes}\n"


def github_release_command(p, body, artifact=None):
    """The `gh release create` call: the notes file, and the AppImage when this release carries it."""
    return ["gh", "release", "create", f"v{p['release']}", "--verify-tag", *(["--prerelease"] if p["prerelease"] else []),
            "--title", p["release"], "--notes-file", str(body), *([str(artifact)] if artifact else [])]


# A test file that has not finished by then is a failure, not a wait.
SUITE_TIMEOUT_S = 600


def studio_jobs(url="http://127.0.0.1:8000/api/identity", urlopen=urllib.request.urlopen):
    """What the Studio on this machine is running ([] when none answers): the
    full suite must not compete with a job, even with model URLs isolated."""
    try:
        with urlopen(url, timeout=3) as r:
            identity = json.loads(r.read())
    except (OSError, ValueError):
        return []
    if identity.get("app") != "audiobook-studio":
        return []
    return list(identity.get("jobs") or []) + ([identity["busy"]] if identity.get("busy") else [])


def full_suite(python, env, run=subprocess.run, echo=print):
    """Every tests/test_*.py, each on its own; the failed ones' names. Exit code
    is the only signal (the healthy summary line contains "failure")."""
    failed = []
    for test in sorted((REPO_ROOT / "tests").glob("test_*.py")):
        # Clearing overrides alone selects the production localhost defaults.
        # Pin every model client before the child imports it, and give every
        # file an empty endpoint list and its own install state. Individual
        # fixtures may still install explicit fake clients/listeners.
        with tempfile.TemporaryDirectory(prefix="ship-test-") as directory:
            root = Path(directory)
            endpoints = root / "endpoints.json"
            endpoints.write_text("{}\n")
            child_env = {k: v for k, v in env.items() if not k.startswith("AUDIOBOOK_")}
            child_env.update(AUDIOBOOK_STATE_DIR=str(root / "state"), AUDIOBOOK_ENDPOINTS=str(endpoints))
            for service in ("LLM", "TTS", "SEED_VC", "BREEZE"):
                child_env[f"AUDIOBOOK_{service}_URL"] = "http://fixture.invalid:9"
            try:
                r = run([str(python), str(test)], cwd=REPO_ROOT, env=child_env, capture_output=True, text=True,
                        timeout=SUITE_TIMEOUT_S)
                ok = r.returncode == 0
                output = (r.stdout or "") + (r.stderr or "")
            except subprocess.TimeoutExpired:
                ok, output = False, f"timed out after {SUITE_TIMEOUT_S} s"
        echo(f"  {'ok  ' if ok else 'FAIL'} {test.name}", flush=True)
        if not ok:
            failed.append(test.name)
            echo("\n".join(output.strip().splitlines()[-15:]), flush=True)
    return failed


def appimage_of(p):
    return REPO_ROOT / "desktop" / "dist" / f"AudioHearth-{p['app']}-x86_64.AppImage"


def pushed_appimage(p, channel=None):
    """The AppImage of p's version in desktop/dist, only if it is the very file
    the channel offers (a local rebuild has the same name and other bytes)."""
    if channel is None:
        channel = json.loads(im.CHANNEL_JSON.read_text()) if im.CHANNEL_JSON.exists() else {}
    recorded = channel.get("appimage") or {}
    artifact = appimage_of(p)
    if recorded.get("version") == p["app"] and artifact.is_file() and im.sha256_of(artifact) == recorded.get("sha256"):
        return artifact
    return None


def appimage_to_attach(p, published, channel=None):
    """(file or None, whether this release is the first to carry it). `published`:
    the asset names of every GitHub release so far."""
    artifact = pushed_appimage(p, channel)
    first = appimage_of(p).name not in published
    if not p["prerelease"] and artifact is None:
        sys.exit(no_appimage(p))
    return (artifact if first or not p["prerelease"] else None), bool(artifact) and first


def no_appimage(p):
    name = appimage_of(p).name
    return (f"desktop/dist/{name} is missing or is not the file servers/channel.json records, and a normal release must "
            f"carry it. Download {name} from the GitHub release that has it into desktop/dist/, then run this again.")


def sh(argv, cwd=REPO_ROOT, env=None):
    print(f"$ {' '.join(argv)}", flush=True)
    if subprocess.run(argv, cwd=cwd, env=env).returncode:
        sys.exit(f"Failed: {' '.join(argv)}")


def execute(p, notes, notes_text=None):
    sel = [i for i in im.IMAGES if i["id"] in p["images"]]
    for name, description in p["steps"]:
        print(f"\n==> {name}: {description}", flush=True)
        if name == "preflight":
            missing = [t for t in ("podman", "node", "npm", "gh") if not shutil.which(t)]
            if missing:
                sys.exit(f"Not installed: {', '.join(missing)}.")
            if subprocess.run(["gh", "auth", "status"], cwd=REPO_ROOT, capture_output=True).returncode:
                sys.exit("gh is not logged in to GitHub: gh auth login, then run this again.")
            if subprocess.run(["podman", "login", "--get-login", "docker.io"], cwd=REPO_ROOT, capture_output=True).returncode:
                sys.exit("podman is not logged in to docker.io: podman login docker.io (as yourself), then run this again.")
            # Found out now, not after the channel is published.
            if not p["prerelease"] and not p["new_app"] and pushed_appimage(p) is None:
                sys.exit(no_appimage(p))
        elif name == "tests":
            python = REPO_ROOT / ".venv" / "bin" / "python"
            # Drop deployment overrides; full_suite also pins model URLs and endpoint/state files per child.
            env = {k: v for k, v in os.environ.items() if not k.startswith("AUDIOBOOK_")}
            python = python if python.exists() else Path(sys.executable)
            busy = studio_jobs()
            if busy:
                sys.exit(f"The Studio on this machine is running {', '.join(map(str, busy))}: the test suite must not "
                         "compete with it. Run this again when it is done.")
            sh([str(python), "scripts/run_hardening_tests.py", "--python", str(python)], env=env)
            failed = full_suite(python, env)
            if failed:
                sys.exit(f"{len(failed)} test file(s) failed: {', '.join(failed)}")
        elif name == "version":
            PACKAGE_JSON.write_text(set_app_version(PACKAGE_JSON.read_text(), p["app"]))
        elif name == "build":
            im.build(sel)
        elif name == "check":
            im.check(sel)
        elif name == "push":
            im.push(sel)
        elif name == "write":
            im.write(release=p["release"])
        elif name == "commit":
            sh(["git", "add", "servers/images.json", "desktop/package.json"])
            if git("diff", "--cached", "--name-only"):
                sh(["git", "commit", "-q", "-m", commit_message(p, notes)])
            else:
                print("nothing to commit (resumed run)")
        elif name == "appimage":
            desktop = REPO_ROOT / "desktop"
            if not (desktop / "node_modules" / ".package-lock.json").exists() or \
                    (desktop / "package-lock.json").stat().st_mtime > (desktop / "node_modules" / ".package-lock.json").stat().st_mtime:
                sh(["npm", "ci"], cwd=desktop)
            # From a VS Code terminal Electron would run as plain node (CLAUDE.md).
            env = {k: v for k, v in os.environ.items() if k != "ELECTRON_RUN_AS_NODE"}
            sh(["npm", "run", "dist", "--", "--publish", "never"], cwd=desktop, env=env)
            artifact = appimage_of(p)
            if not artifact.is_file():
                sys.exit(f"The build did not produce {artifact.relative_to(REPO_ROOT)}.")
        elif name == "publish":
            im.release()
        elif name == "record":
            sh(["git", "add", "servers/channel.json"])
            if git("diff", "--cached", "--name-only"):
                sh(["git", "commit", "-q", "-m", f"Record the AppImage {p['app']} pushed for release {p['release']}"])
        elif name == "git-push":
            if f"v{p['release']}" not in git("tag", "--list", f"v{p['release']}").split():
                sh(["git", "tag", f"v{p['release']}"])
            sh(["git", "push", "origin", "HEAD:main", f"v{p['release']}"])
        elif name == "github":
            tag = f"v{p['release']}"
            if subprocess.run(["gh", "release", "view", tag], cwd=REPO_ROOT, capture_output=True).returncode == 0:
                print(f"GitHub release {tag} exists: left as it is")
                continue
            # Whether this is the first release to carry the AppImage is decided
            # from GitHub, so a resumed run or a late release page gets it too.
            r = subprocess.run(["gh", "api", "--paginate", "repos/{owner}/{repo}/releases", "--jq", ".[].assets[].name"],
                               cwd=REPO_ROOT, text=True, capture_output=True)
            if r.returncode:
                sys.exit(f"Could not list the GitHub releases:\n{r.stderr.strip()}")
            artifact, new_here = appimage_to_attach(p, r.stdout.split())
            with tempfile.TemporaryDirectory() as tmp:
                body = Path(tmp) / "notes.md"
                body.write_text(release_body(p, notes, notes_text, new_here))
                sh(github_release_command(p, body, artifact))
    print(f"\nShipped release {p['release']} (app {p['app']}). Installed machines are offered it at their next launch "
          "or Check for updates.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("release", nargs="?", help="the release number (default: the next patch)")
    parser.add_argument("--notes", required=True, help="what changed, for the release commit")
    parser.add_argument("--app", help="the AppImage's version (default: next patch if desktop/ changed)")
    parser.add_argument("--no-app", action="store_true", help="keep the current AppImage")
    parser.add_argument("--images", nargs="*", help="images to rebuild (default: those whose inputs changed)")
    parser.add_argument("--notes-file", help="Markdown notes for the GitHub release (default: servers/releases/<release>.md)")
    parser.add_argument("--prerelease", action="store_true", help="a GitHub pre-release although it is 1.0.0 or later")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    parser.add_argument("--yes", action="store_true", help="do not ask before starting")
    args = parser.parse_args()
    git("fetch", "-q", "origin", "main")
    p = plan(facts(args), release=args.release, app=args.app, no_app=args.no_app, images=args.images,
             skip_tests=args.skip_tests, prerelease=args.prerelease)
    print(f"Release {p['release']}{' (resuming)' if p['resuming'] else ''}{', a GitHub pre-release' if p['prerelease'] else ''}: "
          f"{'new AppImage ' + p['app'] if p['new_app'] else 'AppImage stays ' + p['app']}; "
          f"images: {', '.join(p['images']) or 'none rebuilt'}")
    print("Commit: already made by the earlier run (skipped unless images.json changes)"
          if p["resuming"] and not p["uncommitted"] else f"Commit: {commit_message(p, args.notes)}")
    notes_file = Path(args.notes_file) if args.notes_file else RELEASE_NOTES / f"{p['release']}.md"
    if args.notes_file and not notes_file.is_file():
        sys.exit(f"No notes file {notes_file}.")
    notes_text = notes_file.read_text() if notes_file.is_file() else None
    print(f"GitHub release notes: {notes_file if notes_text is not None else 'the --notes line'}")
    for i, (name, description) in enumerate(p["steps"], 1):
        print(f"  {i:2}. {name:9} {description}")
    if args.dry_run:
        return
    if not args.yes and input("\nShip it? [y/N] ").strip().lower() not in ("y", "yes"):
        sys.exit("Not shipped.")
    execute(p, args.notes, notes_text)


if __name__ == "__main__":
    main()

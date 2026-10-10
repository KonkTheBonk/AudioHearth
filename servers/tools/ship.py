#!/usr/bin/env python3
"""Ship a release in one command: test, build and push the container images
that changed, build the AppImage when the desktop app changed, publish the
channel installed machines check, then commit, tag and push.

    python servers/tools/ship.py --notes "what changed"            the next patch release
    python servers/tools/ship.py 0.5.0 --notes "what changed"      a release number of your own
    python servers/tools/ship.py --notes "..." --dry-run           the plan and every step, nothing run

Options:
    --app X        the AppImage's version (default: the next patch when desktop/
                   changed since the last AppImage, else the AppImage stays)
    --no-app       keep the current AppImage even though desktop/ changed
    --images ID..  images to rebuild (default: every one whose build inputs
                   changed since the tag images.json records; see images.py)
    --skip-tests   do not run scripts/run_hardening_tests.py first
    --yes          do not ask before starting

It runs images.py's steps in the order its docstring gives (push the images,
`write --release X`, commit, build the AppImage -- it bundles images.json --,
then `release`) and adds the checks around them. Run from the main checkout on
`main`, clean and not behind origin, logged in to Docker Hub with podman.
Installed machines see the release once the channel is published (step
"publish"): the desktop app's quiet launch check or Check for updates offers it.

Every step can be re-run: an interrupted run is resumed by running the same
command again with the same release number (images already pushed keep their
tag, a commit with nothing to commit is skipped, the AppImage is pushed only
once per version -- servers/channel.json).
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import images as im  # noqa: E402

REPO_ROOT = im.REPO_ROOT
PACKAGE_JSON = REPO_ROOT / "desktop" / "package.json"
# What the AppImage is built from. Tests, docs and the server images are not in it
# (images.json is, but a newer one reaches machines through the channel anyway).
APP_INPUTS = ["desktop", ":!desktop/test", ":!desktop/README.md"]


def version_key(v):
    if not re.fullmatch(r"\d+(\.\d+)*", str(v or "")):
        sys.exit(f"Not a release number: {v!r} (use digits and dots, like 0.4.2).")
    return tuple(int(p) for p in str(v).split("."))


def next_patch(v):
    parts = list(version_key(v))
    parts[-1] += 1
    return ".".join(map(str, parts))


def git(*args, check=True):
    r = subprocess.run(["git", *args], cwd=REPO_ROOT, text=True, capture_output=True)
    if check and r.returncode:
        sys.exit(f"git {' '.join(args)} failed:\n{r.stderr.strip()}")
    return r.stdout.strip()


def facts(args):
    """Everything the plan depends on, read without changing anything."""
    data = im.load()
    app_now = json.loads(PACKAGE_JSON.read_text())["version"]
    last_app_commit = git("log", "-1", "--format=%H", "-G", '"version"', "--", "desktop/package.json")
    app_diff = git("diff", "--name-only", f"{last_app_commit}..HEAD", "--", *APP_INPUTS) if last_app_commit else "(no earlier AppImage)"
    tags = {e["id"]: e.get("tag") for e in data["images"]}
    dirty = git("status", "--porcelain")
    # remote_tag refuses uncommitted build inputs; plan() reports a dirty tree itself.
    stale = [] if dirty else [i["id"] for i in im.IMAGES if tags.get(i["id"]) != im.remote_tag(i).rsplit(":", 1)[1]]
    channel = json.loads(im.CHANNEL_JSON.read_text()) if im.CHANNEL_JSON.exists() else {}
    return {
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": dirty,
        "behind": subprocess.run(["git", "merge-base", "--is-ancestor", "origin/main", "HEAD"], cwd=REPO_ROOT).returncode != 0,
        "release_now": data.get("release"),
        "app_now": app_now,
        "app_pushed": (channel.get("appimage") or {}).get("version"),
        "app_changed": [line for line in app_diff.splitlines() if line],
        "stale_images": stale,
        "tags": git("tag", "--list", "v*").split(),
    }


def plan(f, release=None, app=None, no_app=False, images=None, skip_tests=False):
    """The release to make, from facts(f): pure, so it is tested without git or podman.
    Returns {release, app, new_app, images, steps: [(name, description)]} or exits with why not."""
    problems = []
    if f["branch"] != "main":
        problems.append(f"On branch {f['branch']}: ship from main.")
    if f["dirty"]:
        problems.append(f"Uncommitted changes -- commit or stash them first:\n{f['dirty']}")
    if f["behind"]:
        problems.append("Behind origin/main: pull first.")
    release = release or next_patch(f["release_now"])
    if version_key(release) < version_key(f["release_now"]):
        problems.append(f"Release {release} is older than the published {f['release_now']}.")
    resuming = release == f["release_now"]
    if app and no_app:
        problems.append("--app and --no-app contradict each other.")
    if app:
        if version_key(app) < version_key(f["app_now"]):
            problems.append(f"App {app} is older than the current {f['app_now']}.")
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
    if not wanted and not new_app and not resuming:
        problems.append("Nothing changed since the last release: no image's inputs and no desktop file. "
                        "Pass --images or --app to ship anyway.")
    if problems:
        sys.exit("Cannot ship:\n- " + "\n- ".join(problems))
    steps = [("preflight", "podman, node and npm present; podman logged in to docker.io")]
    if not skip_tests:
        steps.append(("tests", "scripts/run_hardening_tests.py (Python fixtures + the desktop suite)"))
    if bump:
        steps.append(("version", f"desktop/package.json version {f['app_now']} -> {app}"))
    if wanted:
        steps += [("build", f"images.py build {' '.join(wanted)}"),
                  ("check", f"images.py check {' '.join(wanted)} (every locked package at its version)"),
                  ("push", f"images.py push {' '.join(wanted)} (digests into images.json)")]
    steps += [("write", f"images.py write --release {release} (app_version {app})"),
              ("commit", f"git commit servers/images.json{' desktop/package.json' if bump else ''}: Release {release}")]
    if new_app:
        steps.append(("appimage", f"cd desktop && npm ci (if needed) && npm run dist -- --publish never -> Audiobook-Studio-{app}-x86_64.AppImage (verified by the build)"))
    steps += [("publish", f"images.py release: {'push the AppImage ' + app + ', then ' if new_app else ''}publish channel -> release {release}"),
              ("record", "git commit servers/channel.json (the AppImage pushed), if it changed"),
              ("git-push", f"git tag v{release}; git push origin HEAD:main v{release}")]
    return {"release": release, "app": app, "new_app": new_app, "images": wanted, "resuming": resuming, "steps": steps}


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


def sh(argv, cwd=REPO_ROOT, env=None):
    print(f"$ {' '.join(argv)}", flush=True)
    if subprocess.run(argv, cwd=cwd, env=env).returncode:
        sys.exit(f"Failed: {' '.join(argv)}")


def execute(p, notes):
    sel = [i for i in im.IMAGES if i["id"] in p["images"]]
    for name, description in p["steps"]:
        print(f"\n==> {name}: {description}", flush=True)
        if name == "preflight":
            missing = [t for t in ("podman", "node", "npm") if not shutil.which(t)]
            if missing:
                sys.exit(f"Not installed: {', '.join(missing)}.")
            if subprocess.run(["podman", "login", "--get-login", "docker.io"], cwd=REPO_ROOT, capture_output=True).returncode:
                sys.exit("podman is not logged in to docker.io: podman login docker.io (as yourself), then run this again.")
        elif name == "tests":
            python = REPO_ROOT / ".venv" / "bin" / "python"
            # A clean environment: an exported state dir or project leaks into tests (CLAUDE.md).
            env = {k: v for k, v in os.environ.items() if not k.startswith("AUDIOBOOK_")}
            sh([str(python if python.exists() else sys.executable), "scripts/run_hardening_tests.py"], env=env)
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
            artifact = desktop / "dist" / f"Audiobook-Studio-{p['app']}-x86_64.AppImage"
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
    print(f"\nShipped release {p['release']} (app {p['app']}). Installed machines are offered it at their next launch "
          "or Check for updates.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("release", nargs="?", help="the release number (default: the next patch)")
    parser.add_argument("--notes", required=True, help="what changed, for the release commit")
    parser.add_argument("--app", help="the AppImage's version (default: next patch if desktop/ changed)")
    parser.add_argument("--no-app", action="store_true", help="keep the current AppImage")
    parser.add_argument("--images", nargs="*", help="images to rebuild (default: those whose inputs changed)")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    parser.add_argument("--yes", action="store_true", help="do not ask before starting")
    args = parser.parse_args()
    git("fetch", "-q", "origin", "main")
    p = plan(facts(args), release=args.release, app=args.app, no_app=args.no_app, images=args.images, skip_tests=args.skip_tests)
    print(f"Release {p['release']}{' (resuming)' if p['resuming'] else ''}: "
          f"{'new AppImage ' + p['app'] if p['new_app'] else 'AppImage stays ' + p['app']}; "
          f"images: {', '.join(p['images']) or 'none rebuilt'}")
    print(f"Commit: {commit_message(p, args.notes)}")
    for i, (name, description) in enumerate(p["steps"], 1):
        print(f"  {i:2}. {name:9} {description}")
    if args.dry_run:
        return
    if not args.yes and input("\nShip it? [y/N] ").strip().lower() not in ("y", "yes"):
        sys.exit("Not shipped.")
    execute(p, args.notes)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Build, check and publish the app's container images, and write images.json.

    python servers/tools/images.py build [ID ...]    build from the committed files
    python servers/tools/images.py check [ID ...]    every locked package at its locked version?
    python servers/tools/images.py push  [ID ...]    push, then record the digest in images.json
    python servers/tools/images.py probe [ID ...]    re-read the GPU facts of pushed images into images.json
    python servers/tools/images.py write [--release X]   rewrite images.json (models, probes) keeping digests
    python servers/tools/images.py release           publish the release to installed machines (below)
    python servers/tools/images.py bridge-channel --dry-run  inspect the legacy updater migration
    python servers/tools/images.py bridge-channel    explicitly publish the legacy compatibility channel

Run from anywhere; podman only (the development machine). IDs default to every
image in IMAGES.

One public registry repository holds every image, one tag each: `<repo>:<id>-<commit>`, where <commit> is the
last commit that touched the image's build inputs -- an unchanged server keeps
its tag across releases. A build refuses a working tree with uncommitted
changes to those inputs, so a tag always names what was built.

images.json is what the setup wizard reads (local/Install_Plan.md, step 3): per
image its kind, vendor, reference BY DIGEST, size, the GPU architectures it
can run on, the VRAM it needs and the model ids it loads; and every
model file from models.lock.json. The llama.cpp images retain their pinned upstream runtime and receive a local
legal-bundle layer before publication.

Updates (desktop/src/install/update.js): installed machines learn of a release
from the same public Docker repository, independently of GitHub visibility:

    <repo>:channel             FROM scratch, /release/images.json = images.json
                               + `appimage` {version, ref, file, sha256, size}
    <repo>:appimage-<version>  FROM scratch, /release/<the AppImage>

images.json's `release` names the release; `app_version` is the AppImage it
needs (desktop/package.json). A release that changed only containers keeps the
AppImage version, and `release` reuses the AppImage already pushed for it
(servers/channel.json), so machines update their containers without
downloading the app. Order: push the images, `write --release X`, commit,
build the AppImage (it bundles images.json), then `release`.
servers/tools/ship.py runs that whole order in one command, with the checks around it.
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
import legal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVERS = REPO_ROOT / "servers"
IMAGES_JSON = SERVERS / "images.json"
MODELS_LOCK = SERVERS / "models.lock.json"
REGISTRY_REPO = "docker.io/konkthebonk/audiohearth"
# Read only by apps through 0.3.11. Current apps always use REGISTRY_REPO.
LEGACY_REGISTRY_REPO = "docker.io/konkthebonk/audiobook-studio"
CHANNEL_JSON = SERVERS / "channel.json"      # the AppImage last pushed for updates

# The studio image is built from the repository minus what .dockerignore keeps
# out; these are the paths whose commits change it.
STUDIO_INPUTS = [".", ":!servers", ":!desktop", ":!tests", ":!local", ":!CLAUDE.md", ":!AGENTS.md", ":!.venv", ":!docs/codex"]

# vram_gib: rough peak while working, from the development machine (Install_Plan.md).
IMAGES = [
    {"id": "studio", "kind": "studio", "vendor": None, "port": 8000,
     "context": ".", "file": "deploy/studio/Containerfile", "inputs": STUDIO_INPUTS},
    {"id": "breeze-tts-cuda", "kind": "breeze", "vendor": "nvidia", "port": 7860, "vram_gib": 7.7,
     "context": "servers/breeze-tts", "file": "servers/breeze-tts/Containerfile"},
    {"id": "breeze-tts-rocm", "kind": "breeze", "vendor": "amd", "port": 7860, "vram_gib": 7.7,
     "context": "servers/breeze-tts", "file": "servers/breeze-tts/Containerfile.rocm"},
    {"id": "qwen3-tts-cuda", "kind": "qwen", "vendor": "nvidia", "port": 8090, "vram_gib": 7,
     "context": "servers/qwen3-tts", "file": "servers/qwen3-tts/Containerfile"},
    {"id": "qwen3-tts-rocm", "kind": "qwen", "vendor": "amd", "port": 8090, "vram_gib": 7,
     "context": "servers/qwen3-tts", "file": "servers/qwen3-tts/Containerfile.rocm"},
    {"id": "seed-vc-cuda", "kind": "seed-vc", "vendor": "nvidia", "port": 8091, "vram_gib": 5,
     "context": "servers/seed-vc", "file": "servers/seed-vc/Containerfile"},
    {"id": "seed-vc-rocm", "kind": "seed-vc", "vendor": "amd", "port": 8091, "vram_gib": 5,
     "context": "servers/seed-vc", "file": "servers/seed-vc/Containerfile.rocm"},
]
# llama.cpp is built from pinned upstream images with a local notice/source layer.
IMAGES += [
    {"id": "llm-cuda", "kind": "llm", "vendor": "nvidia", "port": 8080,
     "vram_gib": 7, "min_driver": 580, "context": "servers/llama-cpp", "file": "servers/llama-cpp/Containerfile"},
    {"id": "llm-rocm", "kind": "llm", "vendor": "amd", "port": 8080,
     "vram_gib": 7, "context": "servers/llama-cpp", "file": "servers/llama-cpp/Containerfile.rocm"},
]
UPSTREAM = []  # all release images now receive the same legal-bundle step
LOCKS = {"nvidia": "requirements.lock.txt", "amd": "requirements.rocm.lock.txt"}
# The GPU architectures an image runs on. CUDA: torch's compiled list. ROCm:
# torch lists every gfx target it was compiled for, but the ROCm libraries are
# installed per device (rocm-sdk-device-<gfx>) and carry kernels for those
# targets ONLY -- torch's list said 25 targets where the image holds gfx1201's
# kernels alone (checked 2026-10-08).
PROBE = """
import json, torch, importlib.metadata as md
archs = torch._C._cuda_getArchFlags().split()
if torch.version.hip:
    prefix = "rocm-sdk-device-"
    devices = sorted(d.metadata["Name"][len(prefix):] for d in md.distributions()
                     if (d.metadata["Name"] or "").startswith(prefix))
    archs = [a for a in archs if a in devices] or devices
print(json.dumps({"torch": torch.__version__, "cuda": torch.version.cuda, "hip": torch.version.hip, "archs": archs}))
"""


def run(argv, **kw):
    return subprocess.run(argv, cwd=REPO_ROOT, text=True, capture_output=True, **kw)


SHARED_INPUTS = ["Legal", "LICENSE", "LICENSING.md", "ATTRIBUTION.md", "servers/tools/legal.py", "servers/tools/images.py"]


def input_groups(image):
    # Git exclusions apply to an entire pathspec, including later positive paths.
    # Query shared tooling separately so Studio's :!servers cannot hide it.
    return [image.get("inputs") or [image["context"]], SHARED_INPUTS]


def inputs(image):
    return [path for group in input_groups(image) for path in group]


def commit_of(image):
    candidates = set()
    for group in input_groups(image):
        dirty = run(["git", "status", "--porcelain", "--", *group], check=True).stdout.strip()
        if dirty:
            sys.exit(f"{image['id']}: uncommitted changes in its build inputs -- commit first:\n{dirty}")
        candidate = run(["git", "log", "-1", "--format=%H", "--", *group], check=True).stdout.strip()
        if candidate:
            candidates.add(candidate)
    history = run(["git", "rev-list", "--topo-order", "HEAD"], check=True).stdout.splitlines()
    newest = next(commit for commit in history if commit in candidates)
    return run(["git", "rev-parse", "--short", newest], check=True).stdout.strip()


def local_tag(image):
    return f"localhost/abs-{image['id']}:{commit_of(image)}"


def remote_tag(image):
    return f"{REGISTRY_REPO}:{image['id']}-{commit_of(image)}"


def selected(ids):
    known = {i["id"]: i for i in IMAGES}
    unknown = [i for i in ids if i not in known]
    if unknown:
        sys.exit(f"Unknown image(s) {unknown}; known: {list(known)}")
    return [known[i] for i in ids] if ids else IMAGES


def build(images):
    for image in images:
        tag = local_tag(image)
        print(f"build {image['id']} -> {tag}", flush=True)
        r = subprocess.run(["podman", "build", "-f", image["file"], "-t", tag, image["context"]], cwd=REPO_ROOT)
        if r.returncode:
            sys.exit(f"{image['id']}: build failed")
        commit = run(["git", "rev-parse", "HEAD"]).stdout.strip()
        legal.add_to_image(image, tag, commit)


def frozen(tag):
    """Installed packages in the image, name -> version (pip's normalised names).

    Read with importlib.metadata -- what `pip list` reads -- because the studio
    image ships without pip (a build-only tool there). The FIRST copy of a name
    wins, as in pip: seed-vc's PyTorch 2.4 base carries two sympy dist-infos
    (1.12 imported, a stray 1.13.1)."""
    script = ("import importlib.metadata as m\n"
              "for d in m.distributions():\n"
              "    if d.metadata['Name']: print(f\"{d.metadata['Name']}=={d.version}\")")
    r = run(["podman", "run", "--rm", "--entrypoint", "python", tag, "-c", script])
    if r.returncode:
        sys.exit(f"{tag}: listing packages failed: {r.stderr[-500:]}")
    found = {}
    for line in r.stdout.splitlines():
        if "==" in line:
            name, version = _pin(line)
            found.setdefault(name, version)
    return found


def _pin(line):
    name, version = line.strip().split("==", 1)
    return re.sub(r"[-_.]+", "-", name).lower(), version


def check(images):
    """A rebuilt image must hold exactly the locked versions; a package the lock
    does not name is reported too (it came from somewhere unpinned)."""
    failed = False
    for image in images:
        if image["kind"] == "llm":
            print(f"{image['id']}: pinned upstream image; no Python lock")
            continue
        if image["kind"] == "studio":
            lock = REPO_ROOT / "deploy/studio/requirements.lock.txt"
        else:
            lock = REPO_ROOT / image["context"] / LOCKS[image["vendor"]]
        want = dict(_pin(l) for l in lock.read_text().splitlines() if "==" in l and not l.startswith("#"))
        have = frozen(local_tag(image))
        if image["kind"] == "studio":     # the base image's own pip and friends are not in the app's lock
            have = {k: v for k, v in have.items() if k in want}
        wrong = {k: (want[k], have.get(k)) for k in want if have.get(k) != want[k]}
        extra = sorted(set(have) - set(want))
        print(f"{image['id']}: {len(want)} locked, {len(wrong)} differ, {len(extra)} not in the lock")
        for k, (w, h) in sorted(wrong.items()):
            print(f"    {k}: lock {w}, image {h}")
        for k in extra:
            print(f"    {k}=={have[k]} (not in the lock)")
        failed |= bool(wrong or extra)
    if failed:
        sys.exit(1)


def probe(tag):
    r = run(["podman", "run", "--rm", "--entrypoint", "python", tag, "-c", PROBE])
    if r.returncode:
        sys.exit(f"{tag}: torch probe failed: {r.stderr[-500:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def size_of(tag):
    return int(run(["podman", "image", "inspect", "--format", "{{.Size}}", tag]).stdout.strip())


def load():
    return json.loads(IMAGES_JSON.read_text()) if IMAGES_JSON.exists() else {"images": []}


def push(images):
    data = load()
    pushed = {e["id"]: e for e in data["images"]}
    for image in images:
        local, remote = local_tag(image), remote_tag(image)
        print(f"push {image['id']} -> {remote}", flush=True)
        subprocess.run(["podman", "tag", local, remote], cwd=REPO_ROOT, check=True)
        with tempfile.TemporaryDirectory() as tmp:
            digestfile = Path(tmp) / "digest"
            r = subprocess.run(["podman", "push", "--digestfile", str(digestfile), remote], cwd=REPO_ROOT)
            if r.returncode:
                sys.exit(f"{image['id']}: push failed")
            digest = digestfile.read_text().strip()
        pushed[image["id"]] = {"id": image["id"], "tag": remote.rsplit(":", 1)[1],
                               "ref": f"{REGISTRY_REPO}@{digest}", "size": size_of(local)}
        if image["kind"] not in ("studio", "llm"):
            pushed[image["id"]]["torch"] = probe(local)
        data["images"] = list(pushed.values())
        write(data)                        # after every push: an interrupted run keeps what it did


def reprobe(images):
    """Refresh the GPU facts of images already pushed, from the local build of
    the same tag (the digest is not touched)."""
    data = load()
    pushed = {e["id"]: e for e in data["images"]}
    for image in images:
        entry = pushed.get(image["id"])
        if image["kind"] in ("studio", "llm") or not entry:
            continue
        if entry["tag"] != remote_tag(image).rsplit(":", 1)[1]:
            sys.exit(f"{image['id']}: images.json has {entry['tag']}, the local build is {remote_tag(image)}")
        entry["torch"] = probe(local_tag(image))
        print(f"{image['id']}: {entry['torch']['archs']}")
    write(data)


def write(data=None, release=None):
    data = data or load()
    pushed = {e["id"]: e for e in data["images"]}
    lock = json.loads(MODELS_LOCK.read_text())
    out = []
    for image in IMAGES:
        if image["id"] not in pushed:
            continue
        entry = {k: image[k] for k in ("id", "kind", "vendor", "port", "min_driver") if k in image}
        if "vram_gib" in image:
            entry["vram_gib"] = image["vram_gib"]
        entry.update({k: v for k, v in pushed[image["id"]].items() if k not in entry})
        entry["models"] = [m["id"] for m in lock["models"] if image["kind"] in m["backends"]]
        out.append(entry)
    for image in UPSTREAM:
        entry = dict(image)
        entry["models"] = [m["id"] for m in lock["models"] if image["kind"] in m["backends"]]
        out.append(entry)
    version = json.loads((REPO_ROOT / "desktop/package.json").read_text())["version"]
    release = release or data.get("release") or version
    IMAGES_JSON.write_text(json.dumps({"schema": 1, "release": release, "app_version": version, "images": out,
                                       "models": lock["models"]}, indent=1) + "\n")
    print(f"wrote {IMAGES_JSON.relative_to(REPO_ROOT)}: {len(out)} images, {len(lock['models'])} models")


def _push_scratch(files, tag):
    """A FROM-scratch image holding `files` ({path inside: local file}) pushed
    as <repo>:<tag>. Returns its reference by digest."""
    remote = f"{REGISTRY_REPO}:{tag}"
    with tempfile.TemporaryDirectory(dir=REPO_ROOT / "desktop" / "dist") as tmp:
        lines = ["FROM scratch"]
        for i, (inside, local) in enumerate(files.items()):
            name = f"f{i}"
            os_link(local, Path(tmp) / name)
            lines.append(f"COPY {name} {inside}")
        (Path(tmp) / "Containerfile").write_text("\n".join(lines) + "\n")
        if subprocess.run(["podman", "build", "-q", "-t", remote, tmp]).returncode:
            sys.exit(f"{tag}: build failed")
        digestfile = Path(tmp) / "digest"
        if subprocess.run(["podman", "push", "--digestfile", str(digestfile), remote]).returncode:
            sys.exit(f"{tag}: push failed")
        return f"{REGISTRY_REPO}@{digestfile.read_text().strip()}"


def os_link(src, dst):
    import os
    import shutil
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def sha256_of(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def release():
    """Publish images.json (and the AppImage it needs, if not pushed yet) to
    the channel installed machines check."""
    data = load()
    version = data["app_version"]
    if version != json.loads((REPO_ROOT / "desktop/package.json").read_text())["version"]:
        sys.exit("images.json's app_version is not desktop/package.json's version -- run `write` first.")
    channel = json.loads(CHANNEL_JSON.read_text()) if CHANNEL_JSON.exists() else {}
    appimage = channel.get("appimage")
    if not appimage or appimage["version"] != version:
        file = REPO_ROOT / "desktop" / "dist" / f"AudioHearth-{version}-x86_64.AppImage"
        if not file.is_file():
            sys.exit(f"{file.relative_to(REPO_ROOT)} is missing -- build the AppImage first (cd desktop && npm run dist).")
        print(f"push the AppImage {file.name}", flush=True)
        ref = _push_scratch({f"/release/{file.name}": file}, f"appimage-{version}")
        appimage = {"version": version, "ref": ref, "file": file.name, "sha256": sha256_of(file), "size": file.stat().st_size}
        CHANNEL_JSON.write_text(json.dumps({"appimage": appimage}, indent=1) + "\n")
    published = {**data, "appimage": appimage}
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "images.json").write_text(json.dumps(published, indent=1) + "\n")
        ref = _push_scratch({"/release/images.json": Path(tmp) / "images.json"}, "channel")
    print(f"channel -> release {data.get('release')} (app {version}, {appimage['file']}): {ref}")


def bridge_channel(dry_run=False):
    """Publish an exact copy of the live canonical channel for old updaters.

    Use the registry's published image, never a possibly unshipped local
    images.json. Only the compatibility tag is written; no container runs,
    service images rebuild, or current updater/release records change.
    """
    source_tag = f"{REGISTRY_REPO}:channel"
    destination = f"{LEGACY_REGISTRY_REPO}:channel"
    print(f"Compatibility bridge: {source_tag} -> {destination}", flush=True)
    if dry_run:
        print("Would pull the published channel, pin its local image ID, and push only the legacy tag.")
        return None
    run(["podman", "pull", "-q", source_tag], check=True)
    image_id = run(["podman", "image", "inspect", "--format", "{{.Id}}", source_tag], check=True).stdout.strip()
    if not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", image_id):
        sys.exit("The published channel has no unambiguous image ID; compatibility channel was not written.")
    with tempfile.TemporaryDirectory(prefix="audiohearth-channel-bridge-") as tmp:
        digestfile = Path(tmp) / "digest"
        run(["podman", "push", "--digestfile", str(digestfile), image_id, f"docker://{destination}"], check=True)
        digest = digestfile.read_text().strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            sys.exit("The registry returned no valid bridge digest; inspect the legacy tag before retrying.")
    ref = f"{LEGACY_REGISTRY_REPO}@{digest}"
    print(f"Compatibility channel published: {ref}", flush=True)
    return ref


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["build", "check", "push", "probe", "write", "release", "bridge-channel"])
    parser.add_argument("ids", nargs="*")
    parser.add_argument("--release", help="write: the release's number (default: kept, else the app's version)")
    parser.add_argument("--dry-run", action="store_true", help="bridge-channel: show the migration without engine or registry access")
    args = parser.parse_args()
    if args.command == "bridge-channel":
        if args.ids or args.release:
            parser.error("bridge-channel copies the live channel and accepts no image ids or local release override")
        return bridge_channel(dry_run=args.dry_run)
    if args.dry_run:
        parser.error("--dry-run is supported only by bridge-channel")
    if args.command == "write":
        return write(release=args.release)
    if args.command == "release":
        return release()
    images = selected(args.ids)
    {"build": build, "check": check, "push": push, "probe": reprobe}[args.command](images)


if __name__ == "__main__":
    main()

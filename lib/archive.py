"""Archive a project to one file, and put it back.

`.tar` with the audio stored as FLAC inside. Measured over 25 real clips and
extrapolated to a project the size of the live one (~28,800 wavs, 14.2 GB):

    .tar, wav as-is    14.2 GB    copy only
    .tar, FLAC          7.4 GB    ~34 min 1-thread, ~5 min at 8 workers
    .tar.gz, FLAC       7.2 GB    +2 min
    .tar.xz, FLAC       7.2 GB    +31 min

wav -> FLAC is the only lever that matters (-48%). Everything after it is
worth 2%, so no format dialog is offered: xz is both slower AND worse than
gzip on already-FLAC data (97.9% vs 97.7% at 15x the CPU), and RAR would land
in the same band for a proprietary, non-stdlib dependency. `tarfile` is
stdlib.

Every clip in this pipeline is 24 kHz mono pcm_s16le, which FLAC stores
exactly -- so the round trip is bit-identical PCM, and the test asserts that
against decoded samples rather than file hashes (a re-encoded wav has a
different header and identical audio).

The trap, and the reason restore ends the way it does: a pack is treated as
registered when its `.reference.txt` sidecars exist, and those travel inside
the archive like everything else. What makes the restored project actually
work is that the wavs land back under the TTS mount with the sidecars beside
them -- the server's registry is a live disk scan. `verify` exists to say so
out loud rather than assume it.
"""
import concurrent.futures
import json
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import projects

MANIFEST_NAME = "_archive.json"
SCHEMA = 1
SUFFIX = ".tar"

# Encoding is per-clip and embarrassingly parallel; this is the difference
# between 34 minutes and 5 on the reference project. Not derived from CPU
# count because the work is ffmpeg processes, not Python threads -- see
# issue #25 for the general version of this.
DEFAULT_WORKERS = 8

# 5 is flac's default and the knee of its curve: 8 buys under 1% more for
# roughly double the time, on audio that is already the compressible half.
COMPRESSION_LEVEL = 5


def _report(progress_callback, message, **extra):
    print(f"  {message}")
    if progress_callback:
        progress_callback({"message": message, **extra})


def _run(args) -> None:
    result = subprocess.run(args, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"{args[0]} failed: {result.stderr.decode(errors='replace').strip()[:400]}")


def _to_flac(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src),
          "-c:a", "flac", "-compression_level", str(COMPRESSION_LEVEL), str(dst)])


def _to_wav(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src),
          "-c:a", "pcm_s16le", str(dst)])


def _map_parallel(fn, items, workers, progress_callback, verb) -> None:
    total = len(items)
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fn, *item) for item in items]
        for future in concurrent.futures.as_completed(futures):
            future.result()          # re-raise the first failure
            done += 1
            if done % 200 == 0 or done == total:
                _report(progress_callback, f"{verb} {done}/{total} clip(s)",
                        current=done, total=total)


def archive(project_dir, dest_path, progress_callback=None,
            workers: int = DEFAULT_WORKERS, cancel_event=None) -> dict:
    """Write `project_dir` to a single .tar at `dest_path`.

    `dest_path` must be outside the projects root -- an archive sitting
    beside the projects would be walked by `discover`, backed up into the
    next archive, and deleted by anything that cleans up a project folder.
    """
    project_dir = Path(project_dir).resolve()
    dest_path = Path(dest_path).expanduser().resolve()
    if not projects.is_project(project_dir):
        raise ValueError(f"{project_dir} is not a project.")
    if project_dir == dest_path or project_dir in dest_path.parents:
        raise ValueError("Write the archive outside the project folder.")
    # Appended, not with_suffix: a project called "Brightblade v1.2" would
    # otherwise come out as "Brightblade v1.tar".
    if dest_path.suffix != SUFFIX:
        dest_path = dest_path.with_name(dest_path.name + SUFFIX)

    settings = projects.load(project_dir)
    files = [p for p in sorted(project_dir.rglob("*")) if p.is_file()]
    wavs = [p for p in files if p.suffix.lower() == ".wav"]
    _report(progress_callback, f"{len(files)} file(s), {len(wavs)} of them audio", step="scan")

    staging = Path(tempfile.mkdtemp(prefix="absp-archive-"))
    try:
        jobs = [(p, staging / p.relative_to(project_dir).with_suffix(".flac")) for p in wavs]
        if jobs:
            _map_parallel(_to_flac, jobs, workers, progress_callback, "encoded")
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Cancelled before writing the archive.")

        manifest = {
            "schema": SCHEMA,
            "project": settings["name"],
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "folder": project_dir.name,
            # Exactly which members were wavs before encoding. Restore decodes
            # only these, so a project that already stores FLAC natively
            # (issue #45) comes back as FLAC rather than being inflated.
            "flac_from_wav": sorted(str(p.relative_to(project_dir)) for p in wavs),
        }
        _report(progress_callback, f"writing {dest_path.name}...", step="tar")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        root = project_dir.name
        with tarfile.open(dest_path, "w") as tar:
            info = tarfile.TarInfo(f"{root}/{MANIFEST_NAME}")
            payload = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
            info.size = len(payload)
            import io
            tar.addfile(info, io.BytesIO(payload))
            for path in files:
                rel = path.relative_to(project_dir)
                if path.suffix.lower() == ".wav":
                    tar.add(staging / rel.with_suffix(".flac"),
                            arcname=f"{root}/{rel.with_suffix('.flac')}")
                else:
                    tar.add(path, arcname=f"{root}/{rel}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    size = dest_path.stat().st_size
    original = sum(p.stat().st_size for p in files)
    _report(progress_callback,
            f"done -- {size / 1e9:.2f} GB from {original / 1e9:.2f} GB "
            f"({size / original:.0%})" if original else "done", step="done")
    return {"archive": str(dest_path), "bytes": size, "original_bytes": original,
            "files": len(files), "clips": len(wavs)}


def inspect(archive_path) -> dict:
    """The archive's manifest, without extracting it."""
    with tarfile.open(Path(archive_path), "r") as tar:
        for member in tar:
            if Path(member.name).name == MANIFEST_NAME:
                return json.loads(tar.extractfile(member).read().decode("utf-8"))
    raise ValueError(f"{archive_path} has no {MANIFEST_NAME} -- not a project archive.")


def destination(manifest: dict, projects_root, name: str = None) -> Path:
    """Where this archive would be restored, or why it can't be.

    Its own function so the endpoint can answer before starting a job: a name
    already taken used to surface as a failed job reading "FileExistsError".
    """
    original = manifest.get("folder") or manifest.get("project")
    folder = (name or "").strip() or original
    for value in (original, folder):
        if (not isinstance(value, str) or not value or value.startswith(".") or "\0" in value
                or Path(value).name != value or value.endswith(projects.DELETING_SUFFIX)):
            raise ValueError(f"{value!r} can't be used as a project name -- it has to be a single folder name.")
    project_dir = Path(projects_root).expanduser().resolve() / folder
    if project_dir.is_symlink() or project_dir.exists():
        if projects.is_project(project_dir):
            raise FileExistsError(f'A project called "{folder}" is already here. Open it from the project menu, '
                                  f"or restore this copy under another name.")
        raise FileExistsError(f'A folder called "{folder}" is already in the projects folder. '
                              f"Restore this copy under another name.")
    return project_dir


def _rename_manifest(project_dir: Path, name: str) -> None:
    """Give a copy restored under another name that name in its own manifest.

    The project menu shows the manifest's name, not the folder's, so without
    this the copy and the original are two identical entries. Edited as plain
    JSON: projects.save drops keys this version does not know.
    """
    path = projects.manifest_path(project_dir)
    if path is None:
        return
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return
    if not isinstance(stored, dict):
        return
    stored["name"] = name
    path.write_text(json.dumps(stored, indent=2, ensure_ascii=False), encoding="utf-8")
    path.rename(path.with_name(f"{name}{projects.MANIFEST_SUFFIX}"))


def restore(archive_path, projects_root, progress_callback=None,
            workers: int = DEFAULT_WORKERS, name: str = None) -> dict:
    """Unpack an archive into `projects_root` and decode its audio back.

    Refuses an existing project rather than merging into it: an archive
    unpacked over live work would replace some files, keep others, and give
    no way to tell which.
    """
    archive_path = Path(archive_path).expanduser().resolve()
    projects_root = Path(projects_root).expanduser().resolve()
    manifest = inspect(archive_path)
    original_folder = manifest.get("folder") or manifest.get("project")
    project_dir = destination(manifest, projects_root, name)
    folder = project_dir.name

    relatives = manifest.get("flac_from_wav", [])
    # Check the entire manifest before extracting or decoding anything.
    _restore_audio_paths(project_dir, relatives)
    projects_root.mkdir(parents=True, exist_ok=True)
    _report(progress_callback, f"extracting into {project_dir}...", step="extract")
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=projects_root) as staging:
        restored = Path(staging) / original_folder
        with tarfile.open(archive_path, "r") as tar:
            members = [m for m in tar.getmembers() if _safe_member(m, original_folder)]
            if not members:
                raise ValueError("The archive contains no files under its declared project folder.")
            # Keep the original names during extraction so hard links still
            # find their targets. The completed tree is renamed below.
            tar.extractall(staging, members=members, filter="data")

        if not restored.is_dir() or restored.is_symlink():
            raise ValueError("The archive's project root must be a real directory.")
        # Recheck after extraction: a symlink can change where a safe-looking
        # relative path resolves. Validate every source AND destination before
        # the first conversion or deletion.
        flac_paths = _restore_audio_paths(restored, relatives)
        jobs = [(src, dst) for src, dst in flac_paths if src.is_file()]
        if jobs:
            _map_parallel(_to_wav, jobs, workers, progress_callback, "decoded")
            for src, _ in jobs:
                src.unlink(missing_ok=True)

        (restored / MANIFEST_NAME).unlink(missing_ok=True)
        missing = [str(project_dir / dst.relative_to(restored))
                   for _, dst in flac_paths if not dst.is_file()]
        if folder != original_folder:
            _rename_manifest(restored, folder)
        destination(manifest, projects_root, name)      # taken while this unpacked?
        restored.rename(project_dir)
    _report(progress_callback, f"restored {len(jobs)} clip(s)", step="done")
    return {"project_dir": str(project_dir), "clips": len(jobs), "missing": missing}


def _restore_audio_paths(project_dir: Path, relatives: list) -> list:
    """Resolve manifest audio paths only inside this restored project."""
    root = project_dir.resolve()
    paths = []
    if not isinstance(relatives, list):
        raise ValueError("The archive's flac_from_wav must be a list of relative paths.")
    for rel in relatives:
        if not isinstance(rel, str) or not rel or Path(rel).is_absolute():
            raise ValueError(f"Unsafe archive audio path: {rel!r}")
        dst = project_dir / rel
        src = dst.with_suffix(".flac")
        if any(p.resolve() == root or not p.resolve().is_relative_to(root) for p in (src, dst)):
            raise ValueError(f"Archive audio path escapes the restored project: {rel!r}")
        paths.append((src, dst))
    return paths


def _safe_member(member: tarfile.TarInfo, folder: str) -> bool:
    """Every member must live under the one folder the manifest names.

    `filter="data"` already refuses absolute paths and traversal; this is the
    separate question of whether the archive is trying to write somewhere
    else entirely, which is a malformed archive rather than an attack, and is
    worth dropping either way.
    """
    parts = Path(member.name).parts
    return bool(parts) and parts[0] == folder

"""Point the TTS containers at the active project's folders.

`ai-tts/docker-compose.yaml` bind-mounts `./voices` and `./output`. Both are
SYMLINKS into the loaded project:

    ai-tts/voices  ->  <project>/voices
    ai-tts/output  ->  <project>/audio

Verified against this podman (2026-08-23): the mount source recorded on the
container is the symlink path, and podman resolves it host-side at container
CREATION. So the compose file needs no change at all -- preferred over
`${VAR}` interpolation in the volumes section, which podman-compose supports
inconsistently.

Two consequences of "at creation":

  * A RUNNING container keeps its old bind. The kernel bound the resolved
    inode when the container was made, so repointing the symlink under a live
    container does nothing at all -- switching projects means down + up, not
    just a relink. `switch_to` does both.
  * Everything the app itself writes goes through the same symlink, so
    lib/voice_paths and lib/narration keep pointing at `ai-tts/voices` and
    `ai-tts/output` and land inside the project without knowing it exists.

seed-vc is profile-gated in that compose file, so COMPOSE_PROFILES=vc is
required on both `down` and `up` -- without it compose cannot see the service
and skips it silently, then fails to remove the pod because a container it
does not know about is still running.
"""
import os
import subprocess
from pathlib import Path

import projects
import vault

TTS_ROOT = vault.env_path("AUDIOBOOK_TTS_ROOT", "/mnt/SteamSSD/ai-tts")
COMPOSE_SERVICES = ["qwen3-tts", "seed-vc"]

# link name under TTS_ROOT -> the project subfolder it points at
LINKS = {"voices": projects.VOICES_DIR, "output": projects.AUDIO_DIR}


def link_path(name: str) -> Path:
    return TTS_ROOT / name


def current_targets() -> dict:
    """{link name: resolved target or None}. A plain directory (the
    pre-migration state) reports its own path, which is how `switch_to`
    knows it is about to replace real data rather than a link."""
    out = {}
    for name in LINKS:
        path = link_path(name)
        if path.is_symlink():
            out[name] = str(Path(os.readlink(path)))
        elif path.exists():
            out[name] = str(path)          # real directory, not yet migrated
        else:
            out[name] = None
    return out


def repoint(project_dir) -> dict:
    """Point both links at `project_dir`, without touching the containers.

    Refuses to replace a real directory: that is un-migrated data, and
    turning it into a symlink would orphan every voice under it with nothing
    reporting why. Migration moves it first, then calls this.
    """
    project_dir = Path(project_dir)
    if not projects.is_project(project_dir):
        raise ValueError(f"{project_dir} is not a project (no {projects.MANIFEST_SUFFIX} manifest).")
    for name, subdir in LINKS.items():
        target = project_dir / subdir
        target.mkdir(parents=True, exist_ok=True)
        path = link_path(name)
        if path.exists() and not path.is_symlink():
            raise RuntimeError(
                f"{path} is a real directory, not a symlink -- it still holds un-migrated data. "
                f"Run the migration for the book it belongs to before switching projects."
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        path.symlink_to(target, target_is_directory=True)
    return current_targets()


def recreate_containers(timeout: int = 120) -> None:
    """down + up so the new symlink targets are actually bound.

    `down` failing is not fatal on its own -- nothing may be running -- but
    `up` failing is, because the alternative is an app that believes it
    switched projects while the containers still serve the old one.
    """
    env = {**os.environ, "COMPOSE_PROFILES": "vc"}
    subprocess.run(["podman-compose", "down"], cwd=str(TTS_ROOT), env=env,
                   capture_output=True, timeout=timeout)
    result = subprocess.run(["podman-compose", "up", "-d", *COMPOSE_SERVICES],
                            cwd=str(TTS_ROOT), env=env, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError("Could not bring the TTS containers back up after switching "
                           f"projects: {result.stderr.decode(errors='replace').strip()}")


def switch_to(project_dir, restart: bool = True) -> dict:
    """Repoint the mounts at `project_dir` and rebind the containers.

    `restart=False` is for migration, which repoints while the containers are
    already down, and for tests.
    """
    targets = repoint(project_dir)
    if restart:
        recreate_containers()
    return targets

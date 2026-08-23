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


def _compose(*args, timeout: int) -> subprocess.CompletedProcess:
    env = {**os.environ, "COMPOSE_PROFILES": "vc"}
    return subprocess.run(["podman-compose", *args], cwd=str(TTS_ROOT), env=env,
                          capture_output=True, timeout=timeout)


def stop_containers(timeout: int = 90) -> None:
    """Take both services down.

    Call this BEFORE moving anything they have mounted. Renaming a live
    bind-mount source out from under a running container wedged podman on a
    real migration: `podman stop` deadlocked in futex_wait and never
    returned, holding podman's own lock, so every subsequent podman command
    on the machine hung too. The containers kept serving the OLD directory
    and nothing said so.

    A failure here is fatal on purpose. The alternative is proceeding to move
    gigabytes out from under something still holding them.
    """
    result = _compose("down", timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError("Could not stop the TTS containers: "
                           + result.stderr.decode(errors="replace").strip())


def start_containers(timeout: int = 120) -> None:
    result = _compose("up", "-d", *COMPOSE_SERVICES, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError("Could not bring the TTS containers back up: "
                           + result.stderr.decode(errors="replace").strip())


def recreate_containers(timeout: int = 120) -> None:
    """down + up so the new symlink targets are actually bound."""
    stop_containers(timeout=min(timeout, 90))
    start_containers(timeout=timeout)


def verify_bound(project_dir, expected: int = None) -> dict:
    """Whether the TTS server is actually serving THIS project's voices.

    Asks the server rather than podman, deliberately: `podman inspect`
    records the symlink path either way, so it cannot tell a rebound
    container from a stale one, and it hangs when podman is wedged -- which
    is exactly the situation this has to diagnose. The server's registry is a
    live scan of whatever it has mounted, so its count IS the answer.

    Reported, never fixed automatically: a mismatch means containers still
    holding the previous project, and the remedy (recreate them) is the same
    operation that just failed.
    """
    import tts
    voices_root = Path(project_dir) / projects.VOICES_DIR
    on_disk = expected if expected is not None else sum(1 for _ in voices_root.rglob("*.wav"))
    try:
        serving = len(tts.list_voices())
    except Exception as e:                     # unreachable is a different problem
        return {"bound": None, "on_disk": on_disk, "serving": None, "error": str(e)}
    return {"bound": serving == on_disk, "on_disk": on_disk, "serving": serving,
            "detail": None if serving == on_disk else
                      f"the TTS server is serving {serving} voice(s) but this project has "
                      f"{on_disk} -- the containers are still bound to the previous project. "
                      f"Load the project again to recreate them."}


def switch_to(project_dir, restart: bool = True) -> dict:
    """Repoint the mounts at `project_dir` and rebind the containers.

    `restart=False` is for migration, which stops the containers itself
    before it starts moving files, and for tests.
    """
    targets = repoint(project_dir)
    if restart:
        recreate_containers()
    return targets

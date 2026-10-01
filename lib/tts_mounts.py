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
# The audiobook's own LLM workers, one Gemma per GPU (2026-10-01). Same compose
# project, so a project switch's `down` stops them too -- start_containers must
# bring them back, or every text stage fails with connection refused after a
# switch. Kept apart from COMPOSE_SERVICES because the TTS-only paths (the
# force-stop button, the voice-count check) must not touch them.
LLM_SERVICES = ["llm-4070", "llm-r9700"]
ALL_SERVICES = COMPOSE_SERVICES + LLM_SERVICES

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


def compose_project() -> str:
    """Compose names its project after the directory holding the file."""
    return TTS_ROOT.name


def service_of(container: str) -> str | None:
    """The compose service a container belongs to, under either podman-compose
    naming convention (`ai-tts_seed-vc_1` or `ai-tts-seed-vc-1`), or None.

    Matched against the known services, longest first, rather than by
    splitting on separators: service names contain dashes themselves.
    """
    prefix = compose_project()
    for service in sorted(ALL_SERVICES, key=len, reverse=True):
        for sep in ("_", "-"):
            head = f"{prefix}{sep}{service}{sep}"
            if container.startswith(head) and container[len(head):].isdigit():
                return service
    return None


def project_containers(running_only: bool = False, timeout: int = 20) -> list | None:
    """Containers compose created for this project, found by LABEL.

    By label and not by name, because podman-compose's naming convention
    changed and BOTH forms can exist at once. Found live: an
    `ai-tts-seed-vc-1` (dashes) created by one version sat holding port 8091
    while an `ai-tts_seed-vc_1` (underscores) created by another could never
    start. `podman-compose down` saw only its own convention, so the stale
    one survived every restart -- still bind-mounted to the pre-migration
    voices directory, two days after the migration.

    Returns None when podman itself could not be asked, which is different
    from "there are none": podman deadlocks under exactly the conditions this
    is used to diagnose, and reporting an empty list then would be a lie.
    """
    args = ["podman", "ps", "--format", "{{.Names}}",
            "--filter", f"label=com.docker.compose.project={compose_project()}"]
    if not running_only:
        args.insert(2, "-a")
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.decode(errors="replace").split("\n") if line.strip()]


def stop_containers(timeout: int = 90) -> None:
    """Take every container in this compose project down.

    Call this BEFORE moving anything they have mounted. Renaming a live
    bind-mount source out from under a running container wedged podman on a
    real migration: `podman stop` deadlocked in futex_wait and never
    returned, holding podman's own lock, so every subsequent podman command
    on the machine hung too. The containers kept serving the OLD directory
    and nothing said so.

    `compose down` alone is not enough -- see project_containers. Anything it
    leaves running is stopped by name, and still being up after that is
    fatal: the alternative is moving gigabytes out from under something that
    still holds them.
    """
    result = _compose("down", timeout=timeout)
    compose_failed = result.returncode != 0

    stray = project_containers(running_only=True)
    if stray:
        for name in stray:
            try:
                subprocess.run(["podman", "stop", "-t", "10", name],
                               capture_output=True, timeout=timeout)
            except (subprocess.TimeoutExpired, OSError):
                pass
        stray = project_containers(running_only=True)
    if stray:
        raise RuntimeError(
            f"These containers are still running after compose down: {', '.join(stray)}. "
            f"They are in the {compose_project()} compose project but compose does not see "
            f"them -- usually two podman-compose naming conventions in one project. Remove "
            f"the stale one (`podman rm -f <name>`) before switching projects."
        )
    if compose_failed and stray is None:
        raise RuntimeError("Could not stop the TTS containers, and podman could not be asked "
                           "what is still running: "
                           + result.stderr.decode(errors="replace").strip())


def start_containers(timeout: int = 120) -> None:
    result = _compose("up", "-d", *ALL_SERVICES, timeout=timeout)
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
    result = {"bound": serving == on_disk, "on_disk": on_disk, "serving": serving,
              "detail": None if serving == on_disk else
                        f"the TTS server is serving {serving} voice(s) but this project has "
                        f"{on_disk} -- the containers are still bound to the previous project. "
                        f"Load the project again to recreate them."}
    # seed-vc has no voice-list API to count, so the count above cannot speak
    # for it -- and seed-vc is exactly where the stale container was found.
    # What CAN be checked is that no service has two containers: a duplicate
    # means one of them predates the current mounts. Per SERVICE, not a total
    # against the service count -- that broke the day the project gained
    # services (the LLM workers) and read a healthy stack as a duplicate.
    containers = project_containers()
    by_service = {}
    for name in containers or []:
        by_service.setdefault(service_of(name), []).append(name)
    duplicated = [n for svc, names in by_service.items() if svc and len(names) > 1 for n in names]
    if duplicated:
        result["stray"] = duplicated
        result["detail"] = ((result["detail"] + " ") if result["detail"] else "") + (
            f"the {compose_project()} compose project has two containers for one service "
            f"({', '.join(duplicated)}) -- a duplicate under "
            f"the other podman-compose naming convention, which compose cannot see. The older "
            f"one still holds its original mounts.")
        result["bound"] = False
    return result


def switch_to(project_dir, restart: bool = True) -> dict:
    """Repoint the mounts at `project_dir` and rebind the containers.

    `restart=False` is for migration, which stops the containers itself
    before it starts moving files, and for tests.
    """
    targets = repoint(project_dir)
    if restart:
        recreate_containers()
    return targets

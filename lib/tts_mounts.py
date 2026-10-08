"""Point the TTS containers at the active project's folders.

`ai-tts/docker-compose.yaml` bind-mounts `./voices` and `./output` (Qwen3-TTS,
seed-vc) and `./breeze-voices` and `./breeze-output` (Breeze TTS 2). All four
are SYMLINKS into the loaded project, one pair per audio backend (see
lib/audio_backend.py):

    ai-tts/voices         ->  <project>/Data/TTS_Data/Qwen/Voices
    ai-tts/output         ->  <project>/Data/TTS_Data/Qwen/Clips
    ai-tts/breeze-voices  ->  <project>/Data/TTS_Data/Breeze2/Voices
    ai-tts/breeze-output  ->  <project>/Data/TTS_Data/Breeze2/Clips

(projects.voices_dir / audio_dir; a project not yet in the book layout has
them at <project>/<backend>/{voices,audio} until it moves.)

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
  * The app itself does NOT go through the links: it reads and writes the
    project's folders directly (audio_backend.mount_root). Same files -- a
    project becomes the loaded one only after its links point at it.

Only where this app manages a stack (projects.stack_root(): AUDIOBOOK_TTS_ROOT
or `tts_root` in web/config.json). Without one there are no links.

Who runs the compose commands:
  * AUDIOBOOK_CONTROLLER set (the server in its container): the desktop app's
    controller (desktop/src/controller.js), over a unix socket -- it answers
    for one compose project and a few verbs, where the Podman socket handed
    over every container of the user.
  * else a stack folder: podman-compose, run here (./run.sh on the host).
  * else neither: switch_to only prepares the project's folders, and the
    container operations raise NoStackError.
With the controller and no links, the servers mount the books folder once and
each request names its project (servers/*/server/project_roots.py), so a
project load only starts and stops services -- nothing is remounted.

seed-vc is profile-gated in that compose file, so COMPOSE_PROFILES=vc is
required on both `down` and `up` -- without it compose cannot see the service
and skips it silently, then fails to remove the pod because a container it
does not know about is still running.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path

import audio_backend
import cards
import projects

# The managed stack's folder, or None (see the module docstring).
TTS_ROOT = audio_backend.TTS_ROOT
# The desktop app's container controller: unix:///path/to.sock or http://host:port.
CONTROLLER = (os.environ.get("AUDIOBOOK_CONTROLLER") or "").strip() or None


class NoStackError(RuntimeError):
    """A container operation asked of an install that manages no stack."""


def manages_containers() -> bool:
    return CONTROLLER is not None or TTS_ROOT is not None


def _root() -> Path:
    if TTS_ROOT is None:
        raise NoStackError("This install manages no model-server stack (set tts_root in web/config.json "
                           "or AUDIOBOOK_TTS_ROOT), so it cannot start, stop or recreate the model servers.")
    return TTS_ROOT


def _controller(method: str, path: str, payload: dict = None, timeout: float = 30) -> dict:
    """One request to the desktop app's controller. RuntimeError when it does
    not answer -- the app is not running, or this is not its container."""
    import httpx
    if CONTROLLER.startswith("unix://"):
        client = httpx.Client(transport=httpx.HTTPTransport(uds=CONTROLLER[len("unix://"):]),
                              base_url="http://controller", timeout=timeout)
    else:
        client = httpx.Client(base_url=CONTROLLER, timeout=timeout)
    try:
        with client:
            response = client.request(method, path, json=payload)
    except httpx.HTTPError as e:
        raise RuntimeError(f"The desktop app's container controller did not answer ({e}) -- the model "
                           f"servers are started and stopped by the Audiobook Studio app; is it running?")
    try:
        body = response.json()
    except ValueError:
        body = {"error": response.text}
    if response.status_code >= 400:
        raise RuntimeError(f"The container controller refused {path}: {body.get('error')}")
    return body


def _via_controller(args: tuple, timeout: int) -> subprocess.CompletedProcess:
    """A compose command line, as the controller's verbs."""
    verb, rest = args[0], args[1:]
    flags = {a for a in rest if a.startswith("-")}
    services = [a for a in rest if not a.startswith("-")]
    unknown = flags - {"-d", "--force-recreate", "--no-deps"}
    if verb not in ("up", "stop", "down") or unknown:
        raise ValueError(f"The container controller has no equivalent of compose {' '.join(args)}")
    body = _controller("POST", "/compose", {"verb": verb, "services": services, "no_deps": "--no-deps" in flags,
                                            "force_recreate": "--force-recreate" in flags, "timeout_s": timeout},
                       timeout=timeout + 30)
    code = body.get("code")
    return subprocess.CompletedProcess(["compose", *args], 1 if code is None else code,
                                       (body.get("stdout") or "").encode(), (body.get("output") or "").encode())


def container_action(action: str, name: str, timeout: int = 60) -> None:
    """Stop or restart one container of this project, by name."""
    if CONTROLLER is not None:
        body = _controller("POST", "/container", {"action": action, "name": name}, timeout=timeout + 30)
        if body.get("code") != 0:
            raise RuntimeError(f"Could not {action} {name}: {(body.get('output') or '').strip()}")
        return
    args = ["podman", "stop", "-t", "10", name] if action == "stop" else ["podman", "restart", name]
    result = subprocess.run(args, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"Could not {action} {name}: {result.stderr.decode(errors='replace').strip()}")


# The services come from the install (lib/cards.py; on the development machine
# the 4070's qwen3-tts and seed-vc, llm-4070 and llm-r9700, and the R9700's
# -amd twins and both Breeze servers).
#
# COMPOSE_SERVICES: the always-on audio servers -- the Qwen primary and the
# seed-vc on its card (or the first seed-vc). The voice-count check and the
# force-stop button work on these.
_PRIMARY = next(iter(cards.of("tts")), None)
_SEED_VC = (next((e for e in cards.of("seed_vc") if _PRIMARY and e["card"] == _PRIMARY["card"]), None)
            or next(iter(cards.of("seed_vc")), None))
COMPOSE_SERVICES = [e["service"] for e in (_PRIMARY, _SEED_VC) if e]
# The audiobook's own LLM workers, one Gemma per GPU (2026-10-01). Same compose
# project, so a project switch's `down` stops them too -- start_containers must
# bring them back, or every text stage fails with connection refused after a
# switch. Kept apart from COMPOSE_SERVICES because the TTS-only paths (the
# force-stop button, the voice-count check) must not touch them.
LLM_SERVICES = cards.service_names("llm")
ALL_SERVICES = COMPOSE_SERVICES + LLM_SERVICES
# The other audio servers (on the development machine the R9700's, compose
# profile "amd") are on demand, not always on: idle they still hold ~1.6 GB of
# the R9700 and keep it busy, which costs the card's other users. A Qwen extra
# takes narration batches when listed in endpoints.json (narration.tts_pool).
# Their profiles are in _compose's COMPOSE_PROFILES so a project switch's `down`
# REMOVES them -- left merely stopped, a later start would revive the previous
# project's mounts -- and recreate_containers brings back the ones that were
# running. Breeze TTS 2 is on demand the same way: up only for a project
# switched to it.
BREEZE_SERVICES = cards.service_names("breeze")
EXTRA_TTS_SERVICES = [s for s in cards.service_names("tts", "seed_vc") if s not in COMPOSE_SERVICES] + BREEZE_SERVICES
KNOWN_SERVICES = ALL_SERVICES + EXTRA_TTS_SERVICES

# link name under TTS_ROOT -> (backend, subfolder of that backend's tree)
LINKS = {name: (backend, sub) for name, (backend, sub, _) in audio_backend.LINKS.items()}


def link_path(name: str) -> Path:
    return _root() / name


def current_targets() -> dict:
    """{link name: resolved target or None}. A plain directory (the
    pre-migration state) reports its own path, which is how `switch_to`
    knows it is about to replace real data rather than a link."""
    out = {}
    if TTS_ROOT is None:
        return out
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
    """Point every link at `project_dir`, without touching the containers.

    Refuses to replace a real directory: that is un-migrated data, and
    turning it into a symlink would orphan every voice under it with nothing
    reporting why. Migration moves it first, then calls this.
    """
    project_dir = Path(project_dir)
    if not projects.is_project(project_dir):
        raise ValueError(f"{project_dir} is not a project (no {projects.MANIFEST_SUFFIX} manifest).")
    for name in LINKS:
        target = audio_backend._project_folder(project_dir, name)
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


_SCOPE = {"checked": False, "prefix": []}


def _scope_prefix() -> list:
    """Run podman in its own transient systemd scope when there is a user
    systemd to ask.

    Rootless podman leaves each container's conmon and rootlessport in the
    CALLER's cgroup. Started from this app, they died with it: the containers
    kept running but their ports stopped forwarding, so every service looked
    down while `podman ps` said Up (found 2026-10-01, after an editor session
    that had started them ended). A scope of their own outlives the caller.
    Checked once; without a user bus it falls back to running podman directly.
    """
    if not _SCOPE["checked"]:
        _SCOPE["checked"] = True
        if shutil.which("systemd-run"):
            try:
                probe = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "true"],
                                       capture_output=True, timeout=15)
                if probe.returncode == 0:
                    _SCOPE["prefix"] = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
            except (subprocess.TimeoutExpired, OSError):
                pass
    return list(_SCOPE["prefix"])


def _compose(*args, timeout: int) -> subprocess.CompletedProcess:
    if CONTROLLER is not None:
        return _via_controller(args, timeout)
    # Every profile, so `down` sees -- and removes -- every on-demand service.
    env = {**os.environ, "COMPOSE_PROFILES": "vc,amd,breeze,breeze-amd"}
    return subprocess.run([*_scope_prefix(), "podman-compose", *args], cwd=str(_root()), env=env,
                          capture_output=True, timeout=timeout)


_PROJECT_NAME = {}


def compose_project() -> str:
    """The compose project's name: the controller's, else the stack folder's
    (compose names a project after the directory holding the file)."""
    if CONTROLLER is not None:
        if "name" not in _PROJECT_NAME:
            _PROJECT_NAME["name"] = _controller("GET", "/status")["project"]
        return _PROJECT_NAME["name"]
    return _root().name


def service_of(container: str) -> str | None:
    """The compose service a container belongs to, under either podman-compose
    naming convention (`ai-tts_seed-vc_1` or `ai-tts-seed-vc-1`), or None.

    Matched against the known services, longest first, rather than by
    splitting on separators: service names contain dashes themselves.
    """
    if not manages_containers():
        return None
    if container in KNOWN_SERVICES:          # an install names each container after its service
        return container
    prefix = compose_project()
    for service in sorted(KNOWN_SERVICES, key=len, reverse=True):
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
    if not manages_containers():
        return []                  # no stack, so certainly no containers of it
    if CONTROLLER is not None:
        try:
            body = _controller("GET", "/containers" + ("?running=1" if running_only else ""), timeout=timeout + 10)
        except RuntimeError:
            return None
        return body.get("containers") if body.get("ok") else None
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
                container_action("stop", name, timeout=timeout)
            except (RuntimeError, subprocess.TimeoutExpired, OSError):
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


def start_containers(timeout: int = 120, extra: list = ()) -> None:
    """Bring the always-on services up, plus `extra` (on-demand ones)."""
    result = _compose("up", "-d", *ALL_SERVICES, *extra, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError("Could not bring the TTS containers back up: "
                           + result.stderr.decode(errors="replace").strip())


def recreate_services(services: list, timeout: int = 180) -> None:
    """Recreate just these services, e.g. after their preset file changed.
    Recreate rather than `podman restart`: a restart reuses the container's
    old conmon/rootlessport, which is how a port went dead before."""
    unknown = [s for s in services if s not in KNOWN_SERVICES]
    if unknown:
        raise ValueError(f"Not services of {compose_project()}: {', '.join(unknown)}")
    result = _compose("up", "-d", "--force-recreate", "--no-deps", *services, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"Could not recreate {', '.join(services)}: "
                           + result.stderr.decode(errors="replace").strip())


def start_services(services: list, timeout: int = 180) -> None:
    """Start these services (creating them if needed), leaving others alone."""
    result = _compose("up", "-d", "--no-deps", *services, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"Could not start {', '.join(services)}: "
                           + result.stderr.decode(errors="replace").strip())


def stop_all(timeout: int = 120) -> None:
    """Stop every model server of this compose project, every profile
    included. For the desktop app quitting: stopped, not removed -- the next
    start rebinds them anyway (server._start_model_servers)."""
    result = _compose("stop", timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError("Could not stop the model servers: " + result.stderr.decode(errors="replace").strip())


def stop_services(services: list, timeout: int = 90) -> None:
    """Stop these services' containers. Stopped, not removed: a stopped
    container keeps the mounts it was created with, which is fine because a
    project switch removes and recreates every container anyway."""
    result = _compose("stop", *services, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"Could not stop {', '.join(services)}: "
                           + result.stderr.decode(errors="replace").strip())


def recreate_containers(timeout: int = 120, extra: list = None, stop: list = ()) -> None:
    """down + up so the new symlink targets are actually bound.

    `extra`: the on-demand servers to bring up -- the loaded project's audio
    setup says which. None keeps whichever were running before, so the
    switch does not silently take a card out of narration. `stop`: services
    the setup has switched off, stopped again once everything is up.
    """
    if extra is None:
        running = {service_of(c) for c in (project_containers(running_only=True) or [])}
        extra = [s for s in EXTRA_TTS_SERVICES if s in running]
    stop_containers(timeout=min(timeout, 90))
    start_containers(timeout=timeout, extra=[s for s in extra if s not in ALL_SERVICES])
    to_stop = [s for s in stop if s in ALL_SERVICES]
    if to_stop:
        stop_services(to_stop)


def apply_services(extra: list = None, stop: list = (), recreate: list = ()) -> None:
    """The project's services up and the rest stopped: for servers that mount
    the books folder once (no links to rebind), so nothing is recreated except
    `recreate` -- the LLM workers whose preset the project changed (llama.cpp
    reads its preset only when it starts; with links every container was
    recreated anyway, which is how that used to happen).

    Stops first, so a card's memory is free before the other backend's server
    loads onto it. `extra` None keeps whichever on-demand servers run now."""
    running = {service_of(c) for c in (project_containers(running_only=True) or [])}
    if extra is None:
        extra = [s for s in EXTRA_TTS_SERVICES if s in running]
    to_stop = [s for s in stop if s in running]
    if to_stop:
        stop_services(to_stop)
    wanted = [s for s in ALL_SERVICES + [e for e in extra if e not in ALL_SERVICES] if s not in stop]
    fresh = [s for s in wanted if s in recreate]
    if fresh:
        recreate_services(fresh)
    start_services([s for s in wanted if s not in fresh])


BOUND_WAIT = 60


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
    import breeze_tts
    import tts
    # The tree of the backend whose servers are running (audio_setup stops the
    # other's), asked of that backend's server.
    import endpoints
    import workers
    backend = audio_backend.active(project_dir)
    voices_root = projects.voices_dir(project_dir, backend)
    on_disk = expected if expected is not None else sum(1 for _ in voices_root.rglob("*.wav"))
    if workers.for_url(endpoints.base_url("breeze" if backend == "breeze" else "tts")):
        # The server asked would be a worker's: its mirror holds copies of what
        # requests needed, not the project, so its count says nothing (and a
        # project it was never sent is a 400). Each request names its project.
        return {"bound": None, "on_disk": on_disk, "serving": None, "skipped": "a worker's server"}
    # A server the load has just started is not listening yet: give it a
    # minute before calling it unreachable (with links, the recreate waited).
    deadline = time.monotonic() + (BOUND_WAIT if manages_containers() else 0)
    while True:
        try:
            serving = len(breeze_tts.list_voices() if backend == "breeze" else tts.list_voices())
            break
        except Exception as e:                 # unreachable is a different problem
            if time.monotonic() >= deadline:
                return {"bound": None, "on_disk": on_disk, "serving": None, "error": str(e)}
            time.sleep(2)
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


def switch_to(project_dir, restart: bool = True, extra: list = None, stop: list = (), recreate: list = ()) -> dict:
    """Repoint the mounts at `project_dir` and rebind the containers.

    A project not yet in the book layout is moved into it first (a pre-split
    one through the backend layout on the way) -- with the containers DOWN,
    because one of them may have exactly those folders mounted (it is the
    loaded project when it is loaded again), and renaming a live bind-mount
    source wedged podman.

    `restart=False` is for migration, which stops the containers itself
    before it starts moving files, and for tests. `extra`/`stop`: see
    recreate_containers. `recreate`: services whose files changed (apply_services;
    with links every container is recreated anyway).
    """
    project_dir = Path(project_dir)
    links = TTS_ROOT is not None   # servers bound to ONE project's folders, through links
    if not manages_containers():
        restart = False            # nothing is mounted, so nothing to stop or rebind
    if projects.legacy_audio_layout(project_dir) or projects.book_layout_moves(project_dir):
        # Only a server bound to THIS project's folders holds what moves; one
        # that mounts the books folder has nothing renamed out from under it.
        if restart and links:
            if extra is None:
                running = {service_of(c) for c in (project_containers(running_only=True) or [])}
                extra = [s for s in EXTRA_TTS_SERVICES if s in running]
            stop_containers()
        if projects.legacy_audio_layout(project_dir):
            projects.move_to_backend_layout(project_dir)
        projects.move_to_book_layout(project_dir)
    projects.ensure_backend_dirs(project_dir)
    if not links:
        if restart:
            apply_services(extra=extra, stop=stop, recreate=recreate)
        return {}
    targets = repoint(project_dir)
    if restart:
        recreate_containers(extra=extra, stop=stop)
    return targets

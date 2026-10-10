"""Automatically loaded only in aggregate-runner children via PYTHONPATH."""
import os
import sys
from pathlib import Path
from importlib.machinery import PathFinder


def _audit(event, args):
    # TestClient uses ASGI in memory. Selected Python fixtures need no sockets,
    # including loopback: a live worker can be running there too.
    blocked = event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}
    if event == "subprocess.Popen":
        executable = Path(os.fsdecode(args[0]))
        if executable.is_absolute() and executable.name in {"docker", "podman", "docker-compose", "podman-compose"}:
            allowed = (Path(os.environ["HARDENING_FAKE_ENGINES"]),
                       Path(os.environ["HARDENING_TEMP_ROOT"]) / "bin")
            blocked = not any(executable.is_relative_to(root) for root in allowed)
    if blocked:
        message = f"hardening isolation blocked {event}\n"
        with open(os.environ["HARDENING_VIOLATIONS"], "a") as log:
            log.write(message)
        raise RuntimeError(message.strip())


if os.environ.get("HARDENING_ISOLATED") == "1":
    sys.addaudithook(_audit)

    # Some C0 API fixtures finish real in-process jobs. Their completion callback
    # otherwise tries to unload every model server, even after the job succeeds.
    # Load jobs only when the test imports it (after its own env overrides).
    class _JobsLoader:
        def __init__(self, original):
            self.original = original

        def create_module(self, spec):
            return self.original.create_module(spec)

        def exec_module(self, module):
            self.original.exec_module(module)
            module._release_gpu_when_idle = lambda: None

    class _JobsFinder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "jobs":
                spec = PathFinder.find_spec(fullname, path)
                if spec is not None:
                    spec.loader = _JobsLoader(spec.loader)
                return spec
            return None

    sys.meta_path.insert(0, _JobsFinder())
    sys._hardening_guard = True

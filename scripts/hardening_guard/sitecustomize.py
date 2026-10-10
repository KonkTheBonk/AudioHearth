"""Automatically loaded only in aggregate-runner children via PYTHONPATH."""
import os
import sys
from pathlib import Path
from importlib.machinery import PathFinder


# Explicitly registered, currently open listeners created by a fixture itself.
# Register the socket object, not a port that could later belong to a real service.
_fixture_listeners = set()


def _fixture_address(address):
    for listener in tuple(_fixture_listeners):
        try:
            bound = listener.getsockname()
            if bound[0] == "127.0.0.1" and tuple(address) == bound:
                return True
        except OSError:
            pass  # A closed fixture never authorizes a reused port.
    return False


def _audit(event, args):
    # Default deny includes loopback: a live worker can be running there too.
    # H5 registers its own ephemeral listener for the real desktop HTTP probe.
    blocked = event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}
    if event == "socket.connect":
        blocked = not _fixture_address(args[1])
    elif event == "socket.getaddrinfo":
        blocked = not _fixture_address(args[:2])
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
    sys._hardening_fixture_listeners = _fixture_listeners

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

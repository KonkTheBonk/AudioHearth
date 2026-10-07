"""The path allowlist applies when the app is exposed, and not otherwise.

    .venv/bin/python tests/test_path_allowlist.py

The allowlist was the one control in access.py that was always on, while
every other one there is off by default "so a purely local run behaves
exactly as before". Locally it protected nothing -- whoever can reach the
port can already edit web/config.json in a text editor -- and it cost
something real: the roots are derived from wherever the CURRENTLY loaded
project sits, so a project kept beside the projects root rather than inside
it became unreachable by the folder picker AND undiscoverable by the project
list, with no way out of either from the UI.

What must not regress is the other half: the moment a password, a link token
or read-only mode is configured, someone who is not at this machine can reach
the app, and then the allowlist is the thing stopping them walking the disk.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

import access  # noqa: E402

EXPOSURE_FLAGS = ("READ_ONLY", "PASSWORD", "LINK_TOKEN")


class exposed:
    """Turn one exposure control on, with a fixed allowlist, then put
    everything back. The constants are read at import, so they are set
    directly rather than through the environment."""

    def __init__(self, attribute: str, roots: str = None):
        self.attribute, self.roots = attribute, roots

    def __enter__(self):
        self.saved = {name: getattr(access, name) for name in EXPOSURE_FLAGS}
        self.saved_env = os.environ.get("AUDIOBOOK_ALLOWED_ROOTS")
        for name in EXPOSURE_FLAGS:
            setattr(access, name, False if name == "READ_ONLY" else None)
        setattr(access, self.attribute, True if self.attribute == "READ_ONLY" else "secret")
        if self.roots:
            os.environ["AUDIOBOOK_ALLOWED_ROOTS"] = self.roots
        return self

    def __exit__(self, *exc):
        for name, value in self.saved.items():
            setattr(access, name, value)
        if self.saved_env is None:
            os.environ.pop("AUDIOBOOK_ALLOWED_ROOTS", None)
        else:
            os.environ["AUDIOBOOK_ALLOWED_ROOTS"] = self.saved_env
        return False


def test_a_local_run_can_open_any_directory():
    """The point of the change: a project kept outside the projects root is
    reachable, without anyone having to name it in an env var first."""
    assert not access.path_restricted(), "the test suite itself must run unexposed"
    with tempfile.TemporaryDirectory() as tmp:
        somewhere = Path(tmp) / "a library" / "Some Book"
        somewhere.mkdir(parents=True)
        assert access.check_path(str(somewhere), "path") == str(somewhere)
    assert access.check_path("/", "path") == "/"


def test_each_exposure_control_restores_the_allowlist():
    """Any one of them means someone off-machine can reach the app."""
    with tempfile.TemporaryDirectory() as tmp:
        allowed = Path(tmp) / "allowed"
        allowed.mkdir()
        outside = Path(tmp) / "outside"
        outside.mkdir()
        for flag in EXPOSURE_FLAGS:
            with exposed(flag, roots=str(allowed)):
                assert access.path_restricted(), f"{flag} did not restrict paths"
                assert access.check_path(str(allowed / "x"), "path") == str(allowed / "x")
                try:
                    access.check_path(str(outside), "path")
                except ValueError:
                    continue
                raise AssertionError(f"{flag}: a path outside the allowlist was accepted")


def test_a_local_run_can_opt_back_in():
    """For someone who wants the old behaviour without exposing anything."""
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AUDIOBOOK_RESTRICT_PATHS"] = "1"
        os.environ["AUDIOBOOK_ALLOWED_ROOTS"] = tmp
        try:
            assert access.path_restricted()
            try:
                access.check_path("/etc", "path")
            except ValueError:
                pass
            else:
                raise AssertionError("opt-in restriction did not apply")
        finally:
            os.environ.pop("AUDIOBOOK_RESTRICT_PATHS", None)
            os.environ.pop("AUDIOBOOK_ALLOWED_ROOTS", None)
    assert not access.path_restricted()


def test_traversal_and_symlinks_are_still_caught_when_restricted():
    """Resolution happens before comparison, so neither `..` nor a symlink
    pointing out of the tree gets through."""
    with tempfile.TemporaryDirectory() as tmp:
        allowed = Path(tmp) / "allowed"
        allowed.mkdir()
        outside = Path(tmp) / "outside"
        outside.mkdir()
        (allowed / "escape").symlink_to(outside)
        with exposed("PASSWORD", roots=str(allowed)):
            for attempt in (f"{allowed}/../outside", str(allowed / "escape")):
                try:
                    access.check_path(attempt, "path")
                except ValueError:
                    continue
                raise AssertionError(f"escaped the allowlist via {attempt}")


def test_normalisation_applies_in_both_modes():
    """Only the allowlist half is conditional -- a relative or empty path is
    still refused, and the returned path is still resolved."""
    for check in (lambda: None, lambda: exposed("PASSWORD").__enter__()):
        context = check()
        try:
            for bad in ("", "   ", "relative/path", "./x"):
                try:
                    access.check_path(bad, "path")
                except ValueError:
                    continue
                raise AssertionError(f"accepted {bad!r}")
        finally:
            if context is not None:
                context.__exit__()


def test_browse_roots_never_exceed_the_allowlist_when_restricted():
    """The picker's starting points are offered by the server, so they are
    the other place a restricted instance could leak a path."""
    with tempfile.TemporaryDirectory() as tmp:
        allowed = Path(tmp) / "allowed"
        allowed.mkdir()
        with exposed("LINK_TOKEN", roots=str(allowed)):
            assert access.browse_roots() == [str(allowed)]
    roots = access.browse_roots()
    assert "/" in roots, "an unexposed run should be able to reach the filesystem root"
    assert all(Path(r).is_dir() for r in roots), roots


def test_in_the_container_only_shared_folders_are_accepted():
    """AUDIOBOOK_HOST_ROOTS (set by compose.studio.yaml): a folder outside the
    host's shared mounts is the container's own filesystem -- an archive or a
    project written there reported success and vanished at the next `down`.
    Refused even on a local run, and the picker offers only the shared roots."""
    shared, outside = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
    saved = os.environ.get("AUDIOBOOK_HOST_ROOTS")
    os.environ["AUDIOBOOK_HOST_ROOTS"] = f"{shared}:/nonexistent-root"
    try:
        assert not access.path_restricted()
        assert access.check_path(str(shared / "Book"), "dest") == str((shared / "Book").resolve())
        try:
            access.check_path(str(outside / "Zenith.tar"), "dest")
            raise AssertionError("a folder the container does not share was accepted")
        except ValueError as e:
            assert "not a folder the Studio container shares" in str(e), e
        assert access.browse_roots() == [str(shared.resolve())], access.browse_roots()
    finally:
        if saved is None:
            os.environ.pop("AUDIOBOOK_HOST_ROOTS", None)
        else:
            os.environ["AUDIOBOOK_HOST_ROOTS"] = saved


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

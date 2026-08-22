"""Detect when the running process is older than the code on disk.

Python loads a module once. Editing a .py afterwards changes nothing about the
process already running it, and there is no signal anywhere that the two have
diverged -- the app keeps serving happily from the version it started with.

Found live, and the shape of it is the point: a fix landed on disk while a
multi-hour job was running, so the job silently ran the old code. Nothing was
corrupted that time, because the changed part was a diagnostic. The same
ordering with a behavioural fix produces a run that looks clean, reports
nothing, and is wrong -- and the person who has to notice is the user, who has
no way to see that the file they just watched change is not the file executing.

Deliberately not an autoreloader. `uvicorn --reload` restarts the process on
every save, which would kill exactly the long job this is meant to protect.
Reporting the divergence and leaving the restart to a human is the safe half.

Content-addressed, not mtime-addressed: `touch`, a `git checkout` that restores
identical bytes, or a formatter that rewrites a file unchanged must not raise a
false alarm, because an alarm that cries wolf during normal work is one nobody
reads. mtime and size are still used as a cheap pre-filter so the common case
(nothing changed) costs a stat per file rather than a hash.
"""
import hashlib
from pathlib import Path

SKIP_DIRS = {"__pycache__", ".venv", ".git", "node_modules", "local", "tests"}


def _iter_sources(roots):
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
                continue
            yield path


def _fingerprint(path: Path):
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(roots) -> dict:
    """Record every source file as it is right now. Call once at startup,
    before anything has had a chance to edit them."""
    out = {}
    for path in _iter_sources([Path(r) for r in roots]):
        try:
            out[str(path)] = {"fingerprint": _fingerprint(path), "digest": _digest(path)}
        except OSError:
            continue
    return out


def changes_since(snap: dict, roots) -> list:
    """Files whose CONTENT differs from the snapshot. [] means the process is
    running exactly what is on disk.

    Returns [{"path", "kind"}] with kind in {"modified", "added", "removed"}.
    An added file matters as much as a modified one: a new module the running
    process has never imported is just as invisible as an edit it never saw.
    """
    changed, seen = [], set()
    for path in _iter_sources([Path(r) for r in roots]):
        key = str(path)
        seen.add(key)
        before = snap.get(key)
        if before is None:
            changed.append({"path": key, "kind": "added"})
            continue
        try:
            if _fingerprint(path) == before["fingerprint"]:
                continue  # cheap path: untouched
            if _digest(path) != before["digest"]:
                changed.append({"path": key, "kind": "modified"})
        except OSError:
            continue
    for key in snap:
        if key not in seen:
            changed.append({"path": key, "kind": "removed"})
    return sorted(changed, key=lambda c: c["path"])


def describe(changes: list, root: Path = None) -> str:
    """One line a human can act on, or "" when there is nothing to report."""
    if not changes:
        return ""
    def short(c):
        p = Path(c["path"])
        try:
            return str(p.relative_to(root)) if root else p.name
        except ValueError:
            return p.name
    names = [short(c) for c in changes[:6]]
    more = f" (+{len(changes) - 6} more)" if len(changes) > 6 else ""
    return (f"{len(changes)} source file(s) changed since this server started: "
            f"{', '.join(names)}{more}. The running process is still executing the "
            f"OLD code -- restart it to pick these up.")

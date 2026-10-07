"""A durable record of what went wrong, next to the project it went wrong in.

Every failure in this pipeline is currently reported to exactly one place: the
job's SSE history, which lives in memory and dies with the process. That is
fine while you are watching it and useless afterwards -- and afterwards is
when it matters, because the failures worth diagnosing are the ones that look
like something else at the time.

The case this was written for: DEFAULT_MODEL was left naming a preset the
router had been renamed away from. Every orphan-speaker inference then failed
on its own and reported "every retry returned an invalid response", so a
config error read as a model that could not make up its mind about labels as
easy as "woman". One line saying ModelNotServedError, kept on disk, would have
answered it immediately.

Deliberately not the `logging` module: this is a structured record a UI can
read back and a human can grep, not a debug stream. One JSON object per line,
appended, so a crash mid-write costs one line rather than the file.

**Nothing here may raise.** A logger that throws inside an exception handler
replaces a real error with its own, which is strictly worse than not logging.
Every entry point swallows its own failures.
"""
import json
import os
import traceback
from datetime import datetime, timezone
from pathlib import Path

import app_paths

LOG_DIR_NAME = "logs"
LOG_NAME = "errors.jsonl"

# Rotated rather than trimmed: a run that fails 3,000 times should not push the
# one entry explaining why out of the file. 10 MB is roughly 30-40k entries --
# comfortably more than a single bad run produces, so the cap is a backstop
# against an unattended loop rather than something normal use reaches.
MAX_BYTES = 10_000_000
KEEP_ROTATIONS = 3

# A stack trace is worth having and worth bounding -- the useful part is the
# last few frames, and an unbounded one turns a line-oriented file into a wall.
TRACEBACK_CHARS = 4000


def log_dir() -> Path:
    """The project's logs folder (projects.logs_dir -- `Data/Logs/` in the book
    layout), or the gitignored `local/` when no project is loaded.

    Imported lazily: `projects` reads config, and this module is imported from
    places that run before the app is wired up.
    """
    try:
        import projects

        active = projects.active_project()
        if active is not None:
            return projects.logs_dir(active)
    except Exception:
        pass
    # `local/` is gitignored, so a pre-project install still gets a log and it
    # still never lands in version control.
    return app_paths.state("local", LOG_DIR_NAME)


def log_path() -> Path:
    return log_dir() / LOG_NAME


def _rotate(path: Path) -> None:
    try:
        if not path.is_file() or path.stat().st_size < MAX_BYTES:
            return
    except OSError:
        return
    for index in range(KEEP_ROTATIONS - 1, 0, -1):
        older, newer = path.with_suffix(f".{index}.jsonl"), path.with_suffix(f".{index + 1}.jsonl")
        try:
            if older.is_file():
                older.replace(newer)
        except OSError:
            pass
    try:
        path.replace(path.with_suffix(".1.jsonl"))
    except OSError:
        pass


def record(kind: str, message: str, /, *, exc: BaseException = None, **context) -> None:
    """Append one failure. Never raises, whatever happens.

    `kind` groups them ("job", "orphan_speaker", "narration_chunk", ...) so the
    file can be filtered without parsing prose. `context` is whatever the
    caller knows that would shorten the diagnosis -- book, label, chunk index,
    model name.
    """
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": kind,
        "message": str(message),
    }
    if exc is not None:
        entry["error"] = f"{type(exc).__name__}: {exc}"
        try:
            entry["traceback"] = "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__))[-TRACEBACK_CHARS:]
        except Exception:
            pass
    for key, value in context.items():
        if value is None:
            continue
        # A context key may share a name with a field this function writes --
        # jobs.py passed kind=job.kind, and `kind` is this function's first
        # parameter. That was a TypeError at the CALL SITE, before this body
        # ran, so "never raises" could not hold; and had it got this far it
        # would have overwritten the entry's own `kind`, which is what the
        # file is grouped by. Positional-only parameters (the `/` above) fix
        # the first; prefixing a clashing key fixes the second.
        if key in entry:
            key = f"context_{key}"
        # Anything that does not survive a round trip is recorded as its repr
        # rather than dropped -- a lossy note beats a missing one.
        try:
            json.dumps(value)
            entry[key] = value
        except (TypeError, ValueError):
            entry[key] = repr(value)

    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate(path)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        # Logging must never be the reason a job dies. Losing the line is the
        # correct trade against replacing a real error with this one.
        pass


def recent(limit: int = 50, kind: str = None, path: Path = None) -> list:
    """The newest entries first. Returns [] rather than raising on anything."""
    path = path or log_path()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if kind and entry.get("kind") != kind:
            continue
        out.append(entry)
        if len(out) >= limit:
            break
    return out

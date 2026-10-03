"""Small shared file-IO primitives: crash-safe writes and per-path
in-process locking for read-modify-write critical sections. Single-process
deployment only (uvicorn is run with no --workers flag) -- an in-process
threading.Lock is sufficient; this would need real file locking (fcntl) if
this ever ran multi-process.
"""
import os
import tempfile
import threading
from pathlib import Path

_locks_guard = threading.Lock()
_path_locks: dict = {}


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write `text` to `path` such that a crash (including emergency_stop's
    os._exit(1)) never leaves a truncated/partial file on disk. Writes to a
    uniquely-named temp file in the same directory (same filesystem,
    required for os.replace to be atomic) then renames over the real path --
    a crash before the rename leaves the original untouched, a crash after
    leaves the new file complete.
    """
    path = Path(path)
    # The temp file is created in the destination directory (it has to be, for
    # os.replace to be atomic), so a missing directory fails here as a
    # FileNotFoundError naming the TEMP path -- an error that reads like a
    # vanished scratch file rather than a directory that was never created.
    # Live: a vault reset removed narration/, and the batch narration path
    # (unlike the single-chapter one) never recreated it, so every chapter
    # failed with "No such file or directory: .../narration/.Chapter Book 1
    # 19.manifest.json._l0px7hg.tmp".
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def path_lock(path: Path) -> threading.Lock:
    """Process-wide lock keyed by resolved file path -- serializes a read-
    modify-write critical section against the same file across concurrent
    request-handler threads and job threads (e.g. a voice-gen job's final
    seed write vs. a concurrent PATCH/merge on the same characters.json).
    Only needs to be held for the read+mutate+write itself, never across a
    slow network/LLM/TTS call.
    The lock is per process only: a second app instance on the same project
    is safe only because it stays read-only; anything that lets that instance
    write would need a cross-process lock.
    """
    resolved = Path(path).resolve()
    with _locks_guard:
        if resolved not in _path_locks:
            _path_locks[resolved] = threading.Lock()
        return _path_locks[resolved]

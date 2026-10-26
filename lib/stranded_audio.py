"""Rendered audio left under chapter labels the book no longer has (#53).

Unit labels are recomputed, never stored (CLAUDE.md): when the labelling
changes -- a volume removed, a series reset to one book -- everything rendered
under the old labels stays on disk, addressed by nothing, and every reader
skips it because readers are label-addressed. On one book that was 8.67 GB,
half the project, reported by nothing.

A REPORT and an explicit removal, never a sweeper: a label change can be
temporary (a volume mid-append, a split under review), and "not a live label"
is not "garbage" -- `_pooled`, the pooled render's staging folder, is empty
between runs and would have looked stranded. Folders starting with "_" or "."
are never listed. Skipped chapters' units count as live: skipping is undone
with one click, and their audio is still theirs.
"""
import shutil
from pathlib import Path

import series_migration

SUFFIXES = (".manifest.json", ".wav")


def _size_and_mtime(path: Path) -> tuple:
    files = [path] if path.is_file() else [p for p in path.rglob("*") if p.is_file()]
    size = mtime = 0
    for f in files:
        try:
            st = f.stat()
        except OSError:
            continue
        size += st.st_size
        mtime = max(mtime, st.st_mtime)
    return size, mtime


def _paths(vault_path: Path, book_name: str, live: set) -> dict:
    """{(backend, label): [paths]} of everything rendered under a label not in `live`."""
    found = {}
    for backend, narration, clips in series_migration.audio_trees_by_backend(vault_path, book_name):
        if clips.is_dir():
            for d in sorted(clips.iterdir()):
                if d.is_dir() and not d.name.startswith(("_", ".")) and d.name not in live:
                    found.setdefault((backend, d.name), []).append(d)
        if narration.is_dir():
            for f in sorted(narration.glob("Chapter *")):
                label = next((f.name[len("Chapter "):-len(s)] for s in SUFFIXES if f.name.endswith(s)), None)
                if label is not None and label not in live and f.is_file():
                    found.setdefault((backend, label), []).append(f)
    return found


def find(vault_path: Path, book_name: str, live: set) -> list:
    """[{"backend", "label", "files", "bytes", "modified"}], largest first.
    Nothing when there are no live labels to judge by (no chapter list yet)."""
    if not live:
        return []
    out = []
    for (backend, label), paths in _paths(vault_path, book_name, set(live)).items():
        sizes = [_size_and_mtime(p) for p in paths]
        files = sum(1 if p.is_file() else sum(1 for q in p.rglob("*") if q.is_file()) for p in paths)
        out.append({"backend": backend, "label": label, "files": files,
                    "bytes": sum(s for s, _ in sizes), "modified": max((m for _, m in sizes), default=0)})
    return sorted(out, key=lambda e: -e["bytes"])


def remove(vault_path: Path, book_name: str, live: set, wanted: set) -> dict:
    """Delete what find() lists for `wanted` {(backend, label)}, judged again
    now: a label that has become live since the report was read is left alone."""
    if not live:
        return {"removed": 0, "bytes": 0}
    removed, freed = set(), 0
    for (backend, label), paths in _paths(vault_path, book_name, set(live)).items():
        if (backend, label) not in wanted:
            continue
        for p in paths:
            freed += _size_and_mtime(p)[0]
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
        removed.add((backend, label))
    return {"removed": len(removed), "bytes": freed}

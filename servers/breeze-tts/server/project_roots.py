"""Per-request project folders (2026-10-07).

A server started with PROJECTS_DIR -- the books folder, mounted once -- serves
every project in it: a request names its project (`project`, the folder's path
under PROJECTS_DIR) and reads and writes that project's own audio folders,

    <PROJECTS_DIR>/<project>/Data/TTS_Data/<backend>/Voices   reference clips
    <PROJECTS_DIR>/<project>/Data/TTS_Data/<backend>/Clips    rendered clips

so switching projects needs no container restart. A request without `project`
uses the server's fixed /voices and /output mounts, as before (the development
stack still mounts one project's folders there).

Byte-identical in every server folder: each is its own build context.
"""
import os
from pathlib import Path
from typing import Optional, Tuple

PROJECTS_DIR = Path(os.environ["PROJECTS_DIR"]) if os.environ.get("PROJECTS_DIR") else None


class ProjectError(ValueError):
    """A `project` this server cannot serve. Worded to be shown as-is."""


def roots(project: Optional[str], backend_folder: str, voices: Path, output: Path) -> Tuple[Path, Path]:
    """(voices root, output root) for one request."""
    if not project:
        return voices, output
    if PROJECTS_DIR is None:
        raise ProjectError("This server has no projects folder (PROJECTS_DIR is not set), "
                           "so it cannot serve a named project.")
    base = PROJECTS_DIR.resolve()
    folder = (base / project).resolve()
    if folder == base or not folder.is_relative_to(base):
        raise ProjectError(f"Project {project!r} resolves outside the projects folder.")
    if not any(folder.glob("*.absp")):
        raise ProjectError(f"{project!r} is not a project (no .absp manifest in it).")
    tts = folder / "Data" / "TTS_Data" / backend_folder
    if not tts.is_dir():
        raise ProjectError(f"{project!r} is not in the book layout yet -- load it in Audiobook Studio once.")
    return tts / "Voices", tts / "Clips"


def relative(path: Path, root: Path) -> str:
    """`path` under `root`, for the response's `rel`: what a client joins onto
    its own view of the same folder, whatever this container calls it."""
    return path.resolve().relative_to(root.resolve()).as_posix()

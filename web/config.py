"""Single active book/vault configuration for the web backend.

Deliberately not a database or a multi-book registry -- per this session's
scoping decision, the interface operates on one configured book at a time,
matching main.py's DEFAULT_VAULT convention. `book_name` starts unset until
/api/ingest runs; everything else (vault_path, output_dir) has a sane
default so the server can start without any setup step.
"""
import json
from pathlib import Path

import fileio
import projects
import vault
import app_paths

CONFIG_PATH = app_paths.state("web", "config.json")

# Only the fallback for a config.json that doesn't exist yet or omits the key:
# once the UI has saved a vault_path, load() below overrides this with it.
# Resolution (env -> saved config -> ~/AudioBookVault) lives in lib/vault.py so
# the CLI scripts and this server agree on where the vault is.
DEFAULT_VAULT = str(vault.default_vault())
DEFAULT_OUTPUT_DIR = app_paths.state("web", "data")


def _defaults() -> dict:
    return {"vault_path": DEFAULT_VAULT, "output_dir": str(DEFAULT_OUTPUT_DIR), "book_name": None,
            # Per-project layout. `projects_root` is where New Project offers
            # to create; `current_project` is the loaded project's folder, and
            # is what lib/projects.active_project() reads -- so it is the one
            # setting that repoints the vault, the book text and both TTS
            # mounts at once.
            "projects_root": str(projects.DEFAULT_PROJECTS_ROOT), "current_project": None}


def load() -> dict:
    if not CONFIG_PATH.is_file():
        return _defaults()
    data = _defaults()
    data.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return data


def save(config: dict) -> None:
    fileio.atomic_write_text(CONFIG_PATH, json.dumps(config, indent=2))


def set_book(book_name: str) -> dict:
    """Called once /api/ingest has extracted a book -- makes it "the" active book.

    The book names its own folder inside the project, so this no longer has
    to agree with anything. It used to be forced to the project folder's
    name, because vault_path() was the projects ROOT and the join
    `vault_path / book_name` had to land inside the project; that constraint
    is gone now vault_path() returns the project itself.
    """
    config = load()
    config["book_name"] = book_name
    project = projects.active_project()
    if project is not None and book_name:
        projects.save(project, {"source": {"title": book_name}})
    save(config)
    return config


def update(vault_path: str = None, output_dir: str = None) -> dict:
    """Edit the configured paths from the UI (item 1 of the feedback pass --
    these were hardcoded readonly fields before). Either arg omitted leaves
    that value unchanged.
    """
    config = load()
    if vault_path is not None:
        config["vault_path"] = vault_path
    if output_dir is not None:
        config["output_dir"] = output_dir
    save(config)
    return config


def vault_path() -> Path:
    """Where per-book notes live. Defers to lib/vault while a project is
    loaded, so the server and the CLI scripts cannot disagree about it."""
    if projects.active_project() is not None:
        return vault.default_vault()
    return Path(load()["vault_path"])


def output_dir() -> Path:
    """The project's Source_Data/ (the project folder itself before the book
    layout), or `web/data/` on an install with no project.

    Book-specific files go through server.py's `_book_dir(name)`. This is only
    for the handful of things that are not tied to a named book, such as the
    voice-clip upload staging area -- inside the project's data, never next to
    its Data/ folder.
    """
    active = projects.active_project()
    if active is not None:
        path = projects.data_dir(active) / projects.SOURCE_DIR if projects.uses_book_layout(active) else active
    else:
        path = Path(load()["output_dir"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def project_dir() -> Path | None:
    return projects.active_project()


_KEEP = object()


def set_project(project_dir, book_name=_KEEP) -> dict:
    """Make `project_dir` the loaded project, and `book_name` its book.

    A project holds a book whose name it need not share, so the caller says
    which (projects.book_of); None clears it, for an empty project. Leaving
    it out keeps the current one -- only for a caller that knows it is right,
    because a switch that kept it selected the PREVIOUS project's book (#7).
    Delegates to lib/projects so there is exactly one implementation -- the
    migration has to do this too, with only lib/ on the path.
    """
    projects.set_active(project_dir)
    if book_name is not _KEEP:
        config = load()
        config["book_name"] = book_name or None
        save(config)
    return load()


class NoBookError(RuntimeError):
    """No project (and so no book) is loaded. A RuntimeError, as it always
    was; the server answers it with a 400 instead of a 500 (#33)."""


def book_name() -> str:
    name = load()["book_name"]
    if not name:
        raise NoBookError("No book is loaded -- open or create a project first.")
    return name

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

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

# Only the fallback for a config.json that doesn't exist yet or omits the key:
# once the UI has saved a vault_path, load() below overrides this with it.
# Resolution (env -> saved config -> ~/AudioBookVault) lives in lib/vault.py so
# the CLI scripts and this server agree on where the vault is.
DEFAULT_VAULT = str(vault.default_vault())
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "data"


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

    With a project loaded, the FOLDER wins and the ingested title becomes
    metadata instead. The layout requires the two to agree: `vault_path()` is
    the projects root, so `vault_path() / book_name` has to BE the project
    folder or the notes, cast and scripts are written to a sibling directory
    while the book text, voices and audio go into the project.

    Found live. A project created as "SpaceCrusade", then given a book whose
    file was "The_High_Crusade", ingested cleanly and split itself in half --
    chapters and scripts under /mnt/SteamSSD/The_High_Crusade/, everything
    else under /mnt/SteamSSD/SpaceCrusade/. Nothing reported it, because both
    halves were being written exactly where each was told to go.
    """
    config = load()
    project = projects.active_project()
    if project is not None:
        if book_name and book_name != project.name:
            # Keep the title -- it is what the user will recognise, and export
            # metadata should use it rather than the folder name.
            projects.save(project, {"source": {"title": book_name}})
        config["book_name"] = project.name
    else:
        config["book_name"] = book_name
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
    """Where the source text and the original upload live.

    `<project>/book/` under the per-project layout, `web/data/` before the
    migration. Every reader goes through here -- _book_text_path, the
    chapters/volumes sidecars, export metadata, covers and _uploads -- so
    this one redirect moves all of them together.
    """
    active = projects.active_project()
    path = projects.book_dir(active) if active is not None else Path(load()["output_dir"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def project_dir() -> Path | None:
    return projects.active_project()


def set_project(project_dir) -> dict:
    """Make `project_dir` the loaded project.

    Delegates to lib/projects so there is exactly one implementation: the
    migration has to do this too, with only lib/ on the path.
    """
    projects.set_active(project_dir)
    return load()


def book_name() -> str:
    name = load()["book_name"]
    if not name:
        raise RuntimeError("No book has been ingested yet -- run /api/ingest first.")
    return name

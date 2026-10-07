"""Where the Obsidian vault lives.

Every entry point used to hardcode one absolute path containing a username --
`main.py`, `web/config.py`, and a `VAULT = Path("/home/…")` constant at the
top of all thirteen CLI scripts. That made the project unrunnable by anyone
else and put a home directory in every file.

Resolution order:

  1. $AUDIOBOOK_VAULT -- an explicit override, and the right answer for a
     deployment or a second machine.
  2. The loaded PROJECT, when one is loaded. Every notes path in the codebase
     goes through book_dir(vault_path, book_name) below, in about sixty
     places, so what this returns decides where a book's notes land: a
     project's own LLM_Data/ (the book layout, lib/projects.py).

     It used to return the project's PARENT, which forced `book_name` to
     equal the project folder's name for the join to resolve inside the
     project at all. Ingesting a book whose file was named differently then
     sent its notes to a sibling directory while its text, voices and audio
     went into the project -- both halves written exactly where each was
     told, neither reporting anything. Returning the project itself is what
     lets the two names be independent. See lib/projects.py.
  3. web/config.json's `vault_path` -- the web UI already writes the real
     path there whenever it is edited (Step 1 -> Paths). Reading it here is
     what makes this refactor a no-op for an existing install: the configured
     vault keeps being used by the CLI scripts as well, with nothing to set up
     and no behaviour change.
  4. ~/AudioBookVault -- a neutral default so a fresh clone starts somewhere
     sane instead of pointing at a stranger's home directory.

Deliberately read at CALL time, never cached into a module constant: the web
UI can repoint the vault while the process is running, and a cached value
would leave half the code writing to the old location.
"""
import json
import os
from pathlib import Path

import projects
import app_paths

CONFIG_PATH = app_paths.state("web", "config.json")
FALLBACK = Path.home() / "AudioBookVault"


def default_vault() -> Path:
    """The vault this machine should use. Never raises -- an unreadable or
    malformed config falls through to the next source rather than breaking
    every entry point at import time."""
    override = (os.environ.get("AUDIOBOOK_VAULT") or "").strip()
    if override:
        return Path(override).expanduser()
    active = projects.active_project()
    if active is not None:
        return active
    if CONFIG_PATH.is_file():
        try:
            configured = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("vault_path")
        except (ValueError, OSError):
            configured = None
        if configured:
            return Path(configured).expanduser()
    return FALLBACK


def book_dir(vault_path, book_name: str) -> Path:
    """Where a book's notes, cast and scripts live: a project's LLM data
    (projects.llm_dir -- `Data/LLM_Data/` in the book layout, `<project>/<book>/`
    before it), or `<vault>/<book>/` on the old vault layout."""
    vault_path = Path(vault_path)
    if projects.is_project(vault_path):
        return projects.llm_dir(vault_path, book_name)
    return vault_path / book_name


def source_dir(vault_path, book_name: str) -> Path:
    """Where a book's source text, chapter list, uploads and covers live:
    projects.source_dir in a project, else the same folder as its notes."""
    vault_path = Path(vault_path)
    if projects.is_project(vault_path):
        return projects.source_dir(vault_path, book_name)
    return vault_path / book_name


def env_path(var: str, default: str) -> Path:
    """A machine-specific root that is overridable but has a working default.

    Used for the paths that point outside this project (the TTS deployment's
    voices/output trees, the llama.cpp router's config). Unlike the vault
    these carry no username, so their defaults stay exactly as they were --
    this only adds a way to move them without editing source.
    """
    return Path((os.environ.get(var) or "").strip() or default).expanduser()

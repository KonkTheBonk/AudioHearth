"""Where the Obsidian vault lives.

Every entry point used to hardcode one absolute path containing a username --
`main.py`, `web/config.py`, and a `VAULT = Path("/home/…")` constant at the
top of all thirteen CLI scripts. That made the project unrunnable by anyone
else and put a home directory in every file.

Resolution order:

  1. $AUDIOBOOK_VAULT -- an explicit override, and the right answer for a
     deployment or a second machine.
  2. The loaded project's PARENT, when one is loaded. Under the per-project
     layout a project folder IS what used to be `<vault>/<book name>/`, so
     returning the projects root here makes every existing `vault_path /
     book_name / ...` call site land inside the project with no change --
     notes, Characters/, characters.json, script/ and narration/ all keep
     their paths relative to the book. See lib/projects.py.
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

CONFIG_PATH = Path(__file__).resolve().parent.parent / "web" / "config.json"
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
        return active.parent
    if CONFIG_PATH.is_file():
        try:
            configured = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("vault_path")
        except (ValueError, OSError):
            configured = None
        if configured:
            return Path(configured).expanduser()
    return FALLBACK


def env_path(var: str, default: str) -> Path:
    """A machine-specific root that is overridable but has a working default.

    Used for the paths that point outside this project (the TTS deployment's
    voices/output trees, the llama.cpp router's config). Unlike the vault
    these carry no username, so their defaults stay exactly as they were --
    this only adds a way to move them without editing source.
    """
    return Path((os.environ.get(var) or "").strip() or default).expanduser()

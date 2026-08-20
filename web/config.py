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
import vault

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

# Only the fallback for a config.json that doesn't exist yet or omits the key:
# once the UI has saved a vault_path, load() below overrides this with it.
# Resolution (env -> saved config -> ~/AudioBookVault) lives in lib/vault.py so
# the CLI scripts and this server agree on where the vault is.
DEFAULT_VAULT = str(vault.default_vault())
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "data"


def _defaults() -> dict:
    return {"vault_path": DEFAULT_VAULT, "output_dir": str(DEFAULT_OUTPUT_DIR), "book_name": None}


def load() -> dict:
    if not CONFIG_PATH.is_file():
        return _defaults()
    data = _defaults()
    data.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return data


def save(config: dict) -> None:
    fileio.atomic_write_text(CONFIG_PATH, json.dumps(config, indent=2))


def set_book(book_name: str) -> dict:
    """Called once /api/ingest has extracted a book -- makes it "the" active book."""
    config = load()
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
    return Path(load()["vault_path"])


def output_dir() -> Path:
    path = Path(load()["output_dir"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def book_name() -> str:
    name = load()["book_name"]
    if not name:
        raise RuntimeError("No book has been ingested yet -- run /api/ingest first.")
    return name

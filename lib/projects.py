"""One project = one self-contained folder.

Replaces the four-way split that a book used to live across -- source text
under `web/data/`, notes in the Obsidian vault, reference clips under
`ai-tts/voices/<book>/`, rendered audio under `ai-tts/output/narration/<book>/`
-- each knowing about the others by absolute path. That split was convenient
for browsing and expensive for everything else: see issues #7, #8, #11, #35.

    <projects root>/                 user-chosen, DEFAULT_PROJECTS_ROOT
      <project>/
        <project>.absp               this manifest
        book/                        source text + original epub/pdf
        notes/                       Phase A notes, Characters/, script/, ...
        voices/                      reference clips   -> bind-mounted at /voices
        audio/                       rendered audio    -> bind-mounted at /output

`.absp` is ordinary JSON. The extension exists so a file picker can filter for
it and so it is never confused with the dozen other .json files a project
carries (characters.json, .clusters.json, every manifest). Discovery globs
`*.absp` rather than assuming `<folder>/<folder>.absp`, and the canonical
project name comes from INSIDE the file -- so renaming the folder, or the
manifest, breaks nothing.

Settings follow lib/pacing.py's load/save convention rather than inventing a
second one: stored values merged onto defaults, an unreadable or malformed
file falling back to defaults instead of taking the app down. The one
addition is that nested sections merge a level deep, because a manifest
written by an older schema is missing whole sections rather than single keys.
"""
import json
import os
import shutil
import time
from pathlib import Path

import fileio

SCHEMA_VERSION = 1

MANIFEST_SUFFIX = ".absp"

# Where "New Project" starts from when the user has never chosen anywhere.
# A default, not a hardcoded location -- the create flow asks, and the answer
# is stored in web/config.json. This is deliberately the one machine-specific
# constant left in this module; see issue #11.
DEFAULT_PROJECTS_ROOT = Path("/mnt/SteamSSD")

VOICES_DIR = "voices"
AUDIO_DIR = "audio"

# Only the two bind-mount points are created up front. Everything else lives
# in a folder named after the BOOK, which is not known until one is ingested:
#
#   <projects root>/<project>/          <- the name typed at New Project
#       <project>.absp
#       <book>/                         <- derived from the book itself
#           <book>.txt, .chapters.json, _uploads/
#           Chapter .../, Characters/, script/, narration/, export/
#       voices/   -> mounted at /voices
#       audio/    -> mounted at /output
#
# The project name and the book name are deliberately independent. Tying them
# together is what tore a project in half: `vault_path() / book_name` has to
# resolve inside the project, so when vault_path() was the projects ROOT the
# two names were forced to match, and ingesting a book whose file was named
# differently sent its notes to a sibling directory. vault_path() is the
# PROJECT now, so the book names its own subfolder and nothing has to agree.
SUBDIRS = (VOICES_DIR, AUDIO_DIR)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# Every key a manifest can hold, with the value used when it is absent.
#
# `cast_tiering` is here because today it is persisted NOWHERE: the thresholds
# live as defaults on the request body (web/server.py's TierRequest), so a
# cast tuned by ear to 2000/2 silently reverts to 3000/2 on the next visit and
# re-tiers the book. That is the clearest example of what this file is for.
def defaults() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "name": "",
        "created": "",
        "updated": "",
        # `title` is the book's own name. It names the book's folder inside
        # the project and need not match the project's own name -- recorded
        # here so a project can say which book it holds without a directory
        # listing. See web/config.set_book.
        "source": {"filename": "", "sha256": "", "imported": "", "title": ""},
        # Where a crawled book came from, so an ongoing serial can be checked
        # for new chapters a year later without the user re-finding the link.
        # `url` is the CANONICAL address, not the one that was pasted:
        # lightnovel-crawler keys its store by the URL string, so re-crawling
        # under a truncated slug would duplicate the whole novel in its
        # database. See crawler.canonical_url.
        "crawl": {"url": "", "title": "", "authors": "", "chapters": 0,
                  "last_checked": "", "artifact": ""},
        "cast_tiering": {"min_chars": 3000, "min_chapters": 2},
        # What the narration chunker's floor was. Env still wins, so a
        # deliberate experiment is not overridden by a stored value, but a
        # restored project narrates at the width that produced it -- change it
        # and every chunk hash changes, which re-synthesizes the book.
        "narration": {"min_chunk_chars": 50},
        # Per stage, recorded when the stage RUNS rather than when a dropdown
        # moves: what actually produced the artifacts on disk, not what
        # someone selected and never used. This is the half of issue #8 that
        # makes a dormant project reproducible -- open it a year later and
        # volume 4 is generated the way volumes 1-3 were.
        #
        # Model NAMES, not endpoint addresses. Addresses are machine-level
        # (endpoints.json) and a project restored on another machine must not
        # drag the old one's URLs along.
        "stages": {},
        # {str(seed): owner}. Conflict prevention only has to hold within one
        # cast, and voices are namespaced per project now, so two projects may
        # safely reuse a seed. The machine-wide half of the old registry --
        # seeds that render wrong against the MODEL -- stays in seed_registry.
        "used_seeds": {},
        # The LLM Setup (lib/llm_setup.py): {"ctx_per_worker", "cards":
        # {service: {"enabled", "workers"}}, "measured": {service: {...}}}.
        # Empty = the ai-tts starting presets. Applied when the project loads.
        "llm": {},
        # The TTS / seed-vc Setup (lib/audio_setup.py): {"tts": {"cards":
        # {service: {"enabled", "lines"}}}, "seed_vc": {"cards": {service:
        # {"enabled"}}}, "measured": {service: {...}}}. A kind left out means
        # every card on at today's batch size.
        "audio": {},
    }


def manifest_path(project_dir) -> Path | None:
    """The project's `.absp`, or None if this folder is not a project.

    Globs rather than assuming the filename matches the folder, so a renamed
    folder still opens. More than one is ambiguous and refused -- guessing
    would pick a canonical name at random.
    """
    found = sorted(Path(project_dir).glob(f"*{MANIFEST_SUFFIX}"))
    if len(found) != 1:
        return None
    return found[0]


def is_project(path) -> bool:
    return manifest_path(path) is not None


def _merge(stored: dict, base: dict) -> dict:
    """Stored values onto defaults, one level into each section.

    A key the defaults do not know is dropped, matching pacing.load_settings
    -- except inside `used_seeds`, whose keys ARE the data.
    """
    out = dict(base)
    for key, value in (stored or {}).items():
        if key not in base:
            continue
        if key == "used_seeds":
            out[key] = {str(k): v for k, v in (value or {}).items()} if isinstance(value, dict) else {}
        elif key in ("llm", "audio"):
            # Replaced whole, never merged: Reset saves {} and must clear it,
            # and a card dropped from a setup must not survive from the last.
            out[key] = dict(value) if isinstance(value, dict) else {}
        elif key == "stages":
            # Merged per stage, so recording one does not erase the others.
            merged = dict(out.get(key) or {})
            for stage, settings in (value or {}).items():
                merged[stage] = {**(merged.get(stage) or {}), **(settings or {})}
            out[key] = merged
        elif isinstance(base[key], dict) and isinstance(value, dict):
            out[key] = {**base[key], **value}
        else:
            out[key] = value
    return out


def load(project_dir) -> dict:
    """The project's settings, merged onto defaults. Never raises."""
    path = manifest_path(project_dir)
    base = defaults()
    if path is None:
        return base
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return base
    if not isinstance(stored, dict):
        return base
    merged = _merge(stored, base)
    if not merged["name"]:
        merged["name"] = path.stem
    return merged


def save(project_dir, values: dict) -> dict:
    """Merge `values` into the manifest and write it back atomically.

    Holds the path lock across read-modify-write: `used_seeds` is claimed
    from voice-generation job threads while the UI may be saving pacing from
    a request handler, and an interleaved write loses one seed's claim --
    the exact failure seed_registry's lock exists to prevent.
    """
    project_dir = Path(project_dir)
    path = manifest_path(project_dir) or (project_dir / f"{project_dir.name}{MANIFEST_SUFFIX}")
    with fileio.path_lock(path):
        current = load(project_dir)
        merged = _merge(values, current)
        merged["schema_version"] = SCHEMA_VERSION
        merged["updated"] = _now()
        fileio.atomic_write_text(path, json.dumps(merged, indent=2, ensure_ascii=False))
    return merged


# -- layout ------------------------------------------------------------------

def book_dir(project_dir, book_name: str) -> Path:
    """Everything about one book: its text, upload, notes, cast, script,
    narration and export.

    Takes the book name rather than reading it from config, so a caller
    asking about a book that is not the loaded one -- the resumability
    inventory does exactly that -- gets the right folder instead of the
    active book's.
    """
    return Path(project_dir) / book_name


def voices_dir(project_dir) -> Path:
    return Path(project_dir) / VOICES_DIR


def audio_dir(project_dir) -> Path:
    return Path(project_dir) / AUDIO_DIR


# -- creation and discovery --------------------------------------------------

def create(root, name: str) -> Path:
    """Make an empty project and return its folder.

    Refuses an existing project rather than merging into it: `create` is
    reached from "New Project", where landing on someone else's folder means
    the next import writes over their book.
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("A project needs a name.")
    if "/" in name or name in (".", ".."):
        raise ValueError(f"{name!r} is not a usable folder name.")
    project_dir = Path(root) / name
    if is_project(project_dir):
        raise FileExistsError(f"{project_dir} is already a project.")
    for sub in SUBDIRS:
        (project_dir / sub).mkdir(parents=True, exist_ok=True)
    save(project_dir, {"name": name, "created": _now()})
    return project_dir


def discover(root) -> list:
    """Every project directly under `root`, newest first.

    One level deep on purpose: a recursive walk over a disk the user picked
    is slow and turns any stray `.absp` deep in an archive into a project.
    """
    root = Path(root)
    if not root.is_dir():
        return []
    found = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        path = manifest_path(entry)
        if path is None:
            continue
        settings = load(entry)
        found.append({
            "name": settings["name"] or entry.name,
            "path": str(entry),
            "manifest": str(path),
            "created": settings["created"],
            "updated": settings["updated"],
        })
    return sorted(found, key=lambda p: p["updated"] or "", reverse=True)


# Artifacts that identify a book's notes tree. A project made before the book
# named its own folder has these directly at the project root.
_NOTE_MARKERS = ("characters.json", ".clusters.json", "script", "narration", "Characters")


def book_of(project_dir) -> str | None:
    """The book a project holds -- what loading it has to select (#7).

    The manifest's `source.title` (config.set_book writes it at ingest),
    confirmed by the book's own folder (`<project>/<title>/<title>.txt`).
    Without that, the one folder in the project that holds a book text --
    a project whose title was never recorded, or whose folder was renamed by
    hand. None for an empty project: nothing ingested, nothing to select.

    Loading used to leave the previous project's book selected, so every
    path then resolved, or was created, as `<new project>/<old book>/`.
    """
    project_dir = Path(project_dir)
    title = (load(project_dir).get("source") or {}).get("title") or ""
    if title and (project_dir / title / f"{title}.txt").is_file():
        return title
    found = sorted(d.name for d in project_dir.iterdir()
                   if d.is_dir() and d.name not in SUBDIRS and (d / f"{d.name}.txt").is_file())
    if len(found) == 1:
        return found[0]
    if not title and notes_at_project_root(project_dir):
        # Predates the book-named folder: the book was named after the
        # project, which is also what relocate_notes falls back to.
        return project_dir.name
    return title or None


def notes_at_project_root(project_dir) -> bool:
    """Whether this project predates the book-named subfolder.

    Projects created by the original migration put notes, cast and scripts
    directly at the project root, because vault_path() was the projects ROOT
    then and `vault_path / book_name` had to resolve to the project itself.
    It resolves to `<project>/<book>/` now, so those projects need their
    notes moved down one level before anything can find them.
    """
    project_dir = Path(project_dir)
    return any((project_dir / marker).exists() for marker in _NOTE_MARKERS)


def relocate_notes(project_dir, book_name: str, progress_callback=None) -> dict:
    """Move a pre-existing project's notes into `<project>/<book name>/`.

    Everything at the project root that is not the manifest or one of the two
    bind-mount points belongs to the book. Same-device renames, so this is
    fast and duplicates nothing.

    Refuses rather than merges if the destination already holds an entry of
    the same name: two copies of a stage's output, and nothing here can tell
    which is current.
    """
    project_dir = Path(project_dir)
    if not book_name:
        raise ValueError("Which book these notes belong to has to be known to move them.")
    keep = {VOICES_DIR, AUDIO_DIR, book_name}
    dst = book_dir(project_dir, book_name)
    moved, clashes = [], []
    entries = [e for e in sorted(project_dir.iterdir())
               if e.name not in keep and e.suffix != MANIFEST_SUFFIX]
    if not entries:
        return {"moved": [], "into": str(dst)}
    dst.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        target = dst / entry.name
        if target.exists():
            clashes.append(entry.name)
            continue
        shutil.move(str(entry), str(target))
        moved.append(entry.name)
        if progress_callback:
            progress_callback({"message": f"moved {entry.name}"})
    if clashes:
        raise FileExistsError(
            f"{', '.join(clashes)} already exist in {dst} -- two copies of the same stage's "
            f"output, and nothing here can tell which is current. Resolve by hand.")

    # The old layout kept the source text in a `book/` subfolder, separate
    # from the notes because the two used to live on different filesystems.
    # They are one folder now, so flatten it rather than leaving the text one
    # level deeper than everything that reads it.
    nested = dst / "book"
    if nested.is_dir():
        for entry in sorted(nested.iterdir()):
            target = dst / entry.name
            if target.exists():
                raise FileExistsError(f"{target} already exists; cannot flatten {nested}.")
            shutil.move(str(entry), str(target))
            moved.append(f"book/{entry.name}")
        nested.rmdir()
    return {"moved": moved, "into": str(dst)}


# -- stage settings ----------------------------------------------------------
# Recorded on use. The alternative -- a settings screen the user maintains --
# drifts from what actually ran the moment anyone overrides a dropdown for one
# run, and the drift is invisible.

STAGES = ("verify", "cook", "enrich", "chunk", "resolve", "enhance")


def record_stage(project_dir, stage: str, **values) -> None:
    """Store what `stage` is running with. Silently does nothing when no
    project is loaded, so every call site can be one unguarded line."""
    if project_dir is None or stage not in STAGES:
        return
    kept = {k: v for k, v in values.items() if v is not None}
    if not kept:
        return
    kept["last_run"] = _now()
    save(project_dir, {"stages": {stage: kept}})


def stage_settings(project_dir, stage: str = None) -> dict:
    stages = load(project_dir)["stages"] if project_dir is not None else {}
    return stages if stage is None else (stages.get(stage) or {})


# -- used seeds --------------------------------------------------------------
# The per-project half of what lib/seed_registry.py used to hold alone. See
# that module's header for why the other half (seeds that render wrong against
# the model itself) is machine-wide and shipped instead.

def used_seeds(project_dir) -> dict:
    return load(project_dir)["used_seeds"]


def mark_seed_used(project_dir, seed: int, owner: str) -> None:
    seeds = used_seeds(project_dir)
    owners = seeds.get(str(seed))
    if owners is None:
        owners = []
    elif isinstance(owners, str):
        owners = [owners]
    if owner not in owners:
        owners.append(owner)
    save(project_dir, {"used_seeds": {**seeds, str(seed): owners}})


def seed_owners(project_dir, seed: int) -> list:
    owners = used_seeds(project_dir).get(str(seed))
    if owners is None:
        return []
    return [owners] if isinstance(owners, str) else list(owners)


# -- which project is active -------------------------------------------------
# Resolved at CALL time, never cached into a module constant, for the same
# reason vault.default_vault() is: the UI can switch projects while the
# process is running, and a cached value leaves half the code writing into the
# project the user just closed.

CONFIG_PATH = Path(__file__).resolve().parent.parent / "web" / "config.json"


def _config() -> dict:
    if not CONFIG_PATH.is_file():
        return {}
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def projects_root() -> Path:
    override = (os.environ.get("AUDIOBOOK_PROJECTS_ROOT") or "").strip()
    if override:
        return Path(override).expanduser()
    configured = _config().get("projects_root")
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_PROJECTS_ROOT


def set_active(project_dir, book_name: str = None) -> dict:
    """Make `project_dir` the loaded project, machine-wide.

    Writes `web/config.json` directly rather than going through web/config,
    so nothing under lib/ depends on the web app -- the CLI scripts and the
    migration have to be able to do this with only lib/ on the path.

    Leaves `book_name` alone unless one is given. The book names its own
    folder INSIDE the project, so the two are independent -- forcing them to
    match is what used to split a project across two directories. A caller
    that genuinely knows which book it just put there (the migration does)
    passes it; merely switching projects does not.
    """
    data = _config()
    if project_dir is None:
        data["current_project"] = None
    else:
        data["current_project"] = str(Path(project_dir).expanduser().resolve())
    if book_name:
        data["book_name"] = book_name
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(CONFIG_PATH, json.dumps(data, indent=2, ensure_ascii=False))
    return data


def configured(key: str, default=None):
    """One machine-level setting, read at call time. For the handful of
    places under lib/ that need web/config.json without importing the app."""
    value = _config().get(key)
    return default if value is None else value


def active_project() -> Path | None:
    """The loaded project's folder, or None if the app is still on the old
    vault layout (nothing has been migrated or created yet).

    Returning None rather than raising is what lets every caller keep its
    pre-migration behaviour: see seed_registry, which falls back to the
    legacy machine-wide registry while no project is loaded.
    """
    override = (os.environ.get("AUDIOBOOK_PROJECT") or "").strip()
    candidate = Path(override).expanduser() if override else None
    if candidate is None:
        configured = _config().get("current_project")
        candidate = Path(configured).expanduser() if configured else None
    if candidate is None or not is_project(candidate):
        return None
    return candidate

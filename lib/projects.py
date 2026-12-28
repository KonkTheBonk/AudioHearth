"""One project = one self-contained folder.

Replaces the four-way split that a book used to live across -- source text
under `web/data/`, notes in the Obsidian vault, reference clips under
`ai-tts/voices/<book>/`, rendered audio under `ai-tts/output/narration/<book>/`
-- each knowing about the others by absolute path. That split was convenient
for browsing and expensive for everything else: see issues #7, #8, #11, #35.

    <projects root>/                 user-chosen, DEFAULT_PROJECTS_ROOT
      <project>/                     one book per project
        <project>.absp               this manifest
        Data/
          Source_Data/               source text, chapters, uploads, covers
          LLM_Data/                  notes (Chapter …/), Characters/, cast, script/
          TTS_Data/
            Qwen/                    Qwen3-TTS + seed-vc (see BACKENDS)
              Voices/                reference clips    -> the servers' /voices
              Clips/                 rendered clips     -> the servers' /output
              Narration/             chapter audio + manifests
            Breeze2/                 the same, for Breeze TTS 2
          Output/Qwen/, Output/Breeze2/   exports
          Logs/

That is the BOOK layout (2026-10-07). Projects made before it keep working
where they are -- every path function below answers for the layout the
project is actually in -- and move into it by rename on their next load
(move_to_book_layout).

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
import app_paths

SCHEMA_VERSION = 1

MANIFEST_SUFFIX = ".absp"

# Where "New Project" starts from when the user has never chosen anywhere.
# A default, not a hardcoded location -- the create flow asks, and the answer
# is stored in web/config.json.
DEFAULT_PROJECTS_ROOT = Path.home() / "AudioBookProjects"

VOICES_DIR = "voices"
AUDIO_DIR = "audio"

# The audio backends a project can render with. Each owns a parallel tree of
# AUDIO assets -- reference clips, rendered chunks, chapter wavs and manifests,
# exports -- under `<project>/<backend>/`, so one project can hold both and
# switching between them destroys nothing. Text artifacts (notes, cast,
# scripts) are shared: they carry one field set per backend instead.
#
# Two trees rather than one, because the licences differ: Breeze's weights
# make every clip it renders non-commercial, Qwen's do not. Keeping the
# outputs apart keeps that line visible on disk.
BACKENDS = ("qwen", "breeze")
DEFAULT_BACKEND = "qwen"

# Only the two bind-mount points are created up front. Everything else lives
# in a folder named after the BOOK, which is not known until one is ingested:
#
#   <projects root>/<project>/          <- the name typed at New Project
#       <project>.absp
#       <book>/                         <- derived from the book itself
#           <book>.txt, .chapters.json, _uploads/
#           Chapter .../, Characters/, script/
#       qwen/                           <- one tree per audio backend
#           voices/   -> mounted at /voices
#           audio/    -> mounted at /output
#           <book>/narration/, <book>/export/
#       breeze/  (same shape)
#
# The project name and the book name are deliberately independent. Tying them
# together is what tore a project in half: `vault_path() / book_name` has to
# resolve inside the project, so when vault_path() was the projects ROOT the
# two names were forced to match, and ingesting a book whose file was named
# differently sent its notes to a sibling directory. vault_path() is the
# PROJECT now, so the book names its own subfolder and nothing has to agree.
SUBDIRS = BACKENDS
# Where the audio lived before the backend split (2026-10-02): directly at the
# project root, and narration/ + export/ inside the book's folder.
# move_to_backend_layout() moves them once.
LEGACY_SUBDIRS = (VOICES_DIR, AUDIO_DIR)
BOOK_AUDIO_DIRS = ("narration", "export")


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
        # Per-voice volume, dB, by backend and voice folder (lib/voice_gain.py).
        "voice_gain": {},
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
        # The same for the Breeze backend: a Breeze voice is a different model's
        # render of its seed, so its claims are kept apart from Qwen's.
        "breeze_used_seeds": {},
        # The LLM Setup (lib/llm_setup.py): {"ctx_per_worker", "cards":
        # {service: {"enabled", "workers"}}, "measured": {service: {...}}}.
        # Empty = the ai-tts starting presets. Applied when the project loads.
        "llm": {},
        # The TTS / seed-vc Setup (lib/audio_setup.py): {"tts": {"cards":
        # {service: {"enabled", "lines"}}}, "seed_vc": {"cards": {service:
        # {"enabled"}}}, "measured": {service: {...}}}. A kind left out means
        # every card on at today's batch size.
        "audio": {},
        # Export playback speed per audio backend ({"breeze": 1.15}), the last one
        # used: Breeze reads a book at its own pace, so the two keep their own.
        # Applied at export only (lib/export.py, SPEED_RANGE); absent = 1.0.
        "export_speed": {},
        # The Vocal events pass (lib/vocal_events.py, Breeze only): {"density":
        # "off"|"few"|"normal"|"more"|"extreme"}, how many implied events a
        # chapter gets. Absent = "normal". "removed": true = the user removed
        # them all, so the book is not reported as needing them.
        "vocal_events": {},
        # Which backend's tree the audio steps work in -- see BACKENDS and
        # lib/audio_backend.py. Its own key, not inside `audio`: that one is
        # replaced whole by the setup popup, and Reset would switch backends.
        "audio_backend": DEFAULT_BACKEND,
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
        if key in SEED_KEYS.values():
            out[key] = {str(k): v for k, v in (value or {}).items()} if isinstance(value, dict) else {}
        elif key in ("llm", "audio", "voice_gain"):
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


def save(project_dir, values) -> dict:
    """Merge `values` into the manifest and write it back atomically.

    Holds the path lock across read-modify-write: `used_seeds` is claimed
    from voice-generation job threads while the UI may be saving pacing from
    a request handler, and an interleaved write loses one seed's claim --
    the exact failure seed_registry's lock exists to prevent.

    `values` may be a function of the current manifest, for a change that
    depends on what is stored (adding one seed's owner): computed INSIDE the
    lock, or two concurrent claims each write the dict they read and one is lost.
    """
    project_dir = Path(project_dir)
    path = manifest_path(project_dir) or (project_dir / f"{project_dir.name}{MANIFEST_SUFFIX}")
    with fileio.path_lock(path):
        current = load(project_dir)
        if callable(values):
            values = values(current)
        merged = _merge(values, current)
        merged["schema_version"] = SCHEMA_VERSION
        merged["updated"] = _now()
        fileio.atomic_write_text(path, json.dumps(merged, indent=2, ensure_ascii=False))
    return merged


# -- layout ------------------------------------------------------------------
# The book layout (module docstring). Folder names are what the user sees on
# disk; the backend ids stay "qwen"/"breeze" everywhere in code and manifests.

DATA_DIR = "Data"
SOURCE_DIR = "Source_Data"
LLM_DIR = "LLM_Data"
TTS_DIR = "TTS_Data"
OUTPUT_DIR = "Output"
LOGS_DIR = "Logs"
BACKEND_FOLDERS = {"qwen": "Qwen", "breeze": "Breeze2"}
TTS_VOICES, TTS_CLIPS, TTS_NARRATION = "Voices", "Clips", "Narration"
# What in a book's folder is SOURCE rather than LLM output. Everything else
# the old book folder held -- notes, Characters/, cast, script/ -- is LLM_Data.
SOURCE_SUBDIRS = ("_uploads", "covers")
SOURCE_SUFFIXES = (".txt", ".chapters.json", ".volumes.json", ".export.json", ".hygiene.json")


def data_dir(project_dir) -> Path:
    return Path(project_dir) / DATA_DIR


def uses_book_layout(project_dir) -> bool:
    """Whether the project is in the book layout. Data/ appears in one rename
    at the end of the move (move_to_book_layout), so it is never half there."""
    return data_dir(project_dir).is_dir()


def _backend(backend: str) -> str:
    if backend not in BACKENDS:
        raise ValueError(f"Unknown audio backend {backend!r} -- expected one of {', '.join(BACKENDS)}.")
    return backend


def _old_backend_dir(project_dir, backend: str) -> Path:
    """`<project>/<backend>/`: the audio tree between the backend split
    (2026-10-02) and the book layout."""
    return Path(project_dir) / _backend(backend)


def source_dir(project_dir, book_name: str) -> Path:
    """The book's source text, chapter list, uploads and covers."""
    if uses_book_layout(project_dir):
        return data_dir(project_dir) / SOURCE_DIR
    return Path(project_dir) / book_name


def llm_dir(project_dir, book_name: str) -> Path:
    """The book's notes, cast and scripts -- what `vault.book_dir` answers
    inside a project."""
    if uses_book_layout(project_dir):
        return data_dir(project_dir) / LLM_DIR
    return Path(project_dir) / book_name


def backend_dir(project_dir, backend: str = DEFAULT_BACKEND) -> Path:
    if uses_book_layout(project_dir):
        return data_dir(project_dir) / TTS_DIR / BACKEND_FOLDERS[_backend(backend)]
    return _old_backend_dir(project_dir, backend)


def voices_dir(project_dir, backend: str = DEFAULT_BACKEND) -> Path:
    """Reference clips -- the servers' /voices. Registry names are relative
    to this folder."""
    if uses_book_layout(project_dir):
        return backend_dir(project_dir, backend) / TTS_VOICES
    return _old_backend_dir(project_dir, backend) / VOICES_DIR


def audio_dir(project_dir, backend: str = DEFAULT_BACKEND) -> Path:
    """Rendered clips -- the servers' /output."""
    if uses_book_layout(project_dir):
        return backend_dir(project_dir, backend) / TTS_CLIPS
    return _old_backend_dir(project_dir, backend) / AUDIO_DIR


def narration_dir(project_dir, book_name: str, backend: str = DEFAULT_BACKEND) -> Path:
    """Chapter audio and narration manifests."""
    if uses_book_layout(project_dir):
        return backend_dir(project_dir, backend) / TTS_NARRATION
    return _old_backend_dir(project_dir, backend) / book_name / "narration"


def export_dir(project_dir, book_name: str, backend: str = DEFAULT_BACKEND) -> Path:
    """Finished exports -- apart per backend, because Breeze's are non-commercial."""
    if uses_book_layout(project_dir):
        return data_dir(project_dir) / OUTPUT_DIR / BACKEND_FOLDERS[_backend(backend)]
    return _old_backend_dir(project_dir, backend) / book_name / "export"


def logs_dir(project_dir) -> Path:
    if uses_book_layout(project_dir):
        return data_dir(project_dir) / LOGS_DIR
    return Path(project_dir) / "logs"


def is_source_entry(name: str, book_name: str) -> bool:
    """Whether an entry of an old book folder is source data (else LLM data)."""
    return name in SOURCE_SUBDIRS or any(name == f"{book_name}{suffix}" for suffix in SOURCE_SUFFIXES)


def legacy_audio_layout(project_dir, book_name: str = None) -> list:
    """What still sits where the audio lived before the backend split, as
    [(source, destination)]. Empty = nothing to move.

    `book_name` defaults to book_of(); without a book only the two mount
    folders can be placed.
    """
    project_dir = Path(project_dir)
    moves = []
    if uses_book_layout(project_dir):
        return moves
    for sub in LEGACY_SUBDIRS:
        src = project_dir / sub
        if src.is_dir() and not src.is_symlink():
            moves.append((src, _old_backend_dir(project_dir, DEFAULT_BACKEND) / sub))
    book_name = book_name or book_of(project_dir)
    if book_name:
        for sub in BOOK_AUDIO_DIRS:
            src = project_dir / book_name / sub
            if src.is_dir() and not src.is_symlink():
                moves.append((src, _old_backend_dir(project_dir, DEFAULT_BACKEND) / book_name / sub))
    return moves


def book_audio_is_legacy(project_dir, book_name: str) -> bool:
    """Whether this book's narration/export still sit in the book folder,
    i.e. move_to_backend_layout has not run for it yet."""
    if uses_book_layout(project_dir):
        return False
    folder = Path(project_dir) / book_name
    return any((folder / sub).is_dir() and not (folder / sub).is_symlink() for sub in BOOK_AUDIO_DIRS)


def _is_empty_dir(path: Path) -> bool:
    return path.is_dir() and not any(path.iterdir())


def move_to_backend_layout(project_dir, book_name: str = None, progress_callback=None) -> dict:
    """Move a project's existing audio into the Qwen tree -- once, by rename.

    Everything rendered before the backend split was rendered by Qwen3-TTS +
    seed-vc, so it all belongs under `qwen/`. Same-filesystem renames: fast,
    nothing copied, nothing re-rendered. Registry names do not change either:
    they are relative to the voices mount, and the Qwen containers mount
    `qwen/voices` at /voices exactly as they mounted `voices` before. Narration
    manifests hold chunk hashes and indices, never paths.

    The caller must have STOPPED the containers: renaming a live bind-mount
    source once wedged podman (see tts_mounts.stop_containers).

    Refuses rather than merges when a destination already holds files -- two
    copies of the same tree, and nothing here can tell which is current. An
    EMPTY destination (made by create() or an earlier half-run) is replaced.
    """
    project_dir = Path(project_dir)
    moves = legacy_audio_layout(project_dir, book_name)
    clashes = [str(dst) for _, dst in moves if dst.exists() and not _is_empty_dir(dst)]
    if clashes:
        raise FileExistsError(
            f"{', '.join(clashes)} already hold files -- the old and the new audio layout both exist "
            f"here, and nothing can tell which is current. Resolve by hand.")
    moved = []
    for src, dst in moves:
        if dst.exists():
            dst.rmdir()
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        moved.append(f"{src.relative_to(project_dir)} -> {dst.relative_to(project_dir)}")
        if progress_callback:
            progress_callback({"message": f"moved {moved[-1]}"})
    ensure_backend_dirs(project_dir)
    return {"moved": moved}


def ensure_backend_dirs(project_dir) -> None:
    """Both backends' mount folders, so either set of links can point at them."""
    for backend in BACKENDS:
        voices_dir(project_dir, backend).mkdir(parents=True, exist_ok=True)
        audio_dir(project_dir, backend).mkdir(parents=True, exist_ok=True)


def _book_layout_dirs(root: Path) -> list:
    """Every folder of the book layout, under a would-be Data/ at `root`."""
    dirs = [root / SOURCE_DIR, root / LLM_DIR, root / LOGS_DIR]
    for folder in BACKEND_FOLDERS.values():
        dirs += [root / TTS_DIR / folder / sub for sub in (TTS_VOICES, TTS_CLIPS, TTS_NARRATION)]
        dirs.append(root / OUTPUT_DIR / folder)
    return dirs


PARTIAL_SUFFIX = ".partial"


def book_layout_moves(project_dir, book_name: str = None) -> list:
    """[(source, destination under Data.partial/)] that move_to_book_layout
    would make. Empty for a project already in the book layout."""
    project_dir = Path(project_dir)
    if uses_book_layout(project_dir):
        return []
    staged = project_dir / (DATA_DIR + PARTIAL_SUFFIX)
    moves = []
    book_name = book_name or book_of(project_dir)
    if book_name and (project_dir / book_name).is_dir():
        for entry in sorted((project_dir / book_name).iterdir()):
            if entry.name in BOOK_AUDIO_DIRS:
                continue          # pre-split audio: move_to_backend_layout's
            area = SOURCE_DIR if is_source_entry(entry.name, book_name) else LLM_DIR
            moves.append((entry, staged / area / entry.name))
    for backend, folder in BACKEND_FOLDERS.items():
        old = _old_backend_dir(project_dir, backend)
        tts = staged / TTS_DIR / folder
        moves += [(old / VOICES_DIR, tts / TTS_VOICES), (old / AUDIO_DIR, tts / TTS_CLIPS)]
        if book_name:
            moves += [(old / book_name / "narration", tts / TTS_NARRATION),
                      (old / book_name / "export", staged / OUTPUT_DIR / folder)]
    moves.append((project_dir / "logs", staged / LOGS_DIR))
    return [(src, dst) for src, dst in moves if src.exists() and not src.is_symlink()]


def move_to_book_layout(project_dir, book_name: str = None, progress_callback=None) -> dict:
    """Move a project into the book layout -- once, by rename.

    Staged: everything goes into `Data.partial/`, which becomes `Data/` in one
    rename at the end, so uses_book_layout() never sees half a move; a move
    that stops part-way resumes from where it was on the next call. Nothing is
    copied and nothing re-renders: voice registry names are relative to the
    voices folder, which moves whole, and narration manifests hold hashes and
    indices, never paths.

    Run move_to_backend_layout first (a pre-split project) -- its audio still
    sits inside the book folder. The caller must have STOPPED the containers:
    renaming a live bind-mount source once wedged podman.

    Refuses rather than merges when a destination already holds files.
    """
    project_dir = Path(project_dir)
    if uses_book_layout(project_dir):
        return {"moved": []}
    if legacy_audio_layout(project_dir, book_name):
        raise RuntimeError("This project's audio is still in the pre-split layout -- "
                           "move_to_backend_layout has to run first.")
    if notes_at_project_root(project_dir):
        # Moved now, they would be left at the root where nothing looks.
        raise RuntimeError("This project's notes are still at its top level -- move them into the "
                           "book's folder first (Step 1 -> Paths -> Move it now).")
    book_name = book_name or book_of(project_dir)
    moves = book_layout_moves(project_dir, book_name)
    clashes = [str(dst) for _, dst in moves if dst.exists() and not _is_empty_dir(dst)]
    if clashes:
        raise FileExistsError(
            f"{', '.join(clashes)} already hold files -- two copies of the same data, and nothing "
            f"can tell which is current. Resolve by hand.")
    staged = project_dir / (DATA_DIR + PARTIAL_SUFFIX)
    moved = []
    for src, dst in moves:
        if dst.exists():
            dst.rmdir()
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        moved.append(f"{src.relative_to(project_dir)} -> {DATA_DIR}/{dst.relative_to(staged)}")
        if progress_callback:
            progress_callback({"message": f"moved {moved[-1]}"})
    for d in _book_layout_dirs(staged):
        d.mkdir(parents=True, exist_ok=True)
    os.rename(staged, data_dir(project_dir))
    # What the moves emptied. Anything still holding files stays where it is
    # and is reported -- nothing here deletes data.
    left = []
    candidates = [_old_backend_dir(project_dir, b) / book_name for b in BACKENDS if book_name]
    candidates += [_old_backend_dir(project_dir, b) for b in BACKENDS]
    candidates += [project_dir / book_name] if book_name else []
    for d in candidates:
        if _is_empty_dir(d):
            d.rmdir()
        elif d.exists():
            left.append(str(d.relative_to(project_dir)))
    return {"moved": moved, "left": left}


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
    for d in _book_layout_dirs(data_dir(project_dir)):
        d.mkdir(parents=True, exist_ok=True)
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
        if not entry.is_dir() or entry.name.endswith(DELETING_SUFFIX):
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


# A project being deleted is renamed to `.<name>.deleting` first: the rename
# is atomic, so the list never shows a half-removed project that still looks
# loadable, and a delete that fails part-way leaves an obviously dead folder.
DELETING_SUFFIX = ".deleting"


def disk_usage(path) -> dict:
    """{"bytes", "files"} under `path`, not following links -- a project's
    own links (none today) must not count the tree they point at."""
    total = files = 0
    for top, dirs, names in os.walk(path, followlinks=False):
        for name in names:
            try:
                total += os.lstat(os.path.join(top, name)).st_size
                files += 1
            except OSError:
                pass
    return {"bytes": total, "files": files}


def delete(project_dir, protected=()) -> dict:
    """Remove a project folder and everything in it, for good.

    `protected` are paths that must survive: the delete is refused when the
    project IS one of them or CONTAINS one (the projects root, the folders
    the TTS containers have mounted). Nothing goes to a trash -- the point is
    to get the disk space back, and a book's audio is tens of gigabytes.
    """
    project_dir = Path(project_dir)
    if project_dir.is_symlink():
        raise ValueError(f"{project_dir} is a link; delete the folder it points at instead.")
    if not is_project(project_dir):
        raise ValueError(f"{project_dir} is not a project -- no {MANIFEST_SUFFIX} manifest in it.")
    target = project_dir.resolve()
    for keep in protected:
        if not keep:
            continue
        keep = Path(keep).resolve()
        if keep == target or target in keep.parents:
            raise ValueError(f"{project_dir} holds {keep}, which is in use -- not deleting it.")
    usage = disk_usage(target)
    doomed = target.with_name(f".{target.name}{DELETING_SUFFIX}")
    if doomed.exists():
        shutil.rmtree(doomed)              # an earlier delete that failed part-way
    os.rename(target, doomed)
    try:
        shutil.rmtree(doomed)
    except OSError as e:
        raise OSError(f"{project_dir.name} was taken off the list, but {doomed} could not be removed "
                      f"completely ({e}). Delete that folder by hand.") from e
    return usage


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
    if uses_book_layout(project_dir):
        source = data_dir(project_dir) / SOURCE_DIR
        if title and (source / f"{title}.txt").is_file():
            return title
        found = sorted(p.stem for p in source.glob("*.txt")) if source.is_dir() else []
        return found[0] if len(found) == 1 else (title or None)
    if title and (project_dir / title / f"{title}.txt").is_file():
        return title
    found = sorted(d.name for d in project_dir.iterdir()
                   if d.is_dir() and d.name not in SUBDIRS + LEGACY_SUBDIRS + (DATA_DIR,)
                   and (d / f"{d.name}.txt").is_file())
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
    if uses_book_layout(project_dir):
        return False
    return any((project_dir / marker).exists() for marker in _NOTE_MARKERS)


def relocate_notes(project_dir, book_name: str, progress_callback=None) -> dict:
    """Move a pre-existing project's notes into `<project>/<book name>/`.

    Everything at the project root that is not the manifest, a backend's audio
    tree or one of the two pre-split mount folders belongs to the book. Same-device renames, so this is
    fast and duplicates nothing.

    Refuses rather than merges if the destination already holds an entry of
    the same name: two copies of a stage's output, and nothing here can tell
    which is current.
    """
    project_dir = Path(project_dir)
    if not book_name:
        raise ValueError("Which book these notes belong to has to be known to move them.")
    keep = {*SUBDIRS, *LEGACY_SUBDIRS, book_name, "logs"}
    dst = project_dir / book_name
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

SEED_KEYS = {"qwen": "used_seeds", "breeze": "breeze_used_seeds"}


def _seed_key(backend: str) -> str:
    if backend not in SEED_KEYS:
        raise ValueError(f"Unknown audio backend {backend!r}")
    return SEED_KEYS[backend]


def used_seeds(project_dir, backend: str = DEFAULT_BACKEND) -> dict:
    return load(project_dir)[_seed_key(backend)]


def mark_seed_used(project_dir, seed: int, owner: str, backend: str = DEFAULT_BACKEND) -> None:
    key = _seed_key(backend)

    def claim(current):
        seeds = current[key]
        owners = seeds.get(str(seed))
        if owners is None:
            owners = []
        elif isinstance(owners, str):
            owners = [owners]
        if owner not in owners:
            owners = owners + [owner]
        return {key: {**seeds, str(seed): owners}}

    save(project_dir, claim)


def seed_owners(project_dir, seed: int, backend: str = DEFAULT_BACKEND) -> list:
    owners = used_seeds(project_dir, backend).get(str(seed))
    if owners is None:
        return []
    return [owners] if isinstance(owners, str) else list(owners)


# -- which project is active -------------------------------------------------
# Resolved at CALL time, never cached into a module constant, for the same
# reason vault.default_vault() is: the UI can switch projects while the
# process is running, and a cached value leaves half the code writing into the
# project the user just closed.

CONFIG_PATH = app_paths.state("web", "config.json")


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


def server_project(project_dir=None) -> str | None:
    """The loaded project as the model servers name it: its folder's path
    under the projects root, the one folder those servers mount
    (servers/*/server/project_roots.py). Every request to them carries it, so
    a server reads and writes this project's folders and a project switch
    needs no container restart. None with no project loaded, or one outside
    the projects root -- the request then falls back to the server's fixed
    mounts, as a server without the projects folder always does."""
    project = Path(project_dir) if project_dir is not None else active_project()
    if project is None:
        return None
    try:
        return project.resolve().relative_to(projects_root().resolve()).as_posix()
    except ValueError:
        return None


def stack_root() -> Path | None:
    """The model-server stack folder this app manages with podman-compose
    (the compose file, the LLM presets, the per-project links), or None when
    it manages none -- a fresh install, or one whose servers run elsewhere.

    `AUDIOBOOK_TTS_ROOT`, then `tts_root` in web/config.json. There is no
    built-in default: it used to be one machine's path, which on any other
    machine pointed at nothing.
    """
    override = (os.environ.get("AUDIOBOOK_TTS_ROOT") or "").strip()
    if override:
        return Path(override).expanduser()
    configured = _config().get("tts_root")
    return Path(configured).expanduser() if configured else None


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

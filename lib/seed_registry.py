"""Which seeds must never be handed out again, and which are already claimed.

These are two different questions with two different scopes, and this module
used to conflate them in one file under the TTS voices root:

  BAD -- the seed renders wrong against the MODEL. A seed that comes out male
  however the instruct is worded (9110 against the "middle-aged female"
  archetype is the confirmed case) does that on every machine and in every
  book, so it is a property of the app's model, not of one user's state. Two
  files, unioned on read:

      bad_seeds.json            repo root, TRACKED and SHIPPED, curated.
      web/bad_seeds.local.json  gitignored, whatever THIS machine found.

  `mark_bad` only ever writes the local file, so a generation run never
  dirties the working tree and a pull never conflicts. Promoting a local
  discovery into the shipped list stays a deliberate act -- see bad_seeds.json.

  USED -- the seed is already somebody's voice. That only matters within one
  cast, and voices are namespaced per project now (voice_paths dropped its
  <book> segment), so two projects may safely reuse a seed. Lives in
  `<project>.absp` under `used_seeds`, via lib/projects.py.

Both halves only gate *automatic* suggestion (resolve_seed, random-draw
retries). A user typing a specific seed by hand always proceeds regardless --
that is a deliberate override, not a mistake to prevent.

While no project is loaded -- an install still on the old vault layout, or the
window between starting the server and opening a project -- `used` falls back
to the legacy machine-wide `.seed_registry.json` so nothing changes behaviour
before the migration runs. `migrate_to_project_layout` splits that file: bad
entries to the local bad-seed file, used entries into the project manifest.

PER BACKEND (2026-10-02). A Breeze voice is a different model's render of its
seed, so a seed bad against Qwen says nothing about Breeze and a seed claimed
by a Qwen voice does not block the same number for a Breeze one. Every function
takes `backend` (default: that of the project asked about, else the loaded one): Breeze keeps its bad seeds in
web/bad_seeds.breeze.local.json (nothing shipped yet) and its claims under the
manifest's `breeze_used_seeds`.

Writes hold `fileio.path_lock` across their read-modify-write. jobs.BookBusyError
does not cover either file: it is keyed on book name, and two projects
generating at once is the intended use. Without the lock, two interleaved
claims lose one seed -- and that seed then goes to a different character,
which is the one outcome this module exists to prevent.
"""
import json
import random
from pathlib import Path

import audio_backend
import fileio
import projects
import vault
import app_paths

_REPO_ROOT = Path(__file__).resolve().parent.parent

SHIPPED_BAD_PATH = _REPO_ROOT / "bad_seeds.json"
LOCAL_BAD_PATH = app_paths.state("web", "bad_seeds.local.json")
BREEZE_LOCAL_BAD_PATH = app_paths.state("web", "bad_seeds.breeze.local.json")

# Pre-migration fallback only. Still read (and still written, while no project
# is loaded) so an install that has not migrated behaves exactly as before.
LEGACY_REGISTRY_PATH = vault.env_path("AUDIOBOOK_TTS_VOICES", "/mnt/SteamSSD/ai-tts/voices") / ".seed_registry.json"

# Range for a fresh random draw (archetype "randomize" regeneration, or a
# future auto-retry after a bad seed) -- kept well clear of
# voice_generation.BASE_SEED's real-character range (1000+, currently in
# the low thousands for any real cast) and generic_cast.ARCHETYPE_BASE_SEED
# (9100-9112), so a random draw can't collide with either convention's
# likely values even before checking the registry.
RANDOM_SEED_MIN = 20000
RANDOM_SEED_MAX = 999999
_MAX_RANDOM_ATTEMPTS = 50


def _read_json(path: Path) -> dict:
    if not Path(path).is_file():
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


# -- bad seeds ---------------------------------------------------------------

def _bad_file(path: Path) -> dict:
    seeds = _read_json(path).get("seeds")
    return {str(k): v for k, v in seeds.items()} if isinstance(seeds, dict) else {}


def _backend(backend: str = None, project_dir=None) -> str:
    """`backend`, else that of the project asked about, else the loaded one's."""
    return audio_backend.validate(backend) if backend is not None else audio_backend.active(project_dir)


def _bad_paths(backend: str) -> tuple:
    """(shipped, local) bad-seed files for one backend; shipped may be None."""
    if backend == audio_backend.DEFAULT:
        return SHIPPED_BAD_PATH, LOCAL_BAD_PATH
    return None, BREEZE_LOCAL_BAD_PATH


def bad_seeds(backend: str = None) -> dict:
    """Every seed known to render wrong, shipped and local unioned.

    Local wins on a collision: a machine that has re-confirmed a shipped
    entry with a better reason should keep its own wording.
    """
    shipped, local = _bad_paths(_backend(backend))
    merged = _bad_file(shipped) if shipped else {}
    merged.update(_bad_file(local))
    return merged


def is_bad(seed, backend: str = None) -> bool:
    return str(seed) in bad_seeds(backend)


def mark_bad(seed: int, reason: str = "", backend: str = None) -> None:
    """Record that `seed` produced a confirmed-implausible result.

    Always writes the LOCAL file, never the shipped one -- see the header.
    """
    _, local = _bad_paths(_backend(backend))
    with fileio.path_lock(local):
        data = _read_json(local)
        seeds = data.get("seeds")
        if not isinstance(seeds, dict):
            seeds = {}
        seeds[str(seed)] = {"reason": reason}
        payload = {"schema": 1, "seeds": seeds}
        local.parent.mkdir(parents=True, exist_ok=True)
        fileio.atomic_write_text(local, json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))


# -- used seeds --------------------------------------------------------------

def _legacy() -> dict:
    return _read_json(LEGACY_REGISTRY_PATH)


def used_seeds(project_dir=None, backend: str = None) -> dict:
    """{seed: [owners]} for the active project, or the legacy registry's
    `used` entries while no project is loaded (Qwen only -- Breeze needs a
    project)."""
    project_dir = project_dir or projects.active_project()
    backend = _backend(backend, project_dir)
    if project_dir is not None:
        return projects.used_seeds(project_dir, backend)
    if backend != audio_backend.DEFAULT:
        return {}
    return {seed: entry.get("owners") or []
            for seed, entry in _legacy().items() if entry.get("status") == "used"}


def mark_used(seed: int, owner: str, project_dir=None, backend: str = None) -> None:
    """Record that `seed` is currently assigned to `owner` (a character or
    archetype name) -- informational, and what makes a fresh automatic
    suggestion skip it for anyone else.

    A seed already known bad stays bad: claiming it does not clear it, so a
    seed that failed the acoustic gate is still excluded from suggestions
    even once something else holds it.
    """
    project_dir = project_dir or projects.active_project()
    backend = _backend(backend, project_dir)
    if project_dir is not None:
        projects.mark_seed_used(project_dir, seed, owner, backend)
        return
    if backend != audio_backend.DEFAULT:
        return
    with fileio.path_lock(LEGACY_REGISTRY_PATH):
        registry = _legacy()
        entry = registry.setdefault(str(seed), {"status": "used", "owners": []})
        if entry.get("status") != "bad":
            entry["status"] = "used"
        if owner not in entry["owners"]:
            entry["owners"].append(owner)
        LEGACY_REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
        fileio.atomic_write_text(LEGACY_REGISTRY_PATH,
                                 json.dumps(registry, indent=2, ensure_ascii=False, sort_keys=True))


# -- the combined question ---------------------------------------------------

def status(seed: int, project_dir=None, backend: str = None) -> dict | None:
    """What is known about `seed`, in the old registry's shape, or None.

    Bad outranks used: a seed that renders wrong is worth reporting as such
    even while a character still holds it.
    """
    key = str(seed)
    backend = _backend(backend, project_dir)
    bad = bad_seeds(backend).get(key)
    if bad is not None:
        return {"status": "bad", "reason": bad.get("reason", ""),
                "owners": used_seeds(project_dir, backend).get(key) or []}
    owners = used_seeds(project_dir, backend).get(key)
    if owners is not None:
        return {"status": "used", "owners": owners}
    return None


def is_available(seed: int, project_dir=None, backend: str = None) -> bool:
    """Whether `seed` is safe to hand out as a FRESH automatic suggestion --
    not marked bad anywhere, and not already claimed in this project.

    Deliberately simple (used-or-bad both block a fresh suggestion): a caller
    that wants to reuse a seed already assigned to a SPECIFIC owner -- a
    character's own permanent identity -- does that by reading the owner's
    stored voice_seed directly, not through this function.
    """
    key = str(seed)
    backend = _backend(backend, project_dir)
    return key not in bad_seeds(backend) and key not in used_seeds(project_dir, backend)


def pick_random_available(min_val: int = RANDOM_SEED_MIN, max_val: int = RANDOM_SEED_MAX,
                          project_dir=None, backend: str = None) -> int:
    """Draw a fresh random seed not already used or marked bad. Bounded
    attempt count rather than an unbounded loop -- if the range is somehow
    exhausted (astronomically unlikely at this range size), raises rather
    than hanging.

    Draws but does NOT claim: every caller marks the seed used only once the
    generation it feeds has succeeded, so a failed attempt doesn't burn a
    seed. That leaves a check-then-act window -- two concurrent draws can
    return the same seed before either marks it. Not closed here because
    closing it means claiming on draw, which trades a rare collision for
    burning a seed on every failed attempt, and the callers' retry loops make
    failed attempts the common case. The range is 980,000 wide against a cast
    in the dozens, so a collision needs two draws to land on the same value
    inside one generation window.

    Both lookups are read once, outside the loop: at 50 attempts the previous
    version re-read the registry file up to 50 times per draw.
    """
    backend = _backend(backend, project_dir)
    bad, used = bad_seeds(backend), used_seeds(project_dir, backend)
    for _ in range(_MAX_RANDOM_ATTEMPTS):
        candidate = str(random.randint(min_val, max_val))
        if candidate not in bad and candidate not in used:
            return int(candidate)
    raise RuntimeError(f"Couldn't find an available seed in [{min_val}, {max_val}] "
                       f"after {_MAX_RANDOM_ATTEMPTS} attempts.")

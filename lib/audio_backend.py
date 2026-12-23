"""Which audio backend the loaded project renders with, and where its audio lives.

Two backends, chosen per project on the Import step:

  qwen    Qwen3-TTS designs and clones, seed-vc gives every voice a pack of 16
          emotion clips, narration picks the clip per line.
  breeze  Breeze TTS 2 designs, clones and DIRECTS -- a free-text delivery
          instruction per line -- so there is no emotion pack and no seed-vc.

Both stay supported for good. Breeze's weights licence makes everything it
renders non-commercial; Qwen's does not.

Each backend has its own tree of audio assets inside the project
(projects.BACKENDS): <project>/<backend>/{voices,audio}. The app reads and
writes those folders directly. A development stack (projects.stack_root())
mounts them into its containers through one pair of links per backend:

    ai-tts/voices,        ai-tts/output         -> <project>/qwen/{voices,audio}
    ai-tts/breeze-voices, ai-tts/breeze-output  -> <project>/breeze/{voices,audio}

Registry names are relative to those folders, so the same name means the same
clip whether it is reached directly or through the link. Text artifacts --
notes, characters.json, scripts -- are shared by both backends.

Resolved at CALL time, like projects.active_project(): the switch can change
while the process runs.
"""
import os
from pathlib import Path

import app_paths
import cards
import projects
import vault

BACKENDS = projects.BACKENDS
DEFAULT = projects.DEFAULT_BACKEND
LABELS = {"qwen": "Qwen3-TTS + seed-vc", "breeze": "Breeze TTS 2"}

# None when this app manages no stack (projects.stack_root()). Read once:
# tts_mounts and the tests treat it as a module constant.
TTS_ROOT = projects.stack_root()

# Link name under TTS_ROOT -> (backend, project subfolder it points at), and the
# env var that overrides where the app itself reads that tree. The Qwen
# variables are the ones voice_paths and narration have always honoured.
LINKS = {
    "voices": ("qwen", projects.VOICES_DIR, "AUDIOBOOK_TTS_VOICES"),
    "output": ("qwen", projects.AUDIO_DIR, "AUDIOBOOK_TTS_OUTPUT"),
    "breeze-voices": ("breeze", projects.VOICES_DIR, "AUDIOBOOK_BREEZE_VOICES"),
    "breeze-output": ("breeze", projects.AUDIO_DIR, "AUDIOBOOK_BREEZE_OUTPUT"),
}

# Jobs a Breeze project refuses, and why: the emotion pool and packs are
# seed-vc's, which Breeze replaces outright -- delivery is directed per line,
# so there is nothing to convert. Voice design (Step 3) and narration (Step 5)
# run on either backend (lib/breeze_narration.py).
_NO_PACKS = "Breeze has no emotion packs -- it directs each line's delivery instead, so this step is not needed"
QWEN_ONLY_JOBS = {kind: _NO_PACKS for kind in ("pool_clip", "pool_clip_batch",
                                               "emotion_pack", "emotion_pack_clip", "emotion_pack_batch")}


class BackendError(ValueError):
    """A backend that does not exist, or a step the active one cannot run.
    The message is written to be shown to a user as-is."""


def validate(backend: str) -> str:
    if backend not in BACKENDS:
        raise BackendError(f"Unknown audio backend {backend!r} -- expected one of {', '.join(BACKENDS)}.")
    return backend


def active(project_dir=None) -> str:
    """The loaded project's backend. Qwen when no project is loaded (the old
    vault layout predates Breeze) or when the manifest holds anything else."""
    project_dir = project_dir if project_dir is not None else projects.active_project()
    if project_dir is None:
        return DEFAULT
    value = projects.load(project_dir).get("audio_backend")
    return value if value in BACKENDS else DEFAULT


def resolve(backend: str = None) -> str:
    return validate(backend) if backend is not None else active()


def set_active(project_dir, backend: str) -> str:
    projects.save(project_dir, {"audio_backend": validate(backend)})
    return backend


def for_new_project() -> str:
    """The backend a new project starts on: the one this machine has servers
    for. Setup installs Breeze alone unless Qwen is ticked too, and a new book
    then started on an engine that was not there ("TTS 0 cards", 2026-12-24)."""
    if cards.of("breeze") and not cards.of("tts"):
        return "breeze"
    return DEFAULT


def link_names(backend: str) -> dict:
    """{"voices": link name, "output": link name} for one backend."""
    validate(backend)
    return {("voices" if sub == projects.VOICES_DIR else "output"): name
            for name, (b, sub, _) in LINKS.items() if b == backend}


def _project_folder(project_dir, name: str) -> Path:
    """The project folder link `name` stands for (projects.voices_dir/audio_dir)."""
    backend, sub, _ = LINKS[name]
    return (projects.voices_dir if sub == projects.VOICES_DIR else projects.audio_dir)(project_dir, backend)


def legacy_root(name: str) -> Path:
    """The machine-wide tree that link `name` stands for when no project is
    loaded (the old vault layout): its env override, else the link itself in
    the managed stack, else a folder under the state dir. Module constants
    (voice_paths.VOICES_ROOT, narration._OUTPUT_ROOT...) are built from this,
    once, and tests patch them."""
    base = TTS_ROOT if TTS_ROOT is not None else app_paths.state("local", "no-project-audio")
    return vault.env_path(LINKS[name][2], str(base / name))


def mount_root(backend: str, kind: str, legacy: Path = None) -> Path:
    """Where the app reads/writes `kind` ("voices" or "output") for `backend`:

      1. the link's env override, when set -- for Qwen through `legacy`, the
         caller's module constant, which was built from that same variable
         and which tests patch;
      2. the loaded project's own folder, <project>/<backend>/{voices,audio};
      3. no project loaded: `legacy`, which only Qwen has.

    Straight to the project folder rather than through the stack's link: the
    link only exists where this app manages a stack, and a project load
    repoints it before the project becomes the loaded one (server.py's
    _switch_project, which rolls back on failure) -- so the two agree. A
    CLI or test that pins another project with AUDIOBOOK_PROJECT gets that
    project's folders, where the link would have handed it the loaded one's.
    """
    name = link_names(backend)[kind]
    env = LINKS[name][2]
    if (os.environ.get(env) or "").strip():
        if legacy is not None and backend == DEFAULT:
            return legacy
        return vault.env_path(env, "")
    project = projects.active_project()
    if project is not None:
        return _project_folder(project, name)
    if legacy is not None and backend == DEFAULT:
        return legacy
    raise BackendError(f"No project is loaded -- the {LABELS[backend]} folders belong to a project. "
                       f"Open or create one first (Step 1).")


def _book_audio(vault_path, book_name: str, backend: str, kind: str) -> Path:
    """`kind` ("narration" or "export") of one book for `backend`.

    In a project: projects.narration_dir / export_dir. On the old vault
    layout (no project loaded, or a test's plain directory) the book's own
    folder, as it always was -- and only Qwen exists there.
    """
    vault_path = Path(vault_path)
    if not projects.is_project(vault_path):
        # Only Qwen exists on the old layout, so an unspecified backend means
        # Qwen here whatever the loaded project is switched to.
        if backend is not None and validate(backend) != DEFAULT:
            raise BackendError(f"{LABELS[backend]} needs a project -- this book is still on the old vault layout.")
        return vault_path / book_name / kind
    backend = resolve(backend)
    # A project whose audio has not been moved into qwen/ yet (it moves on the
    # next load, with the containers stopped) keeps working where it is:
    # reading the empty qwen/ tree instead would report the book unrendered
    # and re-render it.
    if backend == DEFAULT and projects.book_audio_is_legacy(vault_path, book_name):
        return vault_path / book_name / kind
    if kind == "narration":
        return projects.narration_dir(vault_path, book_name, backend)
    return projects.export_dir(vault_path, book_name, backend)


def narration_dir(vault_path, book_name: str, backend: str = None) -> Path:
    """One book's chapter audio and narration manifests for `backend`
    (default: the loaded project's)."""
    return _book_audio(vault_path, book_name, backend, "narration")


def export_dir(vault_path, book_name: str, backend: str = None) -> Path:
    """One book's finished exports for `backend` (default: the loaded project's)."""
    return _book_audio(vault_path, book_name, backend, "export")


def book_audio_trees(vault_path, book_name: str) -> list:
    """[(backend, narration dir, export dir)] for every backend that can exist
    here -- for the label-keyed operations (renumbering, deleting a volume)
    that must reach every tree, not just the active one."""
    backends = BACKENDS if projects.is_project(vault_path) else (DEFAULT,)
    return [(b, narration_dir(vault_path, book_name, b), export_dir(vault_path, book_name, b)) for b in backends]


def require_job(kind: str) -> None:
    """Refuse a Qwen-only job while the project is switched to Breeze."""
    backend = active()
    if backend != DEFAULT and kind in QWEN_ONLY_JOBS:
        raise BackendError(
            f"This project is switched to {LABELS[backend]}. {QWEN_ONLY_JOBS[kind]}. Switch back to "
            f"{LABELS[DEFAULT]} on the Import step to use it.")

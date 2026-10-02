"""Which audio backend the loaded project renders with, and where its audio lives.

Two backends, chosen per project on the Import step:

  qwen    Qwen3-TTS designs and clones, seed-vc gives every voice a pack of 16
          emotion clips, narration picks the clip per line.
  breeze  Breeze TTS 2 designs, clones and DIRECTS -- a free-text delivery
          instruction per line -- so there is no emotion pack and no seed-vc.

Both stay supported for good. Breeze's weights licence makes everything it
renders non-commercial; Qwen's does not.

Each backend has its own tree of audio assets inside the project
(projects.BACKENDS), and its own pair of ai-tts links that its containers
mount:

    ai-tts/voices,        ai-tts/output         -> <project>/qwen/{voices,audio}
    ai-tts/breeze-voices, ai-tts/breeze-output  -> <project>/breeze/{voices,audio}

The Qwen pair keeps the names it always had, so every Qwen code path and the
registry names it produced are untouched by the split. Text artifacts --
notes, characters.json, scripts -- are shared by both backends.

Resolved at CALL time, like projects.active_project(): the switch can change
while the process runs.
"""
import os
from pathlib import Path

import projects
import vault

BACKENDS = projects.BACKENDS
DEFAULT = projects.DEFAULT_BACKEND
LABELS = {"qwen": "Qwen3-TTS + seed-vc", "breeze": "Breeze TTS 2"}

TTS_ROOT = vault.env_path("AUDIOBOOK_TTS_ROOT", "/mnt/SteamSSD/ai-tts")

# Link name under TTS_ROOT -> (backend, project subfolder it points at), and the
# env var that overrides where the app itself reads that tree. The Qwen
# variables are the ones voice_paths and narration have always honoured.
LINKS = {
    "voices": ("qwen", projects.VOICES_DIR, "AUDIOBOOK_TTS_VOICES"),
    "output": ("qwen", projects.AUDIO_DIR, "AUDIOBOOK_TTS_OUTPUT"),
    "breeze-voices": ("breeze", projects.VOICES_DIR, "AUDIOBOOK_BREEZE_VOICES"),
    "breeze-output": ("breeze", projects.AUDIO_DIR, "AUDIOBOOK_BREEZE_OUTPUT"),
}

# Jobs a Breeze project refuses, and why. The emotion pool and packs are
# seed-vc's, which Breeze replaces outright: delivery is directed per line, so
# there is nothing to convert. Narration comes in phase 4 of the Breeze work;
# until then a Breeze project refuses it rather than rendering Qwen audio into
# the Breeze tree, where it would be mistaken for Breeze output. Voice design
# (Step 3) runs on either backend.
_NO_PACKS = "Breeze has no emotion packs -- it directs each line's delivery instead, so this step is not needed"
_LATER = "Breeze narration is still being built"
QWEN_ONLY_JOBS = {
    **{kind: _NO_PACKS for kind in ("pool_clip", "pool_clip_batch",
                                    "emotion_pack", "emotion_pack_clip", "emotion_pack_batch")},
    **{kind: _LATER for kind in ("narration", "narration_batch", "reassemble")},
}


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


def link_names(backend: str) -> dict:
    """{"voices": link name, "output": link name} for one backend."""
    validate(backend)
    return {("voices" if sub == projects.VOICES_DIR else "output"): name
            for name, (b, sub, _) in LINKS.items() if b == backend}


def mount_root(backend: str, kind: str) -> Path:
    """Where the app reads/writes `kind` ("voices" or "output") for `backend`:
    the ai-tts link its containers mount, or the env override for it.

    voice_paths.VOICES_ROOT and narration's _OUTPUT_MOUNT_ROOT are this same
    path for Qwen, computed once at import -- they stay, because callers and
    tests patch them; voice_paths.root() and narration._mount_root() route to
    them for Qwen and here for Breeze.
    """
    name = link_names(backend)[kind]
    env = LINKS[name][2]
    if (os.environ.get(env) or "").strip():
        return vault.env_path(env, str(TTS_ROOT / name))
    link = TTS_ROOT / name
    # Never hand out the link's path while the link is missing: the first
    # write would create a REAL directory there, which repoint() then refuses
    # to replace (it looks like un-migrated data) -- found when a test wrote
    # 90 clips into ai-tts/breeze-voices before any project load had made the
    # link. Loading the project creates both pairs.
    if backend != DEFAULT and not link.is_symlink():
        raise BackendError(f"The {LABELS[backend]} folders are not mounted for this project yet -- "
                           f"load the project again (Step 1) to set them up.")
    return link


def book_audio_dir(vault_path, book_name: str, backend: str = None) -> Path:
    """The folder holding one book's narration/ and export/ for `backend`.

    Inside a project that is `<project>/<backend>/<book>/`. On the old vault
    layout (no project loaded, or a test's plain directory) it is the book's
    own folder, as it always was -- and only Qwen exists there.
    """
    vault_path = Path(vault_path)
    if not projects.is_project(vault_path):
        # Only Qwen exists on the old layout, so an unspecified backend means
        # Qwen here whatever the loaded project is switched to.
        if backend is not None and validate(backend) != DEFAULT:
            raise BackendError(f"{LABELS[backend]} needs a project -- this book is still on the old vault layout.")
        return vault_path / book_name
    backend = resolve(backend)
    # A project whose audio has not been moved into qwen/ yet (it moves on the
    # next load, with the containers stopped) keeps working where it is:
    # reading the empty qwen/ tree instead would report the book unrendered
    # and re-render it.
    if backend == DEFAULT and projects.book_audio_is_legacy(vault_path, book_name):
        return vault_path / book_name
    return projects.backend_book_dir(vault_path, book_name, backend)


def book_audio_dirs(vault_path, book_name: str) -> list:
    """[(backend, folder)] for every backend that can exist here -- for the
    label-keyed operations (renumbering, deleting a volume) that must reach
    every tree, not just the active one."""
    vault_path = Path(vault_path)
    if not projects.is_project(vault_path):
        return [(DEFAULT, vault_path / book_name)]
    return [(b, book_audio_dir(vault_path, book_name, b)) for b in BACKENDS]


def require_job(kind: str) -> None:
    """Refuse a Qwen-only job while the project is switched to Breeze."""
    backend = active()
    if backend != DEFAULT and kind in QWEN_ONLY_JOBS:
        raise BackendError(
            f"This project is switched to {LABELS[backend]}. {QWEN_ONLY_JOBS[kind]}. Switch back to "
            f"{LABELS[DEFAULT]} on the Import step to use it.")

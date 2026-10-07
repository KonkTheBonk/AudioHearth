"""Move one book from the four-way split into a self-contained project folder.

Before, a book lived in four places that knew about each other by absolute
path -- see lib/projects.py's header. This walks that apart exactly once per
book and leaves the app pointing at the result.

Nothing is regenerated and nothing is deleted. The two TTS trees are shared
between books, so they are DISPLACED rather than moved: `ai-tts/voices` is
renamed to `ai-tts/voices.pre-project-<stamp>`, this book's subtree is moved
out of it into the project, and a symlink takes its place. Every other book's
voices stay in the displaced folder, waiting for their own migration -- which
is also what makes this reversible by hand if something goes wrong.

Registry names are deliberately NOT rewritten. A voice is registered as
`<book>/<category>/<name>/<slug>`, and narration's chunk hash is
`text|voice_name|seed|temperature` -- so shortening the name would change
every hash in every manifest and invalidate a finished render (17 GB of it,
on the book this was written for). The project folder is per-book anyway, so
the `<book>` segment inside it is one redundant directory level and nothing
more. Dropping it is a separate change that has to rewrite manifests too.

Re-registration is a VERIFICATION here, not a ritual. The TTS server's voice
registry is a live disk scan -- `VoiceRegistry.list()` rglobs its root on
every call and `exists()` stats the file -- so a wav that lands under the
mount with its `.reference.txt` beside it is registered by construction.
What the sidecar trap actually catches is a pack assembled from bytes that
the server never saw; a complete pair that is MOVED under the same mount is
fine. So this checks the count and re-registers only what is genuinely
missing, rather than pushing 1,500 clips back over HTTP to prove a point.
"""
import json
import os
import shutil
import time
from pathlib import Path

import projects
import seed_registry
import tts_mounts
import vault
import app_paths

# Everything under web/data belonging to one book. Globbed rather than listed
# because the set has grown -- .txt, .chapters.json, .volumes.json,
# .hygiene.json, .export.json -- and a forgotten suffix is a file left behind
# that the migrated project then silently regenerates from nothing.
_BOOK_FILE_GLOB = "{name}.*"


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _report(progress_callback, message, **extra):
    print(f"  {message}")
    if progress_callback:
        progress_callback({"message": message, **extra})


def _dir_size(path: Path) -> int:
    if not path.is_dir():
        return 0
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def sources(book_name: str, vault_path=None, data_dir=None) -> dict:
    """The four trees this book currently occupies, whether or not each
    exists. Separated from `plan` so the migration and its dry run cannot
    disagree about what they are looking at."""
    vault_path = Path(vault_path) if vault_path else vault.default_vault()
    # The RAW configured value, deliberately not config.output_dir() -- that
    # one redirects into the project, which is the thing being created here.
    default_data = app_paths.state("web", "data")
    data_dir = Path(data_dir) if data_dir else Path(projects.configured("output_dir", str(default_data)))
    return {
        "notes": vault_path / book_name,
        "book": data_dir,
        "voices": tts_mounts.link_path("voices") / book_name,
        "audio": tts_mounts.link_path("output") / "narration" / book_name,
    }


def plan(book_name: str, projects_root=None, vault_path=None, data_dir=None) -> dict:
    """What migrating `book_name` would do. Reads only.

    Worth running first because the notes tree is usually on a different
    filesystem from the projects root (an Obsidian vault under $HOME, a
    projects root on the SSD), which makes that leg a real copy rather than a
    rename -- gigabytes and minutes, not milliseconds.
    """
    root = Path(projects_root) if projects_root else projects.projects_root()
    project_dir = root / book_name
    src = sources(book_name, vault_path, data_dir)
    book_files = sorted(src["book"].glob(_BOOK_FILE_GLOB.format(name=book_name))) if src["book"].is_dir() else []
    upload_dir = src["book"] / "_uploads"
    uploads = sorted(upload_dir.glob(f"{book_name}.*")) if upload_dir.is_dir() else []

    moves, problems = [], []
    for key in ("notes", "voices", "audio"):
        path = src[key]
        if path.is_dir():
            moves.append({"what": key, "from": str(path), "bytes": _dir_size(path),
                          "same_device": path.stat().st_dev == root.stat().st_dev if root.exists() else False})
        else:
            problems.append(f"no {key} found at {path}")
    moves.append({"what": "book", "from": str(src["book"]),
                  "files": [p.name for p in book_files] + [f"_uploads/{p.name}" for p in uploads],
                  "bytes": sum(p.stat().st_size for p in book_files + uploads)})

    if projects.is_project(project_dir):
        problems.append(f"{project_dir} is already a project -- migrating would write into it.")
    total = sum(m.get("bytes", 0) for m in moves)
    try:
        free = shutil.disk_usage(root if root.exists() else root.parent).free
    except OSError:
        free = None
    # Only the cross-device legs actually consume new space; a same-device
    # move is a rename. Checked against the total anyway, because getting this
    # wrong means running out of disk halfway through a 17 GB move.
    if free is not None and free < total:
        problems.append(f"{root} has {free / 1e9:.1f} GB free, and this would move {total / 1e9:.1f} GB.")
    return {"book_name": book_name, "project_dir": str(project_dir), "moves": moves,
            "total_bytes": total, "free_bytes": free, "problems": problems}


def _move_into(src: Path, dst: Path, progress_callback=None) -> None:
    """Move every entry of `src` into `dst`, leaving `src` empty.

    Entry by entry rather than moving the directory itself, because `dst`
    already exists (the project skeleton) and shutil.move onto an existing
    directory nests instead of merging.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir()):
        target = dst / entry.name
        if target.exists():
            raise FileExistsError(f"{target} already exists -- refusing to merge over it.")
        shutil.move(str(entry), str(target))
        _report(progress_callback, f"moved {entry.name}")


def _displace(link_name: str, progress_callback=None) -> str | None:
    """Move a shared TTS tree aside so a symlink can take its name.

    Renamed rather than emptied: every OTHER book's voices and rendered
    chunks are in there, and they have to survive intact until each of them
    is migrated in turn. Returns where it went, or None if the name is
    already a symlink (a second migration on this machine).
    """
    path = tts_mounts.link_path(link_name)
    if path.is_symlink():
        return None
    displaced = path.parent / f"{link_name}.pre-project-{_stamp()}"
    path.rename(displaced)
    _report(progress_callback, f"displaced {path} -> {displaced.name}")
    return str(displaced)


def migrate(book_name: str, projects_root=None, vault_path=None, data_dir=None,
            progress_callback=None, restart: bool = True) -> dict:
    """Move `book_name` into its own project folder and load it.

    Refuses rather than merges at every step where a destination already
    exists: a half-migrated book that quietly absorbed someone else's files
    is far worse than one that stopped.
    """
    root = Path(projects_root) if projects_root else projects.projects_root()
    preview = plan(book_name, root, vault_path, data_dir)
    if preview["problems"]:
        raise RuntimeError("Cannot migrate: " + "; ".join(preview["problems"]))

    src = sources(book_name, vault_path, data_dir)
    root.mkdir(parents=True, exist_ok=True)

    # FIRST, before a single file moves. The TTS containers have both of the
    # trees below bind-mounted; renaming a live mount source out from under
    # them wedged podman on the first real run of this -- `podman stop`
    # deadlocked in futex_wait and never returned, holding podman's lock, so
    # every podman command on the machine hung afterwards while the
    # containers went on serving the OLD directory with nothing saying so.
    if restart:
        _report(progress_callback, "stopping the TTS containers...", step="stop")
        tts_mounts.stop_containers()

    project_dir = projects.create(root, book_name)
    _report(progress_callback, f"created {project_dir}", step="create")

    # 1 + 2. Notes into the project's LLM data, the source text into its
    # source data (the book layout, lib/projects.py).
    notes_dst = projects.llm_dir(project_dir, book_name)
    source_dst = projects.source_dir(project_dir, book_name)
    notes_dst.mkdir(parents=True, exist_ok=True)

    _report(progress_callback, f"moving notes from {src['notes']}...", step="notes")
    _move_into(src["notes"], notes_dst, progress_callback)
    src["notes"].rmdir()

    # The vault kept narration/ and export/ inside the notes tree; in a project
    # they belong to the Qwen audio tree (projects.BACKENDS) -- everything
    # rendered before Breeze existed was rendered by Qwen.
    for sub, dst in (("narration", projects.narration_dir(project_dir, book_name, "qwen")),
                     ("export", projects.export_dir(project_dir, book_name, "qwen"))):
        moved_from = notes_dst / sub
        if moved_from.is_dir():
            if dst.is_dir() and not any(dst.iterdir()):
                dst.rmdir()
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(moved_from, dst)
            _report(progress_callback, f"moved {sub}/ into the Qwen audio tree", step="notes")

    _report(progress_callback, "moving the book text and upload...", step="book")
    source_dst.mkdir(parents=True, exist_ok=True)
    for path in sorted(src["book"].glob(_BOOK_FILE_GLOB.format(name=book_name))):
        shutil.move(str(path), str(source_dst / path.name))
    upload_src = src["book"] / "_uploads"
    if upload_src.is_dir():
        (source_dst / "_uploads").mkdir(exist_ok=True)
        for path in sorted(upload_src.glob(f"{book_name}.*")):
            shutil.move(str(path), str(source_dst / "_uploads" / path.name))

    # 3 + 4. the two shared TTS trees
    _report(progress_callback, "moving reference clips...", step="voices")
    voices_displaced = _displace("voices", progress_callback)
    if voices_displaced:
        moved_from = Path(voices_displaced) / book_name
        dst = projects.voices_dir(project_dir) / book_name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if moved_from.is_dir():
            shutil.move(str(moved_from), str(dst))

    _report(progress_callback, "moving rendered chunks...", step="audio")
    audio_displaced = _displace("output", progress_callback)
    if audio_displaced:
        moved_from = Path(audio_displaced) / "narration" / book_name
        dst = projects.audio_dir(project_dir) / "narration" / book_name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if moved_from.is_dir():
            shutil.move(str(moved_from), str(dst))

    # Only now that both names are free can the links take their place.
    tts_mounts.repoint(project_dir)
    _report(progress_callback, f"mounts now point at {project_dir}", step="mounts")

    # 5. seeds. Bad ones are a property of the model, so they go to this
    # machine's local bad-seed file whichever book found them; used ones are
    # this cast's and go in the manifest.
    seeds = split_seed_registry(project_dir, book_name,
                                Path(voices_displaced) / ".seed_registry.json" if voices_displaced else None)
    _report(progress_callback, f"seeds: {seeds['bad']} bad -> local file, {seeds['used']} used -> manifest",
            step="seeds")

    # 6. load it. The symlinks are already in place, so all that is left is
    # rebinding the containers -- podman resolves a bind-mount source at
    # container creation, so a running container still holds the old one.
    projects.save(project_dir, {"name": book_name,
                                "source": {"filename": f"{book_name}.txt", "imported": _stamp()}})
    projects.set_active(project_dir, book_name=book_name)
    _report(progress_callback, f"loaded project {book_name}", step="load")

    bound = None
    if restart:
        _report(progress_callback, "starting the TTS containers on the new mounts...", step="containers")
        tts_mounts.start_containers()
        # Asked, not assumed. The whole migration is worthless if the server
        # is still serving the previous tree, and that failure is otherwise
        # completely silent -- narration renders, with the wrong registry.
        bound = tts_mounts.verify_bound(project_dir)
        _report(progress_callback,
                f"TTS server is serving {bound['serving']} voice(s) for {bound['on_disk']} on disk"
                + ("" if bound.get("bound") else f" -- {bound.get('detail') or bound.get('error')}"),
                step="verify")

    return {"project_dir": str(project_dir), "seeds": seeds, "bound": bound,
            "displaced": {"voices": voices_displaced, "audio": audio_displaced},
            "moved_bytes": preview["total_bytes"]}


def split_seed_registry(project_dir, book_name: str, legacy_path=None) -> dict:
    """Split the old machine-wide `.seed_registry.json` in two.

    `bad` entries describe the MODEL and are kept for every future project,
    in web/bad_seeds.local.json -- local rather than the shipped file because
    an automatic F0-gate finding carrying one book's character names is
    evidence about a run, not yet evidence about the model. `used` entries
    are this cast's and land in the project manifest, filtered by owner so a
    sibling book's claims do not follow this one around.
    """
    legacy_path = Path(legacy_path) if legacy_path else seed_registry.LEGACY_REGISTRY_PATH
    if not legacy_path.is_file():
        return {"bad": 0, "used": 0, "source": str(legacy_path)}
    try:
        registry = json.loads(legacy_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"bad": 0, "used": 0, "source": str(legacy_path)}

    bad = used = 0
    claimed = {}
    for seed, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "bad":
            seed_registry.mark_bad(int(seed), entry.get("reason", ""))
            bad += 1
            continue
        owners = [o for o in (entry.get("owners") or []) if str(o).startswith(f"{book_name}/")]
        if owners:
            claimed[str(seed)] = owners
            used += 1
    if claimed:
        projects.save(project_dir, {"used_seeds": {**projects.used_seeds(project_dir), **claimed}})
    return {"bad": bad, "used": used, "source": str(legacy_path)}


def verify_registration(book_name: str, expected_names=None) -> dict:
    """Which voices the TTS server can actually see after a move.

    The registry is a disk scan, so this should come back empty -- and when
    it does not, the failure it is catching is silent: every line for that
    character fails to narrate with nothing reporting why.
    """
    import tts
    registered = {v["name"] for v in tts.list_voices()}
    on_disk = set()
    root = tts_mounts.link_path("voices")
    for wav in root.rglob("*.wav"):
        on_disk.add(wav.relative_to(root).with_suffix("").as_posix())
    expected = set(expected_names) if expected_names is not None else on_disk
    missing = sorted(expected - registered)
    no_sidecar = sorted(name for name in expected
                        if not (root / f"{name}.reference.txt").is_file())
    return {"registered": len(registered), "on_disk": len(on_disk),
            "missing": missing, "missing_reference_text": no_sidecar}

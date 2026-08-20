"""One-time rename of a project's chapter-keyed artifacts when it stops
being a single book and becomes book 1 of a series.

Only *book-specific* things move. Chapter folders, scripts, narration
manifests/wavs and the per-chapter TTS output dirs are keyed by a chapter
label, so they gain the "B1 " prefix. Everything shared between books --
characters.json, Characters/*.md, every voice clip, emotion pack, generic
pool entry, the seed registry -- keeps its name, because all of it is keyed
by character name, not by chapter.

Chapter labels *referenced inside* those shared files are still rewritten,
so they keep pointing at the renamed artifacts:
  - characters.json's chapters_present
  - Characters/<Name>.md's chapters_present frontmatter and its
    "Appears in" wikilinks, which point straight at the note folders
  - each per-chapter note's own `chapter:` frontmatter (run_phase_b derives
    chapters_present from exactly that field)

The subtle part is Phase B's reuse checkpoints. `_hash_notes` covers each
note's `note_path` and `chapter`, both of which this rename changes -- so
left alone, every character's member_notes_hash and the B1 clusters
checkpoint would go stale and force a full LLM re-consolidation of the
entire cast. This module therefore recomputes and rewrites those hashes
after renaming, making the whole migration free of LLM work: Phase B then
re-consolidates only the characters that genuinely gained new notes.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import character_modeling
import fileio

NARRATION_OUTPUT_ROOT = Path("/mnt/SteamSSD/ai-tts/output/narration")


def _bare_label(label: str) -> str:
    """'B2 3.01' -> '3.01'; an unprefixed label is returned unchanged."""
    return re.sub(r"^B\d+ ", "", label)


def _label_map(text: str, chapters: list) -> dict:
    """{old_label: new_label} for every unit in a project that is about to
    become volume 1. Derived from the same merge_short_chapters units the
    rest of the pipeline uses, so it can never disagree with them."""
    units = character_modeling.merge_short_chapters(chapters, text=text)
    return {u["label"]: f"B1 {u['label']}" for u in units}


def volume_labels(text: str, chapters: list, volume: int) -> list:
    """The unit labels belonging to one volume, in order."""
    units = character_modeling.merge_short_chapters(chapters, text=text)
    return [u["label"] for u in units if u.get("volume", 1) == volume]


def renumber_label_map(labels: list, new_volume: int) -> dict:
    """{old_label: new_label} moving a set of labels to another book number,
    e.g. removing Book 2 of 3 renumbers Book 3's 'B3 1.01' to 'B2 1.01'."""
    return {lbl: f"B{new_volume} {_bare_label(lbl)}" for lbl in labels
            if lbl != f"B{new_volume} {_bare_label(lbl)}"}


def _stage_renames(book_dir: Path, book_name: str, label_map: dict) -> tuple:
    """(renames, conflicts) for one label map. A conflict means the target
    already exists and is not itself being renamed away in the same pass."""
    renames, conflicts = [], []
    sources = {f"Chapter {old}" for old in label_map}

    def stage(src: Path, dst: Path):
        if not src.exists():
            return
        # A target that is itself a source in this same map is not a real
        # conflict -- the two-phase rename in apply_label_map resolves it.
        if dst.exists() and dst.name not in sources and dst.name not in {f"Chapter {o}.json" for o in label_map}:
            conflicts.append(str(dst))
            return
        renames.append((src, dst))

    for old, new in label_map.items():
        stage(book_dir / f"Chapter {old}", book_dir / f"Chapter {new}")
        stage(book_dir / "script" / f"Chapter {old}.json", book_dir / "script" / f"Chapter {new}.json")
        stage(book_dir / "script" / f"Chapter {old}.json.hash", book_dir / "script" / f"Chapter {new}.json.hash")
        stage(book_dir / "narration" / f"Chapter {old}.manifest.json", book_dir / "narration" / f"Chapter {new}.manifest.json")
        stage(book_dir / "narration" / f"Chapter {old}.wav", book_dir / "narration" / f"Chapter {new}.wav")
        stage(NARRATION_OUTPUT_ROOT / book_name / old, NARRATION_OUTPUT_ROOT / book_name / new)

    return renames, conflicts


def plan_migration(vault_path: Path, book_name: str, text: str, chapters: list) -> dict:
    """Everything the first-append migration would do, without doing it."""
    label_map = _label_map(text, chapters)
    book_dir = vault_path / book_name
    renames, conflicts = _stage_renames(book_dir, book_name, label_map)

    rewrites = []
    if (book_dir / "characters.json").is_file():
        rewrites.append(book_dir / "characters.json")
    rewrites.extend(sorted((book_dir / "Characters").glob("*.md")))
    for old in label_map:
        rewrites.extend(sorted((book_dir / f"Chapter {old}").glob("*.md")))

    return {"renames": renames, "rewrites": rewrites, "label_map": label_map, "conflicts": conflicts}


def volume_impact(vault_path: Path, book_name: str, labels: list) -> dict:
    """What removing/replacing a volume would destroy -- the numbers behind
    the UI's typed confirmation. Read-only."""
    book_dir = vault_path / book_name
    clips = seconds = scripted = 0
    chapters_with_audio = 0
    for label in labels:
        manifest = book_dir / "narration" / f"Chapter {label}.manifest.json"
        if manifest.is_file():
            try:
                m = json.loads(manifest.read_text(encoding="utf-8"))
                clips += sum(1 for c in m.get("chunks", []) if c.get("status") == "done")
            except (json.JSONDecodeError, OSError):
                pass
        wav = book_dir / "narration" / f"Chapter {label}.wav"
        if wav.is_file():
            chapters_with_audio += 1
            try:
                seconds += float(subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
                    capture_output=True, text=True, check=True).stdout.strip())
            except (subprocess.CalledProcessError, ValueError, FileNotFoundError):
                pass
        script = book_dir / "script" / f"Chapter {label}.json"
        if script.is_file():
            scripted += 1
    return {"chapters": len(labels), "scripted_chapters": scripted,
            "chapters_with_audio": chapters_with_audio, "clips": clips,
            "audio_seconds": round(seconds, 1)}


def delete_volume_artifacts(vault_path: Path, book_name: str, labels: list, progress_callback=None) -> dict:
    """Delete every chapter-keyed artifact belonging to one volume.

    Only touches things keyed by a chapter label. The shared, name-keyed
    world -- characters.json, Characters/*.md, voice clips, emotion packs,
    the seed registry -- is deliberately left completely alone: those are
    shared with the other books, and a character who only appeared in the
    removed book keeps their voice so re-adding it costs no regeneration.
    """
    book_dir = vault_path / book_name
    removed = 0
    for label in labels:
        targets = [
            book_dir / f"Chapter {label}",
            book_dir / "script" / f"Chapter {label}.json",
            book_dir / "script" / f"Chapter {label}.json.hash",
            book_dir / "narration" / f"Chapter {label}.manifest.json",
            book_dir / "narration" / f"Chapter {label}.wav",
            NARRATION_OUTPUT_ROOT / book_name / label,
        ]
        for t in targets:
            if t.is_dir():
                shutil.rmtree(t, ignore_errors=True)
                removed += 1
            elif t.exists():
                t.unlink(missing_ok=True)
                removed += 1
    if progress_callback:
        progress_callback({"message": f"Deleted {removed} artifact(s) for {len(labels)} chapter(s)."})
    return {"removed": removed}


def apply_label_map(vault_path: Path, book_name: str, label_map: dict, progress_callback=None) -> dict:
    """Rename one set of chapter labels to another and repoint every
    reference at them. Used both by the first-append B1 migration and by
    renumbering a later book after an earlier one is removed.

    Renames go through a temporary prefix when a target is also a source in
    the same map (removing Book 1 of 3 maps B2->B1 *and* B3->B2, where B2 is
    both), so no rename can ever clobber a path another one still needs.
    """
    if not label_map:
        return {"renamed": 0, "rewritten": 0}
    book_dir = vault_path / book_name
    targets = set(label_map.values())
    needs_two_phase = any(src in targets for src in label_map)

    def do(mapping):
        renames, conflicts = _stage_renames(book_dir, book_name, mapping)
        if conflicts:
            raise RuntimeError(f"Refusing to rename: target already exists, e.g. {conflicts[0]}")
        for src, dst in renames:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        return len(renames)

    # Per-chapter notes carry their own `chapter:` frontmatter, rewritten
    # while the folders are still at their current paths.
    rewritten = 0
    for old in label_map:
        for note in sorted((book_dir / f"Chapter {old}").glob("*.md")):
            rewritten += _rewrite_note_chapter_field(note, label_map)

    if needs_two_phase:
        tmp_map = {old: f"__mig__{i}" for i, old in enumerate(label_map)}
        renamed = do(tmp_map)
        do({tmp: label_map[old] for old, tmp in tmp_map.items()})
    else:
        renamed = do(label_map)

    db_path = book_dir / "characters.json"
    if db_path.is_file():
        fileio.atomic_write_text(db_path, _rewrite_labels_in_text(db_path.read_text(encoding="utf-8"), label_map))
        rewritten += 1
    for note in sorted((book_dir / "Characters").glob("*.md")):
        fileio.atomic_write_text(note, _rewrite_labels_in_text(note.read_text(encoding="utf-8"), label_map))
        rewritten += 1

    refreshed = _refresh_reuse_hashes(vault_path, book_name)
    if progress_callback:
        progress_callback({"message": f"Renamed {renamed} path(s); repointed {rewritten} file(s); refreshed {refreshed} reuse hash(es)."})
    return {"renamed": renamed, "rewritten": rewritten, "hashes_refreshed": refreshed}


def _rewrite_note_chapter_field(path: Path, label_map: dict) -> bool:
    """Point one per-chapter note's `chapter:` frontmatter at its new label."""
    content = path.read_text(encoding="utf-8")
    for old, new in label_map.items():
        needle = f'chapter: {json.dumps(old, ensure_ascii=False)}\n'
        if needle in content:
            content = content.replace(needle, f'chapter: {json.dumps(new, ensure_ascii=False)}\n', 1)
            fileio.atomic_write_text(path, content)
            return True
    return False


def _rewrite_labels_in_text(content: str, label_map: dict) -> str:
    """Rewrite chapters_present entries and [[Chapter <label>/...]] wikilinks.

    Longest label first: "1.01" is a prefix of "1.01-2.01", and rewriting
    the short one first would corrupt the long one.
    """
    for old in sorted(label_map, key=len, reverse=True):
        new = label_map[old]
        content = content.replace(f'[[Chapter {old}/', f'[[Chapter {new}/')
        content = content.replace(json.dumps(old, ensure_ascii=False), json.dumps(new, ensure_ascii=False))
    return content


def _refresh_reuse_hashes(vault_path: Path, book_name: str) -> int:
    """Re-point Phase B's reuse checkpoints at the current note paths/labels.

    Membership comes from the B1 clusters checkpoint, NOT from matching
    names/aliases: run_phase_b's reuse test builds member_notes as
    [notes[i] for i in cluster["members"]] and _hash_notes is order-sensitive
    on that exact list. Reconstructing membership any other way yields a hash
    that never matches, silently forcing a full LLM re-consolidation of the
    whole cast -- the precise cost this exists to avoid. (Measured: the
    name-matching version scored 0/45 where the real logic scores 45/45.)

    Indices stay valid across a rename because read_character_notes walks
    sorted(book_dir.glob("Chapter *")) and a whole volume's folders move
    together, preserving their relative order.
    """
    book_dir = vault_path / book_name
    notes = character_modeling.read_character_notes(vault_path, book_name)
    clusters_path = character_modeling._clusters_checkpoint_path(vault_path, book_name)
    refreshed = 0
    if not clusters_path.is_file():
        return 0
    try:
        data = json.loads(clusters_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    for cluster in data.get("clusters", []):
        members = [notes[i] for i in cluster.get("members", []) if 0 <= i < len(notes)]
        if not members:
            continue
        name = cluster.get("canonical_name") or members[0].get("character", "unknown")
        note_path = book_dir / "Characters" / f"{character_modeling._safe_filename(name)}.md"
        if not note_path.is_file():
            continue
        content = note_path.read_text(encoding="utf-8")
        updated = re.sub(
            r'^member_notes_hash: .*$',
            f'member_notes_hash: {json.dumps(character_modeling._hash_notes(members))}',
            content, count=1, flags=re.MULTILINE,
        )
        if updated != content:
            fileio.atomic_write_text(note_path, updated)
            refreshed += 1
    data["notes_hash"] = character_modeling._hash_notes(notes)
    fileio.atomic_write_text(clusters_path, json.dumps(data, indent=2))
    return refreshed


def backup_shared_files(vault_path: Path, book_name: str) -> None:
    """Snapshot the two files whose loss would be unrecoverable. Everything
    else touched by a migration is either regenerable or a plain rename."""
    book_dir = vault_path / book_name
    for name in ("characters.json", ".clusters.json"):
        src = book_dir / name
        if src.is_file():
            shutil.copyfile(src, book_dir / f"{name}.pre-series-backup")


def apply_migration(vault_path: Path, book_name: str, text: str, chapters: list, progress_callback=None) -> dict:
    """First-append migration: relabel a single-book project's chapters to
    "B1 ...". Idempotent -- an already-migrated project yields an empty label
    map and does nothing."""
    backup_shared_files(vault_path, book_name)
    label_map = _label_map(text, chapters)
    result = apply_label_map(vault_path, book_name, label_map, progress_callback)
    result["label_map"] = label_map
    return result

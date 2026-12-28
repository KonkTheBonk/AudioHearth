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
after a proven rename, remapping member indexes if the sorted note order
changes. A deletion invalidates the clustering cache before touching notes;
a rename cannot turn an already stale checkpoint or profile into valid reuse.
The established cast and its voice identity are kept in either case.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import audio_backend
import character_modeling
import fileio
import narrator_analysis
import script_enhancement
import undo
import vault

# Must resolve to exactly narration._OUTPUT_ROOT: a rename here that lands
# somewhere else corrupts the tree it is renaming. The same legacy_root on
# both sides is what keeps them equal (issue #11). Used only with no project
# loaded; a project's clips are under its own audio folder.
NARRATION_OUTPUT_ROOT = audio_backend.legacy_root("output") / "narration"


def _audio_trees(vault_path: Path, book_name: str) -> list:
    """[(narration dir, rendered-chunk dir)] for EVERY audio backend's tree --
    not just the active one. A label renamed in one tree and not the other
    strands the other backend's audio under a label nothing computes any more.
    NARRATION_OUTPUT_ROOT is Qwen's clip root with no project loaded (tests
    patch it)."""
    return [(narration, clips) for _, narration, clips in audio_trees_by_backend(vault_path, book_name)]


def audio_trees_by_backend(vault_path: Path, book_name: str) -> list:
    """_audio_trees with each tree's backend: [(backend, narration dir, rendered-chunk dir)]."""
    trees = []
    for backend, narration, _ in audio_backend.book_audio_trees(vault_path, book_name):
        out = audio_backend.mount_root(backend, "output", legacy=NARRATION_OUTPUT_ROOT)
        # mount_root hands `legacy` back as is -- already the narration folder.
        clips = out if out is NARRATION_OUTPUT_ROOT else out / "narration"
        trees.append((backend, narration, clips / book_name))
    return trees


def _bare_label(label: str) -> str:
    """'B2 3.01' -> '3.01'; an unprefixed label is returned unchanged."""
    return character_modeling.strip_volume_prefix(label)


def _every_unit(text: str, chapters: list) -> list:
    """The live units plus those that skipped chapters hide (whole, or before
    being cut down to their kept runs): a hidden unit's artifacts stay on
    disk, so a rename or a delete has to reach them as well."""
    live = character_modeling.merge_short_chapters(chapters, text=text)
    seen = {u["label"] for u in live}
    hidden = [u for u in character_modeling.merge_short_chapters(chapters, text=text, include_skipped=True)
              if u["label"] not in seen]
    return sorted(live + hidden, key=lambda u: u["start"])


def _label_map(text: str, chapters: list) -> dict:
    """{old_label: new_label} for every unit in a project that is about to
    become volume 1. Derived from the same merge_short_chapters units the
    rest of the pipeline uses, so it can never disagree with them."""
    units = _every_unit(text, chapters)
    return {u["label"]: character_modeling.volume_prefix(1) + u["label"] for u in units}


def volume_labels(text: str, chapters: list, volume: int) -> list:
    """The unit labels belonging to one volume, in order -- skipped ones too."""
    return [u["label"] for u in _every_unit(text, chapters) if u.get("volume", 1) == volume]


def renumber_label_map(labels: list, new_volume: int) -> dict:
    """{old_label: new_label} moving a set of labels to another book number,
    e.g. removing Book 2 of 3 renumbers Book 3's 'B3 1.01' to 'B2 1.01'."""
    return {lbl: character_modeling.volume_prefix(new_volume) + _bare_label(lbl) for lbl in labels
            if lbl != character_modeling.volume_prefix(new_volume) + _bare_label(lbl)}


def _stage_renames(vault_path: Path, book_name: str, label_map: dict) -> tuple:
    """(renames, conflicts) for one label map. A conflict means the target
    already exists and is not itself being renamed away in the same pass."""
    book_dir = vault.book_dir(vault_path, book_name)
    renames, conflicts = [], []

    def stage(src: Path, dst: Path):
        if not src.exists():
            return
        # A target that is itself a source in this same map is not a real
        # conflict -- the two-phase rename in apply_label_map resolves it. By
        # LABEL: comparing file names knew notes and scripts only, so a chapter
        # moving onto another's number was refused once both had audio.
        if dst.exists() and new not in label_map:
            conflicts.append(str(dst))
            return
        renames.append((src, dst))

    for old, new in label_map.items():
        stage(book_dir / f"Chapter {old}", book_dir / f"Chapter {new}")
        stage(book_dir / "script" / f"Chapter {old}.json", book_dir / "script" / f"Chapter {new}.json")
        stage(book_dir / "script" / f"Chapter {old}.json.hash", book_dir / "script" / f"Chapter {new}.json.hash")
        for layer in _rewrite_layer_dirs(vault_path, book_name):
            stage(layer / f"Chapter {old}.json", layer / f"Chapter {new}.json")
        for narration, clips in _audio_trees(vault_path, book_name):
            stage(narration / f"Chapter {old}.manifest.json", narration / f"Chapter {new}.manifest.json")
            stage(narration / f"Chapter {old}.wav", narration / f"Chapter {new}.wav")
            stage(clips / old, clips / new)

    return renames, conflicts


def _rewrite_layer_dirs(vault_path: Path, book_name: str) -> list:
    """Every folder of per-chapter rewrite files (`Chapter <label>.json`):
    accepted and pending patches of each scope, the vocal-events layer and the
    old enhanced scripts. A relabel that missed them left a unit's accepted
    rewrites under a label nothing computes any more -- the edits silently
    stopped reaching narration."""
    dirs = [script_enhancement.patch_dir(vault_path, book_name, state, scope)
            for scope in script_enhancement.SCOPES for state in ("accepted", "pending")]
    dirs.append(script_enhancement.events_layer_file(vault_path, book_name, "x").parent)
    dirs.append(script_enhancement.enhanced_dir(vault_path, book_name))
    return dirs


def _relabel_rewrite_layers(vault_path: Path, book_name: str, label_map: dict) -> int:
    """After the renames: the labels written INSIDE the rewrite layers -- each
    patch file's own "label", the pending run's `_covered.json` lists, the
    applied ledgers' keys and the chapter span of every prompt. Returns how
    many files changed. A relabelled unit's text usually changed too, so its
    ledger entry stops matching and the next pass redoes it -- correct."""
    changed = 0

    def rewrite(path: Path, edit) -> None:
        nonlocal changed
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if edit(data):
            fileio.atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))
            changed += 1

    def own_label(data):
        if isinstance(data, dict) and data.get("label") in label_map:
            data["label"] = label_map[data["label"]]
            return True
        return False

    def label_list(data):
        if not isinstance(data, list) or not any(label in label_map for label in data):
            return False
        data[:] = [label_map.get(label, label) for label in data]
        return True

    def ledger_keys(data):
        if not isinstance(data, dict) or not any(label in label_map for label in data):
            return False
        renamed = {label_map.get(label, label): entry for label, entry in data.items()}
        data.clear()
        data.update(renamed)
        return True

    def spans(data):
        hit = False
        for prompt in data if isinstance(data, list) else []:
            span = prompt.get("span") if isinstance(prompt, dict) else None
            for end in ("from", "to"):
                if isinstance(span, dict) and span.get(end) in label_map:
                    span[end] = label_map[span[end]]
                    hit = True
        return hit

    for layer in _rewrite_layer_dirs(vault_path, book_name):
        for new in set(label_map.values()):
            path = layer / f"Chapter {new}.json"
            if path.is_file():
                rewrite(path, own_label)
    for scope in script_enhancement.SCOPES:
        path = script_enhancement._covered_path(vault_path, book_name, scope)
        if path.is_file():
            rewrite(path, label_list)
        for state in ("accepted", "pending"):
            path = script_enhancement._applied_path(vault_path, book_name, state, scope)
            if path.is_file():
                rewrite(path, ledger_keys)
    path = script_enhancement.prompts_path(vault_path, book_name)
    if path.is_file():
        rewrite(path, spans)

    def narrator_readings(data):
        readings = data.get("readings") if isinstance(data, dict) else None
        return isinstance(readings, dict) and ledger_keys(readings)

    # The narrator's per-unit readings and which chapters' narrator lines were
    # directed: keyed by label too. A reading also carries its unit's text
    # hash, so one whose text changed is read again anyway.
    for path, edit in ((narrator_analysis.path(vault_path, book_name), narrator_readings),
                       (narrator_analysis.directed_path(vault_path, book_name), ledger_keys)):
        if path.is_file():
            rewrite(path, edit)

    def finished_flags(data):
        # A moved flag wins over one already under its new label: that one
        # belonged to a chapter that is gone (a removed volume, before #70's fix).
        if isinstance(data, list):
            return label_list(data)
        if not isinstance(data, dict) or not any(label in label_map for label in data):
            return False
        moved = {label_map[label]: entry for label, entry in data.items() if label in label_map}
        kept = {label: entry for label, entry in data.items() if label not in label_map and label not in moved}
        data.clear()
        data.update({**kept, **moved})
        return True

    # Each backend's finished-chapter flags (narration/.accepted.json, #70):
    # left behind, a renumbered chapter lost its mark and Generate all went
    # back to retrying lines that were accepted as unnarratable.
    for narration, _ in _audio_trees(vault_path, book_name):
        path = narration / ".accepted.json"
        if path.is_file():
            rewrite(path, finished_flags)
    return changed


def _forget_labels(vault_path: Path, book_name: str, labels: set) -> int:
    """Drop removed units from every file that lists or keys them by label:
    the rewrite ledgers and coverage lists, the narrator's readings and
    directed chapters, and each backend's finished flags. Returns how many
    files changed. Left in place, they belonged to the next volume renumbered
    onto those labels."""
    changed = 0

    def edit(path: Path, drop) -> None:
        nonlocal changed
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if drop(data):
            fileio.atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))
            changed += 1

    def keys(data):
        if not isinstance(data, dict) or not labels & set(data):
            return False
        for label in labels & set(data):
            del data[label]
        return True

    def entries(data):
        if isinstance(data, list):
            if not labels & set(x for x in data if isinstance(x, str)):
                return False
            data[:] = [x for x in data if x not in labels]
            return True
        return keys(data)

    def readings(data):
        return isinstance(data, dict) and keys(data.get("readings"))

    files = []
    for scope in script_enhancement.SCOPES:
        files.append((script_enhancement._covered_path(vault_path, book_name, scope), entries))
        for state in ("accepted", "pending"):
            files.append((script_enhancement._applied_path(vault_path, book_name, state, scope), keys))
    files += [(narrator_analysis.path(vault_path, book_name), readings),
              (narrator_analysis.directed_path(vault_path, book_name), keys)]
    files += [(narration / ".accepted.json", entries) for narration, _ in _audio_trees(vault_path, book_name)]
    for path, drop in files:
        if path.is_file():
            edit(path, drop)
    return changed


def plan_migration(vault_path: Path, book_name: str, text: str, chapters: list) -> dict:
    """Everything the first-append migration would do, without doing it."""
    label_map = _label_map(text, chapters)
    book_dir = vault.book_dir(vault_path, book_name)
    renames, conflicts = _stage_renames(vault_path, book_name, label_map)

    rewrites = []
    if (book_dir / "characters.json").is_file():
        rewrites.append(book_dir / "characters.json")
    rewrites.extend(sorted((book_dir / "Characters").glob("*.md")))
    for old in label_map:
        rewrites.extend(sorted((book_dir / f"Chapter {old}").glob("*.md")))

    return {"renames": renames, "rewrites": rewrites, "label_map": label_map, "conflicts": conflicts}


def volume_impact(vault_path: Path, book_name: str, labels: list) -> dict:
    """What removing/replacing a volume would destroy -- the numbers behind
    the UI's typed confirmation. Read-only. Audio is counted across every
    backend's tree, since removal deletes from all of them."""
    book_dir = vault.book_dir(vault_path, book_name)
    clips = seconds = scripted = 0
    chapters_with_audio = 0
    trees = _audio_trees(vault_path, book_name)
    for label in labels:
        has_audio = False
        for narration, _ in trees:
            manifest = narration / f"Chapter {label}.manifest.json"
            if manifest.is_file():
                try:
                    m = json.loads(manifest.read_text(encoding="utf-8"))
                    clips += sum(1 for c in m.get("chunks", []) if c.get("status") == "done")
                except (json.JSONDecodeError, OSError):
                    pass
            wav = narration / f"Chapter {label}.wav"
            if wav.is_file():
                has_audio = True
                try:
                    seconds += float(subprocess.run(
                        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
                        capture_output=True, text=True, check=True).stdout.strip())
                except (subprocess.CalledProcessError, ValueError, FileNotFoundError):
                    pass
        chapters_with_audio += has_audio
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
    book_dir = vault.book_dir(vault_path, book_name)
    # A removed note shifts every later numeric member index, including the
    # relative indexes in the frozen-cast leftovers cache (#69). Invalidate
    # BEFORE deletion so even a partial failure cannot leave a trusted cache.
    # Profiles/cast/voices stay intact; their old member hashes are not blessed
    # against the smaller note set by a subsequent label migration.
    if labels:
        character_modeling._clusters_checkpoint_path(vault_path, book_name).unlink(missing_ok=True)
        # Which book each index entry was seen in (#14): removing a volume
        # renumbers the later ones, so the record would name the wrong book.
        # Without it every entry is sent again, as before #14.
        character_modeling._seen_path(vault_path, book_name).unlink(missing_ok=True)
    removed = 0
    for label in labels:
        targets = [
            book_dir / f"Chapter {label}",
            book_dir / "script" / f"Chapter {label}.json",
            book_dir / "script" / f"Chapter {label}.json.hash",
        ]
        for narration, clips in _audio_trees(vault_path, book_name):
            targets += [narration / f"Chapter {label}.manifest.json",
                        narration / f"Chapter {label}.wav",
                        clips / label]
        # Its rewrites too (#70): left behind, they were a "target already
        # exists" conflict that refused renumbering the next volume onto
        # these labels.
        targets += [layer / f"Chapter {label}.json" for layer in _rewrite_layer_dirs(vault_path, book_name)]
        for t in targets:
            if t.is_dir():
                shutil.rmtree(t, ignore_errors=True)
                removed += 1
            elif t.exists():
                t.unlink(missing_ok=True)
                removed += 1
    removed += _forget_labels(vault_path, book_name, set(labels))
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
    book_dir = vault.book_dir(vault_path, book_name)
    targets = set(label_map.values())
    needs_two_phase = any(src in targets for src in label_map)

    def do(mapping):
        renames, conflicts = _stage_renames(vault_path, book_name, mapping)
        if conflicts:
            raise RuntimeError(f"Refusing to rename: target already exists, e.g. {conflicts[0]}")
        done = []
        for src, dst in renames:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            done.append((src, dst))
        return done

    # Validate the FINAL targets before touching anything. Without this, the
    # two-phase path checked phase 2's targets only after phase 1 had already
    # renamed every path to __mig__N -- and phase 2 checks against a
    # different `sources` set, so a pre-existing final target that phase 1
    # legitimately excused becomes a conflict there. The raise then landed
    # with the whole book sitting under __mig__ names and no way back.
    # Checking the real map first means that failure happens while everything
    # is still at its original name.
    _, final_conflicts = _stage_renames(vault_path, book_name, label_map)
    if final_conflicts:
        raise RuntimeError(f"Refusing to rename: target already exists, e.g. {final_conflicts[0]}")

    previous_notes = character_modeling.read_character_notes(vault_path, book_name)

    # Per-chapter notes carry their own `chapter:` frontmatter, rewritten
    # while the folders are still at their current paths.
    rewritten = 0
    for old in label_map:
        for note in sorted((book_dir / f"Chapter {old}").glob("*.md")):
            rewritten += _rewrite_note_chapter_field(note, label_map)

    if needs_two_phase:
        tmp_map = {old: f"__mig__{i}" for i, old in enumerate(label_map)}
        staged = do(tmp_map)
        try:
            do({tmp: label_map[old] for old, tmp in tmp_map.items()})
        except Exception as e:
            # The pre-check above rules out the predictable conflict, but a
            # rename can still fail on a full disk or a permission change
            # mid-run. Undo phase 1 rather than leaving the book under
            # __mig__ names, which nothing else in the project understands.
            undone, failed = 0, []
            for src_path, dst_path in reversed(staged):
                try:
                    dst_path.rename(src_path)
                    undone += 1
                except OSError as undo_error:
                    failed.append(f"{dst_path} -> {src_path}: {undo_error}")
            if progress_callback:
                progress_callback({"message": f"Rename failed ({e}); rolled back {undone} of {len(staged)} path(s)."})
            if failed:
                raise RuntimeError(
                    f"Rename failed ({e}) AND rollback was incomplete -- {len(failed)} path(s) are still "
                    f"under temporary __mig__ names and need manual repair: {failed[0]}") from e
            raise RuntimeError(f"Rename failed and was rolled back cleanly; nothing was changed. Cause: {e}") from e
        renamed = len(staged)
    else:
        renamed = len(do(label_map))

    db_path = book_dir / "characters.json"
    if db_path.is_file():
        fileio.atomic_write_text(db_path, _rewrite_labels_in_json(db_path.read_text(encoding="utf-8"), label_map))
        rewritten += 1
    for note in sorted((book_dir / "Characters").glob("*.md")):
        fileio.atomic_write_text(note, _rewrite_labels_in_text(note.read_text(encoding="utf-8"), label_map))
        rewritten += 1
    rewritten += _relabel_rewrite_layers(vault_path, book_name, label_map)

    refreshed = _refresh_reuse_hashes(vault_path, book_name, previous_notes, label_map)
    undo.relabelled(vault_path, book_name, label_map)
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
    """Rewrite a character note's chapters_present frontmatter and its
    [[Chapter <label>/...]] wikilinks -- and nothing else.

    Scoped to those two contexts on purpose. It used to replace every
    occurrence of json.dumps(label) anywhere in the file, which is safe only
    while labels never collide with an unrelated string value. They can: a
    single-chapter unit's label is a bare number ("40"), the first-append
    migration maps it to "B1 40", and this book's own cast has three
    characters whose `age` is the string "40"/"35"/"34" and one alias of
    "4872". A 40-chapter book would have quietly rewritten an age into a
    chapter label.

    Longest label first: "1.01" is a prefix of "1.01-2.01", and rewriting
    the short one first would corrupt the long one.
    """
    ordered = sorted(label_map, key=len, reverse=True)

    def rewrite_labels(line: str) -> str:
        for old in ordered:
            line = line.replace(json.dumps(old, ensure_ascii=False),
                                json.dumps(label_map[old], ensure_ascii=False))
        return line

    out = []
    for line in content.split("\n"):
        if line.lstrip().startswith("chapters_present:"):
            line = rewrite_labels(line)
        for old in ordered:
            line = line.replace(f'[[Chapter {old}/', f'[[Chapter {label_map[old]}/')
        out.append(line)
    return "\n".join(out)


def _rewrite_labels_in_json(content: str, label_map: dict) -> str:
    """characters.json's chapters_present entries, rewritten structurally.

    The file is JSON, so there is no reason to guess at it with string
    replacement -- map the exact field and re-serialise. Falls back to the
    text path if the file cannot be parsed, so a hand-edited or truncated
    characters.json still gets a best effort rather than an exception in the
    middle of a migration.
    """
    try:
        characters = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        return _rewrite_labels_in_text(content, label_map)
    if not isinstance(characters, list):
        return _rewrite_labels_in_text(content, label_map)
    for character in characters:
        present = character.get("chapters_present") if isinstance(character, dict) else None
        if isinstance(present, list):
            character["chapters_present"] = [label_map.get(label, label) for label in present]
    return json.dumps(characters, indent=2, ensure_ascii=False)


def _refresh_reuse_hashes(vault_path: Path, book_name: str, previous_notes: list, label_map: dict) -> int:
    """Carry trusted reuse through a rename, never through a changed note set.

    The checkpoint must match the BEFORE snapshot, and the AFTER notes must
    be exactly that snapshot with paths/labels renamed. Numeric indexes are
    mapped by note identity because sorted folder order can change. A page's
    member hash is refreshed only if it matched its original members too.
    """
    book_dir = vault.book_dir(vault_path, book_name)
    clusters_path = character_modeling._clusters_checkpoint_path(vault_path, book_name)
    if not clusters_path.is_file():
        return 0

    def invalidate():
        clusters_path.unlink(missing_ok=True)
        return 0

    try:
        data = json.loads(clusters_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return invalidate()
    if (not isinstance(data, dict) or data.get("source") != character_modeling.CLUSTERS_FROM_LLM
            or data.get("notes_hash") != character_modeling._hash_notes(previous_notes)):
        return invalidate()

    expected = []
    for note in previous_notes:
        path = Path(note["note_path"])
        label = path.parent.name.removeprefix("Chapter ")
        renamed_path = path.parent.with_name(f"Chapter {label_map.get(label, label)}") / path.name
        expected.append({**note, "note_path": renamed_path,
                         "chapter": label_map.get(note.get("chapter"), note.get("chapter"))})
    notes = character_modeling.read_character_notes(vault_path, book_name)
    identities = [character_modeling._note_identity(n) for n in notes]
    expected_ids = [character_modeling._note_identity(n) for n in expected]
    if (len(set(identities)) != len(identities) or len(set(expected_ids)) != len(expected_ids)
            or set(identities) != set(expected_ids)
            or character_modeling._hash_notes(notes) != character_modeling._hash_notes(expected)):
        return invalidate()
    position = {identity: i for i, identity in enumerate(identities)}
    remap = {i: position[identity] for i, identity in enumerate(expected_ids)}
    clusters = data.get("clusters")
    if not isinstance(clusters, list) or any(
            not isinstance(c, dict) or not isinstance(c.get("members"), list)
            or any(type(i) is not int or i not in remap for i in c["members"])
            for c in clusters):
        return invalidate()

    refreshed, migrated = 0, []
    for cluster in clusters:
        old_members = [previous_notes[i] for i in cluster["members"]]
        members = [notes[remap[i]] for i in cluster["members"]]
        migrated.append({**cluster, "members": [remap[i] for i in cluster["members"]]})
        if not members:
            continue
        name = cluster.get("profile_name") or cluster.get("canonical_name") or members[0].get("character", "unknown")
        note_path = book_dir / "Characters" / f"{character_modeling._safe_filename(name)}.md"
        if not note_path.is_file():
            continue
        profile = character_modeling._parse_final_note(note_path)
        if not profile or profile.get("member_notes_hash") != character_modeling._hash_notes(old_members):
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
    data["clusters"] = migrated
    # These indexes are relative to a separate leftover-note list that is not
    # recorded here. Drop that subcache; Phase B can derive it from the trusted
    # whole-note checkpoint instead of assuming its relative ordering survived.
    data.pop("leftovers", None)
    fileio.atomic_write_text(clusters_path, json.dumps(data, indent=2))
    return refreshed


def backup_shared_files(vault_path: Path, book_name: str) -> None:
    """Snapshot the two files whose loss would be unrecoverable. Everything
    else touched by a migration is either regenerable or a plain rename."""
    book_dir = vault.book_dir(vault_path, book_name)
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

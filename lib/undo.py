"""Undo and redo for a book: what its files were before and after each change.

Not the opposite of each action. Around 60 endpoints change a book, and the
opposite of a WRONG one does not exist: a listener bug ran 15 merges for the
user's 4 clicks (2026-12-28), and no "unmerge" would have known what to do.
Files do. A book's text data and voices are 10-40 MB, so the first change of a
session copies them once (`files/<sha256>`), and every step after that stores
only what differs.

Covered (`_roots`, `SETTINGS`): LLM_Data, Source_Data without the original
uploads, both engines' Voices, the chapters marked finished, and the book's own
settings in the project file.
NOT covered: rendered audio (10 GB a book; narration compares hashes, so lines
whose text or voice went back are simply due again), this machine's setup, and
`used_seeds` -- a rejected voice's seed must not come up again.

TEMPORARY by the user's decision: <state>/local/undo/, never in the project, cleared
when the app closes and when the server starts. So the list of steps is kept in
memory only; what is on disk is the file contents, and a journal while an undo
is being applied, so that one cut short by a crash is finished at the next
start and a book is never half undone.

20 steps; the CLIPS (.wav) of the last 3 steps that changed a voice. Undoing an
older voice step restores the text, the seed and the voice's metadata; the clip
on disk is then still the newer voice, so it is marked (`voices_to_redo`) and
narration refuses until it is made again.

One thing about rendered audio does move: when a change renumbered chapters
(`relabelled`), its folders are renamed back with it. Otherwise every finished
chapter would sit under a label nothing computes any more.
"""
import contextlib
import contextvars
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

import app_paths
import errlog
import fileio
import projects

STEPS_KEPT = 20
VOICE_STEPS_KEPT = 3
JOIN_WITHIN_S = 15       # a slider moved again and again is one step
ROOT = app_paths.state("local", "undo")      # local/ is never committed in a checkout
# Keys of the project file that belong to the book rather than to the machine.
SETTINGS = ("voice_gain", "cast_tiering", "vocal_events", "narration", "source", "crawl")
NOT_KEPT = {"crawl": ("last_checked",)}      # looking for new chapters is no change
SETTINGS_FILE = "@settings"          # their name among a step's files
MARKS_FILE = ".voices_to_regenerate.json"
OUTSIDE = "Changes made outside these steps"


class UndoError(Exception):
    """Nothing was changed; the message says why."""


class VoicesGone(UndoError):
    """Undoing this needs clips that are no longer kept: ask the user first."""

    def __init__(self, names: list):
        self.names = names
        super().__init__(f"The earlier voice of {', '.join(names)} is no longer stored.")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tracked(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    # The dated cast backups are the safety net that outlives the app, and an
    # atomic write's temp file is nobody's data.
    return not (name.endswith((".backup", ".tmp", ".partial")) or name == MARKS_FILE)


def is_clip(rel: str) -> bool:
    return f"/{projects.TTS_DIR}/" in rel and rel.endswith(".wav")


def voice_of(rel: str) -> str:
    """The voice a file under Voices/ belongs to: its folder's name."""
    return rel.rsplit("/", 2)[-2]


class Step:
    def __init__(self, label: str, changes: dict, relabels: list = ()):
        self.id = os.urandom(6).hex()
        self.label = label
        self.time = time.time()
        self.changes = changes       # {rel: (sha before or None, sha after or None)}
        self.relabels = list(relabels)          # [(book name, {old label: new label})], in order

    def voices(self) -> list:
        return sorted({voice_of(r) for r in self.changes if is_clip(r)})


class Book:
    """One project's history. Every method expects `lock` held."""

    def __init__(self, project: Path):
        self.project = Path(project)
        self.lock = threading.RLock()
        self.dir = ROOT / _digest(str(self.project.resolve()).encode())[:16]
        self.current = None          # {rel: (stat key, sha)}; None = nothing copied yet
        self.steps = []
        self.position = 0            # steps[:position] are done, the rest undone
        self.changing = 0            # requests changing the book right now
        self.relabels = []           # of the change being made

    # -- files ---------------------------------------------------------------
    def _blob(self, sha: str) -> Path:
        return self.dir / "files" / sha

    def has(self, sha) -> bool:
        return sha is None or self._blob(sha).is_file()

    def _keep(self, data: bytes) -> str:
        sha = _digest(data)
        path = self._blob(sha)
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            _write(path, data, sync=False)       # 900 of them the first time; see go_to
        return sha

    def _roots(self) -> list:
        data = projects.data_dir(self.project)
        return [data / projects.LLM_DIR, data / projects.SOURCE_DIR,
                *(projects.voices_dir(self.project, b) for b in projects.BACKENDS)]

    def _settings(self) -> bytes:
        path = projects.manifest_path(self.project)
        raw = json.loads(path.read_text(encoding="utf-8")) if path else {}
        return json.dumps({k: {f: v for f, v in raw[k].items() if f not in NOT_KEPT.get(k, ())}
                           for k in SETTINGS if isinstance(raw.get(k), dict)}, sort_keys=True).encode()

    def _walk(self):
        uploads = projects.data_dir(self.project) / projects.SOURCE_DIR / "_uploads"
        for root in self._roots():
            for folder, dirs, files in os.walk(root):
                if Path(folder) == uploads:
                    dirs.clear()
                    continue
                for name in files:
                    path = os.path.join(folder, name)
                    rel = os.path.relpath(path, self.project)
                    if _tracked(rel):
                        yield rel, path
        for backend in projects.BACKENDS:            # the user's "finished" marks
            path = projects.narration_dir(self.project, "", backend) / ".accepted.json"
            if path.is_file():
                yield os.path.relpath(path, self.project), str(path)

    def look(self) -> dict:
        """Bring `current` up to the files on disk, keeping a copy of whatever
        is new or different. Returns the changes {rel: (before, after)}."""
        known, now, changes = self.current or {}, {}, {}
        for rel, path in self._walk():
            old = known.get(rel)
            try:
                st = os.stat(path)
                # Taken BEFORE reading: a file rewritten meanwhile differs from
                # its key at the next look. ctime + inode catch a same-size
                # rewrite that a restored mtime would hide.
                key = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
                if old and old[0] == key:
                    now[rel] = old
                    continue
                now[rel] = (key, self._keep(Path(path).read_bytes()))
            except FileNotFoundError:
                continue
        now[SETTINGS_FILE] = (None, self._keep(self._settings()))
        for rel in known.keys() | now.keys():
            before, after = known.get(rel, (None, None))[1], now.get(rel, (None, None))[1]
            if before != after:
                changes[rel] = (before, after)
        self.current = now
        return changes

    # -- steps ---------------------------------------------------------------
    def begin(self) -> None:
        """Before a change: what is on disk now is the "before"."""
        if self.current is None:
            self.look()
        else:
            self.record(OUTSIDE)

    def record(self, label: str, joins: bool = False):
        """After a change: a step, if any file differs."""
        if self.current is None:
            self.look()
            return None
        changes, relabels, self.relabels = self.look(), self.relabels, []
        # A registration sidecar the TTS server writes on first use is no change
        # of the user's.
        if label == OUTSIDE and all(r.endswith(".reference.txt") for r in changes):
            return None
        if not changes:
            return None
        last = self.steps[-1] if self.steps and self.position == len(self.steps) else None
        if joins and last and last.label == label and time.time() - last.time < JOIN_WITHIN_S:
            changes = {**{r: (b, changes.get(r, (None, a))[1]) for r, (b, a) in last.changes.items()},
                       **{r: c for r, c in changes.items() if r not in last.changes}}
            self.steps.pop()
        step = Step(label, changes, relabels)
        self.steps = (self.steps[:self.position] + [step])[-STEPS_KEPT:]
        self.position = len(self.steps)
        self._forget_unused()
        return step

    def _forget_unused(self) -> None:
        """Drop every kept file no step, nor the present state, needs. Clips
        count for the last VOICE_STEPS_KEPT steps that changed one."""
        needed = {sha for _, sha in (self.current or {}).values()}
        voice_steps = 0
        for step in reversed(self.steps):
            voice_steps += bool(step.voices())
            for rel, shas in step.changes.items():
                if not is_clip(rel) or voice_steps <= VOICE_STEPS_KEPT:
                    needed.update(shas)
        folder = self.dir / "files"
        for path in folder.iterdir() if folder.is_dir() else []:
            if path.name not in needed:
                path.unlink(missing_ok=True)

    def plan(self, position: int) -> tuple:
        """({rel: sha or None to write}, {clips that cannot be put back},
        [relabels to make]) to stand after `position` steps."""
        writes, gone, relabels = {}, set(), []
        back = position < self.position
        steps = reversed(self.steps[position:self.position]) if back else self.steps[self.position:position]
        for step in steps:
            for rel, (before, after) in step.changes.items():
                want = before if back else after
                if self.has(want):
                    writes[rel] = want
                    gone.discard(rel)
                else:
                    writes.pop(rel, None)
                    gone.add(rel)
            relabels += [(name, {new: old for old, new in m.items()}) for name, m in reversed(step.relabels)] \
                if back else step.relabels
        return writes, gone, relabels

    def go_to(self, position: int, *, accept_lost_voices: bool = False) -> dict:
        """Put the book as it was after `position` steps."""
        if not 0 <= position <= len(self.steps) or position == self.position:
            raise UndoError("There is nothing to undo or redo there any more.")
        if self.record(OUTSIDE):
            raise UndoError("The book's files were changed outside the app since the last step. That change is now "
                            "at the top of the history -- press Undo again to take it back first.")
        writes, gone, relabels = self.plan(position)
        if gone and not accept_lost_voices:
            raise VoicesGone(sorted({voice_of(r) for r in gone}))
        # Clips left in place of the ones asked for: the wrong voice.
        wrong = {r: [self.current[r][1], int(os.stat(self.project / r).st_mtime)] for r in gone if r in self.current}
        # The journal is only as good as the copies it names: on disk first.
        for sha in {s for s in writes.values() if s is not None}:
            with open(self._blob(sha), "rb") as f:
                os.fsync(f.fileno())
        fileio.atomic_write_text(self.dir / "journal.json", json.dumps(
            {"project": str(self.project), "writes": writes, "wrong": wrong,
             "renames": _audio_renames(self.project, relabels), "phase": 1}))
        _finish(self.dir)
        self.look()
        self.position = position
        return {"files": len(writes), "lost_voices": sorted({voice_of(r) for r in gone})}


def _write(path: Path, data: bytes, sync: bool = True) -> None:
    """Temp file and rename, so nobody reads half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name[:40]}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if sync:
                f.flush()
                os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_settings(project: Path, data: bytes) -> None:
    wanted, path = json.loads(data), projects.manifest_path(project)
    # Not projects.save(): it merges, and could not take a key away again.
    with fileio.path_lock(path):
        raw = json.loads(path.read_text(encoding="utf-8"))
        for key in SETTINGS:
            old = raw.pop(key, None) or {}
            if key in wanted:
                raw[key] = {**wanted[key], **{f: old[f] for f in NOT_KEPT.get(key, ()) if f in old}}
        fileio.atomic_write_text(path, json.dumps(raw, indent=2, ensure_ascii=False))


def _audio_renames(project: Path, relabels: list) -> list:
    """[[from, to]] (relative) for the rendered audio of every relabelled
    chapter, both engines. One whose place is taken stays where it is -- it is
    then listed under leftover audio, never overwritten."""
    whole = {}                       # {(book, label now): label wanted}
    for book_name, label_map in relabels:
        step = {(book_name, old): new for old, new in label_map.items()}
        moved = {k: step.get((k[0], to), to) for k, to in whole.items()}
        # A label nothing was moved to yet, moving now for the first time.
        taken = {(k[0], to) for k, to in whole.items()}
        whole = {**{k: to for k, to in step.items() if k not in taken and k not in moved}, **moved}
    pairs = []
    for (book_name, old), new in whole.items():
        if old == new:
            continue
        for backend in projects.BACKENDS:
            narration = projects.narration_dir(project, book_name, backend)
            clips = projects.audio_dir(project, backend) / "narration" / book_name
            pairs += [(narration / f"Chapter {old}{ext}", narration / f"Chapter {new}{ext}")
                      for ext in (".manifest.json", ".wav")] + [(clips / old, clips / new)]
    pairs = [(a, b) for a, b in pairs if a.exists()]
    leaving = {a for a, _ in pairs}
    while blocked := [p for p in pairs if p[1].exists() and p[1] not in leaving]:
        pairs = [p for p in pairs if p not in blocked]
        leaving = {a for a, _ in pairs}
    return [[str(a.relative_to(project)), str(b.relative_to(project))] for a, b in pairs]


def _rename(journal: Path, plan: dict) -> None:
    """Two passes, because one label's target is another's source. The pass is
    written down, so a repeat never takes a folder already in its new place."""
    project = Path(plan["project"])
    aside = [(project / a, project / (a + f".undo{n}"), project / b) for n, (a, b) in enumerate(plan["renames"])]
    if plan["phase"] == 1:
        for source, temp, _ in aside:
            if source.exists() and not temp.exists():
                source.rename(temp)
        plan["phase"] = 2
        fileio.atomic_write_text(journal, json.dumps(plan))
    for _, temp, target in aside:
        if temp.exists():
            temp.rename(target)


def _finish(folder: Path) -> None:
    """Do what the journal in `folder` says, then drop it. Safe to repeat: it
    names final contents, so a run cut short is simply run again."""
    journal = folder / "journal.json"
    plan = json.loads(journal.read_text(encoding="utf-8"))
    project = Path(plan["project"])
    _rename(journal, plan)
    emptied = set()
    for rel, sha in plan["writes"].items():
        if rel == SETTINGS_FILE:
            if sha is not None:
                _write_settings(project, (folder / "files" / sha).read_bytes())
            continue
        path = project / rel
        with fileio.path_lock(path):
            if sha is None:
                path.unlink(missing_ok=True)
                emptied.add(path.parent)
            else:
                _write(path, (folder / "files" / sha).read_bytes())
    data = projects.data_dir(project)
    for parent in emptied:           # a chapter's folder the change had made
        while data in parent.parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    marks = {r: s for r, s in _read_marks(project).items() if r not in plan["writes"]}
    _write_marks(project, {**marks, **plan["wrong"]})
    journal.unlink()


# -- voices to make again ------------------------------------------------------
def _marks_path(project: Path) -> Path:
    # In the project, unlike everything else here: the clip stays the wrong one
    # after the app is closed and the history is gone.
    return projects.data_dir(project) / projects.LLM_DIR / MARKS_FILE


def _read_marks(project: Path) -> dict:
    try:
        marks = json.loads(_marks_path(project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return marks if isinstance(marks, dict) else {}


def _write_marks(project: Path, marks: dict) -> None:
    path = _marks_path(project)
    if marks:
        fileio.atomic_write_text(path, json.dumps(marks, indent=2, ensure_ascii=False))
    else:
        path.unlink(missing_ok=True)


def voices_to_redo(project) -> list:
    """Clips (absolute paths) an undo left as the newer voice. A mark names the
    wrong clip's content and date, so any new clip -- generated, uploaded,
    imported -- clears it, even one that came out the same."""
    if project is None:
        return []
    out = []
    for rel, (sha, date) in _read_marks(Path(project)).items():
        path = Path(project) / rel
        try:
            if int(path.stat().st_mtime) == date and _digest(path.read_bytes()) == sha:
                out.append(path)
        except OSError:
            pass
    return out


# -- the app's side ------------------------------------------------------------
_books, _books_lock = {}, threading.Lock()
# The step being made by this request, so that the endpoint can say what it did
# ("Merge The Ogre into Haylee"). A dict, because an endpoint runs in a copy of
# the context: what it changes INSIDE the object is seen by the caller.
_naming = contextvars.ContextVar("undo_step", default=None)


def book(project) -> Book | None:
    """The history of `project`; None when there is none to keep (no project,
    or one still in the old folder layout, moved on its next load)."""
    if project is None or not projects.uses_book_layout(project):
        return None
    key = str(Path(project).resolve())
    with _books_lock:
        if key not in _books:
            _books[key] = Book(Path(key))
        return _books[key]


def name_step(label: str, joins: bool = False) -> None:
    """Called by an endpoint: what the user will read behind "Undo". `joins`:
    repeated within seconds it is one step (sliders)."""
    naming = _naming.get()
    if naming is not None:
        naming["label"], naming["joins"] = label, joins


def naming(label: str | None) -> dict | None:
    """Start a step's name in this context (None = this is no step); returns
    its holder."""
    holder = {"label": label} if label else None
    _naming.set(holder)
    return holder


def current() -> dict | None:
    return _naming.get()


def forget(project) -> None:
    """The project was deleted, or replaced by another under the same path."""
    with _books_lock:
        b = _books.pop(str(Path(project).resolve()), None)
    if b is not None:
        with b.lock:
            shutil.rmtree(b.dir, ignore_errors=True)


def relabelled(project, book_name: str, label_map: dict) -> None:
    """The change being made renamed chapters (series_migration.apply_label_map)."""
    b = book(project)
    if b is not None and label_map:
        with b.lock:
            b.relabels.append((book_name, dict(label_map)))


def _give_up(b: Book, error: Exception) -> None:
    """The history must never fail the change it records. Without a sound
    history there is none: a wrong undo is worse than no undo."""
    errlog.record("undo", "history dropped", exc=error, book=str(b.project))
    b.current, b.steps, b.position, b.relabels = None, [], 0, []
    if not (b.dir / "journal.json").exists():
        shutil.rmtree(b.dir, ignore_errors=True)


def before(project) -> None:
    b = book(project)
    if b is None:
        return
    with b.lock:
        b.changing += 1
        try:
            if b.changing == 1:      # else what differs is a running job's own work
                b.begin()
        except Exception as e:
            _give_up(b, e)


def after(project, label: str, *, skip: bool = False, joins: bool = False) -> None:
    """`skip`: a job that will record its own step has taken over."""
    b = book(project)
    if b is None:
        return
    with b.lock:
        b.changing = max(0, b.changing - 1)
        if skip:
            return
        try:
            b.record(label, joins)
        except Exception as e:
            _give_up(b, e)


def move(project, position: int, expect: str = None, accept_lost_voices: bool = False) -> dict:
    """Undo or redo to `position`. `expect`: the id of the step the user saw
    named on the button, so a list that changed meanwhile is never acted on."""
    b = book(project)
    if b is None:
        raise UndoError("There is nothing to undo.")
    with b.lock:
        if b.changing:
            raise UndoError("The book is being changed right now -- try again in a moment.")
        edge = b.steps[position:position + 1] if position < b.position else b.steps[position - 1:position]
        if expect is not None and (not edge or edge[0].id != expect):
            raise UndoError("The history changed since this was shown. Look at it again.")
        return b.go_to(position, accept_lost_voices=accept_lost_voices)


def _what(step: Step) -> str:
    """"cast, scripts of 3 chapters, 1 voice" -- what a step touched."""
    parts, scripts, notes = [], set(), set()
    for rel in step.changes:
        name = rel.rsplit("/", 1)[-1]
        if name == "characters.json":
            parts.append("cast")
        elif "/script/" in rel and name.startswith("Chapter "):
            scripts.add(name.removeprefix("Chapter ").split(".json")[0])
        elif f"/{projects.LLM_DIR}/" in rel and name.endswith(".md"):
            notes.add(rel)
        elif rel.endswith(".chapters.json"):
            parts.append("chapter list")
        elif f"/{projects.SOURCE_DIR}/" in rel and name.endswith(".txt"):
            parts.append("book text")
        elif rel == SETTINGS_FILE:
            parts.append("settings")
    if scripts:
        parts.append(f"scripts of {len(scripts)} chapter{'s' if len(scripts) > 1 else ''}")
    if notes:
        parts.append(f"{len(notes)} note{'s' if len(notes) > 1 else ''}")
    if voices := step.voices():
        parts.append(f"{len(voices)} voice{'s' if len(voices) > 1 else ''}")
    return ", ".join(dict.fromkeys(parts)) or f"{len(step.changes)} file{'s' if len(step.changes) > 1 else ''}"


def describe(project) -> dict:
    """For the UI: the steps, oldest first, and where the book stands."""
    b = book(project)
    if b is None:
        return {"available": False, "steps": [], "position": 0}
    with b.lock:
        steps = [{"id": s.id, "label": s.label, "time": s.time, "what": _what(s), "voices": s.voices()}
                 for s in b.steps]
        return {"available": True, "steps": steps, "position": b.position}


def clear() -> None:
    """Forget everything -- when the app closes, and when the server starts. An
    undo a crash cut short is finished first."""
    with _books_lock:
        books = list(_books.values())
        _books.clear()
    for b in books:                  # one being applied right now ends first
        b.lock.acquire()
        b.lock.release()
    for folder in sorted(ROOT.iterdir()) if ROOT.is_dir() else []:
        if (folder / "journal.json").is_file():
            try:
                _finish(folder)
            except Exception as e:
                # Kept, with its files: throwing it away would leave the book
                # half undone for good.
                errlog.record("undo", "an interrupted undo could not be finished", exc=e, book=folder.name)
                continue
        shutil.rmtree(folder, ignore_errors=True)

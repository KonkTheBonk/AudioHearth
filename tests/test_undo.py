"""Undo and redo: the store (lib/undo.py).

    .venv/bin/python tests/test_undo.py

Every check compares whole books byte for byte. No server, no model.
"""
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ["AUDIOBOOK_PROJECT"] = "/nonexistent-project"

import projects  # noqa: E402
import series_migration  # noqa: E402
import undo  # noqa: E402

CLIP = "Data/TTS_Data/Breeze2/Voices/Book/main_characters/{}/neutral.wav"
CAST = "Data/LLM_Data/characters.json"


@contextlib.contextmanager
def project():
    with tempfile.TemporaryDirectory() as d:
        saved = undo.ROOT
        undo.ROOT = Path(d) / "state" / "undo"
        undo._books.clear()
        try:
            p = Path(projects.create(Path(d) / "projects", "Demo"))
            put(p, CAST, "[1]")
            put(p, "Data/LLM_Data/script/Chapter 1.json", "one")
            put(p, "Data/Source_Data/Demo.txt", "text")
            put(p, "Data/Source_Data/_uploads/original.epub", "never copied")
            for who in ("Ann", "Bob"):
                put(p, CLIP.format(who), f"{who} 0")
            yield p.resolve()
        finally:
            undo._books.clear()
            undo.ROOT = saved


def put(p, rel, text):
    path = p / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def book(p) -> dict:
    """Every file of the project; the project file by its content, not its date."""
    out = {str(f.relative_to(p)): f.read_bytes() for f in sorted(p.rglob("*")) if f.is_file()}
    name = projects.manifest_path(p).name
    raw = json.loads(out[name])
    raw.pop("updated", None)
    return {**out, name: raw}


def change(p, label, fn):
    undo.before(p)
    try:
        fn()
    finally:
        undo.after(p, label)


def at(p):
    return undo.describe(p)["position"]


def test_a_change_goes_back_and_forth_byte_for_byte():
    with project() as p:
        states = [book(p)]

        def merge():
            put(p, CAST, "[2]")
            (p / "Data/LLM_Data/script/Chapter 1.json").unlink()
            put(p, "Data/LLM_Data/Chapter 2/Ann.md", "new folder")

        for label, fn in (("Merge", merge), ("Volume", lambda: projects.save(p, {"voice_gain": {"breeze": {"Ann": 2}}})),
                          ("Edit", lambda: put(p, CAST, "[3]"))):
            change(p, label, fn)
            states.append(book(p))
        d = undo.describe(p)
        assert [s["label"] for s in d["steps"]] == ["Merge", "Volume", "Edit"] and d["position"] == 3, d
        for n in (2, 1, 0, 1, 2, 3, 0, 3, 1):
            undo.move(p, n)
            assert book(p) == states[n], n
            assert at(p) == n
        undo.move(p, 0)
        assert not (p / "Data/LLM_Data/Chapter 2").exists(), "the folder the change made goes too"


def test_nothing_changed_is_no_step_and_seeds_never_come_back():
    with project() as p:
        change(p, "Nothing", lambda: put(p, CAST, "[1]"))
        change(p, "Seed", lambda: projects.save(p, {"used_seeds": {"7": "Ann"}, "llm": {"x": 1}}))
        assert undo.describe(p)["steps"] == []
        change(p, "Edit", lambda: put(p, CAST, "[2]"))
        projects.save(p, {"used_seeds": {"7": "Ann", "8": "Bob"}})
        undo.move(p, 0)
        assert set(projects.load(p)["used_seeds"]) == {"7", "8"}


def test_a_new_change_drops_what_was_undone():
    with project() as p:
        change(p, "A", lambda: put(p, CAST, "[2]"))
        change(p, "B", lambda: put(p, CAST, "[3]"))
        undo.move(p, 1)
        change(p, "C", lambda: put(p, CAST, "[4]"))
        assert [s["label"] for s in undo.describe(p)["steps"]] == ["A", "C"]


def test_a_slider_moved_again_is_one_step():
    with project() as p:
        start = book(p)
        for n in (1, 2, 3):
            undo.before(p)
            projects.save(p, {"voice_gain": {"breeze": {"Ann": n}}})
            undo.after(p, "Volume", joins=True)
        assert len(undo.describe(p)["steps"]) == 1
        undo.move(p, 0)
        assert book(p) == start


def test_twenty_steps():
    with project() as p:
        for n in range(25):
            change(p, str(n), lambda: put(p, CAST, f"[{n + 10}]"))
        steps = undo.describe(p)["steps"]
        assert len(steps) == 20 and steps[0]["label"] == "5"
        undo.move(p, 0)
        assert (p / CAST).read_text() == "[14]"
        kept = len(list(undo.book(p).dir.joinpath("files").iterdir()))
        assert kept < 30, f"{kept} files kept"


def regenerate(p, n, who="Ann"):
    def fn():
        put(p, CLIP.format(who), f"{who} {n}")
        put(p, CLIP.format(who)[:-4] + ".meta.json", f'{{"seed": {n}}}')
    change(p, f"Voice {n}", fn)


def test_a_fourth_voice_back_asks_then_restores_all_but_the_clip():
    with project() as p:
        for n in range(1, 6):
            regenerate(p, n)
        for n in (4, 3, 2):
            undo.move(p, n)
            assert (p / CLIP.format("Ann")).read_text() == f"Ann {n}"
        before = book(p)
        try:
            undo.move(p, 1)
        except undo.VoicesGone as e:
            assert e.names == ["Ann"], e.names
        else:
            raise AssertionError("it did not ask")
        assert book(p) == before and at(p) == 2, "Cancel changes nothing"
        undo.move(p, 1, accept_lost_voices=True)
        assert (p / CLIP.format("Ann")).read_text() == "Ann 2", "the newer clip stays"
        assert json.loads((p / CLIP.format("Ann").replace(".wav", ".meta.json")).read_text()) == {"seed": 1}
        assert undo.voices_to_redo(p) == [p / CLIP.format("Ann")]
        # Forward again: that clip is the right one again.
        undo.move(p, 2)
        assert undo.voices_to_redo(p) == []


def test_a_voice_made_again_clears_its_mark_and_the_mark_outlives_the_history():
    with project() as p:
        for n in range(1, 6):
            regenerate(p, n)
        undo.move(p, 0, accept_lost_voices=True)
        undo.clear()
        assert undo.voices_to_redo(p) == [p / CLIP.format("Ann")]
        put(p, CLIP.format("Ann"), "made again")
        assert undo.voices_to_redo(p) == []


def test_text_steps_do_not_use_up_the_voice_steps():
    with project() as p:
        regenerate(p, 1)
        for n in range(10):
            change(p, str(n), lambda: put(p, CAST, f"[{n + 10}]"))
        undo.move(p, 0)
        assert (p / CLIP.format("Ann")).read_text() == "Ann 0" and undo.voices_to_redo(p) == []


def test_a_change_made_outside_is_a_step_of_its_own_and_never_overwritten():
    with project() as p:
        change(p, "A", lambda: put(p, CAST, "[2]"))
        put(p, CAST, "[by hand]")
        step = undo.describe(p)["steps"][0]["id"]
        for _ in range(2):           # refused, and again: the button showed "A"
            try:
                undo.move(p, 0, expect=step) if _ == 0 else undo.move(p, 1, expect=step)
            except undo.UndoError:
                pass
            else:
                raise AssertionError("the hand edit was undone as part of A")
            assert (p / CAST).read_text() == "[by hand]"
        assert [s["label"] for s in undo.describe(p)["steps"]] == ["A", undo.OUTSIDE]
        undo.move(p, 1)
        assert (p / CAST).read_text() == "[2]"


def test_refused_while_a_request_is_changing_the_book():
    with project() as p:
        change(p, "A", lambda: put(p, CAST, "[2]"))
        undo.before(p)
        try:
            undo.move(p, 0)
        except undo.UndoError:
            pass
        else:
            raise AssertionError("undone under a running change")
        undo.after(p, "B")
        undo.move(p, 0)


class Crash(BaseException):
    """Not an Exception: nothing may catch it, as nothing catches a power cut."""


def test_a_crash_at_any_write_is_finished_at_the_next_start():
    """Every rename, delete and write of an undo, cut one by one."""
    cuts, n = 0, 0
    while True:
        with project() as p:
            clips = p / "Data/TTS_Data/Breeze2/Clips/narration/Demo"
            for label in ("1", "2"):
                put(clips, f"{label}/a.wav", f"audio {label}")
            start = book(p)

            def big():
                put(p, CAST, "[2]")
                put(p, "Data/LLM_Data/script/Chapter 3.json", "three")
                (p / "Data/LLM_Data/script/Chapter 1.json").unlink()
                put(p, CLIP.format("Bob"), "Bob 1")
                projects.save(p, {"voice_gain": {"breeze": {"Bob": 1}}})
                series_migration.apply_label_map(p, "Demo", {"1": "2", "2": "3"})
            with _loaded(p):
                change(p, "Big", big)
            assert (clips / "3/a.wav").read_text() == "audio 2", "the change itself"
            left, real = [n], {f: getattr(os, f) for f in ("replace", "rename", "unlink")}

            def cut(name):
                def call(*a, **k):
                    if left[0] == 0:
                        raise Crash
                    left[0] -= 1
                    return real[name](*a, **k)
                return call
            for f in real:
                setattr(os, f, cut(f))
            try:
                undo.move(p, 0)
                crashed = False
            except Crash:
                crashed = True
            finally:
                for f in real:
                    setattr(os, f, real[f])
            begun = (undo.book(p).dir / "journal.json").exists()
            after = book(p)
            undo._books.clear()      # the process is gone; a new one starts
            undo.clear()
            now = {k: v for k, v in book(p).items() if not k.endswith(".tmp")}
            if crashed and not begun:
                assert after == book(p), f"cut {n}: changed before the journal was written"
            else:
                assert now == start, (n, sorted(set(now) ^ set(start)))
            assert not list(undo.ROOT.iterdir()), "nothing left behind"
            cuts += crashed
            if not crashed:
                break
        n += 1
    assert cuts > 10, f"only {cuts} places cut"


@contextlib.contextmanager
def _loaded(p):
    """`p` as the loaded project, so relabelling finds its audio folders."""
    old = os.environ["AUDIOBOOK_PROJECT"]
    os.environ["AUDIOBOOK_PROJECT"] = str(p)
    try:
        yield
    finally:
        os.environ["AUDIOBOOK_PROJECT"] = old


def test_renumbered_audio_follows_and_never_overwrites():
    with project() as p, _loaded(p):
        clips = p / "Data/TTS_Data/Breeze2/Clips/narration/Demo"
        put(clips, "1/a.wav", "one")
        put(clips, "2/a.wav", "two")
        start = book(p)
        change(p, "R", lambda: (put(p, CAST, "[2]"), series_migration.apply_label_map(p, "Demo", {"2": "3"}),
                                series_migration.apply_label_map(p, "Demo", {"1": "2", "3": "4"})))
        after = book(p)
        assert (clips / "4/a.wav").read_text() == "two"
        undo.move(p, 0)
        assert book(p) == start
        undo.move(p, 1)
        assert book(p) == after
        put(clips, "1/a.wav", "rendered since")
        undo.move(p, 0)
        assert (clips / "1/a.wav").read_text() == "rendered since" and (clips / "2/a.wav").read_text() == "one", \
            "its old place is taken: it stays, listed as leftover audio"


def test_clear_leaves_nothing():
    with project() as p:
        change(p, "A", lambda: put(p, CAST, "[2]"))
        assert undo.ROOT.exists()
        undo.clear()
        assert not list(undo.ROOT.iterdir()) and undo.describe(p)["steps"] == []
        assert not [f for f in p.rglob("*") if "undo" in f.name], "never anything in the project"


def test_a_history_that_fails_never_fails_the_change():
    with project() as p:
        change(p, "A", lambda: put(p, CAST, "[2]"))
        real = undo._write
        def full(*a):
            raise OSError("No space left on device")
        undo._write = full
        saved, undo.errlog.record = undo.errlog.record, lambda *a, **k: None
        try:
            change(p, "B", lambda: put(p, CAST, "[3]"))
        finally:
            undo._write, undo.errlog.record = real, saved
        assert (p / CAST).read_text() == "[3]" and undo.describe(p)["steps"] == []


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except Exception as e:
            failures += 1
            import traceback
            print(f"  FAIL {name}: {type(e).__name__}: {e}\n{traceback.format_exc()[-700:]}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

"""Every way of building a chapter wav gives the same audio (issue #58).

    .venv/bin/python tests/test_pacing_paths.py

Three paths used to disagree: a chapter rendered from its own Generate button
was a plain concat (no trim, no gaps), a pooled render was paced, and a
re-assembly with pacing OFF trimmed every clip to its first and last voiced
sample. Off is a butt-splice; on is the pacing rules; and which path built
the chapter must not matter. Built on tests/test_breeze_narration.py's
stubbed Breeze project (temp directories only).
"""
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import test_breeze_narration as tb   # noqa: E402  (pins env and stubs before lib imports)
import numpy as np                   # noqa: E402
import breeze_tts                    # noqa: E402
import narration                     # noqa: E402
import projects                      # noqa: E402
import pacing                        # noqa: E402

RATE = 24000
PAD = 0.6                      # rendered clips: 1 s of tone with this much silence either side
CLIP = 1.0 + 2 * PAD           # -- enough that trimming it can't cancel out against the gaps


def _padded_tone(seconds=1.0, pad=0.25):
    t = np.arange(int(RATE * seconds)) / RATE
    silence = np.zeros(int(RATE * pad))
    return np.concatenate([silence, 0.3 * np.sin(2 * np.pi * 220 * t), silence])


def _write(path: Path, x):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())


def _seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def test_pacing_off_is_a_butt_splice():
    tmp = Path(tb.tempfile.mkdtemp())
    clips = [tmp / "a.wav", tmp / "b.wav"]
    for clip in clips:
        _write(clip, _padded_tone())
    units = [{"character": "NARRATOR"}, {"character": "ANNA"}]
    off = {**pacing.DEFAULTS, "enabled": False}
    summary = pacing.assemble(clips, units, tmp / "out.wav", off)
    assert abs(summary["seconds"] - 3.0) < 1e-3, f"{summary['seconds']} s -- off must keep every clip whole"
    assert summary["trimmed_seconds"] == 0 and summary["inserted_seconds"] == 0
    joined = b"".join(wave.open(str(c), "rb").readframes(10 ** 9) for c in clips)
    assert wave.open(str(tmp / "out.wav"), "rb").readframes(10 ** 9) == joined, "not byte-identical to a concat"
    offsets, end = pacing.timeline(clips, units, off)
    assert offsets == [0.0, 1.5] and abs(end - 3.0) < 1e-3, (offsets, end)


def test_pacing_on_trims_and_gaps():
    tmp = Path(tb.tempfile.mkdtemp())
    clips = [tmp / "a.wav", tmp / "b.wav"]
    for clip in clips:
        _write(clip, _padded_tone())
    units = [{"character": "NARRATOR"}, {"character": "ANNA"}]
    summary = pacing.assemble(clips, units, tmp / "out.wav", dict(pacing.DEFAULTS))
    assert summary["trimmed_seconds"] > 0.5 and summary["inserted_seconds"] > 0
    offsets, end = pacing.timeline(clips, units, dict(pacing.DEFAULTS))
    assert abs(end - summary["seconds"]) < 1e-3, "the timeline ends where the assembled file ends"


def _render(project, settings=None):
    out = projects.audio_dir(project, "breeze")

    def render(items, base_url=None):
        for item in items:
            _write(out / f"{item['output_path']}.wav", _padded_tone(pad=PAD))
        return {"clips": [{"seconds": CLIP, "truncated": False} for _ in items]}
    breeze_tts.synthesize_items = render
    if settings is not None:
        pacing.save_settings(project, tb.BOOK, settings)
    assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
    return narration._chapter_wav_path(project, tb.BOOK, "1")


def _lines():
    return [tb._line("NARRATOR", f"Narration line {i} that goes on for a little while.") if i % 2 else
            tb._line("ANNA", f"Spoken line {i}.", "tense", "Clipped.") for i in range(6)]


def test_a_single_chapter_render_is_paced_like_a_reassembly():
    with tb._project(_lines()) as (project, _requests):
        chapter = _render(project)
        rendered = chapter.read_bytes()
        units = len(narration.resolve_chapter_units(tb.BOOK, "1", narration._read_script(project, tb.BOOK, "1"),
                                                    tb.CAST, narration._registered_voices())["units"])
        assert _seconds(chapter) < units * CLIP - 2, "the Generate button's chapter is a plain concat"
        result = narration.reassemble_chapters(project, tb.BOOK, tb.CAST, ["1"], skip_finished=False)
        assert [r["label"] for r in result["reassembled"]] == ["1"], result
        assert result["reassembled"][0]["trimmed_seconds"] > 0, "re-assembly with pacing on did not pace"
        assert chapter.read_bytes() == rendered, "Generate and Re-assemble built different audio"


def test_with_pacing_off_every_path_keeps_the_clips_whole():
    with tb._project(_lines()) as (project, _requests):
        chapter = _render(project, {"enabled": False})
        units = len(narration.resolve_chapter_units(tb.BOOK, "1", narration._read_script(project, tb.BOOK, "1"),
                                                    tb.CAST, narration._registered_voices())["units"])
        assert abs(_seconds(chapter) - units * CLIP) < 0.01, f"{_seconds(chapter)} s for {units} clips of {CLIP} s"
        rendered = chapter.read_bytes()
        narration.reassemble_chapters(project, tb.BOOK, tb.CAST, ["1"], skip_finished=False)
        assert chapter.read_bytes() == rendered, "re-assembly with pacing off cut the clips"



def test_a_chapter_is_stored_once():
    # #52: the assembled chapter was copied into narration/ and the copy beside
    # the clips was never removed -- every chapter on disk twice.
    with tb._project(_lines()) as (project, _requests):
        chapter = _render(project)
        leftover = narration._local_output_dir(tb.BOOK, "1") / "_full_chapter.wav"
        assert chapter.is_file() and not leftover.exists(), "the render left its copy behind"
        narration.reassemble_chapters(project, tb.BOOK, tb.CAST, ["1"], skip_finished=False)
        assert chapter.is_file() and not leftover.exists(), "the re-assembly left its copy behind"
        assert not list(chapter.parent.glob(".*.tmp")), "a temp chapter was left"


def test_copies_left_by_older_assemblies_are_removed():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        narration_dir, clips = Path(d) / "narration", Path(d) / "out" / "narration" / "Book"
        (narration_dir).mkdir(parents=True)
        for label, finished in (("1", True), ("2", False)):
            (clips / label).mkdir(parents=True)
            (clips / label / "_full_chapter.wav").write_bytes(b"x" * 100)
            if finished:
                (narration_dir / f"Chapter {label}.wav").write_bytes(b"x" * 100)
        assert narration.remove_chapter_copies([(narration_dir, clips)]) == 100
        assert not (clips / "1" / "_full_chapter.wav").exists()
        assert (clips / "2" / "_full_chapter.wav").exists(), "no chapter wav yet: the only copy stays"

def test_a_chapter_of_silent_clips_still_assembles():
    """Pacing trims silence, so it has nothing to work with here; the render
    must still finish (spliced as-is, with a warning) rather than fail."""
    with tb._project(_lines()) as (project, _requests):
        out = projects.audio_dir(project, "breeze")

        def render(items, base_url=None):
            for item in items:
                _write(out / f"{item['output_path']}.wav", np.zeros(int(RATE * CLIP)))
            return {"clips": [{"seconds": CLIP, "truncated": False} for _ in items]}
        breeze_tts.synthesize_items = render
        assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
        assert narration._chapter_wav_path(project, tb.BOOK, "1").is_file()


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            failures += 1
            print(f"  ERROR {name}: {e!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

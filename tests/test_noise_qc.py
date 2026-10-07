"""Background noise in pauses: the measurement, the gate, and the
check -> denoise -> restore round trip on a rendered chapter.

    .venv/bin/python tests/test_noise_qc.py

No server: built on tests/test_breeze_narration.py's stubbed Breeze project
(temp directories only), with the stub rendering a tone, a pause and a tone --
the pause holding a noise bed for one voice and silence for the other.
"""
import json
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
import noise_qc                      # noqa: E402

RATE = 24000


def _clip(noise_db=None, pause=0.4, seed=0):
    """tone 0.6 s, a pause (noise bed at `noise_db`, or digital silence), tone 0.6 s."""
    t = np.arange(int(RATE * 0.6)) / RATE
    tone = 0.3 * np.sin(2 * np.pi * 220 * t)
    gap = np.zeros(int(RATE * pause))
    if noise_db is not None:
        gap = np.random.default_rng(seed).normal(0, 10 ** (noise_db / 20), len(gap))
    return np.concatenate([tone, gap, tone])


def _write(path: Path, x):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())


def test_a_noise_bed_in_a_pause_is_noisy_and_silence_is_not(tmp=Path(tb.tempfile.mkdtemp())):
    _write(tmp / "noisy.wav", _clip(-55))
    _write(tmp / "clean.wav", _clip(None))
    _write(tmp / "nopause.wav", _clip(None, pause=0.03))
    noisy = noise_qc.measure_clip(tmp / "noisy.wav")
    assert noisy["noisy"] and -58 < noisy["pause_db"] < -52, noisy
    assert noise_qc.measure_clip(tmp / "clean.wav")["noisy"] is False
    assert noise_qc.measure_clip(tmp / "nopause.wav")["noisy"] is None, "no pause long enough: not judged"


def test_the_gate_silences_the_pause_and_leaves_the_speech_alone():
    x = _clip(-55)
    y, share = noise_qc.gate_samples(x, RATE)
    tone = int(RATE * 0.6)
    fade = int(RATE * noise_qc.FADE_S)
    assert np.array_equal(x[: tone - fade], y[: tone - fade]), "speech before the pause is untouched"
    assert np.array_equal(x[-tone + fade:], y[-tone + fade:]), "speech after the pause is untouched"
    assert np.abs(y[tone + fade: tone + int(RATE * 0.4) - fade]).max() < 1e-6, "the pause is silent"
    assert 0.1 < share < 0.3


def test_check_denoise_and_restore_a_rendered_chapter():
    lines = [tb._line("NARRATOR", f"Narration line {i} that goes on for a little while.") if i % 2 else
             tb._line("ANNA", f"Spoken line {i}.", "tense", "Clipped.") for i in range(8)]
    with tb._project(lines) as (project, requests):
        out = projects.audio_dir(project, "breeze")

        def render(items, base_url=None):
            for n, item in enumerate(items):
                noisy = "/Anna/" in item["voice"]                 # Anna's anchor is the noisy one
                _write(out / f"{item['output_path']}.wav", _clip(-55 if noisy else None, seed=n))
            return {"clips": [{"seconds": 1.6, "truncated": False} for _ in items]}
        breeze_tts.synthesize_items = render
        assert narration.generate_chapter_narration(project, tb.BOOK, "1", tb.CAST)["status"] == "done"
        vault, labels = project, ["1"]

        report = noise_qc.check(vault, tb.BOOK, tb.CAST, labels)
        assert report["totals"]["noisy"] == 4 and report["totals"]["switches"] == 7, report["totals"]
        assert noise_qc.read_report(vault, tb.BOOK) == report, "the report is saved"

        chapter = narration._chapter_wav_path(vault, tb.BOOK, "1")
        before = chapter.read_bytes()
        result = noise_qc.denoise(vault, tb.BOOK, tb.CAST, labels)
        assert result["gated"] == 4 and result["chapters"] == ["1"], result
        assert chapter.read_bytes() != before, "the chapter was re-assembled"
        raw = narration._local_output_dir(tb.BOOK, "1") / "raw"
        assert len(list((raw / noise_qc.BACKUP_DIR).glob("*.wav"))) == 4, "originals kept"
        manifest = json.loads(narration._manifest_path(vault, tb.BOOK, "1").read_text())
        assert sum(1 for c in manifest["chunks"] if c.get("pause_gated")) == 4

        again = noise_qc.check(vault, tb.BOOK, tb.CAST, labels)
        assert again["totals"]["noisy"] == 0 and again["totals"]["switches"] == 0 and again["totals"]["gated"] == 4
        assert noise_qc.denoise(vault, tb.BOOK, tb.CAST, labels)["gated"] == 0, "nothing gated twice"

        restored = noise_qc.restore(vault, tb.BOOK, tb.CAST, labels)
        assert restored["restored"] == 4
        assert noise_qc.check(vault, tb.BOOK, tb.CAST, labels)["totals"]["noisy"] == 4, "originals are back"
        manifest = json.loads(narration._manifest_path(vault, tb.BOOK, "1").read_text())
        assert not any(c.get("pause_gated") for c in manifest["chunks"])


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

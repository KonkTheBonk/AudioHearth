"""The voice fingerprint cache must never outlive the files it was read from.

    .venv/bin/python tests/test_voice_fingerprint_cache.py

Issue #29: the cache lived as long as the server process, so a voice
regenerated between two renders kept its old fingerprint and every clip made
with the replaced voice was reused -- the exact failure the fingerprint
exists to catch. Temp directories only; the voices root is pointed at one.
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ["AUDIOBOOK_PROJECT"] = tempfile.mkdtemp()   # never the user's loaded project

import narration    # noqa: E402
import voice_paths  # noqa: E402

VOICE = "Book/main_characters/Anna/neutral"


def _voices(tmp: Path):
    voice_paths.root = lambda: tmp
    narration._VOICE_FP_CACHE.clear()
    folder = tmp / "Book" / "main_characters" / "Anna"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _write_meta(folder: Path, generated_at: str):
    (folder / "neutral.meta.json").write_text(json.dumps({"seed": 7, "generated_at": generated_at}))


def test_a_regenerated_voice_gets_a_new_fingerprint_without_a_reset():
    folder = _voices(Path(tempfile.mkdtemp()))
    (folder / "neutral.wav").write_bytes(b"RIFF-old")
    _write_meta(folder, "2026-10-03T10:00:00")
    before = narration.voice_fingerprint(VOICE)
    assert before and narration.voice_fingerprint(VOICE) == before, "stable while nothing changes"

    _write_meta(folder, "2026-10-03T11:00:00")                 # regenerated, same seed
    after = narration.voice_fingerprint(VOICE)
    assert after and after != before, "the cache served the replaced voice's fingerprint"


def test_a_render_after_regeneration_does_not_reuse_the_old_clips():
    folder = _voices(Path(tempfile.mkdtemp()))
    (folder / "neutral.wav").write_bytes(b"RIFF-old")
    _write_meta(folder, "2026-10-03T10:00:00")
    unit = {"index": 0, "text": "Hello.", "voice_name": VOICE, "seed": 1, "temperature": 0.7}
    entry = {"index": 0, "hash": narration._hash_chunk("Hello.", VOICE, 1, 0.7), "status": "done",
             "voice_name": VOICE, "voice_fp": narration.voice_fingerprint(VOICE)}
    assert narration.reusable_prior([entry], [unit]), "reused while the voice is unchanged"

    _write_meta(folder, "2026-10-03T11:00:00")
    assert not narration.reusable_prior([entry], [unit]), "a clip of the replaced voice was reused"


def test_a_wav_without_a_sidecar_is_tracked_too():
    folder = _voices(Path(tempfile.mkdtemp()))
    wav = folder / "neutral.wav"
    wav.write_bytes(b"RIFF-old")
    before = narration.voice_fingerprint(VOICE)
    wav.write_bytes(b"RIFF-a-longer-new-clip")
    later = time.time() + 5
    os.utime(wav, (later, later))
    assert narration.voice_fingerprint(VOICE) not in ("", before)


def test_a_missing_voice_fingerprints_empty_and_recovers_when_it_appears():
    folder = _voices(Path(tempfile.mkdtemp()))
    assert narration.voice_fingerprint(VOICE) == ""
    (folder / "neutral.wav").write_bytes(b"RIFF")
    _write_meta(folder, "2026-10-03T10:00:00")
    assert narration.voice_fingerprint(VOICE) != "", "an empty answer was cached past the clip's arrival"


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

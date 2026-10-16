"""Rendered Qwen chunks track replaced voices without invalidating legacy audio.

Run directly: .venv/bin/python tests/test_voice_fingerprint.py
All voice/output files are synthetic; model calls and GPU probes are stubbed.
"""
# hardening-gate: isolated
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = tempfile.TemporaryDirectory(prefix="rendered-voice-fingerprint-")
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
os.environ.update(AUDIOBOOK_STATE_DIR=str(Path(SCRATCH.name) / "state"),
                  AUDIOBOOK_PROJECT=str(Path(SCRATCH.name) / "no-project"),
                  AUDIOBOOK_ENDPOINTS=str(Path(SCRATCH.name) / "endpoints.json"))
sys.path.insert(0, str(ROOT / "lib"))
import narration

UNITS = [
    {"index": 0, "text": "Hello.", "voice_name": "VoiceA/neutral", "seed": 1, "temperature": 0.7},
    {"index": 1, "text": "Goodbye.", "voice_name": "VoiceB/neutral", "seed": 2, "temperature": 0.7},
]


def _hash(unit):
    return narration._hash_chunk(unit["text"], unit["voice_name"], unit["seed"], unit["temperature"])


def test_legacy_reuse_and_stamped_reuse_remain_compatible():
    fps = {"VoiceA/neutral": "AAAA1111", "VoiceB/neutral": "BBBB2222"}
    with patch.object(narration, "voice_fingerprint", side_effect=lambda name: fps[name]):
        legacy = [{"index": u["index"], "hash": _hash(u), "status": "done"} for u in UNITS]
        stamped = [{**e, "voice_name": u["voice_name"], "voice_fp": fps[u["voice_name"]]}
                   for e, u in zip(legacy, UNITS)]
        assert len(narration.reusable_prior(legacy, UNITS)) == 2
        assert len(narration.reusable_prior(stamped, UNITS)) == 2
        fps["VoiceA/neutral"] = "REGENERATED"
        keep = narration.reusable_prior(stamped, UNITS)
        assert len(keep) == 1
        assert _hash(UNITS[0]) not in keep
        assert _hash(UNITS[1]) in keep
        # Keep this tradeoff explicit: old unstamped audio remains reusable.
        assert len(narration.reusable_prior(legacy, UNITS)) == 2
        assert not narration.reusable_prior([{**stamped[1], "status": "failed"}], UNITS)


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory(dir=SCRATCH.name) as directory:
        root = Path(directory)
        voices, output = root / "voices", root / "output"
        output.mkdir()
        for unit in UNITS:
            meta = voices / (unit["voice_name"] + ".meta.json")
            meta.parent.mkdir(parents=True, exist_ok=True)
            meta.write_text('{"generation": "original"}')
        narration.reset_voice_fingerprints()
        with patch.object(narration.voice_paths, "root", return_value=voices), \
             patch.object(narration, "_vram_is_measured", return_value=False), \
             patch.object(narration, "_qwen_tts_vram_mib", side_effect=AssertionError("GPU probe")), \
             patch.object(narration.tts, "unload", side_effect=AssertionError("model unload")), \
             patch.object(narration, "_warn"):
            yield voices, output
        narration.reset_voice_fingerprints()


def _fake_synthesis(output, duration=1.0):
    def synthesize(*, text, output_path, **kwargs):
        base = Path(output_path).name
        for i, line in enumerate(text):
            name = f"{base}.wav" if len(text) == 1 else f"{base}_{i:04d}.wav"
            (output / name).write_bytes(line.encode())
        return {"clips": [{"duration": duration} for _ in text]}
    return synthesize


def _render(units, output):
    return narration._synthesize_batch_with_backoff(
        units, units[0]["voice_name"], units[0]["seed"], units[0]["temperature"],
        output, "fixture/_batch", base_url="http://fixture.invalid:9")


def _assert_replaced_voice_is_rejected(voices, output, entries, units):
    # Exercise persistence as well as both reuse paths; never fabricate the stamps.
    manifest = output / "manifest.json"
    manifest.write_text(narration._manifest_json("script", units, entries))
    saved = json.loads(manifest.read_text())["chunks"]
    assert all(e["status"] == "done" for e in saved), saved
    assert all((output / f"{u['index']:04d}.wav").is_file() for u in units)
    assert [e["hash"] for e in saved] == [_hash(u) for u in units], "legacy hashes changed"
    assert len(narration.reusable_prior(saved, units)) == len(units)
    assert all(narration._same_voice(e) for e in saved)
    # A different size guarantees the stat cache notices, even on coarse filesystems.
    (voices / (units[0]["voice_name"] + ".meta.json")).write_text(
        '{"generation": "a newly regenerated reference voice"}')
    keep = narration.reusable_prior(saved, units)
    for entry, unit in zip(saved, units):
        expected = unit["voice_name"] != units[0]["voice_name"]
        assert (_hash(unit) in keep) == expected, "rendered clip reused after replacing its voice"
        assert narration._same_voice(entry) == expected, "in-place resume ignored replaced voice"


def test_normal_render_persists_identity_and_only_invalidates_replaced_voice():
    with fixture() as (voices, output), \
         patch.object(narration.tts, "synthesize", side_effect=_fake_synthesis(output)):
        entries = [entry for unit in UNITS for entry in _render([unit], output)]
        _assert_replaced_voice_is_rejected(voices, output, entries, UNITS)


def test_repaired_runaway_persists_voice_identity():
    with fixture() as (voices, output):
        calls = []
        normal = _fake_synthesis(output)
        runaway = _fake_synthesis(output, duration=1000.0)

        def synthesize(**kwargs):
            calls.append(kwargs)
            return (runaway if len(calls) == 1 else normal)(**kwargs)

        # Use the real repair path, with only the model request replaced.
        with patch.object(narration.tts, "synthesize", side_effect=synthesize):
            entries = _render(UNITS[:1], output)
        assert len(calls) == 2, "fixture did not exercise runaway repair"
        _assert_replaced_voice_is_rejected(voices, output, entries, UNITS[:1])


def test_oom_split_renders_persist_voice_identity():
    units = [UNITS[0], {**UNITS[0], "index": 1, "text": "Another line."}]
    with fixture() as (voices, output):
        calls = []
        normal = _fake_synthesis(output)

        def synthesize(**kwargs):
            calls.append(kwargs)
            if len(kwargs["text"]) > 1:
                raise narration.tts.TTSError("CUDA out of memory")
            return normal(**kwargs)

        with patch.object(narration.tts, "synthesize", side_effect=synthesize):
            entries = _render(units, output)
        assert len(calls) == 3, "fixture did not exercise recursive split"
        _assert_replaced_voice_is_rejected(voices, output, entries, units)


def test_pooled_chapter_manifests_keep_fingerprints_after_index_remapping():
    with fixture() as (voices, output):
        works = []
        for label, text in (("Chapter 1", "Hello."), ("Chapter 2", "Another chapter.")):
            raw = output / label / "raw"
            raw.mkdir(parents=True)
            unit = {**UNITS[0], "text": text}  # both chapter-local indexes are zero
            works.append({"label": label, "todo_units": [unit], "units": [unit],
                          "raw_dir": raw, "chunks_manifest": [], "script_hash": label,
                          "manifest_path": raw.parent / "manifest.json"})

        calls = []

        def synthesize(**kwargs):
            calls.append(kwargs)
            local = output / Path(kwargs["output_path"]).parent
            return _fake_synthesis(local)(**kwargs)

        with patch.object(narration, "_mount_root", return_value=output), \
             patch.object(narration, "_batch_limits", return_value={}), \
             patch.object(narration.tts, "synthesize", side_effect=synthesize):
            narration._pooled_batch_narration(output / "vault", "Book", works,
                                             backends=["http://fixture.invalid:9"])
        assert len(calls) == 1 and len(calls[0]["text"]) == 2, "fixture did not pool chapters"
        for work in works:
            entries = json.loads(work["manifest_path"].read_text())["chunks"]
            assert entries[0]["index"] == 0 and (work["raw_dir"] / "0000.wav").is_file()
            assert narration.reusable_prior(entries, work["units"])
        (voices / (UNITS[0]["voice_name"] + ".meta.json")).write_text(
            '{"generation": "new pooled reference voice"}')
        for work in works:
            entries = json.loads(work["manifest_path"].read_text())["chunks"]
            assert not narration.reusable_prior(entries, work["units"]), "pooled manifest lost identity"


if __name__ == "__main__":
    failures = 0
    tests = [(name, fn) for name, fn in globals().items() if name.startswith("test_")]
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS {name}")
        except Exception as error:
            failures += 1
            print(f"  FAIL {name}: {error!r}")
    print(f"{len(tests) - failures}/{len(tests)} passed")
    raise SystemExit(bool(failures))

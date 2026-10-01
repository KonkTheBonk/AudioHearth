"""The per-project TTS / seed-vc Setup (lib/audio_setup.py), and emotion
packs spread over every seed-vc server (emotion_conversion.run_emotion_packs).

What has to hold:

  * The 4070's TTS server is always on -- it alone registers and designs
    voices -- whatever the request says.
  * Lines per batch become narration's per-server limits, at the same 200
    padded characters per line narration has always budgeted.
  * endpoints.json lists the enabled cards primary-first and keeps entries
    the setup does not own.
  * Emotion packs: every character converted exactly once, on whichever
    server is free; a server that stops answering hands its character back;
    any other failure is that character's, and the run goes on.

No container or server is touched: endpoints, tts, seed_vc are stubbed.
"""
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import audio_setup  # noqa: E402
import emotion_conversion  # noqa: E402
import projects  # noqa: E402
import seed_vc  # noqa: E402

NV_TTS, AMD_TTS = "http://127.0.0.1:8090", "http://127.0.0.1:8094"
NV_VC, AMD_VC = "http://127.0.0.1:8091", "http://127.0.0.1:8095"


def _project(audio=None):
    project = Path(tempfile.mkdtemp())
    (project / f"{project.name}{projects.MANIFEST_SUFFIX}").write_text("{}")
    if audio is not None:
        projects.save(project, {"audio": audio})
    return project


def test_the_primary_tts_server_cannot_be_switched_off():
    setup = audio_setup.validate("tts", {"cards": {"qwen3-tts": {"enabled": False, "lines": 8},
                                                   "qwen3-tts-amd": {"enabled": True, "lines": 40}}})
    assert setup["cards"]["qwen3-tts"]["enabled"] is True, "voices could no longer be registered"
    assert setup["cards"]["qwen3-tts-amd"] == {"enabled": True, "lines": 40}


def test_validation():
    for bad in ({"cards": {"qwen3-tts": {"lines": 0}}}, {"cards": {"qwen3-tts": {"lines": 999}}},
                {"cards": {"nope": {"enabled": True}}}):
        try:
            audio_setup.validate("tts", bad)
        except audio_setup.SetupError:
            continue
        raise AssertionError(f"accepted {bad}")
    try:
        audio_setup.validate("seed_vc", {"cards": {"seed-vc": {"enabled": False}, "seed-vc-amd": {"enabled": False}}})
    except audio_setup.SetupError:
        pass
    else:
        raise AssertionError("seed-vc with no card at all")
    one = audio_setup.validate("seed_vc", {"cards": {"seed-vc": {"enabled": False}, "seed-vc-amd": {"enabled": True}}})
    assert one["cards"]["seed-vc"]["enabled"] is False, "either seed-vc card may be the only one"


def test_lines_per_batch_become_narrations_limits():
    project = _project({"tts": {"cards": {"qwen3-tts": {"enabled": True, "lines": 10},
                                          "qwen3-tts-amd": {"enabled": True, "lines": 40}}}})
    empty = _project()
    try:
        limits = audio_setup.batch_limits(project)
        assert limits[NV_TTS] == (10, 2000) and limits[AMD_TTS] == (40, 8000), limits
        default = audio_setup.batch_limits(empty)
        assert default[NV_TTS] == (12, 2400), "with no setup, the 4070 keeps the 2,400 budget it was tuned to"
    finally:
        shutil.rmtree(project, ignore_errors=True)
        shutil.rmtree(empty, ignore_errors=True)


def test_endpoints_list_enabled_cards_primary_first_and_keep_others():
    stored = {"tts": [{"base_url": "http://laptop:8090", "enabled": True, "label": "lan"},
                      {"base_url": AMD_TTS, "enabled": True, "label": "x"}]}
    saved = (audio_setup.endpoints.backends, audio_setup.endpoints.set_backends)
    audio_setup.endpoints.backends = lambda kind: [dict(b) for b in stored[kind]]
    audio_setup.endpoints.set_backends = lambda kind, entries: stored.__setitem__(kind, entries)
    try:
        audio_setup._set_endpoints("tts", audio_setup.validate("tts", {"cards": {
            "qwen3-tts": {"enabled": True, "lines": 12}, "qwen3-tts-amd": {"enabled": False, "lines": 12}}}))
        urls = [(b["base_url"], b["enabled"]) for b in stored["tts"]]
        assert urls == [(NV_TTS, True), (AMD_TTS, False), ("http://laptop:8090", True)], urls
    finally:
        audio_setup.endpoints.backends, audio_setup.endpoints.set_backends = saved


def test_services_to_run_and_stop():
    run, stop = audio_setup.services_to_run({
        "tts": audio_setup.validate("tts", {"cards": {"qwen3-tts-amd": {"enabled": False, "lines": 12}}}),
        "seed_vc": audio_setup.validate("seed_vc", {"cards": {"seed-vc": {"enabled": False},
                                                              "seed-vc-amd": {"enabled": True}}})})
    assert set(run) == {"qwen3-tts", "seed-vc-amd"} and set(stop) == {"qwen3-tts-amd", "seed-vc"}, (run, stop)


def test_tts_estimate_reproduces_the_4070_calibration():
    c = audio_setup.CARDS["tts"][0]
    for lines_x_longest, mib in ((366, 5409), (1098, 7718), (1830, 9962), (2562, 12380)):
        est = c["vram"]["fixed"] + c["vram"]["per_char"] * lines_x_longest
        assert abs(est - mib) <= 150, f"{lines_x_longest}: estimated {est:.0f}, measured {mib}"


def test_manifest_audio_section_is_replaced():
    project = _project({"tts": {"cards": {"qwen3-tts": {"enabled": True, "lines": 30}}}})
    try:
        projects.save(project, {"audio": {}})
        assert audio_setup.stored(project, "tts") is None, "a reset must not leave the old setup behind"
    finally:
        shutil.rmtree(project, ignore_errors=True)


def _run_packs(pool, behaviour):
    """run_emotion_packs over 12 fake characters with every collaborator stubbed.
    `behaviour(url, name)` returns a status or raises."""
    names = ("seed_vc_pool", "generate_emotion_pack", "pool_status")
    saved = {n: getattr(emotion_conversion, n) for n in names}
    saved_tts, saved_vc = emotion_conversion.tts.unload_all, seed_vc.unload_all
    calls = []
    lock = threading.Lock()

    def generate(item, *, book_name, category, progress_callback=None, cancel_event=None, base_url=None):
        time.sleep(0.01)
        with lock:
            calls.append((base_url, item["name"]))
        return {"status": behaviour(base_url, item["name"])}

    emotion_conversion.seed_vc_pool = lambda progress_callback=None: list(pool)
    emotion_conversion.generate_emotion_pack = generate
    emotion_conversion.pool_status = lambda book: {"ready": True}
    emotion_conversion.tts.unload_all = lambda: []
    seed_vc.unload_all = lambda: []
    messages = []
    try:
        result = emotion_conversion.run_emotion_packs(
            [{"name": f"C{i}"} for i in range(12)], book_name="B", category="main_characters",
            progress_callback=lambda e: messages.append(e.get("message", "")))
    finally:
        for n, fn in saved.items():
            setattr(emotion_conversion, n, fn)
        emotion_conversion.tts.unload_all, seed_vc.unload_all = saved_tts, saved_vc
    return result, calls, messages


def test_packs_spread_over_both_seed_vc_servers_once_each():
    result, calls, _ = _run_packs([NV_VC, AMD_VC], lambda url, name: "converted")
    assert sorted(result["generated"]) == sorted(f"C{i}" for i in range(12))
    assert len(calls) == 12, "a character was converted twice"
    assert {url for url, _ in calls} == {NV_VC, AMD_VC}, "both servers should take characters"


def test_a_dead_seed_vc_server_hands_its_character_back():
    def behaviour(url, name):
        if url == AMD_VC:
            raise seed_vc.SeedVCError(f"Cannot reach the seed-vc server at {url} -- is it up? (refused)")
        return "converted"
    result, calls, messages = _run_packs([NV_VC, AMD_VC], behaviour)
    assert sorted(result["generated"]) == sorted(f"C{i}" for i in range(12)), result
    assert not result["failed"], "the character the dead server held must be converted elsewhere"
    assert any("stopped answering" in m for m in messages), messages


def test_a_characters_own_failure_is_recorded_and_the_run_goes_on():
    def behaviour(url, name):
        if name == "C3":
            raise seed_vc.SeedVCError("/v1/convert failed (500): bad target audio")
        return "converted"
    result, calls, _ = _run_packs([NV_VC, AMD_VC], behaviour)
    assert result["failed"] == ["C3"], result
    assert len(result["generated"]) == 11


def test_no_seed_vc_server_is_a_clear_error():
    saved = emotion_conversion.seed_vc_pool
    emotion_conversion.seed_vc_pool = lambda progress_callback=None: []
    try:
        emotion_conversion.run_emotion_packs([{"name": "A"}], book_name="B", category="main_characters")
    except seed_vc.SeedVCError as e:
        assert "No seed-vc server" in str(e)
    else:
        raise AssertionError("ran with no seed-vc server")
    finally:
        emotion_conversion.seed_vc_pool = saved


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
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

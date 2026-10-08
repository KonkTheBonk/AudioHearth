"""The install's GPUs and model servers (lib/cards.py) feed the LLM Setup, the
TTS Setup and the container lists.

    .venv/bin/python tests/test_cards.py

Two machines. The development machine has no cards.json: its built-in
description must reproduce, field for field, the tables audio_setup, llm_setup
and tts_mounts held before -- a project's stored setup is keyed by these
service names. A laptop installed by the desktop app's setup (one RTX 3080 Ti
running everything) must come out with one server of each kind, the Qwen one
primary, and nothing of the development machine's left over.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import cards  # noqa: E402

LAPTOP = {
    "schema": 1,
    "cards": [{"id": "nvidia0", "label": "RTX 3080 Ti Laptop GPU", "vendor": "nvidia"}],
    "services": [
        {"kind": "llm", "card": "nvidia0", "service": "llm-nvidia0", "url": "http://llm-nvidia0:8080/v1"},
        {"kind": "tts", "card": "nvidia0", "service": "qwen3-tts-nvidia0", "url": "http://qwen3-tts-nvidia0:8090"},
        {"kind": "seed_vc", "card": "nvidia0", "service": "seed-vc-nvidia0", "url": "http://seed-vc-nvidia0:8091"},
        {"kind": "breeze", "card": "nvidia0", "service": "breeze-tts-nvidia0", "url": "http://breeze-tts-nvidia0:7860",
         "batch": [24, 6000]},
    ],
}


def _modules_with(state_dir) -> dict:
    """What audio_setup, llm_setup and tts_mounts hold when started on an
    install whose state folder is `state_dir` (None = no cards.json)."""
    code = """
import json, sys
sys.path.insert(0, "lib")
import audio_setup, llm_setup, tts_mounts
print(json.dumps({
    "audio": {k: [[c["service"], c["label"], c["vendor"], c["url"], c["primary"], c["vram"], c["greedy"],
                   list(c.get("batch") or [])] for c in v] for k, v in audio_setup.CARDS.items()},
    "llm": [[c["service"], c["label"], c["vendor"], c["preset"], c["url"], c["vram"]] for c in llm_setup.CARDS],
    "compose": tts_mounts.COMPOSE_SERVICES, "llm_services": tts_mounts.LLM_SERVICES,
    "extra": tts_mounts.EXTRA_TTS_SERVICES, "known": tts_mounts.KNOWN_SERVICES}))
"""
    env = {k: v for k, v in os.environ.items() if k != "AUDIOBOOK_STATE_DIR"}
    env["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")
    if state_dir is not None:
        env["AUDIOBOOK_STATE_DIR"] = str(state_dir)
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


def test_the_development_machine_keeps_its_tables():
    """Copied from audio_setup / llm_setup / tts_mounts as they were at 3cb7a15."""
    got = _modules_with(Path(tempfile.mkdtemp()))           # a state folder with no cards.json
    nv, amd = "RTX 4070 Ti SUPER", "Radeon AI PRO R9700"
    assert got["audio"] == {
        "tts": [["qwen3-tts", nv, "nvidia", "http://127.0.0.1:8090", True, {"fixed": 4247, "per_char": 3.17}, False, []],
                ["qwen3-tts-amd", amd, "amd", "http://127.0.0.1:8094", False, {"fixed": 6400, "per_char": 3.17}, True, []]],
        "seed_vc": [["seed-vc", nv, "nvidia", "http://127.0.0.1:8091", False, {"fixed": 4137}, False, []],
                    ["seed-vc-amd", amd, "amd", "http://127.0.0.1:8095", False, {"fixed": 5261}, True, []]],
        "breeze": [["breeze-tts", nv, "nvidia", "http://127.0.0.1:7860", False, {"fixed": 7700}, False, [32, 8500]],
                   ["breeze-tts-amd", amd, "amd", "http://127.0.0.1:7861", False, {"fixed": 7700}, True, [48, 11000]]],
    }, got["audio"]
    assert got["llm"] == [
        ["llm-4070", nv, "nvidia", "presets-4070.ini", "http://127.0.0.1:8092/v1",
         {"fixed": 7065, "per_1k": 12.96, "per_worker": 221}],
        ["llm-r9700", amd, "amd", "presets-r9700.ini", "http://127.0.0.1:8093/v1",
         {"fixed": 7152, "per_1k": 12.69, "per_worker": 227}],
    ], got["llm"]
    assert got["compose"] == ["qwen3-tts", "seed-vc"]
    assert got["llm_services"] == ["llm-4070", "llm-r9700"]
    assert got["extra"] == ["qwen3-tts-amd", "seed-vc-amd", "breeze-tts", "breeze-tts-amd"]
    assert got["known"] == ["qwen3-tts", "seed-vc", "llm-4070", "llm-r9700",
                            "qwen3-tts-amd", "seed-vc-amd", "breeze-tts", "breeze-tts-amd"]


def test_a_one_card_install_gets_one_server_of_each_kind():
    state = Path(tempfile.mkdtemp())
    (state / "cards.json").write_text(json.dumps(LAPTOP))
    got = _modules_with(state)
    label = "RTX 3080 Ti Laptop GPU"
    assert got["audio"]["tts"] == [["qwen3-tts-nvidia0", label, "nvidia", "http://qwen3-tts-nvidia0:8090", True,
                                    {"fixed": 4247, "per_char": 3.17}, False, []]], "the only Qwen server is primary"
    assert got["audio"]["breeze"][0][7] == [24, 6000], "a batch the generator chose wins over the vendor's"
    assert got["llm"] == [["llm-nvidia0", label, "nvidia", "presets-nvidia0.ini", "http://llm-nvidia0:8080/v1",
                           {"fixed": 7065, "per_1k": 12.96, "per_worker": 221}]]
    assert got["compose"] == ["qwen3-tts-nvidia0", "seed-vc-nvidia0"]
    assert got["llm_services"] == ["llm-nvidia0"]
    assert got["extra"] == ["breeze-tts-nvidia0"]
    assert not any("4070" in s or "amd" in s for s in got["known"]), got["known"]


def test_a_breeze_only_install_has_no_qwen_servers():
    data = {"cards": LAPTOP["cards"], "services": [s for s in LAPTOP["services"] if s["kind"] in ("llm", "breeze")]}
    state = Path(tempfile.mkdtemp())
    (state / "cards.json").write_text(json.dumps(data))
    got = _modules_with(state)
    assert got["audio"]["tts"] == [] and got["audio"]["seed_vc"] == []
    assert got["compose"] == [], "nothing always-on but the LLM"
    assert got["known"] == ["llm-nvidia0", "breeze-tts-nvidia0"]


def test_the_primary_is_the_first_nvidia_qwen_server():
    data = {"cards": [{"id": "amd0", "label": "R9700", "vendor": "amd"},
                      {"id": "nvidia0", "label": "3080 Ti", "vendor": "nvidia"}],
            "services": [{"kind": "tts", "card": "amd0", "service": "qwen3-tts-amd0", "url": "http://a:8090"},
                         {"kind": "tts", "card": "nvidia0", "service": "qwen3-tts-nvidia0", "url": "http://n:8090"}]}
    tts = cards.resolve(data)["tts"]
    assert [(e["service"], e["primary"]) for e in tts] == [("qwen3-tts-nvidia0", True), ("qwen3-tts-amd0", False)], \
        "primary first, as endpoints.json lists it"
    assert tts[1]["greedy"] and not tts[0]["greedy"], "ROCm's estimates are floors"


def test_a_service_on_an_unlisted_card_is_refused():
    try:
        cards.resolve({"cards": [], "services": [LAPTOP["services"][0]]})
    except cards.CardsError as e:
        assert "nvidia0" in str(e)
    else:
        raise AssertionError("a service on a card nobody listed was accepted")


# Zenith's stored LLM setup, made on the development machine (2026-10-07).
ZENITH_LLM = {"llm-4070": {"enabled": True, "workers": 5}, "llm-r9700": {"enabled": False, "workers": 3}}


def _with(data):
    """cards.carry_over as an install described by `data` would run it."""
    saved = cards.SERVICES
    cards.SERVICES = cards.resolve(data)
    return saved


def test_a_project_set_up_on_the_development_machine_carries_over_by_vendor():
    """Loading Zenith on an install failed with KeyError 'llm-nvidia0' (found
    2026-10-08): its setup is keyed llm-4070 / llm-r9700. Each entry moves to
    the install's server of the same kind on the same vendor's card."""
    two = {"cards": [{"id": "nvidia0", "label": "4070", "vendor": "nvidia"}, {"id": "amd0", "label": "R9700", "vendor": "amd"}],
           "services": [{"kind": "llm", "card": "nvidia0", "service": "llm-nvidia0", "url": "http://a/v1"},
                        {"kind": "llm", "card": "amd0", "service": "llm-amd0", "url": "http://b/v1"}]}
    saved = _with(two)
    try:
        assert cards.carry_over("llm", ZENITH_LLM) == {"llm-nvidia0": {"enabled": True, "workers": 5},
                                                       "llm-amd0": {"enabled": False, "workers": 3}}
        assert cards.carry_over("llm", {"llm-nvidia0": {"workers": 2}, "llm-4070": {"workers": 9}}) == \
            {"llm-nvidia0": {"workers": 2}}, "an entry under this install's own name wins"
    finally:
        cards.SERVICES = saved


def test_on_the_laptop_only_the_nvidia_entry_comes_along():
    saved = _with(LAPTOP)
    try:
        assert cards.carry_over("llm", ZENITH_LLM) == {"llm-nvidia0": {"enabled": True, "workers": 5}}
        assert cards.carry_over("breeze", {"breeze-tts-amd": {"enabled": True}}) == {}, "no AMD card here"
    finally:
        cards.SERVICES = saved


def test_an_ambiguous_pairing_is_not_guessed():
    two_nvidia = {"cards": [{"id": "nvidia0", "label": "a", "vendor": "nvidia"}, {"id": "nvidia1", "label": "b", "vendor": "nvidia"}],
                  "services": [{"kind": "llm", "card": c, "service": f"llm-{c}", "url": f"http://{c}/v1"} for c in ("nvidia0", "nvidia1")]}
    saved = _with(two_nvidia)
    try:
        assert cards.carry_over("llm", ZENITH_LLM) == {}, "two NVIDIA cards: which one was the 4070?"
    finally:
        cards.SERVICES = saved
    assert cards.vendor_of("qwen3-tts-amd") == "amd" and cards.vendor_of("seed-vc") == "nvidia"
    assert cards.vendor_of("breeze-tts-nvidia1") == "nvidia" and cards.vendor_of("mystery") is None


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)

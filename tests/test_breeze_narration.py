"""Step 5 in a Breeze project: which lines are directed, how they batch, the
retry ladder, and that a chapter renders, reuses and re-renders correctly.

    .venv/bin/python tests/test_breeze_narration.py

No server: breeze_tts.synthesize_items is stubbed and writes short silent wavs
where the real server would. Temp directories only -- the active project, both
audio trees and endpoints.json are pinned before anything is imported.
"""
import json
import math
import os
import sys
import tempfile
import threading
import wave
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

_SCRATCH = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()   # never an inherited one: it reached a real worker (2026-10-09)
os.environ["AUDIOBOOK_PROJECT"] = str(_SCRATCH / "no-project")
os.environ["AUDIOBOOK_ENDPOINTS"] = str(_SCRATCH / "endpoints.json")
os.environ["AUDIOBOOK_TTS_VOICES"] = str(_SCRATCH / "qwen-voices")
os.environ["AUDIOBOOK_TTS_OUTPUT"] = str(_SCRATCH / "qwen-output")

import audio_backend       # noqa: E402
import errlog              # noqa: E402
import audio_setup         # noqa: E402
import breeze_narration    # noqa: E402
import breeze_tts          # noqa: E402
import clip_ending         # noqa: E402
import export              # noqa: E402
import narration           # noqa: E402
import projects            # noqa: E402
import resource_monitor    # noqa: E402
import tts                 # noqa: E402

BOOK = "Book"
SERVERS = ["http://127.0.0.1:7860", "http://127.0.0.1:7861"]
resource_monitor.wait_until_llm_unloaded = lambda **kw: None

CAST = [
    {"name": "Narrator", "breeze": {"design": "x", "seed": 1000}},
    {"name": "Anna", "aliases": [], "breeze": {"design": "x", "seed": 1001}},
    {"name": "Bo", "aliases": [], "breeze": {"design": "x", "seed": 1002}},
    {"name": "Extra", "aliases": [], "voice_mode": "archetype", "archetype": "generic_kid_1", "breeze": {}},
    {"name": "Ghost", "aliases": [], "breeze": {"design": "x", "seed": 1003}},      # no voice designed
]


def _line(speaker, text, emotion="neutral", direction=None, **extra):
    line = {"speaker": speaker, "text": text, "emotion": emotion, "sentence_emotions": [emotion], **extra}
    if direction:
        line["direction"] = direction
    return line


def _wav(path: Path, seconds: float = 0.2):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        # A quiet tone, not digital silence: assembly paces the clips, and
        # pacing trims silence -- an all-silent chapter is a broken render.
        n = int(24000 * seconds)
        w.writeframes(b"".join(int(3000 * math.sin(2 * math.pi * 220 * i / 24000)).to_bytes(2, "little", signed=True)
                               for i in range(n)))


@contextmanager
def _project(script_lines=()):
    """A Breeze project with voices for Narrator, Anna, Bo and the kid
    archetype, the script as Chapter 1, and a stubbed synthesize_items.
    Yields (project, requests)."""
    project = projects.create(Path(tempfile.mkdtemp()), "P")
    audio_backend.set_active(project, "breeze")
    voices, output = projects.voices_dir(project, "breeze"), projects.audio_dir(project, "breeze")
    env = {"AUDIOBOOK_PROJECT": str(project), "AUDIOBOOK_BREEZE_VOICES": str(voices),
           "AUDIOBOOK_BREEZE_OUTPUT": str(output)}
    saved_env = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    for category, name in (("main_characters", "Narrator"), ("main_characters", "Anna"),
                           ("main_characters", "Bo"), ("generic_voices", "generic_kid_1")):
        folder = voices / BOOK / category / name
        _wav(folder / "neutral.wav")
        (folder / "neutral.reference.txt").write_text("words")
    script = projects.llm_dir(project, BOOK) / "script" / "Chapter 1.json"
    script.parent.mkdir(parents=True)
    script.write_text(json.dumps(list(script_lines)), encoding="utf-8")
    (projects.llm_dir(project, BOOK) / "characters.json").write_text(json.dumps(CAST), encoding="utf-8")
    audio_setup.write(project)       # endpoints.json: both Breeze cards on

    requests, lock = [], threading.Lock()

    def synthesize_items(items, base_url=None):
        with lock:
            requests.append({"server": base_url, "items": items})
        clips = []
        for item in items:
            _wav(output / f"{item['output_path']}.wav")
            clips.append({"seconds": 1.0, "truncated": False})
        return {"clips": clips}

    saved = (breeze_tts.synthesize_items, breeze_tts.list_voices, tts.list_voices)
    breeze_tts.synthesize_items = synthesize_items
    breeze_tts.list_voices = lambda base_url=None: [{"name": n} for n in range(len(list(voices.rglob("*.wav"))))]

    def no_qwen(*a, **k):
        raise AssertionError("a Breeze project asked the Qwen TTS server")
    tts.list_voices = no_qwen
    narration.reset_voice_fingerprints()
    try:
        yield project, requests
    finally:
        breeze_tts.synthesize_items, breeze_tts.list_voices, tts.list_voices = saved
        for k, v in saved_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _units(lines):
    return narration.resolve_chapter_units(BOOK, "1", lines, CAST, narration._registered_voices())


def test_every_line_is_directed_and_fallback_narration_merges():
    lines = [
        _line("NARRATOR", "The wind rose."),
        _line("NARRATOR", "The lanterns swung and the watchmen pulled their cloaks tight against it."),
        _line("ANNA", "(laughs) You call that a storm?", "amused", "Teasing, light and quick."),
        _line("NARRATOR", "She was already walking away.", direction="Quiet, a little wistful."),
        _line("BO", "Wait!", "furious"),                      # no direction: from its emotion
        _line("BO", "Fine.", "neutral"),                      # neutral, no direction: the neutral fallback
        _line("NARRATOR", "He shrugged.", direction=""),      # "" from older chunking: the narration fallback
    ]
    with _project(lines):
        units = _units(lines)["units"]
        assert [(u["character"], u["instruction"]) for u in units] == [
            ("Narrator", breeze_narration.NARRATION_DIRECTION),
            ("Anna", "Teasing, light and quick."),
            ("Narrator", "Quiet, a little wistful."),
            ("Bo", breeze_narration.EMOTION_INSTRUCTIONS["furious"]),
            ("Bo", breeze_narration.EMOTION_INSTRUCTIONS["neutral"]),
            ("Narrator", breeze_narration.NARRATION_DIRECTION),
        ], units
        assert units[0]["text"].startswith("The wind rose. The lanterns"), "fallback narration lines merge"
        assert units[1]["text"] == "(laughs) You call that a storm?", "the vocal event reaches the server"
        assert all(u["cfg"] == 4.0 for u in units), "nothing is a plain clone"
        assert units[0]["temperature"] is None
        assert units[0]["voice_name"] == f"{BOOK}/main_characters/Narrator/neutral" and units[0]["seed"] == 1000


def test_a_long_directed_line_splits_and_keeps_its_direction():
    long = " ".join(f"This is sentence number {i} of a long speech that goes on." for i in range(12))
    with _project():
        units = _units([_line("ANNA", long, "tense", "Building to a shout.")])["units"]
        assert len(units) > 1 and all(u["instruction"] == "Building to a shout." for u in units)
        assert all(len(u["text"]) <= 300 for u in units)


def test_archetypes_and_missing_voices():
    with _project():
        resolved = _units([_line("EXTRA", "Mister!", "surprised"), _line("GHOST", "Boo.", "neutral")])
        assert resolved["units"][0]["voice_name"] == f"{BOOK}/generic_voices/generic_kid_1/neutral"
        assert "no Breeze voice yet" in resolved["blocked"]["Ghost"]


def test_the_hash_keeps_qwen_and_moves_with_direction_and_cfg():
    qwen = {"text": "Hi.", "voice_name": "v", "seed": 1, "temperature": 0.72}
    assert narration._unit_hash(qwen) == narration._hash_chunk("Hi.", "v", 1, 0.72), "Qwen hashes unchanged"
    breeze = {"text": "Hi.", "voice_name": "v", "seed": 1, "temperature": None, "instruction": "Soft.", "cfg": 4.0}
    hashes = {narration._unit_hash(breeze), narration._unit_hash({**breeze, "cfg": 3.0}),
              narration._unit_hash({**breeze, "instruction": "Loud."}),
              narration._unit_hash({**breeze, "instruction": None, "cfg": None})}
    assert len(hashes) == 4 and narration._unit_hash(qwen) not in hashes


def test_batches_mix_voices_and_every_item_is_directed():
    lines = [_line("NARRATOR", f"Line {i} of the story went on a while.", direction=None) if i % 2 else
             _line("ANNA" if i % 4 else "BO", f"Spoken {i}.", "tense", "Clipped.") for i in range(20)]
    with _project(lines) as (project, requests):
        narration.generate_chapter_narration(project, BOOK, "1", CAST)
        items = [i for r in requests for i in r["items"]]
        assert items and all(i.get("instruction") and i.get("cfg_scale") == 4.0 for i in items), items
        assert any(len({i["voice"] for i in r["items"]}) > 1 for r in requests), "a batch mixes voices"


def test_a_chapter_renders_reuses_and_rerenders_every_line_on_a_new_cfg():
    lines = [_line("NARRATOR", "It was late."), _line("ANNA", "Go home.", "weary", "Tired, gentle."),
             _line("NARRATOR", "Nobody moved.")]
    with _project(lines) as (project, requests):
        result = narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert result["status"] == "done", result
        manifest = json.loads((projects.narration_dir(project, BOOK, "breeze") / "Chapter 1.manifest.json").read_text())
        assert len(manifest["chunks"]) == 3 and all(c["status"] == "done" for c in manifest["chunks"])
        assert (projects.narration_dir(project, BOOK, "breeze") / "Chapter 1.wav").is_file()
        qwen = projects.narration_dir(project, BOOK, "qwen")
        assert not qwen.exists() or not any(qwen.iterdir()), "nothing lands in the Qwen tree"

        rendered = sum(len(r["items"]) for r in requests)
        narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert sum(len(r["items"]) for r in requests) == rendered, "an unchanged chapter re-renders nothing"

        setup = audio_setup.validate("breeze", {"cards": {"breeze-tts": {"enabled": True},
                                                          "breeze-tts-amd": {"enabled": True}},
                                                "direction_cfg": 3.0})
        projects.save(project, {"audio": {"breeze": setup}})
        requests.clear()
        narration.generate_chapter_narration(project, BOOK, "1", CAST)
        again = [i for r in requests for i in r["items"]]
        assert sorted(i["text"] for i in again) == ["Go home.", "It was late.", "Nobody moved."], again
        assert all(i["cfg_scale"] == 3.0 for i in again), again


def test_a_runaway_is_retried_alone_then_as_a_plain_clone():
    with _project([_line("ANNA", "Go home.", "weary", "Tired, gentle.")]) as (project, requests):
        working = breeze_tts.synthesize_items
        calls = []

        def runaway_until_plain(items, base_url=None):
            calls.append(items)
            out = working(items, base_url)
            for item, clip in zip(items, out["clips"]):
                if item.get("instruction"):
                    clip["truncated"] = True
            return out
        breeze_tts.synthesize_items = runaway_until_plain
        result = narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert result["status"] == "done", result
        seeds = [(c[0]["seed"], bool(c[0].get("instruction"))) for c in calls]
        assert seeds == [(1001, True), (1001, True), (1002, True), (1003, True), (1001, False)], seeds
        warnings = errlog.recent(kind="narration_warning", path=projects.logs_dir(project) / "errors.jsonl")
        assert len(warnings) == 1 and "plain clone" in warnings[0]["message"], warnings
        assert warnings[0]["label"] == "1" and warnings[0]["chunk"] == 0 and warnings[0]["character"] == "Anna"


def _junk_ending(path: Path):
    """A clip that ends in a burst after the line: tone, a dip, a short burst at the cut."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        tone = lambda s, hz=220: b"".join(int(6000 * math.sin(2 * math.pi * hz * i / 24000)).to_bytes(2, "little", signed=True)
                                          for i in range(int(24000 * s)))
        w.writeframes(tone(1.0) + b"\0\0" * int(24000 * 0.3) + tone(0.06, 90))


def _junk_on(seeds):
    """Wrap the fixture's synthesize_items: clips rendered on `seeds` end in a burst."""
    working = breeze_tts.synthesize_items
    calls = []

    def synthesize_items(items, base_url=None):
        out = working(items, base_url)
        for item in items:
            calls.append(item["seed"])
            if item["seed"] in seeds:
                _junk_ending(Path(os.environ["AUDIOBOOK_BREEZE_OUTPUT"]) / f"{item['output_path']}.wav")
        return out
    return synthesize_items, calls


def test_a_clip_ending_in_noise_is_rendered_again_on_another_seed():
    """2026-10-14: Breeze sometimes ends a clip with a thump or a yelp after the
    line. The same seed gives the same burst, so the line goes alone on the next."""
    with _project([_line("ANNA", "Go home.", "weary", "Tired, gentle.")]) as (project, requests):
        breeze_tts.synthesize_items, calls = _junk_on({1001})
        result = narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert result["status"] == "done", result
        assert calls == [1001, 1002], calls
        raw = narration._local_output_dir(BOOK, "1") / "raw" / "0000.wav"
        assert clip_ending.check_file(raw) is None, "the clean retake replaced the noisy clip"
        warnings = errlog.recent(kind="narration_warning", path=projects.logs_dir(project) / "errors.jsonl")
        assert any("clean on seed 1002" in w["message"] for w in warnings), warnings


def test_a_clip_noisy_on_every_seed_is_kept_and_logged():
    with _project([_line("ANNA", "Go home.", "weary", "Tired, gentle.")]) as (project, requests):
        breeze_tts.synthesize_items, calls = _junk_on({1001, 1002, 1003})
        result = narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert result["status"] == "done" and calls == [1001, 1002, 1003], (result, calls)
        warnings = errlog.recent(kind="narration_warning", path=projects.logs_dir(project) / "errors.jsonl")
        assert any("kept as it was" in w["message"] for w in warnings), warnings


def test_repair_fixes_a_chapter_rendered_before_and_rebuilds_it():
    lines = [_line("ANNA", "Go home.", "weary", "Tired, gentle."), _line("BO", "No.", "neutral", "Flat.")]
    with _project(lines) as (project, requests):
        assert narration.generate_chapter_narration(project, BOOK, "1", CAST)["status"] == "done"
        raw = narration._local_output_dir(BOOK, "1") / "raw"
        _junk_ending(raw / "0001.wav")                      # as if rendered before the check existed
        narration.reassemble_chapters(project, BOOK, CAST, ["1"], skip_finished=False)
        chapter = narration._chapter_wav_path(project, BOOK, "1")
        noisy = chapter.read_bytes()
        result = breeze_narration.repair_clip_endings(project, BOOK, CAST, ["1"])
        assert result["found"] == 1 and result["fixed"] == 1 and result["rebuilt"] == ["1"], result
        assert clip_ending.check_file(raw / "0001.wav") is None and clip_ending.check_file(raw / "0000.wav") is None
        assert chapter.read_bytes() != noisy, "the chapter was rebuilt from the clean clip"
        assert breeze_narration.repair_clip_endings(project, BOOK, CAST, ["1"])["found"] == 0, "nothing left to repair"


def test_the_rocm_batch_bug_falls_back_to_one_line_at_a_time():
    lines = [_line("NARRATOR", f"Plain narration line number {i}, long enough to stand alone.") for i in range(3)]
    lines = [l for pair in zip(lines, [_line("ANNA", "Hm.", "pensive", "Doubtful.")] * 3) for l in pair]
    with _project(lines) as (project, requests):
        working = breeze_tts.synthesize_items

        def rocm(items, base_url=None):
            if len(items) > 1:
                raise breeze_tts.BreezeTTSError("/v1/synthesize_items failed (500): expected scalar type BFloat16 but found Float")
            return working(items, base_url)
        breeze_tts.synthesize_items = rocm
        result = narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert result["status"] == "done", result


def test_an_out_of_memory_batch_is_split():
    lines = [_line("ANNA", f"Line {i}.", "tense", "Clipped.") for i in range(8)]
    with _project(lines) as (project, requests):
        working = breeze_tts.synthesize_items

        def small_card(items, base_url=None):
            if len(items) > 2:
                raise breeze_tts.BreezeTTSError("/v1/synthesize_items failed (507): Out of GPU memory: HIP out of memory")
            return working(items, base_url)
        breeze_tts.synthesize_items = small_card
        result = narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert result["status"] == "done" and result["done_chunks"] == 8, result
        splits = errlog.recent(kind="narration_warning", path=projects.logs_dir(project) / "errors.jsonl")
        assert splits and all("split" in w["message"] and w["labels"] == ["1"] for w in splits), splits


def test_a_breeze_export_carries_only_what_was_typed():
    """No notice is appended to a Breeze export's tags any more (dropped at
    the user's request, 2026-10-04): the comment is exactly what was typed."""
    assert export.tags_for({"title": "T", "comment": "Mine."}, "T", "breeze")["comment"] == "Mine."
    assert "comment" not in export.tags_for({"title": "T"}, "T", "breeze")
    assert export.tags_for({"title": "T"}, "T", "breeze") == export.tags_for({"title": "T"}, "T", "qwen")


def test_the_export_speed_is_remembered_per_backend():
    import server
    with _project() as (project, requests):
        assert server._export_speed() == 1.0
        assert server._resolve_export_speed(1.15) == 1.15
        assert server._resolve_export_speed(None) == 1.15, "an export without a speed uses the remembered one"
        audio_backend.set_active(project, "qwen")
        assert server._export_speed() == 1.0, "Qwen keeps its own"
        try:
            server._resolve_export_speed(5)
        except server.HTTPException as e:
            assert e.status_code == 400
        else:
            raise AssertionError("speed 5 accepted")


def test_the_direction_cfg_is_checked():
    assert audio_setup.validate("breeze", {"cards": {"breeze-tts": {"enabled": True}}})["direction_cfg"] == 4.0
    for bad in (0.5, 9, "x"):
        try:
            audio_setup.validate("breeze", {"cards": {"breeze-tts": {"enabled": True}}, "direction_cfg": bad})
        except audio_setup.SetupError:
            continue
        raise AssertionError(f"direction cfg {bad!r} accepted")


def test_a_scene_break_is_a_pause_never_a_clip():
    import pacing
    lines = [_line("NARRATOR", "I groaned and pulled up the system again. Load."),
             _line("NARRATOR", "***", direction="A short, deliberate pause."),
             _line("ANNA", "Wait!", "tense", "Urgent and strained.")]
    with _project(lines) as (project, requests):
        result = narration.generate_chapter_narration(project, BOOK, "1", CAST)
        assert result["status"] == "done", result
        sent = [i["text"] for r in requests for i in r["items"]]
        assert "***" not in sent and len(sent) == 2, sent
        units = _units(lines)["units"]
        assert units[1]["paragraph_break"] == "scene"
    gap = pacing.gap_for({"speaker": "NARRATOR", "text": "Load."}, {"speaker": "ANNA", "paragraph_break": "scene"},
                         pacing.DEFAULTS)
    assert gap == (pacing.DEFAULTS["gap_scene_break_ms"], "scene break"), gap


def test_the_script_dialog_shows_what_is_narrated():
    """It showed the chunker's file only, so a chapter narrated with its
    accepted rewrites looked untouched (Book 1 9-10, 2026-10-10)."""
    import config
    import script_enhancement as se
    import server
    lines = [_line("NARRATOR", "[ System Notification ] Damage Received: -1 HP"),
             _line("ANNA", "Wait!", "tense", "Urgent."),
             _line("NARRATOR", "She left.")]
    with _project(lines) as (project, requests):
        vault = config.vault_path()
        accepted = se.patch_dir(vault, BOOK, "accepted") / "Chapter 1.json"
        accepted.parent.mkdir(parents=True, exist_ok=True)
        accepted.write_text(json.dumps({"changes": {
            "0": {"base_sha": se._text_sha(lines[0]["text"]), "before": lines[0]["text"],
                  "after": "System Notification Damage Received: minus one hit point"},
            "2": {"base_sha": se._text_sha("She walked away."), "before": "She walked away.", "after": "She went."},
        }}), encoding="utf-8")
        saved = config.book_name
        config.book_name = lambda: BOOK
        try:
            data = server.chunking_script("1")
        finally:
            config.book_name = saved
        assert [l["text"] for l in data["lines"]] == [l["text"] for l in lines], "the file is still returned as it is"
        assert data["narrated"] == ["System Notification Damage Received: minus one hit point", "Wait!", "She left."]
        assert data["stale"] == [2], data["stale"]


def test_no_cfg_goes_below_two():
    try:
        audio_setup.validate("breeze", {"cards": {"breeze-tts": {"enabled": True}}, "direction_cfg": 1.5})
    except audio_setup.SetupError:
        pass
    else:
        raise AssertionError("direction cfg 1.5 accepted")
    with _project() as (project, requests):
        projects.save(project, {"audio": {"breeze": {"cards": {"breeze-tts": {"enabled": True}},
                                                "direction_cfg": 1.5}}})   # saved before the rule
        assert audio_setup.direction_cfg(project) == 2.0
    item = breeze_narration._item({"text": "Hi.", "voice_name": "v", "seed": 1, "instruction": "Soft.", "cfg": 1.0}, "x")
    assert item["cfg_scale"] == 2.0
    sent = []
    saved = breeze_tts._post
    breeze_tts._post = lambda route, payload, base_url=None: sent.append(payload) or {"clips": [{}]}
    try:
        breeze_tts.design("A calm man.", "Hello.", "out", 1, cfg_scale=1.0)
        breeze_tts.clone("Hello.", "v", instruction="Soft.", cfg_scale=1.2)
        breeze_tts.clone("Hello.", "v", cfg_scale=3.0)
    finally:
        breeze_tts._post = saved
    assert [p.get("cfg_scale") for p in sent] == [2.0, 2.0, None], sent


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

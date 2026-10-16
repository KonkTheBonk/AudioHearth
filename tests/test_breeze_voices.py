"""Step 3 in a Breeze project: voices designed from the Breeze design, into the
Breeze tree, with Breeze's own seeds -- spread over both cards.

    .venv/bin/python tests/test_breeze_voices.py

No server: breeze_tts's calls are stubbed and write placeholder wavs where the
real server would. Temp directories only -- the active project, both voice
trees, endpoints.json and the bad-seed files are all pinned before anything is
imported, so neither the user's project nor the repo's files are touched.
"""
import json
import os
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

_SCRATCH = Path(tempfile.mkdtemp())
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()   # never an inherited one: it reached a real worker (2026-10-09)
os.environ["AUDIOBOOK_PROJECT"] = str(_SCRATCH / "no-project")
os.environ["AUDIOBOOK_ENDPOINTS"] = str(_SCRATCH / "endpoints.json")
os.environ["AUDIOBOOK_TTS_VOICES"] = str(_SCRATCH / "qwen-voices")

import audio_backend      # noqa: E402
import audio_setup        # noqa: E402
import breeze_casting  # noqa: E402
import breeze_tts         # noqa: E402
import generic_cast       # noqa: E402
import projects           # noqa: E402
import resource_monitor   # noqa: E402
import seed_registry      # noqa: E402
import seed_vc            # noqa: E402
import tts                # noqa: E402
import voice_acoustics    # noqa: E402
import voice_generation   # noqa: E402
import voice_packs        # noqa: E402
import voice_paths        # noqa: E402

BOOK = "Book"
SERVERS = ["http://a:7860", "http://b:7861"]

seed_registry.LOCAL_BAD_PATH = _SCRATCH / "bad_seeds.local.json"
seed_registry.BREEZE_LOCAL_BAD_PATH = _SCRATCH / "bad_seeds.breeze.local.json"
seed_registry.SHIPPED_BAD_PATH = _SCRATCH / "bad_seeds.json"
generic_cast._OVERRIDES_PATH = _SCRATCH / "qwen-voices" / ".archetype_seed_overrides.json"
resource_monitor.wait_until_llm_unloaded = lambda **kw: None


def _character(name, design="A woman in her thirties with a clear, warm voice.", sex="female", **extra):
    return {"name": name, "sex": sex, "age_bucket": "young_adult", "age_number": 30, "pitch": "medium",
            "pitch_source": "default", "characteristics": ["warm"], "is_human": True, "vocal_trait": None,
            "voice_seed": 1000, "breeze": {"design": design, "design_version": breeze_casting.CAST_VERSION}, **extra}


@contextmanager
def _breeze_project(characters=()):
    """A Breeze project loaded through the env overrides, with stubbed servers.
    Yields (project, characters_path, calls)."""
    project = projects.create(Path(tempfile.mkdtemp()), "P")
    audio_backend.set_active(project, "breeze")
    voices, output = project / "breeze" / "voices", project / "breeze" / "audio"
    voices.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    env = {"AUDIOBOOK_PROJECT": str(project), "AUDIOBOOK_BREEZE_VOICES": str(voices),
           "AUDIOBOOK_BREEZE_OUTPUT": str(output)}
    saved_env = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    calls, lock = [], threading.Lock()

    def design(description, text, output_path, seed, cfg_scale=None, base_url=None):
        time.sleep(0.02)          # long enough for both workers to take turns
        with lock:
            calls.append({"description": description, "text": text, "seed": seed, "cfg": cfg_scale,
                          "server": base_url})
        dest = output / f"{output_path}.wav"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(f"RIFF-{seed}-{base_url}".encode())
        return {"path": f"/output/{output_path}.wav", "seconds": 12.0}

    saved = (breeze_tts.design, breeze_tts.available_servers, voice_acoustics.is_plausible_for_sex,
             tts.register_voice, tts.list_voices, breeze_tts.similarity)
    breeze_tts.design = design

    def no_similarity(*a, **k):        # the sex check then falls back to the (stubbed) F0 range
        raise breeze_tts.BreezeTTSError("no Breeze server in this test")
    breeze_tts.similarity = no_similarity
    breeze_tts.available_servers = lambda: list(SERVERS)
    voice_acoustics.is_plausible_for_sex = lambda path, sex, age=None: True

    def no_qwen(*a, **k):
        raise AssertionError("a Breeze project called the Qwen TTS server")
    tts.register_voice = no_qwen
    tts.list_voices = no_qwen
    path = project / BOOK / "Characters" / "characters.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(list(characters)), encoding="utf-8")
    try:
        yield project, path, calls
    finally:
        (breeze_tts.design, breeze_tts.available_servers, voice_acoustics.is_plausible_for_sex,
         tts.register_voice, tts.list_voices, breeze_tts.similarity) = saved
        for k, v in saved_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_a_breeze_voice_is_designed_from_its_design_into_the_breeze_tree():
    anna = _character("Anna")
    with _breeze_project([anna]) as (project, path, calls):
        meta = voice_generation.generate_neutral_voice(anna, [anna], book_name=BOOK)
        assert calls[0]["description"] == anna["breeze"]["design"]
        assert meta["design_version"] == breeze_casting.CAST_VERSION, "a voice records the design version it came from"
        assert calls[0]["cfg"] == voice_generation.CFG_DEFAULT
        folder = project / "breeze" / "voices" / BOOK / "main_characters" / "Anna"
        assert (folder / "neutral.wav").is_file(), "the clip moves into the Breeze voices tree"
        assert (folder / "neutral.reference.txt").read_text() == voice_generation.REFERENCE_TEXT, \
            "the transcript sidecar is what lets the server clone it"
        stored = json.loads((folder / "neutral.meta.json").read_text())
        assert stored["backend"] == "breeze" and stored["server"] in SERVERS and stored["cfg_scale"] == 4.0
        assert not list((project / "breeze" / "audio" / "_design").glob("*.wav")), "no scratch clip left behind"
        assert not (project / "qwen" / "voices" / BOOK).exists(), "nothing in the Qwen tree"
        assert meta["seed"] == voice_generation.BASE_SEED, "Breeze seeds ignore voice_seed (1000 is Qwen's)"
        assert projects.used_seeds(project, "breeze") == {str(meta["seed"]): [f"{BOOK}/main_characters/Anna/neutral"]}
        assert projects.used_seeds(project, "qwen") == {}


def test_generate_all_spreads_over_both_servers_with_distinct_seeds_saved_as_breeze_seed():
    cast = [_character(f"C{i}") for i in range(6)] + [_character("Extra", voice_mode="archetype")]
    with _breeze_project(cast) as (project, path, calls):
        result = voice_generation.generate_all_neutral_voices(path, book_name=BOOK)
        assert sorted(result["generated"]) == [f"C{i}" for i in range(6)] and not result["failed"], result
        assert {c["server"] for c in calls} == set(SERVERS), "both cards take characters"
        seeds = [c["seed"] for c in calls]
        assert len(set(seeds)) == 6, f"two workers were given one seed: {seeds}"
        saved = json.loads(path.read_text())
        for c in saved[:6]:
            assert c["breeze"]["seed"] in seeds and c["breeze"]["design"], c
            assert c["voice_seed"] == 1000, "the Qwen seed is never touched"
        assert "seed" not in saved[6]["breeze"], "archetype-mode characters get no voice of their own"


def test_a_server_that_stops_answering_hands_its_character_to_the_other():
    cast = [_character(f"C{i}") for i in range(4)]
    with _breeze_project(cast) as (project, path, calls):
        working = breeze_tts.design

        def flaky(description, text, output_path, seed, cfg_scale=None, base_url=None):
            if base_url == SERVERS[1]:
                raise breeze_tts.BreezeTTSError(f"Cannot reach the Breeze server at {base_url}")
            return working(description, text, output_path, seed, cfg_scale, base_url)
        breeze_tts.design = flaky
        result = voice_generation.generate_all_neutral_voices(path, book_name=BOOK)
        assert sorted(result["generated"]) == [f"C{i}" for i in range(4)] and not result["failed"], result
        assert {c["server"] for c in calls} == {SERVERS[0]}


def test_a_regenerate_goes_back_to_the_card_that_made_the_voice():
    """The same seed renders a different voice on the other card."""
    anna = _character("Anna")
    with _breeze_project([anna]) as (project, path, calls):
        voice_generation.generate_neutral_voice(anna, [anna], book_name=BOOK, base_url=SERVERS[1])
        voice_generation.generate_neutral_voice(anna, [anna], book_name=BOOK)
        assert [c["server"] for c in calls] == [SERVERS[1], SERVERS[1]]


def test_a_wrong_sex_voice_is_retried_and_its_seed_is_bad_for_breeze_only():
    anna = _character("Anna")
    with _breeze_project([anna]) as (project, path, calls):
        verdicts = iter([False, True])
        voice_acoustics.is_plausible_for_sex = lambda p, sex, age=None: next(verdicts)
        meta = voice_generation.generate_with_retries(anna, [anna], book_name=BOOK)
        first, second = calls[0]["seed"], calls[1]["seed"]
        assert meta["seed"] == second != first and meta["acoustic_check"] == "passed"
        assert seed_registry.is_bad(first, backend="breeze")
        assert not seed_registry.is_bad(first, backend="qwen"), "a Breeze failure says nothing about Qwen"


def test_status_reports_what_breeze_designs_from():
    with _breeze_project() as (project, path, calls):
        ready = voice_generation.neutral_voice_status(BOOK, voice_paths.MAIN_CHARACTERS, _character("Anna"))
        assert ready["is_enriched"] and ready["instruct_preview"].startswith("A woman in her thirties")
        assert ready["cfg_default"] == 4.0 and ready["temperature_default"] is None and ready["backend"] == "breeze"
        bare = _character("Bo", breeze={})
        assert not voice_generation.neutral_voice_status(BOOK, voice_paths.MAIN_CHARACTERS, bare)["is_enriched"]
        try:
            voice_generation.generate_neutral_voice(bare, [bare], book_name=BOOK)
        except ValueError as e:
            assert "Enrich voice profiles" in str(e)
        else:
            raise AssertionError("designed a voice from no description")
        voice_generation.generate_neutral_voice(bare, [bare], book_name=BOOK, instruct="An old man, gravelly.")
        assert calls[-1]["description"] == "An old man, gravelly.", "a hand-written design is enough"
        old = _character("Cy", breeze={"design": "A man in his forties with a medium-pitched, mellow voice."})
        assert not voice_generation.neutral_voice_status(BOOK, voice_paths.MAIN_CHARACTERS, old)["is_enriched"], \
            "a design from before the current casting counts as none"


def test_a_voice_is_judged_male_or_female_by_its_lean_not_its_pitch():
    """Measured 2026-10-09: believable fast or shouting men averaged 207-321 Hz
    and failed the F0 range; the CAMPPlus lean against the shipped references
    put every one of them with the men and the one take that sounded wrong
    (Hank, +0.007, 253 Hz) in between."""
    import breeze_sex_check
    refs = sorted(p.name for p in breeze_sex_check.REFERENCE_DIR.glob("*.wav"))
    assert sum(r.startswith("male_") for r in refs) == 4 and sum(r.startswith("female_") for r in refs) == 4, refs
    with _breeze_project() as (project, path, calls):
        def similar(male, female):
            def answer(names, base_url=None):
                clip = names[0]
                return [{"a": clip, "b": r, "score": male if "/male_" in r else female} for r in names[1:]]
            return answer
        cases = [((0.40, 0.25), "male", True), ((0.40, 0.25), "female", False),     # clearly a man
                 ((0.20, 0.45), "female", True), ((0.31, 0.30), "male", None),       # inside the margin
                 ((0.40, 0.25), "unknown", None)]
        for (m, f), sex, expected in cases:
            breeze_tts.similarity = similar(m, f)
            got, lean = breeze_sex_check.verdict("Book/main_characters/X/neutral", sex)
            assert got is expected, ((m, f), sex, got, lean)
        assert (project / "breeze" / "audio" / breeze_sex_check.FOLDER / refs[0]).is_file(), \
            "the references are put where the server can read them"
        # Breeze: a clear lean decides; inside the margin the F0 range does (stubbed True here).
        breeze_tts.similarity = similar(0.25, 0.40)
        anna = _character("Anna", sex="male")
        meta = voice_generation.generate_neutral_voice(anna, [anna], book_name=BOOK)
        assert meta["acoustic_check"] == "implausible" and meta["sex_lean"] == -0.15
        breeze_tts.similarity = similar(0.31, 0.30)
        meta = voice_generation.generate_neutral_voice(anna, [anna], book_name=BOOK)
        assert meta["acoustic_check"] == "passed", "an unclear lean falls back to the F0 range"


def test_a_voice_from_an_older_design_is_redone_and_holds_narration_back():
    """User, 2026-10-09: existing Breeze voices are forced to redesign, and a
    book is never voiced by two generations of designs."""
    anna, bo = _character("Anna"), _character("Bo")
    extra = _character("Extra", voice_mode="archetype", archetype="generic_elderly_male_1")
    with _breeze_project([anna, bo, extra]) as (project, path, calls):
        for c in (anna, bo):
            voice_generation.generate_neutral_voice(c, [anna, bo], book_name=BOOK)
        voice_generation.generate_neutral_voice(generic_cast.get_archetype("generic_elderly_male_1"),
                                                generic_cast.all_archetype_profiles(), book_name=BOOK,
                                                category=voice_paths.GENERIC_VOICES)
        assert voice_generation.outdated_cast_voices(BOOK, [anna, bo, extra]) == []
        meta = voice_paths.metadata_path(BOOK, voice_paths.MAIN_CHARACTERS, "Bo", "neutral")
        old = json.loads(meta.read_text())
        del old["design_version"]                                  # made before versions existed
        meta.write_text(json.dumps(old))
        assert voice_generation.neutral_voice_status(BOOK, voice_paths.MAIN_CHARACTERS, bo)["outdated"]
        assert voice_generation.outdated_cast_voices(BOOK, [anna, bo, extra]) == ["Bo"]
        before = len(calls)
        result = voice_generation.generate_all_neutral_voices(path, book_name=BOOK)
        assert result["generated"] == ["Bo"] and "Anna" in result["already"], result
        assert len(calls) == before + 1
        assert voice_generation.outdated_cast_voices(BOOK, [anna, bo, extra]) == []


def test_archetypes_design_from_their_own_text_with_breeze_seed_overrides():
    with _breeze_project() as (project, path, calls):
        profile = generic_cast.get_archetype("generic_elderly_female_2")
        assert profile["breeze"]["design"] == generic_cast.BREEZE_DESIGNS["generic_elderly_female_2"]
        qwen_seed = profile["voice_seed"]
        new = generic_cast.randomize_seed("generic_elderly_female_2")
        again = generic_cast.get_archetype("generic_elderly_female_2")
        assert again["breeze"]["seed"] == new and again["voice_seed"] == qwen_seed
        assert (project / "breeze" / "voices" / ".archetype_seed_overrides.json").is_file()
        assert not generic_cast._OVERRIDES_PATH.exists(), "the Qwen override file is untouched"

        result = generic_cast.generate_all_neutral_voices(BOOK)
        assert len(result["generated"]) == len(generic_cast.ARCHETYPES) and not result["failed"], result
        assert {c["server"] for c in calls} == set(SERVERS)
        folder = project / "breeze" / "voices" / BOOK / "generic_voices" / "generic_kid_1"
        assert (folder / "neutral.wav").is_file() and (folder / "neutral.reference.txt").is_file()


def test_similarity_asks_the_breeze_server_not_seed_vc():
    cast = [_character("Anna"), _character("Bea")]
    with _breeze_project(cast) as (project, path, calls):
        voice_generation.generate_all_neutral_voices(path, book_name=BOOK)
        saved = (breeze_tts.similarity, seed_vc.pairwise_similarity)
        asked = []

        def similarity(names, base_url=None):
            asked.append(names)
            return [{"a": names[0], "b": names[1], "score": 0.81}]
        breeze_tts.similarity = similarity
        seed_vc.pairwise_similarity = lambda *a, **k: (_ for _ in ()).throw(AssertionError("seed-vc asked"))
        try:
            result = voice_generation.check_cast_similarity(BOOK, cast)
        finally:
            breeze_tts.similarity, seed_vc.pairwise_similarity = saved
        assert asked and result["flagged"] == [{"a": "Anna", "b": "Bea", "score": 0.81}], result


def test_a_breeze_pack_imports_as_the_anchor_and_its_transcript_alone():
    with _breeze_project() as (project, path, calls):
        src = Path(tempfile.mkdtemp())
        folder = src / "Other" / "main_characters" / "Anna"
        folder.mkdir(parents=True)
        (folder / "neutral.wav").write_bytes(b"RIFF")
        (folder / "neutral.reference.txt").write_text("the words")
        (folder / "neutral.meta.json").write_text(json.dumps({"seed": 4242, "backend": "breeze"}))
        result = voice_packs.import_pack(src, "Other", "main_characters", "Anna", BOOK, "main_characters", "Anna")
        assert result["imported"] == ["neutral"] and result["registered"] == [], result
        dst = project / "breeze" / "voices" / BOOK / "main_characters" / "Anna"
        assert (dst / "neutral.reference.txt").read_text() == "the words"
        assert "4242" in projects.used_seeds(project, "breeze")

        (folder / "neutral.reference.txt").unlink()
        (folder / "neutral.meta.json").unlink()
        try:
            voice_packs.import_pack(src, "Other", "main_characters", "Anna", BOOK, "main_characters", "Anna")
        except FileNotFoundError as e:
            assert "transcript" in str(e)
        else:
            raise AssertionError("imported a Breeze voice it cannot clone")
        assert (dst / "neutral.reference.txt").is_file(), "the refusal came before the working voice was touched"


def test_only_the_active_backends_servers_run():
    # This fixture tests the saved endpoint list, rather than an environment
    # override. All model calls in this script are synthetic.
    with patch.dict(os.environ):
        os.environ.pop("AUDIOBOOK_BREEZE_URL", None)
        project = projects.create(Path(tempfile.mkdtemp()), "P")
        qwen_services = {c["service"] for k in ("tts", "seed_vc") for c in audio_setup.CARDS[k]}
        breeze_services = {c["service"] for c in audio_setup.CARDS["breeze"]}
        run, stop = audio_setup.write(project)
        assert set(run) == qwen_services and set(stop) == breeze_services, (run, stop)
        audio_backend.set_active(project, "breeze")
        run, stop = audio_setup.write(project)
        assert set(run) == breeze_services and set(stop) == qwen_services, (run, stop)
        projects.save(project, {"audio": {"breeze": {"cards": {"breeze-tts": {"enabled": False},
                                                                "breeze-tts-amd": {"enabled": True}}}}})
        run, stop = audio_setup.write(project)
        assert run == ["breeze-tts-amd"] and "breeze-tts" in stop
        assert breeze_tts.servers() == ["http://127.0.0.1:7861"], "endpoints.json lists the cards that are on"


def test_a_breeze_project_refuses_pack_stages_and_runs_design():
    with _breeze_project():
        for kind in ("voice_gen", "voice_gen_batch", "archetype_single", "archetype_pool_batch", "voice_import",
                     "narration", "narration_batch", "reassemble"):
            audio_backend.require_job(kind)
        for kind in ("emotion_pack_batch", "pool_clip_batch"):
            try:
                audio_backend.require_job(kind)
            except audio_backend.BackendError as e:
                assert "no emotion packs" in str(e)
            else:
                raise AssertionError(kind)


def test_the_pitch_gate_judges_the_wrong_sex_not_a_high_or_low_voice():
    """Zenith's first Breeze cast: five correct voices failed three times each
    (teen girls at 359-371 Hz, a teen boy at 282, a commanding man at 191)."""
    r = voice_acoustics.plausible_range
    inside = lambda hz, *who: r(*who)[0] <= hz <= r(*who)[1]
    assert inside(371, "female", "teenager") and inside(369, "female", "young_adult")
    assert inside(282, "male", "teenager") and inside(191, "male", "middle_aged")
    assert not inside(116, "female", "middle_aged"), "the stuck-seed case the gate exists for"
    assert not inside(250, "male", "young_adult") and not inside(140, "female", "senior")
    assert r("female", "child") is None and r("unknown", "senior") is None


def test_two_parallel_seed_claims_both_survive():
    """Both cards claim seeds at once; a read outside the manifest lock lost one."""
    project = projects.create(Path(tempfile.mkdtemp()), "P")
    threads = [threading.Thread(target=projects.mark_seed_used, args=(project, 5000 + i, f"c{i}", "breeze"))
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(projects.used_seeds(project, "breeze")) == 20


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

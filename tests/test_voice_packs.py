"""Voice packs as portable objects -- discovery, description, adoption.

    .venv/bin/python tests/test_voice_packs.py

The motivating case is concrete: a character was renamed between generations
("Jack Sanguis" -> "Jax Sanguis") and its finished 16-clip pack was stranded on
disk under the old folder name, unreachable because voice_paths derives the TTS
registry name from the character's name.

tts.register_voice is stubbed throughout. What is under test is which clips get
copied and what names they are registered under -- not whether the TTS server
accepts them.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
# Hermetic: never the user's loaded project. Its settings -- the audio
# backend above all -- would otherwise decide which tree this file reads
# and writes: with Zenith switched to Breeze it wrote 90 test clips into
# the real ai-tts/breeze-voices (2026-10-02).
import os as _os, tempfile as _tempfile  # noqa: E401,E402
_os.environ["AUDIOBOOK_PROJECT"] = str(Path(_tempfile.mkdtemp()) / "no-project")
# And never the real Qwen trees: with no project loaded, seed_registry falls
# back to <ai-tts/voices>/.seed_registry.json -- which is the loaded project's
# voices folder through the link. Every run of this file wrote seed marks
# there until the link went dangling and the write crashed (2026-10-02).
_scratch = Path(_tempfile.mkdtemp())
_os.environ["AUDIOBOOK_TTS_VOICES"] = str(_scratch / "voices")
_os.environ["AUDIOBOOK_TTS_OUTPUT"] = str(_scratch / "output")

import emotion_conversion  # noqa: E402
import seed_registry  # noqa: E402
import tts  # noqa: E402
import voice_packs  # noqa: E402
import voice_paths  # noqa: E402

BOOK = "Test Book"
CAST = [{"name": "Jax Sanguis", "aliases": ["Jax"], "voice_seed": None},
        {"name": "Oracle", "aliases": [], "voice_seed": 1014}]


class Recorder:
    """Stands in for the TTS server. Records what it was asked to register and
    writes the .reference.txt the real one writes into the shared voices mount
    -- that side effect is load-bearing (see _already_registered)."""

    def __init__(self):
        self.calls = []

    def register_voice(self, name, audio_path, reference_text, base_url=None):
        self.calls.append({"name": name, "path": Path(audio_path), "text": reference_text})
        Path(audio_path).with_suffix(".reference.txt").write_text(reference_text, encoding="utf-8")
        return {"name": name}


def sandbox(with_manifest=False, pack_name="Jack Sanguis", clips=None):
    """A voices root holding one complete pack under `pack_name`."""
    root = Path(tempfile.mkdtemp())
    voice_paths.VOICES_ROOT = root
    folder = root / BOOK / voice_paths.MAIN_CHARACTERS / pack_name
    folder.mkdir(parents=True)
    for emotion in (clips if clips is not None else emotion_conversion.EMOTIONS):
        (folder / f"{emotion}.wav").write_bytes(b"RIFF" + emotion.encode())
        if emotion != "neutral":
            (folder / f"{emotion}.meta.json").write_text(json.dumps({"steps": 15}), encoding="utf-8")
    (folder / "neutral.meta.json").write_text(json.dumps({
        "text": "Wait -- is that truly what you saw?",
        "instruct": "A bass, husky and deep young adult male voice, age 27 years old.",
        "seed": 1009,
        "instruct_inputs": {"sex": "male", "age_bucket": "young_adult", "age_number": 27},
        "generated_at": "2026-08-10T23:25:33",
    }), encoding="utf-8")
    (folder / "neutral.reference.txt").write_text("Wait -- is that truly what you saw?", encoding="utf-8")
    if with_manifest:
        voice_packs.write_manifest(BOOK, voice_paths.MAIN_CHARACTERS, pack_name)
    return root, folder


def stub_tts():
    recorder = Recorder()
    original = (tts.register_voice, tts.list_voices, tts.is_available)
    tts.register_voice = recorder.register_voice
    tts.list_voices = lambda *a, **k: []
    tts.is_available = lambda *a, **k: False
    return recorder, original


def restore_tts(original):
    tts.register_voice, tts.list_voices, tts.is_available = original


# -- description ------------------------------------------------------------

def test_a_pack_with_no_manifest_is_still_described():
    """Every pack that existed when this module was written predates
    pack.json, the stranded one included. A reader that only understood the
    manifest would report the whole existing library as undescribed."""
    root, folder = sandbox()
    manifest = voice_packs.read_manifest(folder, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis")
    assert manifest["voice_seed"] == 1009, manifest
    assert manifest["instruct_inputs"]["age_bucket"] == "young_adult", manifest
    assert manifest["character"] == "Jack Sanguis"


def test_the_manifest_carries_the_description_a_matcher_will_score_on():
    root, folder = sandbox(with_manifest=True)
    written = json.loads((folder / "pack.json").read_text(encoding="utf-8"))
    assert written["instruct_inputs"]["sex"] == "male", written
    assert written["voice_seed"] == 1009, written


def test_a_partial_pack_is_offered_and_labelled_not_hidden():
    """"9/16" is information a human can act on; hiding it silently drops a
    pack that was interrupted mid-generation."""
    root, _ = sandbox(clips=emotion_conversion.EMOTIONS[:9])
    pack = voice_packs.packs_in(root, BOOK, voice_paths.MAIN_CHARACTERS)[0]
    assert pack["clips"] == 9 and pack["total"] == 16, pack
    assert pack["complete"] is False


# -- discovery --------------------------------------------------------------

def test_the_stranded_pack_from_a_rename_is_listed_as_unused():
    root, _ = sandbox()
    unused = voice_packs.unused_in(BOOK, CAST, root=root)
    assert [p["name"] for p in unused] == ["Jack Sanguis"], unused
    assert unused[0]["seed"] == 1009


def test_a_pack_a_cast_member_owns_is_not_offered():
    root, _ = sandbox(pack_name="Oracle")
    assert voice_packs.unused_in(BOOK, CAST, root=root) == []


def test_matching_is_exact_not_fuzzy():
    """The whole point is to surface the pack left behind by a rename, and
    "Jack Sanguis" is one edit from "Jax Sanguis". A fuzzy comparison would
    call them the same character and hide the only pack anyone wants."""
    root, _ = sandbox()
    assert [p["name"] for p in voice_packs.unused_in(BOOK, CAST, root=root)] == ["Jack Sanguis"]


def test_case_and_punctuation_still_count_as_owned():
    root, _ = sandbox(pack_name="oracle")
    assert voice_packs.unused_in(BOOK, CAST, root=root) == []


# -- import -----------------------------------------------------------------

def test_importing_a_pack_onto_itself_preserves_its_audio():
    root, folder = sandbox()
    neutral = folder / "neutral.wav"
    original_bytes = neutral.read_bytes()
    recorder, original_tts = stub_tts()
    try:
        try:
            voice_packs.import_pack(
                root, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
                BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
            )
        except ValueError as e:
            assert str(e) == "That is the same voice -- nothing to import."
        else:
            raise AssertionError("importing a voice pack onto itself was accepted")
        assert neutral.is_file(), "self-import deleted the neutral clip"
        assert neutral.read_bytes() == original_bytes, "self-import changed the neutral clip"
        assert not recorder.calls, "self-import registered voices before refusing"
    finally:
        restore_tts(original_tts)


def test_import_registers_every_clip_under_the_DESTINATION_name():
    """A registry name embeds <book>/<category>/<character>, so a copied clip
    is inert until the server is told about it under the name narration will
    ask for."""
    root, _ = sandbox()
    recorder, original = stub_tts()
    try:
        result = voice_packs.import_pack(root, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
                                         BOOK, voice_paths.MAIN_CHARACTERS, "Jax Sanguis",
                                         character=CAST[0])
    finally:
        restore_tts(original)
    assert len(result["imported"]) == 16, result["imported"]
    assert len(recorder.calls) == 16, len(recorder.calls)
    assert all("Jax Sanguis" in c["name"] for c in recorder.calls), recorder.calls[:2]
    assert not any("Jack Sanguis" in c["name"] for c in recorder.calls)
    dst = root / BOOK / voice_paths.MAIN_CHARACTERS / "Jax Sanguis"
    assert len(list(dst.glob("*.wav"))) == 16


def test_emotion_transcripts_come_from_the_shared_reference_texts():
    """Cloning conditions on the transcript. The 15 emotion texts are fixed and
    book-independent; only the anchor's is per-character."""
    root, _ = sandbox()
    recorder, original = stub_tts()
    try:
        voice_packs.import_pack(root, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
                                BOOK, voice_paths.MAIN_CHARACTERS, "Jax Sanguis")
    finally:
        restore_tts(original)
    expected = json.loads(emotion_conversion.REFERENCE_TEXTS_PATH.read_text(encoding="utf-8"))
    by_emotion = {Path(c["name"]).name: c["text"] for c in recorder.calls}
    assert by_emotion["furious"] == expected["furious"], by_emotion["furious"]
    assert by_emotion["neutral"] == "Wait -- is that truly what you saw?"


def test_reference_texts_are_not_copied_but_registered_into_existence():
    """emotion_conversion._already_registered decides a pack is registered by
    the presence of these sidecars. Copying them would make every downstream
    check report a complete pack while the server had no such voice -- every
    line failing to narrate, with nothing reporting why."""
    root, _ = sandbox()
    recorder, original = stub_tts()
    try:
        voice_packs.import_pack(root, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
                                BOOK, voice_paths.MAIN_CHARACTERS, "Jax Sanguis")
    finally:
        restore_tts(original)
    dst = root / BOOK / voice_paths.MAIN_CHARACTERS / "Jax Sanguis"
    # Present because registration wrote them, and every one accounted for by a
    # recorded call -- not because they were copied across.
    assert len(list(dst.glob("*.reference.txt"))) == 16
    assert len(recorder.calls) == 16


def test_a_failed_registration_leaves_the_pack_visibly_unregistered():
    """The half-finished state has to read as incomplete, so the existing
    repair tier in generate_emotion_pack can finish it."""
    root, _ = sandbox()
    original = (tts.register_voice, tts.list_voices, tts.is_available)
    calls = []

    def flaky(name, audio_path, reference_text, base_url=None):
        calls.append(name)
        if len(calls) > 3:
            raise RuntimeError("TTS server went away")
        Path(audio_path).with_suffix(".reference.txt").write_text(reference_text, encoding="utf-8")

    tts.register_voice, tts.list_voices, tts.is_available = flaky, (lambda *a, **k: []), (lambda *a, **k: False)
    try:
        try:
            voice_packs.import_pack(root, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
                                    BOOK, voice_paths.MAIN_CHARACTERS, "Jax Sanguis")
        except RuntimeError:
            pass
        assert not emotion_conversion._already_registered(
            BOOK, voice_paths.MAIN_CHARACTERS, "Jax Sanguis", emotion_conversion.POOL_EMOTIONS)
    finally:
        tts.register_voice, tts.list_voices, tts.is_available = original


def test_importing_over_an_existing_pack_leaves_nothing_of_the_old_one():
    """One stale clip is one line in the wrong voice -- the kind of error that
    only shows up in the finished audio."""
    root, _ = sandbox()
    stale = root / BOOK / voice_paths.MAIN_CHARACTERS / "Jax Sanguis"
    stale.mkdir(parents=True)
    (stale / "furious.wav").write_bytes(b"STALE")
    (stale / "ghost.wav").write_bytes(b"STALE")
    recorder, original = stub_tts()
    try:
        voice_packs.import_pack(root, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
                                BOOK, voice_paths.MAIN_CHARACTERS, "Jax Sanguis")
    finally:
        restore_tts(original)
    assert (stale / "furious.wav").read_bytes() != b"STALE"
    assert not (stale / "ghost.wav").is_file(), "a clip outside the emotion set survived"


def test_the_seed_travels_with_the_voice():
    """Without it a later Regenerate draws a different identity and the
    character silently changes voice mid-book.

    The claim now lands in the loaded project's manifest rather than the old
    machine-wide registry -- seeds are only unique within one cast, and two
    projects may reuse one. $AUDIOBOOK_PROJECT is what makes a project
    "loaded" here, so this never touches the real install's config.
    """
    import os
    import projects
    root, _ = sandbox()
    project = projects.create(root / "projects", "Sandbox")
    previous = os.environ.get("AUDIOBOOK_PROJECT")
    os.environ["AUDIOBOOK_PROJECT"] = str(project)
    recorder, original = stub_tts()
    try:
        result = voice_packs.import_pack(root, BOOK, voice_paths.MAIN_CHARACTERS, "Jack Sanguis",
                                         BOOK, voice_paths.MAIN_CHARACTERS, "Jax Sanguis",
                                         character=CAST[0])
        owners = projects.used_seeds(project).get("1009") or []
    finally:
        restore_tts(original)
        if previous is None:
            os.environ.pop("AUDIOBOOK_PROJECT", None)
        else:
            os.environ["AUDIOBOOK_PROJECT"] = previous
    assert result["seed"] == 1009, result
    manifest = json.loads((root / BOOK / voice_paths.MAIN_CHARACTERS / "Jax Sanguis" / "pack.json")
                          .read_text(encoding="utf-8"))
    assert manifest["voice_seed"] == 1009, manifest
    assert manifest["source"] == "imported"
    assert manifest["imported_from"]["name"] == "Jack Sanguis"
    assert any("Jax Sanguis" in o for o in owners), owners


def test_importing_a_pool_from_the_wrong_level_refuses_instead_of_reporting_success():
    """The failure this exists for: a picker handed back <project> instead of
    <project>/voices, import_pool found neither category, and returned
    {"imported": [], "failed": []} -- which the UI showed as a finished
    import. Nothing was wrong except that nothing had happened."""
    root, _ = sandbox()
    try:
        voice_packs.import_pool(root.parent, BOOK, "Destination")
    except FileNotFoundError as e:
        assert "voices root" in str(e), e
        return
    raise AssertionError("an empty source should refuse, not report success")


def test_a_pool_import_can_take_one_category_on_its_own():
    """The generic emotion pool is two identities x 15 emotions and is the
    most reusable thing in the pipeline; a book that wants only those should
    not also inherit archetype voices it may tier differently."""
    root, _ = sandbox()
    for category, name in ((voice_paths.EMOTION_REFERENCES, "Generic Male"),
                           (voice_paths.GENERIC_VOICES, "generic_young_male_1")):
        folder = root / BOOK / category / name
        folder.mkdir(parents=True, exist_ok=True)
        # Per category, not a fixed list: an emotion-reference pack has no
        # neutral at all -- it is the 15 performances everything else
        # converts FROM -- so a neutral-only fixture is an empty pack.
        for slug in voice_packs.expected_clips(category):
            (folder / f"{slug}.wav").write_bytes(b"RIFF")
            (folder / f"{slug}.meta.json").write_text('{"voice_seed": 42}', encoding="utf-8")

    recorder, original = stub_tts()
    try:
        result = voice_packs.import_pool(root, BOOK, "Destination",
                                         categories=[voice_paths.EMOTION_REFERENCES])
    finally:
        restore_tts(original)
    taken = {r["category"] for r in result["imported"]}
    assert taken == {voice_paths.EMOTION_REFERENCES}, result
    assert not (root / "Destination" / voice_paths.GENERIC_VOICES).exists(), \
        "the archetypes came along uninvited"


def test_a_pool_import_reports_progress_per_clip_not_per_pack():
    """Registration is one HTTP round trip per clip and a 13-archetype pool is
    ~208 of them, so a bar that steps once per pack sits still for a minute at
    a time. Reported live as the import looking like it had hung."""
    root, _ = sandbox()
    for name in ("Generic Male", "Generic Female"):
        folder = root / BOOK / voice_paths.EMOTION_REFERENCES / name
        folder.mkdir(parents=True, exist_ok=True)
        for slug in voice_packs.expected_clips(voice_paths.EMOTION_REFERENCES):
            (folder / f"{slug}.wav").write_bytes(b"RIFF")

    events = []
    recorder, original = stub_tts()
    try:
        voice_packs.import_pool(root, BOOK, "Destination",
                                categories=[voice_paths.EMOTION_REFERENCES],
                                progress_callback=events.append)
    finally:
        restore_tts(original)

    steps = [e["current"] for e in events if "total" in e]
    total = next(e["total"] for e in events if "total" in e)
    assert total == 30, total                      # 2 identities x 15 emotions
    assert steps[0] == 0 and steps[-1] == 30, steps
    # Every clip moves it, so no single step is a long stall.
    assert len(set(steps)) == 31, sorted(set(steps))
    # ...and the panel is told which packs landed, so it can fill in as it goes.
    assert [e["imported_pack"]["name"] for e in events if "imported_pack" in e] == \
        ["Generic Female", "Generic Male"]


def test_the_clip_total_counts_what_is_there_not_what_is_expected():
    """An incomplete source pack would otherwise overstate the total and leave
    the bar stranded short of the end."""
    root, _ = sandbox()
    folder = root / BOOK / voice_paths.EMOTION_REFERENCES / "Generic Male"
    folder.mkdir(parents=True, exist_ok=True)
    for slug in voice_packs.expected_clips(voice_paths.EMOTION_REFERENCES)[:4]:
        (folder / f"{slug}.wav").write_bytes(b"RIFF")

    events = []
    recorder, original = stub_tts()
    try:
        voice_packs.import_pool(root, BOOK, "Destination",
                                categories=[voice_paths.EMOTION_REFERENCES],
                                progress_callback=events.append)
    finally:
        restore_tts(original)
    bar = [e for e in events if "total" in e]
    assert bar[0]["total"] == 4, bar[0]
    assert bar[-1]["current"] == 4, bar[-1]


def test_emotion_reference_packs_have_no_neutral():
    """They are the conversion SOURCES -- nothing converts onto neutral, so a
    15-clip pack there is complete, not missing one."""
    assert len(voice_packs.expected_clips(voice_paths.EMOTION_REFERENCES)) == 15
    assert len(voice_packs.expected_clips(voice_paths.MAIN_CHARACTERS)) == 16


# -- seed recovery ----------------------------------------------------------

def test_the_seed_is_recoverable_from_the_pack_alone():
    """A vault reset rebuilds characters.json while the voices, which live
    OUTSIDE the vault, survive -- so the entry loses a seed the pack still
    records. Measured on the test book: 7 of 9 main-cast characters."""
    root, _ = sandbox(pack_name="Oracle")
    assert voice_packs.recorded_seed(BOOK, voice_paths.MAIN_CHARACTERS, "Oracle") == 1009


def test_no_pack_means_no_recovered_seed():
    """Recovery, not invention. Nothing on disk must produce nothing, so the
    caller asks the user rather than assigning a value out of thin air."""
    root, _ = sandbox()
    assert voice_packs.recorded_seed(BOOK, voice_paths.MAIN_CHARACTERS, "Nobody") is None


def test_regenerate_reproduces_the_identity_rather_than_drawing_a_new_one():
    """resolve_seed's fallback used to be "next unused value", so a character
    whose entry had lost its seed would be regenerated as a DIFFERENT voice
    while its finished pack sat on disk."""
    import voice_generation
    root, _ = sandbox(pack_name="Oracle")
    character = {"name": "Oracle", "aliases": []}          # entry has no voice_seed
    fresh = voice_generation.resolve_seed(character, [character])
    recovered = voice_generation.resolve_seed(character, [character], BOOK, voice_paths.MAIN_CHARACTERS)
    assert recovered == 1009, recovered
    assert fresh != 1009, "the old behaviour would have drawn a different identity"


def test_narration_recovers_the_seed_and_stops_blocking():
    import narration
    root, _ = sandbox(pack_name="Oracle")
    characters = [{"name": "Narrator", "aliases": [], "chapters_present": ["Book 1 1"]},
                  {"name": "Oracle", "aliases": [], "chapters_present": ["Book 1 1"]}]
    lines = [{"speaker": "ORACLE", "text": "We are out of time.", "emotion": "tense"}]
    registered = {voice_paths.registry_name(BOOK, voice_paths.MAIN_CHARACTERS, "Oracle", e)
                  for e in emotion_conversion.EMOTIONS}
    out = narration.resolve_chapter_units(BOOK, "Book 1 1", lines, characters, registered,
                                          presence={"Oracle": {"Book 1 1"}})
    assert out["blocked"] == {}, out["blocked"]
    assert out["units"] and out["units"][0]["seed"] == 1009, out["units"]


def test_narration_asks_for_a_seed_when_nothing_can_be_recovered():
    """The one case that should still stop the user -- and the message has to
    say what to do, not point at a step they already ran."""
    import narration
    root, _ = sandbox(pack_name="Oracle")
    characters = [{"name": "Ghost", "aliases": [], "chapters_present": ["Book 1 1"]}]
    lines = [{"speaker": "GHOST", "text": "Boo.", "emotion": "neutral"}]
    out = narration.resolve_chapter_units(BOOK, "Book 1 1", lines, characters, set(),
                                          presence={"Ghost": {"Book 1 1"}})
    assert "Ghost" in out["blocked"], out
    assert "set a seed by hand" in out["blocked"]["Ghost"], out["blocked"]


# -- the browse gate --------------------------------------------------------

def test_this_machines_own_voices_root_needs_no_allowlist_entry():
    """The first real import failed on exactly this. The picker sends each
    pack's own root, which for a local pack IS voice_paths.VOICES_ROOT -- and
    putting that through the browse allowlist refused the common case, since
    nothing tells anyone to list the TTS voices directory in
    AUDIOBOOK_ALLOWED_ROOTS. It is configuration, not a user-supplied path."""
    sys.path.insert(0, str(ROOT / "web"))
    import os
    os.environ["AUDIOBOOK_ALLOWED_ROOTS"] = str(ROOT)  # deliberately excludes VOICES_ROOT
    for mod in ("server",):
        sys.modules.pop(mod, None)
    import access
    import server
    saved = access.LINK_TOKEN
    try:
        assert server._resolve_pack_root(str(voice_paths.VOICES_ROOT)) == voice_paths.VOICES_ROOT.resolve()
        inside = voice_paths.VOICES_ROOT / "Some Book"
        assert server._resolve_pack_root(str(inside)) == inside.resolve()
        # The refusal is a property of an EXPOSED instance. On a local run the
        # allowlist does not apply at all (access.path_restricted), because
        # there it only blocked the operator from opening their own disk.
        access.LINK_TOKEN = "secret"
        try:
            server._resolve_pack_root("/etc")
            raise AssertionError("a path outside both the voices root and the allowlist was accepted")
        except AssertionError:
            raise
        except Exception:
            pass
    finally:
        access.LINK_TOKEN = saved
        os.environ.pop("AUDIOBOOK_ALLOWED_ROOTS", None)


def test_browsing_outside_the_allowlist_is_refused_when_exposed():
    """The app has no authentication of its own, so the browse path reuses the
    allowlist that guards PATCH /api/config rather than inventing a weaker one.

    Conditional on exposure now: a link-holder must not be able to walk the
    disk, but a local operator browsing their own machine is not a threat --
    and gating them achieved nothing except hiding projects kept outside the
    projects root. See tests/test_path_allowlist.py for the full contract."""
    sys.path.insert(0, str(ROOT / "web"))
    import access
    import os
    os.environ["AUDIOBOOK_ALLOWED_ROOTS"] = str(ROOT)
    saved = access.LINK_TOKEN
    access.LINK_TOKEN = "secret"
    try:
        access.check_path("/etc", "pack folder")
        raise AssertionError("a path outside the allowlist was accepted")
    except ValueError:
        pass
    finally:
        access.LINK_TOKEN = saved
        os.environ.pop("AUDIOBOOK_ALLOWED_ROOTS", None)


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

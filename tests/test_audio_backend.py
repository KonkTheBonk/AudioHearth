"""Two audio backends in one project: the switch, the per-backend trees, and
the move of an existing project's audio into the Qwen tree.

    .venv/bin/python tests/test_audio_backend.py

Covers lib/audio_backend.py and the backend parts of lib/projects.py,
lib/tts_mounts.py, lib/narration.py, lib/voice_paths.py and
lib/series_migration.py. Temp directories only: the active project is set
through AUDIOBOOK_PROJECT per test, so the user's own project and web/config.json
are never touched, and no container is started or stopped.

The test worth reading first is the move: an existing project's audio is
RENAMED into `qwen/`, never copied, and a clip's registry name -- its path
relative to the voices mount -- must come out identical, because that name
is part of every narration chunk hash. A move that changed it would re-render
the whole book.
"""
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))

import audio_backend    # noqa: E402
import narration        # noqa: E402
import projects         # noqa: E402
import series_migration  # noqa: E402
import tts_mounts       # noqa: E402
import voice_paths      # noqa: E402

BOOK = "A Book"


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


# No project loaded outside _active(): audio paths follow the loaded project, so
# an unpinned test would resolve into the user's own (web/config.json).
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()   # never an inherited one: it reached a real worker (2026-10-09)
os.environ["AUDIOBOOK_PROJECT"] = str(_tmp() / "no-project")


@contextmanager
def _active(project: Path):
    """Make `project` the loaded project for the duration, via the env override
    projects.active_project() reads first."""
    saved = os.environ.get("AUDIOBOOK_PROJECT")
    os.environ["AUDIOBOOK_PROJECT"] = str(project)
    try:
        yield project
    finally:
        if saved is None:
            os.environ.pop("AUDIOBOOK_PROJECT", None)
        else:
            os.environ["AUDIOBOOK_PROJECT"] = saved


def _old_layout_project() -> Path:
    """A project as every one looked before the backend split."""
    root = _tmp()
    project = root / "Proj"
    project.mkdir()
    (project / f"Proj{projects.MANIFEST_SUFFIX}").write_text(json.dumps({"source": {"title": BOOK}}))
    book = project / BOOK
    book.mkdir()
    (book / f"{BOOK}.txt").write_text("text")
    (book / "script").mkdir()
    (book / "script" / "Chapter 1.json").write_text("[]")
    clip = project / "voices" / BOOK / "main_characters" / "Jax"
    clip.mkdir(parents=True)
    (clip / "neutral.wav").write_bytes(b"RIFF-jax")
    (clip / "neutral.reference.txt").write_text("hello")
    chunks = project / "audio" / "narration" / BOOK / "1" / "raw"
    chunks.mkdir(parents=True)
    (chunks / "0000.wav").write_bytes(b"RIFF-chunk")
    (book / "narration").mkdir()
    (book / "narration" / "Chapter 1.manifest.json").write_text('{"chunks": []}')
    (book / "narration" / "Chapter 1.wav").write_bytes(b"RIFF-chapter")
    (book / "export").mkdir()
    (book / "export" / "A Book.m4b").write_bytes(b"m4b")
    return project


# -- the switch --------------------------------------------------------------

def test_a_project_renders_with_qwen_until_switched():
    project = projects.create(_tmp(), "P")
    assert audio_backend.active(project) == "qwen"
    audio_backend.set_active(project, "breeze")
    assert audio_backend.active(project) == "breeze"
    try:
        audio_backend.set_active(project, "piper")
    except audio_backend.BackendError as e:
        assert "piper" in str(e)
    else:
        raise AssertionError("an unknown backend was accepted")
    assert audio_backend.active(project) == "breeze", "a refused switch must change nothing"


def test_resetting_the_audio_setup_does_not_switch_backends():
    """The TTS Setup popup saves its `audio` key whole and Reset saves {} --
    the backend lives beside it, not in it, or Reset would switch it."""
    project = projects.create(_tmp(), "P")
    audio_backend.set_active(project, "breeze")
    projects.save(project, {"audio": {}})
    assert audio_backend.active(project) == "breeze"


def test_no_project_means_qwen():
    """The old vault layout predates Breeze: nothing loaded is Qwen, and its
    narration stays beside the notes as it always did."""
    saved = projects.active_project
    projects.active_project = lambda: None
    try:
        assert audio_backend.active() == "qwen"
    finally:
        projects.active_project = saved
    legacy = _tmp()
    assert audio_backend.narration_dir(legacy, BOOK, "qwen") == legacy / BOOK / "narration"
    assert audio_backend.export_dir(legacy, BOOK, "qwen") == legacy / BOOK / "export"
    try:
        audio_backend.narration_dir(legacy, BOOK, "breeze")
    except audio_backend.BackendError:
        pass
    else:
        raise AssertionError("Breeze on the old vault layout should refuse")


# -- the layout --------------------------------------------------------------

def test_a_new_project_has_both_trees():
    project = projects.create(_tmp(), "P")
    for backend in projects.BACKENDS:
        assert projects.voices_dir(project, backend).is_dir(), backend
        assert projects.audio_dir(project, backend).is_dir(), backend
    assert not projects.legacy_audio_layout(project)


def test_an_existing_project_moves_into_the_qwen_tree_by_rename():
    project = _old_layout_project()
    clip = project / "voices" / BOOK / "main_characters" / "Jax" / "neutral.wav"
    registry_name = clip.relative_to(project / "voices").with_suffix("").as_posix()
    inode = clip.stat().st_ino
    assert len(projects.legacy_audio_layout(project)) == 4

    projects.move_to_backend_layout(project)

    qwen = projects.backend_dir(project, "qwen")
    moved = projects.voices_dir(project, "qwen") / BOOK / "main_characters" / "Jax" / "neutral.wav"
    assert moved.is_file() and moved.stat().st_ino == inode, "renamed, never copied"
    assert moved.relative_to(projects.voices_dir(project, "qwen")).with_suffix("").as_posix() == registry_name, \
        "the registry name is part of every chunk hash -- it must not change"
    assert (moved.parent / "neutral.reference.txt").is_file(), "the sidecar travels with the clip"
    assert (projects.audio_dir(project, "qwen") / "narration" / BOOK / "1" / "raw" / "0000.wav").is_file()
    assert (qwen / BOOK / "narration" / "Chapter 1.manifest.json").is_file()
    assert (qwen / BOOK / "narration" / "Chapter 1.wav").is_file()
    assert (qwen / BOOK / "export" / "A Book.m4b").is_file()
    # The shared text stays where it was; the old folders are gone.
    assert (project / BOOK / "script" / "Chapter 1.json").is_file()
    for old in (project / "voices", project / "audio", project / BOOK / "narration", project / BOOK / "export"):
        assert not old.exists(), old
    assert projects.voices_dir(project, "breeze").is_dir()
    assert not projects.legacy_audio_layout(project)
    assert projects.move_to_backend_layout(project)["moved"] == [], "a second run moves nothing"


def test_the_move_refuses_to_merge_into_a_tree_that_holds_files():
    project = _old_layout_project()
    stray = projects.voices_dir(project, "qwen") / "something.wav"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"RIFF")
    try:
        projects.move_to_backend_layout(project)
    except FileExistsError as e:
        assert "qwen" in str(e)
    else:
        raise AssertionError("two copies of a tree were merged")
    assert (project / "voices" / BOOK).is_dir(), "a refused move must leave the old tree alone"


def test_loading_an_old_project_moves_it_with_the_containers_down():
    """The project being loaded may be the one whose folders a container has
    mounted. Renaming a live bind-mount source once wedged podman, so the stop
    has to come first."""
    project = _old_layout_project()
    tts_root = _tmp()
    calls = []
    saved = (tts_mounts.TTS_ROOT, tts_mounts.stop_containers, tts_mounts.recreate_containers,
             tts_mounts.project_containers)
    tts_mounts.TTS_ROOT = tts_root

    def stop_containers(timeout=90):
        assert (project / "voices").is_dir(), "the move ran before the containers were stopped"
        calls.append("stop")

    tts_mounts.stop_containers = stop_containers
    tts_mounts.recreate_containers = lambda extra=None, stop=(): calls.append(("recreate", tuple(extra or ())))
    # Named after the (patched) compose project, as podman-compose names it.
    running = [f"{tts_mounts.compose_project()}_breeze-tts-amd_1"]
    tts_mounts.project_containers = lambda running_only=False, timeout=20: running
    try:
        tts_mounts.switch_to(project)
    finally:
        (tts_mounts.TTS_ROOT, tts_mounts.stop_containers, tts_mounts.recreate_containers,
         tts_mounts.project_containers) = saved
    assert calls == ["stop", ("recreate", ("breeze-tts-amd",))], \
        f"stop, move, then bring back what was running: {calls}"
    assert Path(os.readlink(tts_root / "voices")) == projects.voices_dir(project, "qwen")
    assert Path(os.readlink(tts_root / "breeze-output")) == projects.audio_dir(project, "breeze")
    assert not projects.legacy_audio_layout(project)
    # On through the backend layout into the book layout, in the same stop.
    assert projects.uses_book_layout(project)
    assert (projects.voices_dir(project, "qwen") / BOOK / "main_characters" / "Jax" / "neutral.wav").is_file()
    assert (projects.narration_dir(project, BOOK, "qwen") / "Chapter 1.manifest.json").is_file()
    assert (projects.llm_dir(project, BOOK) / "script" / "Chapter 1.json").is_file()
    assert (projects.source_dir(project, BOOK) / f"{BOOK}.txt").is_file()


def test_an_unmoved_project_keeps_narrating_where_it_is():
    """New code before the project's next load: its audio has not moved yet.
    Reading the empty qwen/ tree would report the book unrendered and send a
    render job into a full re-render."""
    project = _old_layout_project()
    assert audio_backend.narration_dir(project, BOOK, "qwen") == project / BOOK / "narration"
    assert audio_backend.narration_dir(project, BOOK, "breeze") == project / "breeze" / BOOK / "narration"
    projects.move_to_backend_layout(project)
    assert audio_backend.narration_dir(project, BOOK, "qwen") == project / "qwen" / BOOK / "narration"
    assert audio_backend.export_dir(project, BOOK, "qwen") == project / "qwen" / BOOK / "export"
    projects.move_to_book_layout(project)
    assert audio_backend.narration_dir(project, BOOK, "qwen") == project / "Data" / "TTS_Data" / "Qwen" / "Narration"
    assert audio_backend.export_dir(project, BOOK, "breeze") == project / "Data" / "Output" / "Breeze2"


def test_a_plain_folder_is_qwen_whatever_the_loaded_project_says():
    """Only Qwen exists on the old vault layout -- a test's temp vault must not
    pick up the user's project being switched to Breeze."""
    project = projects.create(_tmp(), "P")
    audio_backend.set_active(project, "breeze")
    legacy = _tmp()
    with _active(project):
        assert audio_backend.narration_dir(legacy, BOOK) == legacy / BOOK / "narration"


def test_audio_folders_are_the_projects_own_whatever_a_stack_links():
    """The app reads and writes <project>/<backend>/{voices,audio} directly.
    A stack's link is for its containers: missing (none managed, or not made
    yet) or pointing at another project -- a CLI or test pinning a project
    while the user's is loaded -- the answer is still the pinned project's
    own folder. Before, the missing link was refused (a write through it made
    a real folder) and a foreign one silently handed out the other project's.
    With no project loaded Breeze has no folders at all."""
    project, other = projects.create(_tmp(), "P"), projects.create(_tmp(), "Q")
    tts_root = _tmp()
    saved_root, saved_env = audio_backend.TTS_ROOT, os.environ.pop("AUDIOBOOK_BREEZE_VOICES", None)
    audio_backend.TTS_ROOT = tts_root
    try:
        try:
            audio_backend.mount_root("breeze", "voices")
        except audio_backend.BackendError as e:
            assert "No project is loaded" in str(e)
        else:
            raise AssertionError("Breeze folders were handed out with no project loaded")
        with _active(project):
            own = projects.voices_dir(project, "breeze")
            assert audio_backend.mount_root("breeze", "voices") == own
            (tts_root / "breeze-voices").symlink_to(projects.voices_dir(other, "breeze"), target_is_directory=True)
            assert audio_backend.mount_root("breeze", "voices") == own
    finally:
        audio_backend.TTS_ROOT = saved_root
        if saved_env is not None:
            os.environ["AUDIOBOOK_BREEZE_VOICES"] = saved_env


# -- each backend reads its own tree ----------------------------------------

def test_every_audio_path_follows_the_switch():
    project = projects.create(_tmp(), "P")
    breeze_voices, breeze_output = _tmp(), _tmp()
    saved_env = {k: os.environ.get(k) for k in ("AUDIOBOOK_BREEZE_VOICES", "AUDIOBOOK_BREEZE_OUTPUT")}
    os.environ["AUDIOBOOK_BREEZE_VOICES"] = str(breeze_voices)
    os.environ["AUDIOBOOK_BREEZE_OUTPUT"] = str(breeze_output)
    try:
        with _active(project):
            assert narration._narration_dir(project, BOOK) == projects.narration_dir(project, BOOK, "qwen")
            assert voice_paths.root() == projects.voices_dir(project, "qwen")
            assert narration._mount_root() == projects.audio_dir(project, "qwen")

            audio_backend.set_active(project, "breeze")
            assert narration._narration_dir(project, BOOK) == projects.narration_dir(project, BOOK, "breeze")
            assert voice_paths.root() == breeze_voices
            assert voice_paths.folder(BOOK, "main_characters", "Jax") == breeze_voices / BOOK / "main_characters" / "Jax"
            assert narration._local_output_dir(BOOK, "1") == breeze_output / "narration" / BOOK / "1"
            # Pinned callers stay put: the setup probe renders on Qwen.
            assert narration._mount_root("qwen") == projects.audio_dir(project, "qwen")
    finally:
        for k, v in saved_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_one_voice_name_has_a_fingerprint_per_tree():
    """Both trees use the same registry names for different clips. A cache
    keyed by name alone would hand Breeze the Qwen clip's fingerprint, and the
    regenerated-voice guard would compare against the wrong voice."""
    project = projects.create(_tmp(), "P")
    qwen_root, breeze_root = projects.voices_dir(project, "qwen"), _tmp()
    name = f"{BOOK}/main_characters/Jax/neutral"
    for root, content in ((qwen_root, "qwen meta"), (breeze_root, "breeze meta")):
        meta = root / f"{name}.meta.json"
        meta.parent.mkdir(parents=True)
        meta.write_text(content)
    saved_env = os.environ.get("AUDIOBOOK_BREEZE_VOICES")
    os.environ["AUDIOBOOK_BREEZE_VOICES"] = str(breeze_root)
    narration.reset_voice_fingerprints()
    try:
        with _active(project):
            qwen_fp = narration.voice_fingerprint(name)
            audio_backend.set_active(project, "breeze")
            breeze_fp = narration.voice_fingerprint(name)
        assert qwen_fp and breeze_fp and qwen_fp != breeze_fp
    finally:
        os.environ.pop("AUDIOBOOK_BREEZE_VOICES", None) if saved_env is None else \
            os.environ.__setitem__("AUDIOBOOK_BREEZE_VOICES", saved_env)
        narration.reset_voice_fingerprints()


def test_renumbering_a_volume_renames_every_tree():
    """A label renamed in the active tree only would strand the other
    backend's audio under a label nothing computes any more."""
    project = projects.create(_tmp(), "P")
    qwen_clips, breeze_out = _tmp(), _tmp()
    saved_root, saved_env = series_migration.NARRATION_OUTPUT_ROOT, os.environ.get("AUDIOBOOK_BREEZE_OUTPUT")
    series_migration.NARRATION_OUTPUT_ROOT = qwen_clips
    os.environ["AUDIOBOOK_BREEZE_OUTPUT"] = str(breeze_out)
    try:
        for backend in projects.BACKENDS:
            d = projects.narration_dir(project, BOOK, backend)
            d.mkdir(parents=True, exist_ok=True)
            (d / "Chapter 3.manifest.json").write_text("{}")
        (qwen_clips / BOOK / "3").mkdir(parents=True)
        (breeze_out / "narration" / BOOK / "3").mkdir(parents=True)
        renames, conflicts = series_migration._stage_renames(project, BOOK, {"3": "B2 3"})
        targets = {str(dst) for _, dst in renames}
        assert not conflicts, conflicts
        for backend in projects.BACKENDS:
            assert str(projects.narration_dir(project, BOOK, backend) / "Chapter B2 3.manifest.json") in targets, backend
        assert str(qwen_clips / BOOK / "B2 3") in targets
        assert str(breeze_out / "narration" / BOOK / "B2 3") in targets
    finally:
        series_migration.NARRATION_OUTPUT_ROOT = saved_root
        os.environ.pop("AUDIOBOOK_BREEZE_OUTPUT", None) if saved_env is None else \
            os.environ.__setitem__("AUDIOBOOK_BREEZE_OUTPUT", saved_env)


# -- what Breeze mode refuses ------------------------------------------------

def test_breeze_mode_refuses_qwen_only_jobs_and_nothing_else():
    """A Breeze project runs its own voice design (Step 3) and narration, but
    refuses the seed-vc steps it replaces."""
    project = projects.create(_tmp(), "P")
    with _active(project):
        for kind in audio_backend.QWEN_ONLY_JOBS:
            audio_backend.require_job(kind)             # Qwen: everything runs
        audio_backend.set_active(project, "breeze")
        for kind in ("emotion_pack", "emotion_pack_batch", "pool_clip"):
            try:
                audio_backend.require_job(kind)
            except audio_backend.BackendError as e:
                assert "Breeze" in str(e)
            else:
                raise AssertionError(f"{kind} ran in Breeze mode")
        for kind in ("extract", "chunk", "enrich", "resolve_speakers", "export", "narration", "narration_batch",
                     "voice_gen", "voice_gen_batch", "archetype_single", "archetype_pool_batch", "voice_import"):
            audio_backend.require_job(kind)


def test_the_server_turns_the_refusal_into_a_409_before_starting_anything():
    import server
    project = projects.create(_tmp(), "P")
    audio_backend.set_active(project, "breeze")
    started = []
    with _active(project):
        try:
            server._start_job(lambda progress_callback, cancel_event: started.append(1), "B", kind="emotion_pack_batch")
        except server.HTTPException as e:
            assert e.status_code == 409 and "Breeze" in e.detail, e.detail
        else:
            raise AssertionError("a Qwen-only job started in Breeze mode")
    assert not started

def test_a_cover_left_behind_by_the_move_is_still_found():
    """Covers were stored as absolute paths into <book>/export, which the move
    into qwen/ relocated -- the stale path must resolve by file name, not read
    as "no cover" (that re-imported the ebook's cover over an uploaded one)."""
    import server
    project = projects.create(_tmp(), "P")
    with _active(project):
        book = server._book_dir("B")
        moved = projects.export_dir(project, "B", "qwen") / "cover-v1.jpg"
        moved.parent.mkdir(parents=True, exist_ok=True)
        moved.write_bytes(b"jpg")
        stale = {"cover": str(book / "export" / "cover-v1.jpg")}
        assert server._cover_file("B", stale) == moved.resolve()
        audio_backend.set_active(project, "breeze")
        assert server._cover_file("B", stale) == moved.resolve(), "found in either backend's mode"
        shared = server._covers_dir("B") / "cover-v2.png"
        shared.parent.mkdir(parents=True)
        shared.write_bytes(b"png")
        assert server._cover_file("B", {"cover": "cover-v2.png"}) == shared.resolve()
        outside = _tmp() / "cover-v3.jpg"
        outside.write_bytes(b"x")
        assert server._cover_file("B", {"cover": str(outside)}) is None, "only the cover folders count"
        assert server._cover_file("B", {}) is None


def test_a_new_project_starts_on_the_engine_this_machine_has():
    """Setup installs Breeze alone by default; the book must not start on a Qwen that is not there."""
    import cards
    before = cards.SERVICES
    entry = ({"service": "x"},)
    try:
        for breeze, tts, want in ((entry, (), "breeze"), (entry, entry, "qwen"), ((), entry, "qwen"), ((), (), "qwen")):
            cards.SERVICES = {**before, "breeze": breeze, "tts": tts}
            assert audio_backend.for_new_project() == want, (bool(breeze), bool(tts))
    finally:
        cards.SERVICES = before


def test_an_empty_extraction_says_why_and_an_unread_book_says_to_run_it():
    import character_modeling as cm
    from unittest import mock
    vault_path = _tmp()
    said = []
    with mock.patch.object(cm.resource_monitor, "ensure_tts_not_loaded"), \
            mock.patch.object(cm.vault, "book_dir", lambda v, b: vault_path):
        cm.run_phase_b(vault_path, BOOK, progress_callback=lambda e: said.append(e["message"]))
        (vault_path / "Chapter 1-2").mkdir()
        (vault_path / "Chapter 1-2" / ".done.json").write_text("{}")
        cm.run_phase_b(vault_path, BOOK, progress_callback=lambda e: said.append(e["message"]))
    assert "run Phase A first" in said[0] and "No characters were found" in said[1] and "Start fresh" in said[1], said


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

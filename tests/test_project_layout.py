"""One project = one self-contained folder.

    .venv/bin/python tests/test_project_layout.py

Covers lib/projects.py, the seed-registry split, lib/tts_mounts.py and
lib/migration.py. Everything runs against temp directories -- no podman, no
TTS server, no real vault -- because the whole point of the layout is that a
project is just a folder.

The one test worth reading before changing anything here is the sidecar one:
`_already_registered` decides a pack is registered by the presence of its
`.reference.txt` files, and those travel with the wavs in any move. Getting
that wrong means every downstream check reports a complete pack while the
server has never heard the name, and narration then fails on every line with
nothing saying why.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
# Hermetic: never the user's loaded project. Its audio backend decides which
# bad-seed file a bare seed_registry call writes -- with a Breeze project
# loaded, a test's seed 4242 landed in the real web/bad_seeds.breeze.local.json.
os.environ["AUDIOBOOK_STATE_DIR"] = tempfile.mkdtemp()   # never an inherited one: it reached a real worker (2026-10-09)
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import projects        # noqa: E402
import seed_registry   # noqa: E402
import tts_mounts      # noqa: E402
import migration       # noqa: E402
import archive         # noqa: E402


def _sandbox_config(path: Path):
    """Point lib/projects at a throwaway web/config.json.

    migration.migrate() ends by making the new folder the loaded project.
    Without this the suite would repoint the running install -- switching the
    user's project, and both TTS mounts, out from under them.
    """
    previous = projects.CONFIG_PATH
    projects.CONFIG_PATH = path
    return previous


def _pre_book_layout_project(root: Path, name: str) -> Path:
    """A project as create() made them before the book layout (2026-10-07):
    the manifest, and each backend's two mount folders at <project>/<backend>/."""
    project = Path(root) / name
    for backend in projects.BACKENDS:
        for sub in (projects.VOICES_DIR, projects.AUDIO_DIR):
            (project / backend / sub).mkdir(parents=True, exist_ok=True)
    projects.save(project, {"name": name, "created": "2026-10-01T00:00:00"})
    return project


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


# -- the project folder ------------------------------------------------------

def test_create_makes_the_book_layout_and_a_manifest():
    root = _tmp()
    project = projects.create(root, "A Book")
    data = project / "Data"
    expected = {"Source_Data", "LLM_Data", "Logs", "TTS_Data", "Output",
                "TTS_Data/Qwen", "TTS_Data/Breeze2", "Output/Qwen", "Output/Breeze2"}
    expected |= {f"TTS_Data/{b}/{sub}" for b in ("Qwen", "Breeze2") for sub in ("Voices", "Clips", "Narration")}
    assert {p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_dir()} == expected
    assert {p.name for p in project.iterdir()} == {"Data", f"A Book{projects.MANIFEST_SUFFIX}"}
    assert projects.is_project(project) and projects.uses_book_layout(project)
    assert projects.voices_dir(project, "breeze") == data / "TTS_Data" / "Breeze2" / "Voices"
    assert projects.audio_dir(project, "qwen") == data / "TTS_Data" / "Qwen" / "Clips"
    assert projects.export_dir(project, "any book", "breeze") == data / "Output" / "Breeze2"
    assert projects.logs_dir(project) == data / "Logs"


BOOK = "A Book"


def _split_layout_project() -> Path:
    """A project as the backend split left it (2026-10-02 .. 10-07): the book's
    folder holding source and LLM data together, <backend>/{voices,audio} and
    <backend>/<book>/{narration,export}, logs/ at the top."""
    project = _pre_book_layout_project(_tmp(), "Proj")
    projects.save(project, {"source": {"title": BOOK}})
    book = project / BOOK
    files = {
        f"{BOOK}/{BOOK}.txt": "text", f"{BOOK}/{BOOK}.chapters.json": "[]", f"{BOOK}/{BOOK}.export.json": "{}",
        f"{BOOK}/{BOOK}.hygiene.json": "{}", f"{BOOK}/_uploads/{BOOK}.epub": "epub", f"{BOOK}/covers/cover-v1.jpg": "jpg",
        f"{BOOK}/script/Chapter 1.json": "[]", f"{BOOK}/script/patches/breeze/accepted/Chapter 1.json": "{}",
        f"{BOOK}/Characters/Jax.md": "jax", f"{BOOK}/characters.json": "[]", f"{BOOK}/.clusters.json": "{}",
        f"{BOOK}/Chapter 1/Jax.md": "note", f"{BOOK}/Chapter 1/.done.json": "{}",
        f"qwen/voices/{BOOK}/main_characters/Jax/neutral.wav": "RIFF-jax",
        f"qwen/voices/{BOOK}/main_characters/Jax/neutral.reference.txt": "hello",
        f"qwen/audio/narration/{BOOK}/1/raw/0000.wav": "RIFF-chunk",
        f"qwen/{BOOK}/narration/Chapter 1.manifest.json": '{"chunks": []}',
        f"qwen/{BOOK}/export/{BOOK}.m4b": "m4b",
        f"breeze/voices/{BOOK}/main_characters/Jax/neutral.wav": "RIFF-bz",
        f"breeze/audio/_design/x.wav": "RIFF-design",
        "logs/errors.jsonl": "{}",
    }
    for rel, content in files.items():
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_text(content)
    assert not projects.uses_book_layout(project) and book.is_dir()
    return project


def test_a_split_project_moves_into_the_book_layout_by_rename():
    """By rename, so nothing is copied; the voices folder moves whole, so every
    registry name -- part of every rendered chunk's hash -- is unchanged."""
    project = _split_layout_project()
    clip = project / "qwen" / "voices" / BOOK / "main_characters" / "Jax" / "neutral.wav"
    registry_name = clip.relative_to(project / "qwen" / "voices").with_suffix("").as_posix()
    inode = clip.stat().st_ino
    assert projects.llm_dir(project, BOOK) == project / BOOK, "unmoved: still answered where it is"

    result = projects.move_to_book_layout(project)

    data = project / "Data"
    assert projects.uses_book_layout(project) and not (project / "Data.partial").exists()
    moved = projects.voices_dir(project, "qwen") / BOOK / "main_characters" / "Jax" / "neutral.wav"
    assert moved == data / "TTS_Data" / "Qwen" / "Voices" / BOOK / "main_characters" / "Jax" / "neutral.wav"
    assert moved.stat().st_ino == inode, "renamed, never copied"
    assert moved.relative_to(projects.voices_dir(project, "qwen")).with_suffix("").as_posix() == registry_name
    assert (moved.parent / "neutral.reference.txt").is_file(), "the sidecar travels with the clip"
    source, llm = data / "Source_Data", data / "LLM_Data"
    for name in (f"{BOOK}.txt", f"{BOOK}.chapters.json", f"{BOOK}.export.json", f"{BOOK}.hygiene.json",
                 f"_uploads/{BOOK}.epub", "covers/cover-v1.jpg"):
        assert (source / name).is_file(), name
    for name in ("script/Chapter 1.json", "script/patches/breeze/accepted/Chapter 1.json", "Characters/Jax.md",
                 "characters.json", ".clusters.json", "Chapter 1/Jax.md", "Chapter 1/.done.json"):
        assert (llm / name).is_file(), name
    assert (data / "TTS_Data/Qwen/Clips/narration" / BOOK / "1/raw/0000.wav").is_file()
    assert (data / "TTS_Data/Qwen/Narration/Chapter 1.manifest.json").is_file()
    assert (data / "Output/Qwen" / f"{BOOK}.m4b").is_file()
    assert (data / "TTS_Data/Breeze2/Voices" / BOOK / "main_characters/Jax/neutral.wav").is_file()
    assert (data / "TTS_Data/Breeze2/Clips/_design/x.wav").is_file()
    assert (data / "Logs/errors.jsonl").is_file()
    # Every folder of the layout exists, the old ones are gone, nothing was left behind.
    assert (data / "TTS_Data/Breeze2/Narration").is_dir() and (data / "Output/Breeze2").is_dir()
    assert {p.name for p in project.iterdir()} == {"Data", f"Proj{projects.MANIFEST_SUFFIX}"}, sorted(project.iterdir())
    assert result["left"] == []
    assert projects.book_of(project) == BOOK
    assert projects.move_to_book_layout(project)["moved"] == [], "a second run moves nothing"


def test_a_move_that_stopped_part_way_resumes():
    """Data/ appears in one rename at the end: until then the project reads as
    unmoved -- what is already staged is not lost, the next run finishes it."""
    project = _split_layout_project()
    real_rename, calls = os.rename, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] == 5:
            raise OSError("disk went away")
        return real_rename(src, dst)

    projects.os.rename = flaky
    try:
        projects.move_to_book_layout(project)
    except OSError:
        pass
    else:
        raise AssertionError("the injected failure did not happen")
    finally:
        projects.os.rename = real_rename
    assert not projects.uses_book_layout(project) and (project / "Data.partial").is_dir()
    projects.move_to_book_layout(project)
    assert projects.uses_book_layout(project) and not (project / "Data.partial").exists()
    assert (project / "Data/LLM_Data/script/Chapter 1.json").is_file()
    assert (project / "Data/TTS_Data/Qwen/Voices" / BOOK / "main_characters/Jax/neutral.wav").is_file()
    assert {p.name for p in project.iterdir()} == {"Data", f"Proj{projects.MANIFEST_SUFFIX}"}


def test_the_book_move_refuses_rather_than_merges_or_strands():
    project = _split_layout_project()
    clash = project / "Data.partial" / "LLM_Data" / "script" / "Chapter 9.json"
    clash.parent.mkdir(parents=True)
    clash.write_text("another copy")
    try:
        projects.move_to_book_layout(project)
    except FileExistsError as e:
        assert "script" in str(e)
    else:
        raise AssertionError("two copies of a folder were merged")
    assert (project / BOOK / "script" / "Chapter 1.json").is_file(), "a refused move leaves the data alone"

    old = _pre_book_layout_project(_tmp(), "Older")
    (old / "characters.json").write_text("[]")           # notes still at the top level
    try:
        projects.move_to_book_layout(old)
    except RuntimeError as e:
        assert "notes" in str(e)
    else:
        raise AssertionError("notes at the top level would have been stranded outside Data/")
    assert not projects.uses_book_layout(old)


def test_create_refuses_an_existing_project():
    root = _tmp()
    projects.create(root, "A Book")
    try:
        projects.create(root, "A Book")
    except FileExistsError:
        return
    raise AssertionError("creating over an existing project should refuse")


def test_the_canonical_name_comes_from_inside_the_file():
    """So renaming the folder, or the manifest, does not break the project."""
    root = _tmp()
    project = projects.create(root, "Original Name")
    renamed = root / "some other folder"
    project.rename(renamed)
    assert projects.load(renamed)["name"] == "Original Name"
    assert projects.discover(root)[0]["name"] == "Original Name"


def test_two_manifests_are_ambiguous_and_not_a_project():
    root = _tmp()
    project = projects.create(root, "A Book")
    (project / f"Another{projects.MANIFEST_SUFFIX}").write_text("{}")
    assert projects.manifest_path(project) is None
    assert not projects.is_project(project)


def test_a_corrupt_manifest_falls_back_to_defaults():
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.manifest_path(project).write_text("{not json", encoding="utf-8")
    loaded = projects.load(project)
    assert loaded["cast_tiering"] == {"min_chars": 3000, "min_chapters": 2}


def test_settings_round_trip_and_merge_a_level_deep():
    """A manifest written by an older schema is missing whole sections, not
    single keys -- so the merge has to reach inside each one."""
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.save(project, {"cast_tiering": {"min_chars": 2000}})
    tiering = projects.load(project)["cast_tiering"]
    assert tiering == {"min_chars": 2000, "min_chapters": 2}, tiering


def test_an_unknown_key_is_dropped():
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.save(project, {"nonsense": 1})
    assert "nonsense" not in projects.load(project)


def test_discover_is_one_level_deep_and_skips_plain_folders():
    root = _tmp()
    projects.create(root, "One")
    projects.create(root, "Two")
    (root / "not a project").mkdir()
    nested = root / "deeper"
    nested.mkdir()
    projects.create(nested, "Hidden")
    names = {p["name"] for p in projects.discover(root)}
    assert names == {"One", "Two"}, names


# -- reproducibility ---------------------------------------------------------

def test_recording_one_stage_does_not_erase_the_others():
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.record_stage(project, "cook", model="big-ctx", reasoning_effort="low")
    projects.record_stage(project, "chunk", model="fast", reasoning_effort="none")
    projects.record_stage(project, "cook", reasoning_effort="none")
    stages = projects.load(project)["stages"]
    assert set(stages) == {"cook", "chunk"}, stages
    # The model survived a call that only changed the effort.
    assert stages["cook"]["model"] == "big-ctx"
    assert stages["cook"]["reasoning_effort"] == "none"
    assert stages["chunk"] == {**stages["chunk"], "model": "fast", "reasoning_effort": "none"}


def test_recording_a_stage_is_a_no_op_without_a_project():
    """Every call site is one unguarded line, so this has to be safe on an
    install that has not migrated."""
    projects.record_stage(None, "cook", model="x")


def test_an_unknown_stage_is_refused_rather_than_stored():
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.record_stage(project, "nonsense", model="x")
    assert projects.load(project)["stages"] == {}


def test_a_stage_records_nothing_when_every_value_is_absent():
    """A stage with no model chosen must not write an entry that says only
    "this ran at 10:04" and implies a setting was captured."""
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.record_stage(project, "verify", reasoning_effort=None)
    assert projects.load(project)["stages"] == {}


def test_the_chunk_floor_comes_from_the_project_and_env_still_wins():
    """The one setting that invalidates a finished render: the chunk hash is
    text|voice|seed|temperature, and a different floor produces different
    text for the same lines. A project reopened later has to narrate at the
    width that produced it."""
    import os
    import narration
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.save(project, {"narration": {"min_chunk_chars": 0}})
    previous_project = os.environ.get("AUDIOBOOK_PROJECT")
    previous_floor = os.environ.pop("AUDIOBOOK_MIN_CHUNK_CHARS", None)
    os.environ["AUDIOBOOK_PROJECT"] = str(project)
    try:
        assert narration.min_chunk_chars() == 0
        os.environ["AUDIOBOOK_MIN_CHUNK_CHARS"] = "120"
        assert narration.min_chunk_chars() == 120, "an explicit override must still win"
        os.environ["AUDIOBOOK_MIN_CHUNK_CHARS"] = "not a number"
        assert narration.min_chunk_chars() == 0, "a junk override falls through, never crashes"
    finally:
        os.environ.pop("AUDIOBOOK_MIN_CHUNK_CHARS", None)
        if previous_floor is not None:
            os.environ["AUDIOBOOK_MIN_CHUNK_CHARS"] = previous_floor
        if previous_project is None:
            os.environ.pop("AUDIOBOOK_PROJECT", None)
        else:
            os.environ["AUDIOBOOK_PROJECT"] = previous_project


def test_the_chunk_floor_falls_back_with_no_project():
    import os
    import narration
    previous = os.environ.pop("AUDIOBOOK_MIN_CHUNK_CHARS", None)
    saved = projects.CONFIG_PATH
    projects.CONFIG_PATH = _tmp() / "config.json"
    try:
        assert narration.min_chunk_chars() == narration.DEFAULT_MIN_CHUNK_CHARS
    finally:
        projects.CONFIG_PATH = saved
        if previous is not None:
            os.environ["AUDIOBOOK_MIN_CHUNK_CHARS"] = previous


def test_cast_tiering_thresholds_survive_a_reload():
    """Tuned by ear against a live cast. Before they were stored anywhere,
    reopening the page silently reverted 2000/2 to the shipped 3000/2 and
    re-tiered the book."""
    root = _tmp()
    project = projects.create(root, "A Book")
    assert projects.load(project)["cast_tiering"] == {"min_chars": 3000, "min_chapters": 2}
    projects.save(project, {"cast_tiering": {"min_chars": 2000}})
    assert projects.load(project)["cast_tiering"] == {"min_chars": 2000, "min_chapters": 2}


def test_settings_survive_an_archive_round_trip():
    """The whole point of #8: open a year-dormant series and generate volume
    4 the way volumes 1-3 were generated."""
    root = _tmp()
    project = projects.create(root, "Dormant Series")
    projects.record_stage(project, "cook", model="big-ctx", reasoning_effort="low")
    projects.record_stage(project, "chunk", model="fast", reasoning_effort="none")
    projects.save(project, {"cast_tiering": {"min_chars": 2000},
                            "narration": {"min_chunk_chars": 0}})
    _wav(projects.voices_dir(project) / "main_characters" / "Jax" / "neutral.wav")

    out, restored_root = _tmp(), _tmp()
    archive.archive(project, out / "d.tar", workers=2)
    restored = Path(archive.restore(out / "d.tar", restored_root, workers=2)["project_dir"])
    settings = projects.load(restored)
    assert settings["stages"]["cook"]["model"] == "big-ctx"
    assert settings["stages"]["chunk"]["reasoning_effort"] == "none"
    assert settings["cast_tiering"] == {"min_chars": 2000, "min_chapters": 2}
    assert settings["narration"]["min_chunk_chars"] == 0


# -- seeds -------------------------------------------------------------------

def test_used_seeds_live_in_the_manifest():
    root = _tmp()
    project = projects.create(root, "A Book")
    projects.mark_seed_used(project, 1009, "Jax Sanguis")
    projects.mark_seed_used(project, 1009, "Jax Sanguis")
    projects.mark_seed_used(project, 1010, "Miren")
    assert projects.used_seeds(project) == {"1009": ["Jax Sanguis"], "1010": ["Miren"]}
    stored = json.loads(projects.manifest_path(project).read_text(encoding="utf-8"))
    assert stored["used_seeds"]["1009"] == ["Jax Sanguis"]


def test_two_projects_may_reuse_a_seed():
    """The whole reason used-seeds moved out of the machine-wide registry."""
    root = _tmp()
    one, two = projects.create(root, "One"), projects.create(root, "Two")
    projects.mark_seed_used(one, 1009, "Jax")
    assert not seed_registry.is_available(1009, project_dir=one)
    assert seed_registry.is_available(1009, project_dir=two)


def test_mark_bad_writes_the_local_file_and_never_the_shipped_one():
    """A pull must never conflict because a generation run marked a seed."""
    root = _tmp()
    shipped, local = seed_registry.SHIPPED_BAD_PATH, seed_registry.LOCAL_BAD_PATH
    shipped_before = shipped.read_text(encoding="utf-8") if shipped.is_file() else None
    seed_registry.SHIPPED_BAD_PATH = root / "bad_seeds.json"
    seed_registry.LOCAL_BAD_PATH = root / "bad_seeds.local.json"
    try:
        seed_registry.SHIPPED_BAD_PATH.write_text(
            json.dumps({"schema": 1, "seeds": {"9110": {"reason": "always male"}}}))
        seed_registry.mark_bad(4242, "F0 implausible")
        assert not json.loads(seed_registry.SHIPPED_BAD_PATH.read_text())["seeds"].get("4242")
        assert json.loads(seed_registry.LOCAL_BAD_PATH.read_text())["seeds"]["4242"]["reason"] == "F0 implausible"
        # ...and reads union both.
        assert seed_registry.is_bad(9110) and seed_registry.is_bad(4242)
    finally:
        seed_registry.SHIPPED_BAD_PATH, seed_registry.LOCAL_BAD_PATH = shipped, local
    if shipped_before is not None:
        assert shipped.read_text(encoding="utf-8") == shipped_before, "the shipped file was modified"


def test_is_available_consults_bad_and_used_together():
    root = _tmp()
    project = projects.create(root, "A Book")
    shipped, local = seed_registry.SHIPPED_BAD_PATH, seed_registry.LOCAL_BAD_PATH
    seed_registry.SHIPPED_BAD_PATH = root / "bad_seeds.json"
    seed_registry.LOCAL_BAD_PATH = root / "bad_seeds.local.json"
    try:
        seed_registry.SHIPPED_BAD_PATH.write_text(json.dumps({"schema": 1, "seeds": {"77": {}}}))
        projects.mark_seed_used(project, 88, "Someone")
        assert not seed_registry.is_available(77, project_dir=project)   # bad
        assert not seed_registry.is_available(88, project_dir=project)   # used
        assert seed_registry.is_available(99, project_dir=project)
        drawn = seed_registry.pick_random_available(project_dir=project)
        assert drawn not in (77, 88)
    finally:
        seed_registry.SHIPPED_BAD_PATH, seed_registry.LOCAL_BAD_PATH = shipped, local


def test_a_bad_seed_stays_bad_once_something_claims_it():
    root = _tmp()
    project = projects.create(root, "A Book")
    shipped, local = seed_registry.SHIPPED_BAD_PATH, seed_registry.LOCAL_BAD_PATH
    seed_registry.SHIPPED_BAD_PATH = root / "bad_seeds.json"
    seed_registry.LOCAL_BAD_PATH = root / "bad_seeds.local.json"
    try:
        seed_registry.SHIPPED_BAD_PATH.write_text(json.dumps({"schema": 1, "seeds": {"55": {"reason": "male"}}}))
        projects.mark_seed_used(project, 55, "Someone")
        assert seed_registry.status(55, project_dir=project)["status"] == "bad"
        assert not seed_registry.is_available(55, project_dir=project)
    finally:
        seed_registry.SHIPPED_BAD_PATH, seed_registry.LOCAL_BAD_PATH = shipped, local


def test_the_pre_project_paths_leave_the_allowlist_once_a_project_loads():
    """They are inert then -- config.vault_path()/output_dir() both come from
    the project -- so leaving them in keeps whatever location the install used
    to point at permanently writable with nothing reading it. On the machine
    this was found on, an Obsidian vault under $HOME stayed an allowed root
    for every path field, and that allowlist gates the tree "reset this book"
    deletes under."""
    import access
    root = _tmp()
    project = projects.create(root / "projects", "A Book")
    old_vault = _tmp() / "obsidian" / "vault"
    old_vault.mkdir(parents=True)

    saved = projects.CONFIG_PATH
    projects.CONFIG_PATH = root / "config.json"
    import config as web_config
    saved_config = web_config.CONFIG_PATH
    web_config.CONFIG_PATH = projects.CONFIG_PATH
    try:
        base = {"vault_path": str(old_vault), "output_dir": str(root / "data"),
                "projects_root": str(root / "projects")}
        web_config.save({**base, "current_project": None})
        before = {str(r) for r in access.allowed_roots()}
        assert str(old_vault.parent) in before, before

        web_config.save({**base, "current_project": str(project)})
        after = {str(r) for r in access.allowed_roots()}
        assert str(old_vault.parent) not in after, after
        assert str(root / "projects") in after, after
    finally:
        projects.CONFIG_PATH = saved
        web_config.CONFIG_PATH = saved_config


def test_the_allowlist_does_not_repeat_a_root():
    """The projects root and the loaded project's parent are usually the same
    path; listing it twice in "must be inside one of" reads like a bug."""
    import access
    roots = [str(r) for r in access.allowed_roots()]
    assert len(roots) == len(set(roots)), roots


def test_a_book_keeps_its_own_name_inside_a_differently_named_project():
    """The whole point of the layout. A project created as "SpaceCrusade"
    given a book whose file was "The_High_Crusade" used to split itself in
    half -- chapters and scripts to a sibling directory, text and voices into
    the project -- because book_name was forced to equal the folder. The book
    names its own subfolder now, so the two are free to differ."""
    import config as web_config
    root = _tmp()
    project = projects.create(root / "projects", "SpaceCrusade")
    saved, saved_web = projects.CONFIG_PATH, web_config.CONFIG_PATH
    projects.CONFIG_PATH = web_config.CONFIG_PATH = root / "config.json"
    # This one loads its project through config.json, which the module's
    # AUDIOBOOK_PROJECT pin would override.
    pinned = os.environ.pop("AUDIOBOOK_PROJECT", None)
    try:
        web_config.save({"projects_root": str(root / "projects"), "current_project": str(project)})
        web_config.set_book("The_High_Crusade")
        assert web_config.load()["book_name"] == "The_High_Crusade"
        assert projects.load(project)["source"]["title"] == "The_High_Crusade"
        # ...and its notes land inside the project, not beside it.
        import vault as vault_mod
        assert vault_mod.default_vault() == project
        assert vault_mod.book_dir(project, "The_High_Crusade") == project / "Data" / "LLM_Data"
    finally:
        projects.CONFIG_PATH, web_config.CONFIG_PATH = saved, saved_web
        if pinned is not None:
            os.environ["AUDIOBOOK_PROJECT"] = pinned


def test_without_a_project_the_ingested_name_still_wins():
    import config as web_config
    root = _tmp()
    saved, saved_web = projects.CONFIG_PATH, web_config.CONFIG_PATH
    projects.CONFIG_PATH = web_config.CONFIG_PATH = root / "config.json"
    try:
        web_config.save({"current_project": None})
        web_config.set_book("A Book")
        assert web_config.load()["book_name"] == "A Book"
    finally:
        projects.CONFIG_PATH, web_config.CONFIG_PATH = saved, saved_web


def test_a_pre_existing_project_is_recognised_and_relocated():
    """Projects made by the original migration keep notes at the project
    root, because vault_path() was the projects ROOT then. It is the project
    now, so `vault_path / book_name` points one level deeper and nothing
    finds them until they move."""
    root = _tmp()
    project = _pre_book_layout_project(root, "SpaceCrusade")
    (project / "script").mkdir()
    (project / "script" / "Chapter 1.json").write_text("[]", encoding="utf-8")
    (project / "characters.json").write_text("[]", encoding="utf-8")
    (project / "Chapter 1-2").mkdir()
    # The old layout kept the source text one level down, separately.
    (project / "book").mkdir()
    (project / "book" / "The_High_Crusade.txt").write_text("once", encoding="utf-8")

    assert projects.notes_at_project_root(project)
    result = projects.relocate_notes(project, "The_High_Crusade")
    book = project / "The_High_Crusade"

    assert (book / "script" / "Chapter 1.json").is_file()
    assert (book / "characters.json").is_file()
    assert (book / "Chapter 1-2").is_dir()
    # book/ is flattened, not nested one deeper than everything that reads it.
    assert (book / "The_High_Crusade.txt").is_file(), sorted(p.name for p in book.iterdir())
    assert not (book / "book").exists()
    # The manifest and the two backends' audio trees stay put.
    assert {p.name for p in project.iterdir()} == {
        "SpaceCrusade.absp", "qwen", "breeze", "The_High_Crusade"}
    assert not projects.notes_at_project_root(project)
    assert "script" in result["moved"]


def test_relocating_refuses_rather_than_merging_over_existing_output():
    """Two copies of a stage's output, and nothing here can tell which is
    current -- picking wrong is silent."""
    root = _tmp()
    project = _pre_book_layout_project(root, "SpaceCrusade")
    (project / "script").mkdir()
    (project / "script" / "Chapter 1.json").write_text("new", encoding="utf-8")
    book = project / "A Book"
    (book / "script").mkdir(parents=True)
    (book / "script" / "Chapter 1.json").write_text("keep me", encoding="utf-8")
    try:
        projects.relocate_notes(project, "A Book")
    except FileExistsError as e:
        assert "script" in str(e)
        assert (book / "script" / "Chapter 1.json").read_text(encoding="utf-8") == "keep me"
        return
    raise AssertionError("merging over existing output should refuse")


def test_a_project_with_no_book_yet_is_not_mistaken_for_a_legacy_one():
    """A freshly created project has only the mounts and the manifest."""
    root = _tmp()
    project = projects.create(root, "Fresh")
    assert not projects.notes_at_project_root(project)


# -- mounts ------------------------------------------------------------------

def test_repoint_links_both_mounts_at_the_project():
    root, tts_root = _tmp(), _tmp()
    project = projects.create(root, "A Book")
    original = tts_mounts.TTS_ROOT
    tts_mounts.TTS_ROOT = tts_root
    try:
        tts_mounts.repoint(project)
        assert (tts_root / "voices").is_symlink()
        assert Path(os.readlink(tts_root / "voices")) == projects.voices_dir(project, "qwen")
        assert Path(os.readlink(tts_root / "output")) == projects.audio_dir(project, "qwen")
        # Breeze's pair, into its own tree -- never the Qwen one.
        assert Path(os.readlink(tts_root / "breeze-voices")) == projects.voices_dir(project, "breeze")
        assert Path(os.readlink(tts_root / "breeze-output")) == projects.audio_dir(project, "breeze")
    finally:
        tts_mounts.TTS_ROOT = original


def test_repoint_refuses_to_replace_un_migrated_data():
    """A real directory there is somebody's voices. Replacing it with a link
    orphans every one of them with nothing reporting why."""
    root, tts_root = _tmp(), _tmp()
    project = projects.create(root, "A Book")
    (tts_root / "voices").mkdir()
    (tts_root / "voices" / "someone.wav").write_bytes(b"RIFF")
    original = tts_mounts.TTS_ROOT
    tts_mounts.TTS_ROOT = tts_root
    try:
        tts_mounts.repoint(project)
    except RuntimeError:
        assert (tts_root / "voices" / "someone.wav").is_file(), "the data was destroyed anyway"
        return
    finally:
        tts_mounts.TTS_ROOT = original
    raise AssertionError("repointing over a real directory should refuse")


def test_verify_bound_reports_a_container_still_on_the_old_project():
    """The failure the first real migration hit, and the reason this asks the
    SERVER rather than podman: the containers kept serving the previous tree
    while every path on disk said otherwise, and nothing reported it."""
    root = _tmp()
    project = projects.create(root, "A Book")
    _wav(projects.voices_dir(project) / "main_characters" / "Jax" / "neutral.wav")

    import tts
    original = tts.list_voices
    try:
        tts.list_voices = lambda: [{"name": f"old/{i}"} for i in range(901)]
        stale = tts_mounts.verify_bound(project)
        assert stale["bound"] is False, stale
        assert stale["serving"] == 901 and stale["on_disk"] == 1, stale
        assert "still bound to the previous project" in stale["detail"]

        tts.list_voices = lambda: [{"name": "main_characters/Jax/neutral"}]
        assert tts_mounts.verify_bound(project)["bound"] is True
    finally:
        tts.list_voices = original


def test_a_duplicate_container_is_reported_as_not_bound():
    """Found live, two days after the migration: podman-compose's naming
    convention changed, so `ai-tts-seed-vc-1` (dashes) and `ai-tts_seed-vc_1`
    (underscores) both existed in one project. The older one held port 8091
    and its pre-migration mounts; the newer could never start; and
    `compose down` saw only its own convention, so restarting fixed nothing.

    The voice count alone cannot catch this -- seed-vc has no voice list, and
    qwen3-tts was bound correctly the whole time."""
    root = _tmp()
    project = projects.create(root, "A Book")
    _wav(projects.voices_dir(project) / "main_characters" / "Jax" / "neutral.wav")

    import tts
    original_list, original_containers = tts.list_voices, tts_mounts.project_containers
    original_root = tts_mounts.TTS_ROOT
    tts_mounts.TTS_ROOT = root / "ai-tts"      # a managed stack: its folder names the containers
    try:
        tts.list_voices = lambda: [{"name": "main_characters/Jax/neutral"}]
        tts_mounts.project_containers = lambda **kw: [
            "ai-tts_qwen3-tts_1", "ai-tts_seed-vc_1", "ai-tts-seed-vc-1"]
        result = tts_mounts.verify_bound(project)
        assert result["bound"] is False, result
        assert "ai-tts-seed-vc-1" in result["stray"]
        assert "naming convention" in result["detail"]

        # The healthy case: one container per service.
        tts_mounts.project_containers = lambda **kw: ["ai-tts_qwen3-tts_1", "ai-tts_seed-vc_1"]
        assert tts_mounts.verify_bound(project)["bound"] is True
    finally:
        tts.list_voices, tts_mounts.project_containers = original_list, original_containers
        tts_mounts.TTS_ROOT = original_root


def test_more_services_is_not_a_duplicate():
    """Found the day the LLM workers joined the ai-tts project (2026-10-01):
    the check compared the container TOTAL with the TTS service count, so a
    healthy four-container stack read as "a duplicate under the other naming
    convention" on every project load. Duplicates are per service."""
    root = _tmp()
    project = projects.create(root, "A Book")
    _wav(projects.voices_dir(project) / "main_characters" / "Jax" / "neutral.wav")

    import tts
    original_list, original_containers = tts.list_voices, tts_mounts.project_containers
    original_root = tts_mounts.TTS_ROOT
    tts_mounts.TTS_ROOT = root / "ai-tts"      # a managed stack: its folder names the containers
    try:
        tts.list_voices = lambda: [{"name": "main_characters/Jax/neutral"}]
        tts_mounts.project_containers = lambda **kw: [
            "ai-tts_qwen3-tts_1", "ai-tts_seed-vc_1", "ai-tts_llm-4070_1", "ai-tts_llm-r9700_1"]
        healthy = tts_mounts.verify_bound(project)
        assert healthy["bound"] is True and "stray" not in healthy, healthy

        tts_mounts.project_containers = lambda **kw: [
            "ai-tts_qwen3-tts_1", "ai-tts_llm-4070_1", "ai-tts_llm-r9700_1",
            "ai-tts_seed-vc_1", "ai-tts-seed-vc-1"]
        dup = tts_mounts.verify_bound(project)
        assert dup["bound"] is False and sorted(dup["stray"]) == ["ai-tts-seed-vc-1", "ai-tts_seed-vc_1"], dup
    finally:
        tts.list_voices, tts_mounts.project_containers = original_list, original_containers
        tts_mounts.TTS_ROOT = original_root


def test_a_project_switch_brings_the_llm_workers_back():
    """`down` stops the whole compose project, LLM workers included."""
    assert set(tts_mounts.LLM_SERVICES) <= set(tts_mounts.ALL_SERVICES)
    calls = []
    original = tts_mounts._compose
    tts_mounts._compose = lambda *args, timeout: calls.append(args) or type("R", (), {"returncode": 0})()
    try:
        tts_mounts.start_containers()
    finally:
        tts_mounts._compose = original
    assert calls and {"llm-4070", "llm-r9700", "qwen3-tts", "seed-vc"} <= set(calls[0]), calls


def test_an_unaskable_podman_is_not_read_as_no_containers():
    """podman deadlocks under exactly the conditions this diagnoses -- it did
    during the first migration -- so an empty list there would be a lie."""
    root = _tmp()
    project = projects.create(root, "A Book")
    _wav(projects.voices_dir(project) / "main_characters" / "Jax" / "neutral.wav")
    import tts
    original_list, original_containers = tts.list_voices, tts_mounts.project_containers
    original_root = tts_mounts.TTS_ROOT
    tts_mounts.TTS_ROOT = root / "ai-tts"      # a managed stack: its folder names the containers
    try:
        tts.list_voices = lambda: [{"name": "main_characters/Jax/neutral"}]
        tts_mounts.project_containers = lambda **kw: None
        result = tts_mounts.verify_bound(project)
        assert result["bound"] is True, result      # the count still answered
        assert "stray" not in result, result
    finally:
        tts.list_voices, tts_mounts.project_containers = original_list, original_containers
        tts_mounts.TTS_ROOT = original_root


def test_verify_bound_separates_unreachable_from_wrong():
    """An unreachable TTS server is a different problem from a stale mount,
    and answering "not bound" for it would send someone restarting
    containers that were never the issue."""
    root = _tmp()
    project = projects.create(root, "A Book")
    import tts
    original = tts.list_voices
    try:
        def boom():
            raise OSError("connection refused")
        tts.list_voices = boom
        result = tts_mounts.verify_bound(project)
        assert result["bound"] is None, result
        assert "connection refused" in result["error"]
    finally:
        tts.list_voices = original


def test_repoint_refuses_a_folder_that_is_not_a_project():
    root, tts_root = _tmp(), _tmp()
    original = tts_mounts.TTS_ROOT
    tts_mounts.TTS_ROOT = tts_root
    try:
        tts_mounts.repoint(root / "nothing here")
    except ValueError:
        return
    finally:
        tts_mounts.TTS_ROOT = original
    raise AssertionError("repointing at a non-project should refuse")


# -- migration ---------------------------------------------------------------

def _legacy_layout():
    """A book in the four places it used to live, small enough to move fast."""
    base = _tmp()
    vault_dir, data_dir, tts_root = base / "vault", base / "data", base / "ai-tts"
    book = "A Book"

    notes = vault_dir / book
    (notes / "script").mkdir(parents=True)
    (notes / "Characters").mkdir()
    (notes / "characters.json").write_text('[{"name": "Jax"}]', encoding="utf-8")
    (notes / "script" / "Chapter 1.json").write_text("[]", encoding="utf-8")
    (notes / "pacing.json").write_text('{"gap_ms": 300}', encoding="utf-8")

    data_dir.mkdir(parents=True)
    (data_dir / f"{book}.txt").write_text("Once upon a time.", encoding="utf-8")
    (data_dir / f"{book}.chapters.json").write_text("[]", encoding="utf-8")
    (data_dir / "Another Book.txt").write_text("not mine", encoding="utf-8")
    (data_dir / "_uploads").mkdir()
    (data_dir / "_uploads" / f"{book}.epub").write_bytes(b"PK")
    (data_dir / "_uploads" / "Another Book.epub").write_bytes(b"PK")

    clips = tts_root / "voices" / book / "main_characters" / "Jax"
    clips.mkdir(parents=True)
    (clips / "neutral.wav").write_bytes(b"RIFF")
    (clips / "neutral.reference.txt").write_text("hello", encoding="utf-8")
    (tts_root / "voices" / "Another Book").mkdir()
    (tts_root / "voices" / "Another Book" / "x.wav").write_bytes(b"RIFF")
    (tts_root / "voices" / ".seed_registry.json").write_text(json.dumps({
        "1009": {"status": "used", "owners": [f"{book}/main_characters/Jax/neutral"]},
        "2000": {"status": "used", "owners": ["Another Book/main_characters/Someone/neutral"]},
        "9110": {"status": "bad", "reason": "always male", "owners": []},
    }), encoding="utf-8")

    chunks = tts_root / "output" / "narration" / book / "Chapter 1"
    chunks.mkdir(parents=True)
    (chunks / "0000.wav").write_bytes(b"RIFF0")
    (tts_root / "output" / "narration" / "Another Book").mkdir()

    return {"base": base, "book": book, "vault": vault_dir, "data": data_dir, "tts": tts_root}


def _migrate(layout, root=None):
    """Run a migration with every machine-level dependency redirected."""
    root = root or (layout["base"] / "projects")
    config_path = layout["base"] / "config.json"
    saved = (tts_mounts.TTS_ROOT, projects.CONFIG_PATH, seed_registry.LOCAL_BAD_PATH,
             seed_registry.SHIPPED_BAD_PATH)
    tts_mounts.TTS_ROOT = layout["tts"]
    _sandbox_config(config_path)
    seed_registry.LOCAL_BAD_PATH = layout["base"] / "bad_seeds.local.json"
    seed_registry.SHIPPED_BAD_PATH = layout["base"] / "bad_seeds.json"
    try:
        result = migration.migrate(layout["book"], projects_root=root,
                                   vault_path=layout["vault"], data_dir=layout["data"],
                                   restart=False)
        result["config"] = json.loads(config_path.read_text(encoding="utf-8"))
        result["local_bad"] = seed_registry.LOCAL_BAD_PATH
        return result
    finally:
        (tts_mounts.TTS_ROOT, projects.CONFIG_PATH, seed_registry.LOCAL_BAD_PATH,
         seed_registry.SHIPPED_BAD_PATH) = saved


def test_migration_puts_notes_in_the_books_own_folder():
    """vault.default_vault() returns the PROJECT, and vault.book_dir() its
    LLM_Data/ -- that has to be the real script directory or every reader
    looks in the wrong place."""
    layout = _legacy_layout()
    project = Path(_migrate(layout)["project_dir"])
    book = projects.llm_dir(project, layout["book"])
    assert book == project / "Data" / "LLM_Data"
    assert (book / "characters.json").is_file()
    assert (book / "script" / "Chapter 1.json").is_file()
    assert (book / "Characters").is_dir()
    assert not (layout["vault"] / layout["book"]).exists(), "the source was left behind"


def test_migration_moves_only_this_book_out_of_the_shared_trees():
    layout = _legacy_layout()
    result = _migrate(layout)
    project = Path(result["project_dir"])
    assert (projects.voices_dir(project) / layout["book"] / "main_characters" / "Jax" / "neutral.wav").is_file()
    assert (projects.audio_dir(project) / "narration" / layout["book"] / "Chapter 1" / "0000.wav").is_file()
    # The sibling book stayed behind, in the displaced folder, untouched.
    assert (Path(result["displaced"]["voices"]) / "Another Book" / "x.wav").is_file()
    assert (Path(result["displaced"]["audio"]) / "narration" / "Another Book").is_dir()


def test_migration_takes_the_book_files_and_leaves_the_neighbours():
    layout = _legacy_layout()
    project = Path(_migrate(layout)["project_dir"])
    book_dir = projects.source_dir(project, layout["book"])
    assert book_dir == project / "Data" / "Source_Data"
    assert (book_dir / f"{layout['book']}.txt").is_file()
    assert (book_dir / f"{layout['book']}.chapters.json").is_file()
    assert (book_dir / "_uploads" / f"{layout['book']}.epub").is_file()
    assert (layout["data"] / "Another Book.txt").is_file()
    assert (layout["data"] / "_uploads" / "Another Book.epub").is_file()


def test_migration_leaves_working_symlinks_behind():
    layout = _legacy_layout()
    project = Path(_migrate(layout)["project_dir"])
    voices, output = layout["tts"] / "voices", layout["tts"] / "output"
    assert voices.is_symlink() and output.is_symlink()
    assert (voices / layout["book"] / "main_characters" / "Jax" / "neutral.wav").is_file()
    assert Path(os.readlink(voices)).resolve() == projects.voices_dir(project).resolve()


def test_migration_splits_the_seed_registry_by_scope():
    """Bad seeds describe the model and are kept for every future project.
    Used seeds are this cast's, and a sibling book's claims must not follow
    this project around."""
    layout = _legacy_layout()
    result = _migrate(layout)
    project = Path(result["project_dir"])
    assert projects.used_seeds(project) == {"1009": [f"{layout['book']}/main_characters/Jax/neutral"]}
    local = json.loads(Path(result["local_bad"]).read_text(encoding="utf-8"))
    assert local["seeds"]["9110"]["reason"] == "always male"
    assert "1009" not in local["seeds"]


def test_migration_loads_the_project_it_just_made():
    layout = _legacy_layout()
    result = _migrate(layout)
    assert result["config"]["current_project"] == result["project_dir"]
    assert result["config"]["book_name"] == layout["book"]


def test_migration_refuses_when_the_destination_is_already_a_project():
    layout = _legacy_layout()
    root = layout["base"] / "projects"
    projects.create(root, layout["book"])
    try:
        _migrate(layout, root=root)
    except RuntimeError as e:
        assert "already a project" in str(e), e
        return
    raise AssertionError("migrating onto an existing project should refuse")


def test_a_moved_pack_keeps_its_reference_sidecar():
    """The trap. `_already_registered` decides a pack is registered by the
    presence of these files, so a move that drops them leaves every check
    reporting a complete pack the server cannot serve -- and narration then
    fails on every line of that character with nothing saying why."""
    layout = _legacy_layout()
    project = Path(_migrate(layout)["project_dir"])
    clip = projects.voices_dir(project) / layout["book"] / "main_characters" / "Jax"
    assert (clip / "neutral.wav").is_file()
    assert (clip / "neutral.reference.txt").read_text(encoding="utf-8") == "hello"


def test_the_dry_run_reports_what_the_migration_would_move():
    layout = _legacy_layout()
    saved = tts_mounts.TTS_ROOT
    tts_mounts.TTS_ROOT = layout["tts"]
    try:
        preview = migration.plan(layout["book"], projects_root=layout["base"] / "projects",
                                 vault_path=layout["vault"], data_dir=layout["data"])
    finally:
        tts_mounts.TTS_ROOT = saved
    assert preview["problems"] == [], preview["problems"]
    assert {m["what"] for m in preview["moves"]} == {"notes", "voices", "audio", "book"}
    assert preview["total_bytes"] > 0


def test_the_tts_roots_all_follow_one_override():
    """#11's sharpest case: AUDIOBOOK_TTS_VOICES used to move the seed
    registry and the archetype overrides but NOT the voices tree they
    describe, so the registry that exists to stop two characters sharing a
    seed ended up describing a directory it was not pointing at.

    Imported fresh under the override rather than reloaded in place, because
    these are module constants read at import time."""
    import os
    import subprocess
    import sys as _sys
    root = _tmp()
    env = {**os.environ,
           "AUDIOBOOK_TTS_VOICES": str(root / "v"),
           "AUDIOBOOK_TTS_OUTPUT": str(root / "o")}
    script = (
        "import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n"
        "import voice_paths, seed_registry, generic_cast, narration, series_migration\n"
        "print(voice_paths.VOICES_ROOT)\n"
        "print(seed_registry.LEGACY_REGISTRY_PATH.parent)\n"
        "print(generic_cast._OVERRIDES_PATH.parent)\n"
        "print(narration._OUTPUT_ROOT)\n"
        "print(series_migration.NARRATION_OUTPUT_ROOT)\n"
    ) % (str(ROOT / "lib"), str(ROOT / "web"))
    out = subprocess.run([_sys.executable, "-c", script], env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    voices, registry, overrides, narration_out, series_out = out.stdout.strip().splitlines()
    assert voices == registry == overrides == str(root / "v"), out.stdout
    # ...and the two narration roots that must never disagree.
    assert narration_out == series_out == str(root / "o" / "narration"), out.stdout


# -- archive -----------------------------------------------------------------

def _wav(path: Path, seed: int = 1) -> None:
    """A real, decodable wav -- 24 kHz mono pcm_s16le, same as everything the
    pipeline writes. Built by hand so the tests need no audio dependency."""
    import math
    import struct
    import wave
    path.parent.mkdir(parents=True, exist_ok=True)
    # 10 seconds. Deliberately not a token 0.1s clip: FLAC writes a
    # STREAMINFO block and ffmpeg adds a tag, and on a few hundred bytes of
    # payload that overhead is larger than the audio -- so a too-short fixture
    # "proves" FLAC makes files bigger. Real clips run 1-20 seconds.
    frames = b"".join(struct.pack("<h", int(12000 * math.sin((i + seed) / (6.0 + seed))))
                      for i in range(240000))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(frames)


def _pcm(path: Path) -> bytes:
    import wave
    with wave.open(str(path), "rb") as w:
        return w.readframes(w.getnframes())


def _project_with_audio() -> Path:
    root = _tmp()
    project = projects.create(root, "Archivable")
    (project / "characters.json").write_text('[{"name": "Jax"}]', encoding="utf-8")
    clips = projects.voices_dir(project) / "main_characters" / "Jax"
    _wav(clips / "neutral.wav", seed=1)
    (clips / "neutral.reference.txt").write_text("hello there", encoding="utf-8")
    _wav(projects.audio_dir(project) / "narration" / "Chapter 1" / "0000.wav", seed=2)
    projects.mark_seed_used(project, 1009, "Jax")
    return project


def test_the_archive_round_trips_the_whole_project():
    project = _project_with_audio()
    out = _tmp()
    archive.archive(project, out / "Archivable.tar", workers=2)
    restored_root = _tmp()
    result = archive.restore(out / "Archivable.tar", restored_root, workers=2)
    restored = Path(result["project_dir"])
    assert projects.is_project(restored)
    assert projects.load(restored)["used_seeds"] == {"1009": ["Jax"]}
    assert (restored / "characters.json").read_text(encoding="utf-8") == '[{"name": "Jax"}]'


def test_flac_conversion_is_lossless():
    """Compared on DECODED PCM, not file hashes: a re-encoded wav has a
    different header and byte-identical audio, so hashing the files would
    fail a round trip that is actually perfect."""
    project = _project_with_audio()
    original = _pcm(projects.voices_dir(project) / "main_characters" / "Jax" / "neutral.wav")
    out, restored_root = _tmp(), _tmp()
    archive.archive(project, out / "a.tar", workers=2)
    restored = Path(archive.restore(out / "a.tar", restored_root, workers=2)["project_dir"])
    after = _pcm(projects.voices_dir(restored) / "main_characters" / "Jax" / "neutral.wav")
    assert after == original, f"{len(after)} bytes back from {len(original)}"


def test_audio_comes_back_as_wav_and_no_flac_is_left_behind():
    project = _project_with_audio()
    out, restored_root = _tmp(), _tmp()
    archive.archive(project, out / "a.tar", workers=2)
    restored = Path(archive.restore(out / "a.tar", restored_root, workers=2)["project_dir"])
    assert list(restored.rglob("*.flac")) == []
    assert len(list(restored.rglob("*.wav"))) == 2
    assert not (restored / archive.MANIFEST_NAME).exists()


def test_the_reference_sidecars_survive_the_round_trip():
    """The trap: a pack is treated as registered when these exist. They are
    what the restored project needs beside each wav under the TTS mount."""
    project = _project_with_audio()
    out, restored_root = _tmp(), _tmp()
    archive.archive(project, out / "a.tar", workers=2)
    restored = Path(archive.restore(out / "a.tar", restored_root, workers=2)["project_dir"])
    sidecar = projects.voices_dir(restored) / "main_characters" / "Jax" / "neutral.reference.txt"
    assert sidecar.is_file() and sidecar.read_text(encoding="utf-8") == "hello there"


def test_the_audio_is_stored_compressed_inside_the_archive():
    """Compared member by member, not archive against project: tar pads every
    entry to 512 bytes and ends with 10 KB of zeros, which swamps a handful of
    toy files. The saving being measured is per clip, and that is what scales
    to the 28,800 of them a real project holds."""
    import tarfile
    project = _project_with_audio()
    out = _tmp()
    result = archive.archive(project, out / "a.tar", workers=2)
    assert result["clips"] == 2
    stored = {}
    with tarfile.open(out / "a.tar") as tar:
        for member in tar.getmembers():
            if member.name.endswith(".flac"):
                stored[Path(member.name).name] = member.size
    assert len(stored) == 2, stored
    for path in project.rglob("*.wav"):
        flac = stored[path.with_suffix(".flac").name]
        assert flac < path.stat().st_size, f"{path.name}: {flac} >= {path.stat().st_size}"


def test_restore_refuses_to_unpack_over_an_existing_project():
    project = _project_with_audio()
    out, restored_root = _tmp(), _tmp()
    archive.archive(project, out / "a.tar", workers=2)
    archive.restore(out / "a.tar", restored_root, workers=2)
    try:
        archive.restore(out / "a.tar", restored_root, workers=2)
    except FileExistsError:
        return
    raise AssertionError("unpacking over live work should refuse")


def test_the_archive_must_be_written_outside_the_project():
    project = _project_with_audio()
    try:
        archive.archive(project, project / "self.tar", workers=2)
    except ValueError:
        return
    raise AssertionError("an archive inside the project would be archived into the next one")


def test_names_with_spaces_and_apostrophes_survive_the_round_trip():
    """Every real project has them -- "Brightblade-Jez Cajiao", a character
    called "Yen'ma Rultahir". ffmpeg is invoked with an argument list rather
    than a shell string precisely so these need no quoting, and this is what
    would catch a regression back to a shell call."""
    root = _tmp()
    project = projects.create(root, "Brightblade-Jez Cajiao")
    clips = projects.voices_dir(project) / "main_characters" / "Yen\u2019ma Rultahir"
    _wav(clips / "neutral.wav", seed=3)
    (clips / "neutral.reference.txt").write_text("test", encoding="utf-8")
    out, restored_root = _tmp(), _tmp()
    archive.archive(project, out / "b.tar", workers=2)
    restored = Path(archive.restore(out / "b.tar", restored_root, workers=2)["project_dir"])
    assert restored.name == "Brightblade-Jez Cajiao"
    back = projects.voices_dir(restored) / "main_characters" / "Yen\u2019ma Rultahir" / "neutral.wav"
    assert back.is_file(), sorted(p.name for p in restored.rglob("*"))
    assert _pcm(back) == _pcm(clips / "neutral.wav")


def test_a_member_pointing_outside_the_folder_is_dropped():
    """A tar can name anything. `filter="data"` refuses traversal; this
    refuses an archive that simply writes somewhere else."""
    import tarfile
    inside = tarfile.TarInfo("Archivable/notes.txt")
    outside = tarfile.TarInfo("somewhere-else/notes.txt")
    assert archive._safe_member(inside, "Archivable")
    assert not archive._safe_member(outside, "Archivable")


def test_the_stack_folder_is_a_setting_with_no_built_in_path():
    """It used to default to one machine's /mnt/SteamSSD/ai-tts, which on any
    other machine named nothing -- and the app then tried to run compose there.
    Now: AUDIOBOOK_TTS_ROOT, then tts_root in web/config.json, else none."""
    cfg = _tmp() / "config.json"
    saved_cfg, saved_env = projects.CONFIG_PATH, os.environ.pop("AUDIOBOOK_TTS_ROOT", None)
    projects.CONFIG_PATH = cfg
    try:
        assert projects.stack_root() is None
        cfg.write_text(json.dumps({"tts_root": "/srv/stack"}))
        assert projects.stack_root() == Path("/srv/stack")
        os.environ["AUDIOBOOK_TTS_ROOT"] = "/opt/other"
        assert projects.stack_root() == Path("/opt/other")
    finally:
        projects.CONFIG_PATH = saved_cfg
        os.environ.pop("AUDIOBOOK_TTS_ROOT", None)
        if saved_env is not None:
            os.environ["AUDIOBOOK_TTS_ROOT"] = saved_env


def test_with_no_stack_a_project_load_prepares_folders_and_touches_no_container():
    """An install that manages no stack (a fresh one, or one whose servers run
    elsewhere) must still load a project: its backend folders are made, no
    link, no compose. A container operation asked of it says why it cannot."""
    project = projects.create(_tmp(), "A Book")
    saved_root, saved_compose = tts_mounts.TTS_ROOT, tts_mounts._compose
    calls = []
    tts_mounts.TTS_ROOT = None
    tts_mounts._compose = lambda *a, **k: calls.append(a)
    try:
        assert tts_mounts.switch_to(project) == {}
        assert calls == []
        for backend in projects.BACKENDS:
            assert projects.voices_dir(project, backend).is_dir()
            assert projects.audio_dir(project, backend).is_dir()
        assert tts_mounts.project_containers() == []
        assert tts_mounts.current_targets() == {}
        tts_mounts._compose = saved_compose
        try:
            tts_mounts.start_services(["qwen3-tts"])
        except tts_mounts.NoStackError as e:
            assert "manages no model-server stack" in str(e)
        else:
            raise AssertionError("compose was run with no stack folder")
    finally:
        tts_mounts.TTS_ROOT, tts_mounts._compose = saved_root, saved_compose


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

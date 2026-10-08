"""The model servers serve every project of the books folder, each request
naming its own -- so switching projects needs no container restart.

    .venv/bin/python tests/test_server_projects.py

Two halves. The servers' shared helper (servers/*/server/project_roots.py)
turns a request's `project` into that project's Voices/ and Clips/ and refuses
anything else; it is plain Python, so it is tested here without torch. The
app's three clients (lib/tts.py, seed_vc.py, breeze_tts.py) put the loaded
project into every request, and map a returned clip back through `rel`.
"""
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import breeze_tts   # noqa: E402
import projects     # noqa: E402
import seed_vc      # noqa: E402
import tts          # noqa: E402

SERVERS = ("qwen3-tts", "seed-vc", "breeze-tts")


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _load_helper(projects_dir):
    """A fresh copy of the helper, as a server started with PROJECTS_DIR."""
    saved = os.environ.get("PROJECTS_DIR")
    os.environ.pop("PROJECTS_DIR", None)
    if projects_dir is not None:
        os.environ["PROJECTS_DIR"] = str(projects_dir)
    try:
        spec = importlib.util.spec_from_file_location(
            "project_roots", ROOT / "servers" / "qwen3-tts" / "server" / "project_roots.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        os.environ.pop("PROJECTS_DIR", None)
        if saved is not None:
            os.environ["PROJECTS_DIR"] = saved


def _refused(fn, *args, contains=""):
    try:
        fn(*args)
    except ValueError as e:
        assert contains in str(e), str(e)
        return
    raise AssertionError(f"{args} was served")


def test_the_three_servers_carry_the_same_helper():
    """Each server is its own build context, so the helper is copied, not
    shared -- a fix made to one copy must reach all three."""
    digests = {s: hashlib.sha256((ROOT / "servers" / s / "server" / "project_roots.py").read_bytes()).hexdigest()
               for s in SERVERS}
    assert len(set(digests.values())) == 1, digests


def test_a_named_project_gets_its_own_folders_and_nothing_else_is_served():
    books = _tmp()
    project = projects.create(books, "Book One")
    helper = _load_helper(books)
    voices, output = Path("/voices"), Path("/output")

    assert helper.roots(None, "Qwen", voices, output) == (voices, output), "no project: the fixed mounts"
    got = helper.roots("Book One", "Breeze2", voices, output)
    assert got == (projects.voices_dir(project, "breeze").resolve(), projects.audio_dir(project, "breeze").resolve())
    got = helper.roots("Book One", "Qwen", voices, output)
    assert got == (projects.voices_dir(project, "qwen").resolve(), projects.audio_dir(project, "qwen").resolve())

    _refused(helper.roots, "../elsewhere", "Qwen", voices, output, contains="outside the projects folder")
    _refused(helper.roots, ".", "Qwen", voices, output, contains="outside the projects folder")
    (books / "Loose Folder").mkdir()
    _refused(helper.roots, "Loose Folder", "Qwen", voices, output, contains="not a project")
    old = books / "Old Book"
    (old / "qwen" / "voices").mkdir(parents=True)
    (old / "Old Book.absp").write_text("{}")
    _refused(helper.roots, "Old Book", "Qwen", voices, output, contains="book layout")

    unmounted = _load_helper(None)
    _refused(unmounted.roots, "Book One", "Qwen", voices, output, contains="PROJECTS_DIR")
    assert unmounted.roots(None, "Qwen", voices, output) == (voices, output)


def test_a_returned_clip_is_named_relative_to_the_output_folder():
    helper = _load_helper(None)
    root = _tmp()
    assert helper.relative(root / "narration" / "B" / "1" / "0000.wav", root) == "narration/B/1/0000.wav"
    assert seed_vc.clip_rel({"path": "/x/whatever.wav", "rel": "_batch/a_0000.wav"}) == "_batch/a_0000.wav"
    assert seed_vc.clip_rel({"path": "/output/_batch/a_0000.wav"}) == "_batch/a_0000.wav", "an older server"


class _Recorder:
    def __init__(self):
        self.calls = []

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls.append(("post", url, json))
        return _Response({"clips": [], "voices": []})

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append(("get", url, params))
        return _Response({"voices": []})


class _Response:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body

    def raise_for_status(self):
        pass


def test_every_request_names_the_loaded_project():
    books = _tmp()
    project = projects.create(books, "Book One")
    saved_env = {k: os.environ.get(k) for k in ("AUDIOBOOK_PROJECT", "AUDIOBOOK_PROJECTS_ROOT")}
    recorder = _Recorder()
    saved_httpx = (tts.httpx.post, tts.httpx.get)
    tts.httpx.post, tts.httpx.get = recorder.post, recorder.get   # one httpx module, shared by all three
    try:
        os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(books)
        os.environ["AUDIOBOOK_PROJECT"] = str(project)
        assert projects.server_project() == "Book One"
        tts.synthesize("Hello.", voice="B/main_characters/Jax/neutral", output_path="x", base_url="http://q")
        tts.list_voices(base_url="http://q")
        breeze_tts.synthesize_items([{"text": "Hi.", "voice": "v"}], base_url="http://b")
        breeze_tts.list_voices(base_url="http://b")
        seed_vc.convert_batch(sources=["a.wav"], target="t.wav", output_path="o", base_url="http://s")
        for kind, url, body in recorder.calls:
            assert (body or {}).get("project") == "Book One", (kind, url, body)

        # Outside the projects root, or nothing loaded: no `project`, so the
        # server uses its fixed mounts as it always did.
        recorder.calls.clear()
        os.environ["AUDIOBOOK_PROJECTS_ROOT"] = str(_tmp())
        tts.list_voices(base_url="http://q")
        breeze_tts.synthesize_items([{"text": "Hi.", "voice": "v"}], base_url="http://b")
        for kind, url, body in recorder.calls:
            assert "project" not in (body or {}), (kind, url, body)
    finally:
        tts.httpx.post, tts.httpx.get = saved_httpx
        for k, v in saved_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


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

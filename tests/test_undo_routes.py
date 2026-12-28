"""Undo and redo: the app's requests and jobs (web/undo_steps.py).

    .venv/bin/python tests/test_undo_routes.py

A throwaway state folder and project; no model server is asked for anything.
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = tempfile.TemporaryDirectory()
os.environ["AUDIOBOOK_STATE_DIR"] = str(Path(_tmp.name) / "state")
os.environ["AUDIOBOOK_PROJECT"] = "/nonexistent-project"
for var in ("AUDIOBOOK_PASSWORD", "AUDIOBOOK_LINK_TOKEN", "AUDIOBOOK_READ_ONLY", "AUDIOBOOK_START_MODEL_SERVERS"):
    os.environ.pop(var, None)
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

from fastapi.testclient import TestClient  # noqa: E402

import config  # noqa: E402
import jobs  # noqa: E402
import projects  # noqa: E402
import server  # noqa: E402
import undo  # noqa: E402
import undo_steps  # noqa: E402

jobs._release_gpu_when_idle = lambda: None        # it talks to the real servers
client = TestClient(server.app, base_url="http://127.0.0.1:8000")

CAST = [{"name": n, "aliases": [], "chapters_present": ["Chapter 1"], "sex": "male", "age": "adult"}
        for n in ("Ann", "Bob", "Cid")]


def fresh() -> Path:
    undo.clear()
    p = Path(projects.create(Path(tempfile.mkdtemp(dir=_tmp.name)), "Demo"))
    os.environ["AUDIOBOOK_PROJECT"] = str(p)
    config.set_book("Demo")
    (projects.llm_dir(p, "Demo") / "characters.json").write_text(json.dumps(CAST))
    projects.source_dir(p, "Demo").joinpath("Demo.txt").write_text("Chapter 1\n\nHello.")
    return p


def cast(p):
    return json.loads((projects.llm_dir(p, "Demo") / "characters.json").read_text())


def history():
    r = client.get("/api/undo")
    assert r.status_code == 200, r.text
    return r.json()


def test_every_changing_route_is_a_step_or_says_why_not():
    routes = {(m, r.path) for r in server.app.routes for m in getattr(r, "methods", None) or ()
              if m in ("POST", "PUT", "PATCH", "DELETE")}
    steps, others = set(undo_steps.STEPS), set(undo_steps.NOT_STEPS)
    assert not routes - steps - others, f"in neither table of web/undo_steps.py: {sorted(routes - steps - others)}"
    assert not (steps | others) - routes, f"no such route any more: {sorted((steps | others) - routes)}"
    assert not steps & others, sorted(steps & others)


def test_card_edits_and_a_merge_go_back():
    p = fresh()
    before = cast(p)
    assert client.patch("/api/characters/0", json={"sex": "female"}).status_code == 200
    r = client.post("/api/characters/merge", json={"indices": [1, 2], "merged": {**CAST[1], "aliases": ["Cid"]}})
    assert r.status_code == 200, r.text
    assert len(cast(p)) == 2
    h = history()
    assert [s["label"] for s in h["steps"]] == ["Edit Ann", "Merge Cid into Bob"], h
    r = client.post("/api/undo", json={"position": 1, "step": h["steps"][1]["id"]})
    assert r.status_code == 200 and r.json()["position"] == 1, r.text
    assert [c["name"] for c in cast(p)] == ["Ann", "Bob", "Cid"] and cast(p)[0]["sex"] == "female"
    client.post("/api/undo", json={"position": 0})
    assert cast(p) == before
    client.post("/api/undo", json={"position": 2})
    assert len(cast(p)) == 2


def test_a_refused_request_and_a_look_are_no_step():
    fresh()
    assert client.patch("/api/characters/99", json={}).status_code == 404
    client.get("/api/characters")
    assert history()["steps"] == []


def run_job(p, fn, kind="enrich"):
    """`fn(path)` as the job of POST /api/characters/enrich."""
    path = projects.llm_dir(p, "Demo") / "characters.json"
    def job(progress_callback=None, cancel_event=None):
        return fn(path, cancel_event)
    real = server.enrich_characters
    route = next(r for r in server.app.routes if getattr(r, "path", "") == "/api/characters/enrich")
    saved, route.dependant.call = route.dependant.call, lambda **_: {"job_id": server._start_job(job, "Demo", kind)}
    try:
        r = client.post("/api/characters/enrich")
    finally:
        route.dependant.call = saved
    assert real is server.enrich_characters
    return r


def wait(job_id):
    for _ in range(200):
        if jobs.get(job_id).status != "running":
            return
        time.sleep(0.02)
    raise AssertionError("the job never ended")


def test_a_whole_job_is_one_step_even_a_failed_one():
    p = fresh()
    before = cast(p)

    def work(path, _):
        for n in range(3):
            path.write_text(json.dumps([{"name": f"X{n}"}]))
        raise RuntimeError("the model stopped answering")
    saved, server.errlog.record = server.errlog.record, lambda *a, **k: None
    try:
        r = run_job(p, work)
        assert r.status_code == 200, r.text
        wait(r.json()["job_id"])
    finally:
        server.errlog.record = saved
    h = history()
    assert [s["label"] for s in h["steps"]] == ["Enrich voice profiles"], h
    client.post("/api/undo", json={"position": 0})
    assert cast(p) == before


def test_no_undo_while_a_job_runs_and_an_edit_meanwhile_is_its_own_step():
    p = fresh()
    client.patch("/api/characters/0", json={"sex": "female"})
    go, started = threading.Event(), threading.Event()

    def work(path, _):
        started.set()
        go.wait(5)
        (path.parent / "pacing.json").write_text("{}")
    r = run_job(p, work)
    started.wait(5)
    try:
        assert client.post("/api/undo", json={"position": 0}).status_code == 409
        assert client.patch("/api/characters/1", json={"sex": "female"}).status_code == 200
    finally:
        go.set()
    wait(r.json()["job_id"])
    assert [s["label"] for s in history()["steps"]] == ["Edit Ann", "Edit Bob", "Enrich voice profiles"]


def test_a_job_that_never_starts_leaves_nothing_open():
    p = fresh()
    client.patch("/api/characters/0", json={"sex": "female"})
    with jobs.hold_book("Demo", "something else"):
        done = []
        t = threading.Thread(target=lambda: done.append(run_job(p, lambda *_: None).status_code))
        t.start()
        t.join()
        assert done == [409], done
    assert client.post("/api/undo", json={"position": 0}).status_code == 200


def test_an_older_voice_asks_first_and_then_blocks_narration():
    p = fresh()
    projects.save(p, {"audio_backend": "breeze"})
    voice = projects.voices_dir(p, "breeze") / "Demo" / "main_characters" / "Ann"
    voice.mkdir(parents=True)
    (voice / "neutral.wav").write_text("0")
    for n in range(1, 5):
        undo.before(p)
        (voice / "neutral.wav").write_text(str(n))
        undo.after(p, f"Generate {n}")
    r = client.post("/api/undo", json={"position": 0})
    assert r.json() == {"needs_voices": ["Ann"]}, r.text
    assert (voice / "neutral.wav").read_text() == "4"
    r = client.post("/api/undo", json={"position": 0, "accept_lost_voices": True})
    assert r.json()["lost_voices"] == ["Ann"], r.text
    status = server.voice_generation.neutral_voice_status("Demo", "main_characters", {"name": "Ann"})
    assert status["outdated"] and status["undone"], status
    try:
        server._start_job(lambda **_: None, "Demo", "narration_batch")
    except server.HTTPException as e:
        assert e.status_code == 409 and "Ann" in e.detail and "after an undo" in e.detail, e.detail
    else:
        raise AssertionError("narration started with the wrong voice")
    (voice / "neutral.wav").write_text("made again")
    assert not server.voice_generation.neutral_voice_status("Demo", "main_characters", {"name": "Ann"})["outdated"]


def test_generate_missing_makes_a_marked_voice_from_what_was_restored():
    """The description may have been typed on the card: the cast does not have it."""
    p = fresh()
    projects.save(p, {"audio_backend": "breeze"})
    vg = server.voice_generation
    path = projects.llm_dir(p, "Demo") / "characters.json"
    path.write_text(json.dumps([{**c, "breeze": {"design": f"{c['name']}'s design", "seed": 5}} for c in CAST[:2]]))
    folder = projects.voices_dir(p, "breeze") / "Demo" / "main_characters"
    typed = {"backend": "breeze", "design_version": vg.breeze_casting.CURRENT_VERSION, "seed": 7, "cfg_scale": 3.0,
             "server": "http://b", "text": "Hello.", "instruct": "An Australian accent."}
    (folder / "Ann").mkdir(parents=True)
    (folder / "Ann" / "neutral.wav").write_text("0")
    (folder / "Ann" / "neutral.meta.json").write_text(json.dumps(typed))
    for n in range(1, 5):
        undo.before(p)
        (folder / "Ann" / "neutral.wav").write_text(str(n))
        undo.after(p, f"Generate {n}")
    client.post("/api/undo", json={"position": 0, "accept_lost_voices": True})
    asked, saved = {}, (vg.generate_neutral_voice, vg.breeze_tts.available_servers)
    vg.generate_neutral_voice = lambda c, _all, **k: asked.update({c["name"]: k}) or {"seed": k["seed"]}
    vg.breeze_tts.available_servers = lambda *a, **k: ["http://a"]
    try:
        vg.generate_all_neutral_voices(path, book_name="Demo")
    finally:
        vg.generate_neutral_voice, vg.breeze_tts.available_servers = saved
    ann, bob = asked["Ann"], asked["Bob"]
    assert (ann["instruct"], ann["seed"], ann["cfg_scale"], ann["base_url"], ann["text"]) == \
        ("An Australian accent.", 7, 3.0, "http://b", "Hello."), ann
    assert "instruct" not in bob and bob["base_url"] == "http://a", bob


def test_the_server_clears_it_when_it_starts_and_stops():
    p = fresh()
    client.patch("/api/characters/0", json={"sex": "female"})
    with TestClient(server.app, base_url="http://127.0.0.1:8000") as c:
        assert c.get("/api/undo").json()["steps"] == []
        c.patch("/api/characters/0", json={"sex": "male"})
        assert len(c.get("/api/undo").json()["steps"]) == 1
    assert not list(undo.ROOT.iterdir()) and p.is_dir()


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except Exception as e:
            failures += 1
            import traceback
            print(f"  FAIL {name}: {type(e).__name__}: {e}\n{traceback.format_exc()[-900:]}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    _tmp.cleanup()
    sys.exit(1 if failures else 0)

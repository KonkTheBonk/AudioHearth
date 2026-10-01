"""The per-project LLM Setup (lib/llm_setup.py): how many workers each card
runs and the one context size they share, written as each card's preset.

What has to hold:

  * A rendered preset keeps every setting of the starting file and changes only
    `parallel` and `ctx-size` -- the user's draft model, cache types and device
    pin are not the setup's to touch.
  * Rendering is deterministic, so applying an unchanged setup restarts nothing.
  * Reset points the active link back at the untouched starting file.
  * A card taken out of the setup is disabled in the pool, not deleted.
  * The manifest's `llm` section is REPLACED on save: Reset saves {}, and a
    merge would keep the old setup alive.
  * The VRAM estimate reproduces the loads it was fitted on.

Nothing here starts or stops a container: everything runs in a temp folder
with endpoints stubbed.
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import llm_setup  # noqa: E402
import projects  # noqa: E402

MODEL = "Gemma 4 12B QAT - Audiobook"
BASE = """; hand-kept notes the setup must never rewrite
[{model}]
device = {device}
m = /models/gemma.gguf
n-gpu-layers = 99
spec-type = draft-mtp
spec-draft-model = /models/mtp.gguf
ctx-size = 300000
parallel = 5
cache-type-k = q8_0
"""


class _Sandbox:
    """A throwaway ai-tts/llm with both starting files, and endpoints.json
    replaced by a list in memory."""

    def __init__(self, model_r9700=MODEL):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "presets-4070.ini").write_text(BASE.format(model=MODEL, device="CUDA0"))
        (self.root / "presets-r9700.ini").write_text(BASE.format(model=model_r9700, device="ROCm0"))
        self.backends = [{"base_url": "http://127.0.0.1:8092/v1", "enabled": True, "label": "a"},
                         {"base_url": "http://elsewhere:1234/v1", "enabled": True, "label": "kept"}]

    def __enter__(self):
        self.saved = (llm_setup.LLM_DIR, llm_setup.CUSTOM_DIR,
                      llm_setup.endpoints.backends, llm_setup.endpoints.set_backends)
        llm_setup.LLM_DIR, llm_setup.CUSTOM_DIR = self.root, self.root / "custom"
        llm_setup.endpoints.backends = lambda service: [dict(b) for b in self.backends]
        llm_setup.endpoints.set_backends = lambda service, entries: setattr(self, "backends", entries)
        return self

    def __exit__(self, *exc):
        (llm_setup.LLM_DIR, llm_setup.CUSTOM_DIR,
         llm_setup.endpoints.backends, llm_setup.endpoints.set_backends) = self.saved
        shutil.rmtree(self.root, ignore_errors=True)

    def link(self, card):
        return self.root / f"active-{card}.ini"


def _setup(nv=(True, 3), amd=(True, 10), ctx=90_000):
    return llm_setup.validate({"ctx_per_worker": ctx, "cards": {
        "llm-4070": {"enabled": nv[0], "workers": nv[1]},
        "llm-r9700": {"enabled": amd[0], "workers": amd[1]}}})


def test_starting_files_describe_the_starting_setup():
    with _Sandbox():
        base = llm_setup.base_setup()
        assert base["ctx_per_worker"] == 60_000
        assert base["cards"]["llm-4070"] == {"enabled": True, "workers": 5}
        assert llm_setup.model_id() == MODEL


def test_render_changes_only_workers_and_context():
    with _Sandbox():
        text = llm_setup.render(llm_setup.card("llm-4070"), _setup())
        assert f"[{MODEL}]" in text
        assert "parallel = 3" in text and "ctx-size = 270000" in text, text
        for kept in ("device = CUDA0", "spec-draft-model = /models/mtp.gguf", "cache-type-k = q8_0"):
            assert kept in text, f"{kept!r} was dropped from the starting file"
        assert "parallel = 5" not in text and "ctx-size = 300000" not in text
        assert text == llm_setup.render(llm_setup.card("llm-4070"), _setup()), "must render the same bytes twice"


def test_write_points_the_cards_at_their_custom_files_and_back():
    with _Sandbox() as box:
        changed = llm_setup.write(_setup())
        assert sorted(changed) == ["llm-4070", "llm-r9700"]
        assert box.link("4070").resolve() == (box.root / "custom/presets-4070.ini").resolve()
        assert "parallel = 10" in box.link("r9700").read_text()

        assert llm_setup.write(_setup()) == [], "an unchanged setup must not restart anything"
        assert llm_setup.write(_setup(nv=(True, 4))) == ["llm-4070"], "only the card that changed"

        starting = (box.root / "presets-4070.ini").read_text()
        assert sorted(llm_setup.write(None)) == ["llm-4070", "llm-r9700"]
        assert box.link("4070").resolve() == (box.root / "presets-4070.ini").resolve()
        assert (box.root / "presets-4070.ini").read_text() == starting, "the starting file must never be rewritten"


def test_links_are_relative_so_the_containers_can_follow_them():
    with _Sandbox() as box:
        llm_setup.write(_setup())
        target = box.link("4070").readlink()
        assert not target.is_absolute(), f"{target} only resolves on the host, not under /presets"


def test_a_card_taken_out_is_disabled_in_the_pool_not_removed():
    with _Sandbox() as box:
        llm_setup.write(_setup(amd=(False, 10)))
        by_url = {b["base_url"]: b for b in box.backends}
        assert by_url["http://127.0.0.1:8092/v1"]["enabled"] is True
        assert by_url["http://127.0.0.1:8093/v1"]["enabled"] is False, "the R9700 must leave the pool"
        assert by_url["http://elsewhere:1234/v1"]["enabled"] is True, "entries the setup does not own stay as they were"
        llm_setup.write(None)
        assert all(b["enabled"] for b in box.backends), "Reset puts every card back"


def test_cards_serving_different_models_are_refused_before_anything_is_written():
    with _Sandbox(model_r9700="Something Else") as box:
        try:
            llm_setup.write(_setup())
        except llm_setup.SetupError as e:
            assert "same id" in str(e)
        else:
            raise AssertionError("two model ids cannot form one pool")
        assert not box.link("4070").exists(), "nothing may be written when the setup is refused"


def test_validation():
    for bad, why in ((dict(ctx=39_000), "below the floor"), (dict(ctx=300_000), "above the model's limit"),
                     (dict(nv=(True, 0)), "zero workers"), (dict(nv=(False, 3), amd=(False, 3)), "no card")):
        try:
            _setup(**bad)
        except llm_setup.SetupError:
            continue
        raise AssertionError(f"accepted a setup with {why}")
    try:
        llm_setup.validate({"ctx_per_worker": 60_000, "cards": {"llm-9999": {"enabled": True, "workers": 2}}})
    except llm_setup.SetupError:
        pass
    else:
        raise AssertionError("accepted an unknown card")
    assert _setup(nv=(False, 3))["cards"]["llm-4070"]["enabled"] is False


def test_estimate_reproduces_the_measured_loads():
    # (workers, ctx per worker, measured MiB), 2026-10-01
    measured = {"llm-4070": [(1, 40_000, 7794), (5, 60_000, 12035), (2, 120_000, 10656),
                             (6, 40_000, 11526), (3, 90_000, 11206)],
                "llm-r9700": [(1, 40_000, 7853), (5, 60_000, 12089), (2, 120_000, 10701),
                              (6, 40_000, 11576), (10, 60_000, 17035), (4, 128_000, 14541)]}
    for service, points in measured.items():
        c = llm_setup.card(service)
        for workers, ctx, mib in points:
            est = llm_setup.estimate_mib(c, workers, ctx)
            assert abs(est - mib) <= 60, f"{service} {workers}x{ctx}: estimated {est}, measured {mib}"


def test_manifest_llm_section_is_replaced_so_reset_clears_it():
    project = Path(tempfile.mkdtemp())
    try:
        (project / f"{project.name}{projects.MANIFEST_SUFFIX}").write_text("{}")
        projects.save(project, {"llm": {**_setup(), "measured": {"llm-4070": {"measured_mib": 11206}}}})
        assert llm_setup.stored(project)["cards"]["llm-r9700"]["workers"] == 10
        projects.save(project, {"llm": {}})
        assert llm_setup.stored(project) is None, "Reset must leave no setup behind"
        projects.save(project, {"llm": _setup(amd=(False, 2))})
        assert "measured" not in projects.load(project)["llm"], "a new setup must not inherit old measurements"
    finally:
        shutil.rmtree(project, ignore_errors=True)


def test_summary_counts_only_cards_in_the_setup():
    project = Path(tempfile.mkdtemp())
    try:
        (project / f"{project.name}{projects.MANIFEST_SUFFIX}").write_text("{}")
        projects.save(project, {"llm": _setup(nv=(False, 3), amd=(True, 10))})
        with _Sandbox():
            line = llm_setup.summary(project)
        assert "10 worker(s)" in line and "RTX" not in line, line
    finally:
        shutil.rmtree(project, ignore_errors=True)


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

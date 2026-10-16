"""Legacy update-channel migration uses the published channel, never a local planned release."""
# hardening-gate: isolated
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "servers" / "tools"))
import images

IMAGE = "sha256:" + "a" * 64
DIGEST = "sha256:" + "b" * 64


def test_bridge_copies_the_published_image_by_id_to_only_the_legacy_tag():
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        assert kwargs == {"check": True}
        if argv[1] == "push":
            Path(argv[argv.index("--digestfile") + 1]).write_text(DIGEST)
        return SimpleNamespace(stdout=IMAGE if argv[1] == "image" else "", returncode=0)
    with patch.object(images, "run", side_effect=run), \
         patch.object(images, "load", side_effect=AssertionError("must not publish unshipped local state")):
        assert images.bridge_channel() == f"{images.LEGACY_REGISTRY_REPO}@{DIGEST}"
    assert calls[0] == ["podman", "pull", "-q", "docker.io/konkthebonk/audiohearth:channel"]
    assert calls[1] == ["podman", "image", "inspect", "--format", "{{.Id}}", "docker.io/konkthebonk/audiohearth:channel"]
    assert calls[2][1] == "push" and calls[2][-2:] == [IMAGE, "docker://docker.io/konkthebonk/audiobook-studio:channel"]
    assert len(calls) == 3


def test_dry_run_has_no_engine_or_registry_side_effects():
    with patch.object(images, "run", side_effect=AssertionError("dry run touched engine")):
        assert images.bridge_channel(dry_run=True) is None


def test_pull_failure_or_ambiguous_image_id_cannot_publish_a_bridge():
    for answer in [subprocess.CalledProcessError(1, "fixture pull"), SimpleNamespace(stdout="ambiguous")]:
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch.object(images, "run", side_effect=run):
            try:
                images.bridge_channel()
            except (subprocess.CalledProcessError, SystemExit):
                pass
            else:
                raise AssertionError("invalid source succeeded")
        assert not any(argv[1] == "push" for argv in calls)


def test_push_failure_is_not_reported_as_a_published_bridge():
    def run(argv, **kwargs):
        if argv[1] == "push":
            raise subprocess.CalledProcessError(1, "fixture push")
        return SimpleNamespace(stdout=IMAGE)
    with patch.object(images, "run", side_effect=run):
        try:
            images.bridge_channel()
        except subprocess.CalledProcessError:
            pass
        else:
            raise AssertionError("failed push succeeded")


if __name__ == "__main__":
    tests = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"{len(tests)} channel bridge checks passed")

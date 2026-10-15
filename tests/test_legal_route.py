"""/legal offers the licences and the source of the running version (AGPL-3.0 s. 13).

    .venv/bin/python tests/test_legal_route.py

Both UIs link to /legal. In a release image Legal/ is the artifact's bundle
with SOURCE.tar.gz; in a checkout it is the repository's folder. Nothing
outside Legal/ may be served through it.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "web"))
# Discard deployment overrides before imports resolve paths/access settings.
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
_fixture = tempfile.TemporaryDirectory(prefix="studio-legal-")
os.environ.update({
    "AUDIOBOOK_STATE_DIR": _fixture.name,
    "AUDIOBOOK_PROJECT": str(Path(_fixture.name) / "no-project"),
    "AUDIOBOOK_PROJECTS_ROOT": str(Path(_fixture.name) / "projects"),
    "AUDIOBOOK_VAULT": str(Path(_fixture.name) / "vault"),
})

import server   # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(server.app)


def _bundle(tmp: Path) -> Path:
    """A release-style Legal/ bundle, plus a secret beside it."""
    legal = tmp / "Legal"
    (legal / "licenses").mkdir(parents=True)
    (legal / "README.md").write_text("# Licences and source\n")
    (legal / "SOURCE_CODE.md").write_text("commit abc\n")
    (legal / "licenses" / "AGPL-3.0.txt").write_text("GNU AFFERO GENERAL PUBLIC LICENSE\n")
    (legal / "SOURCE.tar.gz").write_bytes(b"\x1f\x8bfixture")
    (tmp / "secret.json").write_text('{"token": "x"}')
    (legal / "escape").symlink_to(tmp / "secret.json")
    return legal


def test_checkout_page_lists_the_repository_legal_folder():
    page = client.get("/legal")
    assert page.status_code == 200, page.text
    assert server.SOURCE_REPOSITORY in page.text
    assert "source checkout" in page.text
    assert 'href="/legal/README.md"' in page.text
    assert client.get("/legal/README.md").status_code == 200


def test_release_bundle_offers_this_versions_source_archive():
    with tempfile.TemporaryDirectory() as tmp:
        legal = _bundle(Path(tmp))
        saved, server.LEGAL_DIR = server.LEGAL_DIR, legal
        try:
            page = client.get("/legal").text
            assert 'href="/legal/SOURCE.tar.gz"' in page, page
            assert 'href="/legal/licenses/AGPL-3.0.txt"' in page, page
            archive = client.get("/legal/SOURCE.tar.gz")
            assert archive.status_code == 200
            assert "attachment" in archive.headers["content-disposition"]
            text = client.get("/legal/licenses/AGPL-3.0.txt")
            assert text.headers["content-type"].startswith("text/plain"), text.headers
        finally:
            server.LEGAL_DIR = saved


def test_nothing_outside_legal_is_served():
    with tempfile.TemporaryDirectory() as tmp:
        legal = _bundle(Path(tmp))
        saved, server.LEGAL_DIR = server.LEGAL_DIR, legal
        try:
            for path in ("/legal/escape", "/legal/%2e%2e/secret.json", "/legal/..%2Fsecret.json",
                         "/legal/licenses", "/legal/missing.txt"):
                response = client.get(path)
                assert response.status_code == 404, (path, response.status_code, response.text)
                assert "token" not in response.text, path
        finally:
            server.LEGAL_DIR = saved


def main():
    failures = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {e!r}")
    print(f"{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

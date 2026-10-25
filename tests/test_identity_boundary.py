"""H5: protected identity over ASGI and real fixture HTTP; no live services.

Run with the project's Python environment. Node is needed for the two real
desktop probe contract checks. All data is synthetic, all paths temporary.
"""
# hardening-gate: isolated
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "web"), str(ROOT / "lib")]
for key in list(os.environ):
    if key.startswith("AUDIOBOOK_"):
        del os.environ[key]
_fixture = tempfile.TemporaryDirectory(prefix="studio-identity-boundary-")
os.environ.update({
    "AUDIOBOOK_STATE_DIR": _fixture.name,
    "AUDIOBOOK_PROJECT": str(Path(_fixture.name) / "no-project"),
    "AUDIOBOOK_PROJECTS_ROOT": str(Path(_fixture.name) / "projects"),
    "AUDIOBOOK_VAULT": str(Path(_fixture.name) / "vault"),
})

import httpx
import uvicorn
import access
import server
from fastapi.testclient import TestClient

PASSWORD = "fixture-password"
TOKEN = "fixture-link-token"
BOOK = "Synthetic Private Book"
JOB = {"job_id": "synthetic-job", "kind": "narration", "book": BOOK}
ERROR = "/fixture/private/project: synthetic engine failure"


def basic(password=PASSWORD):
    encoded = base64.b64encode(f"reader:{password}".encode()).decode()
    return {"authorization": f"Basic {encoded}"}


@contextmanager
def protected(password=None, token=None, read_only=True):
    # Startup cannot bind models; operational data is only a fixture response.
    # Each case starts with no failed logins counted, and denials do not wait:
    # these cases deny on purpose, more often than the throttle allows (#36).
    with patch.multiple(access, PASSWORD=password, USERNAME="reader", LINK_TOKEN=token,
                        READ_ONLY=read_only, PUBLIC_HOST="shared.example", _failures={}, DENY_DELAY_S=0), \
            patch.multiple(server, START_MODEL_SERVERS=False, _stack_error=ERROR,
                           _stack_warning="Synthetic private warning"), \
            patch.object(server.jobs, "running", return_value=[JOB]), \
            patch.object(server.jobs, "exclusive_holder", return_value="synthetic switch"):
        yield


def assert_denied(response, password):
    assert response.status_code == (401 if password else 403), response.text
    if password:
        assert response.json() == {"detail": "Authentication required."}
        assert response.headers["www-authenticate"] == access.BASIC_REALM
    else:
        assert "This link is incomplete" in response.text
    for private in (BOOK, JOB["job_id"], ERROR, server.INSTANCE_ID,
                    '"pid"', '"jobs"', '"busy"', '"stack_error"', '"container"', '"version"'):
        assert private not in response.text, (private, response.text)


def assert_operational(response):
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["app"] == "audiobook-studio"
    assert body["pid"] == os.getpid()
    assert body["instance"] == server.INSTANCE_ID
    assert body["version"] and body["container"] == server.IN_CONTAINER
    assert body["jobs"] == [JOB]
    assert body["busy"] == "synthetic switch"
    assert body["stack_error"] == ERROR
    assert body["stack_warning"] == "Synthetic private warning"


def test_no_origin_or_spoofed_locality_bypasses_protection():
    headers = [
        {},
        {"origin": "http://localhost:8000"},
        {"x-forwarded-for": "127.0.0.1", "x-real-ip": "127.0.0.1",
         "cf-connecting-ip": "127.0.0.1", "forwarded": "for=127.0.0.1;host=localhost",
         "x-forwarded-host": "localhost", "x-forwarded-proto": "http"},
        {"authorization": f"Bearer {server.INSTANCE_ID}"},
        {"authorization": f"Bearer {os.getpid()}"},
        basic("wrong"),
        {"cookie": "ab_link=wrong"},
    ]
    for password, token in [(PASSWORD, None), (None, TOKEN), (PASSWORD, TOKEN)]:
        with protected(password, token), TestClient(server.app) as client:
            # A denial must not even read the operational job registry.
            with patch.object(server.jobs, "running", side_effect=AssertionError("identity ran before authentication")):
                for supplied in headers:
                    assert_denied(client.get("/api/identity", headers=supplied), password)
                assert_denied(client.get("/api/identity?k=wrong"), password)
                assert_denied(client.get("/api/identity/", follow_redirects=True), password)
                assert_denied(client.get("/api/jobs/active"), password)
                assert_denied(client.post("/api/model-servers/stop"), password)


def test_credentials_preserve_identity_and_read_only_access():
    for password, token in [(PASSWORD, None), (None, TOKEN)]:
        credential = basic() if password else {"cookie": f"ab_link={TOKEN}"}
        with protected(password, token), TestClient(server.app) as client:
            assert_operational(client.get("/api/identity", headers=credential))
            with patch.object(server.tts_mounts, "stop_all", side_effect=AssertionError("read-only mutation reached engine")):
                response = client.post("/api/model-servers/stop", headers=credential)
                assert response.status_code == 403
                assert response.json()["detail"] == access.READ_ONLY_MESSAGE


def test_secret_link_redirect_cookie_and_revocation():
    with protected(token=TOKEN), TestClient(server.app, base_url="https://shared.example") as client:
        response = client.get(f"/api/identity?k={TOKEN}&view=fixture", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/api/identity?view=fixture"
        assert TOKEN not in response.headers["location"]
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
        assert_operational(client.get(response.headers["location"]))
        with patch.object(access, "LINK_TOKEN", "rotated-fixture-token"):
            assert_denied(client.get("/api/identity"), None)


def test_either_configured_credential_is_sufficient():
    with protected(PASSWORD, TOKEN), TestClient(server.app) as client:
        assert_operational(client.get("/api/identity", headers=basic()))
        assert_operational(client.get("/api/identity", headers={"cookie": f"ab_link={TOKEN}"}))


def test_read_only_alone_does_not_authenticate_a_public_installation():
    # Read-only controls mutation, not disclosure. Sharing still needs a
    # password/link or an authenticated reverse proxy, as documented.
    with protected(), TestClient(server.app) as client:
        assert_operational(client.get("/api/identity"))


@contextmanager
def fixture_http():
    # Use an ephemeral loopback port, never port 8000 or a live installation.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    allowed = getattr(sys, "_hardening_fixture_listeners", set())
    allowed.add(sock)
    config = uvicorn.Config(server.app, log_level="critical", access_log=False,
                            lifespan="off", timeout_graceful_shutdown=1)
    http_server = uvicorn.Server(config)
    thread = threading.Thread(target=http_server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        until = time.monotonic() + 5
        while not http_server.started and thread.is_alive() and time.monotonic() < until:
            time.sleep(0.01)
        assert http_server.started, "fixture HTTP server failed to start"
        yield port
    finally:
        http_server.should_exit = True
        thread.join(5)
        allowed.discard(sock)
        sock.close()
        assert not thread.is_alive(), "fixture HTTP server did not stop"


def desktop_probe(port):
    # Executes the real probe only; no OwnedServer/ComposeServer is started.
    source = "require('./desktop/src/backend').probe(Number(process.argv[1])).then(r => console.log(JSON.stringify(r)))"
    result = subprocess.run(["node", "-e", source, str(port)], cwd=ROOT,
                            capture_output=True, text=True, timeout=5, check=True)
    return json.loads(result.stdout)


def test_real_http_protected_requests_and_desktop_locked_contract():
    for password, token in [(PASSWORD, None), (None, TOKEN)]:
        with protected(password, token), fixture_http() as port, \
                httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=3) as client:
            assert "origin" not in client.headers
            assert_denied(client.get("/api/identity"), password)
            assert_denied(client.get("/api/identity", headers={"x-forwarded-for": "127.0.0.1"}), password)
            credential = basic() if password else {"cookie": f"ab_link={TOKEN}"}
            assert_operational(client.get("/api/identity", headers=credential))
            assert desktop_probe(port) == {"state": "locked"}


def test_real_http_local_discovery_and_container_health_contract():
    with protected(read_only=False), fixture_http() as port, \
            httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=3) as client:
        # The deployed curl -f health probe needs only a successful GET.
        assert_operational(client.get("/api/identity"))
        result = desktop_probe(port)
        assert result["state"] == "studio"
        assert result["identity"]["jobs"] == [JOB]
        assert result["identity"]["instance"] == server.INSTANCE_ID
        assert result["identity"]["pid"] == os.getpid()


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(list(globals().items())):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except Exception as exc:
            failures += 1
            print(f"  FAIL {name}: {exc!r}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(bool(failures))

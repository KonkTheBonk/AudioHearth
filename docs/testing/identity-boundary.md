# H5 identity boundary evidence

Observed on 2026-10-10, base `4430895a022a5d90593dc47a0ab4831f9dd4ac60`.
This is fixture evidence for the current source, not live-service or release
certification. The earlier presumed unauthenticated identity disclosure does
**not** reproduce when password or link protection is configured on this base.
The hardening plan explicitly permits evidence and a focused regression in
that case. H5 therefore changes tests and documentation, preserving the existing
authentication and desktop contracts.

`web/server.py::_gate_request` authenticates every route before calling its
handler, including `/api/identity`. `web/access.py::authenticate` accepts a
configured password or link credential. It makes no locality decisions from
socket peers, Origin, forwarded headers, instance IDs, or PIDs.

| Request configuration | Observed identity response |
| --- | --- |
| Password configured, no credentials or wrong credentials | 401; `{"detail":"Authentication required."}` and the existing Audiobook Studio Basic realm |
| Link configured, no credentials or wrong credentials | 403; existing incomplete-link page |
| Both configured, no valid credential | 401; Basic challenge |
| Either configured credential is valid | Full operational identity |
| Valid secret query link | 303 to the same URL without the secret; HttpOnly cookie; following the redirect returns identity |
| Link cookie after configured token rotation | 403; old credential revoked |
| Neither credential configured | Full identity, including in read-only mode |

The rejected bodies contain no PID, instance, container flag, version, job IDs,
book names, busy operation, stack error, warning, or fixture project path.
The regressions seed these fields with synthetic private values and assert that
the denied route does not even read the job registry. Missing Origin, a local
Origin, spoofed forwarded/locality headers, and presenting a PID or instance ID
as a Bearer credential all leave the authentication boundary intact. A denied
`/api/jobs/active` request also verifies that the desktop's legacy discovery
fallback cannot expose jobs on the protected instance.

The observed unauthenticated discovery surface on a protected instance is the
existing product realm or incomplete-link page. `desktop/src/backend.js::probe`
needs those only to return `state: "locked"` and decline to load the privileged
desktop window. It does not require unauthenticated operational JSON. The tests
exercise the real probe against an ephemeral fixture Uvicorn server, as well as
credentialed HTTP access to that same protected server.

## Local desktop and health contract

The local open response remains necessary for these existing consumers:

- `app` identifies Studio; `version` describes the running build.
- `pid` and `instance` correlate a server with desktop ownership records.
  They are identifiers, not authorization credentials.
- `container` distinguishes the container server from a host development server.
- `jobs` covers all books, and `busy` covers exclusive operations. The desktop
  uses both to warn before shutdown and wait through project switches/startup.
- `stack_error` and `stack_warning` explain failed/degraded model startup.

`OwnedServer.start` removes inherited sharing/access settings for a desktop-owned
local server. `desktop/src/install/compose.js::studioService` publishes the Studio
port on host loopback and explicitly supplies its environment without password
or link settings. Its health command is
`curl -fsS http://127.0.0.1:8000/api/identity`; it needs a successful GET, not individual
identity fields. The fixture HTTP test verifies this successful GET and the real
desktop probe's full operational result. The existing desktop suite covers PID
and instance adoption, startup, and fake-container lifecycle.

Read-only mode alone is **not authentication**. An open installation reachable
over a public/LAN address still exposes identity and other read endpoints; that
is existing behavior, not a protected-sharing bypass. Configure password/link
protection or authenticated ingress when sharing. A custom container that adds
password/link protection must supply credentials to its health request; the
existing anonymous health command receives 401/403. H5 neither adds an anonymous
health bypass nor claims that custom deployment has been certified.

## Integration and validation

H3 can retain `probe`'s `studio`/`locked`/`none`/`foreign` states, full local
identity schema, legacy fallback, PID/instance correlation, and job/busy checks.
There are no H5 production edits to merge into `backend.js` or `server.py`, and no
dependency on C0's transfer route edits. The coordinator should run both identity
scripts and the desktop suite again after H3 integration. H7 should select the
new standalone `tests/test_identity_boundary.py` alongside `test_identity.py`.

Commands run using the available project Python environment:

```sh
python tests/test_identity_boundary.py
python tests/test_identity.py
python tests/test_access_unicode.py
cd desktop
node --test test/*.test.js
```

The new boundary script contains seven globals-discovered tests. It clears
inherited `AUDIOBOOK_*` overrides before importing the server, pins temporary
state/project/projects/vault roots, disables model startup, and stubs job and
operation data. Real HTTP uses ephemeral loopback ports with proxy environment
settings disabled on the client. Node executes only `backend.probe`; it never
starts an engine or container. The original identity script now also discards
inherited deployment settings and pins all its roots; its worker and GPU-release
operations remain stubbed.

On this host the available interpreter is Python 3.14 and Node is 24.21.0.
`node --test test/` fails before discovering tests with `MODULE_NOT_FOUND` on this
Node version. Explicit `test/*.test.js` selection runs all 85 baseline desktop
tests successfully, with no failures or skips. The initial sandboxed Python
TestClient attempts stalled in AnyIO's loopback/event-loop setup; running the
isolated fixtures with approved loopback access resolved this. Starlette emits a
dependency deprecation warning for its installed httpx TestClient adapter; the
tests pass with that adapter.

Final fixture results: seven boundary tests, seven original identity tests,
three Unicode credential tests, and 85 desktop tests passed; every final command
exited zero. The boundary script also passed with synthetic inherited state,
project, vault, endpoint, model-startup, password, link, and worker URL settings,
confirming those overrides are discarded before server import.

No live books, workers, model services, Docker/Podman engines, deployed health
checks, Cloudflare tunnel, GPU hardware, AppImage, or clean-machine setup was
used. These environmental acceptance checks remain unperformed.

## Coordinator integration — 2026-10-11

Rebased onto main `57a96f6` together with C0. The boundary script is now selected by
`run_hardening_tests.py` through its explicit isolation marker. Its real HTTP checks
register only their own allocated loopback listener with the Python guard; unregistered
listeners remain denied, and closing the fixture revokes access. All environment roots
remain synthetic. Earlier counts above describe the worker's original baseline.
The user has authorized publishing and merging H5, superseding the earlier keep-local choice.

Coordinator gate: 19/19 checks passed, including all seven H5 boundary tests, seven original identity tests,
nine C0 recovery tests and 202 desktop tests. No GPU/real-service/package acceptance is claimed.

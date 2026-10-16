# Isolated hardening fixture gate

The release-hardening gate runs audited CPU fixtures in separate processes. It covers the merged C0
cast/rewrite/chapter contracts and H2 model integrity at baseline
`4430895a022a5d90593dc47a0ab4831f9dd4ac60`. It does not certify a GPU, container runtime,
AppImage, or clean-machine installation. Those acceptance checks need a separate lab and evidence.

Human control update (2026-10-10): only the coordinator may initiate tests, including CPU fixtures.
The workflow is therefore `workflow_dispatch` only, with no push/PR triggers. Workers write tests
and perform static inspection; coordinator validation starts after every worker's initial handoff.
The commands below are for that coordinator-controlled validation, not permission for workers to
execute tests. No Actions run has been triggered by H7. GitHub requires a dispatchable workflow to
exist on the default branch, so pre-merge coordinator validation may use the local runner instead.
The final H7 edits to npm config isolation, skip/todo reporting and missing-prerequisite messages
were made after the control update and await coordinator execution. Earlier successful results do
not certify those later edits.

Review validation (2026-10-10, taken over by Claude at the user's request): the first skip detector
matched node's always-present `# todo 0` summary, so a fully passing desktop suite reported "skipped" and
the gate could never go green. Fixed, with a regression that runs real `node --test` output through
`run_check`. On this branch alone the desktop step is red for a real reason: `main`'s `backend.test.js`
"stop reaches its children" fails there, and H3 (`codex/lifecycle-recovery`) fixes it. With H3 merged in,
the full gate passed 16/16, exit 0 (Python 3.13, Node 22.22). Merge H3 first, or expect a red desktop step.

## Run locally

Use Python 3.14 for the frozen Studio dependency set in `deploy/studio/requirements.lock.txt`.
The application itself declares Python >=3.11 in `pyproject.toml`; this gate does not establish that
every locked dependency works on every supported Python. There is no separate test dependency lock.
PyYAML, used by the desktop Compose fixtures, is already in the Studio lock.

Use Node >=22.12.0 and a compatible npm. The desktop lock requires >=22.12.0 through its Electron download
dependency; CI chooses that exact minimum. Electron 44.5.1 and electron-builder 26.15.3 are pinned in
`desktop/package-lock.json`. These fixture tests use Node built-ins and do not need Electron or an
`npm ci` installation. H7 observed that both Node 22.12.0 and Node 24.21.0 reject the previous
`node --test test/` directory argument. The desktop test script now explicitly selects
`test/*.test.js`, which includes new regression files while excluding helper executables under
`test/fixtures/`. This is the only existing shared-file change in H7; packaging and application
configuration are unchanged.

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -r deploy/studio/requirements.lock.txt
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python scripts/run_hardening_tests.py --report-dir /tmp/hardening-report
```

`--python /absolute/path/to/python` selects an existing dependency environment; `--node
/absolute/path/to/node` selects a different runtime. npm defaults to the executable beside that
Node, then PATH; `--npm /absolute/path/to/npm` overrides it. `--suite python` and `--suite
desktop` select a bounded subset. The desktop subset still needs Python/PyYAML for Compose parsing.
`--list` shows discovery without starting fixtures. The default timeout is 180 seconds for each
Python script and for the entire `npm test` desktop step; override with `--timeout SECONDS` when
needed. A full gate runs the selected standalone scripts followed by `cd desktop && npm test`.

All selected checks are required: any nonzero exit, timeout, missing tool/module/script, visible skip,
or isolation violation makes the aggregate exit 1. Logs are scanned only for conventional skip
records, not for the word "failure". Standalone scripts must exit nonzero on their own failures.
Python scripts keep their executable `__main__` / globals-based `test_*` discovery. The runner does
not replace that discovery with pytest or suppress assertions. Python `SKIP` lines (upper case, at line start),
TAP `# SKIP`/`# TODO` directives on an `ok`/`not ok` result line, and non-zero TAP/spec/unittest skipped or
todo counts are recognized; node's `# skipped 0` / `# todo 0` summary is not a skip. New custom skip formats must be added to
the runner alongside a fixture regression; a silent early return cannot be inferred as a skip.

The terminal prints each check's result and time. `summary.json` and one log per subprocess are
saved in the report directory (a fresh `/tmp/hardening-report-*` by default). Temporary fixture
state is removed when the run ends. The JSON explicitly lists hardware/package acceptance as not
run. GitHub Actions uses the same CLI, does not ignore its exit status, and uploads logs even when
the gate fails. Installation/setup errors also fail the job; an absent report is a warning from the
artifact step, never evidence that the tests passed. CI has read-only repository permissions and
does not use private-registry credentials, real book inputs, model weights, or container daemons.

## Selection and integration after sibling merges

Python discovery deliberately does not run every `tests/test_*.py`. The initial required set is:

- `test_cast_mutations.py`, `test_cast_proposals_api.py`, `test_cast_reconciliation.py`, `test_frozen_cast.py`
- `test_incremental_rewrite.py`, `test_rewrite_review.py`, `test_progress_baseline.py`
- `test_unit_boundaries.py`, `test_chapter_start_chunking.py`, `test_volume_append_offsets.py`
- `test_identity.py`, `test_origin_gate.py`

Missing baseline files fail instead of disappearing from discovery. Additional Python fixtures are
selected when named `tests/test_hardening_*.py` or `tests/test_voice_transfer*.py`, or when the file
contains the explicit marker `# hardening-gate: isolated`. `test_hardening_runner.py` verifies the
runner itself, including a deliberately failing aggregate in a real subprocess.

Top-level `desktop/test/*.test.js` fixtures are discovered by the repository's Node command, so H2's
`models.test.js` and new H1/H3/H4/H6 fixtures are included automatically. New Python tests in H5 or
C0's interrupted-transfer follow-up must use the conventions above. After those PRs merge, the
coordinator should run `--list`, confirm their filenames are present, audit their side effects, then
run the full gate at the integrated head. A new required regression with an unrelated name must be
added to `BASELINE` or given the marker in its owning PR. H7 does not copy or rewrite sibling tests.
New desktop regressions must follow the top-level `*.test.js` convention; nested helper files are
deliberately excluded. The runner/CI target Linux, consistent with this hardening batch.

## Isolation audit and limits

The selected Python tests use synthetic strings, temporary files, stubs for generation, and
in-memory ASGI TestClient calls. H5 additionally checks the actual desktop HTTP probe against its own ephemeral listener. C0 proposal API tests finish
real in-process jobs; their ordinary idle callback would try to unload model services. The runner's
Python import hook stubs only `jobs._release_gpu_when_idle` when `jobs` is first loaded, after a test
has set its own environment. GPU idle cleanup behavior is therefore excluded from this fixture gate.
Tests for that behavior need fake unload functions and separate acceptance. This is a fixture-side
stub; the application module is unchanged.

Every check receives a newly constructed environment with temporary state, projects, active project,
vault, voice/output trees, preset files, controller socket, temp files, and XDG locations. Fresh
state configuration and an empty worker registry prevent fallback to an inherited installation.
The user's shell `HOME` is not changed; the selected application configuration paths are explicitly
supplied. Model URLs point to `fixture.invalid:9`. Host `AUDIOBOOK_*`, proxy/token credentials,
`PYTHONPATH`, `NODE_OPTIONS`, `ELECTRON_RUN_AS_NODE`, and fake-engine settings are not copied into
children. npm receives empty temporary user/global config files, a temporary cache, and a disabled
update notifier. Only the resolved Python, Node and npm executables are reused. `python3` in the child PATH
is a shim to the selected interpreter, so the Compose parser uses the same PyYAML installation.

Python `sitecustomize` blocks socket connects, DNS resolution and datagram sends, including loopback
and Unix sockets by default. H5 registers the socket object of its own temporary loopback
listener: only that live address may be resolved/connected to, and closing/unregistering it revokes
access. An unregistered loopback service remains blocked. Node's preload blocks non-loopback TCP and Unix sockets outside the temporary
fixture tree. Desktop fake HTTP servers and child-process lifecycle fixtures use loopback listeners
on synthetic ports; the controller fixtures use temporary Unix sockets. Existing desktop engine
commands are injected fakes or repository fake executables. A fallback PATH supplies rejecting
`docker`, `podman` and Compose commands, and guarded Python/Node subprocess calls reject absolute
real engine paths. Every blocked attempt writes an isolation log, so even caught errors fail the
aggregate. The inherited-worker test seeds a synthetic registry/endpoint pointing at a sentinel
listener and proves that no request reaches it.

These are accidental-side-effect guards for audited fixtures, not an OS security sandbox. Native
extensions, explicit shell paths, overridden child environments, or deliberately disabling hooks
can bypass them. Node permits loopback connections for its fake-server tests; inherited worker
addresses are removed but the guard does not identify every local service. Do not opt an unaudited
live integration test into this gate. Timeout handling kills the subprocess group, including an
ordinary child holding the output pipe open; detached process groups require cleanup by their
owning lifecycle fixture. The CI job's outer deadline bounds the hosted job as well.

If a local execution sandbox forbids even socket creation, the ASGI/event-loop and desktop listener
fixtures cannot execute there. Run the audited gate in an approved fixture environment and report
the restriction; do not call an interrupted/restricted attempt passed.

## Separate release acceptance

The fixture gate intentionally leaves these checks unperformed:

- Actual Docker/Podman installation, pulls, ownership/lifecycle behavior, capacity and update recovery
- NVIDIA/AMD GPU operation, remote workers and real model download/repair
- Packaged AppImage launch, sandbox recovery and distribution-specific security policy
- Fresh-machine installation, preservation/recovery of real project data and release publishing

Record platform, versions, exact tested commit/artifact and measured results for each lab check in
the release acceptance report. A green CPU gate does not replace any required release check.

## Release helper isolation (2026-10-16)

`servers/tools/ship.py` runs this gate, then **every** `tests/test_*.py`.
The full-suite step gives each script its own temporary install state and empty
endpoint file, and sets all four `AUDIOBOOK_{LLM,TTS,SEED_VC,BREEZE}_URL`
variables to `http://fixture.invalid:9` before imports. This prevents ordinary
job-completion cleanup from selecting live localhost model services. Merely
unsetting deployment overrides would select those defaults again. The helper
also retains the running-job refusal and fails before any build if either test
step fails. `--skip-tests` skips both steps and establishes no acceptance result.

The full suite includes historical fixtures that install their own fake clients
or listeners; it is separate from this gate's audited socket/engine guards.
The static entry-point audit is now explicitly selected by the gate as well.
Audit a script's state, configuration, workers, network and subprocess behavior
before adding its isolation marker. Hardware/package acceptance remains separate.

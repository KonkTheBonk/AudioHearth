# H3 lifecycle recovery — worker evidence

Date: 2026-10-10. Branch: `codex/lifecycle-recovery`.
Actual base: `4430895a022a5d90593dc47a0ab4831f9dd4ac60`.
This is assignment evidence; it does not certify a release or replace the coordinator's plan ledger.

## Reproduced failures

Against the unchanged base implementation, two new synthetic regressions failed:

- `unknown inspection after failed shutdown retains ownership for retry`: fake down/removal failed,
  inspection was indeterminate, and `stop()` incorrectly resolved. Assertion: `Missing expected rejection`.
- `stop reaches a child that outlives its launcher`: a child ignored TERM after its launcher exited;
  `stop()` returned while the child still answered on its ephemeral loopback port.

The focused reproduction command was:

```sh
node --test --test-reporter=tap --test-name-pattern='unknown inspection after|outlives its launcher' desktop/test/backend.test.js
```

Exit 1, two failures. All container commands were fake fixture executables; all processes and ports were synthetic.

## Implementation and compatibility

Compose shutdown clears its PID/ownership record only after a definite stopped/absent inspection. Unknown
results retain retry state and report engine uncertainty. Failed model-container enumeration never uses partial
stdout to issue stops. Start/stop calls serialize; a fresh object recovers saved ownership before refusing a
second launch, including a record saved before an HTTP instance was known.

New Compose records add engine, container name/ID, project, and stop-pending metadata. A changed engine/config
or known container ID prevents destructive shutdown. Forced removal targets the recorded container ID when
available. Old Compose records remain adoptable with their matching HTTP instance and installation metadata;
records without a container ID retain the legacy name-based removal fallback. Compose down remains scoped to
the installation's existing Compose project/file. This change adds no pruning or global container commands.

Checkout records add Linux boot ID, process start time, an inherited ownership marker, and observed group-member
identities. Cleanup checks the private process group/session, retains surviving descendants after leader exit,
and escalates TERM to KILL within bounded waits. Identity mismatches and inaccessible process inspection refuse
signals and retain ownership. Zombie processes are treated as stopped. An ordinary live group leader can be
checked without scanning all of `/proc` on every monitor tick. Legacy checkout records are upgraded only when
the live leader and saved HTTP instance match. Groups whose descendants deliberately create new sessions are
outside this process-group cleanup contract; no system-wide process search/kill is added.

The inherited marker is local process-ownership evidence, never an HTTP authentication credential. It is not
added to public identity. Existing `probe()` and `inspect()` result shapes remain unchanged. HTTP identity's PID,
instance and container fields remain required by the current adoption/readiness code. Checkout readiness now
also accepts a server PID proved to be a live member of its owned group after launcher exit.

The generic engine-command deadline now resolves even if a child inherited stdout/stderr after the command's
leader exited. It reports `code: null, timedOut: true`; an absent-container fragment from a timed-out command
cannot count as confirmed absence. This bounds waiting for command output; it does not claim to reap every
engine helper process after a command leader exits.

## Validation and new human constraint

Before the coordinator relayed the human's updated rule reserving **all further test execution** for the
coordinator:

- Focused lifecycle suite: `node --test --test-reporter=tap desktop/test/backend.test.js` — exit 0,
  **37 passed, zero failed/skipped**, at an intermediate working tree.
- Broader suite: from `desktop/`, `node --test --test-reporter=tap test/*.test.js` — exit 0,
  **102 passed, zero failed/skipped**, at an intermediate working tree.
- `cd desktop && npm test` — exit 1: its `node --test test/` directory argument was treated as a module path on
  the host runtime (`Cannot find module .../desktop/test`). The explicit file-glob command above passed.
  Keep this runner compatibility issue for H7 integration; H3 does not change package scripts.
- The sandbox initially refused loopback binds (`listen EPERM`). Fixture runs therefore used authorized
  outside-sandbox execution. One early approval attempt was not executed because automatic approval review
  hit the account usage limit; after the human resumed the chat, approval and fixture execution succeeded.

No GPU, inference, real model-service, or real container-engine access occurred. No test process remained running
when the new constraint arrived. After receipt, the worker ran no further tests or launches. Static inspection
identified additional stale-record/concurrent-object guards; those changes and four additional regressions have
**not been executed**. Therefore the intermediate passing counts do **not** certify the final PR head.

Final static whitespace inspection: `git diff --check` (exit 0 before commit).

Coordinator commands for the final candidate:

```sh
node --test --test-reporter=tap desktop/test/backend.test.js
cd desktop
node --test --test-reporter=tap test/*.test.js
```

Expected current selection: 41 lifecycle tests and 106 total desktop tests. These are expected counts, not run
results. Prerequisites: Linux `/proc`, Bash, Node.js, Python 3 with PyYAML for Compose-render tests; permission to
bind ephemeral loopback ports and spawn/terminate fixture processes. Fake Docker/Podman executables are on the
fixture PATH; do not replace them with real engines. Model downloads in the broader suite are redirected to
loopback fixtures. Tests use temporary state and original synthetic data; they do not load the application,
real books, a GPU model, or inherited worker configuration.

## Remaining acceptance and integration

- Coordinator must run the final exact-head regressions under the updated test rule. Four regressions were
  written but not executed: fresh-object recovery with unavailable engine, inaccessible `/proc`, simultaneous
  Compose objects, and stale process-record overwrite prevention.
- Real Docker/Podman shutdown, packaged Electron attach/detach/restart, clean-machine acceptance, and deliberately
  forced kernel PID reuse were not performed. Process identity fixtures exercise mismatched start-time/marker
  records instead. Linux `/proc` visibility/permission differences require real-host acceptance.
- H5: preserve the PID/instance/container identity data required by these ownership checks through its trusted
  discovery route; reconcile its backend probe changes with the narrow `OwnedServer.waitReady/adopt` edits here.
- H1/H6: no `main.js`, wizard/update, launcher, or sandbox changes in this PR. Existing main-process stop catches
  retain the failure message; initial startup failures without HTTP identity can recover through a fresh
  Compose object's saved ownership. Package/UI behavior still requires coordinator acceptance.
- H7: use the explicit test-file glob on runtimes where the baseline directory argument fails, and include the
  additional backend regressions after integration. H8 can cite behavior only after final-head review/validation.

## Cross-mode records — 2026-10-10 (taken over by Claude)

The installed setup (`ComposeServer`) and a checkout (`OwnedServer`) share one ownership record,
`userData/server.json`. As first submitted, a record left by the *other* mode was refused outright,
with no way to clear it but deleting the file: a stack record whose container was gone (reboot,
`podman rm`) blocked every dev start, and a dead `run.sh` record blocked every stack start.

Now the other mode's record is checked, never trusted or refused blindly:

- a `compose` record seen by `OwnedServer.start()`: `<engine> inspect` of its container (bounded,
  synchronous because callers use `start()` synchronously). Absent/stopped, or no such engine on
  this machine: the record is cleared and the dev server starts. Running or unknown: refused, naming
  the container and `<engine> stop <container>`.
- a `run.sh` record seen by `ComposeServer.start()`: the same process-group census as H3's own
  checks. Gone: cleared. Live or unknown: refused, naming the checkout and pid.
- another installation's `compose` record (different compose file/project/container/engine):
  inspected the same way.

Regressions in `desktop/test/backend.test.js` (the last four tests); each fails on the original head.

# H1 update recovery contract and evidence

Date: 2026-10-10. Implementation base: `4430895a022a5d90593dc47a0ab4831f9dd4ac60`.
Branch: `codex/update-recovery`. This is worker evidence for coordinator review, not release certification.

## Recovery behavior

`install.json` remains the last successfully verified release. Before any update pull, model download or file write,
`Wizard.update()` atomically saves `setup.json.updatePending` with:

- `version: 1`: the journal schema version; an unsupported version fails without engine actions.
- `images`, `appVersion`, `rendered`: the attempted manifest, desktop version at planning, and complete target render.
- `services`, `studio`, `files`: the intended affected work, independent of files overwritten during the attempt.
- `stage`, `verified`: diagnostic stage and verification marker. A persisted marker alone cannot authorize stamping.

A new Wizard uses the journal's manifest/render rather than a newer channel manifest. Retry repeats the bounded
attempt's pulls (digest cache), model downloads (H2's normal cache/resume), file writes, service recreation,
health and smoke checks. It does not claim rollback. Disabled local services are re-read for each attempt from
worker `state/services.json` and local endpoint enablement; unreadable JSON fails closed. Endpoint merging and
custom active-preset links remain handled by the existing `deploy.writeInstall()` behavior.

`Wizard.update({startStudio, startWorker, onProgress})` requires the applicable desktop runtime callback to reject
on startup/readiness failure. Studio uses the existing ownership-aware `ComposeServer.start()/waitReady()` and
waits for model startup to settle; stack errors/warnings fail the update. Worker updates recreate/check a changed
agent's `/ping`, then run the desktop's authenticated worker startup before success. Normal worker display is
opened after stamping without a second startup attempt. Worker startup clears stale status before checking.

Only a successful invocation on the current Wizard permits `stamp()`. It writes `install.json` first, then clears
the journal and records `setup.json.appliedImages`. A crash between those writes is conservatively retried.
`appliedImages` tracks the successful model manifest so model-only releases restart/check their consuming backends.
Changed default presets restart their active LLM; an active custom preset prevents a default-preset-only restart.
A seed-vc-only smoke check includes its Qwen reference-generation check without recreating Qwen.

After success, an unchanged update does not recreate or smoke-test unchanged model services or remove Studio.
The desktop still checks its required runtime startup. During an incomplete attempt, affected services can be
recreated again even when an earlier attempt reached health; success is committed for the whole update.

The shell Retry action resumes the journal. Check for updates offers local recovery before contacting the registry.
Restart offers recovery even when the desktop app version did not change. Setup from the menu first finishes a
pending update, preserving the frozen target before setup choices can change.

## Existing-state migration

Existing setup/install records do not need a schema conversion. Absence of `updatePending` means no journal was
saved; absence of `appliedImages` means no successful manifest snapshot is available. If such a legacy installation
records an older release while the target has no remaining service/file differences, it could have failed after
writing all its files. The first update conservatively recreates/checks all enabled target services and Studio
as applicable. Successful stamping records `appliedImages`, so later unchanged attempts avoid that fallback.
This cannot reconstruct detailed historical progress that old versions never saved.

## Verification

A temporary baseline harness compiled `Wizard` directly from base `4430895` with synthetic manifests and stubbed
engine/model calls. Injected smoke failure left the release at 0.3.5; a fresh baseline Wizard then found no affected
services, skipped recreate/health/smoke and stamped 0.3.6. That reproduces the original false-success bug.

At the submitted implementation:

- `node desktop/test/update-recovery.test.js`: 29 passed, zero failed/skipped, exit 0.
- From `desktop/`, `node --test test/*.test.js`: 114 passed, zero failed/skipped, exit 0. The audited suite uses
  temporary files, fake container commands, fixture processes and loopback model downloads. Loopback permission
  required running outside the default filesystem/network sandbox.
- `node --check` on `main.js`, `install/wizard.js`, `install/update.js`: exit 0.
- `git diff --check`: exit 0.

The first focused run exposed a synthetic-manifest shape error (`models` was an object instead of an array); it
was corrected. A focused assertion also caught an overbroad legacy fallback recreating a custom-preset LLM;
that fallback now requires no remaining file differences. The final focused run passes all 29 checks.

Environment limitations observed on Node v24.21.0: `npm test` (`node --test test/`) fails with `MODULE_NOT_FOUND`
for the directory argument; the explicit-file command above runs the full suite. Under the default sandbox,
fixture sockets fail with `listen EPERM`, so the interrupted suite was stopped and rerun with loopback allowed.
These failed environment attempts are not counted as passing checks.

No real Docker/Podman services, registry/model downloads, GPU inference, AppImage, GUI dialogs, power-loss durability
or clean-machine installation were exercised. Those acceptance checks remain for the coordinator's candidate lab.

## Integration touchpoints

- H4: edits in `wizard.js` are confined to update recovery, constructor journal loading, successful manifest recording
  in `finish()`, and `stamp()`. Storage preflight and setup-page code are unchanged. H2 model downloads keep their
  normal cache behavior; explicit repair still needs `forceVerify: true`.
- H3: Studio update startup uses existing backend lifecycle methods and keeps the new server object available on
  failure. No `backend.js` edits or new engine lifecycle contract are included.
- H5: update readiness consumes the same `busy`, `stack_error`, `stack_warning` identity fields as ordinary desktop
  startup; any identity minimization must preserve their availability to the trusted desktop probe.
- H6: `main.js` edits are update orchestration, worker readiness/display separation, setup-menu routing and the
  shell retry handler. Startup sandbox handling is unchanged.
- H7: include `desktop/test/update-recovery.test.js`; use explicit-file discovery on this Node runtime if needed.
- H8: document that an incomplete update retains its attempted target and retries required checks; it does not roll
  back containers. Preserve the distinction between fixture verification and packaged/hardware acceptance.

## Coordinator-only test execution rule

After the implementation's completed test runs and first commit, the coordinator relayed the human's updated rule:
only the coordinator may initiate test execution, including unit/fixture tests. No test subprocess was still running
at receipt, and no GPU or live model service had been accessed. The counts above describe runs completed before
that rule arrived. No additional test runs will be initiated by this worker, including during review revisions.
The coordinator should use the focused and explicit-file suite commands above after checking fixture isolation;
full-suite loopback sockets and process spawning need an appropriate execution environment. Any required rerun
under this new rule remains coordinator-owned and has not been performed by the worker.

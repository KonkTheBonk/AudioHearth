# Release hardening: implementation and review work plan

Date: 2026-10-10

Status (2026-10-11): H2 and H1/H3/H4/H6/H7/H8 are merged. All initial handoffs are complete. C0/H5 are reviewed, tested and merged in PR #93 (`44e34b8`); all original batch deliverables are integrated; hardware/package acceptance remains pending. See [current batch reconciliation](../codex/BATCH_STATUS.md) for verified state and the later role-switching/release-tool changes. Original assignment details below are historical where superseded.

Coordinator: the current Codex review/administration chat.

Implementation workers: one `gpt-6.1-sol` chat per assigned worktree, with high reasoning effort initially.

## 1. Purpose and operating model

**Latest user override (2026-10-10): all test execution belongs to the coordinator.** Workers must not access GPUs
or trigger any test run, including unit/fixture tests or package/smoke checks. They implement and write regressions,
perform static inspection, and submit exact test commands for coordinator execution after the all-workers barrier.
Any later sentence in this plan asking workers to run tests is superseded by this rule. Tests already run before
the instruction remain historical evidence, clearly dated as such. Do not configure automatic PR/commit test triggers
that would bypass the coordinator's control; H7 automation must be explicitly initiated by the coordinator.

Harden the working Linux application without disrupting the existing Claude implementation or the live development installation. Each worker owns a bounded change, implements and tests it in a separate Git worktree, and submits a PR to `main`. The coordinator reviews the exact PR head, supplies actionable feedback, verifies corrections, and merges only when the acceptance criteria are met.

This is a review-led implementation batch, not a rewrite of the installer. A working development installation is useful evidence, but is not equivalent to a repeatable clean-machine installation, successful recovery after failure, or a validated release.

Workers may commit and push their assigned implementation and open its PR when dispatched with this brief. They do not merge their own PRs, publish images/AppImages, change release channels, or restart the live installation. Those are separate coordinator/user-controlled operations. The existing repository instruction about committing only when asked is satisfied by the explicit implementation assignment, not by merely reading this plan.

## 2. Baseline and existing work

At planning time:

- Local `main`: `f7909376e6bbaa2d276a6bd668b05570e030d222`, clean before this document was created.
- Claude PR: [#82 — Freeze cast and proposals; incremental rewrites; progress baselines](https://github.com/KonkTheBonk/Audiobook-Studio/pull/82).
- Reviewed Claude head: `b34985a65a335d938131e87ec50b76e3938c665c`; still the open PR head when this plan was written.
- [Review findings posted to #82](https://github.com/KonkTheBonk/Audiobook-Studio/pull/82#issuecomment-6097655951): merge mutates the cast before rejecting a busy book; completed zero-edit rewrite passes cannot be accepted through the UI.
- Sixteen targeted pipeline regression scripts passed at that head. Additional isolated reproductions demonstrated both review findings. They remain open until the corrected head is reviewed.
- GitHub reported no status checks for #82. No successful CI or clean-machine acceptance should be inferred from mergeability.

Post-merge review update (2026-10-10): the user merged #82 as `cada80796e010fb21dff860389c71d02bd563e8c`, including corrective commit `b8925c3138bb49c4be5d44efa5065d1298aec7b5`. The coordinator reviewed the correction and ran nineteen isolated regression scripts successfully, including both original reproductions, transfer-failure/retry coverage, and the real JavaScript rewrite-review rule. Both original findings are addressed. The baseline bullets above describe the initial review; new assignments should use the current reviewed main, not the earlier SHA. Following the H2 merge, the primary checkout was fast-forwarded to `16070bc173534b319e38a19eb3004d72e3c5b1d7` without restarting services.

Remaining C0 follow-up: a server exit during voice copying can leave the persisted `voice_transfer.status` as `pending`, with no in-memory job after restart. The inspector displays copying and renders Retry only for `failed`. Reconcile stale pending transfers against live jobs, or expose safe retry when none owns the transfer; retain the book reservation. Test a persisted pending marker with a fresh job registry. This is a code-review finding, not a completed crash-injection test. Assign a small separate follow-up PR; it does not block H1–H3.

Claude's #82 scope is now merged. Avoid duplicate work on its completed cast freezing, proposals, rewrite ledger, chapter boundaries, migration, and progress changes. Coordinate ownership of the remaining C0 follow-up before dispatch. Do not cherry-pick unreviewed new changes from Claude's branch into another task. Refresh this baseline before dispatch and before every merge; that branch may advance independently.

Read root `AGENTS.md` and `docs/codex/PROJECT_MEMORY.md` in each worktree. Codex workflows are maintained separately from Claude's `CLAUDE.md`. This plan defines the current hardening assignment. `docs/specs/2026-10-next-batch.md` describes the earlier Claude batch; it is context, not a second assignment or a source of authorship instructions for new workers. Use truthful authorship for each contribution.

The older plans under `local/` are ignored by Git and unavailable to remote workers. They also describe some superseded architecture. This tracked document carries the worker-facing requirements; do not add `local/` or private project data to Git.

## 3. Architecture and scope boundaries

Preserve the implemented Electron application, container controller, generated Compose configuration, persistent project layout, and published-image/model-manifest approach. Current code uses separate Studio and model Compose projects with a shared network; this batch does not combine them into a single Compose file simply to match the older proposal. A future consolidation needs its own rationale and lifecycle tests.

Keep existing Docker/Podman, worker, NVIDIA/AMD, and Qwen/Breeze paths working where affected. Distinguish supported code paths from release-certified hardware combinations. A narrow Linux/NVIDIA acceptance target does not authorize deleting the other paths. Windows certification, additional GPU support, arbitrary simultaneous project scheduling, and new pipeline features are outside this batch.

Protect these invariants:

- Host UI remains on loopback port 8000; the web container receives no general Docker/Podman socket.
- Model/project/configuration data survive service recreation and failures. No cleanup may remove unrelated images, containers, processes, or user files.
- Project identity stays explicit across worker requests; identical chapter/voice names in separate projects must not cross-contaminate data.
- Preserve chapter labels, existing voice identity, backend-separated audio, and resume markers.
- Tests isolate state, project roots, audio paths, and worker configuration. Unsetting an environment variable alone is insufficient if defaults can point at a live installation.
- Ordinary tests use temporary fixtures and fake servers/engines. No live model calls, engine pruning, GPU resets, or real project migrations.

## 4. Assignment map and dependency order

Use branches named `codex/<task-name>`. Allocate a new managed worktree for each assignment, based on a recorded current `origin/main` commit. Never share a writable worktree between workers. The primary checkout serves the live app and remains the coordinator's integration checkout.

| ID | Assignment / branch suffix | Primary ownership | Starts after |
|---|---|---|---|
| C0 | Existing Claude PR #82 | Claude's pipeline files and tests | Merged; interrupted-transfer follow-up remains |
| H1 | `update-recovery` | `desktop/src/install/wizard.js`, `update.js`, update orchestration sections of `main.js`, update tests | Planning handoff |
| H2 | `model-integrity` | `desktop/src/install/models.js`, new model-download tests | Planning handoff |
| H3 | `lifecycle-recovery` | `desktop/src/backend.js`, backend lifecycle tests/fixtures | Planning handoff |
| H4 | `storage-preflight` | Storage portions of wizard/deploy/engine and setup UI; storage tests | H1 merged |
| H5 | `identity-boundary` | `web/access.py`, identity route in `web/server.py`, identity/probe tests | C0 and H3 merged |
| H6 | `appimage-sandbox` | Electron launch/packaging integration, narrowly scoped sandbox UI/tests | H1 and H3 merged |
| H7 | `hardening-test-gates` | Isolated aggregate runner, CI configuration, synthetic acceptance fixtures | H1–H3 merged; final refresh after H4–H6 |
| H8 | `release-readiness-docs` | README/setup/recovery/support documentation | H4–H7 merged, acceptance evidence available |

User override (2026-10-10): launch C0's remaining interrupted-transfer fix and H1/H3/H4/H5/H6/H7/H8 together. The table's dependencies now specify integration/review order rather than launch blockers. Every worker starts from the same committed reviewed baseline in a separate worktree. No PR review, approval, or merge occurs until all eight workers finish their initial PR or explicit blocked handoff. Completion/status tracking and scope clarification are allowed during implementation. After that barrier, review in dependency order; request revisions and rerun integration checks as needed.

Use function-level ownership where shared files cannot be avoided: H1 owns wizard update persistence and main.js update orchestration; H4 owns wizard storage preflight and the setup page; H6 owns sandbox/packaging and startup diagnostics, not updater/storage code. H3 owns backend lifecycle; H5 may make only narrowly required discovery/probe contract edits there, flagging them for integration. C0 owns transfer routes/UI; H5 owns identity/auth routes. H7 owns the aggregate runner/CI and discovers tests by declared convention without changing other workers' regression files. H8 documents the current baseline and marks candidate behavior awaiting integration instead of claiming unfinished work shipped. Workers do not merge or cherry-pick sibling branches. Flag conflicts in the handoff; the coordinator reconciles them after the barrier.

## 5. Work packages

### C0 — Complete Claude's pending pipeline PR

The coordinator rechecks the new #82 head after Claude reports corrections:

1. Busy merge/fold rejection must leave the cast, pages, proposals, and voice folders unchanged. Reserve the operation before mutation, rather than relying on a racy check followed by job creation. Failed voice adoption must expose a recoverable state.
2. The status API and both interfaces must distinguish pending completed chapters from changed lines. Users can accept/reject a successful zero-edit pass. Do not silently accept it: a completed empty pass can retract older accepted edits.
3. Run the original sixteen scripts and the new regression tests. Inspect actual frontend conditions, not just direct calls to `accept()`.

Review any additional changes added to the PR; earlier approval does not cover a different head. C0 need not block independent desktop fixes, but H5 must start after its server changes land.

### H1 — Make updates retryable and truthful

Confirmed failure: `Wizard.update()` writes new Compose files before startup/health/smoke checks finish. A subsequent attempt can compare against those already-updated files, find no changed services, skip the failed work, and report success.

Required behavior:

- Separate the last successfully applied release from attempted configuration. Persist enough state to resume after an exception or desktop restart.
- Record intended affected services before overwriting configuration. A failed attempt cannot erase its own outstanding work.
- Stamp a release successful only after its required startup and verification completes, including the Studio/worker-agent path as applicable.
- Support deterministic retry of interrupted pull/download/write/recreate/health/smoke stages. Preserve user settings, disabled services, worker endpoints, and custom active LLM presets.
- If rollback is offered, verify it; otherwise report an incomplete update and a safe retry path. Do not promise rollback that only restores a JSON file while containers remain changed.
- Avoid broad refactoring or changing the release transport in this PR.

Acceptance: failure after configuration write followed by retry still recreates/checks the failed services; restart between attempts behaves the same; successful unchanged retries do not unnecessarily recreate healthy services; Studio-only and worker-role updates work; failure never advances the successful release record. Use fake engines/HTTP services, including an injected smoke failure. Define and document any persisted-state schema migration.

### H2 — Make model repair validate bytes

Confirmed failure: a matching stored checksum plus matching file size in `.verified.json` bypasses hashing. Same-size corruption therefore survives the download/repair path.

Required behavior:

- Define an explicit trustworthy verify/repair path which rehashes installed model bytes against the pinned manifest. A previous successful download is not permanent proof of integrity.
- Choose and document a normal-run cache policy without making every application launch hash all models. Changed file metadata may invalidate a cache, but metadata alone cannot prove unmodified contents during an explicit integrity check.
- Preserve resumable `.part` downloads, locked revisions, both SHA-256 and Git blob SHA-1 semantics, clear failure reporting, and atomic promotion of verified data.
- A corrupt file must not retain a successful verification record or be accepted as repaired. Limit removal/replacement to the manifest-owned model file.
- Expose a testable interface for verify/repair. If a new UI control is required, coordinate a small later integration with H4 rather than editing its files concurrently.

Acceptance: same-size modified contents are detected during repair even with an existing cache record; correct cached files, truncated files, checksum failures, interrupted/ranged downloads, and successful replacement are covered. Use small local HTTP fixtures, not large model downloads. Include a clear integration contract for installer callers.

### H3 — Preserve lifecycle ownership until shutdown is known

Confirmed container failure: `ComposeServer.stop()` treats an indeterminate inspection result as sufficient to clear ownership after shutdown commands fail. Earlier review also identified checkout-mode cleanup failing to reach descendants after the process-group leader exits; reproduce that case on the assigned base before changing it.

Required behavior:

- Distinguish running, stopped/absent, and unknown engine state. A timeout or engine permission failure must not become a successful stop.
- Keep enough ownership information to retry or adopt after failure/relaunch. Report uncertainty usefully instead of forgetting the service.
- Stop only owned processes/containers. Handle descendant processes surviving the launcher, bounded shutdown/escalation, PID/process-group reuse concerns, and duplicate launches.
- Preserve attach/detach behavior and an intentional leave-running choice. Verify retry safety and successful cleanup after the engine becomes available again.

Acceptance: down/remove/inspect failures, unknown inspection, retry recovery, unrelated service preservation, a launcher exiting before its child, and port release are covered. Use fixture processes and fake engine commands on ephemeral ports. Avoid changing public identity disclosure here; H5 owns that contract after this merge.

### H4 — Check capacity on the disks that store the data

Confirmed failure: the install-directory filesystem is checked against a combined model/image estimate, while the engine's image store may be on another disk.

Required behavior:

- Resolve install/model/project locations and the selected local engine's storage location where possible. Represent unavailable/remote-engine capacity as unknown, not zero or sufficient.
- Account separately for model downloads, image download/extraction/update headroom, existing reusable assets, and project/output space. Label estimates and assumptions.
- Combine requirements correctly when locations share a filesystem; do not double-count free capacity or reusable bytes.
- Explain which disk lacks space and what location the user can change. Do not relocate engine storage or delete caches automatically.
- Use H2's verification interface for any model repair UI integration; keep that change small and explicitly tested.

Acceptance: install disk spacious/image disk full; the reverse; same-filesystem accounting; inaccessible engine-root metadata; cached images/models; rootless Podman and Docker fixture responses. Test normal-user behavior without reading privileged files through elevation.

### H5 — Minimize public identity data while preserving desktop discovery

Earlier review found `/api/identity` available without authentication and carrying operational details. Reproduce the actual exposure with password/link protection enabled on the merged baseline. The repository's browser-origin check is not authentication.

Required behavior:

- Document what unauthenticated discovery and container health checks actually need. Return only that minimal information publicly; gate project/job/path details through the appropriate authenticated or local trusted interface.
- Keep desktop startup, adoption, job-awareness, health probes, and protected remote read-only access functional.
- Do not regard an instance ID or PID as a secret authorization credential. Do not trust spoofable forwarded headers as proof of locality.
- Coordinate any required `backend.js` contract change after H3; preserve meaningful compatibility behavior.

Acceptance: unauthenticated HTTP client without Origin, authenticated access, secret-link access, desktop probe/adoption, and container health checks. Demonstrate the previous disclosure and the minimized response. If the presumed issue no longer exists, submit evidence and a focused regression instead of inventing an auth redesign.

### H6 — Make AppImage sandbox behavior explicit and testable

Earlier review flagged the fallback to running without Chromium's sandbox. Inspect the actual packaged launcher and supported Linux behavior before choosing a fix; source flags alone do not prove the packaged behavior.

Required behavior:

- Normal supported launch should keep the Chromium sandbox enabled. If the host blocks it, provide an honest, actionable recovery path rather than an unnoticed fallback.
- Avoid globally weakening user-namespace/AppArmor policy. Any privileged prerequisite change must be narrowly scoped, explained, and user-approved through the intended product flow.
- Preserve renderer isolation, IPC allowlists, navigation restrictions, and local-only default binding.
- A temporary explicit diagnostic override must not become the default release behavior or be mistaken for a secure successful launch.

Acceptance: packaged artifact under an allowed sandbox environment and a blocked environment; normal launch, recovery/cancellation, and renderer/IPC restrictions. Automated fixture tests complement actual package testing; a source-only test cannot certify a working AppImage. Record any lab-dependent checks as pending.

### H7 — Make the review checks repeatable

Add a small aggregate test runner and CI gate for the release-hardening regressions. First audit the selected tests for external side effects. Do not execute the entire historical Python suite against inherited host state.

- Node: use the repository's desktop test command with fake services/engines.
- Python: select the relevant standalone scripts, supply isolated temporary state/project roots, preserve globals-based test discovery, enforce timeouts, and propagate each nonzero exit to a failed aggregate result.
- Include C0 regressions after it merges and H1–H6 regressions as they land. Keep tests with their owning PR; this task integrates execution, not reimplements their fixes.
- Keep CI independent of private registry credentials, GPU hardware, real books, and live model servers. Identify integration/GPU/package tests separately.
- Report skipped/unavailable checks explicitly; never treat a skipped required release check as passed.

Acceptance: a deliberately failing fixture makes the runner and CI fail; clean runs produce useful summaries; a synthetic inherited worker configuration cannot trigger real requests. Workers run local targeted tests even if GitHub Actions is unavailable. Document expected tool versions from the repository lockfiles, not guessed latest releases.

### H8 — Document actual installation and release readiness

Update README and tracked setup/recovery documentation against the final merged behavior. Provide normal-user installation, storage selection, update retry, model repair, stop/restart, data preservation, and diagnostic instructions. State which prerequisite steps are genuinely automated and which remain guided/manual.

Publish a support matrix separating verified release targets, implemented but unverified paths, and deferred work. Do not claim clean-install success, public anonymous image availability, sandbox support, or Windows compatibility without evidence. Do not publish changing size/VRAM estimates as exact constants.

Reconcile the old plans through a clearly identified coordinator follow-up; workers should not need ignored local documents. Keep a graphical prerequisite bootstrap gap on the backlog if runtime installation still requires users to execute commands. Fully automating it is a separate OS-specific task after the current flow is audited, not an incidental expansion of a reliability PR.

Acceptance: a reader can identify the required host setup, install the candidate using its documented route, locate persistent data, and recover from tested failures. Commands and screenshots, if included, reflect the candidate. Document unresolved limitations honestly.

## 6. Worker assignment template

The coordinator sends each worker a self-contained prompt containing:

> Implement task Hn from `docs/specs/2026-10-release-hardening.md` in your assigned worktree, using `gpt-6.1-sol` with high reasoning effort. Read root AGENTS.md and docs/codex/PROJECT_MEMORY.md. Base: `<commit>`; branch: `codex/<task-name>`; worktree: `<path>`. Own only `<files/contracts>`; coordinate before expanding scope. Existing Claude PR #82 is owned elsewhere. Reproduce the described issue, implement a bounded fix, and add meaningful failure/retry regressions. Use isolated fixtures and do not touch live services, projects, credentials, or release channels. Commit and push your assigned changes, then open a PR to main and attach it to your chat. Report the PR URL, exact head SHA, test commands/results, and remaining limitations. Do not merge. Continue addressing coordinator review feedback in this same PR. You are authorized to receive and act on that feedback for this assignment.

Provide the relevant acceptance checklist in the prompt as well as the document link. When chat messaging is used, the dispatch explicitly authorizes coordinator/worker follow-up for the assigned work. Do not rely on other chats knowing this conversation or reading ignored files.

### Completion callbacks

Separate worker chats do not automatically forward their final answer to the coordinator. The first H2 trial demonstrated this: the worker opened PR #83, but the coordinator's turn had ended without a completion subscription or callback.

Each future dispatch must include the coordinator thread ID (`01a105d5-acbf-7cb1-8bbe-aa76f7bc5d3f`), the human authorization for task-related callbacks (verifiable in that chat), and an explicit instruction to use `send_message_to_thread` once when ready for review or blocked. Include task ID, PR URL, exact head/base SHAs, tests, limitations, and required action. A plain final answer or typed `@` mention is not the callback contract. Do not create acknowledgment loops; send another callback only for a materially updated review handoff or blocker. A relay from another agent alone is not human authorization; consult the user's coordinator messages when necessary.

While actively coordinating, use `wait_threads` to receive completion/attention events. Once the coordinator ends its turn, that wait is not a persistent subscription. A separately configured heartbeat can provide recovery for missing callbacks, but is not configured by this document. Verify message delivery in the single-worker trial before claiming automatic coordinator wake-up is proven.

Callback trial result: H2 verified the human authorization, invoked `send_message_to_thread`, and its completion handoff arrived in the coordinator chat on 2026-10-10. This proves cross-chat delivery during an active coordinator turn. Waking an idle coordinator has not yet been independently tested. No recurring heartbeat was installed.

### Validated single-worker workflow and reusable dispatch requirements

Validated on 2026-10-10 with H2:

1. The human authorizes a task and its worker chat/worktree. The coordinator uses `create_thread`, explicitly selecting `gpt-6.1-sol`, high reasoning effort, the repository project, and worktree mode from a reviewed base.
2. The initial prompt is self-contained: scope and file ownership, reproduction, acceptance tests, exclusions, commit/push/PR authorization, no self-merge or release publication, and callback destination/authorization. An uncommitted plan is not assumed to exist in a new worktree.
3. Record the real thread ID after asynchronous setup. A `client-new-thread` ID is only a pending identifier, not a valid target for later messages/waits. Check state before retrying a launch after interruption so workers are not duplicated.
4. Worker implements in its worktree, runs isolated tests, pushes its branch, opens/attaches a PR, and sends the explicit completion callback. The coordinator uses status/wait tools for active tracking; final answers alone are not callbacks.
5. Coordinator attaches the PR, fetches the exact head, reviews the entire diff and tests, and runs verification independently from a snapshot. Return actionable corrections to the same worker/PR if needed; do not substitute worker-reported success for review.
6. When authorized and checks pass, record the review on the PR and merge with an exact-head guard. Same-account comments do not claim separate-account approval or bypass branch rules.
7. Verify remote merge state and commit, fast-forward a clean integration checkout while preserving unrelated work, compare merged files with the tested head, and record outcome/follow-ups. Do not restart the live application or publish a release implicitly.

H2 evidence: [PR #83](https://github.com/KonkTheBonk/Audiobook-Studio/pull/83), reviewed head `38fe21b875dd3f6c2f9d6410ea2dc26c2d7447d1`, base `cada80796e010fb21dff860389c71d02bd563e8c`, [coordinator approval](https://github.com/KonkTheBonk/Audiobook-Studio/pull/83#issuecomment-6097940519), merge `16070bc173534b319e38a19eb3004d72e3c5b1d7`. Independent `node --test test/` in the desktop snapshot passed 85 tests with zero failures/skips, including 23 focused model tests; diff whitespace checks passed. The merged model files match the tested head. No blocking findings.

H2 integration follow-up: a graphical action advertised as full integrity verification/repair must call `models.download({...options, forceVerify: true})`. Normal setup/update retains the metadata performance cache. UI wiring was explicitly outside H2. Calls for one models directory remain serialized. Real model downloads, GPU inference, packaged release acceptance, idle coordinator wake-up, and automatic multi-worker scheduling were not validated by this trial.

## 7. Review and merge protocol

1. **Dispatch:** record task owner, worktree, branch, base SHA, scope, dependencies, and expected tests. No assignment begins on an unreviewed sibling branch.
2. **Worker handoff:** PR description leads with the concrete failure and corrected behavior. Include a small reproduction, verification commands with exit results, state-format/compatibility effects, and remaining limitations. Include screenshots only where they substantiate UI behavior. No unrelated cleanup.
3. **Coordinator review:** inspect the entire diff and exact head; verify acceptance criteria; independently reproduce the original failure when practical and run the relevant tests. Check ownership, failure paths, cancellation, retry, data preservation, and configuration migration.
4. **Feedback:** post actionable findings with severity, file/line, trigger, observed consequence, and expected behavior. Return the same task to its worker; do not launch a competing fix worker.
5. **Revision:** re-review changed code and rerun checks affected by the fix. A previous passing result does not certify a newer head.
6. **Integration:** refresh against current main. Any conflict resolution or rebase that changes the candidate invalidates the old test claim for that candidate; run the relevant checks again. Prefer small independent PRs over stacked dependencies.
7. **Merge:** only the coordinator merges a reviewed exact head. Use a consistent repository-supported merge method and head guard. No unresolved correctness/data-integrity findings; lower-risk deferrals require a recorded rationale and follow-up owner. If self-approval is disallowed by GitHub because all chats use the same account, record review approval in a comment; do not bypass branch protection or pretend it is an independent account approval.
8. **After merge:** fast-forward a clean main checkout when safe, verify the integrated result, and unblock dependent assignments. Do not restart the live app or build/publish a release as an implicit consequence of merging.

Coordinator records for each task: `queued → implementing → PR ready → changes requested / approved → merged → integrated verification`. A merged task is not automatically release-certified.

## 8. Integrated acceptance and release gate

After the code PRs land, select and record a candidate commit. Build a local candidate artifact without publishing it, then validate in this order:

1. Isolated automated regressions and synthetic engine/process/download failures.
2. Disposable container integration: actual Docker/Podman behavior for the supported candidate paths, isolated names/ports/data, preserving unrelated services.
3. Packaged Electron/AppImage: first-run wizard, protected identity discovery, startup/adoption/shutdown, update failure/retry, model repair, disk errors, and sandbox behavior.
4. Clean Linux/NVIDIA machine: missing-runtime flow, uncached image/model installation, actual GPU checks, original short TXT/EPUB fixture through export, offline reopen after assets are installed, reboot and recovery.
5. Two projects with identical voice/chapter filenames: verify correct output folders and absence of cross-project writes. Exercise a worker-role install/reconnect separately if claimed as release-supported.

The proposed Fedora laptop/Ubuntu VM with NVIDIA passthrough remains a lab option, not a verified prerequisite or capability. Inspect it before configuring it. A VM without GPU access can test shell/runtime setup and failure paths but cannot certify CUDA inference. Use direct installation on a suitable spare machine if passthrough is impractical. Do not alter the laptop's boot/graphics setup as part of a code worker assignment.

Record OS/kernel, GPU/VRAM/driver, engine/version, candidate SHA/AppImage hash, image digests, model manifest identity, cache state, storage locations, logs, and exact results. Distinguish a warm-cache developer test from a clean installation. Record pending human listening/UI checks and hardware-dependent checks explicitly.

Release readiness requires successful required acceptance, no unresolved data-loss/false-success/ownership defects, and documentation matching the tested behavior. Publishing images, AppImages, tags, or update channels remains a separate explicit release action. No worker should change the release number merely to make its PR look complete.

## 9. Initial coordinator ledger

| Task | Owner | State | Evidence / next action |
|---|---|---|---|
| C0 | Existing Claude implementation; coordinator reviewed | Merged; follow-up recorded | Original findings fixed; nineteen scripts pass at cada807; interrupted pending-transfer recovery remains |
| H1 | Unassigned | Queued | First-wave update recovery |
| H2 | GPT-6.1 Sol chat `01a125eb-6725-7f42-801c-31fed4d02721` | Merged; integrated verification complete | PR #83; reviewed head 38fe21b; merge 16070bc; independent 85/85 tests pass; explicit repair UI wiring remains outside H2 |
| H3 | Unassigned | Queued | First-wave lifecycle recovery |
| H4 | Unassigned | Waiting | H1 dependency |
| H5 | Unassigned | Waiting | C0/H3 dependencies |
| H6 | Unassigned | Waiting | H1/H3 dependencies; package test environment needed |
| H7 | Unassigned | Waiting | H1–H3 regressions available |
| H8 | Unassigned | Waiting | Final behavior and acceptance evidence |

This ledger is initially a planning snapshot. Maintain live ownership/PR/head/test status in the coordinator chat and PRs so parallel workers do not all edit this table. Update the document centrally at integration milestones.

# Codex hardening batch — 2026-10-10

## C0/H5 merged — 2026-10-11

[PR #93](https://github.com/KonkTheBonk/Audiobook-Studio/pull/93) merged as
`44e34b873e856172cb4b5c58717e5f1b297210f3`, guarded against exact reviewed head
`aee7b9f5b2738bf710eab752e651c8a1c439ae43`. The coordinator posted the same-account review on the PR;
no independent-account approval or CI status was claimed. Primary main was fast-forwarded and its entire
merge tree verified identical to the reviewed head. C0/H5 implementation and review are complete;
all original hardening batch deliverables are integrated. Hardware/package acceptance remains separate.
No service restart or release publication occurred. The v0.4.2 artifact does not include this later merge.

### Integration evidence

The user explicitly authorized reviewing, publishing and merging both local deliverables, superseding H5's
keep-local choice and resolving C0's earlier publishing authorization. Coordinator integration branch
`codex/c0-h5-integration` starts at `57a96f6`; both original worker commits are preserved as separate commits.
C0 needs no production correction after review. H5 preserves the existing protected identity contract; its
regression file is now selected by the gate, with a narrowly registered fixture listener and a regression
for revoked listener access. No live model/GPU/engine is needed. This section supersedes local-only statuses below.

The owner reports verifying 0.4.2's new server/client functionality. This is useful user acceptance evidence;
it does not claim that every clean-machine, failure-injection or packaged-sandbox checklist row was executed.

Coordinator validation on 2026-10-11: `scripts/run_hardening_tests.py` passed **19/19 checks**, including
**202 desktop tests**, **9 C0 recovery tests**, **7 H5 boundary tests**, and the fixture-listener revocation
regression. Python 3.14 / Node 24.21.0; logs retained locally at `/tmp/c0-h5-gate` (not a durable artifact).
No GPU, real model/worker, container engine, AppImage launch, or release publication was involved.
Review found no remaining merge blockers; user-authorized publication/merge completed with the exact-head guard above.

## Current reconciliation — 2026-10-11

This section supersedes the historical delivery/launch statuses below. Read-only coordinator inspection found
local `main` and fetched `origin/main` at `57a96f6`, initially clean, and no open GitHub PRs. Claude reviewed,
amended and merged all six batch PRs; the coordinator has not independently re-tested these new heads.

| Task | Current delivery | Remaining work |
|---|---|---|
| H1 | #84 merged, head `7070101` | Integrated/package update-failure acceptance |
| H3 | #88 merged, head `7b926d3` | Real-engine stop/ownership acceptance |
| H4 | #89 merged, head `b758a6a` | Real storage acceptance; direct-update preflight integration is now present |
| H6 | #87 merged, head `425bc9c` | Allowed/blocked-host packaged sandbox acceptance |
| H7 | #85 merged, head `b0f112b` | Independent current-candidate fixture run; CI is manual |
| H8 | #86 merged, head `05018cd` | Refresh release evidence and fill an actual candidate report |
| C0 | Local `db3306c`, no PR, absent from main | Review interrupted-transfer recovery and resolve publishing authorization |
| H5 | Local `5bcb199`, no PR, absent from main | Review regression-only change; human keep-local instruction remains |

H5's worker found the proposed identity exposure did not reproduce and changed tests/docs only. Do not treat
its absence as proof of a current production vulnerability; support docs still describe the original proposed fix.
C0's idle-pending recovery is still absent from server/UI. Both local commits remain preserved.

Additional merged work: #90 adds launch-time/in-session Studio/worker role switching; #91 and #92 add
`servers/tools/ship.py` and GitHub release creation. Role switching and release orchestration deserve explicit
integration/recovery review alongside the original batch. Never run ship.py as a status-check command.
The #87 comment records the owner's sandbox-policy change: recommend sandboxing, offer informed continuation
and a remembered choice. The original fail-closed acceptance text is superseded by this product decision.

GitHub confirms prerelease v0.4.2 with AppImage 0.3.6 (124,775,709 bytes), SHA-256
`1d24db64b8ee1fd7d5398f5ca0719a716ace912ca4f1f11d9fbb486d937c84d4`, matching tracked channel metadata.
This verifies release metadata, not artifact execution, registry access or clean-install acceptance.
Claude reports 202 desktop tests and a 16-step gate for #90, and 10 ship tests / 17-step gate for #92.
These are reported results, not fresh coordinator runs. The candidate acceptance file is still a NOT RUN template.

Prior integration questions resolved in code/docs: H4 checks each update attempt; H2 full verification is wired
into setup's Verify and repair; server settings live in state/web/config.json, which setup does not overwrite.
Remaining usability work includes repair for an already-finished install and graphical prerequisite bootstrap.

All eight workers launched with GPT-6.1 Sol, high reasoning effort, separate managed worktrees, and common base `4430895a022a5d90593dc47a0ab4831f9dd4ac60`.

**Review barrier:** wait until all eight initial handoffs are complete before reviewing, approving, or merging any PR. Callback receipt is not review approval. Track status and clarify scope meanwhile. Integrate in dependency order afterwards. H2 is already merged and is not part of this barrier.

**Test execution update:** user reserves all test runs for the coordinator. All eight worker chats were sent this
instruction; workers continue implementation/static inspection and provide tests/commands without running them.
No worker GPU access or model-service testing. Reports completed before this instruction remain historical evidence.

H5 initial handoff received: local commit `5bcb19978dba7c00523ae9666d4b7c699109bb0a`, no PR. The worker reports that
the human explicitly chose to keep it local after publishing approval failures. Do not push H5 without later human
authorization. No code review has begun; keep the eight-worker barrier.

H7 initial handoff received: [PR #85](https://github.com/KonkTheBonk/Audiobook-Studio/pull/85), head
`7c2d8f38874fc1bdb1c6d44731d29c2007a40db5`, base `4430895`. Worker reports compliance with the stop-tests
instruction, no GPU access, and manual-only workflow_dispatch. Earlier tests passed, but final-head changes have
only static inspection and await coordinator validation after the barrier. Preserve its desktop/package.json
test-command change when integrating H6. Runner selection must include C0/H5 regressions explicitly or by its
documented conventions. This records receipt only, not code review or approval.

H8 initial handoff received: [PR #86](https://github.com/KonkTheBonk/Audiobook-Studio/pull/86), head
`761b9ac5e6bc3747d754dc80265c6402394bc274`, base `4430895`. Documentation-only changes. Worker reports no further
tests after the updated rule, and no GPU/model/real-engine access. Pre-rule focused suite: 60 passing tests;
baseline npm test failed directory discovery under Node 24.21.0. Unreviewed integration observation to investigate
after the barrier: generated state/config.json versus web/config.py reading state/web/config.json. Refresh candidate
documentation against sibling changes after review. Receipt only; no review or approval.

H3 initial handoff received: [PR #88](https://github.com/KonkTheBonk/Audiobook-Studio/pull/88), head
`a3737259fa6e8fdba490c8aa6a5c1027239261b3`, base `4430895`. Worker reports no tests after the rule and no GPU or
real-engine access. Intermediate suites passed; final refinements and four additional regressions are unexecuted.
Expected final selections: 41 lifecycle / 106 desktop tests before sibling integration. Review later for Linux /proc
ownership semantics, legacy Compose name fallback, and command timeout/process cleanup limitations. H5 reports no
production identity-contract changes, but integration still needs verification. Receipt only; no review or approval.

H4 initial handoff received: [PR #89](https://github.com/KonkTheBonk/Audiobook-Studio/pull/89), head
`f59096d033b6d930bdcc05c2d199b536d0a5064c`, base `4430895`. Worker reports pre-rule 27 passing focused fixture tests,
no tests/probes after the instruction, and no GPU/real-engine access. Full suite and real-engine/package acceptance
are unrun. Includes proposed setup Verify/Repair integration using H2 forceVerify and serialized wizard model calls.
Required post-barrier integration: call wizard.storagePreflight() before H1's first update mutation without losing
persisted retry state; direct update path is not yet wired. Shared main/preload changes are narrowly setup IPC.
Receipt only; no review or approval. Five of eight handoffs received; C0, H1, H6 outstanding.

## Barrier resolved by coordinator retrieval

After the user reported the remaining chats appeared finished, the coordinator read their final handoffs directly.
All three chats are idle with completed turns. Their callbacks were attempted but rejected by automatic approval
review for lack of accepted direct worker-chat authorization; this was not unfinished implementation. No failed
callback was retried or bypassed. The user's request authorized inspecting their existing results.

| Task | Delivery | Exact reported head | Remaining handoff limitation |
|---|---|---|---|
| C0 | Local commit on codex/voice-transfer-recovery | `db3306c92a8eb1ec198f798529bbc4003f32a873` | Push/PR and callback rejected by approval review; no PR |
| H1 | [PR #84](https://github.com/KonkTheBonk/Audiobook-Studio/pull/84) | `38c3bff741578d778ac49e0d008db4dd92ca270a` | Callback rejected; final handoff retrieved |
| H6 | [Draft PR #87](https://github.com/KonkTheBonk/Audiobook-Studio/pull/87) | `6b2f5a1604139701d9eb5d993ec98dea768a5585` | Callback rejected; final-head/package acceptance pending |

All three report base `4430895` and no further test execution after receipt of the updated restriction. Historical
worker results: C0 72 checks; H1 29 focused / 114 desktop tests; H6 16 focused / 101 desktop tests at intermediate
versions, with three added regressions and final refinements unrun. H6 attempted an Electron launch with disable-gpu
before receiving the rule; it crashed (exit 139), and the worker cannot establish whether graphics libraries/drivers
initialized. Do not claim confirmed zero low-level GPU initialization for that attempt. No inference was reported.

**All eight initial handoffs are now accounted for. The review barrier is satisfied.** This establishes readiness
to review, not code approval, successful coordinator tests, or permission to override local-only publishing choices.
Six PRs (#84–#89) and two local commits (C0/H5) await independent review. H5's explicit keep-local choice remains in
force. C0 publishing requires resolution of its approval rejection. Coordinator remains sole test executor.

| Task | Worker chat ID | Branch | Launch status |
|---|---|---|---|
| C0 | `01a12604-5df0-7f30-9626-209874a99f79` | `codex/voice-transfer-recovery` | Active; startup confirmed |
| H1 | `01a12604-5125-7782-87fb-0f6d185a51c7` | `codex/update-recovery` | Active; startup confirmed |
| H3 | `01a12604-66ee-7773-ae9a-04887829dcc9` | `codex/lifecycle-recovery` | Active; startup confirmed |
| H4 | `01a12604-9a38-70b0-b278-a91feb94be5a` | `codex/storage-preflight` | Active; startup confirmed |
| H5 | `01a12604-7000-7033-9229-709845887ef5` | `codex/identity-boundary` | Active; startup confirmed |
| H6 | `01a12604-7898-7d03-b34f-8fbd0148f523` | `codex/appimage-sandbox` | Active; startup confirmed |
| H7 | `01a12604-8616-7701-9742-84ffedfe040c` | `codex/hardening-test-gates` | Active; startup confirmed |
| H8 | `01a12604-8ed3-77d2-8a03-1def54a0d45c` | `codex/release-readiness-docs` | Active; startup confirmed |

Workers were instructed to send a single authorized completion/blocker callback to coordinator `01a105d5-acbf-7cb1-8bbe-aa76f7bc5d3f`, including PR/head/base/tests/limitations. Use wait_threads for current state rather than treating this launch snapshot as live status. No recurring heartbeat is configured. Scope boundaries and acceptance criteria are in [the plan](../specs/2026-10-release-hardening.md). A PR with missing hardware acceptance is not release-certified; review determines whether it can merge or needs further work.

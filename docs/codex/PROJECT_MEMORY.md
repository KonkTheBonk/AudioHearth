# Codex project memory — AudioHearth

Updated: 2026-10-16. Maintained project notes, explicitly read through root `AGENTS.md`; this filename is a project
convention, not a built-in automatic-memory filename. Do not store private book data, credentials, or transcripts.

## Rendered voice fingerprints (#56) — 2026-10-16

Implementation branch `codex/fix-rendered-voice-fingerprints`, based on merged
main `af3f78f486124d452925c3ddff8339e760846205`. Qwen synthesis now uses one
result-entry builder that records voice name/fingerprint on normal and repaired
successes as well as failures, including recursive OOM splits. Pooled chapter
manifest distribution preserves those fields. Existing chunk hashes and legacy
unstamped-entry grandfathering stay unchanged; this does not identify the voice
used by old unstamped audio retroactively.
Coordinator validation: the old implementation failed three new render/replace
regressions; the final fingerprint script passes five tests, including real
runaway repair and pooled chapter persistence with stubbed synthesis. Six focused
narration fixture scripts passed; guarded gate passed 28/28 checks including
209 desktop tests. No GPU/model/worker service, real container, live audiobook
state, package build or release acceptance was exercised. Independent review
and merge remain required; consult the live PR list for current status.

## Volume cluster membership safety (#69) — 2026-10-16

Implementation branch `codex/fix-volume-cluster-membership`, based on
`3b4536e76a397e94f26f905dcef4dbe101b6a62c` after the revamp fixes merged.
Deleting volume artifacts invalidates the whole/leftover clustering checkpoint
before removing notes. A rename refreshes reuse only after matching the old
checkpoint to a before-snapshot and verifying unchanged note content under the
new identities; numeric membership is remapped when sorted note order changes.
Only previously matching profile hashes are refreshed. Frozen cast/voice identity
is preserved; this does not reconstruct data already corrupted by an older run.
Coordinator validation: 11 new membership regressions; 12 focused fixture scripts
passed (project-layout uses the release suite's isolated environment); the guarded
gate passed 27/27 checks including 209 desktop tests. No GPU/model/worker service,
real container, live data, service restart, package build or release publication.
PR #126 was independently merged as
`af3f78f486124d452925c3ddff8339e760846205`; its integrated tree matched the tested
head `84b9200baf2ad8fd450c8b0a0bac4ffd9458f745`.

## Revamp review follow-ups — 2026-10-16

Reviewed `a4629bd` (v0.4.19), then PR #117 at `e68b76a`. Owner authorized isolated
implementation branches and one PR per fix, with independent review/merge;
no self-merge, release publication or live service changes. Primary main stays
untouched by this chat. Consult the [current PR list](https://github.com/KonkTheBonk/AudioHearth/pulls)
and each PR's latest description for current implementation/review state and
exact validation; do not infer readiness from this dated note. Worker catch-up
must recover during running jobs: serialize setup pushes with project switches
and Applies rather than taking the global job reservation. Retain the full
release Python suite and isolate model URLs/endpoint state per test.

Docker's new `konkthebonk/audiohearth` manifests/channel are anonymously readable;
GitHub still reports private. Maintainer clarification (2026-10-16): release
0.4.19 temporarily bridged the old `audiobook-studio:channel`; one of the two
existing installations updated across it to app 0.3.12, the other did not and
was recovered by hand after the old repository was intentionally deleted
(2026-10-23; app 0.3.13 added Check for updates to the error screen for it). A friend received the new AppImage directly. This is
maintainer-reported deployment history, not independently reconstructed acceptance.
Any remaining app through 0.3.11 needs the current AppImage installed manually;
keep the retired registry repository retired. App 0.3.12 uses the new channel;
v0.4.19 package hash matches GitHub/channel. The published Studio archive lacks
`AI Prompts/`; the merged source-packaging fix affects future artifacts until a
new Studio image is published.



## C0/H5 completed — 2026-10-11

User explicitly authorized publishing and merging both local deliverables, superseding the earlier H5 keep-local
instruction. [PR #93](https://github.com/KonkTheBonk/AudioHearth/pull/93) merged as
`44e34b873e856172cb4b5c58717e5f1b297210f3` from reviewed head `aee7b9f5b2738bf710eab752e651c8a1c439ae43`
with an exact-head guard. Same-account coordinator review is posted on the PR. Primary main was fast-forwarded;
the merge tree matched the reviewed head in full. All original batch deliverables are now integrated.

Coordinator gate: **19/19 checks passed**, including **202 desktop tests**, **9 C0 recovery tests**, **7 H5 boundary
tests**, and fixture-listener revocation. Python 3.14 / Node 24.21.0. No GPU, model/worker service, real container,
AppImage launch or release publication. H5 confirms existing protection; it does not change production authentication.
C0 exposes safe idle-pending retry and rechecks under book reservation/cast lock. H5 is selected by the gate and
its ephemeral HTTP listener is narrowly allowed. Detailed evidence: [batch ledger](BATCH_STATUS.md).

The owner reports verifying 0.4.2 server/client functionality. Do not extend that to unreported clean-machine,
sandbox or failure-recovery scenarios. The later C0/H5 merge is not in the already-published 0.4.2 artifact.
Historical local-only/pending statuses below are superseded by this completed record.

## Latest reconciliation — 2026-10-11

Main/origin are `57a96f6`; GitHub has no open PRs. Claude merged H1/H3/H4/H6/H7/H8 (#84–#89),
then role switching (#90) and release automation (#91–#92). C0 `db3306c` and H5 `5bcb199` remain local,
not integrated; H5's explicit keep-local instruction persists. Its worker change is regression coverage, not a
production identity fix. See [current batch reconciliation](BATCH_STATUS.md) for heads, evidence and remaining work.
GitHub v0.4.2 is a published prerelease with AppImage 0.3.6; metadata matches servers/channel.json.
No fresh tests, GPU probes, services or publication were triggered during this reconciliation. Claude's reported
fixture passes do not establish clean-machine/package acceptance. All such acceptance remains unrecorded.
The sandbox policy now permits user-approved continuation (PR #87 owner-requested revision); historical
fail-closed wording is superseded. H4 update preflight and H2 setup repair UI are integrated; settings-path concern
was resolved without a server change. Earlier pending-PR statuses below are historical, not current instructions.

## User preferences and role

- User update on 2026-10-10: only the coordinator may trigger tests. Workers must not run even fixture-only tests,
  GPU probes, inference/model services, package launches, or smoke checks. They write tests and provide commands
  for coordinator execution. This was broadcast to all eight batch chats; preserve pre-update test reports separately.

- Keep Codex and Claude workflows separate. Codex reads `AGENTS.md` and this file. Claude owns `CLAUDE.md`.
- Codex's main role in release hardening is reviewer/coordinator. Authorized implementation workers get separate
  GPT-6.1 Sol chats, high reasoning effort, isolated worktrees, bounded tasks, and individual PRs.
- The coordinator reviews/tests exact heads, gives feedback to the same workers, and merges when authorized.
  Workers never self-merge or publish releases. Preserve existing work on Claude's branch.
- The single-worker proof of concept completed. On 2026-10-10 the user authorized committing/pushing this setup and
  launching all eight remaining assignments (C0 follow-up, H1/H3/H4/H5/H6/H7/H8) together, with review only after all
  workers finish. Track callbacks/status during execution; hold PR review/approval/merge until the batch barrier.
  Integrate in dependency order afterwards. This supersedes the earlier three-worker scheduling preference.

## Workflow evidence

Detailed plan and reusable dispatch/review protocol: [Release hardening](../specs/2026-10-release-hardening.md).

The eight-worker batch is now launched. [Batch roster](BATCH_STATUS.md) records the real chat IDs and the mandatory
all-workers-finished review barrier. All eight were confirmed active at the common base 4430895; refresh their status
before deciding the barrier is satisfied. Do not begin PR review on the first completion callback.

Batch handoff update: all eight initial handoffs are now accounted for. The coordinator retrieved C0/H1/H6 final
answers after their callbacks were rejected by approval review for missing accepted direct worker-chat authorization.
The review barrier is satisfied; implementation is not yet approved. Six PRs (#84–#89) plus local C0/H5 commits await
review. H5 has a human keep-local instruction; do not publish it. C0 push was approval-blocked. Callback delivery is
not reliable solely from relayed authorization: coordinator status inspection is the fallback, not a promise that
every worker callback will be accepted. See BATCH_STATUS.md for heads and test limitations.

- Coordinator chat: `01a105d5-acbf-7cb1-8bbe-aa76f7bc5d3f`.
- H2 worker chat: `01a125eb-6725-7f42-801c-31fed4d02721`, title **H2 — Model integrity proof of concept**.
- Worker managed worktree: `~/.codex/worktrees/42ca/ai-audiobook`; branch `codex/model-integrity`.
- The first dispatch omitted a completion callback, so the worker's final answer did not notify this chat.
  An explicit `send_message_to_thread` handoff was then authorized, sent, and received during an active coordinator
  turn. Future dispatches must include this callback contract and verifiable human authorization. Avoid reply loops.
- `wait_threads` supports active coordination; an ended turn is not a persistent subscription. Idle wake-up has not
  been independently tested. No heartbeat monitoring was configured. Do not claim autonomous follow-up beyond this.
- On an interrupted launch, check existing chats before creating another. Resolve the real thread ID after setup;
  a pending `client-new-thread` ID is not a target for subsequent messaging.

## Reviewed/merged baseline

These are historical verification records; fetch current refs before assigning new work.

- [PR #82](https://github.com/KonkTheBonk/AudioHearth/pull/82), Claude pipeline changes: user merged as
  `cada80796e010fb21dff860389c71d02bd563e8c`, including fixes at `b8925c3` for busy merge/fold mutation and zero-edit
  rewrite acceptance. Coordinator independently ran nineteen isolated regression scripts successfully.
- Remaining #82 follow-up: server exit during voice copying can strand a persisted `pending` transfer with no live
  job; the UI only exposes Retry for `failed`. Reconcile or allow safe retry when idle, retaining job reservation.
  Identified by code review; crash-injection acceptance remains to be added.
- [PR #83](https://github.com/KonkTheBonk/AudioHearth/pull/83), H2 model integrity: reviewed head
  `38fe21b875dd3f6c2f9d6410ea2dc26c2d7447d1`; merged by coordinator as
  `16070bc173534b319e38a19eb3004d72e3c5b1d7`. Independent desktop suite: 85 passed, zero failed/skipped, including
  23 model tests. No blocking findings; merged model files matched the tested head.
- H2 API: `models.download({...options, forceVerify: true})` verifies all selected bytes and repairs corruption.
  Default calls retain a stronger metadata/provenance cache. Explicit graphical Repair integration remains outside
  that PR; an action advertised as full verification must pass the flag. Serialize calls for a shared models directory.
- Primary checkout was fast-forwarded to `16070bc` after the merge. No live service restart or release publication.

## Remaining hardening work

Consult the plan for acceptance criteria and dependency order:

- H1: update retry must not falsely succeed after failed startup/checks overwrote Compose configuration.
- H3: retain container ownership on unknown stop/inspect results; validate descendant-process cleanup.
- H4: storage checks must cover the actual model and engine-image filesystems.
- H5: minimize unauthenticated identity details while preserving desktop discovery/protected access.
- H6: validate AppImage sandbox behavior and explicit recovery.
- H7: repeatable isolated regression/CI gates.
- H8: installation/recovery/support documentation based on measured acceptance.

The implemented architecture has separate Studio/model Compose projects, Docker/Podman paths, multiple GPU support,
and remote workers. Earlier ignored local deployment plans may describe a narrower or different design. Preserve
working paths; distinguish implemented capabilities from clean-machine/GPU/package certification. The proposed
Fedora laptop/Ubuntu GPU-passthrough lab has not been validated by these reviews.

## Public-release licence preparation — 2026-10-11 (local worktree)

Owner chose AGPL-3.0-or-later for original code and copyright attribution KonkTheBonk
(public name since 2026-10-15), confirmed no known competing ownership, and prioritised privacy/autonomy.
Keep crawler and Breeze selection; remove/replace bundled Breeze clips, keep
acknowledgements local, and review AI marking without tracking. Work is uncommitted
on `codex/public-release-legal`, base a8fbd05689c76b638d2621afb4395573641f6905;
primary main remains untouched. Legal/ contains licence copies, evidence inventories
and per-artifact scope; private guide is local/legal-public-release-plan.md (ignored).
All 36 Studio package versions have local licence evidence; 266/284 npm entries have
collected texts, with build/runtime distinction unresolved. Seed-VC matches compared
upstream 51383efd except documented rmvpe patch; Qwen provenance remains open.
Pinned Breeze model licence retrieval is now resolved. No image/source compliance
clearance, builds, model downloads, inference, services, commit/push or publication.

Scope correction (same date): broad local Python/npm licence copies and inventories
moved to ignored local/legal-audit/2026-10-11-dependency-collection/ in main and
worktree. Public Legal/ now documents distributed-material scope and preserves
selected vendored/upstream texts. Existing app.asar inspected statically: 26 files,
app 0.3.6, no node_modules; runtime notices present beside it. This is not final
AppImage certification. Unused build-tool licence gaps are not release blockers.
Preserve existing package notices; do not ship all development dependency notices.


Container inspection (2026-10-11): nine release-0.4.2 Linux amd64 images inspected
without execution: seven local images and two registry-streamed llama.cpp images.
Studio registry config digest matches local ID; six custom model RepoDigests match.
Tracked application files match tagged commits (Studio172/Breeze38/Qwen21/Seed72).
Missing original-code grant and relevant vendored notices; eight Breeze WAVs and
unrar still in Studio. Existing system/font and many dependency notices retained.
See local/legal-audit/public-document-drafts/CONTAINER_INSPECTION.md; raw evidence remains ignored under local/legal-audit/.
Source/GPU/native-component review and rebuilt-artifact verification remain open.
No builds, services, GPU queries, commits, pushes or publication in this inspection.

## Legal packaging update — 2026-10-12

Owner explicitly authorized rebuilding and publishing an update for installed users.
PR #94 implements the original-code AGPL grant, readable ATTRIBUTION.md, selected
Legal/ texts and per-artifact bundles. Detailed audit/planning reports remain ignored
under local/legal-audit/; the master Legal/ directory is not copied wholesale into
images. All nine images retain dependency notices and receive /app/Legal with an
installed-notice index and tracked application source archive. Desktop 0.3.7 includes
its bundle and About-menu access; development-only npm dependencies are not shipped.

Coordinator isolated gate: 20/20 checks passed (including 202 desktop tests).
Subsequent focused legal tests: 5/5, including real temporary Git history proving
Studio exclusions cannot hide shared legal-tool changes. All nine final images built
from 357813b and passed installed-notice hashes, source archive checks and runtime
configuration preservation. Earlier package checks matched all seven Python locks.
No inference, GPU acceptance or clean-machine certification is claimed.

Release target: 0.4.3 / desktop 0.3.7; publication status must be checked against
servers/channel.json and GitHub. Repo remains private. This incremental packaging
update does not clear outstanding third-party Corresponding Source delivery,
native/GPU redistribution/compatibility, remaining provenance, Breeze reference
recording replacement, unrar removal or other public-release review tasks.


Release publication evidence — 2026-10-12: PR #94 merged as cfcb91d5 with an
exact-head guard; main matched reviewed head 1817e791. Desktop AppImage inspection
passed licence/source contents, Electron/Chromium notices, launcher, version and
exact nine-image manifest checks. Update channel 0.4.3 / app 0.3.7 published at
sha256:7e12907d28ffe26610d129d2e3bb4ae60a7c0b7efa862be4a58f2b3a35f8b0be.
AppImage SHA-256: 8c4d8e17785bac442d57620eb895c20fac2c0aa628a66b8db5515d4b02d85ad4.
No installed application services were started or restarted during this task.

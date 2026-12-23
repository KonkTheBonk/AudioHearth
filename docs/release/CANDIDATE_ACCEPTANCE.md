# Candidate acceptance report template

Copy this template into a report for **one exact integrated candidate**. This file is a checklist, not a pass report. The docs describe `main` at `05491c28631f340b9626a3f8ada4034e4777c8c9` (2026-10-10); the C0/H5 source follow-up is now implemented with fixture coverage (see the batch ledger), while hardware/package acceptance remains unrecorded. The owner separately reports verifying 0.4.2 server/client functionality. See [hardening status](SUPPORT.md#hardening-status). Leave unperformed checks as **NOT RUN**, never inferred PASS. Link evidence for each result; record BLOCKED/FAIL and the exact reason when applicable.

## Candidate and lab record

| Field | Record |
|---|---|
| Date/operator/report location | NOT RECORDED |
| Integrated candidate full Git SHA; clean/dirty tree | NOT SELECTED |
| Included PR heads/merge SHAs | NOT RECORDED |
| App version / release ID | NOT RECORDED |
| Local AppImage file / SHA-256 / architecture | NOT BUILT |
| Build command, Node/Electron/builder versions and build log | NOT RUN |
| Image refs with actual digests / manifest SHA-256 | NOT RECORDED |
| Exact model manifest SHA-256, repos/revisions/checksum algorithms | NOT RECORDED |
| OS/distribution version, kernel, desktop/session | NOT RECORDED |
| GPU(s), VRAM, driver; CUDA/CDI or ROCm target | NOT RECORDED |
| Engine and Compose versions, rootless/rootful mode | NOT RECORDED |
| Install, Books, model and engine-store paths/filesystems/free space | NOT RECORDED |
| Runtime, toolkit, groups and sandbox prerequisites at start | NOT RECORDED |
| Empty/warm caches; pre-existing images/models | NOT RECORDED |
| Role, isolated service/network identities and ports | NOT RECORDED |
| Original/synthetic fixture identity and hash | NOT RECORDED |
| Logs/screenshots/listening evidence (redacted) | NOT RECORDED |
| Backups and restore evidence | NOT RECORDED |

**Execution owner:** the maintainer, or whoever they assign to the lab. Fixture results so far are in [test evidence](SUPPORT.md#test-evidence).

Use a dedicated disposable host/VM or suitable spare machine, isolated state/data and original short TXT/EPUB fixtures. Ordinary tests must stub model/worker HTTP and use fake engines; run real container/GPU checks only in the explicit lab stage. Never borrow production book data, modify the live installation, prune engine-wide data or stop unrelated services. Generated Compose uses fixed project/container/network names; separate folders alone do not isolate two installations on one engine. Reserve the candidate's UI port 8000 on the lab host.

The proposed Fedora laptop with an Ubuntu VM and NVIDIA passthrough is an **unvalidated lab option**. Before configuration, inspect hardware/firmware virtualization, IOMMU groups, GPU availability/host display dependence, driver and guest access, available disk space and recoverable snapshots. Obtain host-owner approval for boot/graphics changes separately. A VM without GPU access can validate shell/runtime/error handling but cannot pass CUDA inference. If passthrough is impractical, use a spare physical GPU host; document the decision. H8 made no boot, driver, runtime or VM changes.

## Execute in order

Record actual command/actions, exit status, expected/observed behavior and log paths in the report. Required target checks must pass; optional paths may be excluded only with a documented scope decision and support-matrix update.

| ID | Exact acceptance action and expected evidence | Result |
|---|---|---|
| A1 | Run `scripts/run_hardening_tests.py` (see [hardening-gate.md](../testing/hardening-gate.md)) at the candidate SHA. Record candidate SHA, command, test counts/exits and skipped tests; inspect isolation before running historical scripts. | NOT RUN |
| A2 | Exercise fake-engine/download/process failure fixtures for update after Compose write, unknown stop inspection, leader-exit descendants, model corruption/range/cancel and capacity unknown states. Include C0 fresh-registry pending transfer and active-transfer busy cases. No real engine/model calls. | NOT RUN |
| A3 | Verify merged files/behavior match the reviewed heads; inspect integration of H1/H3/H4/H5/H6 and the full Repair action. Confirm that `state/web/config.json` (server settings) survives setup re-run and update. Reconcile docs with final UI labels and commands. | NOT RUN |
| B1 | On the disposable host, inspect engine/Compose versions, GPU toolkit/CDI/groups and engine image-store path; confirm unrelated services/state before testing. Select exact claimed Docker/Podman paths. | NOT RUN |
| B2 | With that engine and isolated synthetic data, perform container startup/health, stop, detach/adopt, engine unavailable/unknown inspect, retry, leader-exit cleanup and unrelated-container/process preservation. Record before/after state. | NOT RUN |
| B3 | Test Studio health/discovery and protected password/link read-only access: unauthenticated identity has only intended discovery data; no paths/PID/jobs leak; desktop adoption/job awareness and container health still work. Spoofed proxy headers do not grant privilege. | NOT RUN |
| C1 | Build the exact candidate AppImage locally without publishing; hash it and retain build logs. Launch normally on each claimed host. Check FUSE/runtime and Chromium sandbox status, renderer/IPC/navigation restrictions and diagnostic recovery. A launch using unapproved --no-sandbox does not pass normal sandbox acceptance. | NOT RUN |
| C2 | In the packaged UI, start with no saved setup; traverse role/cards/engine/folders/install/licences/models/check/finish. Record manual commands required (no registry login may be asked for), health/GPU/smoke results and resulting install/setup records. Exercise pause/relaunch/retry. | NOT RUN |
| C3 | Exercise model disk and engine-store disks separately: low free space, unwritable path, shared filesystem and inaccessible/unknown engine capacity. Confirm truthful blockers/choices and no half-applied success. | NOT RUN |
| C4 | Use a disposable pinned model copy with same-size corruption after prior verification. Invoke graphical full Repair; prove every selected file is hashed, corrupted bytes repaired, unowned files kept, failures/cancellation reported and retry works. Verify serialization with setup/update. API-only tests do not pass graphical acceptance. | NOT RUN |
| C5 | Through a local fixture release/channel (no published channel changes), fail after Compose write, after recreate and during health/smoke; retry in-session and after app restart. Cover Studio-only, model-service and worker-role changes; disabled services/custom presets survive. Release stamp/success appears only after all outstanding checks succeed. | NOT RUN |
| C6 | Test AppImage download/hash mismatch/replacement/relaunch and unwritable artifact location with fixture metadata; preserve known-good app/data. Record rollback limitations; do not claim automatic rollback. | NOT RUN |
| D1 | Clean Linux/NVIDIA target with uncached assets: install from the documented route, including missing runtime/toolkit/group flow. Record all manual work and downloads. A warm-cache developer run does not pass this row. | NOT RUN |
| D2 | Run all selected real GPU health and smoke checks on that host, recording driver/card/manifest identity and actual resource use. Confirm architecture/VRAM selection and errors without model access. | NOT RUN |
| D3 | Import original short TXT and EPUB fixtures, process cast/script, generate voices, render and export. Inspect .m4b metadata/chapter markers and listen to representative audio. Record UI/ear checks separately from automated ones. | NOT RUN |
| D4 | After required assets are installed, disconnect internet and reopen/render the local fixture where supported; distinguish optional update checks/crawling from local inference. Reboot, reopen projects, adopt/restart services and resume interrupted work. | NOT RUN |
| D5 | Create two projects with identical character/voice/chapter file names. Render each, compare output roots and confirm no writes/cached voice cross-contamination. Exercise both backend trees if both are claimed. | NOT RUN |
| D6 | Interrupt a fixture voice copy, restart with a fresh job registry and safely retry idle pending/failed transfer. Active transfer must not duplicate or mutate on busy rejection. Verify original voices and ledger state. | NOT RUN |
| D7 | Archive a fixture project and restore into a separate folder. Verify manifest, voices/sidecars, cast, rewrite ledgers, both audio trees, exports and decoded PCM; restart and use the restored project. Confirm full machine-state backups preserve presets/endpoints/settings. | NOT RUN |
| E1 | For any claimed AMD/multi-GPU/second-engine/worker/sharing path, repeat applicable B–D checks independently. Worker role requires authenticated connect, mirror isolation, reboot/reconnect and update retry from the Studio machine. | NOT RUN |
| E2 | Verify artifact/image/bootstrap access as an ordinary authorized user; if public anonymous distribution is claimed, separately test anonymous download/manifest access without saved credentials. Recheck release visibility at acceptance time. | NOT RUN |

## Result and release decision

- Required target scope: NOT SELECTED.
- Passed / failed / blocked / not-run checks: NOT RECORDED.
- Outstanding defects, severity and owner: NOT RECORDED.
- Human UI/listening checks: NOT RUN.
- Hardware/driver/package-dependent exclusions: NOT RECORDED.
- Documentation reconciliation and support-matrix update: NOT COMPLETE.
- Clean-install readiness decision and reviewer: NOT MADE.
- Release publication/channel/tag approval: NOT REQUESTED BY THIS TEMPLATE.

Release readiness requires successful acceptance for required targets, accurate recovery/support docs, and no unresolved data-loss, false-success or ownership defects. Keep deferred scope and unknown capacity/runtime/sandbox behavior explicit. Publishing images, AppImages, tags or update channels remains a separate action; filling in this report or merging documentation does not authorize publication.

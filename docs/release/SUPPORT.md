# Support paths and release evidence

Evidence date: **2026-10-10**. Documentation/code baseline: `4430895a022a5d90593dc47a0ab4831f9dd4ac60`, including reviewed pipeline PR #82 and model-integrity PR #83. No integrated hardening candidate is selected by this document. A source path, historical developer run, and fixture test are different kinds of evidence; none substitutes for the [candidate acceptance report](CANDIDATE_ACCEPTANCE.md).

## Support matrix

**Verified release targets: none certified by this H8 audit.** Linux x86_64/NVIDIA is the intended first clean-machine/AppImage acceptance target. This statement concerns release acceptance, not whether the existing developer installation works.

| Path | Evidence available | Status and missing acceptance |
|---|---|---|
| Linux x86_64, NVIDIA, Qwen + seed-vc | Existing README records end-to-end books on a 16 GB RTX 4070 Ti SUPER; `servers/README.md` records developer checks. CUDA manifests, card filtering, Compose/setup and fixtures exist. | Implemented/developer-used; clean install, candidate drivers, packaged sandbox, restart/update and export/listening acceptance not performed by H8. |
| Linux x86_64, NVIDIA, Breeze | README records a developer serial rendered with Breeze; pinned model/image path and fixtures exist. | Implemented/developer-used; same package/clean-machine gaps. Licence applies to generated outputs; see [NOTICE](../../servers/NOTICE.md). |
| Linux AMD/ROCm (`gfx1201`) | `servers/README.md` records R9700 developer checks. Manifest/hardware tests select the exact target. | Implemented for listed images; clean-machine/package certification pending. Other gfx targets are not implied. |
| Multiple cards and mixed NVIDIA/AMD | Compose renders services per card; desktop fixtures cover card filtering and layout. Historical developer evidence uses two cards. | Implemented; exact candidate scheduling/VRAM/workload acceptance pending. No blanket GPU-family support. |
| Docker + Compose plugin | Wizard runtime/CDI/group checks and generated configuration are fixture-covered. | Implemented; real daemon permissions, GPU access, storage-root measurement and recovery on candidate hosts pending. |
| Rootless Podman + podman-compose | Wizard/runtime/controller/Compose paths and fake lifecycle tests exist. | Implemented/developer-used; real-engine candidate acceptance pending, including engine failure/unknown stop behavior. |
| Fedora, Debian/Ubuntu, Arch families | `engine.js` selects guidance by OS family; synthetic prerequisite tests exist. | Guided commands implemented; host package/runtime/bootstrap acceptance pending. No certified distribution/version range. |
| Worker role and remote cards | Agent, token, mirrored project roots and separate wizard role exist. | Implemented; real reconnect/reboot/update and two-project isolation acceptance pending. Token handling is not a substitute for host/network acceptance. |
| Protected read-only web sharing | `web/access.py` implements password/link and read-only controls. | Implemented; public identity boundary and desktop protected adoption need H5/H3 integration and acceptance. |
| AppImage on Linux | `desktop/package.json` has an AppImage build target; historical prerelease assets exist. | Build path implemented; no H8 build/launch, FUSE or sandbox acceptance. H6 candidate diagnostics/recovery pending. |
| Source web / Electron development | `run.sh`, Python dependencies and desktop scripts inspected. | Documented development route; no fresh dependency install/server launch by H8. Does not install a runtime for users. |
| CPU-only full wizard installation | Wizard requires compatible cards and selected LLM/TTS kinds. | No certified CPU-only wizard route. External endpoints/source experiments do not establish one. |
| Windows, macOS, Linux ARM64 | Baseline runtime uses Linux paths/tools and package target is Linux. | Deferred/no certified installation route. Do not advertise compatibility from Electron alone. |

Historical evidence above is retained from tracked documentation, not remeasured by this worker. Hardware scan tests use invented cards; test names referring to a laptop/workstation are fixtures. Sizes in manifests and batch/VRAM figures from the development machine are estimates/evidence for those inputs, not constants for every release or machine.

## Distribution visibility

Read-only checks on 2026-10-10 used the existing GitHub access, without login or publication changes:

- GitHub repository API reported `private: true`, `visibility: private` for [KonkTheBonk/Audiobook-Studio](https://github.com/KonkTheBonk/Audiobook-Studio).
- The [release inventory](https://github.com/KonkTheBonk/Audiobook-Studio/releases) returned prereleases. `v0.4.1` was published on 2026-10-10 and had no GitHub assets; `v0.3.5` listed `Audiobook-Studio-0.3.5-x86_64.AppImage`. These historical artifacts are not an integrated hardening candidate.
- `releases/latest` returned HTTP 404; the inventory still listed prereleases. A 404 does not prove that no releases exist.
- An anonymous Docker Registry V2 `HEAD` of `konkthebonk/audiobook-studio:channel`, using only an anonymously obtained registry token, returned HTTP 401. No saved engine credentials, login, image pull or container were used. Anonymous channel access was not established. This check does not prove the access state of every digest/model-server image or whether authorized users can download them.

The implemented updater uses `docker.io/konkthebonk/audiobook-studio:channel` and image-carried release/AppImage files, not GitHub's latest release. Source `desktop/package.json` and `servers/images.json` may lag registry metadata; do not select a candidate from a version label alone. Record the candidate commit, AppImage SHA-256, image digests and exact model manifest. Bootstrap access to an artifact and authorized registry pulls remains a maintainer/user prerequisite.

## Candidate integration follow-ups

These are pending requirements, not claims about sibling PRs:

| Integration | Required reconciliation/evidence |
|---|---|
| C0 interrupted voice transfer | Persisted `pending` with fresh job registry must become truthfully recoverable; no duplicate active transfer or half-applied busy operation. Refresh recovery instructions after review. |
| H1 update recovery | Retry/app restart after Compose write must preserve work and recheck Studio/model/worker health and smoke; release stamped only on success. Verify disabled services/custom presets and update dialogs. |
| H2 graphical Repair follow-up | API supports `forceVerify: true`; baseline wizard/update does not use it. Add and accept a user action that hashes all selected bytes, repairs failures and handles cancellation. Keep same-directory calls serialized. |
| H3 lifecycle | Unknown inspect/engine errors retain ownership/retry; descendants cleaned after leader exit. Validate real engine, detach/adopt and unrelated-service preservation. |
| H4 storage | Check model, engine-store and project capacity on their actual filesystems. Document unknown capacity and explicit UI choices from integrated code, not from baseline guesses. |
| H5 identity boundary | Minimal unauthenticated discovery with protected details; container health and desktop adoption work without spoofable header trust. |
| H6 sandbox | Review candidate diagnostics/launcher and its dedicated sandbox documentation, then exercise packaged hosts. No assumed no-sandbox fallback or global host-policy weakening. |
| H7 regression gates | Replace provisional test guidance with the integrated isolated runner/CI commands and verify their environment isolation. |
| Graphical prerequisite bootstrap | Baseline only displays runtime/toolkit/group commands. A fully graphical OS-specific bootstrap remains separate backlog work. |
| Configuration path discrepancy | Generator/deploy merge target `state/config.json`; server resolves `state/web/config.json`. Coordinator must verify correct settings preservation against the integrated candidate. H8 documents both without changing code. |

After the all-workers barrier, the coordinator must select a candidate, reconcile these guides against reviewed integrated behavior, update the support matrix from actual acceptance, and reconcile superseded deployment plans. Ignored `local/` plans are not installation instructions or a worker dependency; current tracked source and evidence take precedence. Release publishing and channel changes are separate authorized actions. Merging a hardening PR does not certify a release.

## H8 documentation audit

Static source inspection covered `run.sh`, `pyproject.toml`, desktop scripts/packaging, wizard/deploy/update/models/hardware/engine code, generated Compose mounts/ports, project/archive paths, server configuration and access controls. No dependency installation, source-server launch, AppImage build/launch, actual engine operation, hardware probe, real download or inference was performed. GitHub and anonymous registry checks above read only metadata.

Before the human's updated coordinator-only test rule was received, these fixture checks completed in temporary home/state/projects/vault/runtime roots with inherited configuration cleared:

- From `desktop/`: `node --test test/models.test.js test/engine.test.js test/hardware.test.js test/compose.test.js test/deploy.test.js test/update.test.js` — exit 0, **60 passed**, 0 failed/skipped. Model tests use tiny pinned loopback fixtures; engine/hardware tests inject fake responses and Compose/deploy/update checks use temporary files.
- From `desktop/`: `npm test` — exit 1, **0 passed / 1 failed**. Its `node --test test/` directory invocation reported `MODULE_NOT_FOUND` on this host's Node 24.21.0. Backend/controller tests did not run through that failed invocation. This is a runner/environment failure, not evidence that lifecycle acceptance passed.
- An initial restricted fixture invocation stalled without output and was stopped (exit 130); it is not a passing check.

**No GPU, model service or real container engine was accessed.** After the updated rule, H8 ran no more tests or smoke/package checks; only the coordinator may trigger them. Recommended coordinator follow-up is `(cd desktop && node --test test/*.test.js)` under the reviewed isolated H7 environment, then that integrated runner's relevant Python gates. Do not execute these commands in a worker chat. Hardware/package/real-model/clean-machine rows in the candidate template remain NOT RUN.

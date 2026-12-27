# Support paths and release evidence

Evidence date: **2026-10-10**. Code: `main` at `05491c28631f340b9626a3f8ada4034e4777c8c9`. That includes pipeline PR #82, H2 model integrity (#83), H7 test gate (#85), H6 AppImage sandbox (#87), H3 lifecycle (#88), H1 update recovery (#84) and H4 storage checks (#89). No release candidate is selected by this document. A source path, historical developer run, and fixture test are different kinds of evidence; none substitutes for the [candidate acceptance report](CANDIDATE_ACCEPTANCE.md).

## Support matrix

**Verified release targets: none certified yet.** Linux x86_64/NVIDIA is the intended first clean-machine/AppImage acceptance target. This statement concerns release acceptance, not whether the existing developer installation works.

| Path | Evidence available | Status and missing acceptance |
|---|---|---|
| Linux x86_64, NVIDIA, Qwen + seed-vc | Existing README records end-to-end books on a 16 GB RTX 4070 Ti SUPER; `servers/README.md` records developer checks. CUDA manifests, card filtering, Compose/setup and fixtures exist. | Implemented/developer-used; clean install, candidate drivers, packaged sandbox, restart/update and export/listening acceptance not performed. |
| Linux x86_64, NVIDIA, Breeze | README records a developer serial rendered with Breeze; pinned model/image path and fixtures exist. | Implemented/developer-used; same package/clean-machine gaps. Licence applies to generated outputs; see [NOTICE](../../servers/NOTICE.md). |
| Linux AMD/ROCm (`gfx1201`) | `servers/README.md` records R9700 developer checks. Manifest/hardware tests select the exact target. | Implemented for listed images; clean-machine/package certification pending. Other gfx targets are not implied. |
| Multiple cards and mixed NVIDIA/AMD | Compose renders services per card; desktop fixtures cover card filtering and layout. Historical developer evidence uses two cards. | Implemented; exact candidate scheduling/VRAM/workload acceptance pending. No blanket GPU-family support. |
| Docker + Compose plugin | Wizard runtime/CDI/group checks and generated configuration are fixture-covered. | Implemented; real daemon permissions, GPU access, storage-root measurement and recovery on candidate hosts pending. |
| Rootless Podman + podman-compose | Wizard/runtime/controller/Compose paths and fake lifecycle tests exist. | Implemented/developer-used; real-engine candidate acceptance pending, including engine failure/unknown stop behavior. |
| Fedora, Debian/Ubuntu, Arch families | `engine.js` selects guidance by OS family; synthetic prerequisite tests exist. | Guided commands implemented; host package/runtime/bootstrap acceptance pending. No certified distribution/version range. |
| Worker role and remote cards | Agent, token, mirrored project roots and separate wizard role exist. | Implemented; real reconnect/reboot/update and two-project isolation acceptance pending. Token handling is not a substitute for host/network acceptance. |
| Protected read-only web sharing | `web/access.py` implements password/link and read-only controls. | Existing password/link protection is regression-covered by H5, including spoofed headers and the desktop locked state; deployed sharing acceptance remains pending. |
| AppImage on Linux | `desktop/package.json` has an AppImage build target; the project-owned launcher checks the sandbox on every launch and asks before continuing without it (H6, 19 fixture tests); `build/verify-appimage.cjs` checks the packaged launcher. Historical prerelease assets exist. | Build path and sandbox handling implemented; mounted-launch acceptance on allowed and blocked hosts, and FUSE, pending. |
| Source web / Electron development | `run.sh`, Python dependencies and desktop scripts inspected. | Documented development route; no fresh dependency install/server launch recorded. Does not install a runtime for users. |
| CPU-only full wizard installation | Wizard requires compatible cards and selected LLM/TTS kinds. | No certified CPU-only wizard route. External endpoints/source experiments do not establish one. |
| Windows, macOS, Linux ARM64 | Baseline runtime uses Linux paths/tools and package target is Linux. | Deferred/no certified installation route. Do not advertise compatibility from Electron alone. |

Historical evidence above is retained from tracked documentation, not remeasured by this worker. Hardware scan tests use invented cards; test names referring to a laptop/workstation are fixtures. Sizes in manifests and batch/VRAM figures from the development machine are estimates/evidence for those inputs, not constants for every release or machine.

## Distribution visibility

**Current state, checked signed out on 2026-12-23:** the [source repository](https://github.com/KonkTheBonk/AudioHearth), its releases and the AppImage downloads are public, and so is `konkthebonk/audiohearth` on Docker Hub. Releases before 1.0.0 are prereleases; `releases/latest` returned HTTP 404 until 1.0.0, the first normal release. The dated checks below are kept as history.

Read-only checks on 2026-10-10 used the existing GitHub access, without login or publication changes:

- GitHub repository API reported `private: true`, `visibility: private` for [KonkTheBonk/AudioHearth](https://github.com/KonkTheBonk/AudioHearth).
- The [release inventory](https://github.com/KonkTheBonk/AudioHearth/releases) returned prereleases. `v0.4.1` was published on 2026-10-10 and had no GitHub assets; `v0.3.5` listed `AudioHearth-0.3.5-x86_64.AppImage`. These historical artifacts are not an integrated hardening candidate.
- `releases/latest` returned HTTP 404; the inventory still listed prereleases. A 404 does not prove that no releases exist.
- An anonymous Docker Registry V2 `HEAD` of `konkthebonk/audiobook-studio:channel`, using only an anonymously obtained registry token, returned HTTP 401. No saved engine credentials, login, image pull or container were used. Anonymous channel access was not established. This check does not prove the access state of every digest/model-server image or whether authorized users can download them.

The implemented updater uses `docker.io/konkthebonk/audiohearth:channel` and image-carried release/AppImage files, not GitHub's latest release. Source `desktop/package.json` and `servers/images.json` may lag registry metadata; do not select a candidate from a version label alone. Record the candidate commit, AppImage SHA-256, image digests and exact model manifest. Bootstrap access to an artifact and authorized registry pulls remains a maintainer/user prerequisite.

## Access verification — 2026-10-16

The current source head reviewed was `e68b76abd1df32361022e89c188a6e8f95febdc4`.
GitHub still reported `private: true`, `visibility: private`; release assets need
repository access. Release v0.4.19 has app 0.3.12 attached. Its asset metadata,
the channel metadata, and the locally inspected AppImage agree on SHA-256
`10df8907cca9dcc601d8001b0b25fa73a1c8584a786d5b19871b07415df26a1d`.

Anonymous Registry V2 reads succeeded for all nine pinned service-image manifests
and configs under `konkthebonk/audiohearth`, the AppImage manifest/config, and
the small channel/legal payloads. The channel advertises release 0.4.19 / app
0.3.12 and its image list matches `servers/images.json`. This establishes those
reads, not full uncached runtime-layer downloads or a clean installation.

Apps through 0.3.11 check the old `konkthebonk/audiobook-studio:channel`.
The maintainer reports that release 0.4.19 temporarily published the new channel
there. One of the two existing installations updated across it to app 0.3.12;
the other did not, and once the old Docker Hub repository was deleted it could
not start (2026-10-23): its Studio image existed only in the deleted repository
and was no longer in its local image store. It was recovered by installing the
AppImage by hand; since app 0.3.13 the error screen offers Check for updates for
exactly this case. The friend testing the app received the new AppImage
directly. This migration history is maintainer-reported; the missing old tag
reflects the retired bridge.

Any machine still running an app through 0.3.11 can no longer self-update and
needs the current AudioHearth AppImage installed manually. Obtain it and its
expected SHA-256 through the [installation guide](INSTALLATION.md#obtain-and-launch-the-candidate).
App 0.3.12 and later use `konkthebonk/audiohearth:channel`. Keep the retired
repository retired; no new old-channel publication is required.

## Hardening status

Merged means implemented and covered by fixture tests in the gate below; it does not mean accepted on a real machine. Rows marked pending have no merged code.

| Item | State on `main` | Still needed |
|---|---|---|
| H1 update recovery | Merged. Recovery record before any change; Retry, Check for updates, relaunch and setup all resume the same target; release stamped only after startup, health and smoke pass; disabled services re-read each attempt, custom presets kept. | Packaged run of the template's C5 (fail after Compose write, after recreate, during health/smoke; retry in-session and after restart), including worker role. |
| H2 model integrity + repair UI | Merged. Pinned checksums, resumable `.part` downloads; setup's **Verify and repair** passes `forceVerify: true`, one model operation at a time. | C4 with production-size models. A repair entry for a finished install that does not go through Install again. |
| H3 lifecycle | Merged. Ownership kept when a stop can't be confirmed; descendants of `run.sh` stopped; a server left running by the other mode (checkout vs stack) blocks a second start with the command to stop it. | B2 on a real engine. |
| H4 storage | Merged. Per-location capacity on the actual filesystems (models, images, engine temp/runtime, books), shared disks summed, unknown reported as unknown; setup blocks a known shortage, and every update checks first. | C3 on real separate disks; Docker containerd stores stay unknown. |
| H5 identity boundary | Existing protection verified by regression tests; no production authentication change needed. | B3 on the deployed candidate; read-only alone is not authentication. |
| H6 sandbox | Merged. A blocked sandbox is a strong recommendation: the user picks fix / check again / continue (with **Never ask me again**) / quit; nothing starts before the answer. | C1 on allowed and blocked hosts. |
| H7 regression gate | Merged. `scripts/run_hardening_tests.py`; `npm test` runs `node --test test/*.test.js`. | A CI run when one is wanted (workflow is dispatch-only). |
| C0 interrupted voice transfer | Idle pending/failed transfers expose Retry; the route rechecks the marker after book reservation under the cast lock. | D6 on the candidate; fixture restart/duplicate/failure recovery is covered. |
| Graphical prerequisite bootstrap | Not planned for this batch. The wizard only shows runtime/toolkit/group commands. | Separate OS-specific work. |
| Settings file location | Resolved, no change needed. The server reads `state/web/config.json`, which setup and updates never write. Setup's `state/config.json` is unused by the server: the projects root comes from `AUDIOBOOK_PROJECTS_ROOT`. | Optionally stop generating the unused file. |

Release publishing and channel changes are separate authorized actions. Merging a hardening PR does not certify a release.

## Test evidence

On `main` at `05491c2` (tested at the identical tree `b758a6a`, 2026-10-10, in a cloud container with no GPU or container engine):

- `scripts/run_hardening_tests.py`: **16 of 16 checks passed**, exit 0, on Python 3.13 and Node 22.22. The checks are 13 Python fixtures, the prerequisite checks and the desktop suite.
- `(cd desktop && npm test)`: **187 passed**, 0 failed, 0 skipped.

**No GPU, model service, real container engine, AppImage build or launch was involved.** The hardware, package, real-model and clean-machine rows in the [candidate template](CANDIDATE_ACCEPTANCE.md) remain NOT RUN.

H8's original audit, on the earlier baseline `4430895`, ran 60 desktop fixtures (pass). `npm test` failed there with `MODULE_NOT_FOUND`, because the script then used the directory form `node --test test/`. H7 fixed the script. GitHub and anonymous registry checks under [visibility](#distribution-visibility) read only metadata.

## User verification — 2026-10-11

The owner reports verifying the new server/client functionality with 0.4.2. Record this as
user-tested functionality, not an independently witnessed clean-install, sandbox, or recovery
matrix pass. C0/H5 were not part of that published version. Current integration evidence is in
[the Codex batch ledger](../codex/BATCH_STATUS.md).

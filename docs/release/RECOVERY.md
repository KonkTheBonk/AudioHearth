# Recovery and diagnostics

These procedures describe `main` at `05491c28631f340b9626a3f8ada4034e4777c8c9` (2026-10-10), with H1, H2, H3, H4, H6 and H7 merged. Fixture coverage is separate from real-machine recovery. Pending integrations and unperformed checks are listed in [support](SUPPORT.md) and the [candidate report](CANDIDATE_ACCEPTANCE.md).

## Preserve data first

Finish or cancel active jobs and let the app stop writing before taking a consistent backup. Copy complete project folders, including `.absp`, source, cast/script/rewrite ledgers, both audio backends, manifests and exports. Use a separate backup destination. The project menu's Archive creates a `.tar` containing audio encoded as FLAC; Restore decodes it. To move a project to another computer, copy the `.tar` there and use Restore. If a project with that name is already there, type another **Project name** and the copy gets that name; an existing project is never overwritten. Verify a restore into a separate folder with a short original project before relying on it as your only backup. A project archive does not include the machine's install or desktop state.

Also back up the Electron user-data directory, `<Install>/state/` and `<Install>/llm/`, including active preset links and `custom/`. Preserve the candidate manifest, AppImage hash and install path. For source/legacy mode, include configured vault/output locations and machine state outside projects. See [data locations](INSTALLATION.md#storage-and-persistent-data). A model cache can be downloaded again; a cast, voice, rewrite decision or original upload may not be reproducible.

Replacing images should leave bind-mounted data in place. This is an architectural intent and fixture-tested behavior, not a guarantee against every update failure. Do not delete `install.json`, `setup.json`, `server.json`, model caches, project manifests or generated data as a generic reset. Do not use engine-wide prune, remove unrelated containers, or alter a live vault to conceal a pipeline error.

## Startup and stopping

Open the app normally. It checks port 8000, uses/adopts a recognized server where appropriate, or starts its selected install/stack/checkout. If an unrelated application owns the port, resolve that conflict with its owner; do not kill it through Studio. The desktop should stop only its own services. When it attaches to a server it did not start, stop that server through its original launcher before running setup or update.

Use the desktop restart/stop controls for its owned server. When a job is active, read the choices before quitting: leaving the server running lets work continue, while stopping interrupts it. Open the app again to reconnect. Persisted completed work supports resuming stages, but an in-memory job does not itself survive server exit. Recovering a voice transfer left `pending` by a restart (the C0 follow-up) is not merged. Retry is offered only for `failed`, so an idle `pending` transfer may need support. Keep its project and state intact.

If startup fails, use **Open the server log** from the desktop's File menu or error screen. A source server stopped with Ctrl+C has a five-second graceful connection shutdown. A container launch keeps logs in the engine and the desktop can copy them to its log file. The desktop keeps track of the server it started in `server.json`:

- **Unconfirmed stop.** When stopping the Studio container fails and the engine can't confirm it is gone, the app keeps that record and says the engine state is uncertain. A later stop retries. It does not report a stop it could not confirm.
- **Child processes.** For a checkout's `run.sh`, stopping also reaches child processes that outlived the launcher.
- **Server from the other mode.** If a server started in the other mode is still running (a checkout's `run.sh` while the app wants the container stack, or the reverse), the app does not start a second one. It says "… is still running", or "… is in a state that could not be checked", and names the command that stops it. Stop that server, then open the app again.

These are fixture-tested; real-engine acceptance is pending.

For an AppImage that fails before a window appears, capture the terminal error and its exit status, exact file hash and host details:

```bash
# Replace VERSION with the actual candidate file name.
./AudioHearth-VERSION-x86_64.AppImage
```

Record whether the error concerns the AppImage runtime/FUSE or Chromium sandbox/user namespaces.

- **FUSE.** A FUSE failure happens before the app's launcher runs.
- **Sandbox.** A sandbox failure does not stop the app. It asks first: **Show me how to fix it**, **Check again**, **Continue without the sandbox** (with **Never ask me again**) or **Quit**. `--audiobook-sandbox-help` prints the guide without opening a window. If you ticked **Never ask me again** and want the question back, use **Ask me about the sandbox again** in About, or delete `sandbox-choice.json` in the app's settings folder.

The app never changes host policy. Do not change global AppArmor/user-namespace policy, run as root, or change helper permissions. [docs/appimage-sandbox.md](../appimage-sandbox.md) lists the recovery for each error. Packaged acceptance on allowed and blocked hosts is pending. Source desktop startup also needs the Electron runtime's host dependencies and does not prove AppImage acceptance.

## The app does not open again after updating itself, or says "Cannot mount AppImage"

Versions up to 0.5.4 close for the update but cannot start themselves again on most systems. The update is not damaged: the new version is already in place. Open AudioHearth yourself, and choose **Update now** when it offers to update the servers. From 0.5.5 on the app opens again by itself and finishes the update.

If AudioHearth never opens, also when you start it yourself, FUSE is the cause: see [Startup and stopping](#startup-and-stopping).

## An old version says "The registry refused the update check"

Versions before 0.5.3 used a Docker Hub login saved on the computer, and an expired one stops them from finding updates. You need no login or token. Download the current AppImage from the [releases page](https://github.com/KonkTheBonk/AudioHearth/releases), open it in place of the old one, and choose **Update now**. Books, voices, setups and models are kept.

## The model servers stop starting after a system update (NVIDIA)

Containers reach an NVIDIA card through a list of the driver's files (the CDI specification). A system update can replace some of those files without making the list again. The servers then fail with an error such as `cannot stat /usr/lib64/libnvidia-….so: No such file or directory`.

The app checks this in setup's Engine step and before it replaces any server, and shows the command to run. If you see the error elsewhere, make the list again in a terminal, then try again. Use the first command if `/var/run/cdi/nvidia.yaml` exists (that copy is used before the other), otherwise the second:

```bash
sudo nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml
```

```bash
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
```

## Interrupted setup or model download

Reopen the app and return to setup. `setup.json` keeps prior choices and the step; **Try again** retries installation, and **Download** retries model files. Completed digest-pinned image pulls can be reused. Models download through `.part` files and verified files are promoted only after pinned checksum validation. Pause/cancellation retains partial bytes for resumption; invalid ranges/checksums are rejected.

The server images are public and are downloaded without a login; a Docker Hub login saved on this computer is ignored, so an expired one does no harm. (Apps before 0.5.3 used it and could fail with "The registry refused the login": install the current AppImage.) If setup says Docker Hub's download limit is reached, wait a few hours and try again; finished images are kept. For any other refused image, check the internet connection, then report the error text.

For a full disk, setup's space check (and the one each update runs first) names the disk that is short. Keep partial state and move your own unrelated data or obtain more capacity; avoid engine-wide cleanup. Then click **Check space** and retry. A location reported as unknown (an inaccessible or containerd Docker store, a remote engine) was not checked; measure it yourself with the commands in [storage](INSTALLATION.md#storage-and-persistent-data). Packaged acceptance on real separate disks is pending.

## Model verification and repair

A normal setup/update download uses a metadata/provenance cache. Changed metadata, checksum, revision or algorithm causes re-verification, but a normal cached pass is not a full byte audit.

**Verify and repair** on setup's model step is the full audit. It hashes every selected installed file, repairs missing or corrupt files against the pinned manifest, reports per-file failures, and can be paused. Only one download or repair runs at a time. You reach it:

- during setup, at the model step;
- from setup's last screen, through **Verify and repair models…**;
- on a finished install, through **File → Set up this machine…**. This goes through the Install step again, which recreates the containers.

Real-model acceptance of this action with production-size files is pending.

To audit without re-running Install, use the maintenance route below.

For support-led repair from the **matching candidate checkout**, finish jobs, close the desktop and stop its model services through their owner first. Retain backups and licences. Use the manifest belonging to that install (the accepted `release.json`, or its matching bundled `images.json`), its actual model directory and the selected kinds from `setup.json`. Do not substitute a manifest from a newer branch. This Node API example is a maintenance route, the same call the button makes. It performs network downloads for invalid/missing selected files:

```bash
# From the matching repository root; replace all paths and selected kinds.
node - /absolute/path/to/accepted-images.json /absolute/install/models llm tts seed_vc <<'JS'
const fs = require('node:fs');
const path = require('node:path');
const models = require('./desktop/src/install/models');
(async () => {
  const [manifestFile, modelsDir, ...kinds] = process.argv.slice(2);
  if (!path.isAbsolute(manifestFile || '') || !path.isAbsolute(modelsDir || '') ||
      !kinds.length || kinds.some(k => !Object.hasOwn(models.BACKEND, k))) {
    throw new Error('Supply absolute manifest/models paths and selected kinds: llm tts seed_vc breeze.');
  }
  const lock = JSON.parse(fs.readFileSync(manifestFile, 'utf8'));
  if (!models.files(lock, kinds, modelsDir).length) throw new Error('No selected model files.');
  const result = await models.download({ lock, modelsDir, kinds, forceVerify: true,
    onProgress: p => console.log(p.file, p.state, p.error || '') });
  if (!result.ok) throw new Error(result.failed.join('\n'));
  console.log('All selected model bytes verified.');
})().catch(error => { console.error(error.message); process.exitCode = 1; });
JS
```

Select `breeze` instead of the Qwen kinds for a Breeze-only install; use all installed kinds if auditing all selected models. A successful partial selection does not certify other kinds. Never run this concurrently with setup/update or another repair, and do not erase `.verified.json` to manufacture success. The API is covered by tiny fixture downloads; this maintenance route has not been accepted with production-size models on hardware. Reopen the desktop afterward and rerun the appropriate model checks before resuming a project.

## Update failure and retry

**Check for updates…** fetches release metadata through the selected engine from `docker.io/konkthebonk/audiohearth:channel`. It is not the GitHub latest-release API. It may require registry access. A container-only release can keep the same app version. A required AppImage update downloads to `.new`, verifies its SHA-256, replaces the writable AppImage and offers restart. Source desktop mode cannot replace itself. Keep a known-good artifact/backup beforehand; there is no documented automatic rollback of app, images, Compose and data together.

Read the update prompt and finish jobs first.

If the server cannot start, the error screen has its own **Check for updates** button. On desktops whose global menu takes the File menu out of the window, it is the way to update. When the install was set up by an older app than the one running, a failed start also offers that update directly.

Each update first checks free space. A shortage stops it before anything changes: "Not enough disk space for the update… Nothing was changed."

Then, before any pull, model download or file write, the update saves a recovery record (`setup.json` `updatePending`). It holds the exact target release, what it renders and which services it affects. `install.json` keeps naming the last release that passed. It is updated only after the new servers have started and their health and smoke checks pass.

If an update fails partway, the error screen says "The update did not finish". Books, voices, setups and models are kept. Three things resume the saved update to the same target, never a newer one:

- **Retry**;
- **Check for updates…**, which offers that retry before contacting the registry;
- reopening the app, which asks to finish the update.

Each resume repeats the pulls, file writes, service recreation, and health and smoke checks. Pulls already done are reused. **File → Set up this machine…** also finishes a pending update first, before any setup choice can change. Disabled services are re-read on every attempt, and custom LLM presets are kept. There is no rollback: an update moves forward to its target or stays incomplete.

Keep the failed phase's message and the logs for support. Do not delete `setup.json`, edit `install.json` to mark a release installed, or rely on an older AppImage to undo state migrations. This flow is fixture-tested; packaged and worker-role acceptance on real hardware is pending.

## A useful support report

Report the failing step, exact displayed message, app/release version and candidate SHA/hash, OS/kernel, engine/Compose versions, GPU/driver, role, warm/empty cache state, free space and which filesystem holds each data root. Include whether a running job was stopped, left in the background, or interrupted by a crash, and whether reboot/retry changes the failure.

Use **Open the server log**, normally under Electron user data at `logs/server.log` (previous run `.1`). Engine logs for a known service can be inspected without managing containers. Use only the chosen engine and installation's names:

```bash
podman logs --tail 200 audiohearth
# OR:
docker logs --tail 200 audiohearth
# Model names are listed in this install's state/cards.json and compose.yaml.
```

The web app's container is `audiohearth`; an install not yet updated past release 0.4.19 still calls it `audiobook-studio`. Worker installs use the worker agent rather than the web app's container; source mode uses the launcher/desktop log. Read logs/config locally before sharing: they can include paths, book text, endpoint addresses, tokens or credentials. Send a redacted excerpt with an original/synthetic reproduction; do not attach entire books, a worker token, engine auth files, `setup.json` unredacted, or private project data.

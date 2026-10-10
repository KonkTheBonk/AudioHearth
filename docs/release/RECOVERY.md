# Recovery and diagnostics

These procedures describe baseline `4430895a022a5d90593dc47a0ab4831f9dd4ac60` (2026-10-10). Fixture coverage is separate from real-machine recovery. Pending integrations and unperformed checks are listed in [support](SUPPORT.md) and the [candidate report](CANDIDATE_ACCEPTANCE.md).

## Preserve data first

Finish or cancel active jobs and let the app stop writing before taking a consistent backup. Copy complete project folders, including `.absp`, source, cast/script/rewrite ledgers, both audio backends, manifests and exports. Use a separate backup destination. The project menu's Archive creates a `.tar` containing audio encoded as FLAC; Restore decodes it. Verify a restore into a separate folder with a short original project before relying on it as your only backup. A project archive does not include the machine's install or desktop state.

Also back up the Electron user-data directory, `<Install>/state/` and `<Install>/llm/`, including active preset links and `custom/`. Preserve the candidate manifest, AppImage hash and install path. For source/legacy mode, include configured vault/output locations and machine state outside projects. See [data locations](INSTALLATION.md#storage-and-persistent-data). A model cache can be downloaded again; a cast, voice, rewrite decision or original upload may not be reproducible.

Replacing images should leave bind-mounted data in place. This is an architectural intent and fixture-tested behavior, not a guarantee against every update failure. Do not delete `install.json`, `setup.json`, `server.json`, model caches, project manifests or generated data as a generic reset. Do not use engine-wide prune, remove unrelated containers, or alter a live vault to conceal a pipeline error.

## Startup and stopping

Open the app normally. It checks port 8000, uses/adopts a recognized server where appropriate, or starts its selected install/stack/checkout. If an unrelated application owns the port, resolve that conflict with its owner; do not kill it through Studio. The desktop should stop only its own services. When it attaches to a server it did not start, stop that server through its original launcher before running setup or update.

Use the desktop restart/stop controls for its owned server. When a job is active, read the choices before quitting: leaving the server running lets work continue, while stopping interrupts it. Open the app again to reconnect. Persisted completed work supports resuming stages, but an in-memory job does not itself survive server exit. C0 recovery of a voice transfer left `pending` after restart is still a candidate integration; baseline Retry is offered for `failed`, so an idle `pending` transfer may need support. Keep its project/state intact.

If startup fails, use **Open the server log** from the desktop's File menu or error screen. A source server stopped with Ctrl+C has a five-second graceful connection shutdown. A container launch keeps logs in the engine and the desktop can copy them to its log file. Do not interpret an unavailable engine inspection as proof that a container stopped; H3 ownership/retry and descendant cleanup remain pending integrated acceptance.

For an AppImage that fails before a window appears, capture the terminal error and its exit status, exact file hash and host details:

```bash
# Replace VERSION with the actual candidate file name.
./Audiobook-Studio-VERSION-x86_64.AppImage
```

Record whether the error concerns the AppImage runtime/FUSE or Chromium sandbox/user namespaces. The baseline recognizes an explicitly passed `--no-sandbox` and warns, but has no validated general sandbox repair/bootstrap. Do not disable the sandbox by default, change global AppArmor/user-namespace policy, run as root, or change helper permissions to make a test pass. H6 owns a candidate diagnostic/recovery path; its packaged host acceptance is required before documenting it as supported. Preserve the error and use a maintainer-reviewed host-specific route. Source desktop startup also needs the Electron runtime's host dependencies and does not prove AppImage acceptance.

## Interrupted setup or model download

Reopen the app and return to setup. `setup.json` keeps prior choices and the step; **Try again** retries installation, and **Download** retries model files. Completed digest-pinned image pulls can be reused. Models download through `.part` files and verified files are promoted only after pinned checksum validation. Pause/cancellation retains partial bytes for resumption; invalid ranges/checksums are rejected.

If an image is refused, read the displayed login error. Run the displayed engine login command as the same non-root user that runs the app, using the access granted to you. Click the login retry button. Podman login persistence depends on its authentication storage and can be lost on reboot; re-check access if asked. A download refusal can also mean the account lacks access, not that the model or image is corrupt. Registry credentials are distinct from model licences. Do not change repository visibility or login settings merely to test recovery.

For a full disk, check Install, Books and the actual engine store separately. Keep partial state and move your own unrelated data or obtain more capacity; avoid engine-wide cleanup. Re-check available space before retrying. Baseline preflight does not establish capacity on every filesystem, particularly an inaccessible Docker store. H4's capacity/unknown-state flow needs integration and packaged acceptance.

## Model verification and repair

The baseline normal setup/update download uses a metadata/provenance cache. Changed metadata, checksum, revision or algorithm causes re-verification, but a normal cached pass is not a full byte audit. There is **no graphical full Repair action wired at this baseline**. Running setup again is not evidence that every cached byte was hashed.

The merged H2 model API supports `models.download({ ...options, forceVerify: true })`: it hashes every selected installed file, repairs corrupt/missing bytes against the pinned manifest and reports per-file failures. Calls for the same models directory must be serialized. A future Repair UI must use that flag and show failures/cancellation; its wiring and real-model acceptance are pending.

For support-led repair from the **matching candidate checkout**, finish jobs, close the desktop and stop its model services through their owner first. Retain backups and licences. Use the manifest belonging to that install (the accepted `release.json`, or its matching bundled `images.json`), its actual model directory and the selected kinds from `setup.json`. Do not substitute a manifest from a newer branch. This Node API example is a maintenance route; it is not an in-app Repair button. It performs network downloads for invalid/missing selected files:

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

**Check for updates…** fetches release metadata through the selected engine from `docker.io/konkthebonk/audiobook-studio:channel`. It is not the GitHub latest-release API. It may require registry access. A container-only release can keep the same app version. A required AppImage update downloads to `.new`, verifies its SHA-256, replaces the writable AppImage and offers restart. Source desktop mode cannot replace itself. Keep a known-good artifact/backup beforehand; there is no documented automatic rollback of app, images, Compose and data together.

Read the update prompt and finish jobs first. If the update fails, save its message, logs, install/setup records and generated Compose files. The baseline error screen's **Retry** starts the current servers; **Check for updates…** attempts an update. **Neither action proves the failed work completed.** Baseline service differences can disappear after Compose files were written even when recreation/health/smoke failed. H1 owns persistent retry/restart recovery and release stamping; this documentation does not claim that fix shipped.

After a post-write failure, avoid repeatedly declaring the install current or deleting records. Give support the failed phase and candidate identity. Support can evaluate re-running **File → Set up this machine…** with unchanged folders/selections to recreate and check the install, after backups; worker-role retry, disabled services and custom presets require the integrated H1 acceptance. Successful startup alone is insufficient: confirm affected health/GPU/model checks and project reopening. Do not manually stamp the release or promise that running an older AppImage rolls back state migrations.

## A useful support report

Report the failing step, exact displayed message, app/release version and candidate SHA/hash, OS/kernel, engine/Compose versions, GPU/driver, role, warm/empty cache state, free space and which filesystem holds each data root. Include whether a running job was stopped, left in the background, or interrupted by a crash, and whether reboot/retry changes the failure.

Use **Open the server log**, normally under Electron user data at `logs/server.log` (previous run `.1`). Engine logs for a known service can be inspected without managing containers. Use only the chosen engine and installation's names:

```bash
podman logs --tail 200 audiobook-studio
# OR:
docker logs --tail 200 audiobook-studio
# Model names are listed in this install's state/cards.json and compose.yaml.
```

Worker installs use the worker agent rather than `audiobook-studio`; source mode uses the launcher/desktop log. Read logs/config locally before sharing: they can include paths, book text, endpoint addresses, tokens or credentials. Send a redacted excerpt with an original/synthetic reproduction; do not attach entire books, a worker token, engine auth files, `setup.json` unredacted, or private project data.

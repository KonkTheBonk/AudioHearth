# H4 storage preflight handoff

Date: 2026-10-10. Branch: `codex/storage-preflight`.
Actual implementation base: `4430895a022a5d90593dc47a0ab4831f9dd4ac60`.

The old folder check measured only the install filesystem against a combined image/model estimate. A large
install disk could pass while the engine image disk was full, and separate folder checks could each pass on a
shared disk whose combined requirement exceeded its free space.

## Implemented behavior

- `desktop/src/install/storage.js` produces a read-only report with `sufficient`, `insufficient`, or `unknown`
  status. Filesystem identity comes from `stat.dev`, free bytes from `statfs.bavail * bsize`, and displayed paths
  resolve through `realpath`. Missing user subfolders use the nearest existing parent. Permission failures and
  missing engine paths remain unknown; they never fall back to a different parent disk.
- Install settings/caches, model destinations, book/output or worker-mirror storage, engine images, engine
  download temporary storage, and engine runtime storage are counted separately. Requirements on the same
  device are summed; free capacity is measured once, conservatively using the lowest observed value.
- Exact cached image digests receive reuse credit once. Mutable tags, failed cache queries, partial models,
  and shared image layers receive no optimistic credit. Size-matching model files are explicitly described as
  reuse candidates; the model downloader still verifies them. A largest-file repair reserve covers serial
  atomic replacement alongside the installed file.
- Estimates include 10% margins on new model/image bytes, the largest missing unpacked image for serial
  download/extraction, a 256 MB install/cache starter reserve, a 5 GB project/output starter reserve, and a
  1 GB engine-runtime starter reserve. These are disclosed planning allowances, not measured predictions of
  a particular book or guarantees against concurrent writes, quotas, or future cache growth. Existing old
  images/data remain on disk and are already reflected in available space.
- Folder checking offers **Check space** without advancing. Continuing, starting/retrying installation, and
  downloading/repairing models refresh capacity. A known shortage blocks downloads before Compose/container
  mutations. Unknown capacity permits continuing with an explicit notice that sufficient space is unconfirmed.
- Docker endpoint/context precedence and Docker Desktop/remote endpoints are distinguished from a local
  Linux engine. Legacy `overlay2`/`vfs` roots are measurable where accessible. Docker containerd image capacity
  is unknown: `DockerRootDir` does not resolve its independently configured image store. Other non-directory
  storage drivers are unknown.
- Rootless Podman reports graph root and image-copy temporary storage separately. A custom `imagestore` is
  read from the reported storage configuration without elevation when it is not exposed as a path in metadata;
  an inaccessible/unsupported setting remains unknown. Remote or missing locality metadata remains unknown.
- Image pull progress uses the same image-root resolver and no longer measures a possibly unrelated parent
  disk when storage is inaccessible.
- The setup **Verify and repair** action passes `forceVerify: true` through preload and the setup-only IPC to
  H2's model downloader. Normal download retains the default cache behavior. Wizard model calls reject a second
  concurrent download/repair and retain cancellation. The completed setup can go back to the models step for
  repair; subsequent smoke-check behavior is unchanged.

Storage metadata uses the official [Podman info response](https://docs.podman.io/en/latest/markdown/podman-info.1.html),
[Podman storage settings](https://docs.podman.io/en/latest/markdown/podman.1.html), and
[Docker containerd storage distinction](https://docs.docker.com/engine/storage/containerd/). The release manifest's
image `size` is produced from image inspection in `servers/tools/images.py`; it is an unpacked estimate.

## Verification and updated human constraint

Before the coordinator relayed the human's no-worker-test-execution rule, the focused command passed **27 tests,
zero failures/skips**, using Node `v24.21.0`:

```sh
node --test --test-isolation=none desktop/test/storage.test.js desktop/test/wizard-storage.test.js
```

Coverage includes spacious install/full image disk and the reverse, summed requirements on one disk, duplicate
reuse, model replacement headroom, multiple model filesystems, partial files, inaccessible/missing engine roots,
symlink folder aliases, unknown image sizes, Docker context/rootless/remote/containerd/Desktop responses,
Podman rootless/custom/remote/inaccessible configuration, read-only cache queries, persisted wizard failure,
worker mirror paths, install rejection before mutations, repair flag forwarding, cancellation/concurrency,
and the actual setup renderer against a synthetic DOM.

Earlier `node --test desktop/test/storage.test.js` passed (this environment reports process-isolated files as
one test); `node desktop/test/storage.test.js` exposed all 19 storage assertions as passing. A deliberately failing
temporary runner probe returned exit 1; that failure was intentional, not a product regression. Syntax/whitespace
inspection also passed before the rule. No tests reached GPUs, model services, real engines, real books, or live
containers. No test subprocess remained active when the rule arrived.

**No further tests were run after that instruction.** The full desktop suite, real-engine acceptance, graphical
Electron/package acceptance, real downloads, GPU inference and clean-machine checks are unrun for this PR.
The coordinator owns subsequent test execution. Recommended focused and broader commands, from `desktop/`:

```sh
node --test --test-isolation=none test/storage.test.js test/wizard-storage.test.js test/models.test.js test/engine.test.js test/deploy.test.js
npm test
```

Audit test isolation first: new storage/wizard tests use temporary state and injected fake engine/model calls;
existing desktop integration fixtures use fake engine executables and local fake HTTP servers. Do not substitute
live services or inherited project/worker roots. Hardware/container/package acceptance requires a separately
authorized disposable environment and is not implied by the fixture results.

## Integration touchpoints and limitations

- Update integration (after H1 merged): `Wizard.update()` runs `storagePreflight()` FIRST on every attempt, a
  fresh one or a resume of H1's `updatePending` journal, before the journal, any pull or any file write. The report
  is saved as `setup.json.storage`. `insufficient` throws an error carrying `storage`, and `main.js` reports it as
  "Not enough disk space for the update. Nothing was changed." with no log button. `unknown` continues with a
  progress note. A journal already written stays in place, so a retry after freeing space resumes it. Tests:
  `desktop/test/update-recovery.test.js` ("an update that cannot fit fails before the journal, pulls or file
  writes", "the space check runs first on every attempt, and unknown capacity continues with a note").
- Shared wizard edits are limited to the storage import, folders/preflight, install capacity entry, and model
  download/repair entry. `main.js` changes the setup `models` IPC handler and the update-failure message; preload changes only that bridge.
  H1 update recovery and H6 launcher/sandbox edits should remain independently applicable.
- H7 can include the two new desktop test files through the existing `node --test test/` command. H8 owns broader
  user-facing installation/recovery docs and can describe the report and repair control from this evidence.
- Engine queries and inspections are bounded individually (20 seconds); slow/unavailable engines can delay a
  capacity check. Snapshot capacity can change immediately after checking. Directory capacity does not certify
  quotas, thin provisioning, remote disks, or storage drivers this resolver cannot identify.
- No automatic relocation, engine configuration rewrite, pruning, deletion of user assets, elevation, service
  restart, release publication, or model-integrity API rewrite is included.

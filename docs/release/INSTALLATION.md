# Installing AudioHearth

This guide describes source `main` at `e68b76abd1df32361022e89c188a6e8f95febdc4` (2026-10-16). The original hardening work, including H5 identity coverage and C0 voice-transfer recovery, is merged. The published v0.4.19 AppImage predates the subsequent Studio container/project rename in PR #117; source behavior must not be mistaken for a newly published package. This is installation guidance, not a clean-machine report. See [support evidence](SUPPORT.md) and the [acceptance template](CANDIDATE_ACCEPTANCE.md).

## Before starting

Use a Linux x86_64 computer with a working graphics driver and a card accepted by the candidate's image manifest. The current LLM CUDA image requires NVIDIA driver 580 or newer; the wizard checks it. AMD images currently target `gfx1201`; an arbitrary Radeon is not sufficient. Image coverage and VRAM checks are initial filters, not proof that a workload fits. Measure worker counts, context and batch sizes in the LLM/TTS Setup panels.

Have internet access for images and models, permission to use their licences, and enough space for images, models, temporary downloads, caches and growing audio projects. Sizes change with the release and selected services; there is no universal disk or VRAM figure. Keep a recoverable backup before changing an existing installation.

The desktop wizard needs Podman with `podman-compose`, or Docker with its Compose plugin. NVIDIA access also needs the NVIDIA Container Toolkit and CDI definitions; Docker needs usable CDI configuration. AMD access needs the relevant `/dev/kfd` and render device permissions. The app checks prerequisites and displays distribution-specific commands for Fedora, Debian/Ubuntu and Arch families. **It does not run those administrator commands.** Read and execute the commands for your machine, then click **Check** again. A new group membership requires logging out and back in, sometimes rebooting. Unknown distributions receive documentation guidance instead of guessed commands.

Graphical runtime prerequisite bootstrap is outstanding OS-specific work. Setup is not yet an entirely graphical operation. Do not run the desktop app as root to bypass prerequisite failures.

## Obtain and launch the candidate

Obtain the AppImage and its expected SHA-256 from the maintainer for the exact candidate you will test. Put it in a writable folder if you intend to use in-app replacement updates. From that folder, substitute the actual file name:

```bash
# Replace VERSION with the actual candidate version.
candidate_appimage="./AudioHearth-VERSION-x86_64.AppImage"
sha256sum "$candidate_appimage"
chmod +x "$candidate_appimage"
"$candidate_appimage"
```

Compare the hash to the supplied candidate hash before launching. On every launch, the AppImage first checks that Chromium's sandbox works on this host. When it does, the app starts with the sandbox on and asks nothing. When it is blocked, nothing starts until you choose:

- **Show me how to fix it** (the default) opens the [sandbox guide](../appimage-sandbox.md).
- **Check again** relaunches after a fix.
- **Continue without the sandbox** starts the app without it. Tick **Never ask me again** to skip this question on later launches.
- **Quit** exits.

The app never changes system security settings itself. About shows whether the sandbox is on. Do not add `--no-sandbox` as a routine installation step. FUSE failures happen before this check; see [startup recovery](RECOVERY.md#startup-and-stopping).

The images on Docker Hub (`konkthebonk/audiohearth`) are public and setup normally pulls them without a login. GitHub access is separate: as checked on 2026-10-16, the [source repository](https://github.com/KonkTheBonk/AudioHearth) is private, so its [release downloads](https://github.com/KonkTheBonk/AudioHearth/releases) require repository access. If that page is inaccessible, obtain the AppImage and expected hash directly from the maintainer; public container images do not themselves provide a browser download of the installer.

Apps through 0.3.11 can no longer self-update: the temporary migration bridge was used and the old Docker Hub repository was then retired. Install the current AudioHearth AppImage manually using the steps above. App 0.3.12 and later check the current repository automatically. See [the migration history](SUPPORT.md#access-verification--2026-10-16).

Releases are GitHub prereleases, and only a release that changes the desktop app attaches a new AppImage. If the maintainer provides a source checkout instead, use the desktop development commands in [README](../../README.md#desktop-development-and-local-packaging); those require Node.js and downloaded build dependencies. Source packaging is not a clean-machine installation result.

## Follow the wizard

1. Choose what this computer is for first: **Make audiobooks here** (Studio) or **Lend this computer's graphics cards** (worker). Setup prepares both roles, and the app asks again every time it opens; see [worker role](#worker-role-and-sharing).
2. Review detected cards and choose the model kinds on each. Setup requires either Qwen3-TTS or Breeze, and an LLM whenever a card can run one (about 10 GB of video memory); seed-vc goes with Qwen. A computer whose cards are all too small for the LLM still sets up: its text steps then use the LLM of another computer that lends its cards (**Model servers → Workers**, see [worker role](#worker-role-and-sharing)). A card may run several kinds sequentially. Do not treat the initially selected counts as measurements for your machine.
3. Choose Podman or Docker. Use the prerequisite commands displayed for this host, then run **Check** until blockers are resolved. Read any warnings before continuing.
4. Choose distinct, absolute **Install folder** and **Books folder** paths. Models and generated configuration go under Install; complete projects go under Books. The source following PR #117 suggests `~/.local/share/audiohearth` and `~/Audiobooks`; the published v0.4.19 app still suggests the older install-folder name, `~/.local/share/audiobook-studio`. Existing installations retain their selected folders. **Check space** measures every disk involved without moving on. That includes the engine's image store, which can be on another disk; see [storage](#storage-and-persistent-data).
5. Click **Install**. Setup writes Compose files, pulls pinned images, creates the shared network, starts selected model servers and checks health and GPU visibility. It may take time. A refused pull may display a login command, but the public images do not normally require maintainer-provided credentials. Check the image reference and the displayed registry/network error first; report a redacted error if needed. If you do use a registry login, run it as yourself, without `sudo`. Do not paste a token into a support ticket.
6. Read the model licences and accept those you intend to use, then click **Download**. Files come from pinned Hugging Face revisions and are checksum-checked; no manual Hugging Face file hunt is required for the listed models. **Pause** preserves resumable partial downloads. Network/access failures still need resolving before continuation. **Verify and repair** hashes every selected model file, not only new ones, and downloads replacements for missing or corrupt files. It can take a while even when nothing needs downloading.
7. Run **Check**. This performs real short model jobs: it consumes GPU time. Proceed only when the selected checks pass, then click **Open AudioHearth**. The finished installation record is written at this point. **Verify and repair models…** on this screen goes back to the model step.

Setup progress is saved between launches. A retry reuses completed image/model downloads where possible. Re-entering **File → Set up this machine…** on a finished install first finishes any interrupted update, then opens the Install step with prior choices and recreates containers. This is a consequential operation: finish jobs and take backups first. [Recovery](RECOVERY.md) covers setup retries and interrupted updates.

If this computer already runs Studio on port 8000, the desktop can attach to it. A desktop opened from a checkout can choose source mode automatically. Enter the wizard through **File → Set up this machine…** when that is the intended route; stop an independently started server yourself first. Avoid pointing a candidate acceptance run at an existing live installation.

## Storage and persistent data

The model files and the engine's image store can be on different disks. Choosing an Install folder does **not** relocate Docker/Podman images. The space check measures each place separately: install settings and caches, models, books (or a worker's mirror), the engine's images, its download temp and its runtime storage. When several share a disk, their requirements are added together on that disk.

- **Enough space.** Setup continues.
- **Not enough on a disk.** Setup stops before any container change or download and names the disk. Every update runs the same check first, and a shortage stops it with nothing changed.
- **Unknown.** Some places can't be measured, for example an inaccessible Docker root, Docker's containerd image store, a remote engine, or a permission error. Setup and updates continue with a note that space is unconfirmed; check those disks yourself.

Estimates include disclosed headroom: 10% on new downloads, room to unpack the largest image, a 5 GB starter allowance for books and a 1 GB engine-runtime allowance. They are not a prediction for a particular book.

To check an unknown location yourself, these read-only commands work on a normal, idle installation; use only the engine selected in setup:

```bash
podman info --format '{{.Store.GraphRoot}}'
# OR, for Docker:
docker info --format '{{.DockerRootDir}}'
# Use each actual path reported/selected, where accessible:
df -h /actual/install/folder /actual/books/folder /actual/image/store
```

Docker's store may require administrator inspection. Have an administrator check it rather than modifying its storage configuration during setup. Allow headroom for unpacking layers, retained old images and audio; manifest totals are not a guaranteed peak-space requirement.

| Location | Contents and lifetime |
|---|---|
| Electron user data: normally `${XDG_CONFIG_HOME:-~/.config}/Audiobook Studio/` | `install.json` records selected engine, role, folders and the last successfully verified release; `setup.json` saves wizard progress, the last space report and, during an update, its recovery record (`updatePending`); `desktop.json` saves desktop choices; `server.json` records the server this app started (a checkout's `run.sh` or the Studio container), so a later launch can find and stop it; `sandbox-choice.json` exists only after **Never ask me again**; `release.json` is a fetched manifest; `logs/server.log` and `.1` hold current/previous diagnostics. Exact path follows Electron's userData configuration. |
| `<Install>/compose.studio.yaml`, `<Install>/compose.yaml` | Separate Studio/model Compose projects; worker role has no Studio Compose file. Generated files can be overwritten by setup/update. |
| `<Install>/state/` | Mounted at `/state`: machine state, endpoints, card map, worker token where applicable, home/caches and server-written state. Back up the entire directory. |
| `<Install>/llm/` | Generated presets, active links and user settings under `custom/`. |
| `<Install>/models/` | Pinned model files, `.verified.json` metadata cache and `.part` downloads; mounted read-only into model containers. |
| `<Install>/cache/<service>/` | Per-service runtime caches. |
| `<Books>/<project>/` | `.absp` manifest plus all book data. Mounted under `/projects` in wizard containers. |
| Engine image store | Container images/layers, managed by the chosen engine; outside the Books folder and often outside Install. |

The server keeps its settings (current project, projects root, vault) in `<Install>/state/web/config.json`. Setup and updates never write that file. Setup also writes `<Install>/state/config.json`, which an update merges rather than replaces, but the server does not read it: the Studio container gets its projects root from `AUDIOBOOK_PROJECTS_ROOT=/projects` instead. Back up both. `endpoints.json` and `cards.json` are directly under `state/`.

Current projects use `Data/Source_Data`, `Data/LLM_Data`, `Data/TTS_Data/Qwen` and `Data/TTS_Data/Breeze2` (voices, clips, narration), `Data/Output/Qwen` and `Data/Output/Breeze2`, and `Data/Logs`. Earlier layouts can be migrated when loaded. Keep whole folders and their manifests; do not rename individual label-named chapter artifacts. Text/cast work is shared between backends; audio is separated.

For a source web run, `AUDIOBOOK_STATE_DIR` defaults to the checkout and preserves its layout: `web/config.json`, `endpoints.json`, `web/data/` and machine-local logs/state. Existing legacy vault data can live elsewhere; back up the configured vault/output paths as well as projects. `AUDIOBOOK_PROJECTS_ROOT` changes the projects root. `AUDIOBOOK_TTS_ROOT` or saved `tts_root` names an existing model stack; absent either, source mode only talks to configured endpoints. Changing an environment variable is not a data migration.

## Source-only host tools

The [source web commands](../../README.md#run-the-web-server-from-source) install Python dependencies but not external programs. Keep `ffmpeg`/`ffprobe` on PATH for audio and archives. Document/ebook formats additionally use `pandoc`, Poppler's `pdftotext`, Calibre's `ebook-convert`, and `unar` as applicable; serial import uses `lncrawl` (lightnovel-crawler). Install those through the appropriate host packaging route when needed. The Studio image's [Containerfile](../../deploy/studio/Containerfile) includes these tools and Firefox for crawler use; source mode depends on the host installation.

## Worker role and sharing

Every install can take either role. Each time the app opens it asks **Make audiobooks here** or **Lend this computer's graphics cards**, with last time's choice preselected, so two computers can swap roles from one day to the next. **File → Change this computer's role…** switches without quitting. It is not asked while a Studio server is already running on port 8000 (the app attaches to it) or while an update is unfinished. Each computer keeps its own books: lending never opens this computer's Books folder. Switching takes the model servers down and recreates them with the new role's folders; images and models are reused. The first switch to lending checks the firewall for port 8700 and shows the commands to open it; the app does not change the firewall.

When lending, the app runs model servers and an authenticated agent on LAN port 8700, using `<Install>/mirror` for mirrored project data. Its screen shows an address/token to add on the Studio machine under **Model servers → Workers**. Tokens and mirror data are private installation state. Worker connection, reboot/reconnect and update recovery need separate candidate acceptance before claiming this role is release-supported.

The wizard Studio web port is bound to `127.0.0.1:8000`; model check ports are loopback ports starting at 18100. The desktop supplies a restricted Unix controller socket for this model Compose project. Do not mount a general engine socket into Studio. Source-mode remote sharing requires the password/link and read-only controls in [web/access.py](../../web/access.py), HTTPS, and separate protected-discovery acceptance. Origin checks do not supply authentication.

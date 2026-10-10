# Installing Audiobook Studio

This guide describes source behavior at baseline `4430895a022a5d90593dc47a0ab4831f9dd4ac60` (2026-10-10). It is preparation for a release candidate, not a completed clean-machine report. See [support evidence](SUPPORT.md) and the [acceptance template](CANDIDATE_ACCEPTANCE.md). Sibling hardening changes must be reconciled after integration.

## Before starting

Use a Linux x86_64 computer with a working graphics driver and a card accepted by the candidate's image manifest. The current LLM CUDA image requires NVIDIA driver 580 or newer; the wizard checks it. AMD images currently target `gfx1201`; an arbitrary Radeon is not sufficient. Image coverage and VRAM checks are initial filters, not proof that a workload fits. Measure worker counts, context and batch sizes in the LLM/TTS Setup panels.

Have internet access for images and models, permission to use their licences, and enough space for images, models, temporary downloads, caches and growing audio projects. Sizes change with the release and selected services; there is no universal disk or VRAM figure. Keep a recoverable backup before changing an existing installation.

The desktop wizard needs Podman with `podman-compose`, or Docker with its Compose plugin. NVIDIA access also needs the NVIDIA Container Toolkit and CDI definitions; Docker needs usable CDI configuration. AMD access needs the relevant `/dev/kfd` and render device permissions. The app checks prerequisites and displays distribution-specific commands for Fedora, Debian/Ubuntu and Arch families. **It does not run those administrator commands.** Read and execute the commands for your machine, then click **Check** again. A new group membership requires logging out and back in, sometimes rebooting. Unknown distributions receive documentation guidance instead of guessed commands.

Graphical runtime prerequisite bootstrap is outstanding OS-specific work. Setup is not yet an entirely graphical operation. Do not run the desktop app as root to bypass prerequisite failures.

## Obtain and launch the candidate

Obtain the AppImage and its expected SHA-256 from the maintainer for the exact candidate you will test. Put it in a writable folder if you intend to use in-app replacement updates. From that folder, substitute the actual file name:

```bash
# Replace VERSION with the actual candidate version.
candidate_appimage="./Audiobook-Studio-VERSION-x86_64.AppImage"
sha256sum "$candidate_appimage"
chmod +x "$candidate_appimage"
"$candidate_appimage"
```

Compare the hash to the supplied candidate hash before launching. AppImage runtime/FUSE and Chromium sandbox behavior depend on the host; the baseline has no verified universal recovery path. See [startup recovery](RECOVERY.md#startup-and-stopping). Do not add `--no-sandbox` as a routine installation step.

The repository and distribution images require access arrangements. The 2026-10-10 read-only audit found a private GitHub repository and prereleases; a GitHub release label alone does not mean it supplies an AppImage. See [visibility evidence](SUPPORT.md#distribution-visibility). If your maintainer provides a source checkout instead, use the desktop development commands in [README](../../README.md#desktop-development-and-local-packaging); those require Node.js and downloaded build dependencies. Source packaging is not a clean-machine installation result.

## Follow the wizard

1. Choose **Make audiobooks here** for a Studio install. **Lend this computer's graphics cards** is a separate worker role; see the worker notes below.
2. Review detected cards and choose the model kinds on each. The baseline requires an LLM and either Qwen3-TTS or Breeze; seed-vc goes with Qwen. A card may run several kinds sequentially. Do not treat the initially selected counts as measurements for your machine.
3. Choose Podman or Docker. Use the prerequisite commands displayed for this host, then run **Check** until blockers are resolved. Read any warnings before continuing.
4. Choose distinct, absolute **Install folder** and **Books folder** paths. Models and generated configuration go under Install; complete projects go under Books. The initial suggestions are `~/.local/share/audiobook-studio` and `~/Audiobooks`.
5. Click **Install**. Setup writes Compose files, pulls pinned images, creates the shared network, starts selected model servers and checks health and GPU visibility. It may take time. A refused registry pull displays a login command; run it as yourself, without `sudo`, using the access provided by the maintainer, then click **I have logged in -- try again**. Do not paste a token into a support ticket.
6. Read the model licences and accept those you intend to use, then click **Download**. Files come from pinned Hugging Face revisions and are checksum-checked; no manual Hugging Face file hunt is required for the listed models. **Pause** preserves resumable partial downloads. Network/access failures still need resolving before continuation.
7. Run **Check**. This performs real short model jobs: it consumes GPU time. Proceed only when the selected checks pass, then click **Open Audiobook Studio**. The finished installation record is written at this point.

Setup progress is saved between launches. A retry reuses completed image/model downloads where possible. Re-entering **File → Set up this machine…** on a finished baseline install opens the Install step with prior choices and recreates containers. This is a consequential operation: finish jobs and take backups first. [Recovery](RECOVERY.md) distinguishes setup retries from unverified partial-update recovery.

If this computer already runs Studio on port 8000, the desktop can attach to it. A desktop opened from a checkout can choose source mode automatically. Enter the wizard through **File → Set up this machine…** when that is the intended route; stop an independently started server yourself first. Avoid pointing a candidate acceptance run at an existing live installation.

## Storage and persistent data

The model files and the engine's image store can be on different disks. Choosing an Install folder does **not** relocate Docker/Podman images. The baseline folder check incorrectly combines image and model requirements on the Install disk; H4's checks across the actual filesystems, including unknown capacity, are pending integration. Until verified, check free space on both disks and the Books disk. An inaccessible capacity measurement is unknown, not zero usage or a successful preflight.

For a normal, idle installation these are read-only inspection commands; use only the engine selected in setup:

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
| Electron user data: normally `${XDG_CONFIG_HOME:-~/.config}/Audiobook Studio/` | `install.json` records selected engine, role and folders; `setup.json` saves wizard progress; `desktop.json` saves desktop choices; `server.json` tracks owned server state; `release.json` is a fetched manifest; `logs/server.log` and `.1` hold current/previous diagnostics. Exact path follows Electron's userData configuration. |
| `<Install>/compose.studio.yaml`, `<Install>/compose.yaml` | Separate Studio/model Compose projects; worker role has no Studio Compose file. Generated files can be overwritten by setup/update. |
| `<Install>/state/` | Mounted at `/state`: machine state, endpoints, card map, worker token where applicable, home/caches and server-written state. Back up the entire directory. |
| `<Install>/llm/` | Generated presets, active links and user settings under `custom/`. |
| `<Install>/models/` | Pinned model files, `.verified.json` metadata cache and `.part` downloads; mounted read-only into model containers. |
| `<Install>/cache/<service>/` | Per-service runtime caches. |
| `<Books>/<project>/` | `.absp` manifest plus all book data. Mounted under `/projects` in wizard containers. |
| Engine image store | Container images/layers, managed by the chosen engine; outside the Books folder and often outside Install. |

The baseline generator writes `<Install>/state/config.json`; the server's `web/config.py` actually resolves `<Install>/state/web/config.json` when `AUDIOBOOK_STATE_DIR=/state`. Preserve both files. This discrepancy requires coordinator reconciliation; do not move or edit files to hide it. `endpoints.json` and `cards.json` are directly under `state/`.

Current projects use `Data/Source_Data`, `Data/LLM_Data`, `Data/TTS_Data/Qwen` and `Data/TTS_Data/Breeze2` (voices, clips, narration), `Data/Output/Qwen` and `Data/Output/Breeze2`, and `Data/Logs`. Earlier layouts can be migrated when loaded. Keep whole folders and their manifests; do not rename individual label-named chapter artifacts. Text/cast work is shared between backends; audio is separated.

For a source web run, `AUDIOBOOK_STATE_DIR` defaults to the checkout and preserves its layout: `web/config.json`, `endpoints.json`, `web/data/` and machine-local logs/state. Existing legacy vault data can live elsewhere; back up the configured vault/output paths as well as projects. `AUDIOBOOK_PROJECTS_ROOT` changes the projects root. `AUDIOBOOK_TTS_ROOT` or saved `tts_root` names an existing model stack; absent either, source mode only talks to configured endpoints. Changing an environment variable is not a data migration.

## Source-only host tools

The [source web commands](../../README.md#run-the-web-server-from-source) install Python dependencies but not external programs. Keep `ffmpeg`/`ffprobe` on PATH for audio and archives. Document/ebook formats additionally use `pandoc`, Poppler's `pdftotext`, Calibre's `ebook-convert`, and `unrar` as applicable; serial import uses `lncrawl` (lightnovel-crawler). Install those through the appropriate host packaging route when needed. The Studio image's [Containerfile](../../deploy/studio/Containerfile) includes these tools and Firefox for crawler use; source mode depends on the host installation.

## Worker role and sharing

A worker installs model servers and an authenticated agent on LAN port 8700, using `<Install>/mirror` for mirrored project data. Its screen shows an address/token to add on the Studio machine under **Model servers → Workers**. Tokens and mirror data are private installation state. Worker connection, reboot/reconnect and update recovery need separate candidate acceptance before claiming this role is release-supported.

The wizard Studio web port is bound to `127.0.0.1:8000`; model check ports are loopback ports starting at 18100. The desktop supplies a restricted Unix controller socket for this model Compose project. Do not mount a general engine socket into Studio. Source-mode remote sharing requires the password/link and read-only controls in [web/access.py](../../web/access.py), HTTPS, and separate protected-discovery acceptance. Origin checks do not supply authentication.

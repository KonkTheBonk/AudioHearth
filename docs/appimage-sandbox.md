# AppImage sandbox startup and recovery

Chromium's sandbox is **strongly recommended, never forced**: the app explains a
blocked sandbox and recommends the fix, and you decide. It never changes your
system's security settings or installs anything by itself.

On every launch the project-owned `AppRun` first runs a hidden renderer using the
**same packaged Electron executable**, with no server/controller startup, network
probe, installer, or application IPC bridge. It checks renderer sandboxing, context
isolation, and the absence of Node globals. Each probe is limited to 20 seconds, with
a further two-second forced termination limit. When it passes, the app starts
normally with the sandbox on and nothing is asked.

The launcher adds `--no-sandbox` only after a failed check, to start the app in
"sandbox blocked" mode, which asks you first (below). If you pass `--no-sandbox`,
`--disable-gpu-sandbox`, `--disable-seccomp-filter-sandbox` or
`--disable-namespace-sandbox` yourself (including `=value` forms), that is your
choice: the check is skipped, a warning is printed, and About says the sandbox is
off. Normal windows always keep context isolation, disabled Node integration,
sender-checked IPC, navigation restrictions and loopback Studio binding; with the
sandbox off, only the operating-system sandbox around the renderer is missing.

## When the sandbox is blocked

Nothing starts until you answer. The app shows what the check reported and offers:

- **Show me how to fix it** (the default): opens this guide; the question comes back.
- **Check again**: relaunches the AppImage, which repeats the check (for after a fix).
- **Continue without the sandbox**: the app works normally, without the sandbox. Tick
  **Never ask me again** to continue this way on later launches without the question.
- **Quit**: exits with status 78; nothing was started.

"Never ask me again" is stored as `sandbox-choice.json` in the app's settings folder
(`~/.config/Audiobook Studio/`). The check still runs on every launch, so once the
system allows the sandbox, the app uses it again by itself. To be asked again, use
**Ask me about the sandbox again** in About, or delete that file.

Run your downloaded file from a terminal to capture the error (substitute its real
filename):

```sh
./Audiobook-Studio-<version>-x86_64.AppImage
./Audiobook-Studio-<version>-x86_64.AppImage --audiobook-sandbox-help
```

The second command prints this guide from inside the artifact without opening
Electron. To capture a launch log, redirect stderr to a file you choose. Inspect it
before sharing: host paths and session diagnostics may be present. Temporary probe
logs are private files created by `mktemp` and removed on success or cancellation.
Chromium also uses a separate scratch user/session profile, removed by the launcher
even when the probe crashes or times out. No server log is created by a failed probe.

A failure is a **startup prerequisite failure**, not proof of one specific host
policy. Use the exact error to choose the recovery:

- **No usable sandbox / user namespace permission denied:** host kernel or AppArmor
  policy may block the packaged executable. Ask your system administrator to assess
  an application-specific user-namespace allowance for a stable, trusted executable
  path on your distribution. AppImage mount paths change across launches; a guessed
  profile for a transient `/tmp/.mount_*` path is not a dependable installation fix.
  Any privileged policy change requires explicit user approval and a separate,
  distribution-specific setup flow. This app does not install a profile or claim
  that its installer fixes AppArmor. Do not disable AppArmor or user-namespace
  restrictions globally. If a scoped allowance is unavailable, cancel and use the
  documented browser/checkout route under the machine's existing policy.
- **Root launch / SUID sandbox helper errors:** run as your ordinary desktop user.
  Do not run the AppImage with `sudo` or change ownership/mode of the helper in an
  extracted AppImage. The normal-user AppImage route relies on allowed user
  namespaces, not a privileged helper installation.
- **Missing display, session, or shared library:** launch within a supported desktop
  session and install the missing runtime dependency using the distribution's
  normal package tools. The launcher also requires Bash and GNU coreutils
  (`timeout`, `mktemp`, `readlink`); a desktop dialog tool is optional.
- **FUSE failure before this launcher runs:** follow your distribution's AppImage
  runtime prerequisites. For inspecting an artifact without mounting FUSE, use its
  `--appimage-extract` runtime option in a temporary directory and run the extracted
  `AppRun`. Extraction does not bypass the sandbox requirement. An extraction test
  is not evidence that mounted AppImage launch works on that host.

After the prerequisite is corrected, use Check again or relaunch without sandbox-disable
flags. If it still fails, retain the error, distribution/kernel versions, app
version/hash, and whether you used a mounted or extracted AppImage for support.

## Packaging and acceptance

`desktop/package.json` pins Electron and electron-builder. The builder's default
AppRun uses `unshare` as a heuristic and silently adds `--no-sandbox` on failure.
Our `afterPack` hook copies the project-owned AppRun into the app directory; the
pinned builder copies that directory over its generated staging launcher. The
artifact verification hook extracts each completed AppImage and checks its launcher,
recovery guide and desktop entry. A changed builder copy order must fail this gate.
The hooks do not patch dependencies or publish anything.

```sh
cd desktop
npm ci
node --test test/sandbox.test.js
npm test
# If the host Node rejects directory discovery, use explicit files:
node --test --test-isolation=none test/*.test.js
npm run dist -- --publish never
node build/verify-appimage.cjs dist/Audiobook-Studio-<version>-x86_64.AppImage
```

Fixture tests simulate allowed/blocked probes, retry, cancellation, missing tools,
and preserved renderer/IPC/navigation restrictions. The built artifact checks prove
that the intended launcher was packaged. Neither substitutes for real session
acceptance. Before release, record candidate SHA and AppImage SHA-256, OS/kernel,
Electron/builder versions, mount/extraction route, and exact results for:

1. Normal-user mounted launch on a host that allows the Chromium sandbox; setup and
   the Studio UI function with sandbox/isolation/IPC/navigation restrictions intact.
2. Blocked-policy launch in a separately prepared lab: the question appears before any
   service starts; Quit leaves nothing running; Continue works unsandboxed and About
   says so; "Never ask me again" skips the question next launch; Check again after an
   explicitly approved scoped fix starts sandboxed.
3. Missing dependency/display and timeout paths: the question, never a false pass.

Do not alter the host policy merely to run automated fixtures. Candidate acceptance
under allowed and blocked kernel/AppArmor policies remains a lab/session gate until
measured. No GPU, model download, clean-machine or release certification follows
from the sandbox check.

References: [Electron process sandboxing](https://www.electronjs.org/docs/latest/tutorial/sandbox)
and [AppImage Electron sandbox prerequisites](https://docs.appimage.org/user-guide/troubleshooting/electron-sandboxing.html).

## Strong recommendation instead of a block — 2026-10-10

User decision: the app never installs anything without approval and offers as much
choice as possible, so a blocked sandbox is a strong recommendation, not a refusal,
with a "Never ask me again" checkbox on continuing. Taken over by Claude on
`codex/appimage-sandbox`: the launcher no longer refuses (blocked mode instead, no
host dialog tool needed), the question is a native Electron dialog
(`src/sandbox.js` `confirmBlocked`), About shows the sandbox state and can undo
"never ask". `node --test test/sandbox.test.js`: 19 passed; the full desktop suite
is recorded on the PR. Packaged/session acceptance below is still pending.

## H6 worker evidence — 2026-10-10

Implementation base: `4430895a022a5d90593dc47a0ab4831f9dd4ac60`;
branch: `codex/appimage-sandbox`. This is worker evidence, not release certification.

Before the coordinator relayed the human's rule reserving **all further test
execution to the coordinator**, these checks completed:

- `node --test --test-isolation=none test/sandbox.test.js`: 16 passed, zero failures
  or skips. This included scratch-profile routing, retry/cancel, timeout, flags,
  startup branching, renderer preferences, navigation and sender checks.
- `timeout 60s node --test --test-isolation=none test/*.test.js`: 101 passed, zero
  failures or skips using synthetic HTTP/process fixtures and fake engines. The
  suite was run with loopback access after inspecting its isolation.
- `npm test`: failed on the exposed Node 24.21.0 runtime because its existing
  `node --test test/` command treated the directory as a module. Explicit files and
  `--test-isolation=none` gave the results above. The earlier child-isolated
  invocation reported only file-level results and was not counted as 16 passes.
- Local AppImage build with publication disabled: passed, including the built-in
  extraction check of the actual AppRun, guide and desktop entry. Dependencies:
  Electron 44.5.1 / electron-builder 26.15.3; build host reported CachyOS kernel
  `7.2.9-1-cachyos`. The cached Electron ZIP matched its pinned SHA-256 before use.
  Build caches stayed under `/tmp`, and no artifact was published.
- Last built artifact SHA-256:
  `545414adc2184c7ff1b5cdb76c43fee844aa1d4ed94eca96ee279b7d8a2eb459`.
  This identifies the local, uncommitted build before this evidence section and
  subsequent regression additions; rebuild the final PR head for acceptance.
- A hidden **unpacked executable** probe used a temporary profile,
  `--ozone-platform=headless` and `--disable-gpu`; it exited 139 (segmentation fault).
  It overlapped a rebuild of that unpacked executable, so the result is
  inconclusive and cannot establish a host sandbox defect or success. No mounted
  AppImage renderer/session launch was certified.

After receiving the rule, the worker sent a stop request for its outstanding build;
that process had already completed its artifact check. No further tests, package
launches, hardware checks, or builds were initiated. Three additional regression
cases (missing/relative probe profile, the dedicated preload's narrow bridge, and
failed scratch allocation preserving an inherited unrelated path),
stronger unauthorized-IPC assertions, and final cleanup/docs refinements were
written/static-reviewed **without execution**. The final PR head needs coordinator
verification. No inference, model service or GPU hardware probe was run. The
attempted Electron startup disabled GPU acceleration, but the worker cannot attest
that no low-level graphics library/driver initialization occurred before its crash.
No host GPU configuration, AppArmor policy or user-namespace setting was changed.

Coordinator rerun commands (from `desktop/`, when authorized):

```sh
node --test --test-isolation=none test/sandbox.test.js
node --test --test-isolation=none test/*.test.js
npm run dist -- --publish never
node build/verify-appimage.cjs dist/Audiobook-Studio-0.3.5-x86_64.AppImage
```

The worker's cached build command, if the same verified cache is available, was:

```sh
env -u ELECTRON_RUN_AS_NODE \
  ELECTRON_BUILDER_CACHE=/tmp/h6-builder-cache \
  XDG_CACHE_HOME=/tmp/h6-xdg-cache \
  APPIMAGE_TOOLS_PATH=/home/alex/.cache/electron-builder/appimage-12.0.1/appimage-12.0.1-qkv17 \
  timeout 90s npm run dist -- --publish never --config.electronDist=node_modules/electron/dist
```

Use a fresh stable artifact, a scratch profile, and coordinator-controlled lab/session
setup for actual allowed-policy and blocked-policy acceptance. Check the application's
normal renderer/IPC/navigation behavior separately from the hidden probe. The main
file integration touches only the startup sandbox gate, probe branch and About text;
H1 updater, H4 setup/storage and H3 backend lifecycle implementations remain separate.
H7 should include `test/sandbox.test.js`; H8 should reference this guide and retain
pending package/session acceptance until the coordinator records it.

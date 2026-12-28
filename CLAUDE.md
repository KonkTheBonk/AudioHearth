# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
python -m venv .venv && .venv/bin/pip install -e .   # deps only; nothing is importable as a package
./run.sh                                             # serve on 127.0.0.1:8000
./run.sh --reload                                    # extra flags pass through to uvicorn
```

Keep the port at 8000 — the browser origin guard accepts that port only.

### Tests

No test framework and no test dependency. Each file is executable and self-contained:

```bash
.venv/bin/python tests/test_speaker_matching.py          # run one
for t in tests/test_*.py; do .venv/bin/python "$t" || echo "FAILED $t"; done
```

Every file scans `globals()` for `test_*` functions in its `main()`/`__main__` block, so a new
test function is picked up by adding it. Three files used to call a hardcoded list instead
(`test_export.py`, `test_series_migration.py`, `test_text_hygiene.py`) and silently ignored
anything added later — a deliberately failing probe in `test_export.py` reported `30/30 passed`,
exit 0. Fixed; keep the `globals()` convention if you add a file.

Exit code is the only reliable signal: the word "failure" appears in the healthy
`OK -- 0 failure(s)` line, so grepping for it gives false hits.

Run the suite in a CLEAN environment. An exported `AUDIOBOOK_STATE_DIR` (e.g. a throwaway studio's state with a
worker registered) leaked into tests that switch a project's backend, and they told the REAL worker to stop Breeze and
start Qwen (2026-10-09, replayed against a dummy agent: 6 /setup calls). Every test that can switch servers now pins
its own temp state dir; a new one must too.

Some tests touch real services. `test_cancel_partial_unit.py` drives `run_phase_4`, which refuses
to start while the TTS server has a model resident — it stubs that guard, because otherwise the
suite goes red during any narration run for reasons that have nothing to do with the code.

## Architecture

`README.md` has the six user-facing stages. What follows is the part that only becomes visible
after reading several modules.

### Layout

- `lib/` — flat module directory, no package. Everything imports by bare name (`import narration`).
  `run.sh` and `web/server.py` put `lib/` on `sys.path`; `pyproject.toml` declares `py-modules = []`
  precisely so setuptools does not try to package it.
- `web/server.py` — one large FastAPI app (~3.6k lines). Endpoints are thin; the logic is in `lib/`.
- `web/static/` — vanilla JS, no build step. The UI (`/`) is `web/static/v2/`: ES modules served from `/ui/` with
  `Cache-Control: no-cache` (an import can't carry a ?v= stamp). Frontend edits need only a reload, never a restart.
  Fonts are local (`v2/fonts/fonts.css`) so the desktop app works offline. The classic UI (`web/classic/`) is OFF
  (2026-10-15, #30): served at `/v2` only with `AUDIOBOOK_CLASSIC_UI=1`, left out of the studio image unless built with
  `--build-arg CLASSIC_UI=1`; it is not maintained.
  MARKUP IS BUILT WITH html`` (`core.js`, #30): it escapes every ${} unless the value is itself html``/`raw()`, so a
  value is text by default. Lists render as arrays (no `.join("")`); `joinHtml(items, sep)` where a separator or a
  `|| fallback` is needed. `+` or `.join()` turns html back into TEXT (escaped by the next template: tags on screen);
  `esc()` inside html`` escapes twice. `tests/test_html_escaping.py` checks the source for all of these (tests/jslex.py).
  Every response carries a CSP (`access.SECURITY_HEADERS`: `script-src 'self'`) -- no inline script, no on*= handler.
- `desktop/` — Electron shell (step 1 of local/Deploy_Plan.md): shows the web UI from 127.0.0.1:8000, attaches to a
  running server or starts `./run.sh` itself (bash wrapper closes inherited fds), finds its server via `/api/identity`
  (`pid`, `jobs`, `busy`). `src/backend.js` has no Electron import (`npm test` = node --test, random ports). Test hooks
  `AUDIOBOOK_DESKTOP_*` are inert when packaged. Electron does not implement `window.prompt` (the classic UI used
  `askText()`). From a VS Code terminal unset `ELECTRON_RUN_AS_NODE` (npm start does). Electron's single-instance lock
  can let two near-simultaneous launches through; `instance.lock` (O_EXCL, rename-aside takeover) is what stops them.
  Headless E2E: `--ozone-platform=headless` segfaults; run inside `kwin_wayland --virtual --socket <name>`.
  Container CONTROLLER (2026-10-07, `src/controller.js`): in stack mode the app serves a unix socket
  (`$XDG_RUNTIME_DIR/audiobook-studio/controller.sock`, 0600) that the server's container mounts (the DIRECTORY) in place
  of the Podman socket; `tts_mounts` sends compose up/stop/down, listing and stop/restart-by-name there when
  `AUDIOBOOK_CONTROLLER` is set. One compose project (models compose beside compose.studio.yaml, or `models_compose` /
  `$AUDIOBOOK_STUDIO_MODELS_COMPOSE`), fixed argv, serialized. Lives in the app: with the app closed, container operations
  fail with a clear message. No links + controller = a project load only stops/starts services (`apply_services`).
  SETUP WIZARD (2026-10-08, step 6 of local/Install_Plan.md, `src/install/` + `pages/setup.html`): with no server spec
  the app opens it (test hook `AUDIOBOOK_DESKTOP_SETUP=1`; menu "Set up this machine…"). hardware.js (nvidia-smi + sysfs/
  KFD, no ROCm on the host) -> engine.js (Podman/Docker + NVIDIA toolkit/CDI + AMD groups; `cdi.js`: a CDI spec naming a file an OS update removed is caught here and again before install/update replace servers, /var/run/cdi wins over /etc/cdi; per-OS commands SHOWN, never
  run) -> compose.js (pure: compose.yaml project `audiobook-models`, one service per kind x card named
  `<qwen3-tts|seed-vc|breeze-tts|llm>-<nvidia0|amd0>` = container_name; no LLM when no card can hold it (#25, 2026-10-26: <~10 GB;
  `Wizard.llmPossible`) -- endpoints.json lists none, `endpoints.none_enabled` -> `llm.backend_urls()` is [] and a call raises
  `llm.NoBackend` saying to add a worker; LLM Setup's context floor is 45k (below it ~80% of calls failed); compose.studio.yaml project + container `audiohearth` (installs from 0.4.19 and older: `audiobook-studio`, replaced by the next update -- Wizard.update downs `previousStudio` by its recorded name),
  127.0.0.1:8000, no host net/socket/GPU; network `audiobook`; state/{cards,endpoints,config}.json; llm presets sized
  with a 3.5 GiB desktop reserve -- 5 workers failed to load on the display 4070) -> deploy.js (pull skips present
  images; pulls are ALWAYS anonymous, `registry.js` -- an expired saved Hub login broke a clean install, 2026-12-23; `up --force-recreate`) -> models.js (HF at the locked revision, resume, sha256 /
  git sha1, models/.verified.json) -> smoke.js (one real job per server in a temp project) -> install.json in userData
  (written ONLY when the check passed) = production: serverSpec reads it. images.json is BUNDLED (extraResources).
  Verified 2026-10-08 on this machine into /mnt/SteamSSD/install-test2 (both cards, 8 servers), UI driven over CDP in
  `kwin_wayland --virtual` (electron `--remote-debugging-port`): wizard -> Studio showing the install's cards.
  ROLE EACH LAUNCH (2026-10-10, the user's design): every install takes either role; main.js `askRole` asks at every
  launch (last role preselected; skipped while a Studio answers on 8000, an update is unfinished, or STACK/REPO is set;
  menu "Change this computer's role…"). `Wizard.switchRole` downs BOTH compose projects first (a mount is fixed at
  creation: restarted as they were, a worker's servers would serve the books), renders from `appliedImages` (never a
  fetched, uninstalled release), rewrites install.json's role. Each computer keeps its own books: `booksDir` = Books,
  `mirrorDir` = <install>/mirror, `servedDir(role)` = what /projects is; a pre-change worker's booksDir WAS the mirror
  (load() moves it, switchRole asks for a Books folder). Firewall for 8700 is checked on the first switch to lending.
  WORKERS (2026-10-08, local/Worker_Plan.md, released in v0.2.0): setup role "worker" = model servers on `<install>/mirror`
  + `web/worker_agent.py` (studio image) on 0.0.0.0:8700, Bearer token (state/worker.token); the agent proxies
  `/s/<service>/...` to the server ROOT and keeps the mirror (`/files/...?project=`, sha256). Main machine: Model servers
  -> Workers (`lib/workers.py`, state/workers.json) adds endpoints entries `<addr>/s/<service>` recognised by address;
  the audio clients' `_post` copy in what a request reads (`workers.prepare`) and copy back the clips it wrote
  (`workers.finish`); llm.py sends the token as the OpenAI api_key. seed-vc wants names WITH .wav.
  WORKER SETUP (2026-10-08, branch worker-setup): LLM/TTS Setup list workers' cards keyed `<host:port>/<service>`
  (`lib/worker_setup.py`; stored with the project ONLY once applied -- until then the worker runs its own setup);
  Apply/project load send them to the agent (`/setup`, `/setup/llm` = llm_setup.apply on the worker, `/setup/services`
  = start/stop audio servers) which acts through the WORKER app's controller (agent mounts ./llm + the controller dir).
  A Breeze project stops the workers' Qwen/seed-vc too. Model servers panel = `/api/topology` (per computer, per card).
  OFFLINE (2026-10-13, the user: a worker added and then gone "should just show Offline"): connect refused / timeout =
  `worker_setup.WorkerOffline`, never a problem -- the project-load/startup push skips it (no stack_warning), its cards
  read Offline (setup popups, Model servers panel), the pools already leave it out (health checks / no slots), and
  `server._catch_up_workers` sends it the project's setup, to it only, once its /ping answers. A worker that answers
  and refuses is a problem: one line per distinct error (`worker_setup.summarize`; it was 8 lines for one worker).
  verify_bound skips a worker's server (its mirror is a cache). Remote keys never go through cards.carry_over.
  UPDATES (same branch, `desktop/src/install/update.js`): releases go through Docker Hub (chosen while the GitHub repo was private; public since 2026-12-23):
  `<repo>:channel` (scratch image, /release/images.json + `appimage`) and `<repo>:appimage-<v>`; `images.py release`
  publishes (servers/channel.json remembers the last AppImage pushed). ONE COMMAND: `servers/tools/ship.py --notes "..."` (2026-10-10):
  tests, build/check/push the images whose inputs changed, bump + build the AppImage when desktop/ changed since the last
  version commit, write, commit, `release` (channel LAST but before git push), record channel.json, tag + push, `gh release create` (pre-release below 1.0.0, normal from there on, `--prerelease` to force; notes from `servers/releases/<release>.md` -- NOT docs/,
  a studio input; the AppImage attached the first time a release carries it, and to EVERY normal release: "Latest" is where new users look); `--dry-run`
  prints the plan; resumable with the same release number (builds the AppImage while channel.json lacks that version). images.json `release` (number) vs `app_version`
  (the AppImage it needs): a container-only release keeps app_version, so machines update without a new AppImage.
  Check for updates (sidebar via `window.desktop.checkUpdates`, File menu, right-click, worker screen, every error screen
  of an installed machine -- KDE's global menu hides File, 2026-10-23 --, quietly once per launch; a failed server start
  also offers the update of an install set up by an older app): newer app -> download + sha256 + rename over $APPIMAGE + restart (`src/restart.js`, NEVER app.relaunch: it sets no_new_privs, so fusermount cannot mount the AppImage; `continue-update.json` makes the new app go on without asking); then `Wizard.update` pulls/recreates ONLY
  services whose compose block changed (+ an LLM whose starting preset changed), downloads only missing models, smoke on
  those, stamps install.json `release`. userData/release.json = the release this machine runs (imagesFile prefers it
  while newer than the bundled one). Re-running setup now MERGES state/endpoints.json (workers and on/off kept).
  An unfinished update is PINNED to its release (setup.json updatePending): Retry redoes that release even after the
  channel moved on. Its Studio check fails on `stack_error` only (2026-10-13): failing on `stack_warning` too made a
  0.4.4 update that could never finish while a worker computer was off -- the normal start screen shows a warning.
  Test seam: AUDIOBOOK_DESKTOP_TEST_CHANNEL=localhost/... (no pull); AUDIOBOOK_DESKTOP_TEST_NO_UPDATE_CHECK=1.
  Pitfall: containers started by the app inherit its fds -- a test app's --remote-debugging-port stayed held by conmon.
  Released on main through v0.3.4 (2026-10-08). Since: agent `/setup/restart` (emergency stops reach workers),
  `state/services.json` (a worker's off list; its app starts only the rest), `/api/topology/test` (Test connection).
  LLM POOL = finish-time load balancer (lib/llm.py `_plan`): each call where it should FINISH soonest -- start cost =
  own duration + slowdown of the calls already there; wait cost = next free slot behind queued waiters + duration.
  Learns `_speed[url][n]` (per-call tok/s at n calls; unmeasured loads extrapolated with SHARING=0.7) and
  `_length[label]`; persisted in `<state>/llm_speeds.json` (tests patch `_learned_path`). Unmeasured idle card = try;
  nothing measured = fewest in flight. Simulated on the chunking shape: 16.7 min vs 22.6 (fewest) vs 18.5 (round robin).
  Tests that acquire repeatedly in one thread must reset the learned state (`_pool_state()`), or acquire WAITS forever.
  VOICE REUSE: both render paths' same-position reuse must check the voice fingerprint (`narration._same_voice`) --
  without it a redesigned voice's lines stayed in the old voice on every render (#29's fix only covered moved clips).
  A redesigned voice also makes a finished chapter's mark stale (`accepted_state` -> `voices_changed`).
  PER-VOICE GAIN (lib/voice_gain.py): manifest `voice_gain` {backend: {voice folder: dB}}, added to the per-clip
  levelling target (audio_mastering.normalize_batch gains=); part of narration._built_from so a change rebuilds only
  its chapters. SLEEP: main.js `keepAwake` holds systemd-inhibit (tail --pid of the app) + powerSaveBlocker while jobs
  run / a worker serves (+10 min).
  BREEZE CASTING (2026-10-09, local/Breeze_Casting_Plan.md): enrichment runs the PROJECT ENGINE's prompt only --
  Qwen: prompt_to_enrich_voice_profile (no Breeze half any more); Breeze (or extend_only): lib/breeze_casting.py +
  `prompt_to_cast_breeze_voice` (benchmark form: sex/age first, the text's own defining sound words, resting manner,
  role last; model writes it, `_validate` checks it against the returned profile: stated age bucket, sex said and
  not contradicted, no music words -- Breeze SINGS "song-like/melodic" --, no emotional states, no name unless the role
  uses it as a noun). Group context (same sex/age) replaces differentiate_cast. `breeze.design_version` (CAST_VERSION
  2 = CURRENT_VERSION): older designs count as none (design_description None), voices record `design_version` in
  meta.json -> Step 3 "older design" + Generate all redoes them; server `_start_job` refuses narration while
  `outdated_cast_voices` is non-empty. Breeze age for archetype routing / gates = `breeze_casting.age_fields`.
  A/B on a fresh book: 7-3 by ear for the new prompt although CAMPPlus says the cast is ~0.1 more alike (user chose
  the ear). User rule: prompts stay GENERIC, never a line for one test case. Breeze SEX CHECK = lib/breeze_sex_check.py:
  CAMPPlus lean vs 8 shipped references (lib/breeze_sex_reference/, copied to <breeze output>/_sex_reference),
  |lean| >= 0.10 decides, inside it the F0 range does -- mean F0 failed believable fast/shouting men (207-321 Hz).
  Harness pitfalls: unload the LLM before Breeze work and unload Breeze (wait for "loaded": false + ~10 s) before LLM
  calls, or the router answers "failed to load" and 3 retries burn in seconds.
- `deploy/studio/Containerfile` + `ai-tts/compose.studio.yaml` (stage A, 2026-10-07): the server as a container in its OWN
  compose project (a project switch `down`s the whole ai-tts project). Host network, `/mnt` and `$HOME` at their own
  paths, the host's rootless Podman socket, keep-id. Machine state comes from `AUDIOBOOK_STATE_DIR` (`lib/app_paths.py`;
  checkout layout, defaults to the checkout). `AUDIOBOOK_START_MODEL_SERVERS=1` makes the server rebind the loaded
  project's model servers at start (busy "start the model servers"). Identity `instance` (not pid -- it is 1 in the
  container) is what the desktop app adopts by. Pitfalls: a missing podman.sock becomes an empty DIRECTORY when
  mounted; `podman` prints warnings on stderr (parse stdout only); stopping the container mid-rebind leaves the stack
  down; a test that sets XDG_CONFIG_HOME also moves podman's storage.conf (graphroot is /mnt/SteamSSD/Containers).
- `servers/` (2026-10-07, from the old `ai-tts` repo with history): model-server sources -- qwen3-tts, seed-vc,
  breeze-tts, each `Containerfile` (CUDA) + `Containerfile.rocm`; LLM = upstream llama.cpp b11028 by digest (replaced
  ai-stack's `llama-combined`, same code). Every build input pinned: base digests, `requirements*.lock.txt` read from
  the working images (constraints, `-c`), the shared ROCm prefix as an exact `--no-deps` list (byte-identical in all
  three). `models.lock.json` (from `tools/lock_models.py`) = every model file: repo, revision, size, sha256 / git sha1.
  The LIVE stack still runs from `/mnt/SteamSSD/ai-tts` until the setup step replaces it (local/Install_Plan.md):
  change servers here, not there.
  Per-project requests: with `PROJECTS_DIR` set a server resolves `project` (sent by every client request,
  `projects.server_project`) to that project's Voices/Clips; `server/project_roots.py` must stay byte-identical in all
  three. Qwen's prompt cache is keyed (voices root, name). Responses carry `rel` (seed_vc.clip_rel).
- `AI Prompts/` — every LLM prompt is a plain file loaded by `llm.load_prompt()`, split on
  `---SEPARATOR---` into system prompt and user template. Editing behaviour usually means editing
  one of these, not Python.
- `scripts/voice_pipeline/` — thin per-stage CLI wrappers. `main.py` is a CLI for stages 1–2.

### One project = one folder

`lib/projects.py`. A book lives entirely in `<projects root>/<project>/`: the BOOK LAYOUT (2026-10-07, the user's
design), one book per project:

```
<project>/
  <project>.absp
  Data/
    Source_Data/      <book>.txt, .chapters.json, .volumes.json, .export.json, .hygiene.json, _uploads/, covers/
    LLM_Data/         Chapter …/ notes, Characters/, characters.json, .clusters.json, script/, pacing.json
    TTS_Data/Qwen/    Voices/ (-> /voices)  Clips/ (-> /output)  Narration/ (chapter wavs + manifests)
    TTS_Data/Breeze2/ the same
    Output/Qwen/, Output/Breeze2/      exports
    Logs/
```

- Every path goes through a layout-aware helper -- `projects.source_dir/llm_dir/voices_dir/audio_dir/narration_dir/
  export_dir/logs_dir`, `vault.book_dir` (= LLM data; the ~60 notes joins) / `vault.source_dir`, server
  `_book_dir(name)` (= SOURCE data only), `audio_backend.narration_dir/export_dir/book_audio_trees`. Never join a
  folder name by hand: a project not yet moved answers with its old paths (`uses_book_layout` = Data/ exists).
- Older projects move on their next load (`tts_mounts.switch_to`, containers down): pre-split -> backend layout
  (`move_to_backend_layout`) -> book layout (`move_to_book_layout`: staged in `Data.partial/`, one rename to `Data/`
  at the end, resumable, refuses clashes, refuses notes still at the project top level). Verified on a reflink copy
  of Zenith: 36,829 files, 0.02 s, every status route identical, narration 12,921/12,921 chunks still done.
- Tests that build an old-layout project by hand must say so (`_pre_book_layout_project`, `_old_layout_project`);
  `projects.create` makes the book layout.

**Two audio backends, one tree each** (`lib/audio_backend.py`, 2026-10-02). The manifest key
`audio_backend` (`qwen` | `breeze`, set on the Import step) decides which tree the voice,
narration and export steps work in; text artifacts are shared and carry a field set per backend.
Breeze's weights licence makes everything it renders non-commercial, which is why the outputs are
kept apart on disk.

- Anything that reads a clip or a rendered chunk by name must go through `voice_paths.root()` /
  `narration._mount_root()` / `audio_backend.book_audio_dir()`, NOT the constants
  `voice_paths.VOICES_ROOT` / `narration._OUTPUT_MOUNT_ROOT` (those are the Qwen roots, kept because
  tests patch them). Both trees use the SAME registry names for different clips -- the voice
  fingerprint cache is keyed by tree for that reason.
- Label-keyed operations (renumbering, deleting a volume -- `series_migration._audio_trees`) must
  reach EVERY tree, not just the active one.
- A project still on the pre-split layout (`voices/`, `audio/` at the root, `narration/` and
  `export/` in the book folder) is moved into `qwen/` by rename on its next load
  (`tts_mounts.switch_to` -> `projects.move_to_backend_layout`, containers stopped first).
  Registry names are relative to the mount, so nothing re-renders; verified on a copy of Zenith:
  574 voices and 13,078/13,078 chunks reusable before and after.
- A Breeze project refuses the seed-vc jobs (emotion pool and packs -- it has none) and, until
  plan phase 4, narration, in one place: `server._start_job` -> `audio_backend.require_job`.
- **Breeze voices (Step 3, phase 3):** `voice_generation` branches on `is_breeze()`. Designed from
  `voice_enrichment.breeze_design_for()` at a cfg (default 4; temperature is fixed per server), seed in
  `breeze.seed` (never `voice_seed`; `persist_seed` / `patch_character(nested=)`), its own seed lists
  (`seed_registry(backend=)`: manifest `breeze_used_seeds`, `web/bad_seeds.breeze.local.json`). The
  server writes to its /output (/voices is read-only) and the app moves the clip into the voices tree
  and writes `neutral.reference.txt` -- that pair IS the registration. One seed = a different voice on
  each card, so meta records `server` and a regenerate goes back to it. "Generate all" (cast and
  archetypes) runs one thread per Breeze server (`_run_on_breeze_servers`), seeds pre-assigned.
  Archetypes design from `generic_cast.BREEZE_DESIGNS`; similarity uses the Breeze server's CAMPPlus.
- **Only the active backend's audio servers run** (`audio_setup.write` / `apply_backend`, on project
  load and on the Import-step switch): a Breeze project stops qwen3-tts, seed-vc and their amd twins;
  TTS Setup in Breeze mode is the `breeze` kind (breeze-tts :7860, breeze-tts-amd :7861).
- **Noise in pauses** (`lib/noise_qc.py`, Export step): clips are either a faint noise bed (-50..-57 dBFS) or
  digital silence in their pauses, and the clean/noisy SWITCH is what the ear catches. The fix the user approved
  is a pause gate (ramps inside the pause, speech untouched), applied only to noisy clips with originals kept;
  a room-tone bed was judged worse, afftdn/anlmdn/RNNoise did not move the pauses. Metric pitfall: a clip's
  "quietest frames" are often quiet SPEECH -- only runs of >= 80 ms well below the speech level are pauses.
- `seed_registry` defaults the backend to that of the project passed, else the loaded one's. Tests must
  pin `AUDIOBOOK_PROJECT`: with a Breeze project loaded, an unpinned test's bad seed landed in the real
  `web/bad_seeds.breeze.local.json`.
- Until the project's next load moves it, a pre-split project's Qwen narration keeps resolving to
  the old `<book>/narration` (`projects.book_audio_is_legacy`) -- reading the empty `qwen/` tree
  would report the book unrendered and re-render it. `audio_backend.mount_root` refuses a Breeze
  path while its ai-tts link is missing: a write there would create a REAL folder that every later
  load refuses to replace (a test did exactly this, 90 clips into `ai-tts/breeze-voices`).
- Tests that touch audio paths must pin `AUDIOBOOK_PROJECT` to a non-project: otherwise the user's
  loaded project -- and its backend -- decides which real tree they write into.

**Breeze fields in the shared text data** (always written by fresh runs, both backends' worth):
- `accent` on Phase A notes and B2 profiles (null without evidence). `_hash_notes` adds it to the
  payload ONLY when set, so every note written before it hashes exactly as before -- verified: the
  Zenith B1 checkpoint (308 notes) still matches. Do not add new note fields to the hash
  unconditionally, or every finished book re-clusters.
- `breeze: {design, seed}` on characters (enrichment returns `breeze_design` with the Qwen fields).
- `direction` per script line (chunking). Breeze-only: `narration._script_content_hash` leaves it out
  for Qwen. A bad direction is DROPPED (`scene_chunking._drop_bad_directions`), never a retry.
  EVERY Breeze line is directed (2026-10-09): a plain clone (cfg 1) reads flat/robotic -- the user heard the whole
  narrator that way, because chunking was told to leave most narration "". Now: no direction -> fallback
  (`breeze_narration.NARRATION_DIRECTION` / `EMOTION_INSTRUCTIONS`), consecutive same-fallback lines merge; prompts say
  never ""; Extend treats "" as missing. No cfg below `breeze_tts.CFG_MIN` = 2 (clamped where payloads are built). Only
  the runaway repair's last resort is still a plain clone.
  CLIP ENDINGS (2026-10-14, `lib/clip_ending.py`): Breeze sometimes ends a clip with a burst after the line (thump,
  "vinyl skip", invented yelp) -- in the RAW output; pacing keeps it. Detected by WHERE it sits: the last piece of sound
  reaches the cut (<50 ms), follows a dip (>=30 ms) and is <=250 ms. Set by the user's ear: 10/10 on Zenith, 6/6 on
  Reluctantly Isekai'd (2.0% / 6.4% of clips); a pitch/spectrum rule missed 4 of 5 real ones. Render time:
  `breeze_narration.retry_ending` (seed+1, seed+2; keeps the unit hash, like _repair). Rendered chapters: QC check
  `clip_endings` + POST /api/narration/repair-endings (`repair_clip_endings`, re-assembles only changed chapters).
- "Extend to Breeze" for data made before: `voice_enrichment.extend_character` (cast; never moves a
  Qwen field) and `lib/breeze_extend.py` (scripts; writes `direction` and nothing else, per batch,
  under the path lock, only onto lines whose text is unchanged). UI: banner atop Step 2 in Breeze mode.
- **Differentiation** (`voice_enrichment.differentiate_cast`, end of every enrich run, Breeze only): main-cast
  characters grouped by sex / age bucket / pitch band; in a group with 2+ members without a text accent, the one
  in most chapters is left alone and each other gets an INVENTED accent and/or texture, stored as
  `breeze.invented = {accent, texture, same_origin_as, design, among}` -- never in the top-level `accent` (evidence
  only) or `breeze.design`. `breeze_design_for()` is what a Breeze voice is designed from. A repeated accent in the
  group is a retry unless shared with the `same_origin_as` relative (`accent_core` folds "soft RP" etc.).
- **A voice description is one fixed sound** (`validation.situational`): "when moved", "occasionally", "can shift
  between" in a `vocal_trait` or a Breeze design is a retry -- no TTS engine can act on a condition. Existing
  designs that fail it count as missing, so Extend to Breeze redoes them.
- Rewrite passes have a `scope`: "both" or "breeze" (`script_patches/breeze/`, a second layer computed
  on the accepted "both" text and flattened by `narration._read_script` for Breeze only). Inline
  vocal events like "(laughing)" belong there -- Qwen would read them aloud.
- **The vocal-events layer is tracked PER LINE** (2026-10-15): `line_shas` + `density`/`asked` in each events layer;
  a rewrite accepted afterwards = "reworded" (only `_targets` of the changed lines are re-asked, `select(fixed=)` keeps
  every other event byte-for-byte); another line count = whole redo. Layers without `line_shas` use the lines a rewrite
  touches + lines whose event no longer fits (a retracted edit); most events (2+) off = re-chunked, whole. Density = manifest `vocal_events.density` (`DENSITY`, implied events per dialogue lines); lowering re-picks
  from stored `proposed` (no LLM), above `asked` needs a run. The Rewrites tab comes BEFORE Vocal events.

**The project name and the book name are independent** (history below; since the book layout no folder is named after the book any more -- the book name survives as a LABEL in file names, registry names and Clips paths, so it still must not be changed casually). Every notes path
in the codebase is the same join — `vault_path / book_name / …`, in about twenty places — so what
`vault.default_vault()` returns decides where notes land. It returns the **project**, so they land
in `<project>/<book>/`. It used to return the projects *parent*, which forced `book_name` to equal
the project folder's name for that join to resolve inside the project at all; ingesting a book
whose file was named differently then sent its notes to a sibling directory while its text, voices
and audio went into the project — both halves written exactly where each was told, neither
reporting anything.

Consequences:

- `config.output_dir()` and `vault.default_vault()` both redirect when a project is loaded, and
  fall back to the old `web/data/` + configured vault when one is not. That fallback is what keeps
  an un-migrated install working, not dead code. Book-specific files go through server.py's
  `_book_dir(name)`, which takes the name rather than reading the loaded book — several endpoints
  ask about a book that is *not* the loaded one.
- A project created before the book named its own folder keeps its notes at the project root.
  `projects.notes_at_project_root()` detects it and `projects.relocate_notes()` moves them down,
  flattening the old `book/` subfolder on the way.
- **Phase B checkpoints hash a note by its identity *within* the book** (`Chapter X/Name.md`), never
  its absolute path. Hashing the path meant any move — relocation, restore to a different
  directory, a changed projects root — silently discarded valid clustering. After a pure move,
  `character_modeling.restamp_note_hashes()` recomputes the checkpoint and every page's
  `member_notes_hash`; it matches pages by their "Appears in" links, because the hashes it is
  rewriting are exactly what cannot be trusted mid-migration.
- Podman resolves a bind-mount source at container **creation**, so repointing the symlink under a
  running container does nothing. Switching projects is down + up (`lib/tts_mounts.py`), which is
  why it is refused while any job is active.
- Registry names deliberately keep their `<book>/` segment. Narration's chunk hash is
  `text|voice_name|seed|temperature`, so shortening a voice name invalidates every manifest and
  re-renders the book. The redundant level inside the project costs nothing; dropping it is a
  separate change that has to rewrite manifests (issue #49).
- `lib/migration.py` moves an old install across once. It *renames* the shared TTS trees aside
  rather than emptying them, because other books are in there.

### The vault is the database

There is no database. State lives on disk under `<vault>/<book name>/` — which, under the project
layout above, IS the project folder. Each stage resumes by checking its own marker:

| stage | output | resumability marker |
|---|---|---|
| Phase A extraction | `Chapter <label>/*.md` | `Chapter <label>/.done.json` |
| Phase B clustering | `.clusters.json` | content hash of the note set |
| Phase B consolidation | `Characters/<name>.md` + `characters.json` | `member_notes_hash` in the note |
| Scene chunking | `script/Chapter <label>.json` | `script/Chapter <label>.json.hash` |
| Narration | `narration/…` | `narration/Chapter <label>.manifest.json` |

The chunking `.hash` holds a hash of the **source text span**, not of the script file. Rewriting a
script (e.g. reassigning a speaker) therefore does not trigger a re-chunk — deliberate, and easy to
break by "fixing" it.

`vault.py` resolves the vault at **call** time (`$AUDIOBOOK_VAULT` → `web/config.json` → `~/AudioBookVault`),
never into a module constant, because the UI can repoint it mid-process.

### Unit labels are recomputed, never stored

This is the most load-bearing invariant in the project. `character_modeling.merge_short_chapters()`
derives extraction-unit labels (`Book 1 23.02-24`) from the chapter list at request time, in ~12
call sites. Nothing persists them.

Consequences worth internalising before changing anything about chapters, volumes or splitting:

- Changing how labels are built instantly re-labels a finished book and **strands every artifact
  named after the old labels** — scripts, notes, manifests, rendered audio.
- **Skipped chapters** (`"skip": true` in chapters.json, Import step, `POST /api/chapters/skip`): units are
  grouped over ALL chapters and only then cut (`_without_skipped`), so skipping never relabels a unit that
  touches no skipped chapter; a mixed unit is cut to its kept runs, never bridged. Code that must reach hidden
  units' artifacts (renames, volume deletes) uses `include_skipped=True` -- `series_migration._every_unit`.
- **`unit_start` marks** (chapters.json, 2026-10-10): a crawl append sets one on the first new chapter when the book's
  last unit has a `.done.json` or a script (`crawler.last_unit_has_work`); `merge_short_chapters` closes the group
  before it and never merges a trailing group back across it. No mark = the old grouping byte-for-byte. Re-detection
  carries marks like skips (`carry_skips`). A relabel (`series_migration.apply_label_map`) moves every rewrite layer
  (patches of both scopes, events, `_covered.json`, prompt spans) and each backend's finished flags
  (`narration/.accepted.json`, #70) -- it used to leave them under the old label. Deleting a volume
  (`delete_volume_artifacts`) removes the same label-keyed state (`_forget_labels`): its leftover patches refused
  renumbering the next volume onto those labels.
- **Audio under old labels is REPORTED, never swept** (`lib/stranded_audio.py`, #53; Import step callout -> Review,
  GET /api/audio/leftovers, POST .../remove {items: [{backend, label}]}): rendered folders and narration/ chapter files
  whose label is not a live unit (skipped chapters' units count as live; `_`/`.` folders such as `_pooled` are never
  listed), removed per engine and label only on request, judged again at removal, under the book hold.
- Readers split into two kinds. Some address artifacts by label (`Chapter {label}.json`); some
  **glob** (`Chapter *.json`). A glob reader cannot tell a stranded file from a live one, and has
  historically double-counted tallies and dropped a main character. Any glob-based reader must take
  a `labels=` filter and be passed the live set.

### The frozen cast (2026-10-10)

Every character in characters.json is FROZEN for Phase B (`character_modeling.assign_to_frozen` / `freeze_merge`):
notes go to a frozen character first (its page's "Appears in" links, then an exact name, an alias with one owner, a note
alias with one owner; normalized_name, GENERIC_ALIASES ignored) and only the leftovers reach B1 (checkpoint
`leftovers` = B1's answer keyed by the leftovers' hash; `clusters` keeps GLOBAL note indices, frozen ones marked
`frozen`). A frozen character is never renamed, dropped or merged; aliases/chapters grow, description/arc/accent refresh
from a fresh consolidation, sex/age only become a proposal (`lib/cast_proposals.py`, `<LLM data>/cast_proposals.json`:
identity / duplicate / link, open|applied|dismissed, keyed so a dismissed one is not re-proposed; sex/age are compared and keyed by CASTING CLASS --
`identity_class`: age bucket, coarse "adult", male/female -- never by wording: every append re-worded Ronald's age and
re-proposed it, 2026-10-23) -- applying them is what re-casts a voice. A disagreement flag the user cleared stays False. A new cluster or profile never takes a frozen name (link proposal instead).
`rederive_from_text` on a character = identity from the profile for one run, then cleared. characters.json order: frozen
entries in place, then new ones. Merge keeps the voiced character by default; `adopt_voice` gives an unvoiced kept
character the absorbed one's voice fields, `_adopt_voice_folder` its clips (import_pack job) -- a new voice name
re-renders its lines. `stabilize_canonical_names` is gone (assign-first replaces it).
A merge/fold that copies clips RESERVES the book first (`jobs.start(prepare=)` / `_start_job(prepare=)`: the cast
write, fold and proposal closing run inside the reservation, so a 409 changes nothing); the receiving character carries
`voice_transfer` {from, status pending|failed, error} until the clips are in, and a failed one is retried
(`POST /api/characters/voice-transfer/retry`, Cast inspector).
Merge / fold-page / PATCH are refused (409) while `extract`, `migrate`, `crawl_apply` or `crawl_chapter` runs for the
book (`CAST_REWRITING_JOBS`): Phase B writes the cast it read at its start, which silently undid a merge made meanwhile.

### The Narrator as a character (2026-10-13)

`lib/narrator_analysis.py`, OFF by default per book (`treat_as_character` on the Narrator entry, Narrator card). Off must
stay byte-for-byte the old behaviour: `chunking_context` returns None and `run_chunk(narration=None)` builds the old
prompt. On: per-unit readings (`<LLM data>/narrator.json`, keyed by label AND unit text sha; POV checked against
first-person pronouns outside quotes), code-decided book mode, one consolidation call, then applied to an unvoiced
Narrator (design + Qwen enrichment dropped so Enrich re-casts) or a `narrator` proposal for a voiced one. Chunking puts
the narration in the per-chunk CONTEXT (never the system prompt) and stamps `narrator_directions.json` {label: context
sha}; "Redo narrator directions" rewrites `direction` on NARRATOR lines only (breeze_extend's locked writer). User
decisions: one narrator voice per book (several POVs reach the lines through directions), a first-person narrator gets
its own anchor at the TELLER's age, the directions pass is never automatic (it re-renders every narrator line).

### Phase A's character index (2026-10-26, #14)

`Characters.md` is the running known-characters list every Phase A call gets. In a series, a unit gets only entries seen in
its own volume or one beside it (`Characters.seen.json`: {name: [volumes]}, written by `update_character_index(volume=)`),
the main cast from characters.json (`main_cast_names`) and entries with no record (made before it was kept). Single books
(units without `volume`) get the whole index exactly as before. Reset and volume removal drop the record (removal
renumbers volumes) -- every entry is then sent again.

### Undo and redo (2026-12-29)

`lib/undo.py` (store) + `web/undo_steps.py` (what is a step). A step = the book's files before and after, content-addressed
in `<state>/local/undo/` (LLM_Data, Source_Data without `_uploads`, both Voices trees, `.accepted.json`, the book's own
project-file keys `undo.SETTINGS`; never rendered audio, machine setup, `used_seeds`). Not an inverse per action: 15 wrong
merges had none. TEMPORARY (user decision): cleared at server start and stop, never in the project or an archive; 20 steps,
clips of the last 3 voice steps. Older voice steps ask first (`VoicesGone`), then restore text + seed and mark the clip
(`LLM_Data/.voices_to_regenerate.json`, in the project on purpose); narration refuses while a mark stands.
- EVERY mutating route must be in `STEPS` or `NOT_STEPS` (with the reason): `tests/test_undo_routes.py` fails otherwise.
  The middleware records it; a job is one step, recorded when it ends (`_start_job` -> `undo_steps.for_job`).
  `undo.name_step("Merge A into B")` in an endpoint gives the user's wording.
- A file changed outside a step (by hand, another tool) becomes its own step "Changes made outside these steps" and the undo
  asked for is refused once -- so a GET or a NOT_STEPS route must not write into the covered folders.
- `apply_label_map` reports its map (`undo.relabelled`): an undo renames the rendered audio back; a taken place is left alone.
- An undo is journalled: one cut short is finished at the next server start (tested by cutting at every write).

### Speaker resolution

Script speaker labels are not canonical. `speaker_matching.match_speaker()` resolves them in tiers:
exact → whole-token containment → fuzzy. Only the exact tier is trusted unconditionally; the others
are gated by `build_presence()`, which refuses a match naming someone who never appears in that
chapter. That map is built from Phase A's `chapters_present` **plus** exact speaker matches found in
the script, because Phase A alone is incomplete (measured: 9 of 46 characters on a real book speak
in a chapter it never recorded). Only exact matches feed it, so the gate never validates itself.

THE USER'S CHOICE WINS (2026-12-28): a name merged into a character, or given to one in Speakers, is recorded in its
`claimed_aliases` (`speaker_matching.claim`/`claims`) and beats another character's alias of the same text and the
generic stoplist; without it a merge could unname its lines ("Hank" was also on Ronald's aliases, 19 lines matched
nobody). It counts only while the alias is still in `aliases`; a character's NAME still beats it; the latest claim wins.
The Speakers tab is ONE row per unplaced name (`v2/js/speaker_rows.js`, node-tested): whole-name buttons claim the name,
line-by-line writes the script and sends each line's label, so a re-chunked line is left alone. Unplaced = SKIPPED in
the audio, never a "generic voice"; auto-assigned stand-ins are a separate list (giving one away removes its entry).

`speaker_resolution.py` is a second pass over what the chunker could not place: one LLM call per
unresolved **line**, with the full cast and a window budgeted in characters
(`CONTEXT_CHARS`, ~2400 either side) rather than in lines — a script line ranges from one
word to 407, so a fixed line count bought a wildly varying amount of evidence. There is no
line ceiling on purpose; the budget already bounds the only thing that costs anything. It proposes; `dry_run`
defaults on, and writing is a separate approved step. A wrong speaker is silent — the audio renders
cleanly and is only wrong to the ear — so declining is always preferred to guessing.

### Machine paths (2026-10-07)

No machine path is built in any more. The stack folder is `projects.stack_root()` (`AUDIOBOOK_TTS_ROOT`, then
`tts_root` in web/config.json -- this machine: /mnt/SteamSSD/ai-tts; None = the app manages no stack, tts_mounts'
container calls raise NoStackError, switch_to only prepares folders). Audio paths come from
`audio_backend.mount_root(backend, kind, legacy=)`: env override (Qwen: the module constant, which tests patch) ->
the loaded project's `<project>/<backend>/{voices,audio}` DIRECTLY, not through the ai-tts links -> `legacy` with
no project. So a test that does not pin AUDIOBOOK_PROJECT resolves into the user's loaded project.

The GPUs and model servers come from `lib/cards.py`: `<state>/cards.json` (written by the setup wizard) or, without
one, BUILTIN = this machine's 4070 + R9700 with the old service names. audio_setup.CARDS, llm_setup.CARDS and
tts_mounts' service lists derive from it; every card entry has a `kind` (never parse a service name for it). A
project's stored setups are keyed by service name, so `current()` carries entries over by vendor
(`cards.carry_over`: llm-4070 -> llm-nvidia0 when unambiguous) -- loading Zenith on an install was a KeyError before.
With no links, a project load recreates only the LLM workers whose preset changed (`switch_to(recreate=)`), and
`verify_bound` waits up to 60 s for a server the load just started. Inside the studio container the GPU meter sees
AMD cards only (sysfs; no nvidia-smi there).

### Voices live outside the vault

Audio does not live in the vault. `voice_paths.root()` (the loaded project's `<backend>/voices`; the servers see the
same folder through the stack's link, see "Machine paths") holds
`<book>/<category>/<name>/<slug>.wav`, and that same string **is** the name the clip is
registered under with the TTS and seed-vc servers — both registries are literally whatever is on
disk under their mount. Two consequences:

- A pack is addressed by the character's *name*, so renaming a character strands its finished
  pack. `voice_packs.py` exists for that: `pack.json` describes a pack, `unused_in()` finds
  orphans, `import_pack()` adopts one. Matching is exact (`validation.normalized_name`), never
  fuzzy — `Jack Sanguis` vs `Jax Sanguis` is one edit, and fuzzy matching would hide the very
  pack worth importing.
- **A pack is "registered" iff its `.reference.txt` sidecars exist.** That is what
  `emotion_conversion._already_registered` checks, and the sidecars are written by the TTS server
  as a side effect of `register_voice`. Copying them from elsewhere makes every downstream check
  report a complete pack while the server has no such voice — every line then fails to narrate
  with nothing reporting why. Copy the `.wav` and `.meta.json`; let registration produce the rest.

Resetting a book's vault data does **not** clear its voices, which is deliberate: a re-cook reuses
the packs it can still address by name.

### Narration runs on every TTS server that is up (issue #9)

`narration.tts_pool()` takes every enabled `tts` entry in `endpoints.json`: the 4070's `qwen3-tts`
(:8090) is the **primary** — required, and the only one that registers or designs voices — and the
R9700's `qwen3-tts-amd` (:8094, compose profile `amd`, on demand) is optional. `_generate_units_batched`
gives each server a thread that pulls the next batch; a server that stops answering hands its batch
back. Constraints that make it safe:

- Every pool member must mount the **same** `ai-tts/output` and `ai-tts/voices` (voices read-only on
  the extras): clips are renamed in place by whichever thread got them. An extra serving a different
  voice count is bound to another project and is skipped — it would write into the old project's audio.
- A project switch (`tts_mounts`) must REMOVE the `amd` containers (`COMPOSE_PROFILES=vc,amd` on
  `down`), not just stop them, and brings back the ones that were running.
- `_qwen_tts_vram_mib()` reads nvidia-smi, i.e. the 4070's server only. `_vram_is_measured()` keeps
  it off every other backend; those rely on `BATCH_CHAR_BUDGET` and the OOM split.
- **A TTS server restarts itself after an out-of-memory error** (ai-tts `qwen3-tts/server/app.py`,
  `TTS_RESTART_ON_OOM`): it sends the 507 (worded "...the TTS server is restarting...") and exits 75, and
  the restart policy brings a clean process back in ~4 s (4070 `unless-stopped`, R9700 `on-failure`). Before,
  the 4070's kept ~13 GB after an OOM that no unload freed, so every retry failed. `tts.wait_for_restart`
  waits for the NEW process (a different `/health` `started`, or any answer after it was down);
  `_synthesize_batch_with_backoff` does that, then splits as for any OOM and skips the pointless unload. One
  that never comes back is raised as "Cannot reach", so the pool hands its batch on.
- Qwen voice design and generic pools still use the primary alone (Breeze design uses every Breeze card). Emotion packs (cast and archetypes)
  spread over every seed-vc server that is up (`emotion_conversion.run_emotion_packs`), one
  character per pull; seed-vc has no primary — either card may be the only one.
- **TTS / seed-vc Setup** (`lib/audio_setup.py`, manifest key `audio`): per card on/off, and for TTS
  lines per batch (= max items, budget 200 padded chars per line, so 12 = the old 2,400). Off STOPS
  the container; the 4070's qwen3-tts cannot be off. Apply sets endpoints.json, starts/stops
  containers, and for TTS renders one worst-case batch per card to measure its peak. Project load
  feeds the setup to `switch_to(extra=, stop=)`. The R9700's ROCm servers grab spare VRAM for kernel
  workspaces while busy, so their measured peaks are erratic and the estimate is a floor.

### LLM conventions (`lib/llm.py`)

- **The LLM is a pool of backends** (`endpoints.json`, every enabled entry): ai-tts's `llm-4070`
  (:8092) and `llm-r9700` (:8093) each serve `Gemma 4 12B QAT - Audiobook` on ONE card, so
  `list_presets` reads it as one pooled preset and `chat()` sends each call to the backend with the
  FEWEST calls in flight among those with a free slot (it was "most free slots", which put every call of a
  small stage on the card with more workers and left the other idle). ai-stack's model-router (:8080) is no longer in the list: bigger models are not
  meant for this app. Measured 561 tok/s sustained vs ~330 on one card. These bypass model-router's VRAM guard:
  `make_room()` evicts router residents before loading (after in-flight answers), and
  `jobs._release_gpu_when_idle` calls `release_dedicated()`. `tts_mounts.ALL_SERVICES` must include
  the workers, or a project switch (`down` + `up`) leaves them stopped.
- **Workers and context are the project's LLM Setup** (`lib/llm_setup.py`, the "LLM Setup" popup;
  no per-stage preset dropdowns any more). Per card: on/off and a worker count; ONE context size
  for every worker, because calls are budgeted against the pool's smallest slot. Stored in the
  manifest's `llm` key (replaced whole on save — Reset saves `{}`). Applying renders
  `ai-tts/llm/custom/presets-<card>.ini` from the hand-kept `presets-<card>.ini` (only `parallel`
  and `ctx-size` change), repoints the `active-<card>.ini` symlink the container loads, toggles the
  card's endpoints.json entry, recreates only containers whose file changed, then loads once per
  card and stores the measured MiB. The VRAM estimate's coefficients are a fit for Gemma 12B Q4 +
  MTP + q8 KV; another model makes them wrong, hence the measurement. Project load writes the
  setup BEFORE `switch_to`, which recreates every container anyway.
- Two model roles: `DEFAULT_MODEL` (parallel, many small calls) and `BIG_CONTEXT_MODEL` (Phase B1/B2).
  Both name the pooled `Gemma 4 12B QAT - Audiobook` id (slots summed across the cards) — no Gemma
  256k preset exists anywhere, and B1/B2 prompts measured ~6.7k tokens fit a 60k slot.
  Never split ONE copy of a model that fits a card across both GPUs: measured 2.4x SLOWER than one
  card (CUDA<->ROCm via host RAM, cards take turns). Use one copy per card instead.
- Worker counts come from `llm.parallel_slots(model)` at call time — never freeze a slot count into a
  module constant; raising a preset's `parallel` used to leave the new slots idle.
- Slot sizes come from the server (`status.args` in the router's `/models`), not from a config file.
  `resolve_max_tokens` clamps `CLUSTER_MAX_TOKENS` (124k) to the slot only because of that; with the
  slot unknown it goes raw to a 60k slot, fails as context-exceeded, and B1 falls back silently.
- Every TTS stage begins with `resource_monitor.wait_until_llm_unloaded()`, which actively unloads
  every resident model via `POST /models/unload` (after in-flight answers drain). The pooled LLM puts
  ~4.5 GB (Gemma) to ~10.7 GB (27B) on the 4070 that TTS runs on. Read load state from root
  `/models`, never `/v1/models` — model-router serves the latter from a cached table.
- A stage's `*_MAX_TOKENS` constant is a **ceiling, not a budget**. `chat_with_retry` clamps it to
  what the slot can serve after the prompt. Sizing one to the expected *answer* guarantees failure:
  generation is 89–101% reasoning on this model, so the answer is a tenth of what gets produced.
- `assert_model_available()` fails loudly on an unserved model name. A silently-wrong constant once
  broke Phase B for six days.
- Every stage validates its own output semantically via `lib/validation.py`, not just structurally.

### Jobs and the frontend

`web/jobs.py` runs each long stage in a thread and keeps an append-only event history, replayed over
SSE, so a page reload re-attaches instead of losing the run. Every job's events are ALSO appended to
`<project>/Data/Logs/jobs/<date time> <kind> <id>.jsonl` (`jobs.start(log_dir=)`, from `server._start_job`; last
`JOB_LOGS_KEPT` kept; a failed write never touches the job) -- before 2026-10-13 nothing but errors.jsonl survived a
restart. The rewrite pass passes its progress_callback into `_run_batch`, so per-call token/TRUNCATED lines are in it. One job per book at a time
(`BookBusyError` → 409). An endpoint that changes a book OUTSIDE a job holds it (`server._hold_book` ->
`jobs.hold_book`, #34): the check and the change are one reservation with job admission -- never `if
jobs.active_for_book(name): raise` followed by writes (a job could start in between). Cancellation is cooperative and checked at chunk/unit boundaries.

Progress events (2026-10-10): `current`/`total` count every unit, already-done ones included (the classic chunk-status
line reads them that way); a resuming stage's start event adds `skipped` (the baseline the bar measures from -- Phase A,
chunking, rewrite pass, batch narration); a unit's own steps carry `unit` (+ `done` when sent as a step STARTS) and are
its in-flight fraction; a completion carries `unit_done`. The bar (`jobs.js` `progress()`) = (current - skipped +
in-flight) / (total - skipped); a later event with another `total` drops the baseline (next phase).

`lib/code_version.py` snapshots every source file at import and reports on `/api/status` when the
running process is older than the code on disk — Python loads a module once, so an edit lands
invisibly in a running server, and long jobs are exactly where that hurts.

### Invariants added 2026-10-03 (each fixed a silent-wrong-output bug)

- **Silent lines never reach the TTS** (2026-10-10): `text_chunking.fold_silent_lines` (both resolve paths) drops a
  line with no letter/digit -- Breeze ran away on "***" on every try, every render, and the chapter lost it. A separator
  -> `paragraph_break = "scene"` on the next line (opens its own chunk, never stub-merged, pacing `gap_scene_break_ms`);
  other silence -> paragraph break. Chunk tuples' 4th field is therefore True/False/"scene".
- **One way to build a chapter wav:** `narration._build_chapter_wav` -> `pacing.assemble`, for the single-chapter
  Generate, the pooled render and Re-assemble alike (#58). The result is MOVED into narration/ (`_place_chapter_wav`, #52): it was
  copied and the copy beside the clips kept, every chapter twice; a project load removes such leftovers. `pacing.assemble`/`pacing.timeline` honour `enabled`
  (off = true butt-splice). `pacing.timeline` must stay in lockstep with `assemble` -- export marks depend on it (#74).
- **Manifest `assembled_from`** = ordered clip hashes the chapter wav was built from; rebuild whenever the done list
  differs (#55). The manifest is written right after the reuse/relocation pre-pass, never only after synthesis.
- **Voice fingerprint cache** revalidates on the sidecar/wav stat every call (#29) -- no caller needs to reset it.
- **A chapter_start line always opens a TTS chunk** (`text_chunking`, #59); changing chunking changes unit hashes,
  so measure re-render cost on Zenith before changing it again.
- **Exports are temp-then-rename** (`.m4b` in the `.{stem}.tmp` work dir; per-chapter files in a hidden sibling
  folder, swapped in only if every file succeeded; only `NN - Title.m4a` names are ever removed) (#60, #61).
- **Crawled text:** `crawler.chapter_text` keeps tables/lists/divs; records carry `text_version: 2` + `legacy_hash`
  (old `paragraph_text` digest) so chapters imported before compare on the old text (#64). Address recovery for old
  link imports must use `assemble(legacy=True)`.
- **Rewrite passes:** ONE queue for the whole run (2026-10-10; a per-chapter pool left the workstation idle while the
  laptop finished each chapter's last batch); refusal abort is run-wide. The user's instruction can reach the SCAFFOLD
  (think-off: "remove brackets/quotes" -> bare `RONALD text` echoes, JSON strings missing their opening quote):
  `strip_echoed_prefix(before=)` + `_requote_text_values` undo it (`_salvage_edits` when values lost BOTH quotes,
  2026-10-15). A BatchFailed batch is set aside and retried ONCE after the queue drains, thinking `RETRY_EFFORT` on a
  think-off run; the reason travels (`outcome["error"]` -> BatchFailed -> `incomplete_reasons`). `_covered.json` lists only chapters a run COMPLETED (#71); `validation.rewrite_problems`
  (>4 words dropped with nothing in their place, or reads like a neighbouring line) is checked at generation AND in
  `flatten()` (#46). Substitutions must keep passing -- calibrated on Brightblade's 444 accepted entries.
  RUNAWAY (#80): the model writes a correct array, then rambles to the token cap. `llm._embedded_json` takes the first
  complete OBJECT / NON-EMPTY ARRAY OF OBJECTS (raw_decode), else the old first-to-last span -- prose brackets ("[289]",
  "[]") must never become an answer, or a runaway reads as "nothing to change" (#71). `chat_with_retry(stop_on_truncation
  =True, outcome=)` does not resend a capped, unusable answer; the rewrite batch is split in half instead.
  ADDED BRACKETS (2026-10-13, guard 1): `added_brackets` refuses an edit whose line ends up with MORE "(..)"/"[..]" spans
  (or lone brackets) than it had -- counted, so an edit inside the book's own box ("[STR. 10]" -> "[Strength 10]") passes;
  in the breeze scope a VOCAL_EVENTS tag does not count. Counted in `rejected` (was a silent drop, Breeze only).
  Generation time only. The Vocal events tab's chapter diff (`vocal_events.chapter_diff`) shows every layer as narrated.
  SCRIPT VIEW (Step 2 Script / Step 5 booth, `shared.showScript`): narrated text, only ADDED words marked (green rewrite,
  orange vocal event; `script_marks.js`, node-tested) and a red bar where a clip starts inside a line
  (`narration.clip_cuts` -> `text_chunking.clip_starts`, from the SAME chunk list narration renders:
  `breeze_narration.clip_chunks` is what resolve_units uses -- change chunking there, never in a copy).
  ECHOED NAME AT READ TIME (guard 2): `flatten()` reads an accepted edit through `unechoed` -- a speaker name / batch
  number the model echoed in front ("RONALD Get down!", accepted before the bare-name rule) is left out unless the line
  itself starts that way; any other edit's text is used EXACTLY as stored (whitespace too -- a changed text is a new
  chunk hash, a re-render). Files never rewritten; counted as `echoed` in the rewrite status. Brightblade: 0 of 444 change.
- **Incremental rewrite pass** (2026-10-10): `script/patches/<scope>/{pending,accepted}/_applied.json` = {label: instruction_sha (of THAT chapter's built instruction), source_sha (lines read; Breeze = flattened accepted both)}. Pending entries are written with `_covered.json`, merged into accepted on `accept()`, dropped on `reject()` (which now also drops `_covered.json`) and `discard_all()`. `plan()` skips matching chapters; `rerun_all` / request `all` runs everything. Books without a ledger run in full once. A completed pass with NO edits is
  still reviewable (status `pending.completed` / `pending.retracts`; UI rule in `v2/js/rewrite_review.js`): Accept records it (and retracts those chapters' older accepted edits), so it is never auto-accepted.
- **EPUB:** `extract_epub` walks `book.spine` and matches TOC on the full path (#65/#66).

## Working in this repo

- Parallel work happens in git worktrees under `/mnt/SteamSSD/ai-audiobook-worktrees/` (`claude`, `codex`); the main
  folder serves the live app and stays on `main`. Symlink the main `.venv` into a worktree and never `git add` it.

- **"Commit" means commit AND push**, in one step: one developer, no review gate. Still only when
  asked -- never commit unprompted.

- **Do not hand-correct generated vault data.** The book content is test material; whether it is
  accurate does not matter. If the pipeline could not produce it unaided, that *is* the finding —
  patching the artifact hides the bug that produced it. Delete and re-run, or fix the generator.
- **`web/data/` and `local/` are gitignored and must stay that way.** `web/data/` holds the full
  text of copyrighted novels and the original uploads.
- The app has **no authentication of its own**. `access.cross_origin_blocked()` is a browser-CSRF
  guard and returns False when no `Origin` header is present — a non-browser client simply omits it,
  so this is not an access control. Exposing the UI requires `AUDIOBOOK_PASSWORD` or
  `AUDIOBOOK_LINK_TOKEN` plus `AUDIOBOOK_READ_ONLY=1`; see the docstring at the top of `web/access.py`.
  A GET's `?name=` is one plain book name that must exist (`server._asked_book`, #57); `_book_dir` refuses anything
  else and creates nothing when called with `create=False`.
- `PIPELINE.md` (public) explains how the pipeline is meant to work, step by step. Keep it current when a
  step's behaviour changes; it is short on purpose -- measurements belong in code comments, not there.
- `local/PROJECT_PLAN.md` (gitignored since 2026-10-03; code comments still cite it as `PROJECT_PLAN.md`)
  is the old engineering log -- findings, measurements, why decisions were made, last written 2026-08-23.
  Its figures are historical; check constants in code before trusting a number.

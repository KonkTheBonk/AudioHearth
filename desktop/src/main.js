"use strict";
// AudioHearth desktop shell. Shows the existing web interface in a
// locked-down window and owns the server's lifecycle: attach to one already
// running on 127.0.0.1:8000, or start ./run.sh and stop it on quit.
//
// Two kinds of page ever load in the window, and the bridge differs:
//   - the shell page (pages/shell.html, file://): starting / errors / stopped;
//     may ask for retry, start, wait, restart, locate-the-checkout, quit;
//   - the Studio page (http://127.0.0.1:8000): may ask for a folder and hear
//     about finished downloads.
// Every IPC handler checks which page sent it (senderFrame URL).

const { app, BrowserWindow, Menu, clipboard, dialog, ipcMain, powerSaveBlocker, session, shell } = require("electron");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const backend = require("./backend");
const { Controller, defaultSocketPath } = require("./controller");
const { Wizard } = require("./install/wizard");
const deploy = require("./install/deploy");
const engineCheck = require("./install/engine");
const { AGENT_PORT } = require("./install/compose");
const updates = require("./install/update");
const cdi = require("./install/cdi");

const ORIGIN = `http://${backend.HOST}:${backend.PORT}`;
const SHELL_PAGE = path.join(__dirname, "pages", "shell.html");
const SHELL_URL = pathToFileURL(SHELL_PAGE).href;
const SETUP_PAGE = path.join(__dirname, "pages", "setup.html");
const SETUP_URL = pathToFileURL(SETUP_PAGE).href;
const WORKER_PAGE = path.join(__dirname, "pages", "worker.html");
const WORKER_URL = pathToFileURL(WORKER_PAGE).href;
// Test hooks, never honoured by a packaged build.
// hidden: no window on screen; pick: the folder dialog's answer; external:
// log links instead of opening the user's browser; userData: a scratch
// profile instead of ~/.config/Audiobook Studio.
const TEST = !app.isPackaged ? {
  hidden: process.env.AUDIOBOOK_DESKTOP_HIDDEN === "1",
  pick: process.env.AUDIOBOOK_DESKTOP_TEST_PICK || null,
  external: process.env.AUDIOBOOK_DESKTOP_HIDDEN === "1",
  userData: process.env.AUDIOBOOK_DESKTOP_USERDATA || null,
  // downloads: save here without asking.
  downloads: process.env.AUDIOBOOK_DESKTOP_TEST_DOWNLOADS || null,
  // answers: button indexes for the next message boxes, in order; "2@4000"
  // answers 2 after four seconds, as a user would while things change.
  answers: (process.env.AUDIOBOOK_DESKTOP_TEST_ANSWERS || "").split(",").filter(Boolean),
  // setup: open the setup wizard at start, whatever else is found.
  setup: process.env.AUDIOBOOK_DESKTOP_SETUP === "1",
  // images: another images.json than the checkout's (a test image list).
  images: process.env.AUDIOBOOK_DESKTOP_TEST_IMAGES || null,
  // menuSetup: "Set up this machine…" this many ms after the first Studio
  // page opens -- the native menu cannot be clicked by a test driver.
  menuSetup: Number(process.env.AUDIOBOOK_DESKTOP_TEST_MENU_SETUP_MS) || null,
  // noUpdateCheck: no quiet update check at start (it may ask a question).
  noUpdateCheck: process.env.AUDIOBOOK_DESKTOP_TEST_NO_UPDATE_CHECK === "1",
  // channel: another update channel than Docker Hub's (a localhost/ test image).
  channel: process.env.AUDIOBOOK_DESKTOP_TEST_CHANNEL || null,
} : {};
// The profile keeps the folder of the app's first name. Electron derives it
// from productName, and the rename to AudioHearth would otherwise move it:
// every install would lose install.json and reopen the setup wizard.
app.setPath("userData", TEST.userData || path.join(app.getPath("appData"), "Audiobook Studio"));

// The launcher probes the actual packaged renderer before normal startup. The
// sandbox is strongly recommended, never forced (src/sandbox.js): blocked, the
// launcher passes --no-sandbox + BLOCKED_SWITCH and the user is asked first; a
// sandbox-disable flag the user passed is their choice, and is said in About.
const sandbox = require("./sandbox");
const restart = require("./restart");
const SANDBOX_FLAGS = sandbox.disabledFlags(app.commandLine);
const SANDBOX_OFF = SANDBOX_FLAGS.length > 0;
const SANDBOX_BLOCKED = app.commandLine.hasSwitch(sandbox.BLOCKED_SWITCH);
const SANDBOX_PROBE = app.commandLine.hasSwitch(sandbox.PROBE_SWITCH);
if (SANDBOX_OFF) {
  console.warn(`Running without the Chromium sandbox (${SANDBOX_FLAGS.map(f => `--${f}`).join(", ")}): `
    + (SANDBOX_BLOCKED ? "this system blocks it." : "started with that flag."));
} else {
  app.enableSandbox();
}

let win = null;
let server = null;          // OwnedServer while this app owns the server, else null
let controller = null;      // the container controller, while the server runs as a container
let attached = false;       // the Studio page is (being) shown
let status = { state: "starting", title: "Starting AudioHearth…" };
let quitting = false;
let quitInProgress = null;
let restartInProgress = null;
let quitRequested = false;   // a quit is waiting on a restart: the restart gives way
let connecting = null;
let seenStudio = false;     // the window has shown a Studio server since it was last lost or stopped
let monitorTimer = null;
let monitorGen = 0;
const downloads = new Set();

const userPath = (...p) => path.join(app.getPath("userData"), ...p);
const LOG_FILE = () => userPath("logs", "server.log");
const ownedAlive = () => !!(server && server.isAlive());

function openExternal(url) {
  if (TEST.external) console.log(`[test] openExternal ${url}`);
  else shell.openExternal(url);
}

function readSettings() {
  try { return JSON.parse(fs.readFileSync(userPath("desktop.json"), "utf8")); } catch { return {}; }
}
function writeSettings(patch) {
  const next = { ...readSettings(), ...patch };
  fs.mkdirSync(app.getPath("userData"), { recursive: true });
  fs.writeFileSync(userPath("desktop.json"), JSON.stringify(next, null, 2));
}

// The folder the app starts the server from: a stack (compose.studio.yaml)
// or a checkout (run.sh). Choosing one forgets the other -- a remembered
// checkout used to hide the stack for good. False when the folder is neither.
function chooseServerFolder(folder) {
  const settings = readSettings();
  delete settings.stack;
  delete settings.repo;
  if (backend.findStack([folder])) settings.stack = folder;
  else if (backend.isRepo(folder)) settings.repo = folder;
  else return false;
  fs.mkdirSync(app.getPath("userData"), { recursive: true });
  fs.writeFileSync(userPath("desktop.json"), JSON.stringify(settings, null, 2));
  return true;
}

async function pickServerFolder() {
  const { canceled, filePaths } = await openDialog(win, {
    title: "Where is AudioHearth? -- the folder with compose.studio.yaml, or a checkout with run.sh",
    properties: ["openDirectory"], buttonLabel: "Use this folder",
  });
  if (canceled || !filePaths.length) return null;
  return chooseServerFolder(filePaths[0]) ? filePaths[0] : false;
}

// The install the setup wizard made (src/install/wizard.js): written only when
// setup finished, every check passed included -- never just because a folder exists.
const INSTALL_FILE = () => userPath("install.json");
function readInstall() {
  try {
    const install = JSON.parse(fs.readFileSync(INSTALL_FILE(), "utf8"));
    if (!install || install.version !== 1) return null;
    if (install.role === "worker") return fs.existsSync(install.compose) ? install : null;
    return backend.findStack([install.studioCompose]) ? install : null;
  } catch { return null; }
}

// The release's image list: packed beside the app in an AppImage
// (build.extraResources), the checkout's own in development.
function imagesFile() {
  if (TEST.images) return TEST.images;
  const bundled = app.isPackaged ? path.join(process.resourcesPath, "images.json")
    : path.resolve(__dirname, "..", "..", "servers", "images.json");
  // A newer release fetched by "Check for updates" (release.json), when this
  // app is new enough to install it: a release that changed only containers.
  try {
    const fetched = JSON.parse(fs.readFileSync(RELEASE_FILE(), "utf8"));
    const own = JSON.parse(fs.readFileSync(bundled, "utf8"));
    if (!updates.olderThan(app.getVersion(), fetched.app_version)
        && updates.olderThan(own.release || own.app_version, fetched.release || fetched.app_version)) return RELEASE_FILE();
  } catch { /* none fetched, or unreadable: the bundled list */ }
  return bundled;
}

// What the app starts when nothing answers, in this order:
//   $AUDIOBOOK_STUDIO_STACK  a folder with compose.studio.yaml -> the container stack
//   $AUDIOBOOK_STUDIO_REPO   a checkout                       -> its ./run.sh
//   the install the setup wizard made (install.json)
//   the stack the user pointed the app at once
//   the checkout this app sits in (development only)
//   the checkout the user pointed the app at once
// With none of these, the setup wizard.
function serverSpec() {
  const settings = readSettings();
  const install = readInstall();
  if (install && install.role === "worker") return { kind: "worker", install };
  if (install && !process.env.AUDIOBOOK_STUDIO_STACK && !process.env.AUDIOBOOK_STUDIO_REPO) {
    return { kind: "stack", file: path.resolve(install.studioCompose), models: install.compose, project: install.project,
      studioProject: install.studioProject, engine: install.engine };
  }
  const options = [
    ["stack", process.env.AUDIOBOOK_STUDIO_STACK], ["repo", process.env.AUDIOBOOK_STUDIO_REPO],
    ["stack", settings.stack], ["repo", app.isPackaged ? null : path.resolve(__dirname, "..", "..")], ["repo", settings.repo],
  ];
  for (const [kind, where] of options) {
    if (!where) continue;
    if (kind === "stack") { const file = backend.findStack([where]); if (file) return { kind, file }; }
    else if (backend.isRepo(where)) return { kind, repo: path.resolve(where) };
  }
  return null;
}

// The server this app recorded as its own (server.json), in the mode it was
// started in -- not today's spec, which may point elsewhere.
function serverFromRecord() {
  let saved = null;
  try { saved = JSON.parse(fs.readFileSync(userPath("server.json"), "utf8")); } catch { return null; }
  const spec = serverSpec();
  if (saved.mode === "compose" && spec && spec.kind === "stack" && spec.file === saved.compose) return newServer(spec);
  if (saved.mode === "compose" && saved.compose && backend.findStack([saved.compose])) return newServer({ kind: "stack", file: saved.compose });
  if (saved.mode !== "compose" && saved.repo && backend.isRepo(saved.repo)) return newServer({ kind: "repo", repo: saved.repo });
  if (saved.mode !== "compose") return newServer({ kind: "repo", repo: null });   // a run.sh server, adopted by pid
  return null;
}

// The model servers' compose file the controller answers for: beside
// compose.studio.yaml unless desktop.json (models_compose) or
// $AUDIOBOOK_STUDIO_MODELS_COMPOSE names another.
function modelsCompose(studioFile) {
  return process.env.AUDIOBOOK_STUDIO_MODELS_COMPOSE || readSettings().models_compose
    || path.join(path.dirname(studioFile), "docker-compose.yaml");
}

// Running whenever the server is a container -- before one is started or
// adopted, and until the app exits: quitting asks the server to stop the model
// servers, which it does through this.
async function ensureController(spec) {
  if (!spec || spec.kind !== "stack") return;
  const composeFile = spec.models || modelsCompose(spec.file);
  if (controller && controller.composeFile === composeFile) return;
  if (controller) await controller.stop();
  controller = new Controller({ socketPath: defaultSocketPath(), composeFile,
    project: spec.project || path.basename(path.dirname(composeFile)), engine: spec.engine || readSettings().engine || "podman" });
  await controller.start();
}

function newServer(spec) {
  const common = { logFile: LOG_FILE(), stateFile: userPath("server.json") };
  // An install names its web-app container after its project ("audiohearth", or
  // "audiobook-studio" before the rename); a bare stack keeps the default.
  return spec.kind === "stack" ? new backend.ComposeServer({ composeFile: spec.file, engine: spec.engine, project: spec.studioProject,
    container: spec.studioProject || undefined, ...common })
    : new backend.OwnedServer({ repo: spec.repo, ...common });
}

// -- worker mode -------------------------------------------------------------
// A worker lends its cards to another AudioHearth (local/Worker_Plan.md):
// no web app here, only its model servers and the agent on the LAN. The app
// starts them, shows what they are doing, and stops them when it quits.

let workerInstall = null;
let workerTimer = null;
let workerStatus = null;

function workerToken(install) {
  try { return fs.readFileSync(path.join(install.installDir, "state", "worker.token"), "utf8").trim(); } catch { return null; }
}

async function workerFetchStatus() {
  const install = workerInstall;
  if (!install) return null;
  try {
    const r = await fetch(`http://127.0.0.1:${install.agentPort}/status`, {
      headers: { Authorization: `Bearer ${workerToken(install)}` }, signal: AbortSignal.timeout(4000) });
    workerStatus = r.ok ? await r.json() : null;
  } catch { workerStatus = null; }
  if (win && win.webContents.getURL() === WORKER_URL) win.webContents.send("worker:status", workerStatus);
  return workerStatus;
}

// The addresses another computer can use: every non-internal IPv4 one.
function lanAddresses() {
  return Object.values(require("node:os").networkInterfaces()).flat()
    .filter(a => a && a.family === "IPv4" && !a.internal).map(a => a.address);
}

async function startWorker(install, { forUpdate = false } = {}) {
  workerInstall = install;
  workerStatus = null; // Readiness must come from this start, never the previous agent.
  showShell({ state: "starting", title: "Starting the worker…", detail: "Starting this computer's model servers and the worker agent." });
  try {
    // The agent changes this worker's containers for the main machine's setup
    // (worker_agent /setup/*) through the same controller a studio's server uses.
    await ensureController({ kind: "stack", models: install.compose, project: install.project, engine: install.engine });
    await deploy.ensureNetwork(install.engine, "audiobook");
    // Every server but those the main machine switched off (the agent keeps
    // that list, worker_agent._remember_off): starting all of them brought back
    // the Qwen and seed-vc servers a Breeze project had stopped.
    let off = [];
    try { off = JSON.parse(fs.readFileSync(path.join(install.installDir, "state", "services.json"), "utf8")).off || []; } catch { /* none yet */ }
    const names = Object.keys(updates.serviceBlocks(fs.readFileSync(install.compose, "utf8"))).filter(n => !off.includes(n));
    const up = ["up", "-d", ...(off.length ? names : [])];
    const [cmd, args] = install.engine === "docker"
      ? ["docker", ["compose", "-p", install.project, "-f", install.compose, ...up]]
      : ["podman-compose", ["-p", install.project, "-f", install.compose, ...up]];
    const r = await backend.run(cmd, args, { cwd: install.installDir, timeoutMs: 600000 });
    if (r.code !== 0) throw new Error(cdi.explain(r.out.trim().split("\n").slice(-20).join("\n")));
    const until = Date.now() + 120000;
    while (Date.now() < until && !(await workerFetchStatus())) await backend.sleep(2000);
    if (!workerStatus) throw new Error(`The worker agent did not answer on port ${install.agentPort}.`);
  } catch (err) {
    if (forUpdate) throw err;
    return failed("The worker could not start", err.message, { canRetry: true });
  }
  if (forUpdate) return;
  openWorker();
}

function openWorker() {
  status = { state: "worker" };
  attached = false;
  buildMenu();
  win.loadFile(WORKER_PAGE);
  win.webContents.once("did-finish-load", () => afterOpen().catch(report));
  clearInterval(workerTimer);
  workerTimer = setInterval(() => workerFetchStatus().catch(() => {}), 2000);
}

async function stopWorker() {
  clearInterval(workerTimer);
  workerTimer = null;
  const install = workerInstall;
  if (!install) return;
  showShell({ state: "stopping", title: "Stopping the worker…" });
  const [cmd, args] = install.engine === "docker"
    ? ["docker", ["compose", "-p", install.project, "-f", install.compose, "down"]]
    : ["podman-compose", ["-p", install.project, "-f", install.compose, "down"]];
  await backend.run(cmd, args, { cwd: install.installDir, timeoutMs: 300000 });
  workerInstall = null;
}

// -- setup wizard ----------------------------------------------------------

let wizard = null;
function getWizard() {
  if (!wizard) {
    wizard = new Wizard({ images: JSON.parse(fs.readFileSync(imagesFile(), "utf8")), progressFile: userPath("setup.json"),
      installFile: INSTALL_FILE(), appVersion: app.getVersion(),
      emit: (channel, payload) => { if (win && win.webContents.getURL() === SETUP_URL) win.webContents.send(channel, payload); } });
  }
  return wizard;
}

// From the menu: setup recreates every container, so the server and its
// model servers stop first, on a restart's terms (a running job is asked
// about, never cut off silently). A finished setup reopens at Install with
// the earlier choices: installing again updates the images and keeps the
// downloaded models. Until Install is clicked, leaving changes nothing.
async function setupFromMenu() {
  if (pendingUpdate()) return runUpdate(); // Finish the frozen update before changing setup choices.
  if (!(await stopForChange("setup"))) return;
  const w = getWizard();
  w.reopen();
  showSetup();
}

// Stop what this app runs here before setup or a role change recreates the
// containers: a running job or the other computer's requests are asked about,
// never cut off silently. False: cancelled, or it could not stop (said so).
async function stopForChange(purpose) {
  const what = purpose === "switch" ? "Changing the role" : "Setup";
  if (workerInstall) {
    const busy = ((await workerFetchStatus()) || {}).in_flight || 0;
    if (busy) {
      const r = await ask({ type: "question", title: "The other computer is using this one",
        message: `${busy} request${busy === 1 ? " is" : "s are"} running here for the other computer.`,
        detail: "Stopping now makes it redo that work on its own cards. Stop lending anyway?",
        buttons: ["Stop lending", "Cancel"], defaultId: 1, cancelId: 1 });
      if (r !== 0) return false;
    }
    await stopWorker();
    return true;
  }
  const s = server;
  if (!s && attached) {
    await ask({ type: "info", title: purpose === "switch" ? "Change this computer's role" : "Set up this machine",
      message: "This window did not start the server it shows.",
      detail: `Stop that server first, then ${purpose === "switch" ? "change the role" : "run setup"}.`, buttons: ["OK"], defaultId: 0 });
    return false;
  }
  if (s) {
    stopMonitor();
    const choice = await clearToStop(s, purpose);
    if (choice === "cancel") { backToStudio(); return false; }
    if (choice === "stop" && server === s) {
      if (s instanceof backend.ComposeServer) await stopModelServers(s);
      showShell({ state: "stopping", title: "Stopping the server…" });
      s.onExit = null;
      server = null;
      seenStudio = false;
      try { await s.stop(); }
      catch (err) { failed("The server could not be stopped", `${err.message}\n\n${what} needs it stopped.`, { canOpenLog: true }); return false; }
    }
  }
  return true;
}

// -- the role for this launch ------------------------------------------------
// Every launch asks what this computer is for this time: it can make
// audiobooks one day and lend its cards to the other computer the next, with
// the roles reversed (the user's design). Each computer keeps its own books.
// Not asked while a Studio server already answers (it is in use: the app
// attaches to it), while an update is unfinished (its record is for the
// current role), or when a development stack or checkout is named.
let roleAsked = false;
let continuingUpdate = false;              // this launch goes on with an update (continuesUpdate)

async function askRole() {
  roleAsked = true;
  continuingUpdate = continuesUpdate();
  if (continuingUpdate) return "keep";     // the role it had a moment ago
  const install = readInstall();
  if (!install || process.env.AUDIOBOOK_STUDIO_STACK || process.env.AUDIOBOOK_STUDIO_REPO || pendingUpdate()) return "keep";
  const found = await backend.probe(backend.PORT, 2500);
  if (found.state === "studio" || found.state === "locked") return "keep";
  const current = install.role === "worker" ? "worker" : "studio";
  for (;;) {
    // The question is a window of its own: on two screens it opened on the
    // other one while this window only said "Starting" (2026-12-24, KDE).
    showShell({ state: "starting", title: "How will this computer be used?",
      detail: "Waiting for your answer in the small window that just opened. It may be on another screen or behind this one." });
    const choice = await ask({ type: "question", title: "AudioHearth", message: "How will this computer be used this time?",
      detail: "Make audiobooks here: AudioHearth runs on this computer, with the books kept here. It can use another computer's cards too.\n\n"
        + "Lend this computer's graphics cards: another computer running AudioHearth uses this one's cards. This one shows only what it is working on.\n\n"
        + `Last time: ${current === "worker" ? "lending its cards" : "making audiobooks"}.`,
      buttons: ["Make audiobooks here", "Lend this computer's graphics cards", "Quit"], defaultId: current === "worker" ? 1 : 0, cancelId: 2 });
    if (choice === 2) return "quit";
    const role = choice === 1 ? "worker" : "studio";
    if (role === current) return "keep";
    const result = await switchRole(role);
    if (result !== "again") return result;
  }
}

// "switched" | "failed" (said so) | "again" (back to the question) | "quit".
async function switchRole(role) {
  const w = getWizard();
  let booksDir = null;
  if (role === "worker") {
    // The other computer reaches the agent on its port. A closed one is the
    // user's to open: say so, with the commands, and let them decide.
    const fw = await engineCheck.firewallChecks(AGENT_PORT);
    const notes = [...fw.problems, ...fw.warnings];
    if (notes.length) {
      const r = await ask({ type: "warning", title: "Lend this computer's graphics cards", message: notes[0].title,
        detail: `${notes.map(n => [n.detail, ...(n.commands || [])].join("\n")).join("\n\n")}\n\n`
          + "Run those commands yourself to let the other computer in; this app does not change the firewall.",
        buttons: ["Lend anyway", "Choose again", "Quit"], defaultId: 0, cancelId: 1 });
      if (r === 1) return "again";
      if (r === 2) return "quit";
    }
  } else if (!w.state.booksDir) {
    // Set up as a worker before both roles existed: no Books folder yet.
    const picked = TEST.pick ? { canceled: false, filePaths: [TEST.pick] } : await openDialog(win, {
      title: "Where does this computer keep its books?", buttonLabel: "Use this folder",
      defaultPath: path.join(require("node:os").homedir(), "Audiobooks"), properties: ["openDirectory", "createDirectory"] });
    if (picked.canceled || !picked.filePaths.length) return "again";
    booksDir = picked.filePaths[0];
  }
  showShell({ state: "starting", title: role === "worker" ? "Switching to lending this computer's cards…" : "Switching to making audiobooks here…",
    detail: "Recreating the model servers with this role's folders. Books, voices, setups and models are kept." });
  try {
    await w.switchRole(role, { booksDir });
  } catch (e) {
    if (e.needsBooks) {
      await ask({ type: "warning", title: "Make audiobooks here", message: e.message, buttons: ["Choose again"], defaultId: 0 });
      return "again";
    }
    roleAsked = false; // Retry asks again
    failed("The role could not be changed", e.message, { canRetry: true });
    return "failed";
  }
  return "switched";
}

// From the menu: stop this role, then ask again.
async function switchFromMenu() {
  if (!readInstall()) return;
  if (pendingUpdate()) return runUpdate();
  if (!(await stopForChange("switch"))) return;
  roleAsked = false;
  return connect();
}

// -- updates (install/update.js) ---------------------------------------------
// "Check for updates" (sidebar, menu, worker screen, and quietly once a launch):
// the channel tag says what the latest release is. A newer desktop app is
// downloaded and swapped in first, then the app restarts and updates the
// containers (offerUpdate); a release that changed only containers is
// installed straight away. Either way only what changed is pulled, recreated
// and checked.
const RELEASE_FILE = () => userPath("release.json");
let updateChecking = null;
let updateRunning = null;
function pendingUpdate() {
  try { return JSON.parse(fs.readFileSync(userPath("setup.json"), "utf8")).updatePending || null; }
  catch { return null; }
}

const releaseName = images => (images && (images.release || images.app_version)) || "?";

function checkForUpdates(opts = {}) {
  if (!updateChecking) updateChecking = doCheck(opts).finally(() => { updateChecking = null; });
  return updateChecking;
}

async function doCheck({ quiet = false } = {}) {
  const install = readInstall();
  if (!install) {
    if (!quiet) await ask({ type: "info", title: "Check for updates", message: "This computer has no install to update yet.",
      detail: "Run setup first (File → Set up this machine…).", buttons: ["OK"], defaultId: 0 });
    return { state: "no-install" };
  }
  if (pendingUpdate()) {
    const choice = await ask({ type: "question", title: "Finish the update", message: "This computer has an incomplete update.",
      detail: "Retry finishes the saved release and repeats its required startup and checks. Books, voices, setups and models are kept.",
      buttons: ["Retry update", "Later"], defaultId: 0, cancelId: 1 });
    if (choice === 0) await runUpdate();
    return { state: "incomplete" };
  }
  let fetched;
  try {
    fetched = await updates.fetchRelease(install.engine, app.getPath("userData"), TEST.channel || updates.CHANNEL);
  } catch (e) {
    if (!quiet) await ask({ type: "warning", title: "Check for updates", message: "Could not check for updates.",
      detail: e.message,
      buttons: ["OK"], defaultId: 0 });
    return { state: "error", error: e.message };
  }
  const { release, file } = fetched;
  const current = install.release || install.app_version;
  const needApp = updates.olderThan(app.getVersion(), release.app_version);
  if (!needApp && !updates.olderThan(current, releaseName(release))) {
    try { fs.unlinkSync(file); } catch { /* gone */ }
    if (!quiet) await ask({ type: "info", title: "Check for updates", message: `AudioHearth is up to date (${current}).`, buttons: ["OK"], defaultId: 0 });
    return { state: "current", release: current };
  }
  fs.renameSync(file, RELEASE_FILE());
  wizard = null;                         // the next one reads the new release (imagesFile)
  const size = release.appimage && release.appimage.size ? ` (${Math.round(release.appimage.size / 1e6)} MB)` : "";
  const choice = await ask({ type: "question", title: "Update available",
    message: `AudioHearth ${releaseName(release)} is available; this computer runs ${current}.`,
    detail: (needApp ? `It needs a new version of this app${size}: it is downloaded and swapped in, the app restarts, and then the server images that changed are updated.`
      : "The server images that changed are downloaded and their containers restarted; nothing else.")
      + "\n\nBooks, voices, setups and models are kept; a model is downloaded only if the release changed it.",
    buttons: ["Update now", "Later"], defaultId: 0, cancelId: 1 });
  if (choice !== 0) return { state: "available", release: releaseName(release) };
  if (needApp) await updateApp(release, install);
  else await runUpdate();
  return { state: "updating", release: releaseName(release) };
}

// The new AppImage over this one (renamed into place: this process keeps
// running from the old file), then a restart into it.
async function updateApp(release, install) {
  const target = process.env.APPIMAGE;
  if (!app.isPackaged || !target) {
    await ask({ type: "info", title: "Update available", message: "This copy of the app cannot replace itself.",
      detail: `It is not running as the AppImage. Download AudioHearth ${release.app_version} and run it instead.`, buttons: ["OK"], defaultId: 0 });
    return;
  }
  const previous = status;
  try {
    win.setProgressBar(2);               // indeterminate while it downloads
    const next = await updates.downloadAppImage(install.engine, release.appimage, target);
    fs.renameSync(next, target);
  } catch (e) {
    await ask({ type: "warning", title: "Update", message: "The new app could not be downloaded.", detail: e.message, buttons: ["OK"], defaultId: 0 });
    return;
  } finally {
    win.setProgressBar(-1);
  }
  const choice = await ask({ type: "info", title: "Update", message: `AudioHearth ${release.app_version} is downloaded.`,
    detail: "Restart now to finish: the app closes, opens again by itself after a few seconds, and updates the server images that changed. If it does not open, open AudioHearth yourself.",
    buttons: ["Restart now", "Later"], defaultId: 0, cancelId: 1 });
  if (choice !== 0) return;
  restartInto = { target, app: release.app_version };       // done in will-quit; a cancelled quit drops it
  if (previous && win) win.close();      // the usual quit: a running job is asked about first
}

// "Restart now" was the user's yes to the whole update: the new app goes on
// with the servers without asking again. One use, for that version, soon after.
let restartInto = null;
const CONTINUE_FILE = () => userPath("continue-update.json");
function continuesUpdate() {
  try {
    const { app: version, at } = JSON.parse(fs.readFileSync(CONTINUE_FILE(), "utf8"));
    fs.unlinkSync(CONTINUE_FILE());
    return version === app.getVersion() && Math.abs(Date.now() - at) < 15 * 60000;
  } catch { return false; }
}

// Containers to the release this app installs (imagesFile): the web app is
// stopped (a running job is asked about first), what changed is pulled and
// recreated, then the app starts its server again.
function runUpdate() {
  if (!updateRunning) updateRunning = doRunUpdate().finally(() => { updateRunning = null; });
  return updateRunning;
}

// Use the same ownership/identity checks as ordinary startup, but propagate
// failures to the update transaction instead of rendering an error and returning.
async function startUpdatedStudio(install) {
  const spec = { kind: "stack", file: install.studioCompose, models: install.compose,
    project: install.project, studioProject: install.studioProject, engine: install.engine };
  const s = newServer(spec);
  server = s;
  await ensureController(spec);
  await s.start();
  await s.waitReady();
  const identity = await updates.waitEndpoint(async () => {
    const r = await backend.probe(backend.PORT, 2500);
    if (r.state !== "studio") throw new Error("Studio stopped answering during the update check.");
    return r.identity;
  }, id => id && id.busy !== "start the model servers", "Studio did not finish starting its model servers.",
  { timeoutMs: 300000, sleep: backend.sleep });
  // Only a start that FAILED fails the update. A warning (the servers run, but
  // not quite as the project's setup asks -- e.g. a worker computer that is off)
  // is the normal start screen's to show after the update: failing on it made
  // an update that could never finish while that worker stayed off (2026-10-13).
  if (identity.stack_error) throw new Error(identity.stack_error);
  s.onExit = code => { if (server === s) serverLost(`The server stopped (exit code ${code}).`); };
}

async function doRunUpdate() {
  const install = readInstall();
  if (!install) return;
  const s = server;
  if (install.role !== "worker" && !s && attached) {
    await ask({ type: "info", title: "Update", message: "This window did not start the server it shows.",
      detail: "Stop that server first, then update.", buttons: ["OK"], defaultId: 0 });
    return;
  }
  if (s) {
    stopMonitor();
    const choice = await clearToStop(s, "update");
    if (choice === "cancel") { backToStudio(); return; }
    if (choice === "stop" && server === s) {
      showShell({ state: "stopping", title: "Stopping the server for the update…" });
      s.onExit = null;
      server = null;
      seenStudio = false;
      try { await s.stop(); }
      catch (err) { return failed("The server could not be stopped", `${err.message}\n\nThe update needs it stopped.`, { canOpenLog: true }); }
    }
  }
  if (workerInstall) { clearInterval(workerTimer); workerTimer = null; }
  wizard = null;
  const w = getWizard();
  const title = `Updating to AudioHearth ${releaseName(w.images)}…`;
  showShell({ state: "starting", title, detail: "Working out what changed." });
  let result;
  try {
    if (install.role === "worker") await ensureController({ kind: "stack", models: install.compose, project: install.project, engine: install.engine });
    result = await w.update({ onProgress: p => showShell({ state: "starting", title, detail: updateLine(p) }),
      startStudio: rendered => startUpdatedStudio({ ...install, studioProject: (rendered && rendered.studioProject) || install.studioProject }), startWorker: () => startWorker(install, { forUpdate: true }) });
    w.stamp();
  } catch (e) {
    if (e.storage) {
      // Refused before anything changed (Wizard.update's space check).
      return failed("Not enough disk space for the update", `${e.message}\n\nNothing was changed. Free space on that disk, then use Check for updates again.`,
        { canOpenLog: false });
    }
    return failed("The update did not finish", `${e.message}\n\nThe update is incomplete. Books, voices, setups and models are kept. Retry resumes the saved update and repeats the required checks; Check for updates also offers that retry.`,
      { canOpenLog: false, retryUpdate: true });
  }
  // release.json stays: it is the release this computer runs now, and setup run
  // again must install it, not the older list bundled in this app (imagesFile
  // drops it once an app with a newer bundled release runs).
  const install2 = readInstall();
  if (install2 && install2.role === "worker") openWorker();
  else await connect();
  const what = [result.studio ? "the web app" : null, ...result.services].filter(Boolean);
  await ask({ type: "info", title: "Update", message: `This computer runs AudioHearth ${releaseName(w.images)} now.`,
    detail: what.length ? `Updated: ${what.join(", ")}.` : "Nothing needed changing.", buttons: ["OK"], defaultId: 0 });
}

function updateLine(p) {
  if (p.phase === "pull") {
    const got = p.written || p.bytes || 0;
    return `${p.message || `Downloading image ${p.index + 1} of ${p.count}`}${got && p.expected ? ` -- ${(got / 1e9).toFixed(1)} of ${(p.expected / 1e9).toFixed(1)} GB` : ""}`;
  }
  if (p.phase === "models") {
    if (p.file && p.state === "verifying") return `Checking ${p.file}, already downloaded (large files take a few minutes)`;
    return p.file ? `Model files: ${p.file}` : (p.message || "Checking the models");
  }
  if (p.phase === "check") return `Checking ${p.service}${p.state === "ok" ? " -- ok" : "…"}`;
  if (p.phase === "health") return `Waiting for ${p.service || "the servers"} to answer`;
  return p.message || "";
}

// An install made by an older release (this app was just updated, or a newer
// AppImage was started): offer the update once per launch. Otherwise, once a
// launch, ask the channel quietly -- a dialog only when there is something.
// The menu is not enough -- KDE's global menu takes it out of the window.
let updateOffered = false;
let quietChecked = false;
async function afterOpen() {
  await offerUpdate();
  if (updateOffered || quietChecked || TEST.noUpdateCheck || !readInstall()) return;
  quietChecked = true;
  await checkForUpdates({ quiet: true });
}
async function offerUpdate() {
  if (updateOffered || process.env.AUDIOBOOK_STUDIO_STACK || process.env.AUDIOBOOK_STUDIO_REPO) return;
  const install = readInstall();
  const pending = pendingUpdate();
  if (!install || (!pending && !updates.olderThan(install.app_version, app.getVersion()))) return;
  updateOffered = true;
  if (continuingUpdate) return runUpdate();
  const choice = await ask({ type: "question", title: "Update this computer",
    message: pending ? `The update to AudioHearth ${releaseName(pending.images)} did not finish.`
      : `This computer was set up by AudioHearth ${install.app_version}; this is ${app.getVersion()}.`,
    detail: "Updating downloads the server images that changed and restarts those servers. Books, voices, setups and models are kept."
      + "\n\nLater: Check for updates (in the sidebar's Setup section, the File menu, or the right-click menu) does it.",
    buttons: ["Update now", "Later"], defaultId: 0, cancelId: 1 });
  if (choice === 0) await runUpdate();
}

function showSetup() {
  attached = false;
  stopMonitor();
  status = { state: "setup" };
  buildMenu();
  if (win) win.loadFile(SETUP_PAGE);
}

// -- shell page status -----------------------------------------------------

function showShell(next) {
  status = next;
  attached = false;
  stopMonitor();
  if (!win) return;
  if (win.webContents.getURL() === SHELL_URL) win.webContents.send("shell:status", status);
  else win.loadFile(SHELL_PAGE);
  if (next.state === "stalled") startMonitor();     // keeps looking for it to come back
}

// Every error screen of an installed machine can check for updates: the File
// menu is not enough -- KDE's global menu takes it out of the window -- and
// the right-click menu exists only on the Studio and worker pages. A machine
// whose server cannot start (an install still on images a newer release
// replaced) had no way to its update (2026-10-23, the laptop).
function canCheckUpdates() {
  return !!readInstall() && !process.env.AUDIOBOOK_STUDIO_STACK && !process.env.AUDIOBOOK_STUDIO_REPO;
}

function failed(title, detail, extra = {}) {
  showShell({ state: "error", title, detail, canRetry: true, canQuit: true, canUpdate: canCheckUpdates(), ...extra });
}

function stalled(detail) {
  showShell({ state: "stalled", title: "The server is not responding", detail,
    canWait: true, canRestart: ownedAlive(), canQuit: true, canOpenLog: !!server });
}

// -- server lifecycle ------------------------------------------------------

// One at a time: a load failure, a click and the monitor can all ask at once.
function connect() {
  if (!connecting) connecting = doConnect().finally(() => { connecting = null; });
  return connecting;
}

async function doConnect() {
  if (!roleAsked) {
    const role = await askRole();
    if (role === "quit") { app.quit(); return; }
    if (role === "failed") return;
  }
  const first = serverSpec();
  if (first && first.kind === "worker") return startWorker(first.install);
  showShell({ state: "starting", title: "Starting AudioHearth…", detail: "Looking for the server." });
  const found = await backend.probe(backend.PORT, 2500);
  if (found.state === "studio") return studioReady(found.identity);
  if (found.state === "locked") {
    return failed("A protected AudioHearth server is running",
      `The server on ${ORIGIN} was started with AUDIOBOOK_PASSWORD or AUDIOBOOK_LINK_TOKEN, and this window cannot sign in to it. `
      + "Stop it, or start it without those settings, then retry.");
  }
  // A Studio server that stopped answering -- ours, or one we were showing --
  // is busy, not gone and not "another program".
  if (ownedAlive() || (seenStudio && found.state === "foreign" && found.detail === "not answering")) {
    return stalled("It is still running but has not answered for a while. It may be busy; this page returns to it when it answers.");
  }
  if (found.state === "foreign") {
    return failed(`Port ${backend.PORT} is in use by another program`,
      `Something other than AudioHearth answers on ${ORIGIN} (${found.detail}). `
      + "The app needs that port: close the other program, then retry.");
  }
  const spec = serverSpec();
  if (!spec) return showSetup();
  return startServer(spec);
}

async function startServer(spec) {
  showShell({ state: "starting", title: "Starting AudioHearth…",
    detail: spec.kind === "stack" ? `Starting the server container (${spec.file}).` : `Starting the server from ${spec.repo}.` });
  const s = newServer(spec);
  server = s;
  try {
    await ensureController(spec);
    await s.start();
    s.onExit = code => { if (server === s) serverLost(`The server stopped (exit code ${code}).`); };
    const identity = await s.waitReady();
    if (server !== s) return;
    await studioReady(identity);
  } catch (err) {
    s.onExit = null;
    if (server === s) server = null;
    try { await s.stop(2000); } catch (e) { console.error(e); }
    failed("The server could not start", err.message, { canOpenLog: true });
    // An install set up by an older app may be why: offer its update here too,
    // not only once the Studio opens (afterOpen), which it never will.
    offerUpdate().catch(report);
  }
}

// A server that has just answered. The container's server first brings up
// the model servers (busy = "start the model servers"); the interface waits
// for that, and says so if it failed.
async function studioReady(identity) {
  let id = identity;
  const until = Date.now() + 5 * 60000;
  while (id && id.busy === "start the model servers" && Date.now() < until) {
    if (status.state !== "starting" || status.title !== "Starting the model servers…") {
      showShell({ state: "starting", title: "Starting the model servers…",
        detail: "Loading the project's LLM and TTS setup and starting its servers. This takes a few seconds." });
    }
    await backend.sleep(1000);
    const r = await backend.probe(backend.PORT, 2500);
    // Not connect() from here: this runs inside connect(), which would then
    // wait on itself for ever. A fresh one starts once this one has settled.
    if (r.state !== "studio") { setImmediate(() => connect().catch(report)); return; }
    id = r.identity;
  }
  if (id && (id.stack_error || id.stack_warning)) {
    lastIdentity = id;
    // Retry would only read the same report: restarting the server is what tries again.
    return failed(id.stack_error ? "The model servers did not start" : "The model servers started with problems",
      id.stack_error || id.stack_warning,
      { canRetry: false, canRestart: ownedAlive(), canContinue: true, canOpenLog: !!server });
  }
  return openStudio(id);
}
let lastIdentity = null;

function openStudio(identity) {
  if (!server && identity) {
    // One this app started earlier and left running for a job: it is ours to stop.
    const candidate = serverFromRecord();
    if (candidate && candidate.adopt(identity)) server = candidate;
  }
  attached = true;
  seenStudio = true;
  status = { state: "studio" };
  win.loadURL(`${ORIGIN}/`);
  if (TEST.menuSetup) { const ms = TEST.menuSetup; TEST.menuSetup = null; setTimeout(() => setupFromMenu().catch(report), ms); }
  startMonitor();
  buildMenu();
  win.webContents.once("did-finish-load", () => afterOpen().catch(report));
}

let lastLogSource = null;     // the server that was lost, for its log

function serverLost(detail) {
  if (quitting) return;
  if (server && server.refreshLog) lastLogSource = server;
  if (server) { server.onExit = null; server.forget(); }
  server = null;
  seenStudio = false;
  buildMenu();
  showShell({ state: "stopped", title: "The server stopped", detail,
    canStart: true, canQuit: true, canOpenLog: fs.existsSync(LOG_FILE()) });
}

// The Studio page cannot tell a dead server from a busy one; this can.
// Gone means nothing listens and no process of ours is alive. A server that
// listens but does not answer -- a long synchronous request, a loaded machine
// -- is "not responding": the page stays its own until three misses in a row,
// then the shell offers to wait or restart, and returns by itself when it
// answers again. Each tick checks it is still the current monitor, so one
// that was in flight across a restart cannot act on the new server.
function startMonitor() {
  stopMonitor();
  const gen = monitorGen;
  let misses = 0;
  monitorTimer = setInterval(async () => {
    if (server && server.pid && !server.isAlive()) {
      // Liveness comes from podman for a container; check the server itself
      // before believing it is gone.
      const check = await backend.probe(backend.PORT, 2500);
      if (gen !== monitorGen) return;
      if (!(check.state === "studio" && check.identity && server && check.identity.instance === server.instance)) {
        serverLost("The server process ended.");
        return;
      }
    }
    const r = await backend.probe(backend.PORT, 2500);
    if (gen !== monitorGen || quitting) return;
    if (status.state === "stalled") {
      if (r.state === "studio") openStudio(r.identity);
      else if (r.state === "none" && !ownedAlive()) serverLost("Nothing answers on the server's port any more.");
      return;
    }
    if (r.state === "studio") { misses = 0; return; }
    if (r.state === "none" && !ownedAlive()) { serverLost("Nothing answers on the server's port any more."); return; }
    if (++misses >= 3) {
      stalled(r.state === "foreign" && r.detail !== "not answering"
        ? `Something answers on port ${backend.PORT} that is not AudioHearth (${r.detail}).`
        : "It has not answered for about ten seconds. It may be busy; this page returns to it when it answers.");
    }
  }, 3000);
}
function stopMonitor() {
  monitorGen += 1;
  if (monitorTimer) clearInterval(monitorTimer);
  monitorTimer = null;
}
// After a cancelled quit or restart: the Studio page if it is still up,
// otherwise (a wait put the shell page up) find the server again.
function backToStudio() {
  if (attached) startMonitor();
  else if (status.state === "stopped") return;     // it died while the dialog was open: keep that page, its log and Start
  else connect().catch(report);
}

function post(route, timeoutMs = 5000) {
  return new Promise(resolve => {
    const req = http.request({ host: backend.HOST, port: backend.PORT, path: route, method: "POST", timeout: timeoutMs },
      res => { res.resume(); res.on("end", () => resolve(res.statusCode)); });
    req.on("timeout", () => { req.destroy(); resolve(null); });
    req.on("error", () => resolve(null));
    req.end();
  });
}

// What the server is doing: {jobs, busy} -- busy names an operation that
// holds the server exclusively (a project switch, a setup apply), which is
// not a cancellable job. Null when it cannot be asked: that is never "idle".
async function activity() {
  const r = await backend.probe(backend.PORT, 4000);
  if (r.state !== "studio") return null;
  if (r.identity) return { jobs: r.identity.jobs || [], busy: r.identity.busy || null };
  const legacy = await backend.legacyJobs();
  return legacy && legacy.length ? { jobs: legacy, busy: null } : null;
}

// -- keeping the computer awake ---------------------------------------------
// While a job runs (or, on a worker, while it serves requests and for a while
// after), the computer must not suspend: a sleeping laptop stops the book, and
// a sleeping worker strands every call it was answering. Two locks, because
// desktops differ: logind's (systemd-inhibit -- KDE, GNOME, niri's idle
// daemons and `systemctl suspend` all respect it; no root needed) and
// Electron's own, for desktops that ask their power manager instead. Only
// SLEEP is blocked: the screen may still turn off.
const WORKER_AWAKE_AFTER_MS = 10 * 60000;   // a gap between stages is not the end of a book
let awake = null;            // {child, blocker, why} while held
let workerLastBusy = 0;

function keepAwake(why) {
  if (why && awake && awake.why === why) return;
  if (awake) {
    try { awake.child && awake.child.kill(); } catch { /* gone */ }
    try { if (powerSaveBlocker.isStarted(awake.blocker)) powerSaveBlocker.stop(awake.blocker); } catch { /* gone */ }
    awake = null;
  }
  if (!why) return;
  let child = null;
  try {
    child = require("node:child_process").spawn("systemd-inhibit",
      // Held by `tail --pid`, which ends with this process: a crashed app must
      // not keep the computer awake forever.
      ["--what=sleep", "--who=AudioHearth", `--why=${why}`, "--mode=block", "tail", `--pid=${process.pid}`, "-f", "/dev/null"],
      { stdio: "ignore" });
    child.on("error", () => {});              // no systemd: Electron's lock alone
  } catch { child = null; }
  awake = { child, blocker: powerSaveBlocker.start("prevent-app-suspension"), why };
}

async function awakeTick() {
  if (quitting) return keepAwake(null);
  if (workerInstall) {
    if (workerStatus && workerStatus.in_flight) workerLastBusy = Date.now();
    return keepAwake(Date.now() - workerLastBusy < WORKER_AWAKE_AFTER_MS ? "Lending its graphics cards to another AudioHearth" : null);
  }
  const a = attached ? await activity().catch(() => null) : null;
  const n = a ? a.jobs.length : 0;
  keepAwake(a && (n || a.busy) ? (a.busy ? `${a.busy[0].toUpperCase()}${a.busy.slice(1)}` : `${n} job${n === 1 ? "" : "s"} running`) : null);
}

async function waitWhile(pred, timeoutMs, pollMs = 1000) {
  const until = Date.now() + timeoutMs;
  while (Date.now() < until && await pred()) await backend.sleep(pollMs);
}

// The server `s` died or was replaced: there is nothing left to wait for.
const gone = s => server !== s || !s.pid || !s.isAlive();

// Cancellation is cooperative (checked between chunks), so give the jobs a
// while to wind down and save what they finished before the server goes.
async function cancelJobsAndWait(s, jobs, waitMs = 30000) {
  for (const j of jobs) await post(`/api/jobs/${encodeURIComponent(j.job_id)}/cancel`);
  await waitWhile(async () => { if (gone(s)) return false; const a = await activity(); return !a || a.jobs.length > 0; }, waitMs);
}

function describeJobs(jobs) {
  return jobs.map(j => `• ${j.kind || "job"}${j.book ? ` (${j.book})` : ""}`).join("\n");
}

// A dialog is attached to its parent window only while that window is on
// screen. On Wayland the parent is exported to the dialog (xdg-foreign), and
// exporting a window not shown yet is a protocol error that kills the app:
// the role question, asked at launch before the first window appeared,
// crashed the AppImage on every start once an install existed (2026-10-13,
// SIGTRAP after "zxdg_exporter_v2: exported surface had an invalid role").
function onScreen(w) { return w && !w.isDestroyed() && w.isVisible() ? w : null; }
function messageBox(parent, options) {
  const p = onScreen(parent);
  return p ? dialog.showMessageBox(p, options) : dialog.showMessageBox(options);
}
function openDialog(parent, options) {
  const p = onScreen(parent);
  return p ? dialog.showOpenDialog(p, options) : dialog.showOpenDialog(options);
}

async function ask(options) {
  if (TEST.answers && TEST.answers.length) {
    const [index, delay] = TEST.answers.shift().split("@").map(Number);
    if (delay) await backend.sleep(delay);
    const answer = index;
    console.log(`[test] dialog "${options.message}" -> ${options.buttons[answer]}`);
    return answer;
  }
  const { response } = await messageBox(win, { noLink: true, ...options });
  return response;
}

// Before the server `s` is stopped for `purpose` ("quit" | "restart"): make
// sure nothing is lost without the user saying so. Returns "stop", "detach"
// (quit only: leave it running) or "cancel".
async function clearToStop(s, purpose) {
  const verb = purpose === "quit" ? "quit" : purpose === "setup" ? "run setup" : purpose === "update" ? "update" : purpose === "switch" ? "change the role" : "restart";
  // While a dialog or a wait was open the server may have died ("stop":
  // nothing left to stop) or the user started another one ("cancel": that
  // one is not what they asked to stop).
  const changed = () => (server === s ? null : server ? "cancel" : "stop");
  for (;;) {
    const a = await activity();
    if (changed()) return changed();
    if (a && !a.busy && !a.jobs.length) return "stop";
    if (a && a.busy) {
      const r = await ask({ type: "warning", title: `${a.busy} is in progress`, message: `${a.busy[0].toUpperCase()}${a.busy.slice(1)} is in progress.`,
        detail: "It recreates the model servers and cannot be interrupted safely.",
        buttons: purpose === "quit" ? [`Wait for it, then quit`, "Keep running in the background", "Cancel"] : [`Wait for it, then ${verb}`, "Cancel"],
        defaultId: 0, cancelId: purpose === "quit" ? 2 : 1 });
      if (r === (purpose === "quit" ? 2 : 1)) return "cancel";      // the user's Cancel stands, whatever happened meanwhile
      if (changed()) return changed();
      if (purpose === "quit" && r === 1) return "detach";
      if (r !== 0) return "cancel";
      showShell({ state: "stopping", title: `Waiting for ${a.busy} to finish…` });
      await waitWhile(async () => {
        if (gone(s) || (purpose === "restart" && quitRequested)) return false;
        const b = await activity(); return !b || !!b.busy;
      }, 15 * 60000, 1500);
      if (purpose === "restart" && quitRequested) return "cancel";
      continue;
    }
    if (a && a.jobs.length) {
      const r = await ask({ type: "question", title: "A job is still running",
        message: a.jobs.length === 1 ? "A job is still running." : `${a.jobs.length} jobs are still running.`,
        detail: purpose === "quit"
          ? `${describeJobs(a.jobs)}\n\nKeep the server running in the background and the job carries on; `
            + "opening AudioHearth again picks it back up. Or stop the job: what it finished so far is kept."
          : `${describeJobs(a.jobs)}\n\n${purpose === "setup" ? "Running setup" : purpose === "update" ? "Updating" : purpose === "switch" ? "Changing the role" : "Restarting"} stops it; what it finished so far is kept.`,
        buttons: purpose === "quit" ? ["Keep running in the background", "Stop the job and quit", "Cancel"] : [`Stop the job and ${verb}`, "Cancel"],
        defaultId: 0, cancelId: purpose === "quit" ? 2 : 1 });
      if (r === (purpose === "quit" ? 2 : 1)) return "cancel";      // the user's Cancel stands, whatever happened meanwhile
      if (changed()) return changed();
      if (purpose === "quit" && r === 0) return "detach";
      if ((purpose === "quit" && r !== 1) || (purpose !== "quit" && r !== 0)) return "cancel";
      showShell({ state: "stopping", title: "Stopping the job…", detail: "Waiting for it to save what it finished." });
      await cancelJobsAndWait(s, a.jobs);
      return changed() || "stop";
    }
    // The server did not say. Never read that as "nothing running".
    const r = await ask({ type: "warning", title: "Could not check for running jobs",
      message: "The server did not say whether a job is running.",
      detail: `It may be busy. Stopping it ends any job it is running; what a job finished so far is kept.`,
      buttons: purpose === "quit" ? ["Keep the server running", `Stop the server and ${verb}`, "Cancel"] : [`Stop the server and ${verb}`, "Cancel"],
      defaultId: 0, cancelId: purpose === "quit" ? 2 : 1 });
    if (r === (purpose === "quit" ? 2 : 1)) return "cancel";
    if (changed()) return changed();
    if (purpose === "quit") return r === 0 ? "detach" : r === 1 ? "stop" : "cancel";
    return r === 0 ? "stop" : "cancel";
  }
}

// -- quitting --------------------------------------------------------------

async function confirmQuit() {
  // A download from our own server finishes in a second or two; let it.
  await waitWhile(async () => downloads.size > 0, 10000, 200);
  if (workerInstall) {
    const busy = ((await workerFetchStatus()) || {}).in_flight || 0;
    if (busy) {
      const r = await ask({ type: "question", title: "The other computer is using this one",
        message: `${busy} request${busy === 1 ? " is" : "s are"} running here for the other computer.`,
        detail: "Stopping now makes it redo that work on its own cards. Stop lending anyway?",
        buttons: ["Stop lending and quit", "Cancel"], defaultId: 1, cancelId: 1 });
      if (r !== 0) return false;
    }
    await stopWorker();
    return true;
  }
  const s = server;
  // Not ours: closing the window leaves that server exactly as it was.
  if (!s) return true;
  stopMonitor();
  if (s.starting) {
    showShell({ state: "stopping", title: "Waiting for the server container to start…" });
    await s.starting.catch(() => {});
  }
  const choice = await clearToStop(s, "quit");
  if (choice === "cancel") { backToStudio(); return false; }
  if (choice === "detach") { s.detach(); if (server === s) server = null; return true; }
  if (s instanceof backend.ComposeServer) await stopModelServers(s);
  showShell({ state: "stopping", title: "Stopping the server…" });
  s.onExit = null;
  if (server === s) server = null;
  seenStudio = false;
  try { await s.stop(); }
  catch (err) {
    await ask({ type: "error", title: "The server is still running", message: "The server container could not be stopped.",
      detail: `${err.message}\n\nOpening AudioHearth again picks it back up.`, buttons: ["Quit"], defaultId: 0 });
  }
  return true;
}

// The app started the whole stack, so quitting stops the whole stack. Asked
// of the server first (it knows every model server and profile); when it
// refuses because a cancelled job is still winding down, wait for that; when
// it cannot be asked at all, stop them from here. Never left running silently.
async function stopModelServers(s) {
  showShell({ state: "stopping", title: "Stopping the model servers…" });
  let code = (await backend.probe(backend.PORT, 2500)).state === "studio" ? await post("/api/model-servers/stop", 150000) : null;
  if (code === 409) {
    showShell({ state: "stopping", title: "Waiting for the job to stop…", detail: "It saves what it finished first." });
    await waitWhile(async () => { const a = await activity(); return !!a && (a.jobs.length > 0 || !!a.busy); }, 3 * 60000, 1500);
    showShell({ state: "stopping", title: "Stopping the model servers…" });
    code = await post("/api/model-servers/stop", 150000);
  }
  if (code === 200) return;
  // The controller's project: an install names it (audiobook-models); a stack folder is its own name.
  const project = controller ? controller.project : path.basename(path.dirname(s.composeFile));
  const r = await s.stopModelServersFromHost(project);
  if (!r.ok) {
    await ask({ type: "warning", title: "The model servers are still running", message: "The model servers could not be stopped.",
      detail: `They keep their memory on the GPU until stopped (podman stop on the ${project} containers).\n\n${r.out.trim().slice(-600)}`,
      buttons: ["Quit"], defaultId: 0 });
  }
}

// One restart at a time, never during a quit; a quit waits for it to finish.
function restartServer() {
  if (quitInProgress || quitting) return Promise.resolve();
  if (!restartInProgress) restartInProgress = doRestart().finally(() => { restartInProgress = null; });
  return restartInProgress;
}

async function doRestart() {
  const s = server;
  if (!s) return;
  stopMonitor();
  const choice = await clearToStop(s, "restart");
  if (quitRequested) return;                       // the quit decides what happens to the server now
  if (choice === "cancel") { backToStudio(); return; }
  showShell({ state: "stopping", title: "Restarting the server…" });
  s.onExit = null;
  if (server === s) server = null;
  seenStudio = false;
  try { await s.stop(); }
  catch (err) { server = s; return failed("The server could not be restarted", err.message, { canOpenLog: true }); }
  await connect();
}

// -- the window ------------------------------------------------------------

function isStudioUrl(url) {
  try { return new URL(url).origin === ORIGIN; } catch { return false; }
}
function isExternal(url) {
  try { return ["http:", "https:", "mailto:"].includes(new URL(url).protocol) && !isStudioUrl(url); } catch { return false; }
}

function secure(contents) {
  contents.on("will-navigate", (event, url) => {
    if (isStudioUrl(url) || url === SHELL_URL || url === SETUP_URL || url === WORKER_URL) return;
    event.preventDefault();
    if (isExternal(url)) openExternal(url);
  });
  contents.on("will-redirect", (event, url) => {
    if (!isStudioUrl(url) && url !== SHELL_URL && url !== SETUP_URL && url !== WORKER_URL) event.preventDefault();
  });
  contents.on("will-attach-webview", event => event.preventDefault());
  // target=_blank: Studio pages open in a second app window with the same
  // locks; the web opens in the browser.
  contents.setWindowOpenHandler(({ url }) => {
    if (isStudioUrl(url)) {
      return { action: "allow", overrideBrowserWindowOptions: { ...windowOptions(), show: !TEST.hidden } };
    }
    if (isExternal(url)) openExternal(url);
    return { action: "deny" };
  });
  if (contents.getType() === "window") contents.on("context-menu", (_event, params) => editMenu(contents, params));
}

function windowOptions() {
  return {
    width: 1440, height: 920, minWidth: 900, minHeight: 600,
    backgroundColor: "#121316", title: "AudioHearth",
    icon: path.join(__dirname, "..", "build", "icon.png"),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true, sandbox: true, nodeIntegration: false, webSecurity: true,
      spellcheck: true,
    },
  };
}

// Electron has no right-click menu of its own: without this, a text box has
// no copy/paste by mouse and spelling mistakes have no suggestions.
function editMenu(contents, params) {
  const items = [];
  for (const word of params.dictionarySuggestions || []) {
    items.push({ label: word, click: () => contents.replaceMisspelling(word) });
  }
  if (params.misspelledWord) {
    items.push({ label: "Add to dictionary", click: () => contents.session.addWordToSpellCheckerDictionary(params.misspelledWord) });
    items.push({ type: "separator" });
  }
  if (params.isEditable) {
    items.push({ role: "undo" }, { role: "redo" }, { type: "separator" }, { role: "cut" }, { role: "copy" }, { role: "paste" },
      { type: "separator" }, { role: "selectAll" });
  } else if (params.selectionText && params.selectionText.trim()) {
    items.push({ role: "copy" });
  }
  if (params.mediaType === "audio" && params.srcURL && isStudioUrl(params.srcURL)) {
    items.push({ label: "Save audio as…", click: () => contents.downloadURL(params.srcURL) });
  }
  // The File menu's way to update, where a global menu hides the menu bar.
  if (contents === (win && win.webContents) && (status.state === "studio" || status.state === "worker")) {
    if (items.length) items.push({ type: "separator" });
    items.push({ label: "Check for updates…", click: () => checkForUpdates().catch(report) });
    items.push({ label: "Set up this machine…", click: () => setupFromMenu().catch(report) });
    if (readInstall()) items.push({ label: "Change this computer's role…", click: () => switchFromMenu().catch(report) });
  }
  if (items.length) Menu.buildFromTemplate(items).popup({ window: BrowserWindow.fromWebContents(contents) });
}

// A container's log lives in podman: fetch it into the file first.
async function openLog() {
  const source = server || lastLogSource;
  if (source && source.refreshLog) await source.refreshLog();
  return shell.openPath(LOG_FILE());
}

async function chooseFolderFromMenu() {
  const chosen = await pickServerFolder();
  if (chosen === false) {
    await ask({ type: "warning", title: "Not a server folder", message: "That folder has neither compose.studio.yaml nor an executable run.sh.",
      buttons: ["OK"], defaultId: 0 });
    return;
  }
  if (chosen === null) return;
  await ask({ type: "info", title: "Server folder", message: `AudioHearth starts its server from ${chosen}.`,
    detail: "It takes effect the next time the app starts a server: after the current one is stopped, or at the next launch.",
    buttons: ["OK"], defaultId: 0 });
}

function report(err) {
  console.error(err);
  failed("Something went wrong", String(err && err.message || err));
}

function buildMenu() {
  const template = [
    { label: "File", submenu: [
      { label: "Restart the server", enabled: !!server, click: () => restartServer().catch(report) },
      { label: "Open the server log", enabled: !!server || fs.existsSync(LOG_FILE()), click: () => openLog() },
      { label: "Choose the server folder…", click: () => chooseFolderFromMenu().catch(report) },
      // Also how an install is updated to a new release (setupFromMenu).
      { label: "Set up this machine…", click: () => setupFromMenu().catch(report) },
      { label: "Change this computer's role…", enabled: !!readInstall(), click: () => switchFromMenu().catch(report) },
      { label: "Check for updates…", click: () => checkForUpdates().catch(report) },
      { type: "separator" },
      { role: "quit" },
    ] },
    { role: "editMenu" },
    { label: "View", submenu: [
      { role: "reload" }, { role: "forceReload" }, { role: "toggleDevTools" }, { type: "separator" },
      { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" }, { type: "separator" }, { role: "togglefullscreen" },
    ] },
    { label: "Help", submenu: [
      { label: "Open the classic interface", enabled: attached, click: () => openClassic() },
      { label: "About AudioHearth", click: () => about() },
    ] },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function openClassic() {
  const child = new BrowserWindow({ ...windowOptions(), show: !TEST.hidden });
  child.loadURL(`${ORIGIN}/v2`);
}

function about() {
  const userData = app.getPath("userData");
  const neverAsk = SANDBOX_BLOCKED && sandbox.remembered(userData);
  const sandboxLine = !SANDBOX_OFF ? "Chromium sandbox: on."
    : SANDBOX_BLOCKED ? `Chromium sandbox: OFF -- this system blocks it${neverAsk ? ", and you chose not to be asked again" : ""}. `
      + "We strongly recommend fixing that: run the AppImage with --audiobook-sandbox-help for the guide."
    : "Chromium sandbox: OFF -- started with a sandbox-disable flag. We strongly recommend starting without it.";
  messageBox(win, {
    type: "info", title: "About AudioHearth", message: `AudioHearth ${app.getVersion()}`,
    detail: `Electron ${process.versions.electron} · Chromium ${process.versions.chrome}\n`
      + (server ? "The server was started by this app." : attached ? "Using a server that was already running." : "No server connected.")
      + `\n\n${sandboxLine}`,
    buttons: neverAsk ? ["OK", "Licences and source", "Ask me about the sandbox again"] : ["OK", "Licences and source"], defaultId: 0, noLink: true,
  }).then(r => {
    if (r.response === 1) shell.openPath(app.isPackaged ? path.join(process.resourcesPath, "Legal") : path.resolve(__dirname, "../../Legal"));
    if (neverAsk && r.response === 2) sandbox.forget(userData);
  }).catch(() => {});
}

// The recovery guide: inside the AppImage, or the checkout's copy.
function sandboxGuide() {
  return process.env.APPDIR ? path.join(process.env.APPDIR, "sandbox-recovery.txt")
    : path.resolve(__dirname, "../../docs/appimage-sandbox.md");
}

// Blocked mode: ask before anything starts. "Check again" relaunches the
// AppImage, whose launcher probes the sandbox again.
async function sandboxConfirmed() {
  const choice = await sandbox.confirmBlocked({
    dialog, userData: app.getPath("userData"), canRetry: !!process.env.APPIMAGE,
    detail: process.env.AUDIOBOOK_SANDBOX_DETAIL || "",
    openGuide: () => shell.openPath(sandboxGuide()),
  });
  if (choice === "continue") return true;
  if (choice === "retry") {
    const ours = new Set(["--no-sandbox", `--${sandbox.BLOCKED_SWITCH}`]);
    restart.startAfterExit(process.env.APPIMAGE, process.argv.slice(1).filter(a => !ours.has(a)));
  }
  releaseInstance();
  app.exit(choice === "retry" ? 0 : 78);
  return false;
}

function createWindow() {
  win = new BrowserWindow({ ...windowOptions(), show: false });
  win.once("ready-to-show", () => { if (!TEST.hidden) win.show(); });
  win.on("close", event => {
    if (quitting) return;
    event.preventDefault();
    if (quitInProgress) return;           // one quit at a time; a second X waits for it
    quitRequested = true;                 // a restart in progress stops waiting and gives way
    quitInProgress = Promise.resolve(restartInProgress).then(() => confirmQuit()).catch(err => { console.error(err); return true; });
    quitInProgress.then(ok => {
      quitInProgress = null;
      quitRequested = false;
      if (ok) { quitting = true; stopMonitor(); app.quit(); } else restartInto = null;
    });
  });
  win.on("closed", () => { win = null; });
  // A Studio page that fails to load (the server died between the probe and
  // the load) goes back through connect() instead of showing a blank window --
  // three times at most, so a server that answers the probe but cannot serve
  // the page does not loop.
  let loadFailures = 0;
  win.webContents.on("did-finish-load", () => { if (isStudioUrl(win.webContents.getURL())) loadFailures = 0; });
  win.webContents.on("did-fail-load", (_event, code, desc, url, isMainFrame) => {
    if (!isMainFrame || code === -3 || !isStudioUrl(url) || quitting || quitInProgress) return;
    if (++loadFailures > 3) return failed("The interface could not be loaded", `${desc} (${code}) loading ${url}.`);
    connect().catch(report);
  });
  win.loadFile(SHELL_PAGE);
}

// -- IPC -------------------------------------------------------------------

function fromShell(event) { return event.senderFrame && event.senderFrame.url === SHELL_URL; }
function fromStudio(event) { return event.senderFrame && isStudioUrl(event.senderFrame.url); }
function fromSetup(event) { return event.senderFrame && event.senderFrame.url === SETUP_URL; }
function fromWorker(event) { return event.senderFrame && event.senderFrame.url === WORKER_URL; }

function registerWorkerIpc() {
  ipcMain.handle("worker:hello", event => (fromWorker(event) && workerInstall
    ? { status: workerStatus, port: workerInstall.agentPort, addresses: lanAddresses(), token: workerToken(workerInstall) } : null));
  ipcMain.handle("worker:copy", (event, text) => { if (fromWorker(event)) clipboard.writeText(String(text).slice(0, 2000)); return true; });
  ipcMain.handle("worker:stop", event => { if (fromWorker(event) && win) win.close(); return true; });
  // "Check for updates" from the worker screen or the web interface's sidebar:
  // the dialogs are the app's own; the page only starts it.
  ipcMain.handle("worker:checkUpdates", event => { if (fromWorker(event)) checkForUpdates().catch(report); return true; });
  ipcMain.handle("desktop:checkUpdates", event => { if (fromStudio(event)) checkForUpdates().catch(report); return true; });
}

// Each wizard step, for the setup page only; every one returns the new state.
function registerSetupIpc() {
  const step = (name, fn) => ipcMain.handle(`setup:${name}`, (event, ...args) => (fromSetup(event) ? fn(getWizard(), ...args) : null));
  step("state", w => w.view());
  step("role", (w, role) => w.chooseRole(role));
  step("acceptEngine", w => w.acceptEngine());
  step("scan", w => w.scan());
  step("preview", (w, selection) => w.preview(selection));
  step("choose", (w, selection) => w.choose(selection));
  step("engine", (w, name) => w.checkEngine(name));
  step("folders", (w, dirs) => w.folders(dirs || {}));
  step("install", w => w.install());
  step("models", (w, opts) => w.downloadModels({ forceVerify: opts?.forceVerify === true }));
  step("cancel", w => { w.cancel(); return w.view(); });
  step("check", w => w.check());
  step("back", (w, to) => w.back(to));
  // The page's Copy buttons: navigator.clipboard is one of the permissions
  // this app refuses every page, so the main process copies.
  step("copy", (_w, text) => { clipboard.writeText(String(text).slice(0, 20000)); return true; });
  step("openModels", w => w.openModels());
  step("leave", w => {
    const view = w.leave();
    setImmediate(() => connect().catch(report));        // the servers setup stopped
    return view;
  });
  step("finish", w => {
    w.finish();
    setImmediate(() => connect().catch(report));        // the install is now the server spec
    return w.view();
  });
  step("pickFolder", async (_w, which, start) => {
    if (TEST.pick) return TEST.pick;
    const { canceled, filePaths } = await openDialog(win, {
      title: which === "install" ? "Install folder" : "Books folder",
      defaultPath: path.isAbsolute(start) ? start : undefined, properties: ["openDirectory", "createDirectory"] });
    return canceled || !filePaths.length ? null : filePaths[0];
  });
}

function registerIpc() {
  registerSetupIpc();
  registerWorkerIpc();
  ipcMain.handle("shell:hello", event => (fromShell(event) ? status : null));
  ipcMain.handle("shell:action", async (event, action) => {
    if (!fromShell(event)) return;
    if ((quitting || quitInProgress) && action !== "openLog") return;   // a quit decides the server's fate
    if (action === "retry" && (status.retryUpdate || pendingUpdate())) return runUpdate();
    if (action === "retry" || action === "start" || action === "wait") return connect();
    if (action === "restart") return restartServer();
    if (action === "quit") return win && win.close();
    if (action === "openLog") return openLog();
    if (action === "update") return checkForUpdates().catch(report);
    if (action === "continue") return lastIdentity ? openStudio(lastIdentity) : connect();
    if (action === "locate") {
      const chosen = await pickServerFolder();
      if (chosen === null) return;
      if (chosen === false) {
        return showShell({ ...status, detail: "That folder has neither compose.studio.yaml nor an executable run.sh -- pick one of those folders." });
      }
      return connect();
    }
  });

  // The web interface's folder pickers. Returns a host path or null; the
  // server still validates whatever comes back.
  ipcMain.handle("desktop:pickFolder", async (event, opts) => {
    if (!fromStudio(event)) return null;
    const o = opts && typeof opts === "object" ? opts : {};
    if (TEST.pick) return TEST.pick;
    const parent = BrowserWindow.fromWebContents(event.sender);
    const { canceled, filePaths } = await openDialog(parent, {
      title: typeof o.title === "string" ? o.title.slice(0, 200) : "Choose a folder",
      defaultPath: typeof o.start === "string" && path.isAbsolute(o.start) ? o.start : undefined,
      buttonLabel: typeof o.chooseLabel === "string" ? o.chooseLabel.slice(0, 60) : undefined,
      properties: ["openDirectory", "createDirectory"],
    });
    return canceled || !filePaths.length ? null : filePaths[0];
  });
}

// Downloads come only from our own server. Electron shows no download bar,
// so progress goes to the taskbar and the outcome to the page that asked.
function handleDownload(_event, item, contents) {
  if (!isStudioUrl(item.getURL())) { item.cancel(); return; }
  if (TEST.downloads) item.setSavePath(path.join(TEST.downloads, item.getFilename()));
  else item.setSaveDialogOptions({ title: "Save as", defaultPath: path.join(app.getPath("downloads"), item.getFilename()) });
  downloads.add(item);
  item.on("updated", () => {
    const total = item.getTotalBytes();
    if (win && total) win.setProgressBar(item.getReceivedBytes() / total);
  });
  item.once("done", (_e, state) => {
    downloads.delete(item);
    if (win) win.setProgressBar(-1);
    if (state === "cancelled" || !contents || contents.isDestroyed() || !isStudioUrl(contents.getURL())) return;
    contents.send("desktop:download", { state, file: item.getFilename(), path: state === "completed" ? item.getSavePath() : null });
  });
}

// -- startup ---------------------------------------------------------------

// Electron's single-instance lock lets two launches through when they start
// within milliseconds of each other (seen: both held it, two servers started).
// This one cannot: the file is created exclusively, and a holder is only
// believed while a process of this app's executable has that pid.
const INSTANCE_LOCK = () => userPath("instance.lock");

function lockHolderAlive(pid) {
  if (!pid || !backend.alive(pid)) return false;
  try { return path.basename(fs.readlinkSync(`/proc/${pid}/exe`)) === path.basename(process.execPath); }
  // Unreadable: another user's process (a reused pid) -- not an instance of
  // this app, which always runs as the same user. Without /proc a live pid
  // is all there is to go on.
  catch { return !fs.existsSync("/proc/self/exe"); }
}

function claimInstance() {
  fs.mkdirSync(app.getPath("userData"), { recursive: true });
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const fd = fs.openSync(INSTANCE_LOCK(), "wx");
      fs.writeSync(fd, String(process.pid));
      fs.closeSync(fd);
      return true;
    } catch (e) {
      if (e.code !== "EEXIST") return true;          // cannot tell; Electron's lock still applies
      let text = "", age = 0;
      try { text = fs.readFileSync(INSTANCE_LOCK(), "utf8").trim(); age = Date.now() - fs.statSync(INSTANCE_LOCK()).mtimeMs; } catch { continue; }
      if (!text && age < 10000) return false;          // being written by the instance that won
      if (text && lockHolderAlive(Number(text))) return false;
      // Take the stale file aside atomically and check it is the one judged
      // stale: a plain unlink could delete a fresh lock another launch had
      // just created in its place, and then both would run.
      const aside = `${INSTANCE_LOCK()}.${process.pid}.stale`;
      try { fs.renameSync(INSTANCE_LOCK(), aside); } catch { continue; }
      let moved = "";
      try { moved = fs.readFileSync(aside, "utf8").trim(); } catch { /* */ }
      if (moved !== text) {                             // a live lock: put it back and give way
        try { fs.linkSync(aside, INSTANCE_LOCK()); } catch { /* a third launch holds it now */ }
        try { fs.unlinkSync(aside); } catch { /* */ }
        return false;
      }
      try { fs.unlinkSync(aside); } catch { /* */ }
    }
  }
  return false;
}

function releaseInstance() {
  try { if (fs.readFileSync(INSTANCE_LOCK(), "utf8").trim() === String(process.pid)) fs.unlinkSync(INSTANCE_LOCK()); } catch { /* */ }
}

// The losing instance must not reach any of the startup below: Electron still
// emits ready after an early quit, and connect() would start a second server.
const electronLock = !SANDBOX_PROBE && app.requestSingleInstanceLock();
if (SANDBOX_PROBE) {
  // No instance lock, settings, IPC handlers, network probes or services.
  // AppRun owns this temporary profile and removes it even after a crash.
  const profile = app.commandLine.getSwitchValue("audiobook-sandbox-profile");
  if (!profile || !path.isAbsolute(profile)) {
    console.error("The internal sandbox probe requires an absolute scratch profile.");
    app.exit(78);
  } else {
    app.setPath("userData", profile);
    app.setPath("sessionData", profile);
    app.whenReady().then(() => sandbox.runProbe(BrowserWindow)).then(() => app.exit(0)).catch(err => {
      console.error(`Sandbox startup check failed: ${err.message}`);
      app.exit(78);
    });
  }
} else if (!electronLock || !claimInstance()) {
  if (electronLock) console.error(`Another AudioHearth is running (${INSTANCE_LOCK()}).`);
  app.exit(0);
} else {
  app.on("will-quit", () => {
    keepAwake(null);
    releaseInstance();
    if (controller) controller.stop().catch(() => {});
    if (restartInto) {
      try { fs.writeFileSync(CONTINUE_FILE(), JSON.stringify({ app: restartInto.app, at: Date.now() })); } catch { /* it asks instead */ }
      restart.startAfterExit(restartInto.target);
    }
  });
  app.on("second-instance", () => {
    if (!win) return;
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
  });

  registerIpc();

  app.whenReady().then(async () => {
    // Before any window, server or controller: a blocked sandbox is the
    // user's call (src/sandbox.js), and quitting there must leave nothing running.
    if (SANDBOX_BLOCKED && !(await sandboxConfirmed())) return;
    const ses = session.defaultSession;
    // Nothing in the app needs a camera, microphone, location or notifications.
    ses.setPermissionRequestHandler((_wc, _permission, callback) => callback(false));
    ses.setPermissionCheckHandler(() => false);
    ses.on("will-download", handleDownload);
    app.on("web-contents-created", (_event, contents) => secure(contents));
    buildMenu();
    createWindow();
    setInterval(() => awakeTick().catch(() => {}), 15000);
    // Before anything is found or started: a server left running as a
    // container is adopted below, and needs the controller from its first call.
    if (TEST.setup) { showSetup(); return; }
    ensureController(serverSpec()).catch(report).finally(() => connect().catch(report));
  });

  app.on("window-all-closed", () => app.quit());

  // Quit from the menu or a signal: same rules as closing the window.
  app.on("before-quit", event => {
    if (quitting) return;
    event.preventDefault();
    if (win) win.close();
    else { quitting = true; app.quit(); }
  });
}

"use strict";
// One install, either role, chosen each launch (Wizard.switchRole). Only
// synthetic manifests, temporary folders and a stubbed engine.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { Wizard } = require("../src/install/wizard");
const compose = require("../src/install/compose");
const deploy = require("../src/install/deploy");

const images = release => ({ release, app_version: "0.3.5", models: [], images: [
  { kind: "studio", ref: `localhost/studio:${release}` },
  { kind: "llm", vendor: "nvidia", ref: `localhost/llm:${release}` },
  { kind: "qwen", vendor: "nvidia", ref: `localhost/qwen:${release}` },
  { kind: "seed-vc", vendor: "nvidia", ref: `localhost/vc:${release}` },
] });

// A finished install in `role`, set up by Wizard.install()'s own steps minus
// the engine. `legacyWorker`: setup.json as written before both roles existed.
function fixture(t, { role = "studio", legacyWorker = false, applied = true } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "roles-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const installDir = path.join(root, "install"), booksDir = path.join(root, "books");
  fs.mkdirSync(booksDir);
  const progressFile = path.join(root, "setup.json"), installFile = path.join(root, "install.json");
  const sealed = w => {
    const plan = w.plan.bind(w);
    w.plan = opts => ({ ...plan(opts), uid: 1000, gid: 1000, gpuGroups: [], controllerDir: path.join(root, "controller") });
    return w;
  };
  const first = sealed(new Wizard({ images: images("0.3.5"), progressFile, installFile, appVersion: "0.3.5" }));
  first.save({ step: "done", role, engine: "podman", installDir, booksDir, mirrorDir: path.join(installDir, "mirror"),
    cards: [{ id: "nvidia0", vendor: "nvidia", index: 0, vram_mib: 16384, label: "Fixture GPU" }],
    selection: { nvidia0: ["llm", "tts", "seed_vc"] } });
  const rendered = compose.render(first.plan());
  deploy.writeInstall(installDir, rendered);
  first.save({ rendered: { project: rendered.project, studioProject: rendered.studioProject, ports: rendered.ports,
    services: JSON.parse(rendered.files["state/cards.json"]).services, role: rendered.role, agentPort: rendered.agentPort } });
  first.finish();
  if (legacyWorker || !applied) {
    const state = JSON.parse(fs.readFileSync(progressFile, "utf8"));
    if (legacyWorker) { state.booksDir = path.join(installDir, "mirror"); delete state.mirrorDir; }
    if (!applied) delete state.appliedImages;
    fs.writeFileSync(progressFile, JSON.stringify(state));
  }
  const calls = [];
  for (const name of Object.keys(deploy).filter(n => typeof deploy[n] === "function" && !["writeInstall", "mergeEndpoints"].includes(n))) {
    t.mock.method(deploy, name, async () => { throw new Error(`Unstubbed deploy.${name}`); });
  }
  const down = t.mock.method(deploy, "composeDown", async (engine, project, file) => {
    calls.push(["down", project, fs.readFileSync(file, "utf8")]);
    return { code: 0, out: "" };
  });
  const realWrite = deploy.writeInstall;
  t.mock.method(deploy, "writeInstall", (...args) => { calls.push(["write"]); return realWrite(...args); });
  const load = (manifest = images("0.3.5")) => sealed(new Wizard({ images: manifest, progressFile, installFile, appVersion: "0.3.5" }));
  const read = rel => fs.readFileSync(path.join(installDir, rel), "utf8");
  return { root, installDir, booksDir, mirrorDir: path.join(installDir, "mirror"), progressFile, installFile, load, calls, down, read,
    install: () => JSON.parse(fs.readFileSync(installFile, "utf8")),
    state: () => JSON.parse(fs.readFileSync(progressFile, "utf8")) };
}

test("lending takes the studio's containers down first, then serves the mirror and never the books", async t => {
  const f = fixture(t);
  const before = f.read("compose.yaml");
  assert.match(before, new RegExp(`${f.booksDir}:/projects`));
  const r = await f.load().switchRole("worker");
  assert.equal(r.changed, true);
  // Both projects down, BEFORE any file changed: a stopped container started
  // again keeps the mount it was created with.
  assert.deepEqual(f.calls.map(c => c.slice(0, 2)), [["down", "audiobook-models"], ["down", "audiohearth"], ["write"]]);
  assert.equal(f.calls[0][2], before);
  const models = f.read("compose.yaml");
  assert.match(models, /audiobook-worker-agent/);
  assert.match(models, new RegExp(`${f.mirrorDir}:/projects`));
  assert.doesNotMatch(models, new RegExp(`${f.booksDir}:`));
  assert.ok(fs.statSync(f.mirrorDir).isDirectory());
  const token = f.read("state/worker.token").trim();
  assert.match(token, /^[A-Za-z0-9_-]{24,}$/);
  assert.equal(fs.statSync(path.join(f.installDir, "state/worker.token")).mode & 0o777, 0o600);
  assert.equal(f.install().role, "worker");
  assert.equal(f.install().agentPort, compose.AGENT_PORT);
  assert.equal(f.install().studioCompose, null);
  assert.equal(f.install().booksDir, f.booksDir, "the books stay recorded for the next studio day");
  assert.equal(f.state().role, "worker");
  assert.equal(f.state().rendered.role, "worker");
});

test("making audiobooks again serves the books, keeps the token and the registered workers", async t => {
  const f = fixture(t, { role: "worker" });
  const token = f.read("state/worker.token").trim();
  // The studio's Model servers -> Workers entry from an earlier studio day.
  const endpoints = JSON.parse(f.read("state/endpoints.json"));
  endpoints.tts.backends.push({ base_url: "http://192.168.1.20:8700/s/qwen3-tts-nvidia0", enabled: true, label: "the other computer" });
  fs.writeFileSync(path.join(f.installDir, "state/endpoints.json"), JSON.stringify(endpoints));
  await f.load().switchRole("studio");
  assert.deepEqual(f.calls.map(c => c.slice(0, 2)), [["down", "audiobook-models"], ["write"]], "a worker has no studio project to take down");
  assert.match(f.calls[0][2], /audiobook-worker-agent/);
  assert.doesNotMatch(f.read("compose.yaml"), /worker-agent/);
  assert.match(f.read("compose.yaml"), new RegExp(`${f.booksDir}:/projects`));
  assert.match(f.read("compose.studio.yaml"), new RegExp(`${f.booksDir}:/projects`));
  assert.equal(f.install().role, "studio");
  assert.equal(f.install().studioCompose, path.join(f.installDir, "compose.studio.yaml"));
  assert.ok(JSON.parse(f.read("state/endpoints.json")).tts.backends.some(b => b.label === "the other computer"));
  f.calls.length = 0;
  await f.load().switchRole("worker");
  assert.equal(f.read("state/worker.token").trim(), token, "the other computer's saved token keeps working");
});

test("the same role changes nothing", async t => {
  const f = fixture(t);
  assert.deepEqual(await f.load().switchRole("studio"), { changed: false });
  assert.equal(f.calls.length, 0);
});

test("a role change renders the release this computer runs, not one fetched but not installed", async t => {
  const f = fixture(t);
  await f.load(images("0.3.9")).switchRole("worker");
  assert.match(f.read("compose.yaml"), /localhost\/llm:0\.3\.5/);
  assert.doesNotMatch(f.read("compose.yaml"), /0\.3\.9/);
});

test("an install without a recorded release switches only on the matching bundled list", async t => {
  const f = fixture(t, { applied: false });
  await assert.rejects(f.load(images("0.3.9")).switchRole("worker"), /runs release 0\.3\.5\. Update it first/);
  assert.equal(f.calls.length, 0);
  await f.load(images("0.3.5")).switchRole("worker");
  assert.equal(f.install().role, "worker");
});

test("a container that will not come down leaves the role and every file as they were", async t => {
  const f = fixture(t);
  const before = f.read("compose.yaml");
  f.down.mock.mockImplementation(async () => ({ code: 125, out: "Error: engine unavailable" }));
  await assert.rejects(f.load().switchRole("worker"), /role was not changed:\nError: engine unavailable/);
  assert.equal(f.read("compose.yaml"), before);
  assert.equal(f.install().role, "studio");
  assert.equal(f.state().rendered.role, "studio");
});

test("an unfinished update is finished before the role can change", async t => {
  const f = fixture(t);
  const state = f.state();
  fs.writeFileSync(f.progressFile, JSON.stringify({ ...state, updatePending: { version: 1, images: images("0.3.6") } }));
  await assert.rejects(f.load().switchRole("worker"), /update has not finished/);
  assert.equal(f.calls.length, 0);
});

test("a worker set up before both roles existed is asked for its Books folder, never given the mirror", async t => {
  const f = fixture(t, { role: "worker", legacyWorker: true });
  const w = f.load();
  assert.equal(w.state.booksDir, null, "its old booksDir was the mirror");
  assert.equal(w.mirrorDir(), f.mirrorDir);
  assert.equal(w.servedDir(), f.mirrorDir, "lending still serves the mirror");
  await assert.rejects(w.switchRole("studio"), e => e.needsBooks === true);
  await assert.rejects(w.switchRole("studio", { booksDir: f.mirrorDir }), e => e.needsBooks === true);
  await assert.rejects(w.switchRole("studio", { booksDir: f.installDir }), e => e.needsBooks === true);
  assert.equal(f.calls.length, 0);
  const books = path.join(f.root, "my books");
  await w.switchRole("studio", { booksDir: books });
  assert.match(f.read("compose.yaml"), new RegExp(`${books}:/projects`));
  assert.equal(f.install().booksDir, books);
  assert.equal(f.state().booksDir, books);
});

test("a worker-first setup keeps a Books folder of its own beside the mirror", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "roles-folders-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const w = new Wizard({ images: images("0.3.5"), progressFile: path.join(root, "setup.json"), installFile: path.join(root, "install.json"), appVersion: "0.3.5" });
  w.save({ role: "worker", engine: "podman", step: "folders", cards: [], selection: {} });
  const seen = [];
  w.storagePreflight = async options => { seen.push(options.booksDir); return { status: "sufficient", messages: [] }; };
  const installDir = path.join(root, "install");
  await assert.rejects(w.folders({ installDir, booksDir: path.join(installDir, "mirror") }), /cannot be the install folder's mirror/);
  const view = await w.folders({ installDir, booksDir: path.join(root, "books") });
  assert.equal(view.booksDir, path.join(root, "books"));
  assert.equal(view.mirrorDir, path.join(installDir, "mirror"));
  assert.deepEqual(seen, [path.join(installDir, "mirror")], "a worker's space check measures what its servers will serve");
  assert.equal(w.servedDir("studio"), path.join(root, "books"));
});

// The launch question, from main.js itself with fake Electron globals (the
// same way update-recovery.test.js runs main-process functions).
const vm = require("node:vm");
function mainFunctions(names, context) {
  const source = fs.readFileSync(path.join(__dirname, "../src/main.js"), "utf8");
  const body = names.map(name => {
    const start = source.indexOf(`async function ${name}(`);
    assert.notEqual(start, -1, name);
    return source.slice(start, source.indexOf("\n}\n", start) + 3);
  }).join("\n");
  return vm.runInNewContext(`${body}\n({ ${names.join(", ")} })`, context);
}

function launch({ install = { role: "studio" }, answers = [], probe = "none", pending = null, env = {}, firewall = { problems: [], warnings: [] }, books = null, switchError = null, continues = false } = {}) {
  const asked = [], switched = [], shown = [];
  const context = {
    roleAsked: false, process: { env }, TEST: { pick: books }, win: null, AGENT_PORT: 8700, path, require,
    readInstall: () => install, pendingUpdate: () => pending, continuingUpdate: false, continuesUpdate: () => continues,
    backend: { PORT: 8000, probe: async () => ({ state: probe }) },
    engineCheck: { firewallChecks: async () => firewall },
    openDialog: async () => ({ canceled: true, filePaths: [] }),
    ask: async options => { asked.push(options); return answers.shift(); },
    showShell: s => shown.push(s.title), failed: (title, detail) => shown.push(`failed: ${title}: ${detail}`),
    getWizard: () => ({ state: { booksDir: install && install.booksDir }, switchRole: async (role, opts) => {
      switched.push([role, opts.booksDir]);
      if (switchError) throw switchError;
      return { changed: true };
    } }),
  };
  const { askRole } = mainFunctions(["askRole", "switchRole"], context);
  return { askRole, asked, switched, shown, context };
}

test("every launch asks, with last time's role preselected", async () => {
  for (const [role, defaultId] of [["studio", 0], ["worker", 1]]) {
    const l = launch({ install: { role, booksDir: "/b" }, answers: [defaultId] });
    assert.equal(await l.askRole(), "keep");
    assert.equal(l.asked.length, 1);
    assert.deepEqual([...l.asked[0].buttons], ["Make audiobooks here", "Lend this computer's graphics cards", "Quit"]);
    assert.equal(l.asked[0].defaultId, defaultId);
    assert.equal(l.asked[0].cancelId, 2);
    assert.equal(l.switched.length, 0, "the same role recreates nothing");
    assert.equal(l.context.roleAsked, true);
  }
});

test("the question is skipped when nothing could switch: no install, a Studio in use, an unfinished update, a dev stack", async () => {
  for (const opts of [{ install: null }, { probe: "studio" }, { probe: "locked" }, { pending: { version: 1 } },
    { env: { AUDIOBOOK_STUDIO_STACK: "/s" } }, { env: { AUDIOBOOK_STUDIO_REPO: "/r" } }]) {
    const l = launch(opts);
    assert.equal(await l.askRole(), "keep", JSON.stringify(opts));
    assert.equal(l.asked.length, 0, JSON.stringify(opts));
  }
});

test("the launch after an app update keeps the role and goes on without asking", async () => {
  const l = launch({ continues: true });
  assert.equal(await l.askRole(), "keep");
  assert.equal(l.asked.length, 0);
  assert.equal(l.context.continuingUpdate, true);
});

test("choosing the other role switches; Quit quits", async () => {
  const lend = launch({ answers: [1] });
  assert.equal(await lend.askRole(), "switched");
  assert.deepEqual(lend.switched, [["worker", null]]);
  const make = launch({ install: { role: "worker", booksDir: "/b" }, answers: [0] });
  assert.equal(await make.askRole(), "switched");
  assert.deepEqual(make.switched, [["studio", null]]);
  const quit = launch({ answers: [2] });
  assert.equal(await quit.askRole(), "quit");
  assert.equal(quit.switched.length, 0);
});

test("a closed firewall is said with its commands; the user decides", async () => {
  const firewall = { problems: [{ title: "The firewall blocks the worker's port", detail: "Port 8700/tcp is blocked.", commands: ["sudo firewall-cmd --permanent --add-port=8700/tcp"] }], warnings: [] };
  const anyway = launch({ answers: [1, 0], firewall });
  assert.equal(await anyway.askRole(), "switched");
  assert.match(anyway.asked[1].detail, /firewall-cmd --permanent --add-port=8700\/tcp/);
  assert.match(anyway.asked[1].detail, /this app does not change the firewall/);
  // "Choose again" goes back to the question, where making audiobooks needs no switch.
  const again = launch({ answers: [1, 1, 0], firewall });
  assert.equal(await again.askRole(), "keep");
  assert.equal(again.asked.length, 3);
  assert.equal(again.switched.length, 0);
});

test("an old worker install is asked for a Books folder; cancelling goes back to the question", async () => {
  const picked = launch({ install: { role: "worker" }, answers: [0], books: "/home/u/Audiobooks" });
  assert.equal(await picked.askRole(), "switched");
  assert.deepEqual(picked.switched, [["studio", "/home/u/Audiobooks"]]);
  const cancelled = launch({ install: { role: "worker" }, answers: [0, 1] });
  assert.equal(await cancelled.askRole(), "keep");
  assert.equal(cancelled.switched.length, 0);
});

test("a failed switch says why and asks again on Retry", async () => {
  const l = launch({ answers: [1], switchError: new Error("Could not take down the audiobook-models containers") });
  assert.equal(await l.askRole(), "failed");
  assert.ok(l.shown.some(s => /failed: The role could not be changed: Could not take down/.test(s)));
  assert.equal(l.context.roleAsked, false, "Retry (connect) asks the question again");
});

// The launch question is asked before the first window is shown. On Wayland a
// dialog's parent is exported to it, and exporting a window not on screen yet
// killed the AppImage on every start (2026-10-13). A dialog gets its parent
// only while that window is visible.
test("dialogs attach to a parent window only while it is on screen", async () => {
  const source = fs.readFileSync(path.join(__dirname, "../src/main.js"), "utf8");
  assert.equal((source.match(/dialog\.show(MessageBox|OpenDialog)\(/g) || []).length, 4,
    "every dialog goes through messageBox / openDialog");
  const pick = name => { const start = source.indexOf(`function ${name}(`); return source.slice(start, source.indexOf("\n}\n", start) + 3); };
  const calls = [];
  const dialog = { showMessageBox: (...a) => calls.push(["box", a.length]), showOpenDialog: (...a) => calls.push(["open", a.length]) };
  const fns = vm.runInNewContext(`${pick("onScreen")}${pick("messageBox")}${pick("openDialog")}({ messageBox, openDialog })`, { dialog });
  const window = visible => ({ isDestroyed: () => false, isVisible: () => visible });
  fns.messageBox(window(false), {});
  fns.messageBox(window(true), {});
  fns.openDialog(null, {});
  fns.openDialog(window(true), {});
  assert.deepEqual(calls, [["box", 1], ["box", 2], ["open", 1], ["open", 2]]);
});

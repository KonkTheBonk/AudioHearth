"use strict";
// Only synthetic manifests, temporary state/books and stubbed engines/models.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");
const { Wizard } = require("../src/install/wizard");
const compose = require("../src/install/compose");
const deploy = require("../src/install/deploy");
const models = require("../src/install/models");
const smoke = require("../src/install/smoke");
const updates = require("../src/install/update");
const storage = require("../src/install/storage");
const engineCheck = require("../src/install/engine");

const images = release => ({ release, app_version: "0.3.5", models: [], images: [
  { kind: "studio", ref: "localhost/studio:old" },
  { kind: "llm", vendor: "nvidia", ref: "localhost/llm:old" },
  { kind: "qwen", vendor: "nvidia", ref: "localhost/qwen:old" },
  { kind: "seed-vc", vendor: "nvidia", ref: "localhost/vc:old" },
  { kind: "breeze", vendor: "nvidia", ref: "localhost/breeze:old" },
] });
const replace = (release, kind) => ({ ...images(release), images: images(release).images.map(i => i.kind === kind ? { ...i, ref: `localhost/${kind}:${release}` } : i) });

function fixture(t, { kind = "breeze", role = "studio", next = replace("0.3.6", kind) } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "update-recovery-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const installDir = path.join(root, "install"), booksDir = path.join(root, "books");
  fs.mkdirSync(booksDir);
  const progressFile = path.join(root, "setup.json"), installFile = path.join(root, "install.json");
  const old = new Wizard({ images: images("0.3.5"), progressFile, installFile, appVersion: "0.3.5" });
  // A worker's servers serve its mirror (servedDir); here the same fixture folder.
  old.save({ step: "done", role, engine: "podman", installDir, booksDir, mirrorDir: role === "worker" ? booksDir : undefined,
    cards: [{ id: "nvidia0", vendor: "nvidia", index: 0, vram_mib: 16384, label: "Fixture GPU" }],
    selection: { nvidia0: ["llm", "tts", "seed_vc", "breeze"] } });
  // Avoid even host controller-directory discovery in fixture render plans.
  const plan = wizard => ({ role, token: role === "worker" ? "fixture_token_12345678901234567890" : null,
    engine: "podman", uid: 1000, gid: 1000, gpuGroups: [], booksDir, controllerDir: path.join(root, "controller"),
    images: wizard.images, cards: wizard.chosenCards() });
  old.plan = () => plan(old);
  const rendered = compose.render(old.plan());
  deploy.writeInstall(installDir, rendered);
  old.save({ token: plan(old).token, rendered: { ...rendered, services: JSON.parse(rendered.files["state/cards.json"]).services } });
  old.finish();
  const load = (manifest = next) => {
    const w = new Wizard({ images: manifest, progressFile, installFile, appVersion: "0.3.5" });
    w.plan = () => plan(w);
    return w;
  };
  const calls = [];
  // Any accidentally unstubbed engine/model function fails closed.
  for (const name of Object.keys(deploy).filter(n => typeof deploy[n] === "function" && !["writeInstall", "mergeEndpoints", "parsePullLine"].includes(n))) {
    t.mock.method(deploy, name, async () => { throw new Error(`Unstubbed deploy.${name}`); });
  }
  t.mock.method(deploy, "pull", async (engine, ref) => { calls.push(["pull", ref]); return { ok: true }; });
  t.mock.method(deploy, "composeDown", async () => { calls.push(["down"]); return { code: 0 }; });
  t.mock.method(deploy, "ensureNetwork", async () => { calls.push(["network"]); });
  t.mock.method(deploy, "composeUp", async (engine, project, file, services) => { calls.push(["up", [...services]]); });
  t.mock.method(deploy, "waitHealthy", async ports => { calls.push(["health", Object.keys(ports)]); return { ok: true }; });
  t.mock.method(deploy, "getJson", async () => { calls.push(["ping"]); return { status: 200, body: { app: "audiobook-worker" } }; });
  t.mock.method(models, "download", async options => { assert.equal(options.modelsDir, path.join(installDir, "models")); calls.push(["models"]); return { ok: true }; });
  t.mock.method(engineCheck, "cdiProblem", () => null);      // never this host's own driver list
  // The update's space check (H4): sufficient unless a test says otherwise.
  const capacity = { status: "sufficient", messages: [], disks: [], unknown: [], lanes: [] };
  t.mock.method(storage, "preflight", async () => { calls.push(["storage"]); return capacity; });
  t.mock.method(smoke, "run", async options => {
    assert.equal(options.booksDir, booksDir);
    calls.push(["smoke", options.services.map(c => c.service)]);
    return { ok: true, results: options.services.map(c => ({ service: c.service, ok: true })) };
  });
  const callbacks = {
    startStudio: async () => { calls.push(["studio"]); },
    startWorker: async () => { calls.push(["worker"]); },
  };
  return { root, installDir, progressFile, installFile, load, calls, callbacks, next,
    install: () => JSON.parse(fs.readFileSync(installFile, "utf8")),
    pending: () => JSON.parse(fs.readFileSync(progressFile, "utf8")).updatePending };
}

for (const failure of ["pull", "models", "files", "network", "start", "health", "smoke"]) {
  test(`retry after ${failure} failure retains intended services and checks after restart`, async t => {
    const f = fixture(t);
    const w = f.load();
    const injection = {
      pull: [deploy, "pull", async () => ({ ok: false, output: "injected pull" })],
      models: [models, "download", async () => ({ ok: false, failed: ["injected models"] })],
      files: [deploy, "writeInstall", dir => { fs.writeFileSync(path.join(dir, "compose.yaml"), compose.render(w.plan()).files["compose.yaml"]); throw new Error("injected partial files"); }],
      network: [deploy, "ensureNetwork", async () => { throw new Error("injected network"); }],
      start: [deploy, "composeUp", async () => { throw new Error("injected start"); }],
      health: [deploy, "waitHealthy", async () => ({ ok: false, unhealthy: ["breeze-tts-nvidia0"] })],
      smoke: [smoke, "run", async () => ({ ok: false, results: [{ service: "breeze-tts-nvidia0", ok: false, detail: "injected smoke" }] })],
    }[failure];
    const stub = t.mock.method(...injection);
    await assert.rejects(w.update(f.callbacks));
    assert.equal(f.install().release, "0.3.5");
    assert.equal(f.pending().verified, false);
    assert.deepEqual(f.pending().services, ["breeze-tts-nvidia0"]);
    assert.throws(() => w.stamp(), /not passed/);
    stub.mock.restore();
    f.calls.length = 0;
    // New Wizard is a desktop restart; the channel has advanced meanwhile.
    const retry = f.load(replace("0.3.7", "llm"));
    assert.equal(retry.images.release, "0.3.6", "retry stays on the frozen attempted release");
    const result = await retry.update(f.callbacks);
    assert.deepEqual(result.services, ["breeze-tts-nvidia0"]);
    assert.ok(f.calls.some(c => c[0] === "up" && c[1].includes("breeze-tts-nvidia0")));
    assert.ok(f.calls.some(c => c[0] === "health" && c[1].includes("breeze-tts-nvidia0")));
    assert.ok(f.calls.some(c => c[0] === "smoke" && c[1].includes("breeze-tts-nvidia0")));
    retry.stamp();
    assert.equal(f.install().release, "0.3.6");
    assert.equal(f.pending(), null);
    f.calls.length = 0;
    await f.load().update(f.callbacks);
    assert.equal(f.calls.filter(c => c[0] === "up" || c[0] === "smoke" || c[0] === "down").length, 0, "successful unchanged retry does not recreate healthy services");
  });
}

test("Studio-only failure never stamps success and retries the overwritten Studio file", async t => {
  const f = fixture(t, { kind: "studio" });
  const w = f.load();
  await assert.rejects(w.update({ startStudio: async () => { throw new Error("Studio readiness failed"); } }), /readiness failed/);
  assert.equal(f.install().release, "0.3.5");
  assert.equal(f.pending().studio, true);
  assert.deepEqual(updates.changes(compose.render(w.plan()), f.installDir).services, { "compose.yaml": [], "compose.studio.yaml": [] });
  f.calls.length = 0;
  const retry = f.load();
  await retry.update(f.callbacks);
  assert.ok(f.calls.some(c => c[0] === "down"));
  assert.ok(f.calls.some(c => c[0] === "studio"));
  assert.equal(f.calls.filter(c => c[0] === "up" || c[0] === "smoke").length, 0);
  retry.stamp();
  assert.equal(f.install().release, "0.3.6");
});

test("an install from before the rename has its audiobook-studio container replaced by audiohearth", async t => {
  const f = fixture(t, { kind: "llm" });
  // What 0.4.19 and older wrote: project and container "audiobook-studio".
  const studioFile = path.join(f.installDir, "compose.studio.yaml");
  fs.writeFileSync(studioFile, fs.readFileSync(studioFile, "utf8").replaceAll('"audiohearth"', '"audiobook-studio"'));
  const state = JSON.parse(fs.readFileSync(f.progressFile, "utf8"));
  state.rendered.studioProject = compose.LEGACY_STUDIO_PROJECT;
  fs.writeFileSync(f.progressFile, JSON.stringify(state));
  fs.writeFileSync(f.installFile, JSON.stringify({ ...f.install(), studioProject: compose.LEGACY_STUDIO_PROJECT }));
  const downs = [];
  t.mock.method(deploy, "composeDown", async (engine, project) => { downs.push(project); return { code: 0 }; });
  let started = null;
  const w = f.load();
  // The release changes only a model image: the rename alone recreates the web app.
  await w.update({ ...f.callbacks, startStudio: async rendered => { started = rendered.studioProject; } });
  assert.deepEqual(downs, ["audiobook-studio"], "the old project is taken down by its own name, freeing port 8000");
  assert.equal(started, "audiohearth");
  assert.match(fs.readFileSync(studioFile, "utf8"), /container_name: "audiohearth"/);
  w.stamp();
  assert.equal(f.install().studioProject, "audiohearth", "the app starts the new container from now on");
  // The next update takes the new project down by its new name.
  downs.length = 0;
  await f.load(replace("0.3.7", "studio")).update({ ...f.callbacks, startStudio: async () => {} });
  assert.deepEqual(downs, ["audiohearth"]);
});

for (const ownership of ["setup record", "install record", "Compose file"]) {
  test(`rerunning setup cleans up the legacy project from its ${ownership}`, async t => {
    const f = fixture(t);
    const studioFile = path.join(f.installDir, "compose.studio.yaml");
    fs.writeFileSync(studioFile, fs.readFileSync(studioFile, "utf8").replaceAll('"audiohearth"', '"audiobook-studio"'));
    const before = fs.readFileSync(studioFile, "utf8");
    const state = JSON.parse(fs.readFileSync(f.progressFile, "utf8"));
    state.rendered.studioProject = ownership === "setup record" ? "audiobook-studio" : null;
    fs.writeFileSync(f.progressFile, JSON.stringify(state));
    fs.writeFileSync(f.installFile, JSON.stringify({ ...f.install(), studioProject: ownership === "Compose file" ? null : "audiobook-studio" }));
    const removed = [];
    t.mock.method(deploy, "composeDown", async (engine, project) => { removed.push(project); return { code: 0 }; });
    t.mock.method(deploy, "writeInstall", (dir, rendered) => {
      assert.equal(rendered.studioProject, "audiohearth");
      throw new Error("fixture stops before writing the replacement");
    });
    await assert.rejects(f.load().install(), /fixture stops/);
    assert.deepEqual(removed, ["audiobook-studio"]);
    assert.equal(fs.readFileSync(studioFile, "utf8"), before);
  });
}

test("setup cleanup failure or unknown ownership leaves existing Compose files intact", async t => {
  const f = fixture(t);
  const studioFile = path.join(f.installDir, "compose.studio.yaml");
  const before = fs.readFileSync(studioFile, "utf8");
  const write = t.mock.method(deploy, "writeInstall", () => { throw new Error("must not write"); });
  const down = t.mock.method(deploy, "composeDown", async () => ({ code: 1, out: "fixture refused cleanup" }));
  await assert.rejects(f.load().install(), /Could not remove.*[\s\S]*fixture refused cleanup/);
  assert.equal(fs.readFileSync(studioFile, "utf8"), before);
  assert.equal(write.mock.calls.length, 0);
  const state = JSON.parse(fs.readFileSync(f.progressFile, "utf8"));
  state.rendered.studioProject = null;
  fs.writeFileSync(f.progressFile, JSON.stringify(state));
  fs.writeFileSync(f.installFile, JSON.stringify({ ...f.install(), studioProject: null }));
  fs.writeFileSync(studioFile, "services: {}\n");
  const count = down.mock.calls.length;
  await assert.rejects(f.load().install(), /Cannot determine the previous/);
  assert.equal(down.mock.calls.length, count);
  assert.equal(write.mock.calls.length, 0);
});

test("Studio requires an ownership-aware start callback before stamp", async t => {
  const f = fixture(t);
  const w = f.load();
  await assert.rejects(w.update(), /desktop to start and check Studio/);
  assert.throws(() => w.stamp(), /not passed/);
});

test("worker-role update checks the recreated agent and authenticated desktop readiness before stamp", async t => {
  const f = fixture(t, { kind: "studio", role: "worker" });
  const w = f.load();
  await assert.rejects(w.update({ startWorker: async () => { throw new Error("worker auth failed"); } }), /worker auth failed/);
  assert.deepEqual(f.pending().services, ["worker-agent"]);
  assert.equal(f.install().release, "0.3.5");
  f.calls.length = 0;
  const retry = f.load();
  await retry.update(f.callbacks);
  assert.ok(f.calls.some(c => c[0] === "up" && c[1].includes("worker-agent")));
  assert.ok(f.calls.some(c => c[0] === "ping"));
  assert.ok(f.calls.some(c => c[0] === "worker"));
  assert.equal(f.calls.filter(c => c[0] === "studio" || c[0] === "down").length, 0);
  retry.stamp();
  assert.equal(f.install().release, "0.3.6");
});

test("worker ping failure remains retryable after configuration write", async t => {
  const f = fixture(t, { kind: "studio", role: "worker" });
  const wait = t.mock.method(updates, "waitEndpoint", async () => { throw new Error("agent timeout"); });
  const w = f.load();
  await assert.rejects(w.update(f.callbacks), /agent timeout/);
  assert.equal(f.pending().stage, "health");
  assert.equal(f.install().release, "0.3.5");
  wait.mock.restore();
  const retry = f.load();
  await retry.update(f.callbacks);
  retry.stamp();
});

test("disabled services, remote endpoints, config and custom active presets survive update/retry", async t => {
  const f = fixture(t, { kind: "llm" });
  const endpointFile = path.join(f.installDir, "state/endpoints.json");
  const endpoints = JSON.parse(fs.readFileSync(endpointFile));
  endpoints.llm.backends[0].enabled = false;
  endpoints.llm.backends.push({ base_url: "http://fixture.invalid:8700/s/llm-amd0/v1", enabled: true, label: "remote fixture" });
  fs.writeFileSync(endpointFile, JSON.stringify(endpoints));
  const configFile = path.join(f.installDir, "state/config.json");
  fs.writeFileSync(configFile, JSON.stringify({ ...JSON.parse(fs.readFileSync(configFile)), fixture_setting: 7 }));
  const custom = path.join(f.installDir, "llm/custom/fixture.ini");
  fs.writeFileSync(custom, "fixture preset\n");
  const active = path.join(f.installDir, "llm/active-nvidia0.ini");
  fs.unlinkSync(active);
  fs.symlinkSync("custom/fixture.ini", active);
  const w = f.load();
  await assert.rejects(w.update({ startStudio: async () => { throw new Error("retry fixture"); } }));
  const retry = f.load();
  await retry.update(f.callbacks);
  retry.stamp();
  assert.equal(f.calls.filter(c => c[0] === "up" || c[0] === "smoke").length, 0);
  const after = JSON.parse(fs.readFileSync(endpointFile));
  assert.equal(after.llm.backends[0].enabled, false);
  assert.equal(after.llm.backends[1].label, "remote fixture");
  assert.equal(JSON.parse(fs.readFileSync(configFile)).fixture_setting, 7);
  assert.equal(fs.readlinkSync(active), "custom/fixture.ini");
  assert.equal(fs.readFileSync(custom, "utf8"), "fixture preset\n");
});

test("worker off list is preserved without reviving the changed disabled server", async t => {
  const f = fixture(t, { role: "worker" });
  fs.writeFileSync(path.join(f.installDir, "state/services.json"), JSON.stringify({ off: ["breeze-tts-nvidia0"] }));
  const w = f.load();
  await w.update(f.callbacks);
  w.stamp();
  assert.equal(f.calls.filter(c => c[0] === "up" || c[0] === "smoke").length, 0);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(f.installDir, "state/services.json"))).off, ["breeze-tts-nvidia0"]);
});

test("a custom preset change alone does not recreate its LLM", async t => {
  const f = fixture(t, { next: images("0.3.6") });
  const active = path.join(f.installDir, "llm/active-nvidia0.ini");
  fs.writeFileSync(path.join(f.installDir, "llm/custom/fixture.ini"), "fixture");
  fs.unlinkSync(active);
  fs.symlinkSync("custom/fixture.ini", active);
  fs.writeFileSync(path.join(f.installDir, "llm/presets-nvidia0.ini"), "old default");
  const w = f.load();
  await w.update(f.callbacks);
  assert.equal(f.calls.filter(c => c[0] === "up").length, 0);
});

test("changed default preset recreates and smoke-checks its active LLM", async t => {
  const f = fixture(t, { next: images("0.3.6") });
  fs.writeFileSync(path.join(f.installDir, "llm/presets-nvidia0.ini"), "old default");
  await f.load().update(f.callbacks);
  assert.ok(f.calls.some(c => c[0] === "up" && c[1].includes("llm-nvidia0")));
});

test("legacy unjournaled failure with already-updated files is conservatively verified once", async t => {
  const f = fixture(t);
  const w = f.load();
  delete w.state.appliedImages; // progress from a pre-journal application
  deploy.writeInstall(f.installDir, compose.render(w.plan()));
  const result = await w.update(f.callbacks);
  assert.deepEqual(new Set(result.services), new Set(["llm-nvidia0", "qwen3-tts-nvidia0", "seed-vc-nvidia0", "breeze-tts-nvidia0"]));
  assert.equal(result.studio, true);
  w.stamp();
  f.calls.length = 0;
  await f.load().update(f.callbacks);
  assert.equal(f.calls.filter(c => c[0] === "up").length, 0);
});

test("failed Studio removal does not write or stamp the target", async t => {
  const f = fixture(t, { kind: "studio" });
  t.mock.method(deploy, "composeDown", async () => ({ code: 125, out: "injected removal error" }));
  await assert.rejects(f.load().update(f.callbacks), /removal error/);
  assert.equal(f.install().release, "0.3.5");
  assert.match(fs.readFileSync(path.join(f.installDir, "compose.studio.yaml"), "utf8"), /localhost\/studio:old/);
});

test("persisted verified marker alone cannot stamp after restart", async t => {
  const f = fixture(t);
  await f.load().update(f.callbacks);
  assert.equal(f.pending().verified, true);
  const retry = f.load();
  assert.throws(() => retry.stamp(), /not passed/);
  await retry.update(f.callbacks);
  retry.stamp();
});

test("corrupt disabled-service state fails closed instead of starting disabled models", async t => {
  const f = fixture(t);
  fs.writeFileSync(path.join(f.installDir, "state/services.json"), "{bad");
  await assert.rejects(f.load().update(f.callbacks), /Could not read state\/services/);
  assert.equal(f.install().release, "0.3.5");
  assert.deepEqual(f.calls, [["storage"]], "only the read-only space check ran");
});

test("seed-vc-only update supplies its Qwen smoke dependency without recreating Qwen", async t => {
  const f = fixture(t, { kind: "seed-vc" });
  await f.load().update(f.callbacks);
  assert.ok(f.calls.some(c => c[0] === "smoke" && c[1].includes("qwen3-tts-nvidia0")));
  assert.deepEqual(f.calls.find(c => c[0] === "up")[1], ["seed-vc-nvidia0"]);
});

test("readiness helper retries briefly and rejects a timeout", async () => {
  let n = 0;
  const result = await updates.waitEndpoint(async () => ++n, r => r === 2, "unready", { timeoutMs: 100, sleep: async () => {} });
  assert.equal(result, 2);
  await assert.rejects(updates.waitEndpoint(async () => null, () => false, "unready", { timeoutMs: 0 }), /unready/);
});

// Run actual main-process functions with fake Electron globals/dependencies;
// do not import Electron or execute top-level app launch/container operations.
function mainFunction(name, context) {
  const source = fs.readFileSync(path.join(__dirname, "../src/main.js"), "utf8");
  const start = source.indexOf(`async function ${name}(`);
  assert.notEqual(start, -1);
  const end = source.indexOf("\n}\n", start) + 3;
  return vm.runInNewContext(source.slice(start, end) + `\n${name}`, context);
}

test("desktop update orchestration passes runtime checks before stamp and reports failure truthfully", async () => {
  const calls = [];
  const install = { role: "studio" };
  const context = { readInstall: () => install, server: null, attached: false, workerInstall: null,
    wizard: null, getWizard: () => ({ images: images("0.3.6"), update: async options => {
      calls.push("update"); await options.startStudio(); return { services: [], studio: true };
    }, stamp: () => calls.push("stamp") }), releaseName: x => x.release, showShell: () => {},
    updateLine: () => "", startUpdatedStudio: async () => { calls.push("ready"); },
    connect: async () => calls.push("connect"), ask: async () => calls.push("success"),
    failed: () => calls.push("failed") };
  await mainFunction("doRunUpdate", context)();
  assert.deepEqual(calls, ["update", "ready", "stamp", "connect", "success"]);
  calls.length = 0;
  context.startUpdatedStudio = async () => { throw new Error("injected Studio startup"); };
  await mainFunction("doRunUpdate", context)();
  assert.deepEqual(calls, ["update", "failed"]);
});

test("Studio orchestration rejects a failed model-server start but not a warning", async () => {
  // A warning means the servers run, just not quite as the project's setup
  // asks (2026-10-13: a worker computer that was off). Failing the update on
  // it made one that could never finish while that worker stayed off; the
  // normal start screen shows the warning after the update instead.
  const context = identity => ({ server: null, newServer: () => ({ start: async () => {}, waitReady: async () => ({}) }),
    ensureController: async () => {}, updates, backend: { PORT: 8000, sleep: async () => {},
      probe: async () => ({ state: "studio", identity }) } });
  await assert.rejects(mainFunction("startUpdatedStudio", context({ stack_error: "injected model startup error" }))({}),
    /model startup error/);
  await mainFunction("startUpdatedStudio", context({ stack_warning: "a worker is offline" }))({});
});

test("pending update check offers local retry before any registry fetch", async () => {
  let retries = 0;
  const context = { readInstall: () => ({}), pendingUpdate: () => ({ version: 1 }), ask: async () => 0,
    runUpdate: async () => { retries++; }, updates: { fetchRelease: async () => { throw new Error("must not contact channel"); } } };
  const result = await mainFunction("doCheck", context)({});
  assert.equal(result.state, "incomplete");
  assert.equal(retries, 1);
});


test("model-only release recreates and smoke-checks its consuming backend", async t => {
  const next = { ...images("0.3.6"), models: [{ id: "fixture", backends: ["breeze"], target: "fixture", layout: "local-dir",
    repo: "fixture/model", revision: "a".repeat(40), files: [] }] };
  const f = fixture(t, { next });
  const w = f.load();
  await w.update(f.callbacks);
  assert.deepEqual(f.calls.find(c => c[0] === "up")[1], ["breeze-tts-nvidia0"]);
  assert.ok(f.calls.some(c => c[0] === "smoke" && c[1].includes("breeze-tts-nvidia0")));
  w.stamp();
  assert.deepEqual(f.load().state.appliedImages.models, next.models);
});

test("unsupported journal schema fails without engine operations", async t => {
  const f = fixture(t);
  const w = f.load();
  w.save({ updatePending: { version: 999 } });
  await assert.rejects(f.load().update(f.callbacks), /not supported/);
  assert.equal(f.calls.length, 0);
});

test("restart offers an incomplete container-only update with the same app version", async () => {
  let offered = false, retried = false;
  const context = { updateOffered: false, continuingUpdate: false, process: { env: {} }, app: { getVersion: () => "0.3.5" },
    readInstall: () => ({ app_version: "0.3.5" }), pendingUpdate: () => ({ images: images("0.3.6") }), updates,
    releaseName: x => x.release, ask: async options => { offered = /did not finish/.test(options.message); return 0; },
    runUpdate: async () => { retried = true; } };
  await mainFunction("offerUpdate", context)();
  assert.equal(offered, true);
  assert.equal(retried, true);
});

test("desktop worker update propagates startup failures before stamp", async () => {
  let stamped = false, failed = false;
  const context = { readInstall: () => ({ role: "worker" }), server: null, attached: false, workerInstall: null,
    wizard: null, getWizard: () => ({ images: images("0.3.6"), update: async options => {
      await options.startWorker(); return { services: [], studio: false };
    }, stamp: () => { stamped = true; } }), releaseName: x => x.release, showShell: () => {}, updateLine: () => "",
    ensureController: async () => {}, startWorker: async (install, options) => {
      assert.equal(options.forUpdate, true); throw new Error("injected worker startup");
    }, failed: () => { failed = true; } };
  await mainFunction("doRunUpdate", context)();
  assert.equal(stamped, false);
  assert.equal(failed, true);
});


test("worker startup cannot reuse a stale status or swallow an update failure", async () => {
  let now = 0;
  const context = { workerInstall: null, workerStatus: { app: "audiobook-worker", stale: true }, showShell: () => {},
    ensureController: async () => {}, deploy: { ensureNetwork: async () => {} },
    fs: { readFileSync: () => '{"off": []}' }, path, updates: { serviceBlocks: () => ({ "worker-agent": "" }) },
    backend: { run: async () => ({ code: 0 }), sleep: async () => {} },
    workerFetchStatus: async () => null, Date: { now: () => { now += 120001; return now; } } };
  await assert.rejects(mainFunction("startWorker", context)({ engine: "podman", compose: "fixture.yaml", installDir: "/tmp/fixture", agentPort: 8700 },
    { forUpdate: true }), /worker agent did not answer/);
  assert.equal(context.workerStatus, null);
});

test("an update that cannot fit fails before the journal, pulls or file writes", async t => {
  const f = fixture(t);
  storage.preflight.mock.mockImplementation(async () => {
    f.calls.push(["storage"]);
    return { status: "insufficient", messages: ["Engine images (/var/lib/containers) share a disk with 1.0 GB free; estimated additional requirement is 9.0 GB."],
      disks: [], unknown: [], lanes: [] };
  });
  const w = f.load();
  await assert.rejects(w.update(f.callbacks), err => err.storage && /Not enough disk space[\s\S]*1\.0 GB free/.test(err.message));
  assert.deepEqual(f.calls, [["storage"]], "nothing ran after the check");
  assert.equal(f.pending(), undefined, "no journal: there is nothing to resume");
  assert.equal(f.install().release, "0.3.5");
  assert.throws(() => w.stamp(), /has not passed/);
});

test("the space check runs first on every attempt, and unknown capacity continues with a note", async t => {
  const f = fixture(t);
  storage.preflight.mock.mockImplementation(async () => {
    f.calls.push(["storage"]);
    return { status: "unknown", messages: [], disks: [], unknown: [{ label: "Engine images" }], lanes: [] };
  });
  const notes = [];
  const w = f.load();
  await w.update({ ...f.callbacks, onProgress: p => notes.push(p) });
  assert.deepEqual(f.calls[0], ["storage"]);
  assert.ok(notes.some(p => p.phase === "storage" && /could not be measured/.test(p.message)), notes);
  w.stamp();
  assert.equal(f.install().release, "0.3.6");
});

test("a stale NVIDIA driver list stops an update and a setup before anything is changed", async t => {
  const f = fixture(t);
  const stale = { id: "nvidia-cdi-stale", title: "Out of date", detail: "Missing: /usr/lib64/x.", commands: ["sudo fix"], help: null };
  const asked = t.mock.method(engineCheck, "cdiProblem", cards => (cards.length ? stale : null));
  await assert.rejects(f.load().update(f.callbacks), /Out of date[\s\S]*sudo fix/);
  assert.deepEqual(f.calls.filter(c => c[0] !== "storage"), []);
  assert.ok(!f.pending(), "no unfinished update is recorded");
  const view = await f.load().install();
  assert.equal(view.step, "engine");
  assert.deepEqual(view.engineCheck.problems, [stale]);
  assert.deepEqual(f.calls.filter(c => c[0] !== "storage"), []);
  // An update of the web app alone recreates no server on the card: it goes on.
  asked.mock.resetCalls();
  await f.load(replace("0.3.6", "studio")).update(f.callbacks);
  assert.ok(f.calls.some(c => c[0] === "studio"));
});

test("a finished setup reopened and left, or closed, is the finished setup again", async t => {
  const f = fixture(t);
  const saved = () => { const s = JSON.parse(fs.readFileSync(f.progressFile, "utf8")); return JSON.parse(JSON.stringify(s)); };
  const w = f.load(images("0.3.5"));
  w.save({ installError: null });
  const before = saved();
  assert.equal(w.reopen().step, "install");
  w.back("hardware");
  w.save({ selection: { nvidia0: ["tts"] } });
  assert.throws(() => w.finish(), /not finished/);
  // The model list is for what is installed, and a repair ends back at Install.
  assert.equal(w.openModels().step, "models");
  assert.deepEqual(w.kinds(), ["llm", "tts", "seed_vc", "breeze"]);
  const repaired = await w.downloadModels({ forceVerify: true });
  assert.equal(repaired.step, "install");
  assert.equal(repaired.modelsVerified, true);
  w.save({ selection: { nvidia0: ["tts"] } });
  // Closed instead of left: the next launch reads the finished setup.
  const relaunched = f.load(images("0.3.5"));
  assert.equal(relaunched.state.step, "done");
  assert.deepEqual(relaunched.state.selection, before.selection);
  w.leave();
  const after = saved(); delete after.modelsVerified;
  assert.deepEqual(after, before);
  assert.throws(() => w.leave(), /install first/);
});

test("once Install changes something there is no old setup to go back to", async t => {
  const f = fixture(t);
  const w = f.load(images("0.3.5"));
  w.reopen();
  t.mock.method(deploy, "pull", async () => ({ ok: false, output: "fixture" }));
  const view = await w.install();
  assert.match(view.installError, /Could not download/);
  assert.equal(view.before, null);
  assert.equal(f.load(images("0.3.5")).state.step, "install");
});

"use strict";
// Temporary wizard state, synthetic manifest, stubbed storage/model calls.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");
const { Wizard } = require("../src/install/wizard");
const storage = require("../src/install/storage");
const models = require("../src/install/models");
const compose = require("../src/install/compose");

const digest = n => `example.invalid/image@sha256:${String(n).repeat(64)}`;
const manifest = { images: [{ kind: "studio", ref: digest(1), size: 100 },
  { kind: "llm", vendor: "nvidia", ref: digest(2), size: 200 }],
models: [{ id: "fixture", backends: ["llm"], target: "fixture", layout: "local-dir", repo: "fixture/model", revision: "pin",
  files: [{ path: "tiny.bin", size: 10, sha256: "a".repeat(64) }] }] };
const report = (status = "sufficient") => ({ checkedAt: "fixture", status, lanes: [], disks: [], unknown: [],
  messages: status === "insufficient" ? ["Engine images (/image-disk) lack space."] : [], assumptions: "fixture estimate" });

function wizard(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "h4-wizard-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const w = new Wizard({ images: manifest, progressFile: path.join(dir, "setup.json"), installFile: path.join(dir, "install.json"), appVersion: "test" });
  w.state = { step: "folders", engine: "podman", cards: [{ id: "n0", vendor: "nvidia" }], selection: { n0: ["llm"] } };
  return { w, dir, installDir: path.join(dir, "install"), booksDir: path.join(dir, "books") };
}
function stub(t, object, key, replacement) {
  const original = object[key]; object[key] = replacement;
  t.after(() => { object[key] = original; });
}

test("folder preflight uses actual models path and selected image digests and persists disk failure", async t => {
  const { w, installDir, booksDir } = wizard(t);
  stub(t, storage, "preflight", async opts => {
    assert.equal(opts.installDir, installDir); assert.equal(opts.booksDir, booksDir);
    assert.equal(opts.files[0].dest, path.join(installDir, "models/fixture/tiny.bin"));
    assert.deepEqual(opts.images.map(i => i.ref), [digest(1), digest(2)]);
    return report("insufficient");
  });
  const view = await w.folders({ installDir, booksDir });
  assert.equal(view.step, "folders"); assert.equal(view.storage.status, "insufficient");
  assert.match(view.foldersError, /image-disk/);
  const reloaded = new Wizard({ images: manifest, progressFile: w.progressFile, installFile: w.installFile, appVersion: "test" });
  assert.equal(reloaded.view().storage.status, "insufficient");
});

test("Check space stays on folders and unknown capacity is preserved when continuing", async t => {
  const { w, installDir, booksDir } = wizard(t);
  stub(t, storage, "preflight", async () => report("unknown"));
  assert.equal((await w.folders({ installDir, booksDir, advance: false })).step, "folders");
  const view = await w.folders({ installDir, booksDir });
  assert.equal(view.step, "install"); assert.equal(view.storage.status, "unknown");
});

test("worker project reserve follows its mirror in the install directory", async t => {
  const { w, installDir } = wizard(t); w.state.role = "worker";
  stub(t, storage, "preflight", async opts => {
    assert.equal(opts.worker, true); assert.equal(opts.booksDir, path.join(installDir, "mirror"));
    return report();
  });
  // Every install can also make audiobooks, so a worker keeps a Books folder of
  // its own; the space check measures the mirror its servers serve.
  const books = path.join(path.dirname(installDir), "worker-books");
  const view = await w.folders({ installDir, booksDir: books });
  assert.equal(view.mirrorDir, path.join(installDir, "mirror"));
  assert.equal(view.booksDir, books);
});

test("install retry refreshes space and refuses before compose/token/container mutations", async t => {
  const { w, installDir, booksDir } = wizard(t);
  Object.assign(w.state, { installDir, booksDir, step: "install", storage: report() });
  stub(t, w, "storagePreflight", async () => report("insufficient"));
  stub(t, compose, "render", () => { assert.fail("compose must not render after capacity rejection"); });
  const view = await w.install();
  assert.equal(view.storage.status, "insufficient"); assert.match(view.installError, /image-disk/);
  assert.equal(fs.existsSync(path.join(installDir, "compose.yaml")), false);
});

test("graphical repair forwards explicit forceVerify and retains ordinary download default", async t => {
  const { w, installDir, booksDir } = wizard(t);
  Object.assign(w.state, { installDir, booksDir, step: "models" });
  stub(t, w, "storagePreflight", async () => report());
  const flags = [];
  stub(t, models, "download", async opts => {
    assert.equal(opts.modelsDir, path.join(installDir, "models"));
    assert.ok(opts.signal); flags.push(opts.forceVerify); return { ok: true, failed: [] };
  });
  assert.equal((await w.downloadModels({ forceVerify: true })).step, "check");
  assert.equal(w.abort, null);
  await w.downloadModels();
  assert.deepEqual(flags, [true, false]);
});

test("model repair rejects concurrent calls, supports cancellation and clears guard on failure", async t => {
  const { w, installDir, booksDir } = wizard(t);
  Object.assign(w.state, { installDir, booksDir, step: "models" });
  stub(t, w, "storagePreflight", async () => report());
  let entered;
  const ready = new Promise(resolve => { entered = resolve; });
  stub(t, models, "download", async opts => {
    entered();
    await new Promise((resolve, reject) => opts.signal.addEventListener("abort", () => reject(opts.signal.reason), { once: true }));
  });
  const active = w.downloadModels({ forceVerify: true });
  await ready;
  await assert.rejects(w.downloadModels(), /already running/);
  w.cancel();
  await assert.rejects(active, { name: "AbortError" });
  assert.equal(w.abort, null);
});

test("repair shortage leaves files alone and exposes recoverable models step", async t => {
  const { w, installDir, booksDir } = wizard(t);
  Object.assign(w.state, { installDir, booksDir, step: "models" });
  stub(t, w, "storagePreflight", async () => report("insufficient"));
  stub(t, models, "download", () => { assert.fail("no download after a storage failure"); });
  const view = await w.downloadModels({ forceVerify: true });
  assert.equal(view.step, "models"); assert.match(view.modelsError, /image-disk/); assert.equal(w.abort, null);
});

// A small DOM fixture runs the actual page script. It checks the human action
// reaches the bridge with forceVerify=true, and unknown capacity is displayed.
function page(extra = {}) {
  class Element {
    constructor() { this.events = {}; this.children = []; this.value = ""; this.dataset = {}; this.checked = false;
      this.classList = { toggle() {} }; this.textContent = ""; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    setAttribute() {}
    addEventListener(name, callback) { this.events[name] = callback; }
  }
  const html = fs.readFileSync(path.join(__dirname, "../src/pages/setup.html"), "utf8");
  const nodes = Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  const state = { step: "models", cards: [], selection: {}, steps: ["folders", "install", "models", "check"], licences: [],
    defaults: { installDir: "/fixture/install", booksDir: "/fixture/books" }, sizes: { images: 0, models: 0 },
    storage: { ...report("unknown"), unknown: [{ label: "Engine images", path: null, capacity: { reason: "Remote capacity unknown." },
      detail: "Estimate only.", action: "Check engine storage." }] }, ...extra };
  const calls = [];
  const api = { state: async () => state, onProgress() {}, models: async opts => { calls.push(opts); return state; } };
  const context = vm.createContext({ window: { studioSetup: api }, document: {
    getElementById: id => { assert.ok(nodes[id], `missing element ${id}`); return nodes[id]; },
    createElement: () => new Element(), querySelectorAll: () => [], addEventListener() {},
  }, setTimeout });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../src/pages/setup.js"), "utf8"), context);
  const content = e => typeof e === "string" ? e : e.textContent + e.children.map(content).join(" ");
  return { nodes, calls, content };
}

test("setup page displays unknown capacity and Repair button requests full verification", async () => {
  const { nodes, calls, content } = page();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(content(nodes["storage-models"]), /Some storage capacity is unknown/);
  assert.match(content(nodes["storage-models"]), /sufficient space.*has not been confirmed/);
  nodes.accept.checked = true;
  nodes["models-repair"].events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 1); assert.equal(calls[0].forceVerify, true);
  nodes["models-go"].events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls[1].forceVerify, false);
});

test("each licence links to where it can be read; the last page lists the check's results", async () => {
  const lock = JSON.parse(fs.readFileSync(path.join(__dirname, "../../servers/models.lock.json"), "utf8"));
  const licences = require("../src/install/models").licences(lock, ["llm", "tts", "seed_vc", "breeze"]);
  const links = licences.flatMap(l => l.links);
  assert.ok(links.every(l => /^https:\/\/huggingface\.co\/[^/]+\/[^/]+/.test(l.url) && l.license), JSON.stringify(links));
  assert.match(links.find(l => /Breeze/.test(l.repo)).url, /\/blob\/[0-9a-f]{40}\/LICENSE$/);
  const { nodes, content } = page({ licences, selection: { nvidia0: ["llm", "breeze"] },
    checkResults: [{ service: "llm-nvidia0", ok: true, detail: "answered", seconds: 3 }] });
  await new Promise(resolve => setImmediate(resolve));
  assert.match(content(nodes.licences), /Its own licence.*non-commercial/);
  assert.match(content(nodes["done-results"]), /llm-nvidia0.*ok.*answered \(3 s\)/);
  assert.doesNotMatch(content(nodes["check-what"]), /voice conversion/);
});

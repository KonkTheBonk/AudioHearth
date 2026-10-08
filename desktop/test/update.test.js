"use strict";
// Updates (src/install/update.js): what an update changes on an install, and
// that a re-run keeps what the user set up after setup (workers, on/off).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { render } = require("../src/install/compose");
const { writeInstall, mergeEndpoints } = require("../src/install/deploy");
const { changes, imagesOf, serviceBlocks, olderThan } = require("../src/install/update");

const IMAGES = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "servers", "images.json"), "utf8"));
const plan = (images = IMAGES) => ({
  engine: "podman", booksDir: "/home/tester/Audiobooks", controllerDir: "/run/user/1000/audiobook-studio", images,
  cards: [{ id: "nvidia0", vendor: "nvidia", label: "RTX 3080 Ti Laptop GPU", vram_mib: 16384, index: 0,
    kinds: ["llm", "tts", "seed_vc", "breeze"] }],
});
// The same release with one image replaced: what a release that rebuilt it looks like.
const withNew = (kind, vendor, ref) => ({ ...IMAGES, images: IMAGES.images.map(i =>
  i.kind === kind && (!vendor || i.vendor === vendor) ? { ...i, ref } : i) });
const installed = () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "abs-update-"));
  writeInstall(dir, render(plan()));
  return dir;
};

test("versions compare by number, not as text", () => {
  assert.equal(olderThan("0.2.1", "0.3.0"), true);
  assert.equal(olderThan("0.1.9", "0.1.10"), true);
  assert.equal(olderThan("0.3.0", "0.3.0"), false);
  assert.equal(olderThan(undefined, "0.1.0"), true);
});

test("the compose file's services are read back as written", () => {
  const blocks = serviceBlocks(render(plan()).files["compose.yaml"]);
  assert.deepEqual(Object.keys(blocks), ["llm-nvidia0", "qwen3-tts-nvidia0", "seed-vc-nvidia0", "breeze-tts-nvidia0"]);
  assert.match(blocks["breeze-tts-nvidia0"], /image: "/);
});

test("an install already on the release has nothing to update", () => {
  const dir = installed();
  const c = changes(render(plan()), dir);
  assert.deepEqual(c.services, { "compose.yaml": [], "compose.studio.yaml": [] });
  assert.deepEqual(c.files, []);
});

test("a release that rebuilt the web app changes only the web app", () => {
  const dir = installed();
  const next = render(plan(withNew("studio", null, "docker.io/konkthebonk/audiobook-studio@sha256:" + "a".repeat(64))));
  const c = changes(next, dir);
  assert.deepEqual(c.services, { "compose.yaml": [], "compose.studio.yaml": ["studio"] });
  assert.deepEqual(imagesOf(next, "compose.studio.yaml", ["studio"]), ["docker.io/konkthebonk/audiobook-studio@sha256:" + "a".repeat(64)]);
});

test("a release that rebuilt one server changes that server only", () => {
  const dir = installed();
  const ref = "docker.io/konkthebonk/audiobook-studio@sha256:" + "b".repeat(64);
  const next = render(plan(withNew("breeze", "nvidia", ref)));
  const c = changes(next, dir);
  assert.deepEqual(c.services["compose.yaml"], ["breeze-tts-nvidia0"]);
  assert.deepEqual(imagesOf(next, "compose.yaml", c.services["compose.yaml"]), [ref]);
});

test("a re-run keeps the workers added later and every server's on/off", () => {
  const generated = render(plan()).files["state/endpoints.json"];
  const before = JSON.parse(generated);
  before.breeze.backends[0].enabled = false;                       // switched off in TTS Setup
  before.breeze.backends.push({ base_url: "http://192.168.50.128:8700/s/breeze-tts-amd0", enabled: true, label: "worker" });
  const merged = JSON.parse(mergeEndpoints(JSON.stringify(before), generated));
  assert.deepEqual(merged.breeze.backends.map(b => [b.base_url, b.enabled]), [
    ["http://breeze-tts-nvidia0:7860", false], ["http://192.168.50.128:8700/s/breeze-tts-amd0", true]]);
  // And through writeInstall, as an update runs it.
  const dir = installed();
  fs.writeFileSync(path.join(dir, "state/endpoints.json"), JSON.stringify(before));
  writeInstall(dir, render(plan()));
  const after = JSON.parse(fs.readFileSync(path.join(dir, "state/endpoints.json"), "utf8"));
  assert.equal(after.breeze.backends.length, 2, "the worker is still there");
});

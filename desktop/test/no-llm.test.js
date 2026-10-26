"use strict";
// A computer whose cards cannot hold the LLM still sets up (#25): the text
// steps then use a worker's LLM. One that could run it must choose it.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { Wizard } = require("../src/install/wizard");

function wizard(t, cards) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "no-llm-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const w = new Wizard({ images: { release: "0", app_version: "0", models: [], images: [] },
    progressFile: path.join(root, "setup.json"), installFile: path.join(root, "install.json"), appVersion: "0" });
  w.save({ cards });
  return w;
}

const cap = ok => ({ ok, reason: ok ? null : "LLM needs about 10 GB of video memory; this card has 8.0 GB." });
const small = { id: "nvidia0", vendor: "nvidia", vram_mib: 8192, capabilities: { llm: cap(false), breeze: cap(true), tts: cap(true), seed_vc: cap(true) } };
const big = { id: "amd0", vendor: "amd", vram_mib: 32624, capabilities: { llm: cap(true), breeze: cap(true), tts: cap(true), seed_vc: cap(true) } };

test("no card can run the LLM: setup goes on without one", t => {
  const w = wizard(t, [small]);
  assert.equal(w.llmPossible(), false);
  const v = w.choose({ nvidia0: ["breeze"] });
  assert.deepEqual(v.selection, { nvidia0: ["breeze"] });
});

test("a card could run the LLM: it must be chosen", t => {
  const w = wizard(t, [small, big]);
  assert.equal(w.llmPossible(), true);
  assert.throws(() => w.choose({ nvidia0: ["breeze"], amd0: ["tts"] }), /LLM/);
  w.choose({ nvidia0: ["breeze"], amd0: ["llm"] });
});

test("a voice engine is still required", t => {
  assert.throws(() => wizard(t, [small]).choose({ nvidia0: [] }), /voice engine/);
});

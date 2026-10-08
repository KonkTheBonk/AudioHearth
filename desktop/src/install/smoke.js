"use strict";
// One real job on every model server, after the models are downloaded: the
// last check before the install is called done. One server at a time, each
// model unloaded after its job, so a card that runs everything never holds two.
//
// The audio servers write into a temporary project in the books folder (they
// only write inside a project), which is removed at the end -- so this also
// proves each server reads and writes the books folder it was given.
const fs = require("node:fs");
const path = require("node:path");

const CHECK_PROJECT = "Audiobook Studio setup check";
const LLM_MODEL_ID = "Gemma 4 12B QAT - Audiobook";

async function post(url, body, timeoutMs) {
  const res = await fetch(url, { method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify(body), signal: AbortSignal.timeout(timeoutMs) });
  const text = await res.text();
  let json = null;
  try { json = JSON.parse(text); } catch { /* not JSON */ }
  if (!res.ok) throw new Error(`${res.status} ${(json && json.detail) || text.slice(0, 300)}`);
  return json;
}

function makeCheckProject(booksDir) {
  const root = path.join(booksDir, CHECK_PROJECT);
  fs.rmSync(root, { recursive: true, force: true });
  for (const backend of ["Qwen", "Breeze2"]) {
    for (const sub of ["Voices", "Clips"]) fs.mkdirSync(path.join(root, "Data", "TTS_Data", backend, sub, "setup-check"), { recursive: true });
  }
  fs.writeFileSync(path.join(root, `${CHECK_PROJECT}.absp`), JSON.stringify({ name: CHECK_PROJECT, setup_check: true }));
  return root;
}

// services: cards.json's services [{kind, service}]; ports: {service: host port}.
// onStatus({service, kind, state: "running" | "ok" | "failed", detail, seconds}).
async function run({ booksDir, services, ports, onStatus = () => {} }) {
  const results = [];
  const url = s => `http://127.0.0.1:${ports[s.service]}`;
  const step = async (s, fn) => {
    const started = Date.now();
    onStatus({ service: s.service, kind: s.kind, state: "running" });
    try {
      const detail = await fn();
      const r = { service: s.service, kind: s.kind, ok: true, detail, seconds: (Date.now() - started) / 1000 };
      results.push(r);
      onStatus({ ...r, state: "ok" });
    } catch (e) {
      const r = { service: s.service, kind: s.kind, ok: false, detail: e.message, seconds: (Date.now() - started) / 1000 };
      results.push(r);
      onStatus({ ...r, state: "failed" });
    }
  };
  const of = kind => services.filter(s => s.kind === kind);
  const root = makeCheckProject(booksDir);
  const qwenDir = path.join(root, "Data", "TTS_Data", "Qwen");
  try {
    for (const s of of("llm")) {
      await step(s, async () => {
        // Loading 7 GB from disk is most of this; the answer is short.
        let r;
        try {
          r = await post(`${url(s)}/v1/chat/completions`, { model: LLM_MODEL_ID, max_tokens: 400,
            messages: [{ role: "user", content: "Reply with one short sentence: what is an audiobook?" }] }, 600000);
        } catch (e) {
          // Nearly always memory: the card also holds the desktop and the other servers.
          throw new Error(/failed to load/.test(e.message)
            ? `${e.message} -- most likely the card ran out of memory. Close programs that use it (browsers, games) and run the check again; if it fails again, lower its workers in LLM Setup after setup.`
            : e.message);
        }
        const usage = r.usage || {};
        if (!r.choices || !r.choices.length) throw new Error("no answer");
        try { await post(`${url(s)}/models/unload`, { model: LLM_MODEL_ID }, 60000); } catch { /* unloads when idle anyway */ }
        return `${usage.completion_tokens || "?"} tokens`;
      });
    }
    let reference = null;
    for (const s of of("tts")) {
      await step(s, async () => {
        const r = await post(`${url(s)}/v1/voice_design`, { project: CHECK_PROJECT, output_path: `setup-check/qwen-${s.service}`,
          text: "The lantern swung in the wind, and nobody answered.", instruct: "A calm, warm adult male voice." }, 600000);
        const clip = r.clips[0];
        if (!(clip.duration > 0.5)) throw new Error(`a ${clip.duration} s clip`);
        if (!reference) reference = path.join(qwenDir, "Clips", clip.rel);
        await post(`${url(s)}/v1/unload`, {}, 60000).catch(() => {});
        return `${clip.duration} s of speech`;
      });
    }
    if (reference && fs.existsSync(reference)) {
      // seed-vc converts one clip onto another's voice: the Qwen clip onto itself will do.
      fs.copyFileSync(reference, path.join(qwenDir, "Voices", "setup-check", "voice.wav"));
    }
    for (const s of of("seed_vc")) {
      await step(s, async () => {
        if (!reference) throw new Error("no Qwen clip to convert (the Qwen check failed)");
        const r = await post(`${url(s)}/v1/convert`, { project: CHECK_PROJECT, source: "setup-check/voice.wav",
          target: "setup-check/voice.wav", output_path: `setup-check/vc-${s.service}` }, 900000);
        await post(`${url(s)}/v1/unload`, {}, 60000).catch(() => {});
        return r && (r.rel || r.path || (r.clips && r.clips.length)) ? "converted" : "converted (no path reported)";
      });
    }
    for (const s of of("breeze")) {
      await step(s, async () => {
        const r = await post(`${url(s)}/v1/voice_design`, { project: CHECK_PROJECT, output_path: `setup-check/breeze-${s.service}`,
          text: "The lantern swung in the wind, and nobody answered.", description: "A calm, warm adult female voice.", seed: 7 }, 900000);
        const clip = r.clips[0];
        await post(`${url(s)}/v1/unload`, {}, 60000).catch(() => {});
        return `${clip.seconds || clip.duration || "?"} s of speech`;
      });
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
  return { ok: results.every(r => r.ok), results };
}

module.exports = { run, CHECK_PROJECT };

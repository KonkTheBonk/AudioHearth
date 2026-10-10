"use strict";
// Writing an install and bringing its containers up -- the wizard's steps
// after the choices: files, network, pulls, start, checks. The engine CLI is
// run directly (this is the app on the host, before any server exists).
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { run, sleep } = require("../backend");
const { storageLocations } = require("./engine");

// render()'s output into the install folder. Files are replaced whole (temp +
// rename); folders the user's data lives in -- models/, llm/custom/, cache/,
// state/home -- are created if missing and never emptied.
const MERGED = new Set(["state/config.json"]);

// endpoints.json on a re-run (an update): setup's own servers first, in its
// order, each keeping the on/off the project's setup gave it; then every entry
// setup does not own -- a worker added in Model servers, an address typed in by
// hand -- as it was. Replacing it whole dropped the workers.
function mergeEndpoints(existingText, generatedText) {
  let existing;
  try { existing = JSON.parse(existingText); } catch { return generatedText; }
  const generated = JSON.parse(generatedText);
  const out = {};
  for (const service of new Set([...Object.keys(generated), ...Object.keys(existing || {})])) {
    const mine = ((generated[service] || {}).backends || []);
    const had = (((existing || {})[service] || {}).backends || []);
    const key = b => String(b.base_url || "").replace(/\/+$/, "");
    const before = new Map(had.map(b => [key(b), b]));
    const owned = new Set(mine.map(key));
    out[service] = { ...(existing || {})[service], ...generated[service],
      backends: [...mine.map(b => before.has(key(b)) ? { ...b, enabled: before.get(key(b)).enabled !== false } : b),
        ...had.filter(b => !owned.has(key(b)))] };
  }
  return JSON.stringify(out, null, 2) + "\n";
}

function writeInstall(installDir, rendered) {
  for (const dir of rendered.dirs) fs.mkdirSync(path.join(installDir, dir), { recursive: true });
  for (const [rel, generated] of Object.entries(rendered.files)) {
    const file = path.join(installDir, rel);
    let text = generated;
    // The server's own settings (the loaded project, the book, ...) live in
    // config.json beside what setup sets: an update keeps them and changes
    // only setup's keys.
    if (MERGED.has(rel)) {
      try { text = JSON.stringify({ ...JSON.parse(fs.readFileSync(file, "utf8")), ...JSON.parse(generated) }, null, 2) + "\n"; }
      catch { /* none yet, or unreadable: setup's own */ }
    }
    if (rel === "state/endpoints.json") {
      try { text = mergeEndpoints(fs.readFileSync(file, "utf8"), generated); } catch { /* none yet: setup's own */ }
    }
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(`${file}.tmp`, text, { mode: (rendered.modes || {})[rel] || 0o644 });
    fs.renameSync(`${file}.tmp`, file);
  }
  // active-<card>.ini -> presets-<card>.ini, unless the LLM Setup has already
  // pointed it at its own copy (a re-run of setup keeps the user's setup).
  for (const [rel, target] of Object.entries(rendered.links)) {
    const link = path.join(installDir, rel);
    let current = null;
    try { current = fs.readlinkSync(link); } catch { /* none yet */ }
    if (current && current !== target && fs.existsSync(path.join(path.dirname(link), current))) continue;
    try { fs.unlinkSync(link); } catch { /* none yet */ }
    fs.symlinkSync(target, link);
  }
}

function engineCli(engine) {
  return {
    engine,
    compose: (project, file, args) => engine === "docker"
      ? ["docker", ["compose", "-p", project, "-f", file, ...args]]
      : ["podman-compose", ["-p", project, "-f", file, ...args]],
  };
}

async function ensureNetwork(engine, name) {
  const exists = await run(engine, ["network", "inspect", name], { timeoutMs: 20000 });
  if (exists.code === 0) return;
  const made = await run(engine, ["network", "create", name], { timeoutMs: 30000 });
  if (made.code !== 0) throw new Error(`Could not create the container network ${name}: ${made.out.trim()}`);
}

const DENIED = /denied|unauthorized|authentication required|requested access to the resource/i;
const SIZE_UNITS = { B: 1, kB: 1e3, KB: 1e3, MB: 1e6, GB: 1e9, KiB: 1024, MiB: 1048576, GiB: 1073741824 };
const ANSI = /\x1b\[[0-9;?]*[A-Za-z]/g;

// One line of pull output -> {layer, done, total} bytes, or {layer, complete},
// or null. Docker under a terminal: "61d5a0d738f6: Downloading [==>   ] 45.38MB/158.1MB";
// Podman builds that draw bars: "Copying blob sha256:abc… 12.3MiB / 45.6MiB".
function parsePullLine(raw) {
  const line = raw.replace(ANSI, "").trim();
  let m = line.match(/^([0-9a-f]{12}): (?:Downloading|Extracting)\s*\[[^\]]*\]\s*([\d.]+)\s*([kKMG]?i?B)\s*\/\s*([\d.]+)\s*([kKMG]?i?B)/);
  if (m) return { layer: m[1], phase: line.includes("Extracting") ? "extract" : "download",
    done: Number(m[2]) * (SIZE_UNITS[m[3]] || 1), total: Number(m[4]) * (SIZE_UNITS[m[5]] || 1) };
  m = line.match(/^([0-9a-f]{12}): (Download complete|Pull complete|Already exists)/);
  if (m) return { layer: m[1], complete: m[2] };
  m = line.match(/^Copying blob (?:sha256:)?([0-9a-f]{6,})\S*\s.*?([\d.]+)\s*([KMG]i?B)\s*\/\s*([\d.]+)\s*([KMG]i?B)/);
  if (m) return { layer: m[1].slice(0, 12), phase: "download", done: Number(m[2]) * (SIZE_UNITS[m[3]] || 1), total: Number(m[4]) * (SIZE_UNITS[m[5]] || 1) };
  return null;
}

// Bytes used on the filesystem holding the engine's images: the measure of
// progress when the engine prints none (Podman's pulls print no bytes).
async function storageDir(engine) {
  return (await storageLocations(engine)).images;
}
function usedBytes(dir) {
  try { const s = fs.statfsSync(dir); return (s.blocks - s.bfree) * s.bsize; } catch { return null; }
}

// Exact digest reuse only; an unavailable inspect earns no capacity credit.
// This query has no pull, prune or other container mutation side effects.
async function cachedImages(engine, refs, command = run) {
  const present = [];
  for (const ref of new Set(refs)) {
    if (!/@sha256:[a-f0-9]{64}$/.test(ref)) continue;
    try {
      const r = await command(engine, ["image", "inspect", "--format", "{{.Id}}", ref], { timeoutMs: 20000 });
      if (r.code === 0 && r.stdout.trim()) present.push(ref);
    } catch { /* Unknown cache: use the full estimate. */ }
  }
  return present;
}

// Pull one image by digest. onProgress({ref, bytes, total, layers, layersDone,
// written, seconds, line}) at least every 2 s, so the page can show that it
// moves. Resolves {ok, denied, output}: `denied` means the registry wants a
// login -- the wizard then shows the login step instead of an error.
// Run under a pseudo-terminal (`script`), because without one Docker prints a
// line per layer and no bytes at all (the test laptop showed "image 1 of 3"
// and nothing else for minutes).
async function pull(engine, ref, onProgress = () => {}) {
  // Already here (a re-run of setup, a window closed mid-install): a digest
  // names exactly one image, so there is nothing to fetch.
  const present = await run(engine, ["image", "inspect", "--format", "{{.Id}}", ref], { timeoutMs: 30000 });
  if (present.code === 0) {
    onProgress({ ref, line: "already downloaded", seconds: 0 });
    return { ok: true, denied: false, output: "", present: true };
  }
  if (!/^[\w./:@-]+$/.test(ref)) throw new Error(`Unexpected image reference ${ref}`);
  const layers = new Map();
  const started = Date.now();
  const dir = await storageDir(engine);
  const before = dir ? usedBytes(dir) : null;
  let lastLine = "";
  const report = () => {
    let bytes = 0, total = 0, layersDone = 0;
    for (const l of layers.values()) { bytes += l.done; total += l.total; if (l.complete) layersDone += 1; }
    const now = dir ? usedBytes(dir) : null;
    onProgress({ ref, bytes, total, layers: layers.size, layersDone, line: lastLine,
      written: before !== null && now !== null ? Math.max(0, now - before) : null, seconds: (Date.now() - started) / 1000 });
  };
  const timer = setInterval(report, 2000);
  const viaTerminal = (await run("script", ["--version"], { timeoutMs: 10000 })).code === 0;
  const [cmd, args] = viaTerminal ? ["script", ["-qfec", `${engine} pull ${ref}`, "/dev/null"]] : [engine, ["pull", ref]];
  try {
    const r = await run(cmd, args, {
      env: { ...process.env, TERM: "xterm-256color", COLUMNS: "120" },
      timeoutMs: 4 * 3600 * 1000,
      onLine: line => {
        const p = parsePullLine(line);
        if (!p) { const clean = line.replace(ANSI, "").trim(); if (clean) lastLine = clean; return; }
        const l = layers.get(p.layer) || { done: 0, total: 0 };
        if (p.complete) { l.complete = true; if (p.complete === "Already exists") l.total = l.done = 0; else l.done = l.total; }
        else if (p.phase === "download") { l.done = p.done; l.total = p.total; }
        layers.set(p.layer, l);
      },
    });
    const output = r.out.replace(ANSI, "");
    return { ok: r.code === 0, denied: r.code !== 0 && DENIED.test(output), output };
  } finally {
    clearInterval(timer);
    report();
  }
}

// The login command the wizard shows when a pull is refused. Podman's default
// file (under /run) wins over every other and so also replaces a stale login
// -- but is forgotten at the next restart, which the page says.
function loginCommand(engine, ref) {
  const registry = ref.split("/")[0];
  const user = ref.split("/")[1];
  return `${engine} login ${registry} -u ${user}`;
}

// Whether the engine has a login for the registry at all: the difference
// between "log in" and "the login you have was refused". Never reads a secret:
// Podman reports the user name; for Docker only the presence of an entry.
async function loginStatus(engine, ref) {
  const registry = ref.split("/")[0];
  if (engine === "podman") {
    const r = await run("podman", ["login", "--get-login", registry], { timeoutMs: 20000 });
    return r.code === 0 ? { loggedIn: true, user: r.stdout.trim() } : { loggedIn: false };
  }
  try {
    const config = JSON.parse(fs.readFileSync(path.join(require("node:os").homedir(), ".docker", "config.json"), "utf8"));
    const keys = Object.keys(config.auths || {});
    const has = keys.some(k => /docker\.io|index\.docker\.io/.test(k)) || !!config.credsStore;
    return { loggedIn: has, user: null };
  } catch { return { loggedIn: false }; }
}

async function composeUp(engine, project, file, services = []) {
  const [cmd, args] = engineCli(engine).compose(project, file, ["up", "-d", "--force-recreate", ...services]);
  const r = await run(cmd, args, { cwd: path.dirname(file), timeoutMs: 600000 });
  if (r.code !== 0) throw new Error(`Could not start ${project}:\n${r.out.trim().split("\n").slice(-25).join("\n")}`);
  return r;
}

async function composeDown(engine, project, file) {
  const [cmd, args] = engineCli(engine).compose(project, file, ["down"]);
  return run(cmd, args, { cwd: path.dirname(file), timeoutMs: 300000 });
}

function getJson(url, timeoutMs = 5000) {
  return new Promise(resolve => {
    const req = http.get(url, { timeout: timeoutMs }, res => {
      let body = "";
      res.on("data", d => { body += d; });
      res.on("end", () => { try { resolve({ status: res.statusCode, body: JSON.parse(body) }); } catch { resolve({ status: res.statusCode, body: null }); } });
    });
    req.on("timeout", () => { req.destroy(); resolve(null); });
    req.on("error", () => resolve(null));
  });
}

// Health of every model server, through its published port. The LLM router
// answers /health; the audio servers too, without loading anything.
async function waitHealthy(ports, { timeoutMs = 300000, onStatus = () => {} } = {}) {
  const pending = new Set(Object.keys(ports));
  const until = Date.now() + timeoutMs;
  while (pending.size && Date.now() < until) {
    for (const service of [...pending]) {
      const r = await getJson(`http://127.0.0.1:${ports[service]}/health`, 3000);
      if (r && r.status === 200) { pending.delete(service); onStatus({ service, healthy: true, health: r.body }); }
    }
    if (pending.size) await sleep(2000);
  }
  return { ok: !pending.size, unhealthy: [...pending] };
}

// Does the server's container see its card? torch servers: ask torch. The
// LLM (llama.cpp in router mode loads nothing until asked, and logs only the
// arguments it passes on): the card's devices inside the container --
// nvidia-smi, which the toolkit injects, or ROCm's /dev/kfd and render node.
async function seesGpu(engine, service, kind, vendor = "nvidia") {
  if (kind === "llm") {
    const r = vendor === "nvidia"
      ? await run(engine, ["exec", service, "nvidia-smi", "-L"], { timeoutMs: 30000 })
      : await run(engine, ["exec", service, "sh", "-c", "test -e /dev/kfd && ls /dev/dri | grep renderD"], { timeoutMs: 30000 });
    const line = r.stdout.trim().split("\n")[0] || r.out.trim();
    return { ok: r.code === 0 && !!r.stdout.trim(), detail: vendor === "nvidia" ? line.replace(/ \(UUID.*$/, "") : `/dev/kfd, ${line}` };
  }
  const r = await run(engine, ["exec", service, "python", "-c",
    "import torch; print(torch.cuda.is_available() and torch.cuda.get_device_name(0) or 'no GPU')"], { timeoutMs: 120000 });
  const name = r.stdout.trim().split("\n").pop() || r.out.trim();
  return { ok: r.code === 0 && name !== "no GPU", detail: name };
}

module.exports = { writeInstall, mergeEndpoints, ensureNetwork, pull, parsePullLine, loginCommand, loginStatus, composeUp, composeDown, waitHealthy, seesGpu, getJson, DENIED, cachedImages };

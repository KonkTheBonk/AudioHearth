"use strict";
// Writing an install and bringing its containers up -- the wizard's steps
// after the choices: files, network, pulls, start, checks. The engine CLI is
// run directly (this is the app on the host, before any server exists).
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { run, sleep } = require("../backend");

// render()'s output into the install folder. Files are replaced whole (temp +
// rename); folders the user's data lives in -- models/, llm/custom/, cache/,
// state/home -- are created if missing and never emptied.
function writeInstall(installDir, rendered) {
  for (const dir of rendered.dirs) fs.mkdirSync(path.join(installDir, dir), { recursive: true });
  for (const [rel, text] of Object.entries(rendered.files)) {
    const file = path.join(installDir, rel);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(`${file}.tmp`, text);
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

// Pull one image by digest. onProgress({ref, layersDone, line}). Resolves
// {ok, denied, output}: `denied` means the registry wants a login -- the wizard
// then shows the login step instead of an error.
async function pull(engine, ref, onProgress = () => {}) {
  // Already here (a re-run of setup, a window closed mid-install): a digest
  // names exactly one image, so there is nothing to fetch.
  const present = await run(engine, ["image", "inspect", "--format", "{{.Id}}", ref], { timeoutMs: 30000 });
  if (present.code === 0) {
    onProgress({ ref, layersDone: 0, line: "already downloaded" });
    return { ok: true, denied: false, output: "", present: true };
  }
  let layersDone = 0;
  const r = await run(engine, ["pull", ref], {
    timeoutMs: 4 * 3600 * 1000,
    onLine: line => {
      if (/Copying blob .* done|Pull complete|Already exists|skipped: already exists/i.test(line)) layersDone += 1;
      onProgress({ ref, layersDone, line });
    },
  });
  return { ok: r.code === 0, denied: r.code !== 0 && DENIED.test(r.out), output: r.out };
}

// The login command the wizard shows when a pull is refused.
function loginCommand(engine, ref) {
  const registry = ref.split("/")[0];
  const user = ref.split("/")[1];
  return `${engine} login ${registry} -u ${user}`;
}

// Setup recreates every container: one it made before may hold a preset or
// setting this run changed (llama.cpp reads its preset only when it starts),
// and setup runs with no server open, so nothing is interrupted.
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

module.exports = { writeInstall, ensureNetwork, pull, loginCommand, composeUp, composeDown, waitHealthy, seesGpu, getJson, DENIED };

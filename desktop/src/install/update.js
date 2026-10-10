"use strict";
// Updates without downloading anything by hand (local/Install_Plan.md, "updates").
//
// The GitHub repository is private, so releases reach installed machines the
// way the images already do -- through Docker Hub, with the login every
// machine has for the private images:
//
//   <repo>:channel             the latest release: /release/images.json
//   <repo>:appimage-<version>  an AppImage: /release/<its file name>
//
// The channel's images.json is the release's own (servers/tools/images.py
// `release`): `release` (its number), `app_version` (the AppImage it needs),
// `appimage` ({version, ref, file, sha256, size}), the images and the models.
// A release that changed only containers keeps the AppImage version, so a
// machine updates its containers without a new AppImage; one that changed the
// desktop app (the compose layout, setup, this file) bumps it, and the app
// replaces itself first -- compose files are written by the app's own code.
//
// No Electron import: tested with node --test.
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { run } = require("../backend");

const REPO = "docker.io/konkthebonk/audiobook-studio";
const CHANNEL = `${REPO}:channel`;
const DENIED = /denied|unauthorized|authentication required|requested access to the resource/i;

class UpdateError extends Error {
  constructor(message, { denied = false } = {}) { super(message); this.denied = denied; }
}

// a < b, for "0.2.1" style versions (anything after a - or + is ignored).
function olderThan(a, b) {
  const parse = v => [0, 1, 2].map(i => Number(String(v || "0").split(/[.+-]/)[i]) || 0);
  const [x, y] = [parse(a), parse(b)];
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] < y[i];
  return false;
}

// Pull quietly. A localhost/ reference is a local test image (the app's test
// hook for the channel): there is no registry to ask, it must be here already.
async function pullQuiet(engine, ref, timeoutMs) {
  if (ref.startsWith("localhost/")) {
    const here = await run(engine, ["image", "inspect", "--format", "{{.Id}}", ref], { timeoutMs: 30000 });
    return here.code === 0 ? here : { ...here, out: `${ref} is not here` };
  }
  return run(engine, ["pull", "-q", ref], { timeoutMs });
}

// A file out of an image, without running it: create a container (never
// started), copy the file out, remove the container.
async function extract(engine, ref, inside, dest) {
  const made = await run(engine, ["create", ref, "/none"], { timeoutMs: 60000 });
  if (made.code !== 0) throw new UpdateError(`Could not open ${ref}: ${made.out.trim().split("\n").pop()}`);
  const id = made.stdout.trim().split("\n").pop();
  try {
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    const cp = await run(engine, ["cp", `${id}:${inside}`, dest], { timeoutMs: 600000 });
    if (cp.code !== 0) throw new UpdateError(`Could not copy ${inside} out of ${ref}: ${cp.out.trim().split("\n").pop()}`);
  } finally {
    await run(engine, ["rm", "-f", id], { timeoutMs: 60000 });
  }
}

// The latest release's images.json, from the channel tag (a few kB). Pulled
// every time: the tag moves with each release.
async function fetchRelease(engine, workDir, channel = CHANNEL) {
  const pulled = await pullQuiet(engine, channel, 300000);
  if (pulled.code !== 0) {
    const out = pulled.out.trim();
    throw new UpdateError(DENIED.test(out) ? "The registry refused the update check -- log in again (the login is forgotten at a restart)."
      : `Could not reach the update channel: ${out.split("\n").pop()}`, { denied: DENIED.test(out) });
  }
  const dest = path.join(workDir, "release.json.part");
  await extract(engine, channel, "/release/images.json", dest);
  let release;
  try { release = JSON.parse(fs.readFileSync(dest, "utf8")); } catch (e) { throw new UpdateError(`The update channel holds no readable release (${e.message}).`); }
  if (!release || !Array.isArray(release.images) || !release.app_version) throw new UpdateError("The update channel holds no release.");
  return { release, file: dest };
}

// The services of a compose file as written by compose.js's yaml(): each one a
// block under "services:" at two spaces. {name: its text}.
function serviceBlocks(text) {
  const out = {};
  let inServices = false, name = null;
  for (const line of String(text || "").split("\n")) {
    if (/^\S/.test(line)) { inServices = line.startsWith("services:"); name = null; continue; }
    if (!inServices) continue;
    const m = /^ {2}([A-Za-z0-9_.-]+):\s*$/.exec(line);
    if (m) { name = m[1]; out[name] = ""; continue; }
    if (name) out[name] += `${line}\n`;
  }
  return out;
}

// What an update changes: per compose file, the services whose definition
// (image, settings, mounts) differs from the one on disk, and every other file
// render() writes that differs. A service missing on either side counts.
function changes(rendered, installDir) {
  const read = rel => { try { return fs.readFileSync(path.join(installDir, rel), "utf8"); } catch { return null; } };
  const services = {};
  for (const rel of ["compose.yaml", "compose.studio.yaml"]) {
    if (!(rel in rendered.files)) continue;
    const want = serviceBlocks(rendered.files[rel]), have = serviceBlocks(read(rel));
    services[rel] = Object.keys({ ...want, ...have }).filter(n => want[n] !== have[n] && n in want);
  }
  const files = Object.keys(rendered.files).filter(rel => !rel.startsWith("compose") && rel !== "state/config.json"
    && read(rel) !== rendered.files[rel]);
  return { services, files };
}

// Which images a set of changed services needs (by the compose text's image: lines).
function imagesOf(rendered, rel, names) {
  const blocks = serviceBlocks(rendered.files[rel]);
  return [...new Set(names.map(n => (/^\s+image: "([^"]+)"/m.exec(blocks[n] || "") || [])[1]).filter(Boolean))];
}

// Worker agents persist explicit off names; Studio persists disabled local
// endpoints. Remote endpoints remain owned by their worker and are untouched.
function disabledServices(installDir, rendered) {
  const read = rel => {
    try { return JSON.parse(fs.readFileSync(path.join(installDir, rel), "utf8")); }
    catch (e) { if (e.code === "ENOENT") return {}; throw new UpdateError(`Could not read ${rel}: ${e.message}`); }
  };
  const off = new Set(read("state/services.json").off || []);
  const endpoints = read("state/endpoints.json");
  for (const c of JSON.parse(rendered.files["state/cards.json"]).services) {
    const entries = Object.values(endpoints).flatMap(e => e.backends || []).filter(b => {
      try { return new URL(b.base_url).hostname === c.service; } catch { return false; }
    });
    if (entries.length && entries.every(b => b.enabled === false)) off.add(c.service);
  }
  // The agent is operational infrastructure, not a selectable model backend.
  off.delete("worker-agent");
  return [...off];
}

// A bounded readiness check shared by Studio orchestration and worker updates.
async function waitEndpoint(probe, ready, message, { timeoutMs = 120000, sleep = ms => new Promise(r => setTimeout(r, ms)) } = {}) {
  const until = Date.now() + timeoutMs;
  do {
    const result = await probe();
    if (ready(result)) return result;
    if (Date.now() >= until) break;
    await sleep(Math.min(2000, Math.max(0, until - Date.now())));
  } while (Date.now() < until);
  throw new UpdateError(message);
}

async function sha256(file) {
  const h = crypto.createHash("sha256");
  await new Promise((resolve, reject) => fs.createReadStream(file).on("data", d => h.update(d)).on("end", resolve).on("error", reject));
  return h.digest("hex");
}

// The release's AppImage, pulled and copied out beside `target` as
// `<target>.new`, checked against the channel's sha256. Returns that path;
// the caller swaps it in. The image is removed afterwards (it is as big as
// the file).
async function downloadAppImage(engine, appimage, target, onProgress = () => {}) {
  if (!appimage || !appimage.ref || !appimage.file || !/^[0-9a-f]{64}$/.test(appimage.sha256 || "")) {
    throw new UpdateError("The release names no AppImage to update to.");
  }
  onProgress({ message: `Downloading Audiobook Studio ${appimage.version} (${Math.round((appimage.size || 0) / 1e6)} MB)` });
  const pulled = await pullQuiet(engine, appimage.ref, 3600000);
  if (pulled.code !== 0) throw new UpdateError(`Could not download the new app: ${pulled.out.trim().split("\n").pop()}`, { denied: DENIED.test(pulled.out) });
  const next = `${target}.new`;
  try {
    await extract(engine, appimage.ref, `/release/${appimage.file}`, next);
    onProgress({ message: "Checking the download" });
    if (await sha256(next) !== appimage.sha256) throw new UpdateError("The downloaded app does not match the release -- nothing was changed.");
    fs.chmodSync(next, 0o755);
  } catch (e) {
    try { fs.unlinkSync(next); } catch { /* not written */ }
    throw e;
  } finally {
    if (!appimage.ref.startsWith("localhost/")) await run(engine, ["rmi", appimage.ref], { timeoutMs: 120000 });
  }
  return next;
}

module.exports = { CHANNEL, REPO, UpdateError, olderThan, extract, fetchRelease, serviceBlocks, changes, imagesOf, disabledServices, waitEndpoint, sha256, downloadAppImage };

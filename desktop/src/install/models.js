"use strict";
// Model downloads: every file models.lock.json lists for the chosen kinds
// (carried in images.json's "models"), from Hugging Face at the locked
// revision, into the install's models/ folder in the layout each server reads:
//   local-dir  models/<target>/<path>                     (hf download --local-dir)
//   flat       models/<target>/<file name>
//   hf-cache   models/<target>/models--<org>--<name>/snapshots/<revision>/<path>,
//              refs/main = the revision                   (seed-vc runs offline on a hub cache)
// Resumable (a .part file continued with a Range request) and verified: sha256
// for LFS files, git's blob sha1 for small ones. Verified files are recorded in
// models/.verified.json, so a re-run skips them without hashing gigabytes again.
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { Readable } = require("node:stream");
const { pipeline } = require("node:stream/promises");

const BACKEND = { llm: "llm", tts: "qwen", seed_vc: "seed-vc", breeze: "breeze" };
const HF = "https://huggingface.co";

function entriesFor(lock, kinds) {
  const wanted = new Set(kinds.map(k => BACKEND[k]));
  return lock.models.filter(m => m.backends.some(b => wanted.has(b)));
}

function encodePath(p) { return p.split("/").map(encodeURIComponent).join("/"); }

// Every file to have, with where it goes: [{model, repo, revision, path, size, sha256|git_sha1, url, dest}].
function files(lock, kinds, modelsDir) {
  const out = [];
  for (const m of entriesFor(lock, kinds)) {
    const repos = m.layout === "hf-cache" ? m.repos : [{ repo: m.repo, revision: m.revision, files: m.files }];
    for (const r of repos) {
      for (const f of r.files) {
        let dest;
        if (m.layout === "local-dir") dest = path.join(modelsDir, m.target, f.path);
        else if (m.layout === "flat") dest = path.join(modelsDir, m.target, path.basename(f.path));
        else dest = path.join(modelsDir, m.target, `models--${r.repo.replace("/", "--")}`, "snapshots", r.revision, f.path);
        out.push({ model: m.id, repo: r.repo, revision: r.revision, layout: m.layout, target: m.target, path: f.path, size: f.size,
          sha256: f.sha256, git_sha1: f.git_sha1, url: `${HF}/${r.repo}/resolve/${r.revision}/${encodePath(f.path)}`, dest });
      }
    }
  }
  return out;
}

// What the user agrees to before downloading: one line per model.
function licences(lock, kinds) {
  return entriesFor(lock, kinds).map(m => {
    const repos = m.layout === "hf-cache" ? m.repos.map(r => `${r.repo} (${r.license || "?"})`) : [`${m.repo}`];
    const size = (m.layout === "hf-cache" ? m.repos.flatMap(r => r.files) : m.files).reduce((a, f) => a + f.size, 0);
    return { id: m.id, repos, license: m.license || null, note: m.note || null, size };
  });
}

function verifiedPath(modelsDir) { return path.join(modelsDir, ".verified.json"); }
function loadVerified(modelsDir) { try { return JSON.parse(fs.readFileSync(verifiedPath(modelsDir), "utf8")); } catch { return {}; } }
function saveVerified(modelsDir, verified) {
  const file = verifiedPath(modelsDir);
  fs.writeFileSync(`${file}.tmp`, JSON.stringify(verified, null, 1));
  fs.renameSync(`${file}.tmp`, file);
}
const checksumOf = f => f.sha256 || f.git_sha1;

async function hashFile(file, algo, prefix = null) {
  const h = crypto.createHash(algo);
  if (prefix) h.update(prefix);
  await pipeline(fs.createReadStream(file), h);
  return h.digest("hex");
}

async function verify(f, file) {
  if (f.sha256) return (await hashFile(file, "sha256")) === f.sha256;
  const size = fs.statSync(file).size;
  return (await hashFile(file, "sha1", Buffer.from(`blob ${size}\0`))) === f.git_sha1;
}

// Download one file to f.dest via f.dest.part, continuing a partial one.
async function fetchFile(f, { onBytes = () => {}, signal } = {}) {
  fs.mkdirSync(path.dirname(f.dest), { recursive: true });
  const part = `${f.dest}.part`;
  let have = 0;
  try { have = fs.statSync(part).size; } catch { /* fresh */ }
  if (have > f.size) { fs.rmSync(part); have = 0; }
  if (have < f.size) {
    const res = await fetch(f.url, { headers: have ? { range: `bytes=${have}-` } : {}, redirect: "follow", signal });
    if (have && res.status === 200) have = 0;                     // no range support: start over
    else if (!res.ok) throw new Error(`${f.repo}/${f.path}: HTTP ${res.status}`);
    onBytes(have);
    const out = fs.createWriteStream(part, { flags: have ? "a" : "w" });
    const body = Readable.fromWeb(res.body);
    body.on("data", chunk => onBytes(chunk.length));
    await pipeline(body, out);
  }
  if (fs.statSync(part).size !== f.size) throw new Error(`${f.repo}/${f.path}: got ${fs.statSync(part).size} bytes, expected ${f.size}`);
  if (!await verify(f, part)) {
    fs.rmSync(part);
    throw new Error(`${f.repo}/${f.path}: the checksum does not match -- the download was removed; try again`);
  }
  fs.renameSync(part, f.dest);
}

// Everything for `kinds`. onProgress({done, total, file, state}) -- bytes.
// Returns {ok, failed: [message]}; a failed file does not stop the others.
async function download({ lock, kinds, modelsDir, onProgress = () => {}, signal }) {
  const list = files(lock, kinds, modelsDir);
  const total = list.reduce((a, f) => a + f.size, 0);
  const verified = loadVerified(modelsDir);
  let done = 0;
  const failed = [];
  for (const f of list) {
    const key = path.relative(modelsDir, f.dest);
    if (verified[key] === checksumOf(f) && fs.existsSync(f.dest) && fs.statSync(f.dest).size === f.size) {
      done += f.size;
      onProgress({ done, total, file: key, state: "present" });
      continue;
    }
    // A file already in place (an earlier copy, a manual download): keep it if it checks out.
    if (fs.existsSync(f.dest) && fs.statSync(f.dest).size === f.size && await verify(f, f.dest)) {
      verified[key] = checksumOf(f);
      saveVerified(modelsDir, verified);
      done += f.size;
      onProgress({ done, total, file: key, state: "present" });
      continue;
    }
    const start = done;
    try {
      await fetchFile(f, { signal, onBytes: n => { done += n; onProgress({ done, total, file: key, state: "downloading" }); } });
      done = start + f.size;
      verified[key] = checksumOf(f);
      saveVerified(modelsDir, verified);
      onProgress({ done, total, file: key, state: "verified" });
    } catch (e) {
      if (signal && signal.aborted) throw e;
      done = start + f.size;
      failed.push(e.message);
      onProgress({ done, total, file: key, state: "failed", error: e.message });
    }
  }
  // seed-vc's hub cache resolves "main" through refs/.
  for (const m of entriesFor(lock, kinds).filter(m => m.layout === "hf-cache")) {
    for (const r of m.repos) {
      const refs = path.join(modelsDir, m.target, `models--${r.repo.replace("/", "--")}`, "refs");
      fs.mkdirSync(refs, { recursive: true });
      fs.writeFileSync(path.join(refs, "main"), r.revision);
    }
  }
  return { ok: !failed.length, failed, total };
}

module.exports = { files, licences, download, verify, BACKEND };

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
// models/.verified.json, so a normal re-run skips unchanged files without hashing
// gigabytes again. See download() for the explicit byte-verifying repair contract.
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
        ownedRelative(modelsDir, dest);
        out.push({ model: m.id, repo: r.repo, revision: r.revision, layout: m.layout, target: m.target, path: f.path, size: f.size,
          sha256: f.sha256, git_sha1: f.git_sha1, url: `${HF}/${r.repo}/resolve/${r.revision}/${encodePath(f.path)}`, dest });
      }
    }
  }
  return out;
}

// What the user agrees to before downloading: one line per model.
// `links`: where each licence can be read -- the file itself at the pinned
// revision when the model ships one, else its page, which names it.
function licences(lock, kinds) {
  return entriesFor(lock, kinds).map(m => {
    const repos = m.layout === "hf-cache" ? m.repos : [m];
    const links = repos.map(r => {
      const file = r.files.find(f => /^licen[cs]e(\.\w+)?$/i.test(f.path));
      return { repo: r.repo, license: r.license || null, url: file ? `${HF}/${r.repo}/blob/${r.revision}/${encodePath(file.path)}` : `${HF}/${r.repo}` };
    });
    return { id: m.id, links, note: m.note || null, size: repos.flatMap(r => r.files).reduce((a, f) => a + f.size, 0) };
  });
}

function verifiedPath(modelsDir) { return path.join(modelsDir, ".verified.json"); }
function loadVerified(modelsDir) {
  ownedPath(modelsDir, verifiedPath(modelsDir));
  try {
    const value = JSON.parse(fs.readFileSync(verifiedPath(modelsDir), "utf8"));
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch { return {}; }
}
function saveVerified(modelsDir, verified) {
  const file = verifiedPath(modelsDir);
  ownedPath(modelsDir, file);
  ownedPath(modelsDir, `${file}.tmp`);
  fs.mkdirSync(modelsDir, { recursive: true });
  fs.writeFileSync(`${file}.tmp`, JSON.stringify(verified, null, 1));
  fs.renameSync(`${file}.tmp`, file);
}
const checksumOf = f => f.sha256 || f.git_sha1;

// Manifest destinations and installer sidecars only; refuse path escapes or links
// rather than writing through a link into somebody else's model/cache tree.
function ownedRelative(modelsDir, file) {
  const root = path.resolve(modelsDir);
  const relative = path.relative(root, path.resolve(file));
  if (!relative || relative === ".." || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) {
    throw new Error(`Model path is outside models/: ${file}`);
  }
  return relative;
}
// models/ itself may be a link -- the user's way of keeping the models on
// another disk (review 2026-10-13: refused, every file failed and so did the
// update). Everything inside it is the installer's own and is never a link.
function ownedPath(modelsDir, file) {
  const root = path.resolve(modelsDir);
  const relative = ownedRelative(modelsDir, file);
  let current = root;
  for (const component of relative.split(path.sep)) {
    current = path.join(current, component);
    try {
      if (fs.lstatSync(current).isSymbolicLink()) throw new Error(`Model path is a symbolic link: ${current}`);
    } catch (e) { if (e.code !== "ENOENT") throw e; }
  }
}

function fileStat(file) {
  let stat;
  try { stat = fs.lstatSync(file, { bigint: true }); }
  catch (e) { if (e.code === "ENOENT") return null; throw e; }
  if (!stat.isFile()) throw new Error(`Model path is not a regular file: ${file}`);
  return Object.fromEntries(["dev", "ino", "size", "mtimeNs", "ctimeNs"].map(k => [k, String(stat[k])]));
}
const sameStat = (a, b) => a && b && Object.keys(a).every(k => a[k] === b[k]);
const recordFor = (f, stat) => ({ checksum: checksumOf(f), algorithm: f.sha256 ? "sha256" : "git_sha1",
  repo: f.repo, revision: f.revision, stat });
function cacheMatches(record, f, stat) {
  const expected = recordFor(f, stat);
  return record && record.checksum === expected.checksum && record.algorithm === expected.algorithm &&
    record.repo === f.repo && record.revision === f.revision && sameStat(stat, record.stat);
}

async function hashFile(file, algo, prefix = null, signal) {
  const h = crypto.createHash(algo);
  if (prefix) h.update(prefix);
  await pipeline(fs.createReadStream(file), h, { signal });
  return h.digest("hex");
}

async function verifiedStat(f, file, signal) {
  signal?.throwIfAborted();
  const before = fileStat(file);
  if (!before || before.size !== String(f.size)) return null;
  if (!checksumOf(f)) throw new Error(`${f.repo}/${f.path}: no pinned checksum`);
  const actual = f.sha256 ? await hashFile(file, "sha256", null, signal) :
    await hashFile(file, "sha1", Buffer.from(`blob ${f.size}\0`), signal);
  signal?.throwIfAborted();
  if (!sameStat(before, fileStat(file))) throw new Error(`${f.repo}/${f.path}: file changed during verification; try again`);
  return actual === checksumOf(f) ? before : null;
}

// Always checks size and bytes; no cache and no mutation. Git SHA-1 hashes the
// blob header as well as the contents. Optional signal cancels the hash stream.
async function verify(f, file, { signal } = {}) {
  return Boolean(await verifiedStat(f, file, signal));
}

// Download one file to f.dest via f.dest.part, continuing a partial one.
async function fetchFile(f, { onBytes = () => {}, signal } = {}) {
  signal?.throwIfAborted();
  fs.mkdirSync(path.dirname(f.dest), { recursive: true });
  const part = `${f.dest}.part`;
  let have = 0;
  const stat = fileStat(part);
  if (stat) have = Number(stat.size);
  if (have > f.size) { fs.rmSync(part); have = 0; }
  if (have < f.size) {
    const res = await fetch(f.url, { headers: have ? { range: `bytes=${have}-` } : {}, redirect: "follow", signal });
    if (have && res.status === 200) have = 0;                     // no range support: start over
    else if (!res.ok) throw new Error(`${f.repo}/${f.path}: HTTP ${res.status}`);
    if (res.status === 206) {
      const range = res.headers.get("content-range");
      if (range !== `bytes ${have}-${f.size - 1}/${f.size}`) {
        await res.body?.cancel();
        throw new Error(`${f.repo}/${f.path}: invalid Content-Range: ${range}`);
      }
    }
    onBytes(have);
    const out = fs.createWriteStream(part, { flags: have ? "a" : "w" });
    const body = Readable.fromWeb(res.body);
    body.on("data", chunk => onBytes(chunk.length));
    await pipeline(body, out, { signal });
  }
  if (fs.statSync(part).size !== f.size) throw new Error(`${f.repo}/${f.path}: got ${fs.statSync(part).size} bytes, expected ${f.size}`);
  if (!await verify(f, part, { signal })) {
    fs.rmSync(part);
    throw new Error(`${f.repo}/${f.path}: the checksum does not match -- the download was removed; try again`);
  }
  signal?.throwIfAborted();
  fs.renameSync(part, f.dest);
  return fileStat(f.dest);
}

// Everything for `kinds`. onProgress({done, total, file, state}) -- bytes.
// Returns {ok, failed: [message]}; a failed file does not stop the others.
// Installer contract: download({...options, forceVerify: true}) explicitly checks
// ALL selected installed bytes against the pinned manifest and repairs bad/missing
// files. Metadata never substitutes for hashing in this mode. It invalidates the
// selected cache records before work, so failure/cancellation cannot leave old
// verification behind. Success means every selected file passed byte verification.
// Default forceVerify=false: reuse only a checksum/revision/algorithm + matching
// dev/ino/size/mtime/ctime record. Legacy checksum strings are rehashed once. This
// is a performance cache, not an integrity audit (metadata can be stale/spoofed).
// Existing arguments, progress states, and result shape remain compatible. Abort
// rejects, preserves resumable .part bytes, and never promotes unchecked content.
// Calls for the same modelsDir must be serialized, as with the original installer.
async function download({ lock, kinds, modelsDir, onProgress = () => {}, signal, forceVerify = false }) {
  const list = files(lock, kinds, modelsDir);
  const total = list.reduce((a, f) => a + f.size, 0);
  const verified = loadVerified(modelsDir);
  if (forceVerify) {
    for (const f of list) delete verified[path.relative(modelsDir, f.dest)];
    saveVerified(modelsDir, verified);
  }
  let done = 0;
  const failed = [];
  for (const f of list) {
    signal?.throwIfAborted();
    const key = path.relative(modelsDir, f.dest);
    const start = done;
    try {
      ownedPath(modelsDir, f.dest);
      ownedPath(modelsDir, `${f.dest}.part`);
      const stat = fileStat(f.dest);
      if (!forceVerify && stat?.size === String(f.size) && cacheMatches(verified[key], f, stat)) {
        done += f.size;
        onProgress({ done, total, file: key, state: "present" });
        continue;
      }
      // Revoke BEFORE hashing/network work, including on a failed repair.
      if (Object.hasOwn(verified, key)) { delete verified[key]; saveVerified(modelsDir, verified); }
      // Hashing a file already here takes minutes for the big ones and moves
      // no bytes -- the first update after 0.4.3 does it for every file once
      // (older records hold no file identity). Said, so it is not read as a hang.
      if (stat?.size === String(f.size)) onProgress({ done, total, file: key, state: "verifying" });
      const present = await verifiedStat(f, f.dest, signal);
      if (present) {
        verified[key] = recordFor(f, present);
        saveVerified(modelsDir, verified);
        done += f.size;
        onProgress({ done, total, file: key, state: "present" });
        continue;
      }
      const installed = await fetchFile(f, { signal, onBytes: n => { done += n; onProgress({ done, total, file: key, state: "downloading" }); } });
      done = start + f.size;
      verified[key] = recordFor(f, installed);
      saveVerified(modelsDir, verified);
      onProgress({ done, total, file: key, state: "verified" });
    } catch (e) {
      if (Object.hasOwn(verified, key)) { delete verified[key]; saveVerified(modelsDir, verified); }
      if (signal && signal.aborted) throw e;
      done = start + f.size;
      failed.push(e.message);
      onProgress({ done, total, file: key, state: "failed", error: e.message });
    }
  }
  signal?.throwIfAborted();
  // seed-vc's hub cache resolves "main" through refs/.
  for (const m of entriesFor(lock, kinds).filter(m => m.layout === "hf-cache")) {
    for (const r of m.repos) {
      const refs = path.join(modelsDir, m.target, `models--${r.repo.replace("/", "--")}`, "refs");
      ownedPath(modelsDir, path.join(refs, "main"));
      fs.mkdirSync(refs, { recursive: true });
      fs.writeFileSync(path.join(refs, "main"), r.revision);
    }
  }
  return { ok: !failed.length, failed, total };
}

module.exports = { files, licences, download, verify, BACKEND };

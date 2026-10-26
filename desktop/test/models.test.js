"use strict";
// Tiny pinned manifests, temporary installs, and loopback-only downloads.
const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const models = require("../src/install/models");

const bytes = Buffer.from("a small pinned model fixture\n");
const digest = (data, algo = "sha256") => crypto.createHash(algo).update(data).digest("hex");
function manifest(data = bytes, algo = "sha256", layout = "local-dir") {
  const file = { path: "weights.bin", size: data.length,
    [algo === "sha256" ? "sha256" : "git_sha1"]: algo === "sha256" ? digest(data) :
      digest(Buffer.concat([Buffer.from(`blob ${data.length}\0`), data]), "sha1") };
  const repo = { repo: "fixture/model", revision: "a".repeat(40), files: [file] };
  return { models: [{ id: "fixture", backends: ["qwen"], target: "fixture", layout,
    ...(layout === "hf-cache" ? { repos: [repo] } : repo) }] };
}

async function fixture(t, handler) {
  const modelsDir = fs.mkdtempSync(path.join(os.tmpdir(), "model-integrity-"));
  t.after(() => fs.rmSync(modelsDir, { recursive: true, force: true }));
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push({ url: req.url, range: req.headers.range });
    if (handler) handler(req, res);
    else res.end(bytes);
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  const realFetch = global.fetch;
  t.mock.method(global, "fetch", (url, options) => {
    assert.match(url, /^https:\/\/huggingface\.co\/fixture\/model\/resolve\/[a-f0-9]{40}\//);
    return realFetch(`http://127.0.0.1:${server.address().port}${new URL(url).pathname}`, options);
  });
  const lock = manifest();
  const args = { lock, kinds: ["tts"], modelsDir };
  const file = models.files(lock, args.kinds, modelsDir)[0];
  const cache = () => JSON.parse(fs.readFileSync(path.join(modelsDir, ".verified.json"), "utf8"));
  const put = (data, dest = file.dest) => {
    fs.mkdirSync(path.dirname(dest), { recursive: true }); fs.writeFileSync(dest, data);
  };
  return { args, file, requests, cache, put };
}

test("explicit repair detects same-size corruption despite a prior verification record", async t => {
  const f = await fixture(t);
  f.put(Buffer.alloc(bytes.length, "x"));
  fs.writeFileSync(path.join(f.args.modelsDir, ".verified.json"), JSON.stringify({ "fixture/weights.bin": f.file.sha256 }));
  const result = await models.download({ ...f.args, forceVerify: true });
  assert.equal(result.ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes, "cached checksum silently accepted corrupted bytes");
  // Re-downloaded whole. Once (2026-10-25, a loaded gate run) this saw two
  // requests -- not reproduced in 55 runs; most likely the HTTP client
  // re-sending a GET whose connection dropped. Any number of full GETs of
  // the one file is a repair; a ranged one would resume the corrupt bytes.
  assert.ok(f.requests.length >= 1, "nothing was downloaded");
  assert.ok(f.requests.every(r => r.range === undefined && r.url === f.requests[0].url), JSON.stringify(f.requests));
});

test("explicit repair hashes bytes even when cached metadata matches", async t => {
  const f = await fixture(t);
  assert.equal((await models.download(f.args)).ok, true);
  f.put(Buffer.alloc(bytes.length, "x"));
  // Simulate metadata that cannot distinguish changed contents. A full check
  // must ignore even a record that passes the normal performance-cache policy.
  const cache = f.cache();
  const stat = fs.lstatSync(f.file.dest, { bigint: true });
  for (const k of Object.keys(cache["fixture/weights.bin"].stat)) cache["fixture/weights.bin"].stat[k] = String(stat[k]);
  fs.writeFileSync(path.join(f.args.modelsDir, ".verified.json"), JSON.stringify(cache));
  const states = [];
  assert.equal((await models.download({ ...f.args, forceVerify: true, onProgress: p => states.push(p.state) })).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
  assert.equal(f.requests.length, 2);
  assert.equal(states.at(-1), "verified");
});

test("normal runs reuse an unchanged cache without reading model bytes or downloading", async t => {
  const f = await fixture(t);
  f.put(bytes);
  assert.equal((await models.download(f.args)).ok, true);
  const read = fs.createReadStream;
  let reads = 0;
  t.mock.method(fs, "createReadStream", (...args) => { reads++; return read(...args); });
  const states = [];
  assert.equal((await models.download({ ...f.args, onProgress: p => states.push(p.state) })).ok, true);
  assert.equal(reads, 0);
  assert.equal(f.requests.length, 0);
  assert.deepEqual(states, ["present"]);
  assert.equal((await models.download({ ...f.args, forceVerify: true })).ok, true);
  assert.equal(reads, 1, "explicit verification reused the cache");
});

test("same-size writes invalidate the normal metadata cache, even with restored mtime", async t => {
  const f = await fixture(t);
  await models.download(f.args);
  const stat = fs.statSync(f.file.dest);
  f.put(Buffer.alloc(bytes.length, "x"));
  fs.utimesSync(f.file.dest, stat.atime, stat.mtime);
  assert.equal((await models.download(f.args)).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
  assert.equal(f.requests.length, 2);
});

test("legacy checksum strings migrate after hashing, and malformed cache data is ignored", async t => {
  const f = await fixture(t);
  f.put(bytes);
  const cacheFile = path.join(f.args.modelsDir, ".verified.json");
  const read = fs.createReadStream;
  let reads = 0;
  t.mock.method(fs, "createReadStream", (...args) => { reads++; return read(...args); });
  for (const value of [{ "fixture/weights.bin": f.file.sha256 }, null, [], "old", "{broken"]) {
    fs.writeFileSync(cacheFile, typeof value === "string" && value === "{broken" ? value : JSON.stringify(value));
    assert.equal((await models.download(f.args)).ok, true);
    assert.equal(f.cache()["fixture/weights.bin"].checksum, f.file.sha256);
  }
  assert.equal(reads, 5);
  assert.equal(f.requests.length, 0);
});

test("revision changes invalidate the cache and keep the pinned URL", async t => {
  const f = await fixture(t);
  await models.download(f.args);
  f.args.lock.models[0].revision = "b".repeat(40);
  const read = fs.createReadStream;
  let reads = 0;
  t.mock.method(fs, "createReadStream", (...args) => { reads++; return read(...args); });
  assert.equal((await models.download(f.args)).ok, true);
  assert.equal(reads, 1);
  assert.equal(f.cache()["fixture/weights.bin"].revision, "b".repeat(40));
  fs.unlinkSync(f.file.dest);
  await models.download(f.args);
  assert.match(f.requests.at(-1).url, new RegExp(`/resolve/${"b".repeat(40)}/weights.bin$`));
});

test("truncated installed files are repaired and unowned files/cache records survive", async t => {
  const f = await fixture(t);
  await models.download(f.args);
  f.put(bytes.subarray(0, 7));
  const unrelated = path.join(f.args.modelsDir, "personal-model.bin");
  fs.writeFileSync(unrelated, "keep me");
  const cacheFile = path.join(f.args.modelsDir, ".verified.json");
  fs.writeFileSync(cacheFile, JSON.stringify({ ...f.cache(), "personal-model.bin": "untouched" }));
  assert.equal((await models.download({ ...f.args, forceVerify: true })).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
  assert.equal(fs.readFileSync(unrelated, "utf8"), "keep me");
  assert.equal(f.cache()["personal-model.bin"], "untouched");
});

test("a checksum failure revokes prior verification, removes bad .part, and never promotes it", async t => {
  const f = await fixture(t, (req, res) => res.end(Buffer.alloc(bytes.length, "x")));
  f.put(bytes);
  await models.download(f.args);
  f.put(Buffer.alloc(bytes.length, "y"));
  const states = [];
  const result = await models.download({ ...f.args, forceVerify: true, onProgress: p => states.push(p.state) });
  assert.equal(result.ok, false);
  assert.match(result.failed[0], /checksum does not match/);
  assert.equal(f.cache()["fixture/weights.bin"], undefined);
  assert.equal(fs.existsSync(`${f.file.dest}.part`), false);
  assert.deepEqual(fs.readFileSync(f.file.dest), Buffer.alloc(bytes.length, "y"), "unchecked bytes were promoted");
  assert.equal(states.at(-1), "failed");
  assert.ok(!states.includes("verified") && !states.includes("present"));
});

test("failed repair does not retain cache, and a later successful repair records verified bytes", async t => {
  let fail = true;
  const f = await fixture(t, (req, res) => { if (fail) { res.statusCode = 503; res.end(); } else res.end(bytes); });
  f.put(bytes);
  await models.download(f.args);
  f.put(Buffer.alloc(bytes.length, "x"));
  assert.equal((await models.download(f.args)).ok, false);
  assert.equal(f.cache()["fixture/weights.bin"], undefined);
  fail = false;
  assert.equal((await models.download({ ...f.args, forceVerify: true })).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
  assert.equal(f.cache()["fixture/weights.bin"].checksum, f.file.sha256);
});

test("complete and oversized partial downloads are verified or restarted", async t => {
  const f = await fixture(t);
  f.put(bytes, `${f.file.dest}.part`);
  assert.equal((await models.download(f.args)).ok, true);
  assert.equal(f.requests.length, 0);
  fs.unlinkSync(f.file.dest);
  f.put(Buffer.concat([bytes, bytes]), `${f.file.dest}.part`);
  assert.equal((await models.download(f.args)).ok, true);
  assert.equal(f.requests[0].range, undefined);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
});

test("a partial download resumes via a validated range and promotes atomically", async t => {
  const offset = 7;
  const f = await fixture(t, (req, res) => {
    assert.equal(req.headers.range, `bytes=${offset}-`);
    res.writeHead(206, { "content-range": `bytes ${offset}-${bytes.length - 1}/${bytes.length}` });
    res.end(bytes.subarray(offset));
  });
  f.put(bytes.subarray(0, offset), `${f.file.dest}.part`);
  const progress = [];
  assert.equal((await models.download({ ...f.args, onProgress: p => {
    progress.push(p);
    if (p.state === "downloading") assert.equal(fs.existsSync(f.file.dest), false);
  } })).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
  assert.equal(fs.existsSync(`${f.file.dest}.part`), false);
  assert.equal(progress.at(-1).done, bytes.length);
  assert.equal(progress.at(-1).total, bytes.length);
});

test("a server ignoring Range restarts the partial download from byte zero", async t => {
  const f = await fixture(t);
  f.put(bytes.subarray(0, 7), `${f.file.dest}.part`);
  assert.equal((await models.download(f.args)).ok, true);
  assert.equal(f.requests[0].range, "bytes=7-");
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
});

test("an invalid Content-Range leaves the partial bytes unmodified", async t => {
  const f = await fixture(t, (req, res) => {
    res.writeHead(206, { "content-range": `bytes 0-${bytes.length - 1}/${bytes.length}` }); res.end(bytes);
  });
  f.put(bytes.subarray(0, 7), `${f.file.dest}.part`);
  const result = await models.download(f.args);
  assert.equal(result.ok, false);
  assert.match(result.failed[0], /invalid Content-Range/);
  assert.deepEqual(fs.readFileSync(`${f.file.dest}.part`), bytes.subarray(0, 7));
  assert.equal(fs.existsSync(f.file.dest), false);
});

test("truncated HTTP responses fail without claiming repair and remain resumable", async t => {
  let first = true;
  const f = await fixture(t, (req, res) => {
    if (first) { first = false; res.end(bytes.subarray(0, 7)); }
    else {
      assert.equal(req.headers.range, "bytes=7-");
      res.writeHead(206, { "content-range": `bytes 7-${bytes.length - 1}/${bytes.length}` }); res.end(bytes.subarray(7));
    }
  });
  const result = await models.download(f.args);
  assert.equal(result.ok, false);
  assert.match(result.failed[0], /got 7 bytes, expected 29/);
  assert.equal(fs.existsSync(f.file.dest), false);
  assert.deepEqual(fs.readFileSync(`${f.file.dest}.part`), bytes.subarray(0, 7));
  assert.equal((await models.download(f.args)).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
});

test("a dropped HTTP connection preserves partial bytes for a subsequent ranged repair", async t => {
  let first = true;
  const f = await fixture(t, (req, res) => {
    if (first) {
      first = false;
      res.writeHead(200, { "content-length": bytes.length });
      res.write(bytes.subarray(0, 7));
      const timer = setTimeout(() => res.destroy(), 30);
      res.on("close", () => clearTimeout(timer));
    } else {
      assert.equal(req.headers.range, "bytes=7-");
      res.writeHead(206, { "content-range": `bytes 7-${bytes.length - 1}/${bytes.length}` });
      res.end(bytes.subarray(7));
    }
  });
  assert.equal((await models.download(f.args)).ok, false);
  assert.equal(fs.existsSync(f.file.dest), false);
  assert.deepEqual(fs.readFileSync(`${f.file.dest}.part`), bytes.subarray(0, 7));
  assert.equal((await models.download({ ...f.args, forceVerify: true })).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
});

test("cancellation during streaming rejects, preserves partial bytes, and can resume", async t => {
  let first = true;
  const f = await fixture(t, (req, res) => {
    if (first) { first = false; res.write(bytes.subarray(0, 7)); }
    else {
      assert.equal(req.headers.range, "bytes=7-");
      res.writeHead(206, { "content-range": `bytes 7-${bytes.length - 1}/${bytes.length}` }); res.end(bytes.subarray(7));
    }
  });
  f.put(bytes);
  await models.download(f.args);
  f.put(Buffer.alloc(bytes.length, "x"));
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(new Error("fixture timed out")), 5000);
  const poll = setInterval(() => {
    if (fs.existsSync(`${f.file.dest}.part`) && fs.statSync(`${f.file.dest}.part`).size === 7) controller.abort();
  }, 5);
  try {
    await assert.rejects(models.download({ ...f.args, forceVerify: true, signal: controller.signal }), { name: "AbortError" });
  } finally { clearTimeout(timeout); clearInterval(poll); }
  assert.equal(f.cache()["fixture/weights.bin"], undefined);
  assert.deepEqual(fs.readFileSync(`${f.file.dest}.part`), bytes.subarray(0, 7));
  assert.deepEqual(fs.readFileSync(f.file.dest), Buffer.alloc(bytes.length, "x"));
  assert.equal((await models.download({ ...f.args, forceVerify: true })).ok, true);
  assert.deepEqual(fs.readFileSync(f.file.dest), bytes);
});

test("cancellation during hashing revokes verification and does not fetch or promote", async t => {
  const f = await fixture(t);
  f.put(bytes);
  await models.download(f.args);
  const controller = new AbortController();
  const read = fs.createReadStream;
  t.mock.method(fs, "createReadStream", (...args) => {
    const stream = read(...args);
    stream.once("data", () => controller.abort());
    return stream;
  });
  await assert.rejects(models.download({ ...f.args, forceVerify: true, signal: controller.signal }), { name: "AbortError" });
  assert.equal(f.cache()["fixture/weights.bin"], undefined);
  assert.equal(f.requests.length, 0);
});

test("an already aborted explicit repair invalidates selected records before rejecting", async t => {
  const f = await fixture(t);
  f.put(bytes);
  await models.download(f.args);
  await assert.rejects(models.download({ ...f.args, forceVerify: true, signal: AbortSignal.abort() }), { name: "AbortError" });
  assert.equal(f.cache()["fixture/weights.bin"], undefined);
});

test("a file changing during verification fails clearly and loses its cached record", async t => {
  const f = await fixture(t);
  f.put(bytes);
  await models.download(f.args);
  const read = fs.createReadStream;
  t.mock.method(fs, "createReadStream", (...args) => {
    const stream = read(...args);
    stream.once("data", () => fs.appendFileSync(f.file.dest, "changed"));
    return stream;
  });
  const result = await models.download({ ...f.args, forceVerify: true });
  assert.equal(result.ok, false);
  assert.match(result.failed[0], /file changed during verification/);
  assert.equal(f.cache()["fixture/weights.bin"], undefined);
  assert.equal(f.requests.length, 0);
});

test("a failed file does not stop verification and repair of another selected file", async t => {
  const f = await fixture(t, (req, res) => {
    if (req.url.endsWith("weights.bin")) { res.statusCode = 503; res.end(); }
    else res.end(bytes);
  });
  f.args.lock.models[0].files.push({ ...f.args.lock.models[0].files[0], path: "other.bin" });
  const result = await models.download({ ...f.args, forceVerify: true });
  assert.equal(result.ok, false);
  assert.equal(result.failed.length, 1);
  assert.match(result.failed[0], /weights.bin: HTTP 503/);
  assert.deepEqual(fs.readFileSync(path.join(f.args.modelsDir, "fixture/other.bin")), bytes);
  assert.equal(f.cache()["fixture/other.bin"].checksum, f.file.sha256);
  assert.equal(f.cache()["fixture/weights.bin"], undefined);
});

test("SHA-256 and Git blob SHA-1 verification check both size and bytes", async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "model-hash-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  for (const algo of ["sha256", "git_sha1"]) {
    const f = models.files(manifest(bytes, algo), ["tts"], dir)[0];
    fs.mkdirSync(path.dirname(f.dest), { recursive: true });
    fs.writeFileSync(f.dest, bytes);
    assert.equal(await models.verify(f, f.dest), true);
    fs.writeFileSync(f.dest, Buffer.alloc(bytes.length, "x"));
    assert.equal(await models.verify(f, f.dest), false);
    fs.writeFileSync(f.dest, bytes.subarray(0, 7));
    assert.equal(await models.verify(f, f.dest), false);
    assert.equal(await models.verify(f, `${f.dest}.missing`), false);
  }
});

test("flat and HF-cache layouts repair pinned files and preserve offline revision refs", async t => {
  const f = await fixture(t);
  for (const layout of ["flat", "hf-cache"]) {
    const args = { ...f.args, lock: manifest(bytes, "git_sha1", layout) };
    assert.equal((await models.download({ ...args, forceVerify: true })).ok, true);
    const file = models.files(args.lock, args.kinds, args.modelsDir)[0];
    assert.deepEqual(fs.readFileSync(file.dest), bytes);
    if (layout === "hf-cache") assert.equal(fs.readFileSync(path.join(args.modelsDir,
      "fixture/models--fixture--model/refs/main"), "utf8"), "a".repeat(40));
  }
});

test("repair refuses path escapes and symlinked destinations/partials without touching their targets", async t => {
  const f = await fixture(t);
  f.args.lock.models[0].target = "../outside";
  await assert.rejects(models.download(f.args), /outside models/);
  f.args.lock.models[0].target = "fixture";
  const unrelated = path.join(f.args.modelsDir, "personal-model.bin");
  fs.writeFileSync(unrelated, "keep me");
  fs.mkdirSync(path.dirname(f.file.dest), { recursive: true });
  for (const dest of [f.file.dest, `${f.file.dest}.part`]) {
    fs.symlinkSync(unrelated, dest);
    const result = await models.download({ ...f.args, forceVerify: true });
    assert.equal(result.ok, false);
    assert.match(result.failed[0], /symbolic link/);
    assert.equal(fs.readFileSync(unrelated, "utf8"), "keep me");
    fs.unlinkSync(dest);
  }
  assert.equal(f.requests.length, 0);
});

test("a models folder that is itself a link works; links inside it are still refused", async t => {
  // Review 2026-10-13: <install>/models linked to another disk failed every file.
  const f = await fixture(t);
  const real = f.args.modelsDir;
  const link = `${real}-link`;
  fs.symlinkSync(real, link);
  t.after(() => fs.rmSync(link, { force: true }));
  const args = { ...f.args, modelsDir: link };
  const file = models.files(args.lock, args.kinds, link)[0];
  const states = [];
  const first = await models.download({ ...args, onProgress: p => states.push(p.state) });
  assert.equal(first.ok, true, first.failed.join("\n"));
  assert.deepEqual(fs.readFileSync(path.join(real, "fixture", "weights.bin")), bytes);

  // A legacy record (a bare checksum): re-hashed once, and said so first.
  fs.writeFileSync(path.join(real, ".verified.json"), JSON.stringify({ "fixture/weights.bin": file.sha256 }));
  states.length = 0;
  const again = await models.download({ ...args, onProgress: p => states.push(p.state) });
  assert.equal(again.ok, true);
  assert.deepEqual(states, ["verifying", "present"]);
  assert.equal(f.requests.length, 1, "nothing downloaded twice");
});

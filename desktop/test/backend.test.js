"use strict";
// node --test test/   (from desktop/)
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const backend = require("../src/backend");

const FAKE = path.join(__dirname, "fixtures", "fake-server.js");

function freePort() {
  return new Promise(resolve => {
    const s = net.createServer().listen(0, "127.0.0.1", () => { const { port } = s.address(); s.close(() => resolve(port)); });
  });
}

function serve(handler) {
  return new Promise(resolve => {
    const s = http.createServer(handler).listen(0, "127.0.0.1", () => resolve(s));
  });
}

const json = (res, status, body) => { res.statusCode = status; res.setHeader("content-type", "application/json"); res.end(JSON.stringify(body)); };

function tmp() { return fs.mkdtempSync(path.join(os.tmpdir(), "studio-desktop-")); }

function owned(port, mode = "") {
  const dir = tmp();
  return new backend.OwnedServer({
    repo: dir, logFile: path.join(dir, "logs", "server.log"), stateFile: path.join(dir, "server.json"), port,
    command: process.execPath, args: [FAKE, String(port), ...(mode ? [mode] : [])],
  });
}

test("nothing listening is 'none'", async () => {
  // freePort() frees the port it found, and test files run in parallel: once
  // (2026-10-25) another file's server took it before the probe and answered
  // ("foreign"). A port something took is not this case -- try another.
  let state;
  for (let i = 0; i < 5 && state !== "none"; i++) state = (await backend.probe(await freePort())).state;
  assert.equal(state, "none");
});

test("our server is 'studio' with its identity", async () => {
  const s = await serve((req, res) => json(res, 200, { app: "audiobook-studio", version: "1", pid: 42, jobs: [] }));
  try {
    const r = await backend.probe(s.address().port);
    assert.equal(r.state, "studio");
    assert.equal(r.identity.pid, 42);
  } finally { s.close(); }
});

test("a server from before /api/identity is still recognised", async () => {
  const s = await serve((req, res) => (req.url === "/api/jobs/active" ? json(res, 200, { jobs: [] }) : json(res, 404, {})));
  try {
    const r = await backend.probe(s.address().port);
    assert.deepEqual([r.state, r.identity], ["studio", null]);
  } finally { s.close(); }
});

test("anything else on the port is 'foreign'", async () => {
  const other = await serve((req, res) => { res.end("<html>a router admin page</html>"); });
  const lookalike = await serve((req, res) => json(res, 200, { app: "something-else" }));
  const notFound = await serve((req, res) => json(res, 404, {}));
  try {
    for (const s of [other, lookalike, notFound]) assert.equal((await backend.probe(s.address().port)).state, "foreign");
  } finally { other.close(); lookalike.close(); notFound.close(); }
});

test("a port that accepts but never answers is 'foreign', not a hang", async () => {
  const s = await serve(() => { /* never responds */ });
  try {
    const r = await backend.probe(s.address().port, 300);
    assert.deepEqual([r.state, r.detail], ["foreign", "not answering"]);
  } finally { s.closeAllConnections(); s.close(); }
});

test("a started server is ready with its own pid, and stop reaches its children", async () => {
  const port = await freePort();
  const srv = owned(port, "slow");
  const pidfile = path.join(srv.repo, "grandchild.pid");
  process.env.FAKE_GRANDCHILD_PIDFILE = pidfile;
  try {
    const pid = srv.start();
    assert.ok(fs.existsSync(srv.stateFile), "the pid was not recorded for a later launch");
    const identity = await srv.waitReady(10000);
    assert.equal(identity.pid, pid);
    const grandchild = Number(fs.readFileSync(pidfile, "utf8"));
    assert.ok(backend.alive(grandchild));
    await srv.stop(3000);
    assert.ok(!backend.alive(pid), "the server survived stop()");
    assert.ok(!backend.alive(grandchild), "stop() left a child of the server running");
    assert.ok(!fs.existsSync(srv.stateFile), "a stopped server is still recorded");
    assert.equal((await backend.probe(port)).state, "none");
  } finally { delete process.env.FAKE_GRANDCHILD_PIDFILE; await srv.stop(1000); }
});

test("a server that dies while starting is reported with its log", async () => {
  const srv = owned(await freePort(), "die");
  srv.start();
  await assert.rejects(srv.waitReady(10000), err => /stopped while starting/.test(err.message) && /fake import error/.test(err.message));
});

test("another Studio server winning the port is not mistaken for ours", async () => {
  const port = await freePort();
  const squatter = await serve((req, res) => json(res, 200, { app: "audiobook-studio", pid: 1, jobs: [] }));
  await new Promise(r => squatter.close(r));
  const impostor = await new Promise(resolve => {
    const s = http.createServer((req, res) => json(res, 200, { app: "audiobook-studio", pid: 999999, jobs: [] }))
      .listen(port, "127.0.0.1", () => resolve(s));
  });
  const srv = owned(port, "slow");
  try {
    srv.start();
    await assert.rejects(srv.waitReady(10000), /took port/);
  } finally { await srv.stop(1000); impostor.close(); }
});

test("a server left running is adopted only by its own pid", async () => {
  const port = await freePort();
  const first = owned(port);
  const pid = first.start();
  try {
    await first.waitReady(10000);
    first.detach();                 // "keep running in the background"
    const later = new backend.OwnedServer({ repo: null, logFile: first.logFile, stateFile: first.stateFile, port });
    assert.equal(later.adopt({ pid: pid + 1 }), false, "adopted a server with a different pid");
    assert.equal(later.adopt({ pid }), true);
    await later.stop(3000);
    assert.ok(!backend.alive(pid));
  } finally { try { process.kill(-pid, "SIGKILL"); } catch { /* gone */ } }
});

test("the checkout is recognised by an executable run.sh, web/server.py and lib/", () => {
  const dir = tmp();
  assert.equal(backend.isRepo(dir), false);
  fs.writeFileSync(path.join(dir, "run.sh"), "");
  fs.mkdirSync(path.join(dir, "web"));
  fs.writeFileSync(path.join(dir, "web", "server.py"), "");
  fs.mkdirSync(path.join(dir, "lib"));
  assert.equal(backend.isRepo(dir), false, "run.sh is not executable");
  fs.chmodSync(path.join(dir, "run.sh"), 0o755);
  assert.equal(backend.findRepo([null, "/nonexistent", dir]), dir);
});

test("a password- or link-protected Studio server is 'locked', not foreign", async () => {
  const password = await serve((req, res) => {
    res.statusCode = 401; res.setHeader("www-authenticate", 'Basic realm="AudioHearth", charset="UTF-8"'); res.end("");
  });
  // A server from before the rename still names the old realm.
  const oldName = await serve((req, res) => {
    res.statusCode = 401; res.setHeader("www-authenticate", 'Basic realm="Audiobook Studio", charset="UTF-8"'); res.end("");
  });
  const link = await serve((req, res) => { res.statusCode = 403; res.end("<h1>This link is incomplete</h1>"); });
  const otherAuth = await serve((req, res) => { res.statusCode = 401; res.setHeader("www-authenticate", 'Basic realm="Router"'); res.end(""); });
  try {
    assert.equal((await backend.probe(password.address().port)).state, "locked");
    assert.equal((await backend.probe(oldName.address().port)).state, "locked");
    assert.equal((await backend.probe(link.address().port)).state, "locked");
    assert.equal((await backend.probe(otherAuth.address().port)).state, "foreign");
  } finally { password.close(); oldName.close(); link.close(); otherAuth.close(); }
});

test("a run.sh that cannot be executed is reported with the reason", async () => {
  const srv = owned(await freePort());
  srv.command = path.join(srv.repo, "run.sh");
  srv.args = [];
  fs.writeFileSync(srv.command, "#!/bin/sh\n");            // no exec bit
  srv.start();
  await assert.rejects(srv.waitReady(5000), /stopped while starting[\s\S]*Permission denied/);
});

test("the access settings are not passed to a server the app starts", async () => {
  const port = await freePort();
  const srv = owned(port);
  const script = path.join(srv.repo, "env.js");
  fs.writeFileSync(script, `require("node:fs").writeFileSync(process.argv[2], JSON.stringify(process.env))`);
  srv.args = [script, path.join(srv.repo, "env.json")];
  process.env.AUDIOBOOK_PASSWORD = "secret";
  try {
    srv.start();
    for (let i = 0; i < 50 && !fs.existsSync(path.join(srv.repo, "env.json")); i++) await backend.sleep(50);
    const env = JSON.parse(fs.readFileSync(path.join(srv.repo, "env.json"), "utf8"));
    assert.equal(env.AUDIOBOOK_PASSWORD, undefined);
    assert.equal(env.PYTHONUNBUFFERED, "1");
  } finally { delete process.env.AUDIOBOOK_PASSWORD; await srv.stop(1000); }
});

test("a stale server object does not delete the record of the one that replaced it", async () => {
  const port = await freePort();
  const first = owned(port);
  first.start();
  await first.waitReady(10000);
  const firstPid = first.pid;
  await first.stop(3000);
  const second = new backend.OwnedServer({ repo: first.repo, logFile: first.logFile, stateFile: first.stateFile, port,
    command: process.execPath, args: first.args });
  second.start();
  try {
    await second.waitReady(10000);
    first.pid = null;
    first.lastPid = firstPid;
    first.forget();                    // e.g. a late exit handler of the old one
    assert.equal(second.recall()?.pid, second.pid, "the new server's record was deleted");
  } finally { await second.stop(3000); }
});

// -- the container stack (ComposeServer), against fake podman/podman-compose --

const FAKEBIN = path.join(__dirname, "fixtures", "fakebin");

async function withFakeStack(fn) {
  const dir = tmp();
  const port = await freePort();
  const runtime = path.join(dir, "run");
  fs.mkdirSync(runtime, { recursive: true });
  const compose = path.join(dir, "compose.studio.yaml");
  fs.writeFileSync(compose, "name: audiobook-studio\n");
  const envKeys = ["PATH", "XDG_RUNTIME_DIR", "FAKE_STATE", "FAKE_PORT", "FAKE_STUCK", "FAKE_INSPECT", "FAKE_UNAVAILABLE", "FAKE_DOWN_FAILED", "FAKE_MODEL_IDS", "FAKE_LIST_FAILED"];
  const saved = Object.fromEntries(envKeys.map(k => [k, process.env[k]]));
  for (const k of envKeys.filter(k => k.startsWith("FAKE_"))) delete process.env[k];
  Object.assign(process.env, { PATH: `${FAKEBIN}:${process.env.PATH}`, XDG_RUNTIME_DIR: runtime,
    FAKE_STATE: path.join(dir, "container.pid"), FAKE_PORT: String(port) });
  const stack = () => new backend.ComposeServer({ composeFile: compose, logFile: path.join(dir, "logs", "server.log"),
    stateFile: path.join(dir, "server.json"), port });
  try { await fn({ dir, port, stack }); }
  finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
    try { process.kill(-Number(fs.readFileSync(path.join(dir, "container.pid"), "utf8")), "SIGKILL"); } catch { /* */ }
  }
}

test("the stack starts, is alive despite podman's stderr noise, and stops", async () => {
  await withFakeStack(async ({ port, stack }) => {
    const s = stack();
    await s.start();
    const identity = await s.waitReady(10000);
    assert.equal(identity.container, true);
    assert.ok(await s.checkAlive(), "a running container read as stopped (stderr parsed as the answer)");
    assert.equal(s.recall().instance, identity.instance);
    await s.stop();
    assert.equal((await backend.probe(port)).state, "none");
    assert.equal(s.recall(), null);
  });
});

test("a stack left running is adopted by its instance, not by pid 1", async () => {
  await withFakeStack(async ({ stack }) => {
    const first = stack();
    await first.start();
    const identity = await first.waitReady(10000);
    first.detach();
    const later = stack();
    assert.equal(later.adopt({ ...identity, instance: "someone-else" }), false);
    assert.equal(later.adopt(identity), true);
    await later.stop();
  });
});

test("a ./run.sh server on the port is not taken for the container", async () => {
  await withFakeStack(async ({ port, stack }) => {
    const squatter = await new Promise(resolve => {
      const s = http.createServer((req, res) => json(res, 200, { app: "audiobook-studio", pid: 4242, instance: "x", jobs: [] }))
        .listen(port, "127.0.0.1", () => resolve(s));
    });
    const s = stack();
    try {
      await s.start();
      await assert.rejects(s.waitReady(5000), /Another AudioHearth server \(pid 4242, not the container\)/);
    } finally { squatter.close(); await s.stop(); }
  });
});

test("a podman that cannot say does not make a running stack read as dead", async () => {
  await withFakeStack(async ({ stack }) => {
    const s = stack();
    await s.start();
    await s.waitReady(10000);
    process.env.FAKE_INSPECT = "garbage";
    try {
      assert.equal(await s.inspect(), null);
      assert.equal(await s.checkAlive(), true, "one unclear answer dropped a live server");
    } finally { delete process.env.FAKE_INSPECT; }
    await s.stop();
    assert.equal(await s.inspect(), false, "'no such object' is a definite no");
  });
});

test("a container that will not stop is reported, and its record kept", async () => {
  await withFakeStack(async ({ stack }) => {
    const s = stack();
    await s.start();
    await s.waitReady(10000);
    process.env.FAKE_STUCK = "1";
    try {
      await assert.rejects(s.stop(), /could not be stopped/);
      assert.ok(s.recall(), "the ownership record was deleted although the container still runs");
    } finally { delete process.env.FAKE_STUCK; }
    await s.stop();
    assert.equal(s.recall(), null);
  });
});

test("the model servers can be stopped from the host, by compose project", async () => {
  await withFakeStack(async ({ dir, stack }) => {
    process.env.FAKE_MODEL_IDS = "aaa bbb";
    try {
      const r = await stack().stopModelServersFromHost("ai-tts");
      assert.ok(r.ok);
      const calls = fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8");
      assert.match(calls, /ps -q --filter label=com.docker.compose.project=ai-tts/);
      assert.match(calls, /stop -t 10 aaa bbb/);
    } finally { delete process.env.FAKE_MODEL_IDS; }
  });
});

test("unknown inspection after failed shutdown retains ownership for retry", async () => {
  await withFakeStack(async ({ stack }) => {
    const s = stack();
    await s.start();
    await s.waitReady(10000);
    process.env.FAKE_STUCK = "1";
    process.env.FAKE_INSPECT = "garbage";
    try {
      await assert.rejects(s.stop(), /could not (be stopped|confirm)/i);
      assert.equal(s.pid, s.container);
      assert.ok(s.recall());
    } finally { delete process.env.FAKE_STUCK; delete process.env.FAKE_INSPECT; }
    await s.stop();
    assert.equal(s.recall(), null);
  });
});

test("stop reaches a child that outlives its launcher", async () => {
  const port = await freePort();
  const s = owned(port);
  const ready = path.join(s.repo, "orphan.pid");
  s.args = [path.join(__dirname, "fixtures", "orphan-server.js"), String(port), ready];
  const leader = s.start();
  let child;
  try {
    for (let i = 0; i < 100 && (!fs.existsSync(ready) || backend.alive(leader)); i++) await backend.sleep(25);
    child = Number(fs.readFileSync(ready, "utf8"));
    assert.equal(backend.alive(leader), false);
    assert.equal((await backend.probe(port)).state, "studio");
    await s.stop(150);
    assert.equal((await backend.probe(port)).state, "none", "surviving child still holds the port");
    assert.equal(s.recall(), null);
  } finally { try { process.kill(-leader, "SIGKILL"); } catch { /* fixture gone */ } }
});

for (const engine of ["podman", "docker"]) {
  test(`${engine}: unavailable engine keeps stop ownership across detach/adopt/retry`, async () => {
    await withFakeStack(async ({ dir, stack, port }) => {
      const first = stack();
      first.engine = engine;
      await first.start();
      const identity = await first.waitReady(10000);
      process.env.FAKE_UNAVAILABLE = "1";
      try {
        const began = Date.now();
        await assert.rejects(first.stop(), /inspection is unavailable/);
        assert.ok(Date.now() - began < 2000, "a failed engine inspection did not return promptly");
        assert.equal(first.pid, first.container);
        assert.equal(first.isAlive(), true);
        assert.equal(first.recall().stopPending, true);
        assert.equal(await first.inspect(), null);
        await assert.rejects(first.start(), /still owned/);
        first.detach();
        assert.equal((await backend.probe(port)).state, "studio");
        const later = stack();
        later.engine = engine;
        assert.equal(later.adopt(identity), true);
        await assert.rejects(later.stop(), /inspection is unavailable/);
        delete process.env.FAKE_UNAVAILABLE;
        await later.stop();
        assert.equal(later.recall(), null);
        assert.equal((await backend.probe(port)).state, "none");
        const calls = fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8");
        assert.doesNotMatch(calls, /\b(prune|system|--all)\b/);
      } finally { delete process.env.FAKE_UNAVAILABLE; first.detach(); }
    });
  });
}

test("unknown inspection after successful down still requires a confirmed retry", async () => {
  await withFakeStack(async ({ stack, port }) => {
    const s = stack();
    await s.start();
    await s.waitReady(10000);
    process.env.FAKE_INSPECT = "garbage";
    try {
      await assert.rejects(s.stop(), /Could not confirm/);
      assert.equal(s.pid, s.container);
      assert.ok(s.recall());
      assert.equal((await backend.probe(port)).state, "none");
    } finally { delete process.env.FAKE_INSPECT; }
    await s.stop();
    assert.equal(s.recall(), null);
  });
});

test("failed down falls back to removal of the recorded container ID", async () => {
  await withFakeStack(async ({ dir, stack, port }) => {
    const s = stack();
    await s.start();
    await s.waitReady(10000);
    const id = s.recall().containerId;
    process.env.FAKE_DOWN_FAILED = "1";
    try { await s.stop(); } finally { delete process.env.FAKE_DOWN_FAILED; }
    const calls = fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8");
    assert.ok(calls.includes(`rm -f -t 5 ${id}`));
    assert.equal(s.recall(), null);
    assert.equal((await backend.probe(port)).state, "none");
  });
});

test("a replaced container ID is never stopped or removed", async () => {
  await withFakeStack(async ({ dir, stack, port }) => {
    const s = stack();
    await s.start();
    await s.waitReady(10000);
    const id = s.containerId;
    fs.writeFileSync(path.join(dir, "container.pid.id"), "a".repeat(64));
    try {
      await assert.rejects(s.stop(), /replaced by another/);
      assert.equal((await backend.probe(port)).state, "studio");
      const calls = fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8");
      assert.doesNotMatch(calls, /\bdown\b|\brm -f\b/);
      assert.equal(s.recall().containerId, id);
    } finally { fs.writeFileSync(path.join(dir, "container.pid.id"), id); await s.stop(); }
  });
});

test("failed model-container listing never acts on partial IDs", async () => {
  await withFakeStack(async ({ dir, stack }) => {
    process.env.FAKE_MODEL_IDS = "unrelated-id";
    process.env.FAKE_LIST_FAILED = "1";
    const r = await stack().stopModelServersFromHost("fixture-models");
    assert.equal(r.ok, false);
    assert.doesNotMatch(fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8"), /^stop /m);
  });
});

test("a stopped inspection completes shutdown despite failed removal", async () => {
  await withFakeStack(async ({ stack }) => {
    const s = stack();
    await s.start();
    await s.waitReady(10000);
    // Simulate an engine confirming a stopped, still-present container.
    process.kill(-Number(fs.readFileSync(process.env.FAKE_STATE, "utf8")), "SIGKILL");
    await backend.sleep(50);
    process.env.FAKE_STUCK = "1";
    process.env.FAKE_INSPECT = "false";
    await s.stop();
    assert.equal(s.pid, null);
    assert.equal(s.recall(), null);
  });
});

test("Compose start/stop calls serialize and do not launch twice", async () => {
  await withFakeStack(async ({ dir, stack }) => {
    const s = stack();
    const a = s.start();
    const b = s.start();
    assert.equal(a, b);
    await a;
    await s.waitReady(10000);
    await assert.rejects(s.start(), /still owned/);
    await Promise.all([s.stop(), s.stop()]);
    const calls = fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8");
    assert.equal(calls.match(/ up -d/g).length, 1);
    assert.equal(calls.match(/ down -t/g).length, 1);
  });
});

test("Compose adoption refuses different installation/engine metadata", async () => {
  await withFakeStack(async ({ stack }) => {
    const first = stack();
    await first.start();
    const identity = await first.waitReady(10000);
    first.detach();
    try {
      for (const [key, value] of [["engine", "docker"], ["container", "unrelated"], ["project", "unrelated"], ["composeFile", "/tmp/unrelated.yaml"]]) {
        const later = stack();
        later[key] = value;
        assert.equal(later.adopt(identity), false, key);
      }
    } finally { await first.stop(); }
  });
});

test("orphaned process group is ready, retained on detach, adopted and escalated", async () => {
  const port = await freePort();
  const first = owned(port);
  const ready = path.join(first.repo, "orphan.pid");
  first.args = [path.join(__dirname, "fixtures", "orphan-server.js"), String(port), ready];
  const leader = first.start();
  let exits = 0;
  first.onExit = () => exits++;
  try {
    const identity = await first.waitReady(5000);
    for (let i = 0; i < 100 && backend.alive(leader); i++) await backend.sleep(25);
    assert.equal(backend.alive(leader), false);
    assert.equal(first.isAlive(), true);
    assert.equal(exits, 0, "a live child was announced as a server crash");
    first.detach();
    const later = new backend.OwnedServer({ repo: first.repo, logFile: first.logFile, stateFile: first.stateFile, port });
    assert.equal(later.adopt(identity), true);
    const began = Date.now();
    await later.stop(150);
    assert.ok(Date.now() - began < 2000, "bounded TERM/KILL cleanup took too long");
    assert.equal((await backend.probe(port)).state, "none");
    assert.equal(later.recall(), null);
  } finally { try { process.kill(-leader, "SIGKILL"); } catch { /* gone */ } }
});

test("PID/group identity mismatch preserves unrelated processes and retry state", async () => {
  const unrelated = owned(await freePort());
  unrelated.start();
  const identity = await unrelated.waitReady(10000);
  const stale = owned(unrelated.port);
  Object.assign(stale, { pid: unrelated.pid, birth: "wrong-birth", boot: unrelated.boot, ownerToken: "wrong-owner", members: [] });
  stale.remember();
  try {
    assert.equal(stale.adopt(identity), false);
    await assert.rejects(stale.stop(50), /Could not confirm ownership/);
    assert.equal(stale.recall().pid, unrelated.pid);
    assert.equal(unrelated.isAlive(), true);
    assert.equal((await backend.probe(unrelated.port)).state, "studio");
    assert.throws(() => stale.start(), /process state is unknown/);
  } finally { await unrelated.stop(1000); }
});

test("process signal failure retains the record and a retry succeeds", async t => {
  const s = owned(await freePort());
  s.start();
  await s.waitReady(10000);
  const kill = process.kill.bind(process);
  const mock = t.mock.method(process, "kill", (pid, signal) => {
    if (pid === -s.pid && signal === "SIGTERM") throw Object.assign(new Error("fixture permission denied"), { code: "EPERM" });
    return kill(pid, signal);
  });
  try {
    await assert.rejects(s.stop(50), /ownership record was kept/);
    assert.ok(s.recall());
    assert.equal(s.isAlive(), true);
  } finally { mock.mock.restore(); await s.stop(1000); }
});

test("a recorded server prevents duplicate launches from the same or a new object", async () => {
  const first = owned(await freePort());
  first.start();
  await first.waitReady(10000);
  const later = new backend.OwnedServer({ repo: first.repo, logFile: first.logFile, stateFile: first.stateFile, port: first.port });
  try {
    assert.throws(() => first.start(), /still owned/);
    assert.throws(() => later.start(), /still owned/);
    assert.equal(first.recall().pid, first.pid);
    await Promise.all([first.stop(1000), first.stop(1000)]);
    assert.equal(first.recall(), null);
  } finally { await first.stop(1000); }
});

test("legacy process records require a matching live instance before upgrading", async () => {
  const first = owned(await freePort());
  first.start();
  const identity = await first.waitReady(10000);
  const modern = first.recall();
  const { birth, boot, ownerToken, members, ...legacy } = modern;
  const later = new backend.OwnedServer({ repo: first.repo, logFile: first.logFile, stateFile: first.stateFile, port: first.port });
  first.detach();
  try {
    fs.writeFileSync(first.stateFile, JSON.stringify(legacy));
    assert.equal(later.adopt({ ...identity, instance: "other" }), false);
    assert.equal(later.adopt(identity), true);
    assert.ok(later.recall().birth);
    await later.stop(1000);
  } finally { await first.stop(1000); }
});

test("engine command timeout resolves even when a child inherited stdout", async () => {
  const dir = tmp();
  const pidfile = path.join(dir, "pipe-child.pid");
  const script = `const cp = require('node:child_process').spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], {stdio:['ignore', 1, 2]}); require('node:fs').writeFileSync(process.argv[1], String(cp.pid)); cp.unref(); process.exit(0);`;
  const began = Date.now();
  try {
    const r = await backend.run(process.execPath, ["-e", script, pidfile], { timeoutMs: 200 });
    assert.equal(r.timedOut, true);
    assert.equal(r.code, null);
    assert.ok(Date.now() - began < 2000);
  } finally {
    if (fs.existsSync(pidfile)) { try { process.kill(Number(fs.readFileSync(pidfile, "utf8")), "SIGKILL"); } catch { /* gone */ } }
  }
});

test("a fresh Compose object recovers an uncertain record before refusing a duplicate start", async () => {
  await withFakeStack(async ({ dir, stack, port }) => {
    const first = stack();
    await first.start();
    // Simulate exiting before waitReady recorded an HTTP instance.
    first.detach();
    const later = stack();
    process.env.FAKE_UNAVAILABLE = "1";
    try {
      await assert.rejects(later.start(), /previous container is still owned/);
      assert.equal(later.pid, later.container);
      assert.equal(later.recall().containerId, first.containerId);
      await assert.rejects(later.stop(), /inspection is unavailable/);
      delete process.env.FAKE_UNAVAILABLE;
      await later.stop();
      assert.equal(later.recall(), null);
      assert.equal((await backend.probe(port)).state, "none");
      const calls = fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8");
      assert.equal(calls.match(/ up -d/g).length, 1);
    } finally { delete process.env.FAKE_UNAVAILABLE; await first.stop(); }
  });
});

test("unavailable proc inspection refuses signals and keeps ownership", async t => {
  const s = owned(await freePort());
  s.start();
  await s.waitReady(10000);
  const read = fs.readdirSync;
  const mock = t.mock.method(fs, "readdirSync", (dir, ...args) => {
    if (dir === "/proc") throw Object.assign(new Error("fixture access denied"), { code: "EACCES" });
    return read(dir, ...args);
  });
  try {
    await assert.rejects(s.stop(50), /Could not confirm ownership/);
    assert.equal(s.isAlive(), true, "unknown must not report the server dead");
    assert.ok(s.recall());
    assert.equal((await backend.probe(s.port)).state, "studio");
  } finally { mock.mock.restore(); await s.stop(1000); }
});

test("simultaneous Compose objects cannot launch the same installation twice", async () => {
  await withFakeStack(async ({ dir, stack }) => {
    const first = stack();
    const later = stack();
    const starting = first.start();
    try {
      await assert.rejects(later.start(), /already starting/);
      await starting;
      await first.waitReady(10000);
      const calls = fs.readFileSync(path.join(dir, "container.pid.calls"), "utf8");
      assert.equal(calls.match(/ up -d/g).length, 1);
    } finally { await first.stop(); }
  });
});

test("a stale process object cannot overwrite a newer ownership record", async () => {
  const first = owned(await freePort());
  first.start();
  await first.waitReady(10000);
  const old = first.recall();
  await first.stop(1000);
  const second = new backend.OwnedServer({ repo: first.repo, logFile: first.logFile, stateFile: first.stateFile,
    port: first.port, command: first.command, args: first.args });
  second.start();
  await second.waitReady(10000);
  try {
    Object.assign(first, { pid: old.pid, birth: old.birth, boot: old.boot, ownerToken: old.ownerToken });
    first.remember();
    assert.equal(second.recall().ownerToken, second.ownerToken);
    await assert.rejects(first.stop(50), /belongs to another server/);
    assert.equal(second.recall().ownerToken, second.ownerToken);
    assert.equal(second.isAlive(), true);
  } finally { await second.stop(1000); }
});

// The installed setup and a checkout share server.json. A record left by the
// other mode was refused outright, so a stack record whose container was gone
// (a reboot, `podman rm`) blocked every dev start until the file was deleted by
// hand, and a dead run.sh record blocked every stack start. Now it is checked.
function devServer(stateFile, port) {
  const dir = tmp();
  return new backend.OwnedServer({ repo: dir, logFile: path.join(dir, "logs", "server.log"), stateFile, port,
    command: process.execPath, args: [FAKE, String(port)] });
}
const stackRecord = (stateFile, port) => fs.writeFileSync(stateFile, JSON.stringify({ mode: "compose", instance: "gone",
  compose: "/elsewhere/compose.studio.yaml", port, engine: "podman", container: "audiobook-studio", containerId: null,
  project: "audiobook-studio", stopPending: false }));

test("a stack record whose container is gone does not block a dev-server start", async () => {
  await withFakeStack(async ({ dir }) => {
    const stateFile = path.join(dir, "server.json"), port = await freePort();
    stackRecord(stateFile, port);
    const dev = devServer(stateFile, port);
    try {
      dev.start();
      await dev.waitReady(10000);
      assert.equal(dev.recall().mode, "run.sh", "the dev server's own record replaced the stale one");
    } finally { await dev.stop(1000); }
    assert.equal(dev.recall(), null);
  });
});

test("a stack record whose container runs, or cannot be checked, still blocks -- saying how to stop it", async () => {
  await withFakeStack(async ({ dir, port, stack }) => {
    const s = stack();
    await s.start();
    const stateFile = path.join(dir, "server.json");
    try {
      assert.throws(() => devServer(stateFile, port).start(), /container \(audiobook-studio\) is still running[\s\S]*podman stop audiobook-studio/);
      assert.equal(s.recall().mode, "compose", "the running container's record is kept");
    } finally { await s.stop(); }
    stackRecord(stateFile, port);
    process.env.FAKE_UNAVAILABLE = "1";
    try {
      assert.throws(() => devServer(stateFile, port).start(), /could not be checked/);
      assert.equal(JSON.parse(fs.readFileSync(stateFile, "utf8")).mode, "compose");
    } finally { delete process.env.FAKE_UNAVAILABLE; }
  });
});

test("a dead dev-server record does not block the installed app", async () => {
  await withFakeStack(async ({ dir, port, stack }) => {
    const stateFile = path.join(dir, "server.json");
    fs.writeFileSync(stateFile, JSON.stringify({ mode: "run.sh", pid: 2 ** 22 + 12345, instance: null, repo: "/old/checkout", port }));
    const s = stack();
    await s.start();
    try { assert.equal(s.recall().mode, "compose"); } finally { await s.stop(); }
  });
});

test("a live dev server blocks the installed app, and keeps its record", async () => {
  await withFakeStack(async ({ dir, stack }) => {
    const stateFile = path.join(dir, "server.json");
    const dev = devServer(stateFile, await freePort());
    dev.start();
    await dev.waitReady(10000);
    try {
      await assert.rejects(stack().start(), /development server started from .* is still running/);
      assert.equal(dev.recall().pid, dev.pid);
    } finally { await dev.stop(1000); }
  });
});

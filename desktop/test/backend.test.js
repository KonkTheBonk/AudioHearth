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
  assert.equal((await backend.probe(await freePort())).state, "none");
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
    res.statusCode = 401; res.setHeader("www-authenticate", 'Basic realm="Audiobook Studio", charset="UTF-8"'); res.end("");
  });
  const link = await serve((req, res) => { res.statusCode = 403; res.end("<h1>This link is incomplete</h1>"); });
  const otherAuth = await serve((req, res) => { res.statusCode = 401; res.setHeader("www-authenticate", 'Basic realm="Router"'); res.end(""); });
  try {
    assert.equal((await backend.probe(password.address().port)).state, "locked");
    assert.equal((await backend.probe(link.address().port)).state, "locked");
    assert.equal((await backend.probe(otherAuth.address().port)).state, "foreign");
  } finally { password.close(); link.close(); otherAuth.close(); }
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
  fs.mkdirSync(path.join(runtime, "podman"), { recursive: true });
  const sock = net.createServer().listen(path.join(runtime, "podman", "podman.sock"));
  await new Promise(r => sock.once("listening", r));
  const compose = path.join(dir, "compose.studio.yaml");
  fs.writeFileSync(compose, "name: audiobook-studio\n");
  const saved = { PATH: process.env.PATH, XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR };
  Object.assign(process.env, { PATH: `${FAKEBIN}:${process.env.PATH}`, XDG_RUNTIME_DIR: runtime,
    FAKE_STATE: path.join(dir, "container.pid"), FAKE_PORT: String(port) });
  const stack = () => new backend.ComposeServer({ composeFile: compose, logFile: path.join(dir, "logs", "server.log"),
    stateFile: path.join(dir, "server.json"), port });
  try { await fn({ dir, port, stack, sock: path.join(runtime, "podman", "podman.sock") }); }
  finally {
    Object.assign(process.env, saved);
    try { process.kill(Number(fs.readFileSync(path.join(dir, "container.pid"), "utf8")), "SIGKILL"); } catch { /* */ }
    sock.close();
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
      await assert.rejects(s.waitReady(5000), /Another Audiobook Studio server \(pid 4242, not the container\)/);
    } finally { squatter.close(); await s.stop(); }
  });
});

test("a socket path that podman turned into a directory is noticed before starting", async () => {
  await withFakeStack(async ({ sock, stack }) => {
    fs.unlinkSync(sock);
    fs.mkdirSync(sock);                       // what a bind mount of a missing file leaves behind
    const s = stack();
    // systemctl cannot restart a socket here, so this must fail loudly -- and
    // must have removed the empty directory rather than mounting it.
    await assert.rejects(s.start(), /Podman socket .* is missing/);
    assert.ok(!fs.existsSync(sock), "the empty directory was left in place");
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
      assert.match(calls, /ps -q --filter label=io.podman.compose.project=ai-tts/);
      assert.match(calls, /stop -t 10 aaa bbb/);
    } finally { delete process.env.FAKE_MODEL_IDS; }
  });
});

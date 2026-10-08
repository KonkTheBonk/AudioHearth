"use strict";
// The Audiobook Studio server, seen from the desktop app: find out who is on
// the port, start ./run.sh when nobody is, stop only what this app started.
//
// No Electron import here, so `node --test` can exercise all of it. Until the
// container stack exists this is the whole backend story; later the same
// start/stop/probe surface runs `docker compose` instead of run.sh.

const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { spawn } = require("node:child_process");

const HOST = "127.0.0.1";
// The server's origin guard accepts browser writes on port 8000 only
// (web/server.py _ALLOWED_ORIGIN_PORT), so the window must load exactly this.
const PORT = 8000;
const APP_ID = "audiobook-studio";

function getJson(port, route, timeoutMs) {
  return new Promise(resolve => {
    const req = http.get({ host: HOST, port, path: route, timeout: timeoutMs }, res => {
      let body = "";
      res.setEncoding("utf8");
      res.on("data", chunk => { if (body.length < 65536) body += chunk; });
      res.on("end", () => {
        let json = null;
        try { json = JSON.parse(body); } catch { /* not JSON */ }
        resolve({ status: res.statusCode, json, body, headers: res.headers });
      });
    });
    req.on("timeout", () => { req.destroy(); resolve({ error: "timeout" }); });
    req.on("error", err => resolve({ error: err.code || err.message }));
  });
}

// Who answers on `port`:
//   {state: "studio", identity}  -- our server (identity null: a server from
//                                   before /api/identity existed)
//   {state: "locked"}            -- our server, behind AUDIOBOOK_PASSWORD or
//                                   AUDIOBOOK_LINK_TOKEN: the window cannot sign in
//   {state: "none"}              -- nothing listening
//   {state: "foreign", detail}   -- something else, or something not answering
// Only "studio" may ever be loaded into the window.
async function probe(port = PORT, timeoutMs = 1500) {
  const r = await getJson(port, "/api/identity", timeoutMs);
  if (r.error === "ECONNREFUSED") return { state: "none" };
  if (r.error) return { state: "foreign", detail: r.error === "timeout" ? "not answering" : r.error };
  if (r.status === 200 && r.json && r.json.app === APP_ID) return { state: "studio", identity: r.json };
  // web/access.py's two refusals: Basic auth for the password, a page for a link.
  if (r.status === 401 && /realm="Audiobook Studio"/.test(r.headers["www-authenticate"] || "")) return { state: "locked" };
  if (r.status === 403 && /This link is incomplete/.test(r.body || "")) return { state: "locked" };
  if (r.status === 404) {
    // A server started before this endpoint existed: /api/jobs/active has
    // been there since the first release and has an unmistakable shape.
    const legacy = await getJson(port, "/api/jobs/active", timeoutMs);
    if (legacy.status === 200 && legacy.json && Array.isArray(legacy.json.jobs)) return { state: "studio", identity: null };
  }
  return { state: "foreign", detail: `HTTP ${r.status}` };
}

// The running jobs a server from before /api/identity can report: only the
// loaded book's. Null when it cannot be asked.
async function legacyJobs(port = PORT, timeoutMs = 4000) {
  const r = await getJson(port, "/api/jobs/active", timeoutMs);
  return r.status === 200 && r.json && Array.isArray(r.json.jobs) ? r.json.jobs : null;
}

function isRepo(dir) {
  if (!dir) return false;
  try {
    fs.accessSync(path.join(dir, "run.sh"), fs.constants.X_OK);
    return fs.statSync(path.join(dir, "run.sh")).isFile()
      && fs.statSync(path.join(dir, "web", "server.py")).isFile()
      && fs.statSync(path.join(dir, "lib")).isDirectory();
  } catch { return false; }
}

// First usable checkout among the candidates, in order.
function findRepo(candidates) {
  for (const dir of candidates) if (isRepo(dir)) return path.resolve(dir);
  return null;
}

function tail(file, lines = 40) {
  try {
    const text = fs.readFileSync(file, "utf8");
    return text.split("\n").slice(-lines - 1).join("\n").trim();
  } catch { return ""; }
}

function alive(pid) {
  if (!pid) return false;
  try { process.kill(pid, 0); return true; } catch (e) { return e.code === "EPERM"; }
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

// Run a command to completion: {code, out, stdout} -- `out` is stdout and
// stderr together, for logs; `stdout` alone is the answer to parse (podman
// prints warnings such as "Error descending into path /dev/vboxusb" on stderr).
// The user's own environment for the commands the app runs (podman, docker,
// nvidia-smi): an AppImage's launcher puts its bundled libraries first on
// LD_LIBRARY_PATH and its own folder on PATH, which are the app's, not theirs.
function hostEnv(base = process.env) {
  const appdir = base.APPDIR;
  if (!appdir) return base;
  const env = { ...base };
  for (const key of ["PATH", "LD_LIBRARY_PATH", "XDG_DATA_DIRS", "GSETTINGS_SCHEMA_DIR"]) {
    if (env[key] === undefined) continue;
    const kept = env[key].split(":").filter(p => p && !p.startsWith(appdir));
    if (kept.length) env[key] = kept.join(":"); else delete env[key];
  }
  return env;
}

// onLine (optional): called with each line of output, stdout and stderr, as
// it arrives -- for progress on long commands (an image pull).
function run(command, args, { cwd, env, timeoutMs = 120000, onLine = null } = {}) {
  return new Promise(resolve => {
    let out = "";
    let stdout = "";
    let child;
    try { child = spawn(command, args, { cwd, env: hostEnv(env || process.env), stdio: ["ignore", "pipe", "pipe"] }); }
    catch (e) { resolve({ code: null, out: e.message, stdout: "" }); return; }
    const timer = setTimeout(() => { out += `\n(timed out after ${Math.round(timeoutMs / 1000)} s)`; child.kill("SIGKILL"); }, timeoutMs);
    const partial = { stdout: "", stderr: "" };
    const lines = (stream, d) => {
      if (!onLine) return;
      const parts = (partial[stream] + d).split(/\r?\n|\r/);
      partial[stream] = parts.pop();
      for (const line of parts) if (line.trim()) onLine(line);
    };
    child.stdout.on("data", d => { out += d; stdout += d; lines("stdout", d); });
    child.stderr.on("data", d => { out += d; lines("stderr", d); });
    child.on("error", e => { out += e.message; });
    child.on("close", code => { clearTimeout(timer); resolve({ code, out, stdout }); });
  });
}

// A server this app owns: one it started now, or one it started before and
// left running in the background (recorded in `stateFile`, adopted only when
// the server answering on the port reports that same instance).
class OwnedServer {
  constructor({ repo, logFile, stateFile, port = PORT, command = "./run.sh", args = [] }) {
    Object.assign(this, { repo, logFile, stateFile, port, command, args });
    this.child = null;
    this.pid = null;
    this.spawnError = null;
    this.onExit = null;           // (code, signal) when the process ends while owned
  }

  start() {
    fs.mkdirSync(path.dirname(this.logFile), { recursive: true });
    try { fs.renameSync(this.logFile, `${this.logFile}.1`); } catch { /* first run */ }
    const out = fs.openSync(this.logFile, "a");
    // Its own process group, so stop() reaches everything run.sh started and
    // the server can outlive this app when the user leaves a job running.
    // ELECTRON_RUN_AS_NODE: VS Code's terminals export it, and anything the
    // server spawned that happened to be Electron-based would start as Node.
    // The access settings: they are for exposing a server to other machines;
    // this one serves the window it was started for, which cannot sign in.
    const env = { ...process.env, PYTHONUNBUFFERED: "1" };
    for (const name of ["ELECTRON_RUN_AS_NODE", "AUDIOBOOK_PASSWORD", "AUDIOBOOK_USERNAME", "AUDIOBOOK_LINK_TOKEN",
      "AUDIOBOOK_READ_ONLY", "AUDIOBOOK_PUBLIC_HOST"]) delete env[name];
    this.spawnError = null;
    // Through a shell that closes every descriptor above stderr first: Node
    // marks its own close-on-exec, Chromium does not, and the server inherited
    // the app's sockets -- found when a server left running in the background
    // still held the app's debugging port, and the next launch could not bind it.
    const closeFds = 'for fd in /proc/self/fd/*; do n=${fd##*/}; [ "$n" -gt 2 ] && eval "exec $n>&-" 2>/dev/null; done; exec "$0" "$@"';
    this.child = spawn("/bin/bash", ["-c", closeFds, this.command, ...this.args], {
      cwd: this.repo, detached: true, stdio: ["ignore", out, out], env,
    });
    fs.closeSync(out);
    this.pid = this.child.pid;
    this.lastPid = this.pid;
    this.child.on("exit", (code, signal) => {
      this.child = null;
      if (this.pid && this.onExit) this.onExit(code, signal);
      this.pid = null;
      this.forget();
    });
    // A run.sh that cannot be executed emits only this -- no exit, no pid.
    this.child.on("error", err => {
      this.spawnError = err;
      try { fs.appendFileSync(this.logFile, `Could not run ${this.command} in ${this.repo}: ${err.message}\n`); } catch { /* */ }
    });
    this.remember();
    return this.pid;
  }

  // Resolves with the identity once the server answers; rejects when the
  // process dies first or `timeoutMs` passes.
  async waitReady(timeoutMs = 120000) {
    const until = Date.now() + timeoutMs;
    await sleep(0);               // a spawn error arrives on the next turn
    while (Date.now() < until) {
      if (this.spawnError) {
        throw new Error(`Could not run ${this.command}: ${this.spawnError.message}. Is run.sh executable?`);
      }
      if (!this.pid || !alive(this.pid)) {
        throw new Error(`The server stopped while starting.\n\n${tail(this.logFile)}`);
      }
      const r = await probe(this.port, 1000);
      if (r.state === "locked") {
        throw new Error(`Another Audiobook Studio server, protected by a password or link, holds port ${this.port}.`);
      }
      if (r.state === "studio") {
        if (r.identity && r.identity.pid !== this.pid) {
          throw new Error(`Another Audiobook Studio server (pid ${r.identity.pid}) took port ${this.port} first.`);
        }
        this.instance = r.identity ? r.identity.instance : null;
        this.remember();
        return r.identity;
      }
      await sleep(400);
    }
    throw new Error(`The server did not answer within ${Math.round(timeoutMs / 1000)} s.\n\n${tail(this.logFile)}`);
  }

  isAlive() { return !!this.pid && alive(this.pid); }

  // Adopt a server this app left running earlier, if the one on the port is it.
  adopt(identity) {
    const saved = this.recall();
    if (!saved || !identity || saved.mode === "compose" || saved.pid !== identity.pid || !alive(saved.pid)) return false;
    if (saved.instance && identity.instance && saved.instance !== identity.instance) return false;
    this.pid = saved.pid;
    this.lastPid = this.pid;
    this.instance = identity.instance || null;
    return true;
  }

  async stop(graceMs = 8000) {
    const pid = this.pid;
    if (!pid) return;
    this.pid = null;                // a deliberate stop is not a crash
    const group = -pid;
    try { process.kill(group, "SIGTERM"); } catch { /* already gone */ }
    const until = Date.now() + graceMs;
    while (Date.now() < until && alive(pid)) await sleep(150);
    if (alive(pid)) {
      try { process.kill(group, "SIGKILL"); } catch { /* gone */ }
      // Until it is gone: probing straight after, a dying server still held
      // its socket and read as "another program" on the port.
      const hard = Date.now() + 5000;
      while (Date.now() < hard && alive(pid)) await sleep(50);
    }
    this.forget();
  }

  // Leave the server running when the app quits; the next launch adopts it.
  detach() {
    if (this.child) this.child.unref();
    this.child = null;
    this.onExit = null;
  }

  remember() {
    try {
      fs.writeFileSync(this.stateFile, JSON.stringify({ mode: "run.sh", pid: this.pid, instance: this.instance || null, repo: this.repo, port: this.port }));
    } catch { /* best effort */ }
  }
  recall() {
    try { return JSON.parse(fs.readFileSync(this.stateFile, "utf8")); } catch { return null; }
  }
  // Only our own record: a stale object must not delete the record of the
  // server that replaced it.
  forget() {
    const mine = this.pid || this.lastPid;
    const saved = this.recall();
    if (saved && mine && saved.pid !== mine) return;
    try { fs.unlinkSync(this.stateFile); } catch { /* none */ }
  }
}

// The server as the `studio` container of its own compose project
// (ai-tts/compose.studio.yaml). Starting it starts the whole stack: the server
// brings up the loaded project's model servers itself, reporting it as
// `busy` = "start the model servers" until done. Same surface as OwnedServer.
class ComposeServer {
  // engine: "podman" | "docker"; project: the compose project name (an
  // install's "audiobook-studio"), else the file's own `name:`.
  constructor({ composeFile, logFile, stateFile, port = PORT, container = "audiobook-studio", engine = "podman", project = null }) {
    Object.assign(this, { composeFile, logFile, stateFile, port, container, engine: engine || "podman", project });
    this.pid = null;                // the container is "alive" while running; no host pid to watch
    this.instance = null;
    this.onExit = null;
    this.starting = null;           // the `compose up` in flight, so a quit can wait for it
    this._alive = false;
    this._watch = null;
    this._checking = false;
  }

  get dir() { return path.dirname(this.composeFile); }

  compose(args, timeoutMs) {
    const env = { ...process.env };
    delete env.ELECTRON_RUN_AS_NODE;
    const p = this.project ? ["-p", this.project] : [];
    return this.engine === "docker"
      ? run("docker", ["compose", ...p, "-f", this.composeFile, ...args], { cwd: this.dir, env, timeoutMs })
      : run("podman-compose", [...p, "-f", this.composeFile, ...args], { cwd: this.dir, env, timeoutMs });
  }

  start() {
    this.starting = this._start().finally(() => { this.starting = null; });
    return this.starting;
  }

  async _start() {
    fs.mkdirSync(path.dirname(this.logFile), { recursive: true });
    // The previous run's log lives in its container, which `up` replaces:
    // keep it as server.log.1, as the run.sh mode keeps its last log.
    const previous = await run(this.engine, ["logs", "--tail", "2000", this.container], { timeoutMs: 15000 });
    if (previous.code === 0 && previous.out.trim()) { try { fs.writeFileSync(`${this.logFile}.1`, previous.out); } catch { /* */ } }
    // Recorded before `up`: a quit during the start still knows the stack is ours.
    this.pid = this.container;
    this.lastPid = this.pid;
    this.remember();
    const r = await this.compose(["up", "-d"], 180000);
    try { fs.writeFileSync(this.logFile, r.out); } catch { /* */ }
    if (r.code !== 0) throw new Error(`Could not start the server container.\n\n${r.out.trim().split("\n").slice(-30).join("\n")}`);
    this._alive = true;
    this.watch();
  }

  // true / false when podman answered definitely; null when it did not
  // (timeout, a podman that is busy recreating six model containers) -- one
  // slow answer must not read as "the server died".
  async inspect() {
    const r = await run(this.engine, ["inspect", "-f", "{{.State.Running}}", this.container], { timeoutMs: 10000 });
    const answer = r.stdout.trim();
    if (r.code === 0 && (answer === "true" || answer === "false")) return answer === "true";
    if (/no such (object|container)/i.test(r.out)) return false;
    return null;
  }

  async checkAlive() {
    const answer = await this.inspect();
    if (answer !== null) this._alive = answer;
    return this._alive;
  }

  // Liveness is read synchronously all over main.js (and every 3 s by its
  // monitor); asking podman each time would block the app's main thread, so a
  // background check keeps the answer fresh instead. One check at a time.
  watch() {
    this.unwatch();
    this._watch = setInterval(() => {
      if (this._checking) return;
      this._checking = true;
      this.checkAlive().catch(() => {}).finally(() => { this._checking = false; });
    }, 2000);
    if (this._watch.unref) this._watch.unref();
  }
  unwatch() { if (this._watch) clearInterval(this._watch); this._watch = null; }

  isAlive() { return !!this.pid && this._alive; }

  async refreshLog() {
    const r = await run(this.engine, ["logs", "--tail", "2000", this.container], { timeoutMs: 15000 });
    if (r.code === 0) { try { fs.writeFileSync(this.logFile, r.out); } catch { /* */ } }
    return r.out;
  }

  async waitReady(timeoutMs = 120000) {
    const until = Date.now() + timeoutMs;
    while (Date.now() < until) {
      if ((await this.inspect()) === false) {
        this._alive = false;
        const log = await this.refreshLog();
        throw new Error(`The server container stopped while starting.\n\n${log.trim().split("\n").slice(-40).join("\n")}`);
      }
      const r = await probe(this.port, 1000);
      if (r.state === "locked") throw new Error(`Another Audiobook Studio server, protected by a password or link, holds port ${this.port}.`);
      if (r.state === "studio") {
        if (!r.identity || !r.identity.container) {
          throw new Error(`Another Audiobook Studio server (pid ${r.identity ? r.identity.pid : "?"}, not the container) holds port ${this.port}.`);
        }
        this.instance = r.identity.instance;
        this._alive = true;
        this.remember();
        return r.identity;
      }
      await sleep(400);
    }
    throw new Error(`The server did not answer within ${Math.round(timeoutMs / 1000)} s.\n\n${(await this.refreshLog()).trim().split("\n").slice(-40).join("\n")}`);
  }

  // The identity is proof enough that it runs: it just answered as the
  // instance this app recorded.
  adopt(identity) {
    const saved = this.recall();
    if (!saved || saved.mode !== "compose" || !identity || !identity.instance || saved.instance !== identity.instance) return false;
    this.pid = this.container;
    this.lastPid = this.pid;
    this.instance = identity.instance;
    this._alive = true;
    this.watch();
    return true;
  }

  // The model servers' containers, stopped from the host: for when the
  // server inside cannot be asked to (hung, or refusing while a job winds
  // down after the user chose to stop everything).
  async stopModelServersFromHost(project) {
    // com.docker.compose.project: set by docker compose and podman-compose alike.
    const listed = await run(this.engine, ["ps", "-q", "--filter", `label=com.docker.compose.project=${project}`], { timeoutMs: 20000 });
    const ids = listed.stdout.split(/\s+/).filter(Boolean);
    if (!ids.length) return { ok: listed.code === 0, out: listed.out };
    const r = await run(this.engine, ["stop", "-t", "10", ...ids], { timeoutMs: 120000 });
    return { ok: r.code === 0, out: r.out };
  }

  // Throws when the container is still running afterwards; the ownership
  // record is then kept, so the next launch can adopt and stop it.
  async stop() {
    if (this.starting) await this.starting.catch(() => {});
    if (!this.pid) return;
    this.pid = null;
    this.unwatch();
    // Never in the middle of a rebind: taking this container down between the
    // model servers' `down` and `up` left the whole stack stopped (seen when a
    // failed start was cleaned up while the server was starting them).
    const until = Date.now() + 120000;
    for (;;) {
      const r = await probe(this.port, 2500);
      if (r.state !== "studio" || !r.identity || !r.identity.busy || Date.now() > until) break;
      await sleep(1000);
    }
    const down = await this.compose(["down", "-t", "10"], 120000);
    if ((await this.inspect()) !== false) {
      await run(this.engine, this.engine === "docker" ? ["rm", "-f", this.container] : ["rm", "-f", "-t", "5", this.container], { timeoutMs: 60000 });
    }
    const still = await this.inspect();
    if (still === true) {
      this.pid = this.container;
      throw new Error(`The server container could not be stopped.\n\n${down.out.trim().split("\n").slice(-20).join("\n")}`);
    }
    // Until the port is free: a restart reconnects straight away, and a dying
    // server still on it reads as "another program".
    const free = Date.now() + 10000;
    while (Date.now() < free && (await probe(this.port, 1000)).state !== "none") await sleep(100);
    this._alive = false;
    this.forget();
  }

  // Leaving it running: the record stays, so the next launch adopts it.
  detach() { this.onExit = null; this.unwatch(); }

  remember() {
    try { fs.writeFileSync(this.stateFile, JSON.stringify({ mode: "compose", instance: this.instance, compose: this.composeFile, port: this.port })); }
    catch { /* best effort */ }
  }
  recall() {
    try { return JSON.parse(fs.readFileSync(this.stateFile, "utf8")); } catch { return null; }
  }
  forget() {
    const saved = this.recall();
    if (saved && this.instance && saved.instance && saved.instance !== this.instance) return;
    try { fs.unlinkSync(this.stateFile); } catch { /* none */ }
  }
}

// A folder holding compose.studio.yaml: the stack the app runs.
function findStack(candidates) {
  for (const dir of candidates) {
    if (!dir) continue;
    const file = dir.endsWith(".yaml") ? dir : path.join(dir, "compose.studio.yaml");
    try { if (fs.statSync(file).isFile()) return path.resolve(file); } catch { /* */ }
  }
  return null;
}

module.exports = { HOST, PORT, APP_ID, probe, legacyJobs, isRepo, findRepo, findStack, tail, alive, sleep, run, hostEnv,
  OwnedServer, ComposeServer };

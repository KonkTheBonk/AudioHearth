"use strict";
// The AudioHearth server, seen from the desktop app: find out who is on
// the port, start ./run.sh when nobody is, stop only what this app started.
//
// No Electron import here, so `node --test` can exercise all of it. Until the
// container stack exists this is the whole backend story; later the same
// start/stop/probe surface runs `docker compose` instead of run.sh.

const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { randomUUID } = require("node:crypto");
const { spawn, spawnSync } = require("node:child_process");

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
  // The realm was "Audiobook Studio" before the rename: a server not yet updated says that.
  if (r.status === 401 && /realm="(AudioHearth|Audiobook Studio)"/.test(r.headers["www-authenticate"] || "")) return { state: "locked" };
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
  try { if (["Z", "X"].includes(processInfo(pid).state)) return false; } catch { /* use kill when proc is unavailable */ }
  try { process.kill(pid, 0); return true; } catch (e) { return e.code === "EPERM"; }
}

const sleep = ms => new Promise(r => setTimeout(r, ms));
const composeStarts = new Map();  // duplicate objects in one desktop process

// Linux process identity survives an exec but not PID reuse. A group may
// outlive its leader: check the session/group, not just kill(leader, 0).
function processInfo(pid) {
  const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
  const fields = stat.slice(stat.lastIndexOf(")") + 2).trim().split(/\s+/);
  return { pid: Number(pid), state: fields[0], group: Number(fields[2]), session: Number(fields[3]), birth: fields[19] };
}
function bootId() { return fs.readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim(); }

// [] = gone, null = ownership cannot be established, otherwise live members.
// The inherited marker also identifies a child whose launcher exited before
// the desktop had a chance to record the child's PID. It is never an HTTP
// credential; it is checked only for processes in this private session.
function ownedGroup(owner) {
  if (!owner.pid) return [];
  try {
    if (owner.boot && owner.boot !== bootId()) return [];
    const members = [];
    for (const pid of fs.readdirSync("/proc").filter(n => /^\d+$/.test(n))) {
      let info;
      try { info = processInfo(pid); }
      catch (e) { if (e.code === "ENOENT" || e.code === "ESRCH") continue; throw e; }
      if (info.group === owner.pid && info.session === owner.pid && !["Z", "X"].includes(info.state)) members.push(info);
    }
    if (!members.length) return [];
    let proven = members.some(p => (p.pid === owner.pid && p.birth === owner.birth)
      || (owner.members || []).some(m => m.pid === p.pid && m.birth === p.birth));
    if (!proven && owner.ownerToken) {
      proven = members.some(p => {
        try { return fs.readFileSync(`/proc/${p.pid}/environ`, "utf8").split("\0").includes(`AUDIOBOOK_DESKTOP_OWNER=${owner.ownerToken}`); }
        catch { return false; }
      });
    }
    if (!proven) return null;
    owner.members = members.map(({ pid, birth }) => ({ pid, birth }));
    return members;
  } catch { return null; }
}

// One engine's answer about a container: true running, false absent or stopped,
// null unknown (timeout, engine error, a "no such" about something else).
function containerState({ code, stdout, out, timedOut }, container) {
  const answer = (stdout || "").trim();
  if (code === 0 && (answer === "true" || answer === "false")) return answer === "true";
  if (code !== null && !timedOut && /no such (object|container)/i.test(out || "") && (out || "").includes(container)) return false;
  return null;
}

// The installed setup and a checkout share one ownership record (server.json).
// A record left by the OTHER mode is checked, never trusted or refused blindly:
// with H3's first version, a stack-mode record whose container was gone (a
// reboot, `podman rm`) refused every dev-mode start, and a dead run.sh record
// every stack start, until someone deleted the file by hand.
// Synchronous for OwnedServer.start(), which callers use synchronously; it runs
// only when such a record exists, bounded like inspect().
function foreignContainerSync(saved) {
  const engine = saved.engine || "podman", container = saved.container || "audiobook-studio";
  const r = spawnSync(engine, ["inspect", "-f", "{{.State.Running}}", container],
    { env: hostEnv(process.env), encoding: "utf8", timeout: 10000 });
  // No such engine on this machine: it cannot be running that container.
  if (r.error && r.error.code === "ENOENT") return { engine, container, state: false };
  const out = `${r.stdout || ""}${r.stderr || ""}${r.error ? r.error.message : ""}`;
  return { engine, container, state: containerState({ code: r.status, stdout: r.stdout, out, timedOut: r.error?.code === "ETIMEDOUT" }, container) };
}

function foreignMessage(what, state, stop) {
  return `${what} is ${state === true ? "still running" : "in a state that could not be checked"}. ${stop} Then start again.`;
}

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

// Runs "$0" "$@" with every descriptor above stderr closed. Node marks its own
// close-on-exec; Chromium and the AppImage runtime do not, and what a child
// keeps outlives this app: a server left running held the app's debugging port,
// and containers (conmon, rootlessport) held the runtime's keep-alive pipe, so
// every replaced AppImage stayed mounted under /tmp (1.0.0, 2026-12-27).
// Bash, not sh: dash cannot name a descriptor above 9.
const CLOSE_FDS = 'for fd in /proc/self/fd/*; do n=${fd##*/}; [ "$n" -gt 2 ] && eval "exec $n>&-" 2>/dev/null; done; exec "$0" "$@"';

// Behind the shell a missing command would be exit 127, not a spawn error, so
// one that is not there is spawned directly and fails as it always did.
function commandExists(command, env, cwd) {
  const files = command.includes("/") ? [path.resolve(cwd || ".", command)]
    : (env.PATH || "").split(":").filter(Boolean).map(dir => path.join(dir, command));
  return files.some(file => {
    try { fs.accessSync(file, fs.constants.X_OK); return fs.statSync(file).isFile(); } catch { return false; }
  });
}

// onLine (optional): called with each line of output, stdout and stderr, as
// it arrives -- for progress on long commands (an image pull).
function run(command, args, { cwd, env, timeoutMs = 120000, onLine = null, start = spawn } = {}) {
  return new Promise(resolve => {
    let out = "";
    let stdout = "";
    let child;
    const childEnv = hostEnv(env || process.env);
    const [file, argv] = commandExists(command, childEnv, cwd) ? ["/bin/bash", ["-c", CLOSE_FDS, command, ...args]] : [command, args];
    try { child = start(file, argv, { cwd, env: childEnv, stdio: ["ignore", "pipe", "pipe"] }); }
    catch (e) { resolve({ code: null, out: e.message, stdout: "" }); return; }
    let settled = false;
    const finish = (code, timedOut = false) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({ code, out, stdout, ...(timedOut ? { timedOut: true } : {}) });
    };
    const timer = setTimeout(() => {
      out += `\n(timed out after ${Math.round(timeoutMs / 1000)} s)`;
      try { child.kill("SIGKILL"); } catch (e) { out += `\n${e.message}`; }
      // A subprocess may inherit these pipes after its launcher exits. Do
      // not wait indefinitely for their close event after the deadline.
      child.stdout.destroy(); child.stderr.destroy();
      finish(null, true);
    }, timeoutMs);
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
    child.on("close", code => finish(code));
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
    if (this.stopping) throw new Error("The previous server is still stopping. Wait for shutdown before starting another.");
    let saved = this.recall();
    if (this.pid && ownedGroup(this)?.length === 0) { this.forget(); this.pid = null; }
    if (!this.pid && saved?.mode === "compose") {
      // The installed setup's record: clear it only once its container is gone.
      const other = foreignContainerSync(saved);
      if (other.state !== false) {
        throw new Error(foreignMessage(`The installed setup's Studio container (${other.container})`, other.state,
          `Open the installed app and quit it, or stop the container with: ${other.engine} stop ${other.container}.`));
      }
      saved = null;
      try { fs.unlinkSync(this.stateFile); } catch { /* best effort */ }
    }
    if (this.pid || (saved && saved.mode !== "run.sh") || (saved?.mode === "run.sh" && ownedGroup(saved)?.length !== 0)) {
      throw new Error("The previous server is still owned or its process state is unknown. Adopt or stop it before starting another.");
    }
    // No await separates the census above from clearing this stale record.
    // forget() deliberately refuses other PIDs, even when already stopped.
    if (saved) { try { fs.unlinkSync(this.stateFile); } catch { /* best effort */ } }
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
    this.ownerToken = randomUUID();
    this.boot = bootId();
    env.AUDIOBOOK_DESKTOP_OWNER = this.ownerToken;
    for (const name of ["ELECTRON_RUN_AS_NODE", "AUDIOBOOK_PASSWORD", "AUDIOBOOK_USERNAME", "AUDIOBOOK_LINK_TOKEN",
      "AUDIOBOOK_READ_ONLY", "AUDIOBOOK_PUBLIC_HOST"]) delete env[name];
    this.spawnError = null;
    this.instance = null;
    this.child = spawn("/bin/bash", ["-c", CLOSE_FDS, this.command, ...this.args], {
      cwd: this.repo, detached: true, stdio: ["ignore", out, out], env,
    });
    fs.closeSync(out);
    this.pid = this.child.pid;
    this.lastPid = this.pid;
    try { this.birth = this.pid ? processInfo(this.pid).birth : null; } catch { this.birth = null; }
    this.members = [];
    const child = this.child;
    const ownerToken = this.ownerToken;
    child.on("exit", (code, signal) => {
      if (this.child === child) this.child = null;
      if (this.pid !== child.pid || this.ownerToken !== ownerToken || this.stopping) return;
      if (ownedGroup(this)?.length !== 0) { this.remember(); return; }
      if (this.onExit) this.onExit(code, signal);
      this.forget();
      this.pid = null;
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
      if (!this.isAlive()) {
        throw new Error(`The server stopped while starting.\n\n${tail(this.logFile)}`);
      }
      const r = await probe(this.port, 1000);
      if (r.state === "locked") {
        throw new Error(`Another AudioHearth server, protected by a password or link, holds port ${this.port}.`);
      }
      if (r.state === "studio") {
        if (r.identity && r.identity.pid !== this.pid && !(ownedGroup(this) || []).some(p => p.pid === r.identity.pid)) {
          throw new Error(`Another AudioHearth server (pid ${r.identity.pid}) took port ${this.port} first.`);
        }
        this.instance = r.identity ? r.identity.instance : null;
        this.remember();
        return r.identity;
      }
      await sleep(400);
    }
    throw new Error(`The server did not answer within ${Math.round(timeoutMs / 1000)} s.\n\n${tail(this.logFile)}`);
  }

  isAlive() {
    if (!this.pid) return false;
    // The normal launcher execs the server and remains the group leader.
    // Avoid walking all of /proc on every desktop monitor tick in that case.
    try {
      const p = processInfo(this.pid);
      if (p.birth === this.birth && p.group === this.pid && p.session === this.pid && !["Z", "X"].includes(p.state)) return true;
    } catch { /* inspect surviving descendants below */ }
    return ownedGroup(this)?.length !== 0;
  }

  // Adopt a server this app left running earlier, if the one on the port is it.
  adopt(identity) {
    const saved = this.recall();
    if (!saved || !identity || saved.mode === "compose") return false;
    if (saved.instance && identity.instance && saved.instance !== identity.instance) return false;
    // Older records have no birth/marker. Upgrade them only while the live
    // leader and HTTP instance agree, never from a PID alone after it exits.
    if (!saved.birth) {
      if (!saved.instance || saved.instance !== identity.instance || saved.pid !== identity.pid || !alive(saved.pid)) return false;
      try { saved.birth = processInfo(saved.pid).birth; saved.boot = bootId(); } catch { return false; }
    }
    const members = ownedGroup(saved);
    if (!members || !members.some(p => p.pid === identity.pid)) return false;
    Object.assign(this, { birth: saved.birth, boot: saved.boot, ownerToken: saved.ownerToken, members: saved.members });
    this.pid = saved.pid;
    this.lastPid = this.pid;
    this.instance = identity.instance || null;
    this.remember();
    return true;
  }

  async stop(graceMs = 8000) {
    if (this.stopping) return this.stopping;
    this.stopping = this._stop(graceMs).finally(() => { this.stopping = null; });
    return this.stopping;
  }

  async _stop(graceMs) {
    const pid = this.pid;
    if (!pid) return;
    const saved = this.recall();
    if (saved && (saved.mode !== "run.sh" || saved.pid !== pid
      || (saved.ownerToken && this.ownerToken && saved.ownerToken !== this.ownerToken))) {
      throw new Error("The ownership record belongs to another server. Refusing to overwrite it during shutdown.");
    }
    const signal = name => {
      const members = ownedGroup(this);
      if (members === null) throw new Error("Could not confirm ownership of the server process group. Its record was kept; retry after process inspection is available.");
      if (!members.length) return;
      this.remember();
      try { process.kill(-pid, name); }
      catch (e) { if (e.code !== "ESRCH") throw new Error(`Could not stop the server process group: ${e.message}. Its ownership record was kept.`); }
    };
    signal("SIGTERM");
    const until = Date.now() + graceMs;
    while (Date.now() < until && ownedGroup(this)?.length !== 0) await sleep(50);
    if (ownedGroup(this)?.length !== 0) {
      signal("SIGKILL");
      // Until it is gone: probing straight after, a dying server still held
      // its socket and read as "another program" on the port.
      const hard = Date.now() + 5000;
      while (Date.now() < hard && ownedGroup(this)?.length !== 0) await sleep(50);
    }
    if (ownedGroup(this)?.length !== 0) throw new Error("The server process group could not be stopped. Its ownership record was kept for retry.");
    await sleep(50);               // let waitpid/socket teardown finish before reconnecting
    this.forget();
    this.pid = null;
  }

  // Leave the server running when the app quits; the next launch adopts it.
  detach() {
    if (this.child) this.child.unref();
    this.child = null;
    this.onExit = null;
  }

  remember() {
    try {
      const saved = this.recall();
      if (saved && (saved.mode !== "run.sh" || saved.pid !== this.pid
        || (saved.ownerToken && this.ownerToken && saved.ownerToken !== this.ownerToken))) return;
      fs.writeFileSync(this.stateFile, JSON.stringify({ mode: "run.sh", pid: this.pid, instance: this.instance || null, repo: this.repo, port: this.port,
        birth: this.birth, boot: this.boot, ownerToken: this.ownerToken, members: this.members }));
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
    if (saved?.ownerToken && this.ownerToken && saved.ownerToken !== this.ownerToken) return;
    try { fs.unlinkSync(this.stateFile); } catch { /* none */ }
  }
}

// The server as the `studio` container of its own compose project
// (ai-tts/compose.studio.yaml). Starting it starts the whole stack: the server
// brings up the loaded project's model servers itself, reporting it as
// `busy` = "start the model servers" until done. Same surface as OwnedServer.
class ComposeServer {
  // engine: "podman" | "docker"; project: the compose project name (an
  // install's "audiohearth", or "audiobook-studio" from before the rename), else
  // the file's own `name:`. container: the web app's container_name -- in an
  // install the same as its project; the default is the development stack's.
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
    if (this.starting) return this.starting;
    if (this.pid || this.stopping) return Promise.reject(new Error("The previous container is still owned. Stop it before starting another."));
    const key = path.resolve(this.stateFile);
    if (composeStarts.has(key)) return Promise.reject(new Error("Another server object is already starting this installation."));
    composeStarts.set(key, this);
    this.starting = this._start().finally(() => { this.starting = null; composeStarts.delete(key); });
    return this.starting;
  }

  async _start() {
    let saved = this.recall();
    if (saved && saved.mode === "run.sh") {
      // A checkout's dev-server record: clear it only once its processes are gone.
      const members = ownedGroup(saved);
      if (members === null || members.length) {
        throw new Error(foreignMessage(`A development server started from ${saved.repo || "a checkout"} (pid ${saved.pid})`,
          members === null ? null : true, "Quit the app that started it, or stop that process."));
      }
      try { fs.unlinkSync(this.stateFile); } catch { /* best effort */ }
      saved = null;
    } else if (saved && saved.mode === "compose" && (saved.compose !== this.composeFile || saved.project !== this.project
      || (saved.container && saved.container !== this.container) || (saved.engine && saved.engine !== this.engine))) {
      // Another installation's record: clear it only once its container is gone.
      const engine = saved.engine || this.engine, container = saved.container || this.container;
      const state = containerState(await run(engine, ["inspect", "-f", "{{.State.Running}}", container], { timeoutMs: 10000 }), container);
      if (state !== false) {
        throw new Error(foreignMessage(`Another installation's Studio container (${container})`, state,
          `Quit the app running it, or stop the container with: ${engine} stop ${container}.`));
      }
      try { fs.unlinkSync(this.stateFile); } catch { /* best effort */ }
      saved = null;
    }
    if (saved) {
      if (saved.mode !== "compose" || saved.compose !== this.composeFile || saved.port !== this.port
        || (saved.engine && saved.engine !== this.engine) || (saved.container && saved.container !== this.container)
        || (saved.project !== undefined && saved.project !== this.project)) {
        throw new Error("The ownership record belongs to another server. Stop it before starting this installation.");
      }
      if ((await this.inspect()) !== false) {
        // Retain a retryable object even if startup failed before an HTTP
        // identity was recorded, or the server cannot currently answer.
        this.pid = this.lastPid = this.container;
        this.instance = saved.instance || null;
        this.containerId = saved.containerId || null;
        this._alive = true;
        throw new Error("The previous container is still owned or its state is unknown. Adopt or stop it before starting another.");
      }
      this.forget();
    }
    this.instance = null;
    this.containerId = null;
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
    this.containerId = await this.readContainerId();
    this.remember();
    this._alive = true;
    this.watch();
  }

  // true / false when podman answered definitely; null when it did not
  // (timeout, a podman that is busy recreating six model containers) -- one
  // slow answer must not read as "the server died".
  async inspect() {
    const r = await run(this.engine, ["inspect", "-f", "{{.State.Running}}", this.container], { timeoutMs: 10000 });
    const state = containerState(r, this.container);
    if (state === null) this._inspectError = r.out.trim().slice(-1000);
    return state;
  }

  async readContainerId() {
    const r = await run(this.engine, ["inspect", "-f", "{{.Id}}", this.container], { timeoutMs: 10000 });
    if (r.code === 0 && /^[a-f0-9]{12,64}$/.test(r.stdout.trim())) return r.stdout.trim();
    if (r.code !== null && !r.timedOut && /no such (object|container)/i.test(r.out) && r.out.includes(this.container)) return false;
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
      if (r.state === "locked") throw new Error(`Another AudioHearth server, protected by a password or link, holds port ${this.port}.`);
      if (r.state === "studio") {
        if (!r.identity || !r.identity.container) {
          throw new Error(`Another AudioHearth server (pid ${r.identity ? r.identity.pid : "?"}, not the container) holds port ${this.port}.`);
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
    if (saved.compose !== this.composeFile || saved.port !== this.port
      || (saved.engine && saved.engine !== this.engine) || (saved.container && saved.container !== this.container)
      || (saved.project !== undefined && saved.project !== this.project)) return false;
    this.pid = this.container;
    this.lastPid = this.pid;
    this.instance = identity.instance;
    this.containerId = saved.containerId || null;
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
    if (listed.code !== 0) return { ok: false, out: listed.out };
    const ids = listed.stdout.split(/\s+/).filter(Boolean);
    if (!ids.length) return { ok: listed.code === 0, out: listed.out };
    const r = await run(this.engine, ["stop", "-t", "10", ...ids], { timeoutMs: 120000 });
    return { ok: r.code === 0, out: r.out };
  }

  // Only a definite stopped/absent result completes shutdown. Retain both
  // in-memory and durable ownership on engine errors, for retry/adoption.
  async stop() {
    if (this.stopping) return this.stopping;
    this.stopping = this._stop().finally(() => { this.stopping = null; });
    return this.stopping;
  }

  async _stop() {
    if (this.starting) await this.starting.catch(() => {});
    if (!this.pid) return;
    const saved = this.recall();
    if (saved && (saved.mode !== "compose" || saved.compose !== this.composeFile
      || (this.instance && saved.instance && saved.instance !== this.instance))) {
      throw new Error("The ownership record belongs to another server. Refusing to stop its container.");
    }
    this.unwatch();
    this.stopPending = true;
    this._alive = true;
    this.remember();
    if (this.containerId) {
      const current = await this.readContainerId();
      if (current === null) throw new Error(`Could not confirm container ownership: ${this.engine} inspection is unavailable. Restore engine access and retry; ownership was kept.`);
      if (current && current !== this.containerId) throw new Error("The named container was replaced by another container. Refusing to stop it; the previous ownership record was kept.");
    }
    // Never in the middle of a rebind: taking this container down between the
    // model servers' `down` and `up` left the whole stack stopped (seen when a
    // failed start was cleaned up while the server was starting them).
    const until = Date.now() + 120000;
    for (;;) {
      const r = await probe(this.port, 2500);
      if (r.state !== "studio" || !r.identity || !r.identity.busy
        || (this.instance && r.identity.instance !== this.instance) || Date.now() > until) break;
      await sleep(1000);
    }
    const down = await this.compose(["down", "-t", "10"], 120000);
    if ((await this.inspect()) !== false) {
      const target = this.containerId || this.container;
      await run(this.engine, this.engine === "docker" ? ["rm", "-f", target] : ["rm", "-f", "-t", "5", target], { timeoutMs: 60000 });
    }
    const still = await this.inspect();
    if (still !== false) {
      this._alive = true;            // uncertainty must not trigger serverLost/forget
      const reason = still === true ? "The server container could not be stopped."
        : `Could not confirm that the server container stopped: ${this.engine} inspection is unavailable or inconclusive. Restore engine access and retry; ownership was kept.`;
      throw new Error(`${reason}\n\n${[down.out, this._inspectError || ""].join("\n").trim().split("\n").slice(-20).join("\n")}`);
    }
    // Until the port is free: a restart reconnects straight away, and a dying
    // server still on it reads as "another program".
    const free = Date.now() + 10000;
    while (Date.now() < free) {
      const r = await probe(this.port, 1000);
      if (r.state !== "studio" || r.identity?.instance !== this.instance) break;
      await sleep(100);
    }
    this._alive = false;
    this.forget();
    this.pid = null;
    this.stopPending = false;
  }

  // Leaving it running: the record stays, so the next launch adopts it.
  detach() { this.onExit = null; this.unwatch(); }

  remember() {
    try { fs.writeFileSync(this.stateFile, JSON.stringify({ mode: "compose", instance: this.instance, compose: this.composeFile, port: this.port,
      engine: this.engine, container: this.container, containerId: this.containerId || null, project: this.project, stopPending: !!this.stopPending })); }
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

module.exports = { HOST, PORT, APP_ID, probe, legacyJobs, isRepo, findRepo, findStack, tail, alive, sleep, run, hostEnv, CLOSE_FDS,
  OwnedServer, ComposeServer };

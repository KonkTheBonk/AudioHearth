"use strict";
// The container controller: the one door through which the containerised web
// server starts, stops and recreates the model servers. It replaces the host's
// Podman socket in the server's container, which handed the server every
// container of this user; this answers for one compose project and a handful of
// verbs, and builds every command from fixed parts.
//
// HTTP over a unix socket (a file the server's container mounts), so no port is
// opened and only processes that can reach the file can ask. The server side is
// lib/tts_mounts.py (AUDIOBOOK_CONTROLLER).
//
//   GET  /status                       {project, engine}
//   GET  /containers[?running=1]       {ok, containers: [name, ...]}  this project's, by compose label
//   POST /compose {verb, services, no_deps, force_recreate, timeout_s}
//        verb: "up" (-d), "stop", "down"                  -> {code, stdout, output}
//   POST /container {action: "stop"|"restart", name}      -> {code, output}  only this project's
//
// No Electron import: tested with node --test like backend.js.
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");
const { run } = require("./backend");
const cdi = require("./install/cdi");

const SERVICE = /^[a-z0-9][a-z0-9_.-]{0,62}$/;
const MAX_BODY = 64 * 1024;
const MAX_TIMEOUT_S = 900;

// Every profile named in the compose file, so `down` sees -- and removes --
// every on-demand service, as tts_mounts' own COMPOSE_PROFILES did.
function profilesOf(composeFile) {
  let text = "";
  try { text = fs.readFileSync(composeFile, "utf8"); } catch { return []; }
  const names = new Set();
  for (const m of text.matchAll(/^\s*profiles:\s*\[([^\]]*)\]/gm)) {
    for (const p of m[1].split(",")) { const n = p.trim().replace(/^["']|["']$/g, ""); if (n) names.add(n); }
  }
  return [...names];
}

class Controller {
  constructor({ socketPath, composeFile, project, engine = "podman", useScope = true }) {
    if (!["podman", "docker"].includes(engine)) throw new Error(`Unknown container engine ${engine}`);
    Object.assign(this, { socketPath, composeFile, project, engine, useScope });
    this.server = null;
    this._queue = Promise.resolve();      // podman-compose is not safe to run concurrently
    this._scope = null;
  }

  get dir() { return path.dirname(this.composeFile); }

  env() {
    const env = { ...process.env };
    delete env.ELECTRON_RUN_AS_NODE;
    env.COMPOSE_PROFILES = profilesOf(this.composeFile).join(",");
    return env;
  }

  // Rootless podman leaves each container's conmon in the CALLER's cgroup;
  // started from this app, the containers' ports went dead when it exited
  // (found 2026-10-01). A transient systemd scope of their own outlives it.
  async scopePrefix() {
    if (!this.useScope || this.engine !== "podman") return [];
    if (this._scope === null) {
      const r = await run("systemd-run", ["--user", "--scope", "--quiet", "true"], { timeoutMs: 15000 });
      this._scope = r.code === 0 ? ["systemd-run", "--user", "--scope", "--quiet", "--collect"] : [];
    }
    return this._scope;
  }

  async _command(argv, timeoutMs) {
    const prefix = await this.scopePrefix();
    const full = [...prefix, ...argv];
    return run(full[0], full.slice(1), { cwd: this.dir, env: this.env(), timeoutMs });
  }

  composeArgv(args) {
    return this.engine === "docker"
      ? ["docker", "compose", "-p", this.project, "-f", this.composeFile, ...args]
      : ["podman-compose", "-p", this.project, "-f", this.composeFile, ...args];
  }

  serial(fn) {
    const next = this._queue.then(fn, fn);
    this._queue = next.catch(() => {});
    return next;
  }

  compose({ verb, services = [], no_deps = false, force_recreate = false, timeout_s = 180 }) {
    if (!["up", "stop", "down"].includes(verb)) throw new RequestError(`Unknown verb ${JSON.stringify(verb)}`);
    if (!Array.isArray(services) || services.some(s => typeof s !== "string" || !SERVICE.test(s))) {
      throw new RequestError("services must be a list of compose service names");
    }
    if (verb === "down" && services.length) throw new RequestError("down takes the whole project, not services");
    const args = verb === "up"
      ? ["up", "-d", ...(force_recreate ? ["--force-recreate"] : []), ...(no_deps ? ["--no-deps"] : []), ...services]
      : [verb, ...services];
    const timeoutMs = Math.min(Math.max(Number(timeout_s) || 180, 5), MAX_TIMEOUT_S) * 1000;
    return this.serial(async () => {
      const r = await this._command(this.composeArgv(args), timeoutMs);
      return { code: r.code, stdout: r.stdout, output: verb === "up" && r.code !== 0 ? cdi.explain(r.out) : r.out };
    });
  }

  async containers(runningOnly = false) {
    const label = `label=com.docker.compose.project=${this.project}`;
    const argv = [this.engine, "ps", ...(runningOnly ? [] : ["-a"]), "--format", "{{.Names}}", "--filter", label];
    const r = await run(argv[0], argv.slice(1), { env: this.env(), timeoutMs: 20000 });
    if (r.code !== 0) return { ok: false, containers: null, output: r.out };
    return { ok: true, containers: r.stdout.split("\n").map(s => s.trim()).filter(Boolean) };
  }

  async container({ action, name }) {
    if (!["stop", "restart"].includes(action)) throw new RequestError(`Unknown action ${JSON.stringify(action)}`);
    const listed = await this.containers(false);
    if (!listed.ok) return { code: null, output: `Could not list this project's containers: ${listed.output}` };
    if (!listed.containers.includes(name)) throw new RequestError(`${JSON.stringify(name)} is not a container of ${this.project}`);
    const argv = action === "stop" ? [this.engine, "stop", "-t", "10", name] : [this.engine, "restart", name];
    return this.serial(async () => {
      const r = await this._command(argv, 90000);
      return { code: r.code, output: r.out };
    });
  }

  async handle(req, res) {
    const reply = (status, body) => {
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(body));
    };
    try {
      const url = new URL(req.url, "http://controller");
      if (req.method === "GET" && url.pathname === "/status") return reply(200, { project: this.project, engine: this.engine });
      if (req.method === "GET" && url.pathname === "/containers") {
        return reply(200, await this.containers(url.searchParams.get("running") === "1"));
      }
      if (req.method === "POST" && (url.pathname === "/compose" || url.pathname === "/container")) {
        const body = await readJson(req);
        return reply(200, url.pathname === "/compose" ? await this.compose(body) : await this.container(body));
      }
      return reply(404, { error: `No ${req.method} ${url.pathname}` });
    } catch (e) {
      return reply(e instanceof RequestError ? 400 : 500, { error: e.message });
    }
  }

  start() {
    fs.mkdirSync(path.dirname(this.socketPath), { recursive: true, mode: 0o700 });
    try { fs.unlinkSync(this.socketPath); } catch { /* none left over */ }
    this.server = http.createServer((req, res) => { this.handle(req, res); });
    return new Promise((resolve, reject) => {
      this.server.once("error", reject);
      this.server.listen(this.socketPath, () => {
        try { fs.chmodSync(this.socketPath, 0o600); } catch { /* */ }
        resolve();
      });
    });
  }

  stop() {
    if (!this.server) return Promise.resolve();
    const server = this.server;
    this.server = null;
    return new Promise(resolve => server.close(() => {
      try { fs.unlinkSync(this.socketPath); } catch { /* */ }
      resolve();
    }));
  }
}

class RequestError extends Error {}

function readJson(req) {
  return new Promise((resolve, reject) => {
    let body = "";
    req.on("data", chunk => {
      body += chunk;
      if (body.length > MAX_BODY) { reject(new RequestError("request too large")); req.destroy(); }
    });
    req.on("end", () => {
      try { resolve(body ? JSON.parse(body) : {}); } catch { reject(new RequestError("body is not JSON")); }
    });
    req.on("error", reject);
  });
}

// Where the socket lives: the user's runtime dir, which the server's
// container mounts (compose.studio.yaml) -- the directory, so a socket made
// after the container started is still seen.
function defaultSocketPath() {
  const runtime = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`;
  return path.join(runtime, "audiobook-studio", "controller.sock");
}

module.exports = { Controller, profilesOf, defaultSocketPath };

"use strict";
// Every image is public: pulls never use a registry login. Sending a saved
// one can only break them -- a Docker Hub login whose token had expired made
// Hub refuse a public image ("unauthorized: incorrect username or password",
// a clean install on the test laptop, 2026-12-23). So a pull gets an empty set
// of credentials of its own; the user's login files are neither used nor changed.
//
// No Electron import: tested with node --test.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const LIMITED = /toomanyrequests|too many requests|rate limit/i;

// Podman reads only $REGISTRY_AUTH_FILE when it is set. Docker keeps its login
// in config.json beside things a pull does need (the current context, proxies,
// certificates), so it gets a copy of that folder with the login left out.
function anonymousEnv(engine, dir, env = process.env) {
  if (engine === "podman") {
    const file = path.join(dir, "auth.json");
    fs.writeFileSync(file, '{"auths":{}}\n', { mode: 0o600 });
    return { ...env, REGISTRY_AUTH_FILE: file };
  }
  const own = env.DOCKER_CONFIG || path.join(env.HOME || os.homedir(), ".docker");
  let config = {};
  try { config = JSON.parse(fs.readFileSync(path.join(own, "config.json"), "utf8")) || {}; } catch { /* none, or unreadable */ }
  for (const key of ["auths", "credsStore", "credHelpers"]) delete config[key];
  fs.writeFileSync(path.join(dir, "config.json"), JSON.stringify(config), { mode: 0o600 });
  let names = [];
  try { names = fs.readdirSync(own); } catch { /* no such folder */ }
  for (const name of names) if (name !== "config.json") fs.symlinkSync(path.join(own, name), path.join(dir, name));
  return { ...env, DOCKER_CONFIG: dir };
}

// Run `work(env)` with an environment whose pulls are anonymous.
async function anonymously(engine, work, env = process.env) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "audiohearth-pull-"));
  try { return await work(anonymousEnv(engine, dir, env)); }
  finally { fs.rmSync(dir, { recursive: true, force: true }); }     // links are removed, never followed
}

// What a failed pull means for the user; `lines` of the engine's own words.
function explain(output, lines = 12) {
  const said = String(output || "").trim().split("\n").slice(-lines).join("\n");
  return LIMITED.test(said)
    ? `Docker Hub limits how much one internet connection can download in a few hours, and that limit is reached. Nothing is wrong with this computer: wait a few hours, then try again. What is already downloaded is kept.\n\n${said}`
    : said;
}

module.exports = { anonymousEnv, anonymously, explain };

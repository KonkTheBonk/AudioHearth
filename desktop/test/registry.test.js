"use strict";
// Pulls never use a saved registry login (src/install/registry.js). No engine,
// no network: the fake engines only record what they were given.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const registry = require("../src/install/registry");
const deploy = require("../src/install/deploy");
const updates = require("../src/install/update");
const { defaultSelection } = require("../src/install/wizard");

const tmp = t => { const d = fs.mkdtempSync(path.join(os.tmpdir(), "registry-test-")); t.after(() => fs.rmSync(d, { recursive: true, force: true })); return d; };

// A home whose Docker Hub login no longer works, and engines on PATH that
// refuse a pull that carries it -- as Hub did on the test laptop.
function staleHome(t) {
  const dir = tmp(t), bin = path.join(dir, "bin"), docker = path.join(dir, ".docker");
  fs.mkdirSync(bin); fs.mkdirSync(path.join(docker, "contexts"), { recursive: true });
  const login = JSON.stringify({ auths: { "https://index.docker.io/v1/": { auth: "c3RhbGU=" } }, credsStore: "secretservice",
    credHelpers: { "docker.io": "x" }, currentContext: "rootless", proxies: { default: { httpProxy: "http://fixture.invalid" } } });
  fs.writeFileSync(path.join(docker, "config.json"), login);
  const engine = `#!/usr/bin/env bash
case "$1" in
  info) echo ${dir}; exit 0 ;;
  image) exit 1 ;;
  pull)
    if [ "$(basename "$0")" = podman ]; then used="\${REGISTRY_AUTH_FILE:-$HOME/.docker/config.json}"; else used="\${DOCKER_CONFIG:-$HOME/.docker}/config.json"; fi
    cp "$used" ${dir}/used.json; dirname "$used" > ${dir}/used.dir
    [ -n "$LIMIT" ] && { echo "toomanyrequests: You have reached your unauthenticated pull rate limit."; exit 1; }
    grep -qE 'auth":|credsStore|credHelpers' "$used" && { echo "unauthorized: incorrect username or password"; exit 1; }
    exit 0 ;;
esac
exit 0
`;
  for (const name of ["podman", "docker"]) fs.writeFileSync(path.join(bin, name), engine, { mode: 0o755 });
  const before = { PATH: process.env.PATH, HOME: process.env.HOME, REGISTRY_AUTH_FILE: process.env.REGISTRY_AUTH_FILE, DOCKER_CONFIG: process.env.DOCKER_CONFIG, LIMIT: process.env.LIMIT };
  t.after(() => { for (const [k, v] of Object.entries(before)) if (v === undefined) delete process.env[k]; else process.env[k] = v; });
  Object.assign(process.env, { PATH: `${bin}:${before.PATH}`, HOME: dir });
  delete process.env.REGISTRY_AUTH_FILE; delete process.env.DOCKER_CONFIG;
  return { dir, login, docker, used: () => JSON.parse(fs.readFileSync(path.join(dir, "used.json"), "utf8")), usedDir: () => fs.readFileSync(path.join(dir, "used.dir"), "utf8").trim() };
}
const REF = `docker.io/example/image@sha256:${"a".repeat(64)}`;

for (const engine of ["podman", "docker"]) {
  test(`${engine}: an expired saved login does not stop a pull, and is left as it was`, async t => {
    const h = staleHome(t);
    const r = await deploy.pull(engine, REF);
    assert.ok(r.ok, r.output);
    assert.ok(!/stale|c3RhbGU|credsStore|credHelpers/.test(JSON.stringify(h.used())));
    assert.equal(fs.readFileSync(path.join(h.docker, "config.json"), "utf8"), h.login);
    assert.ok(!fs.existsSync(h.usedDir()), "the temporary folder is removed");
    assert.ok(fs.existsSync(path.join(h.docker, "contexts")), "and nothing behind its links");
  });
}

test("docker keeps its context, proxies and other files, without the login", t => {
  const h = staleHome(t), dir = tmp(t);
  const env = registry.anonymousEnv("docker", dir);
  assert.equal(env.DOCKER_CONFIG, dir);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, "config.json"), "utf8")),
    { currentContext: "rootless", proxies: { default: { httpProxy: "http://fixture.invalid" } } });
  assert.equal(fs.realpathSync(path.join(dir, "contexts")), fs.realpathSync(path.join(h.docker, "contexts")));
});

test("the update check ignores the saved login too, and explains Docker Hub's limit", async t => {
  const h = staleHome(t);
  process.env.LIMIT = "1";
  await assert.rejects(updates.fetchRelease("podman", h.dir), e => /limit is reached/.test(e.message) && /toomanyrequests/.test(e.message));
  assert.deepEqual(h.used(), { auths: {} });
});

test("setup ticks the LLM and Breeze; Qwen only where no card can run Breeze", () => {
  const card = (id, ...ok) => ({ id, capabilities: Object.fromEntries(["llm", "tts", "seed_vc", "breeze"].map(k => [k, { ok: ok.includes(k) }])) });
  assert.deepEqual(defaultSelection([card("a", "llm", "tts", "seed_vc", "breeze")]), { a: ["llm", "breeze"] });
  assert.deepEqual(defaultSelection([card("a", "tts", "seed_vc", "breeze"), card("b", "llm", "tts")]), { a: ["breeze"], b: ["llm"] });
  assert.deepEqual(defaultSelection([card("a", "llm", "tts")]), { a: ["llm", "tts"] });
});

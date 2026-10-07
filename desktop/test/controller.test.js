"use strict";
// The container controller (src/controller.js), against fake podman and
// podman-compose that record what they were asked to run.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { Controller, profilesOf } = require("../src/controller");

const FAKECTL = path.join(__dirname, "fixtures", "fakectl");

function request(socketPath, method, urlPath, body) {
  return new Promise((resolve, reject) => {
    const req = http.request({ socketPath, method, path: urlPath, headers: { "content-type": "application/json" } }, res => {
      let data = "";
      res.on("data", d => { data += d; });
      res.on("end", () => resolve({ status: res.statusCode, body: JSON.parse(data) }));
    });
    req.on("error", reject);
    if (body !== undefined) req.write(JSON.stringify(body));
    req.end();
  });
}

async function withController(fn, { containers = "" } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ctl-"));
  const composeFile = path.join(dir, "docker-compose.yaml");
  fs.writeFileSync(composeFile, 'services:\n  a:\n    profiles: ["vc"]\n  b:\n    profiles: ["amd", "breeze"]\n');
  const calls = path.join(dir, "calls");
  const saved = { PATH: process.env.PATH, FAKE_CALLS: process.env.FAKE_CALLS, FAKE_CONTAINERS: process.env.FAKE_CONTAINERS };
  Object.assign(process.env, { PATH: `${FAKECTL}:${process.env.PATH}`, FAKE_CALLS: calls, FAKE_CONTAINERS: containers });
  const socketPath = path.join(dir, "run", "controller.sock");
  const ctl = new Controller({ socketPath, composeFile, project: "ai-tts", useScope: false });
  await ctl.start();
  const read = () => (fs.existsSync(calls) ? fs.readFileSync(calls, "utf8").trim().split("\n") : []);
  try { await fn({ ctl, socketPath, read, composeFile }); }
  finally {
    await ctl.stop();
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
  }
}

test("every profile of the compose file is passed, so down sees the on-demand services", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ctl-"));
  const file = path.join(dir, "c.yaml");
  fs.writeFileSync(file, 'x:\n  profiles: ["vc"]\ny:\n  profiles: [amd, "breeze-amd"]\n');
  assert.deepEqual(profilesOf(file).sort(), ["amd", "breeze-amd", "vc"]);
});

test("compose verbs become fixed command lines for this one project", async () => {
  await withController(async ({ socketPath, read, composeFile }) => {
    const up = await request(socketPath, "POST", "/compose",
      { verb: "up", services: ["llm-4070", "breeze-tts"], no_deps: true, force_recreate: true });
    assert.equal(up.status, 200);
    assert.equal(up.body.code, 0);
    await request(socketPath, "POST", "/compose", { verb: "stop", services: ["qwen3-tts"] });
    await request(socketPath, "POST", "/compose", { verb: "down" });
    const lines = read();
    assert.equal(lines[0], `-p ai-tts -f ${composeFile} up -d --force-recreate --no-deps llm-4070 breeze-tts|COMPOSE_PROFILES=vc,amd,breeze`);
    assert.match(lines[1], /^-p ai-tts -f .* stop qwen3-tts\|/);
    assert.match(lines[2], /^-p ai-tts -f .* down\|/);
  });
});

test("anything but a known verb and plain service names is refused, and nothing runs", async () => {
  await withController(async ({ socketPath, read }) => {
    for (const body of [
      { verb: "exec", services: [] },
      { verb: "up", services: ["--privileged"] },
      { verb: "up", services: ["a; rm -rf ~"] },
      { verb: "up", services: "breeze-tts" },
      { verb: "down", services: ["breeze-tts"] },
    ]) {
      const r = await request(socketPath, "POST", "/compose", body);
      assert.equal(r.status, 400, JSON.stringify(body));
    }
    assert.deepEqual(read(), [], "a refused request ran something");
    assert.equal((await request(socketPath, "GET", "/nothing")).status, 404);
  });
});

test("containers are listed by this project's label, and only those can be stopped or restarted", async () => {
  await withController(async ({ socketPath, read }) => {
    const listed = await request(socketPath, "GET", "/containers?running=1");
    assert.deepEqual(listed.body, { ok: true, containers: ["ai-tts_breeze-tts_1", "ai-tts_llm-4070_1"] });
    assert.ok(read()[0].includes("--filter label=com.docker.compose.project=ai-tts") && !read()[0].includes("-a"));
    const restart = await request(socketPath, "POST", "/container", { action: "restart", name: "ai-tts_breeze-tts_1" });
    assert.equal(restart.body.code, 0);
    const foreign = await request(socketPath, "POST", "/container", { action: "stop", name: "comfyui" });
    assert.equal(foreign.status, 400, "a container of another project was accepted");
    const lines = read();
    assert.ok(lines.includes("restart ai-tts_breeze-tts_1"), lines.join("\n"));
    assert.ok(!lines.some(l => l.includes("comfyui") && !l.startsWith("ps")), "the foreign container was touched");
  }, { containers: "ai-tts_breeze-tts_1 ai-tts_llm-4070_1" });
});

test("the socket is private to this user and gone once stopped", async () => {
  let socket;
  await withController(async ({ socketPath }) => {
    socket = socketPath;
    assert.equal(fs.statSync(socketPath).mode & 0o777, 0o600);
    assert.equal((await request(socketPath, "GET", "/status")).body.project, "ai-tts");
  });
  assert.ok(!fs.existsSync(socket), "the socket file was left behind");
});

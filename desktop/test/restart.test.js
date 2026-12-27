"use strict";
// The app starting itself again (src/restart.js).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { startAfterExit, restartEnv } = require("../src/restart");
const { run } = require("../src/backend");

const until = async (check, ms = 8000) => { const end = Date.now() + ms; while (!check() && Date.now() < end) await new Promise(r => setTimeout(r, 50)); return check(); };

test("the new copy starts once the old one is gone, on its own and with no privilege restriction", async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "restart-test-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const target = path.join(dir, "New App.AppImage"), out = path.join(dir, "out");
  fs.writeFileSync(target, `#!/bin/sh\n{ grep NoNewPrivs /proc/self/status; ps -o sid= -p $$; echo "$1"; echo "appdir=$APPDIR"; } > "${out}.tmp"; mv "${out}.tmp" "${out}"\n`, { mode: 0o755 });
  const old = spawn("sleep", ["60"]);
  t.after(() => old.kill("SIGKILL"));
  const child = startAfterExit(target, ["a b"], { pid: old.pid, env: { ...process.env, APPDIR: "/tmp/.mount_old" } });
  await new Promise(r => setTimeout(r, 700));
  assert.ok(!fs.existsSync(out), "it waits: the old copy still holds the instance lock");
  old.kill("SIGKILL");
  assert.ok(await until(() => fs.existsSync(out)));
  const [privs, sid, arg, appdir] = fs.readFileSync(out, "utf8").split("\n");
  const own = fs.readFileSync("/proc/self/status", "utf8").match(/NoNewPrivs:\s*(\d)/)[1];
  assert.match(privs, new RegExp(`NoNewPrivs:\\s*${own}`));
  assert.equal(Number(sid), child.pid, "a session of its own: closing the old one does not take it along");
  assert.equal(arg, "a b");
  assert.equal(appdir, "appdir=");
});

// The AppImage runtime's pipe and Chromium's sockets are inheritable; two-digit
// numbers matter, dash cannot close those.
const leaky = fd => (file, args, options) => spawn(file, args,
  { ...options, stdio: [...[0, 1, 2].map(i => Array.isArray(options.stdio) ? options.stdio[i] : options.stdio), ...Array(15).fill(fd)] });
const LIST = "for fd in /proc/$$/fd/*; do readlink $fd || :; done";

test("no open file of the old copy reaches the new one, or a command it runs", async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "restart-test-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const held = path.join(dir, "keep-alive"), target = path.join(dir, "app"), out = path.join(dir, "out");
  const fd = fs.openSync(held, "w");
  t.after(() => fs.closeSync(fd));
  fs.writeFileSync(target, `#!/bin/sh\n{ ${LIST}; } > "${out}.tmp"; mv "${out}.tmp" "${out}"\n`, { mode: 0o755 });
  const old = spawn("true"); await new Promise(r => old.on("exit", r));
  startAfterExit(target, [], { pid: old.pid, start: leaky(fd) });
  assert.ok(await until(() => fs.existsSync(out)));
  assert.ok(!fs.readFileSync(out, "utf8").includes(held));

  const plain = await new Promise(r => { let o = ""; const c = leaky(fd)("sh", ["-c", LIST], { stdio: ["ignore", "pipe", "ignore"] }); c.stdout.on("data", d => o += d); c.on("close", () => r(o)); });
  assert.ok(plain.includes(held), "the probe does see a file that is passed on");
  const r = await run("sh", ["-c", LIST], { start: leaky(fd) });
  assert.equal(r.code, 0);
  assert.ok(!r.stdout.includes(held));
});

test("run: arguments, exit codes and a missing command are as without the shell", async () => {
  const r = await run("sh", ["-c", 'printf "%s|" "$@"; exit 7', "x", "a b", "$HOME", ""]);
  assert.deepEqual([r.code, r.stdout], [7, "a b|$HOME||"]);
  const missing = await run("no-such-command-here", []);
  assert.ok(missing.code !== 0 && missing.code !== 127, "a spawn error, as before");
  assert.match(missing.out, /ENOENT/);
});

test("nothing of the old AppImage is passed on", () => {
  const env = restartEnv({ APPDIR: "/tmp/.mount_a", APPIMAGE: "/x", ARGV0: "x", OWD: "/", HOME: "/h",
    PATH: "/tmp/.mount_a:/usr/bin", LD_LIBRARY_PATH: "/tmp/.mount_a/usr/lib" });
  assert.deepEqual(env, { HOME: "/h", PATH: "/usr/bin" });
});

test("Electron's own relaunch is not used: it cannot open an AppImage", () => {
  const main = fs.readFileSync(path.join(__dirname, "../src/main.js"), "utf8");
  assert.doesNotMatch(main, /app\.relaunch\(/);
});

"use strict";
// The app starting itself again (src/restart.js).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { startAfterExit, restartEnv } = require("../src/restart");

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

test("nothing of the old AppImage is passed on", () => {
  const env = restartEnv({ APPDIR: "/tmp/.mount_a", APPIMAGE: "/x", ARGV0: "x", OWD: "/", HOME: "/h",
    PATH: "/tmp/.mount_a:/usr/bin", LD_LIBRARY_PATH: "/tmp/.mount_a/usr/lib" });
  assert.deepEqual(env, { HOME: "/h", PATH: "/usr/bin" });
});

test("Electron's own relaunch is not used: it cannot open an AppImage", () => {
  const main = fs.readFileSync(path.join(__dirname, "../src/main.js"), "utf8");
  assert.doesNotMatch(main, /app\.relaunch\(/);
});

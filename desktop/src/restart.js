"use strict";
// Start this app again after it has quit (an update, "Check again").
//
// Not app.relaunch(): Electron starts the new process with no_new_privs set, and
// under it the setuid fusermount may not mount the AppImage: "Cannot mount
// AppImage, please check your FUSE setup" (the laptop, 2026-12-24; measured with
// Electron 44: NoNewPrivs 1 after app.relaunch, 0 after a plain spawn). Every
// self-update up to 0.5.4 ended with the app closed.
//
// No Electron import: tested with node --test.
const { spawn } = require("node:child_process");
const { hostEnv, CLOSE_FDS } = require("./backend");

// Waits for the old process: it holds Electron's instance lock until it is
// gone. /proc/<pid>/exe is unreadable for a zombie, unlike kill -0. After 60 s
// the new copy starts anyway and says that another one is running.
// Runs behind CLOSE_FDS: with the old AppImage's keep-alive pipe passed on, its
// runtime and /tmp/.mount_* stayed for as long as the new copy ran.
const WAIT = 'n=0; while [ -e "/proc/$1/exe" ] && [ $n -lt 300 ]; do sleep 0.2; n=$((n+1)); done; shift; exec "$@"';

function restartEnv(env = process.env) {
  const out = { ...hostEnv(env) };
  for (const key of ["APPDIR", "APPIMAGE", "ARGV0", "OWD"]) delete out[key];     // the next AppImage sets its own
  return out;
}

// Returns at once; `target` starts when process `pid` has ended.
function startAfterExit(target, args = [], { pid = process.pid, env = process.env, start = spawn } = {}) {
  const child = start("/bin/bash", ["-c", CLOSE_FDS, "/bin/sh", "-c", WAIT, "audiohearth-restart", String(pid), target, ...args],
    { cwd: "/", env: restartEnv(env), detached: true, stdio: "ignore" });
  child.on("error", err => console.error(`Could not start the app again: ${err.message}`));
  child.unref();
  return child;
}

module.exports = { startAfterExit, restartEnv };

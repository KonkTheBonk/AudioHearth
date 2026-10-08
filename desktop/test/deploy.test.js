"use strict";
// Pull progress and the environment the app's commands run in (src/install/deploy.js, src/backend.js).
const test = require("node:test");
const assert = require("node:assert/strict");
const { parsePullLine } = require("../src/install/deploy");
const { hostEnv } = require("../src/backend");

test("Docker's terminal progress becomes bytes per layer", () => {
  // Captured from `docker pull` under a pseudo-terminal, 2026-10-08.
  assert.deepEqual(parsePullLine("\x1b[1A\x1b[2K\r61d5a0d738f6: Downloading [==============>          ]  45.38MB/158.1MB"),
    { layer: "61d5a0d738f6", phase: "download", done: 45380000, total: 158100000 });
  assert.deepEqual(parsePullLine("8b068c321b37: Pull complete "), { layer: "8b068c321b37", complete: "Pull complete" });
  assert.deepEqual(parsePullLine("abbffdf042e7: Already exists"), { layer: "abbffdf042e7", complete: "Already exists" });
  assert.equal(parsePullLine("61d5a0d738f6: Extracting [=>   ]  1.2GB/3.4GB").phase, "extract");
});

test("a Podman progress bar, where a build draws one, is read too; other lines are not progress", () => {
  const p = parsePullLine("Copying blob sha256:1a2b3c4d5e6f7a8b 12.3MiB / 45.6MiB [====>-----]");
  assert.equal(p.layer, "1a2b3c4d5e6f");
  assert.equal(Math.round(p.total), Math.round(45.6 * 1048576));
  assert.equal(parsePullLine("Getting image source signatures"), null);
  assert.equal(parsePullLine("Trying to pull docker.io/konkthebonk/audiobook-studio@sha256:abc..."), null);
});

test("commands run without the AppImage's own libraries and folders", () => {
  const env = hostEnv({ APPDIR: "/tmp/.mount_Audio123", PATH: "/tmp/.mount_Audio123:/tmp/.mount_Audio123/usr/sbin:/usr/bin:/bin",
    LD_LIBRARY_PATH: "/tmp/.mount_Audio123/usr/lib", XDG_DATA_DIRS: "/tmp/.mount_Audio123/usr/share/:/usr/share", HOME: "/home/t" });
  assert.equal(env.PATH, "/usr/bin:/bin");
  assert.equal(env.LD_LIBRARY_PATH, undefined, "nothing of the user's was on it");
  assert.equal(env.XDG_DATA_DIRS, "/usr/share");
  assert.equal(env.HOME, "/home/t");
  const plain = { PATH: "/usr/bin" };
  assert.equal(hostEnv(plain), plain, "outside an AppImage: untouched");
});

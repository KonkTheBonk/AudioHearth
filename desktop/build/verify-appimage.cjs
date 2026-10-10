"use strict";
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { execFile } = require("node:child_process");
const { promisify } = require("node:util");
const run = promisify(execFile);

async function verifyAppImage(artifact) {
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "audiobook-artifact-"));
  try {
    await run(path.resolve(artifact), ["--appimage-extract"], { cwd: tmp, timeout: 60000, maxBuffer: 8 * 1024 * 1024 });
    const root = path.join(tmp, "squashfs-root");
    if (await fs.readFile(path.join(root, "AppRun"), "utf8") !== await fs.readFile(path.join(__dirname, "AppRun"), "utf8")) {
      throw new Error("The artifact does not contain the project-owned sandbox launcher.");
    }
    if (!((await fs.stat(path.join(root, "AppRun"))).mode & 0o111)) {
      throw new Error("The artifact launcher is not executable.");
    }
    if (await fs.readFile(path.join(root, "sandbox-recovery.txt"), "utf8") !== await fs.readFile(path.resolve(__dirname, "../../docs/appimage-sandbox.md"), "utf8")) {
      throw new Error("The artifact does not contain the current recovery guide.");
    }
    const entries = (await fs.readdir(root)).filter(file => file.endsWith(".desktop"));
    if (!entries.length) throw new Error("The artifact has no desktop entry.");
    for (const file of entries) {
      const desktop = await fs.readFile(path.join(root, file), "utf8");
      if (!/^Exec=AppRun(?:\s|$)/m.test(desktop) || /^Exec=.*--(?:no-sandbox|disable-(?:gpu|seccomp-filter|namespace)-sandbox)/m.test(desktop)) {
        throw new Error(`Unsafe or unexpected desktop entry: ${file}`);
      }
    }
    console.log(`Verified packaged sandbox launcher: ${path.basename(artifact)}`);
  } finally {
    await fs.rm(tmp, { recursive: true, force: true });
  }
}

module.exports = async function afterAllArtifactBuild(result) {
  for (const file of result.artifactPaths.filter(file => file.endsWith(".AppImage"))) await verifyAppImage(file);
  return [];
};
module.exports.verifyAppImage = verifyAppImage;
if (require.main === module) {
  if (process.argv.length !== 3) { console.error("Usage: node build/verify-appimage.cjs <artifact.AppImage>"); process.exitCode = 1; }
  else verifyAppImage(process.argv[2]).catch(err => { console.error(err.message); process.exitCode = 1; });
}

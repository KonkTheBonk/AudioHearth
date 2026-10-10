"use strict";
const fs = require("node:fs/promises");
const path = require("node:path");

// The pinned builder generates AppRun in its staging directory, then copies
// appOutDir over it. Ship our launcher through that observed copy stage;
// inspect the extracted artifact whenever the builder is upgraded.
module.exports = async function afterPack(context) {
  if (context.electronPlatformName !== "linux") return;
  const root = context.appOutDir;
  await fs.copyFile(path.join(__dirname, "AppRun"), path.join(root, "AppRun"));
  await fs.chmod(path.join(root, "AppRun"), 0o755);
  await fs.copyFile(path.resolve(__dirname, "../../docs/appimage-sandbox.md"), path.join(root, "sandbox-recovery.txt"));
};

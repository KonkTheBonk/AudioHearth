"use strict";
// Runs before normal startup and never invokes the backend or installer.
const path = require("node:path");

const PROBE_SWITCH = "audiobook-sandbox-probe";
const UNSAFE_SWITCHES = ["no-sandbox", "disable-gpu-sandbox", "disable-seccomp-filter-sandbox", "disable-namespace-sandbox"];

function disabledReason(commandLine) {
  const flags = UNSAFE_SWITCHES.filter(flag => commandLine.hasSwitch(flag));
  return flags.length ? `Sandbox-disable flags are unsupported: ${flags.map(flag => `--${flag}`).join(", ")}. Remove them and launch again. See the AppImage sandbox recovery guide.` : null;
}

async function runProbe(BrowserWindow) {
  const probe = new BrowserWindow({ show: false, webPreferences: {
    sandbox: true, contextIsolation: true, nodeIntegration: false, webSecurity: true,
    preload: path.join(__dirname, "sandbox-probe.js"),
  } });
  try {
    probe.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
    probe.webContents.on("will-navigate", event => event.preventDefault());
    probe.webContents.on("will-attach-webview", event => event.preventDefault());
    await probe.loadURL("data:text/html,<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'\"><title>Sandbox check</title>");
    const result = await probe.webContents.executeJavaScript("({sandboxed: window.sandboxProbe?.sandboxed, isolated: window.sandboxProbe?.isolated, node: typeof require, process: typeof process})");
    if (!result.sandboxed || !result.isolated || result.node !== "undefined" || result.process !== "undefined") {
      throw new Error("The packaged renderer did not pass the sandbox/isolation check.");
    }
    console.log("Audiobook Studio: Chromium sandbox probe passed.");
  } finally {
    probe.destroy();
  }
}

module.exports = { PROBE_SWITCH, UNSAFE_SWITCHES, disabledReason, runProbe };

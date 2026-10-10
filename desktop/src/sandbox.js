"use strict";
// Runs before normal startup and never invokes the backend or installer.
//
// The sandbox is a STRONG RECOMMENDATION, never a block (user decision,
// 2026-10-10): the app never changes system security settings or installs
// anything on its own, and the user decides. When the launcher's probe finds
// the sandbox blocked, it starts the app with --no-sandbox plus BLOCKED_SWITCH,
// and confirmBlocked() asks first -- the safe answer is the default -- unless
// the user ticked "Never ask me again" earlier. Every launch probes again, so a
// fixed system gets its sandbox back without anyone undoing that choice.
const fs = require("node:fs");
const path = require("node:path");

const PROBE_SWITCH = "audiobook-sandbox-probe";
const BLOCKED_SWITCH = "audiobook-sandbox-blocked";
const UNSAFE_SWITCHES = ["no-sandbox", "disable-gpu-sandbox", "disable-seccomp-filter-sandbox", "disable-namespace-sandbox"];
const CHOICE_FILE = "sandbox-choice.json";

// Sandbox-disable flags on this launch: the launcher's own (sandbox blocked) or
// the user's (their choice -- warned about, not refused).
function disabledFlags(commandLine) {
  return UNSAFE_SWITCHES.filter(flag => commandLine.hasSwitch(flag));
}

const choicePath = userData => path.join(userData, CHOICE_FILE);

function remembered(userData) {
  try { return JSON.parse(fs.readFileSync(choicePath(userData), "utf8")).without_sandbox === true; }
  catch { return false; }
}

function remember(userData) {
  fs.mkdirSync(userData, { recursive: true });
  fs.writeFileSync(choicePath(userData), JSON.stringify({ without_sandbox: true, at: new Date().toISOString() }, null, 2));
}

function forget(userData) {
  try { fs.unlinkSync(choicePath(userData)); } catch { /* nothing remembered */ }
}

const BUTTONS = ["Show me how to fix it", "Check again", "Continue without the sandbox", "Quit"];

// "continue" | "retry" | "quit". `openGuide()` shows the recovery guide; the
// question comes back after it. "Check again" is offered only when the launch
// can be repeated (`canRetry`: a packaged AppImage).
async function confirmBlocked({ dialog, openGuide, userData, detail = "", canRetry = true }) {
  if (remembered(userData)) return "continue";
  const buttons = canRetry ? BUTTONS : BUTTONS.filter(b => b !== "Check again");
  for (;;) {
    const { response, checkboxChecked } = await dialog.showMessageBox({
      type: "warning", title: "Audiobook Studio: sandbox blocked",
      message: "This system blocks the Chromium sandbox. We strongly recommend fixing that before you continue.",
      detail: "The sandbox keeps web content the app shows away from the rest of your computer. Without it the app "
        + "still works, but a flaw in a page it displays would reach further.\n\n"
        + "Nothing has been changed or installed, and the app never changes your system's security settings by "
        + "itself. The guide explains the fix for your system; the choice is yours."
        + (detail ? `\n\nWhat the check reported:\n${detail}` : ""),
      buttons, defaultId: 0, cancelId: buttons.length - 1, noLink: true,
      checkboxLabel: "Never ask me again (always continue without the sandbox when it is blocked)",
      checkboxChecked: false,
    });
    const choice = buttons[response];
    if (choice === "Show me how to fix it") { await openGuide(); continue; }
    if (choice === "Check again") return "retry";
    if (choice === "Continue without the sandbox") {
      if (checkboxChecked) remember(userData);
      return "continue";
    }
    return "quit";
  }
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

module.exports = { PROBE_SWITCH, BLOCKED_SWITCH, UNSAFE_SWITCHES, CHOICE_FILE, disabledFlags, remembered, remember,
  forget, confirmBlocked, runProbe };

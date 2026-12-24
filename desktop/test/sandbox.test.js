"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path"), vm = require("node:vm");
const { spawnSync } = require("node:child_process");
const sandbox = require("../src/sandbox"), afterPack = require("../build/after-pack.cjs");
const { verifyAppImage } = require("../build/verify-appimage.cjs");
const launcher = path.resolve(__dirname, "../build/AppRun");
function temp(t) { const dir = fs.mkdtempSync(path.join(os.tmpdir(), "studio sandbox ")); t.after(() => fs.rmSync(dir, { recursive: true, force: true })); return dir; }
function fixture(t, { probes = [0], answers = [], dialog = "zenity", timeout = true } = {}) {
  const dir = temp(t), bin = path.join(dir, "hostbin"); fs.mkdirSync(bin);
  for (const name of ["rm", "mktemp", "cat", "readlink", "dirname", ...(timeout ? ["timeout"] : [])]) fs.symlinkSync(`/usr/bin/${name}`, path.join(bin, name));
  const recorder = `#!${process.execPath}
const fs = require('node:fs'), args = process.argv.slice(2);
const calls = fs.existsSync(process.env.CALLS) ? fs.readFileSync(process.env.CALLS, 'utf8').trim().split('\\n').filter(Boolean).map(JSON.parse) : [];
const kind = process.argv[1].endsWith('audiobook-studio') ? (args.includes('--audiobook-sandbox-probe') ? 'probe' : 'app') : 'dialog';
fs.appendFileSync(process.env.CALLS, JSON.stringify({kind, args, ld: process.env.LD_LIBRARY_PATH, runAsNode: process.env.ELECTRON_RUN_AS_NODE, nodeOptions: process.env.NODE_OPTIONS, detail: process.env.AUDIOBOOK_SANDBOX_DETAIL}) + '\\n');
if (kind === 'probe') { const code = JSON.parse(process.env.PROBES)[calls.filter(c => c.kind === 'probe').length] ?? 1; if (code) console.error('fixture: namespace denied'); process.exit(code); }
if (kind === 'dialog') process.exit(JSON.parse(process.env.ANSWERS)[calls.filter(c => c.kind === 'dialog').length] ?? 1);
`;
  fs.writeFileSync(path.join(dir, "audiobook-studio"), recorder, { mode: 0o755 });
  if (dialog) fs.writeFileSync(path.join(bin, dialog), recorder, { mode: 0o755 });
  fs.copyFileSync(launcher, path.join(dir, "AppRun")); fs.writeFileSync(path.join(dir, "sandbox-recovery.txt"), "fixture recovery guide");
  const calls = path.join(dir, "calls.jsonl"), env = { PATH: bin, APPDIR: dir, TMPDIR: dir, CALLS: calls, PROBES: JSON.stringify(probes), ANSWERS: JSON.stringify(answers), ELECTRON_RUN_AS_NODE: "1", NODE_OPTIONS: "--invalid-fixture-option" };
  return { dir, env, run: (...args) => spawnSync("/bin/bash", [path.join(dir, "AppRun"), ...args], { env, encoding: "utf8", timeout: 5000 }),
    calls: () => fs.existsSync(calls) ? fs.readFileSync(calls, "utf8").trim().split("\n").map(JSON.parse) : [],
    logs: () => fs.readdirSync(dir).filter(name => (name.startsWith("audiobook-sandbox.") || name.startsWith("audiobook-probe."))) };
}
test("allowed launch probes first, never injects flags, and preserves argument boundaries", t => {
  const f = fixture(t), r = f.run("a file with spaces", "https://example.test/?x=1&y=2"); assert.equal(r.status, 0, r.stderr);
  const calls = f.calls(); assert.deepEqual(calls.map(c => c.kind), ["probe", "app"]);
  assert.equal(calls[0].args[0], "--audiobook-sandbox-probe");
  assert.match(calls[0].args[1], /^--audiobook-sandbox-profile=\//);
  assert.equal(calls[0].args[2], calls[0].args[1].replace("--audiobook-sandbox-profile=", "--user-data-dir=")); assert.deepEqual(calls[1].args, ["a file with spaces", "https://example.test/?x=1&y=2"]);
  assert.equal(calls[0].runAsNode, undefined); assert.equal(calls[0].nodeOptions, undefined); assert.equal(calls[0].ld, `${f.dir}/usr/lib`); assert.deepEqual(f.logs(), []);
});
const BLOCKED = ["--no-sandbox", `--${sandbox.BLOCKED_SWITCH}`];
test("a blocked probe starts the app in blocked mode, which asks first; nothing else is run", t => {
  const f = fixture(t, { probes: [1] }), r = f.run("a file with spaces"); assert.equal(r.status, 0, r.stderr);
  const calls = f.calls(); assert.deepEqual(calls.map(c => c.kind), ["probe", "app"]);
  assert.deepEqual(calls[1].args, [...BLOCKED, "a file with spaces"]);
  assert.match(calls[1].detail, /fixture: namespace denied/); assert.match(calls[1].detail, /exit 1/);
  assert.match(r.stderr, /No services were started/); assert.equal(calls[1].ld, `${f.dir}/usr/lib`);
  assert.equal(calls.filter(c => c.kind === "dialog").length, 0, "no host dialog tool is needed or used");
  assert.deepEqual(f.logs(), []);
});
test("missing timeout cannot check, so the app asks; sandbox help does not invoke Electron", t => {
  const f = fixture(t, { timeout: false }), r = f.run(); assert.equal(r.status, 0, r.stderr);
  const calls = f.calls(); assert.deepEqual(calls.map(c => c.kind), ["app"]);
  assert.deepEqual(calls[0].args, BLOCKED); assert.match(calls[0].detail, /GNU coreutils/);
  const help = fixture(t).run("--audiobook-sandbox-help"); assert.equal(help.status, 0); assert.match(help.stdout, /fixture recovery guide/);
});
for (const flag of sandbox.UNSAFE_SWITCHES) test(`--${flag} is the user's choice: no probe, a warning, arguments as given`, t => {
  for (const arg of [`--${flag}`, `--${flag}=false`]) {
    const f = fixture(t), r = f.run("first", arg); assert.equal(r.status, 0, r.stderr);
    assert.match(r.stderr, /Not recommended/); assert.deepEqual(f.calls().map(c => [c.kind, c.args]), [["app", ["first", arg]]]);
  }
  assert.deepEqual(sandbox.disabledFlags({ hasSwitch: name => name === flag }), [flag]);
});
test("failed scratch-profile allocation never removes an inherited path", t => {
  const f = fixture(t, { dialog: null });
  const sentinel = path.join(f.dir, "unrelated"); fs.mkdirSync(sentinel);
  fs.writeFileSync(path.join(sentinel, "keep.txt"), "unrelated data");
  f.env.PROFILE = sentinel;
  const mktemp = path.join(f.dir, "hostbin", "mktemp"); fs.unlinkSync(mktemp);
  fs.writeFileSync(mktemp, '#!/bin/bash\n[ "$1" = -d ] && exit 1\nexec /usr/bin/mktemp "$@"\n', { mode: 0o755 });
  assert.equal(f.run().status, 1);
  assert.equal(fs.readFileSync(path.join(sentinel, "keep.txt"), "utf8"), "unrelated data");
  assert.deepEqual(f.logs(), []);
  assert.deepEqual(f.calls(), []);
});
test("a hung probe is bounded, then the app asks", t => {
  const f = fixture(t, { dialog: null }), text = fs.readFileSync(path.join(f.dir, "AppRun"), "utf8"); assert.match(text, /timeout --kill-after=2s 20s/);
  fs.writeFileSync(path.join(f.dir, "AppRun"), text.replace("--kill-after=2s 20s", "--kill-after=0.1s 0.1s"));
  fs.writeFileSync(path.join(f.dir, "audiobook-studio"), `#!${process.execPath}\nif (process.argv.includes("--audiobook-sandbox-probe")) setInterval(() => {}, 1000);\nelse require("node:fs").writeFileSync(process.env.CALLS, JSON.stringify(process.argv.slice(2)));\n`);
  const r = f.run(); assert.equal(r.status, 0, r.stderr); assert.match(r.stderr, /exit 124/);
  assert.deepEqual(JSON.parse(fs.readFileSync(f.env.CALLS, "utf8")), BLOCKED); assert.deepEqual(f.logs(), []);
});
function mainContext(t, flags = [], probeFailure = false, profileValue = null, { ready = false, choice = "quit" } = {}) {
  const dir = temp(t), calls = [], handlers = new Map();
  const app = { isPackaged: true, commandLine: { hasSwitch: name => flags.includes(name), getSwitchValue: () => profileValue === null ? dir : profileValue }, enableSandbox: () => calls.push("enableSandbox"), requestSingleInstanceLock: () => { calls.push("lock"); return true; }, getPath: () => dir, setPath: () => {}, exit: code => calls.push(`exit:${code}`), on: () => {}, whenReady: () => (ready || flags.includes(sandbox.PROBE_SWITCH)) ? Promise.resolve() : new Promise(() => {}) };
  const electron = { app, ipcMain: { handle: (name, fn) => handlers.set(name, fn) } };
  const context = vm.createContext({ __dirname: path.resolve(__dirname, "../src"), console: { log() {}, error() {}, warn() {} }, process: { env: { APPIMAGE: "/fixture/Audiobook.AppImage" }, argv: ["/fixture/audiobook-studio", ...flags.map(f => `--${f}`), "a book.epub"], pid: 999999, execPath: process.execPath, versions: {} }, setImmediate, URL,
    require: name => { if (name === "electron") return electron; if (name === "./sandbox") return { ...sandbox, confirmBlocked: async () => { calls.push(`ask:${choice}`); return choice; }, runProbe: async () => { calls.push("probe"); if (probeFailure) throw new Error("fixture denied"); } }; if (name === "./restart") return { startAfterExit: (target, args) => calls.push(`restart:${target}:${JSON.stringify(args)}`) }; if (name === "./backend") return { HOST: "127.0.0.1", PORT: 8000 }; if (name.startsWith("./")) return {}; return require(name); } });
  vm.runInContext(fs.readFileSync(path.resolve(__dirname, "../src/main.js"), "utf8"), context); return { context, calls, handlers, dir };
}
test("main probe never locks, writes state or registers application IPC", async t => {
  for (const fail of [false, true]) { const f = mainContext(t, [sandbox.PROBE_SWITCH], fail); await new Promise(resolve => setImmediate(resolve)); assert.deepEqual(f.calls, ["enableSandbox", "probe", `exit:${fail ? 78 : 0}`]); assert.equal(f.handlers.size, 0); assert.deepEqual(fs.readdirSync(f.dir), []); }
});
test("internal probe rejects missing or relative scratch profile before ready", t => {
  for (const profile of ["", "relative-profile"]) {
    const f = mainContext(t, [sandbox.PROBE_SWITCH], false, profile);
    assert.deepEqual(f.calls, ["enableSandbox", "exit:78"]);
    assert.equal(f.handlers.size, 0);
    assert.deepEqual(fs.readdirSync(f.dir), []);
  }
});
test("dedicated probe preload exposes only sandbox facts", () => {
  let exposed;
  vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "../src/sandbox-probe.js"), "utf8"), {
    process: { sandboxed: true, contextIsolated: true },
    require: name => {
      assert.equal(name, "electron");
      return { contextBridge: { exposeInMainWorld: (name, facts) => { exposed = { name, facts }; } } };
    },
  });
  assert.equal(exposed.name, "sandboxProbe");
  assert.deepEqual(Object.keys(exposed.facts), ["sandboxed", "isolated"]);
  assert.equal(exposed.facts.sandboxed, true);
  assert.equal(exposed.facts.isolated, true);
});
test("a sandbox-disable flag is the user's choice: normal startup, no sandbox enabled, no question", t => {
  for (const flag of sandbox.UNSAFE_SWITCHES) {
    const f = mainContext(t, [flag]); assert.deepEqual(f.calls, ["lock"]); assert.ok(f.handlers.has("shell:action"));
  }
});
test("blocked mode asks before any window or server; Quit and Check again leave nothing running", async t => {
  const blocked = ["no-sandbox", sandbox.BLOCKED_SWITCH];
  const quit = mainContext(t, blocked, false, null, { ready: true, choice: "quit" });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(quit.calls, ["lock", "ask:quit", "exit:78"]);
  const retry = mainContext(t, blocked, false, null, { ready: true, choice: "retry" });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(retry.calls, ["lock", "ask:retry", 'restart:/fixture/Audiobook.AppImage:["a book.epub"]', "exit:0"], "relaunched through the AppImage, without our flags");
});

function fakeDialog(answers) {
  const asked = [];
  return { asked, showMessageBox: async options => { asked.push(options); return answers.shift(); } };
}
test("the question recommends fixing first, and 'Never ask me again' is remembered only with Continue", async t => {
  const dir = temp(t), guide = [];
  const continueOnce = fakeDialog([{ response: 0, checkboxChecked: true }, { response: 2, checkboxChecked: false }]);
  assert.equal(await sandbox.confirmBlocked({ dialog: continueOnce, userData: dir, openGuide: () => guide.push(1), detail: "exit 1: denied" }), "continue");
  assert.equal(guide.length, 1, "the guide opened, then the question came back");
  const options = continueOnce.asked[0];
  assert.equal(options.buttons[options.defaultId], "Show me how to fix it", "the safe answer is the default");
  assert.equal(options.buttons[options.cancelId], "Quit");
  assert.match(options.checkboxLabel, /Never ask me again/); assert.equal(options.checkboxChecked, false);
  assert.match(options.detail, /never changes your system's security settings/); assert.match(options.detail, /exit 1: denied/);
  assert.equal(sandbox.remembered(dir), false, "unticked: asked again next launch");

  const remembering = fakeDialog([{ response: 2, checkboxChecked: true }]);
  assert.equal(await sandbox.confirmBlocked({ dialog: remembering, userData: dir, openGuide() {} }), "continue");
  assert.equal(sandbox.remembered(dir), true);
  const silent = fakeDialog([]);
  assert.equal(await sandbox.confirmBlocked({ dialog: silent, userData: dir, openGuide() {} }), "continue");
  assert.equal(silent.asked.length, 0, "never asked again");
  sandbox.forget(dir);
  assert.equal(sandbox.remembered(dir), false, "About's 'Ask me about the sandbox again' undoes it");

  const ticksThenQuits = fakeDialog([{ response: 3, checkboxChecked: true }]);
  assert.equal(await sandbox.confirmBlocked({ dialog: ticksThenQuits, userData: dir, openGuide() {} }), "quit");
  assert.equal(sandbox.remembered(dir), false, "the box only applies to continuing");
  assert.equal(await sandbox.confirmBlocked({ dialog: fakeDialog([{ response: 1 }]), userData: dir, openGuide() {} }), "retry");
});
test("without a relaunchable AppImage there is no Check again", async t => {
  const dialog = fakeDialog([{ response: 2, checkboxChecked: false }]);
  assert.equal(await sandbox.confirmBlocked({ dialog, userData: temp(t), openGuide() {}, canRetry: false }), "quit");
  assert.deepEqual(dialog.asked[0].buttons, ["Show me how to fix it", "Continue without the sandbox", "Quit"]);
});
test("normal startup preserves renderer settings, navigation and sender-checked IPC", async t => {
  const f = mainContext(t), prefs = vm.runInContext("windowOptions().webPreferences", f.context);
  assert.equal(prefs.sandbox, true); assert.equal(prefs.contextIsolation, true); assert.equal(prefs.nodeIntegration, false); assert.equal(prefs.webSecurity, true); assert.equal(f.calls[0], "enableSandbox");
  for (const name of ["shell:action", "setup:install", "worker:hello", "desktop:pickFolder"]) { assert.ok(f.handlers.has(name)); const response = await f.handlers.get(name)({ senderFrame: { url: "https://untrusted.test/" } }, "start");
    assert.ok(response === undefined || response === null, `untrusted ${name} returned a result`); }
  const events = new Map(), contents = { on: (name, fn) => events.set(name, fn), setWindowOpenHandler: fn => events.set("open", fn), getType: () => "fixture" }; f.context.contentsFixture = contents; vm.runInContext("secure(contentsFixture)", f.context);
  let prevented = 0; const event = { preventDefault: () => prevented++ };
  events.get("will-navigate")(event, "file:///etc/passwd"); events.get("will-redirect")(event, "https://untrusted.test/"); events.get("will-attach-webview")(event); assert.equal(prevented, 3);
  events.get("will-navigate")(event, "http://127.0.0.1:8000/v2"); assert.equal(prevented, 3);
  assert.equal(events.get("open")({ url: "file:///etc/passwd" }).action, "deny"); const child = events.get("open")({ url: "http://127.0.0.1:8000/v2" }); assert.equal(child.action, "allow"); assert.equal(child.overrideBrowserWindowOptions.webPreferences.sandbox, true);
});
test("probe rejects missing sandbox/isolation or exposed Node and destroys its window", async () => {
  const good = { sandboxed: true, isolated: true, node: "undefined", process: "undefined" };
  for (const patch of [{}, { sandboxed: false }, { isolated: false }, { node: "function" }, { process: "object" }]) {
    let destroyed = false; const result = { ...good, ...patch };
    class FakeWindow { constructor(options) { assert.equal(options.show, false); assert.equal(options.webPreferences.sandbox, true); this.webContents = { setWindowOpenHandler() {}, on() {}, executeJavaScript: async () => result }; } async loadURL(url) { assert.ok(url.startsWith("data:")); } destroy() { destroyed = true; } }
    if (Object.keys(patch).length) await assert.rejects(sandbox.runProbe(FakeWindow), /sandbox\/isolation/); else await sandbox.runProbe(FakeWindow); assert.equal(destroyed, true);
  }
});
test("artifact gate rejects substituted launcher and unsafe desktop flags", async t => {
  const dir = temp(t), root = path.join(dir, "source"); fs.mkdirSync(root); await afterPack({ electronPlatformName: "linux", appOutDir: root }); fs.writeFileSync(path.join(root, "audiobook-studio.desktop"), "[Desktop Entry]\nExec=AppRun %U\n");
  const image = path.join(dir, "fixture.AppImage"); fs.writeFileSync(image, '#!/bin/bash\n[ "$1" = --appimage-extract ] || exit 1\n/bin/cp -a "$ARTIFACT_SOURCE" squashfs-root\n', { mode: 0o755 });
  const saved = process.env.ARTIFACT_SOURCE; process.env.ARTIFACT_SOURCE = root; t.after(() => { if (saved === undefined) delete process.env.ARTIFACT_SOURCE; else process.env.ARTIFACT_SOURCE = saved; });
  await verifyAppImage(image); fs.writeFileSync(path.join(root, "AppRun"), "unsafe fixture launcher"); await assert.rejects(verifyAppImage(image), /project-owned/);
  await afterPack({ electronPlatformName: "linux", appOutDir: root }); fs.writeFileSync(path.join(root, "audiobook-studio.desktop"), "Exec=AppRun --no-sandbox %U\n"); await assert.rejects(verifyAppImage(image), /Unsafe/);
});

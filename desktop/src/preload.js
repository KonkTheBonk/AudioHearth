"use strict";
// One preload for both kinds of page; each gets only its own bridge. The
// main process checks the sender of every call as well -- this is the
// convenience half, that is the enforcement half.
const { contextBridge, ipcRenderer } = require("electron");

if (location.protocol === "file:" && location.pathname.endsWith("/pages/setup.html")) {
  // pages/setup.html: the setup wizard. Every call runs a step in the main
  // process (src/install/wizard.js) and returns the wizard's new state.
  const call = (name, ...args) => ipcRenderer.invoke(`setup:${name}`, ...args);
  contextBridge.exposeInMainWorld("studioSetup", {
    state: () => call("state"), role: name => call("role", String(name)), acceptEngine: () => call("acceptEngine"), scan: () => call("scan"), preview: sel => call("preview", sel), choose: sel => call("choose", sel),
    engine: name => call("engine", String(name)), pickFolder: (which, start) => call("pickFolder", String(which), String(start || "")),
    folders: dirs => call("folders", dirs), install: () => call("install"), models: opts => call("models", { forceVerify: opts?.forceVerify === true }),
    cancel: () => call("cancel"), check: () => call("check"), finish: () => call("finish"), leave: () => call("leave"), openModels: () => call("openModels"), back: step => call("back", String(step)),
    copy: text => call("copy", String(text)),
    onProgress: callback => ipcRenderer.on("setup:progress", (_event, p) => callback(p)),
  });
} else if (location.protocol === "file:" && location.pathname.endsWith("/pages/worker.html")) {
  // pages/worker.html: a worker's own screen (what it is doing for the other computer).
  contextBridge.exposeInMainWorld("studioWorker", {
    hello: () => ipcRenderer.invoke("worker:hello"),
    copy: text => ipcRenderer.invoke("worker:copy", String(text)),
    stop: () => ipcRenderer.invoke("worker:stop"),
    checkUpdates: () => ipcRenderer.invoke("worker:checkUpdates"),
    onStatus: callback => ipcRenderer.on("worker:status", (_event, s) => callback(s)),
  });
} else if (location.protocol === "file:") {
  // pages/shell.html: starting, errors, a stopped server.
  contextBridge.exposeInMainWorld("studioShell", {
    hello: () => ipcRenderer.invoke("shell:hello"),
    act: action => ipcRenderer.invoke("shell:action", String(action)),
    onStatus: callback => ipcRenderer.on("shell:status", (_event, status) => callback(status)),
  });
} else if (location.origin === "http://127.0.0.1:8000") {
  // The Studio web interface.
  contextBridge.exposeInMainWorld("desktop", {
    pickFolder: opts => ipcRenderer.invoke("desktop:pickFolder", {
      title: opts && opts.title, start: opts && opts.start, chooseLabel: opts && opts.chooseLabel,
    }),
    // {state: "completed" | "interrupted", file, path}: the window has no
    // download bar, so the page says how a download ended.
    onDownload: callback => ipcRenderer.on("desktop:download", (_event, d) => callback(d)),
    // "Check for updates" in the sidebar's Setup section: the app's own dialogs take it from there.
    checkUpdates: () => ipcRenderer.invoke("desktop:checkUpdates"),
  });
}

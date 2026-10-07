"use strict";
// One preload for both kinds of page; each gets only its own bridge. The
// main process checks the sender of every call as well -- this is the
// convenience half, that is the enforcement half.
const { contextBridge, ipcRenderer } = require("electron");

if (location.protocol === "file:") {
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
  });
}

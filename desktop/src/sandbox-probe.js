"use strict";
// Dedicated to the local, hidden startup probe. No application IPC bridge.
const { contextBridge } = require("electron");
contextBridge.exposeInMainWorld("sandboxProbe", {
  sandboxed: process.sandboxed === true,
  isolated: process.contextIsolated === true,
});

"use strict";
// The shell page: what the window shows while there is no Studio page to show.
const $ = id => document.getElementById(id);

function render(s) {
  if (!s) return;
  $("title").textContent = s.title || "";
  // An error's detail can end in a log tail: the first blank line splits them.
  const [lead, ...rest] = String(s.detail || "").split("\n\n");
  $("detail").textContent = lead;
  $("log").textContent = rest.join("\n\n");
  $("log").hidden = !rest.length;
  const busy = s.state === "starting" || s.state === "stopping" || s.state === "stalled";
  $("spinner").hidden = !busy;
  document.body.dataset.state = s.state;
  $("act-retry").hidden = !s.canRetry;
  $("act-continue").hidden = !s.canContinue;
  $("act-start").hidden = !s.canStart;
  $("act-wait").hidden = !s.canWait;
  $("act-restart").hidden = !s.canRestart;
  $("act-locate").hidden = !s.canLocate;
  $("act-openLog").hidden = !s.canOpenLog;
  $("act-update").hidden = !s.canUpdate;
  $("act-quit").hidden = !s.canQuit;
}

for (const action of ["retry", "continue", "start", "wait", "restart", "locate", "openLog", "update", "quit"]) {
  $(`act-${action}`).addEventListener("click", () => window.studioShell.act(action));
}
window.studioShell.onStatus(render);
window.studioShell.hello().then(render);

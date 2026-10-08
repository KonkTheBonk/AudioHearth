"use strict";
// A worker's own screen: what this computer is doing for the other one, and
// the address and token the other one needs. Refreshed by the main process
// every 2 s (worker:status).
const $ = id => document.getElementById(id);
const api = window.studioWorker;
let token = "";
let shown = false;

function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) { if (k === "class") e.className = v; else e.setAttribute(k, v); }
  for (const c of children) e.append(c);
  return e;
}

async function copyFrom(button, text) {
  const label = button.textContent;
  await api.copy(text);
  button.textContent = "Copied ✓";
  setTimeout(() => { button.textContent = label; }, 1500);
}

function renderStatus(s) {
  if (!s) {
    $("dot").className = "dot down";
    $("state-text").textContent = "The worker agent is not answering";
    return;
  }
  const busy = s.in_flight || 0;
  $("dot").className = `dot ${busy ? "busy" : "idle"}`;
  $("state-text").textContent = busy ? `Working: ${busy} request${busy === 1 ? "" : "s"} for the other computer` : "Idle";
  $("servers").replaceChildren(el("tr", {}, el("th", {}, "Server"), el("th", {}, "Card"), el("th", { class: "num" }, "Running"), el("th", { class: "num" }, "Done")),
    ...s.services.map(x => el("tr", {}, el("td", {}, x.service), el("td", {}, x.label), el("td", { class: "num" }, String(x.in_flight)),
      el("td", { class: "num" }, String(x.served)))));
  $("gpus").replaceChildren(...(s.gpus || []).map(g => {
    const pct = g.total ? Math.round(100 * g.used / g.total) : 0;
    const bar = el("i");
    bar.style.width = `${pct}%`;              // via CSSOM: the page's CSP refuses style attributes
    const meter = el("div", { class: "meter" }, bar);
    return el("div", { class: "gpu-row" }, el("div", {}, `${g.name} -- ${(g.used / 2 ** 30).toFixed(1)} of ${(g.total / 2 ** 30).toFixed(0)} GB in use`), meter);
  }));
}

api.hello().then(h => {
  if (!h) return;
  token = h.token || "";
  $("addresses").replaceChildren(...(h.addresses.length ? h.addresses : ["(no network address found)"]).map(a => {
    const text = h.addresses.length ? `${a}:${h.port}` : a;
    const pre = el("pre", {}, text);
    const copy = el("button", {}, "Copy");
    copy.addEventListener("click", () => copyFrom(copy, text));
    return el("div", { class: "cmd" }, pre, copy);
  }));
  renderStatus(h.status);
});
$("token-show").addEventListener("click", () => {
  shown = !shown;
  $("token").textContent = shown ? token : "••••••••••••••••";
  $("token-show").textContent = shown ? "Hide" : "Show";
});
$("token-copy").addEventListener("click", () => copyFrom($("token-copy"), token));
$("stop").addEventListener("click", () => api.stop());
$("updates").addEventListener("click", () => api.checkUpdates());
api.onStatus(renderStatus);

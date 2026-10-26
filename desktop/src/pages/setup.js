"use strict";
// The setup wizard page. Draws the state the main process keeps
// (src/install/wizard.js) and sends it the user's choices; it runs nothing
// itself.
const $ = id => document.getElementById(id);
const api = window.studioSetup;
const KIND_LABELS = { llm: "LLM (text)", breeze: "Breeze TTS 2", tts: "Qwen3-TTS", seed_vc: "seed-vc (Qwen's emotions)" };
const STEP_LABELS = { role: "Role", hardware: "Cards", engine: "Engine", folders: "Folders", install: "Install", models: "Models", check: "Check", done: "Done" };
let view = null;
let busy = false;

const gb = bytes => (bytes < 1e9 ? `${Math.max(0, Math.round(bytes / 1e6))} MB` : `${(bytes / 1e9).toFixed(1)} GB`);
function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v; else if (k in e) e[k] = v; else e.setAttribute(k, v);
  }
  for (const c of children) e.append(c);
  return e;
}
// Copy through the app, and say so on the button for a moment.
async function copyFrom(button, text) {
  const label = button.textContent;
  await api.copy(text);
  button.textContent = "Copied ✓";
  setTimeout(() => { button.textContent = label; }, 1500);
}
function showError(id, message) { $(id).textContent = message || ""; $(id).hidden = !message; }

function render(v) {
  view = v;
  $("version").textContent = `Version ${v.appVersion}`;
  const at = v.steps.indexOf(v.step);
  $("steps").replaceChildren(...v.steps.map((s, i) => el("li", { class: i < at ? "done" : i === at ? "current" : "" }, STEP_LABELS[s])));
  for (const section of document.querySelectorAll("section")) section.classList.toggle("current", section.dataset.step === v.step);
  renderCards(v);
  renderProblems(v);
  $("install-dir").value ||= v.installDir || v.defaults.installDir;
  $("books-dir").value ||= v.booksDir || v.defaults.booksDir;
  $("space").textContent = `Selected assets before reuse/headroom: about ${gb(v.sizes.images)} of unpacked server images and ${gb(v.sizes.models)} of models. Check space for the actual storage disks, caches and output reserves.`;
  renderStorage(v.storage);
  showError("folders-error", v.foldersError);
  const login = v.needsLogin;
  $("login").hidden = !login;
  if (login) {
    const name = login.engine === "docker" ? "Docker" : "Podman";
    $("login-title").textContent = login.loggedIn ? "The registry refused the login." : "The image registry needs a login.";
    $("login-status").textContent = login.loggedIn
      ? `${name} is logged in${login.user ? ` as ${login.user}` : ""}, but the registry still refused the download: that login may be for another account, or its token may not have access to these images. Log in again with the token you were given.`
      : `${name} has no login for the registry yet.`;
    $("login-cmd").textContent = login.command;
    $("login-note").textContent = login.engine === "podman"
      ? "Podman forgets this login when the computer restarts; if setup asks again after a restart, run it again." : "";
    $("login-error").textContent = login.error || "";
  }
  $("install-go").textContent = v.needsLogin ? "I have logged in -- try again" : v.installError ? "Try again" : "Install";
  showError("install-error", v.installError);
  $("licences").replaceChildren(el("tr", {}, el("th", {}, "Model"), el("th", {}, "Licence"), el("th", { class: "size" }, "Size")),
    ...v.licences.map(l => el("tr", {}, el("td", {}, l.repos.join(", ")), el("td", {}, [l.license || "see each repository", l.note].filter(Boolean).join(" -- ")), el("td", { class: "size" }, gb(l.size)))));
  showError("models-error", v.modelsError);
  $("results").replaceChildren(...(v.checkResults || []).map(r =>
    el("tr", {}, el("td", {}, r.service), el("td", { class: r.ok ? "ok" : "failed" }, r.ok ? "ok" : "failed"), el("td", {}, `${r.detail} (${r.seconds.toFixed(0)} s)`))));
  $("done-books").textContent = v.booksDir || "";
  const worker = v.role === "worker";
  $("done-studio").hidden = worker;
  $("done-worker").hidden = !worker;
  if (v.engine) for (const r of document.querySelectorAll('input[name="engine"]')) r.checked = r.value === v.engine;
}

function renderStorage(report) {
  for (const id of ["storage-folders", "storage-install", "storage-models"]) {
    const box = $(id);
    if (!report) { box.replaceChildren(); continue; }
    const title = report.status === "insufficient" ? "Insufficient space on a measured disk"
      : report.status === "unknown" ? "Some storage capacity is unknown" : "Measured disks meet the current estimate";
    box.replaceChildren(el("b", {}, title), el("p", { class: "note" }, report.assumptions),
      ...report.disks.map(d => el("div", { class: d.sufficient ? "box" : "problem" },
        el("b", {}, `${gb(d.free)} free · ${gb(d.required)} estimated additional space`),
        ...d.lanes.map(l => el("p", {}, `${l.label}: ${l.path} · ${gb(l.required)}. ${l.detail}`)),
        ...(d.sufficient ? [] : [el("p", {}, [...new Set(d.lanes.map(l => l.action))].join(" "))]))),
      ...report.unknown.map(l => el("div", { class: "warning" },
        el("b", {}, `${l.label}: capacity unknown${l.path ? ` (${l.path})` : ""}`),
        el("p", {}, `${l.capacity.reason || "Size estimate unavailable."} ${l.detail} ${l.action}`))),
      ...(report.unknown.length ? [el("p", { class: "note" }, "Setup can continue, but sufficient space on unknown storage has not been confirmed. Check that storage before downloading.")] : []));
  }
}

function renderCards(v) {
  const cards = v.cards || [];
  if (!cards.length) {
    $("cards").replaceChildren(el("p", { class: "error" }, "No NVIDIA or AMD graphics card was found. The model servers need one."));
    return;
  }
  $("cards").replaceChildren(...cards.map(card => el("div", { class: "gpu" },
    el("div", { class: "name" }, `${card.label}`),
    el("div", { class: "muted" }, `${card.vendor === "nvidia" ? "NVIDIA" : "AMD"} · ${(card.vram_mib / 1024).toFixed(0)} GB${card.gfx ? ` · ${card.gfx}` : ""}${card.compute_cap ? ` · compute ${card.compute_cap}` : ""}`),
    el("div", { class: "kinds" }, ...Object.entries(card.capabilities).map(([kind, cap]) => {
      const box = el("input", { type: "checkbox", disabled: !cap.ok, checked: cap.ok && (v.selection[card.id] || []).includes(kind) });
      box.dataset.card = card.id;
      box.dataset.kind = kind;
      return el("label", { class: cap.ok ? "" : "off", title: cap.reason || "" }, box,
        el("span", {}, KIND_LABELS[kind], ...(cap.ok ? [] : [el("br"), el("span", { class: "why" }, cap.reason)])));
    })))));
  // No card can hold the LLM (#25): say what that means before Continue.
  const noLlm = !cards.some(c => c.capabilities.llm && c.capabilities.llm.ok);
  if (noLlm) {
    $("cards").append(el("p", { class: "note" }, v.role === "worker"
      ? "None of these cards can run the LLM (it needs about 10 GB of video memory). This computer can still lend its cards for voices; the LLM runs on another computer."
      : "None of these cards can run the LLM (it needs about 10 GB of video memory). You can still set up: the text steps (extracting characters, scripts, rewrites) "
        + "will use the LLM of another computer that lends its cards. After setup, add it under Model servers → Workers."));
  }
  $("hw-size").textContent = `With these choices: ${gb(v.sizes.images)} of server images and ${gb(v.sizes.models)} of models to download.`;
}

function renderProblems(v) {
  const c = v.engineCheck;
  $("engine-continue").hidden = !(c && c.ok);
  if (!c) { $("problems").replaceChildren(); return; }
  const items = c.ok ? (c.warnings || []) : c.problems;
  if (c.ok && !items.length) { $("problems").replaceChildren(el("p", {}, `✓ ${c.version} is ready.`)); return; }
  $("problems").replaceChildren(...(c.ok ? [el("p", {}, `✓ ${c.version} is ready. A note:`)] : []), ...items.map(p => {
    const box = el("div", { class: c.ok ? "warning" : "problem" }, el("b", {}, p.title), el("p", {}, p.detail || ""));
    if (p.commands.length) {
      const pre = el("pre", {}, p.commands.join("\n"));
      const copy = el("button", {}, "Copy");
      copy.addEventListener("click", () => copyFrom(copy, pre.textContent));
      box.append(el("p", { class: "muted" }, c.ok ? "If other computers cannot reach this one, run this in a terminal (it asks for your password):"
        : "Run in a terminal (it asks for your password), then check again:"), el("div", { class: "cmd" }, pre, copy));
    } else if (p.help) box.append(el("p", { class: "muted" }, p.help));
    return box;
  }));
  $("engine-check").textContent = "Check again";
}

function selection() {
  const out = {};
  for (const box of document.querySelectorAll("#cards input[type=checkbox]")) {
    out[box.dataset.card] ||= [];
    if (box.checked) out[box.dataset.card].push(box.dataset.kind);
  }
  return out;
}

// Runs one wizard action with the buttons locked; its error goes to `errorId`.
async function act(fn, errorId) {
  if (busy) return;
  busy = true;
  for (const b of document.querySelectorAll("button")) b.disabled = true;
  if (errorId) showError(errorId, null);
  try { render(await fn()); }
  catch (e) { if (errorId) showError(errorId, String(e.message || e).replace(/^Error invoking remote method '[^']+': (Error: )?/, "")); }
  finally {
    busy = false;
    for (const b of document.querySelectorAll("button")) b.disabled = false;
    $("models-cancel").hidden = true;
  }
}

for (const b of document.querySelectorAll("[data-role]")) b.addEventListener("click", () => act(async () => { await api.role(b.dataset.role); return api.scan(); }));
$("engine-continue").addEventListener("click", () => act(api.acceptEngine));
$("hw-rescan").addEventListener("click", () => act(api.scan, "hw-error"));
$("hw-next").addEventListener("click", () => act(() => api.choose(selection()), "hw-error"));
document.addEventListener("change", e => { if (e.target.closest && e.target.closest("#cards")) act(() => api.preview(selection())); });
$("engine-check").addEventListener("click", () => act(() => api.engine(document.querySelector('input[name="engine"]:checked').value)));
for (const b of document.querySelectorAll("[data-pick]")) {
  b.addEventListener("click", async () => {
    const input = $(b.dataset.pick === "install" ? "install-dir" : "books-dir");
    const chosen = await api.pickFolder(b.dataset.pick, input.value);
    if (chosen) input.value = chosen;
  });
}
$("folders-next").addEventListener("click", () => act(() => api.folders({ installDir: $("install-dir").value.trim(), booksDir: $("books-dir").value.trim() }), "folders-error"));
$("folders-check").addEventListener("click", () => act(() => api.folders({ installDir: $("install-dir").value.trim(), booksDir: $("books-dir").value.trim(), advance: false }), "folders-error"));
$("install-go").addEventListener("click", () => {
  $("install-log").textContent = "";
  $("install-log").hidden = false;
  act(api.install, "install-error");
});
function startModels(forceVerify) {
  if (!$("accept").checked) { showError("models-error", "Tick the box to accept the licences first."); return; }
  $("models-progress").hidden = false;
  act(() => api.models({ forceVerify }), "models-error");
  $("models-cancel").hidden = false;
  $("models-cancel").disabled = false;
}
$("models-go").addEventListener("click", () => startModels(false));
$("models-repair").addEventListener("click", () => startModels(true));
$("models-cancel").addEventListener("click", () => api.cancel());
$("check-go").addEventListener("click", () => { $("results").replaceChildren(); act(api.check); });
$("finish").addEventListener("click", () => act(api.finish));
for (const b of document.querySelectorAll("[data-back]")) b.addEventListener("click", () => act(() => api.back(b.dataset.back)));
for (const b of document.querySelectorAll("[data-copy]")) b.addEventListener("click", () => copyFrom(b, $(b.dataset.copy).textContent));

// The current image: Docker reports bytes per layer (a real bar); Podman
// prints none, so its bar follows how much the image store has grown against
// the image's size. Either way the seconds keep counting, so a slow download
// never looks like a stuck one.
function showPull(p) {
  $("pull-progress").hidden = false;
  const elapsed = p.seconds >= 60 ? `${Math.floor(p.seconds / 60)} min ${Math.round(p.seconds % 60)} s` : `${Math.round(p.seconds)} s`;
  let pct = null, text;
  if (p.total > 0) {
    pct = 100 * p.bytes / p.total;
    text = `${gb(p.bytes)} of ${gb(p.total)} so far · ${p.layersDone}/${p.layers} layers`;
  } else if (p.written !== null && p.written !== undefined && p.expected) {
    pct = Math.min(99, 100 * p.written / p.expected);
    text = `about ${gb(p.written)} of ${gb(p.expected)}`;
  } else text = p.line === "already downloaded" ? "already downloaded" : "working";
  $("pull-bar").style.width = pct === null ? "0" : `${pct.toFixed(1)}%`;
  $("pull-text").textContent = `Image ${p.index + 1} of ${p.count}: ${text} · ${elapsed}`;
}

// Progress from the long steps.
const lastLine = {};
api.onProgress(p => {
  if (p.phase === "models") {
    const pct = p.total ? (100 * p.done / p.total) : 0;
    $("models-bar").style.width = `${pct.toFixed(1)}%`;
    $("models-text").textContent = `${gb(p.done)} of ${gb(p.total)} -- ${p.state === "verifying" ? "checking " : ""}${p.file.split("/").pop()}`;
    return;
  }
  if (p.phase === "check") {
    if (p.state === "running") $("results").append(el("tr", { id: `r-${p.service}` }, el("td", {}, p.service), el("td", {}, "running…"), el("td")));
    else {
      const row = $(`r-${p.service}`);
      if (row) row.replaceChildren(el("td", {}, p.service), el("td", { class: p.state === "ok" ? "ok" : "failed" }, p.state), el("td", {}, `${p.detail} (${p.seconds.toFixed(0)} s)`));
    }
    return;
  }
  if (p.phase === "pull" && p.seconds !== undefined) showPull(p);
  const log = $("install-log");
  let line = p.message || "";
  if (p.phase === "pull" && p.line) {
    const key = `${p.index}:${p.line}`;               // the same line under another image is news
    if (lastLine.pull === key) return;
    lastLine.pull = key;
    line = `  ${p.line}`;
  }
  if (p.phase === "health") line = `  ${p.service} answers`;
  if (p.phase === "gpu") line = `  ${p.service}: ${p.ok ? "sees" : "does NOT see"} ${p.detail}`;
  if (!line) return;
  log.textContent += `${line}\n`;
  log.scrollTop = log.scrollHeight;
});

api.state().then(v => (v.cards || v.step === "role" ? render(v) : act(api.scan, "hw-error")));

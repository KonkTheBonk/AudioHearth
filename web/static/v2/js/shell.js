// The frame around every page: sidebar (project, backend, the six steps,
// setup links) and top bar (GPU meters, service pills, notices, stop).
// Everything shown is read from the server; nothing is assumed.

import { $, I, api, app, applyReadOnly, busy, closeMenus, closeModal, confirmDialog, emit, html, joinHtml, log, on, openModal, toast } from "./core.js";
import { anyRunning, attach } from "./jobs.js";
import { pickFolder } from "./shared.js";
import { openSetup } from "./setup.js";

// Step numbers never shift (decision 2026-10-03): in a Breeze project
// Emotion packs stays in the list, greyed, so the booth is always Step 5.
export const STEPS = [
  { n: 1, id: "import", title: "Import" },
  { n: 2, id: "text", title: "Text processing" },
  { n: 3, id: "voices", title: "Voices" },
  { n: 4, id: "packs", title: "Emotion packs", qwenOnly: true },
  { n: 5, id: "booth", title: "Recording booth" },
  { n: 6, id: "export", title: "Export" },
];

export const summary = { steps: {}, notices: [], data: {} };
let activeStep = null;

const settle = async promise => { try { return await promise; } catch { return null; } };

// -- the per-step summary ------------------------------------------------
export async function loadSummary() {
  const breeze = app.backend === "breeze";
  const [chapters, volumes, book, characters, neutral, packs, narration, exported, unresolved, readiness] =
    await Promise.all([
      settle(api("/api/chapters")), settle(api("/api/volumes")), settle(api("/api/book/status")),
      settle(api("/api/characters")), settle(api("/api/voices/neutral/status")),
      breeze ? null : settle(api("/api/emotion-pack/status")), settle(api("/api/narration/status")),
      settle(api("/api/export/status")), settle(api("/api/speakers/unresolved")),
      breeze ? settle(api("/api/breeze/readiness")) : null,
    ]);
  summary.data = { chapters, volumes, book, characters, neutral, packs, narration, exported, unresolved, readiness };
  const s = summary.steps = {};
  const pct = (a, b) => (b ? Math.round((a / b) * 100) : 0);
  const state = (have, total) => (total && have >= total ? "done" : have > 0 ? "partial" : "");

  const chList = chapters?.chapters || [];
  const vols = volumes?.volumes?.length || 0;
  const skipped = chList.filter(c => c.skip).length;
  s.import = chList.length
    ? { sub: `${vols} book${vols === 1 ? "" : "s"} · ${chList.length} chapters${skipped ? ` · ${skipped} skipped` : ""}`, pct: 100, state: "done" }
    : { sub: "No book yet", pct: 0, state: "" };

  if (book?.has_chapters) {
    const a = book.phase_a || [], scripts = book.phase_4 || [];
    const aDone = a.filter(u => u.status === "done").length, sDone = scripts.filter(u => u.status === "done").length;
    const castDone = a.length && aDone === a.length && book.phase_b?.b1 === "done";
    s.text = {
      sub: `Cast ${book.characters_total || 0} · scripts ${pct(sDone, scripts.length)}%`,
      pct: castDone ? pct(sDone, scripts.length) : pct(aDone, a.length) / 2,
      state: castDone && sDone === scripts.length && scripts.length ? "done" : (aDone || sDone ? "partial" : ""),
    };
  } else {
    s.text = { sub: "Needs chapters first", pct: 0, state: "" };
  }

  // Main cast = everyone not routed to an archetype (as the classic Step 3).
  const cast = characters?.characters || [];
  const main = cast.map((c, i) => i).filter(i => cast[i].voice_mode !== "archetype");
  const statuses = neutral?.statuses || [];
  const voiced = main.filter(i => statuses[i]?.exists).length;
  s.voices = main.length
    ? { sub: `${voiced}/${main.length} voices ${breeze ? "designed" : "ready"}`, pct: pct(voiced, main.length), state: state(voiced, main.length) }
    : { sub: "Needs a cast first", pct: 0, state: "" };

  if (breeze) {
    s.packs = { sub: "Skipped for Breeze", pct: 0, state: "skipped" };
  } else {
    const ps = packs?.statuses || [];
    const full = main.filter(i => ps[i] && ps[i].total && ps[i].count >= ps[i].total).length;
    s.packs = main.length
      ? { sub: `${full}/${main.length} packs`, pct: pct(full, main.length), state: state(full, main.length) }
      : { sub: "Needs voices first", pct: 0, state: "" };
  }

  const units = narration?.chapters || [];
  const rendered = units.filter(u => u.status === "done").length;
  s.booth = units.length
    ? { sub: `${rendered}/${units.length} chapters`, pct: pct(rendered, units.length), state: state(rendered, units.length) }
    : { sub: "Needs scripts first", pct: 0, state: "" };

  const ev = exported?.volumes || [];
  const done = ev.filter(v => v.exported || v.chapters_exported).length;
  s.export = ev.length
    ? { sub: done ? `${done}/${ev.length} book${ev.length === 1 ? "" : "s"} exported` : "Not exported yet", pct: pct(done, ev.length), state: state(done, ev.length) }
    : { sub: "Nothing to export yet", pct: 0, state: "" };

  summary.notices = buildNotices();
  renderSteps();
  renderStepSelect();
  renderNotices();
  renderProjectCard();
  emit("summary", summary);
  return summary;
}

function buildNotices() {
  const out = [], d = summary.data;
  const stats = d.characters?.stats;
  if (stats?.thin) out.push({ icon: "⚠️", text: `${stats.thin} characters with almost no identifying information`, where: "Step 2 · Cast", step: "text" });
  if (stats?.disagreements?.length) out.push({ icon: "⚠️", text: `${stats.disagreements.length} characters whose age or sex disagrees between chapters`, where: "Step 2 · Cast", step: "text" });
  if (d.unresolved?.line_count) out.push({ icon: "🗣", text: `${d.unresolved.line_count} script lines without a speaker`, where: "Step 2 · Speakers", step: "text" });
  const r = d.readiness;
  if (r) {
    const gaps = [];
    if (r.cast?.missing_design) gaps.push(`${r.cast.missing_design} characters without a Breeze design`);
    if (r.scripts?.lines_missing) gaps.push(`${r.scripts.lines_missing} script lines without a direction`);
    const ve = r.vocal_events || {}, veTodo = (ve.removed ? 0 : ve.missing || 0) + (ve.stale || 0) + (ve.reworded || 0) + (ve.below || 0);
    if (veTodo) gaps.push(`${veTodo} chapters need vocal events`);
    if (gaps.length) out.push({ icon: "✨", text: gaps.join(" · "), where: "Step 2 · Extend to Breeze", step: "text" });
  }
  const units = d.narration?.chapters || [];
  const failed = units.filter(u => u.failed_chunks?.length).length;
  const skippedLines = units.filter(u => u.unmatched && Object.keys(u.unmatched).length).length;
  const stale = units.filter(u => u.stale_patch?.length).length;
  if (failed) out.push({ icon: "🎙", text: `${failed} chapters with failed lines`, where: "Step 5 · Recording booth", step: "booth" });
  if (skippedLines) out.push({ icon: "🎙", text: `${skippedLines} chapters skip lines of a speaker with no voice`, where: "Step 5 · Recording booth", step: "booth" });
  if (stale) out.push({ icon: "✎", text: `${stale} chapters whose accepted rewrites no longer apply`, where: "Step 5 · Recording booth", step: "booth" });
  return out;
}

// -- sidebar -------------------------------------------------------------
function renderStepSelect() {
  $("#step-select").innerHTML = joinHtml(STEPS.map(step => {
    const s = summary.steps[step.id] || {};
    return html`<option value="${step.id}" ${activeStep === step.id ? "selected" : ""} ${s.state === "skipped" ? "disabled" : ""}>${
      step.n} · ${step.title}${s.sub ? html` — ${s.sub}` : ""}</option>`;
  }), "");
}
$("#step-select").addEventListener("change", e => { location.hash = `#/${e.target.value}`; });

export function renderSteps() {
  const nav = $("#steps");
  nav.innerHTML = joinHtml(STEPS.map(step => {
    const s = summary.steps[step.id] || { sub: "", pct: 0, state: "" };
    const skipped = s.state === "skipped";
    const cls = ["step", s.state === "done" ? "done" : s.state === "partial" ? "partial" : "", skipped ? "skipped" : "",
                 activeStep === step.id ? "active" : ""].join(" ");
    return html`<button class="${cls}" data-step="${step.id}" ${skipped ? "disabled" : ""}>
      <span class="num">${s.state === "done" && activeStep !== step.id ? I.check : step.n}</span>
      <span><span class="t">${step.title}</span><span class="s" style="display:block">${s.sub}</span>
        ${skipped ? "" : html`<span class="bar" style="display:block"><i style="width:${s.pct}%"></i></span>`}</span>
    </button>`;
  }), "");
}

export function setActiveStep(id) {
  activeStep = id;
  renderSteps();
  renderStepSelect();
  const step = STEPS.find(s => s.id === id);
  const project = app.projects?.projects?.find(p => p.path === app.projects.current);
  $("#crumbs").innerHTML = html`${project?.name || "No project"}  /  <b>Step ${step.n} · ${step.title}</b>`;
}

function renderProjectCard() {
  const info = app.projects;
  const project = info?.projects?.find(p => p.path === info.current);
  $("#project-name").textContent = project ? project.name : "No project loaded";
  const s = summary.steps.import;
  $("#project-sub").textContent = project ? (s?.sub || "") : (info ? `Projects in ${info.root}` : "");
  const cover = $("#project-cover");
  const vol = summary.data.exported?.volumes?.find(v => v.cover);
  cover.style.backgroundImage = vol ? `url("/api/export/cover?volume=${vol.volume}&t=${Date.now()}")` : "";
  cover.style.backgroundSize = "cover";
}

function renderBackend() {
  $("#backend-seg").innerHTML = joinHtml([["qwen", "Qwen3 + seed-vc"], ["breeze", "Breeze 2"]].map(([id, label]) =>
    html`<button data-backend="${id}" class="${app.backend === id ? "on" : ""}">${label}</button>`), "");
  renderSideLinks();
}

$("#backend-seg").addEventListener("click", async e => {
  const btn = e.target.closest("[data-backend]");
  if (!btn || btn.dataset.backend === app.backend) return;
  const to = btn.dataset.backend;
  const ok = await confirmDialog({
    title: `Switch this project to ${to === "breeze" ? "Breeze TTS 2" : "Qwen3-TTS + seed-vc"}?`,
    text: "Nothing is moved or deleted: each backend keeps its own audio inside the project. Steps 3-6 switch to the other "
        + "backend's voices and audio, and only its servers run."
        + (to === "breeze" ? "\n\nAnything Breeze renders is for research and non-commercial use only." : ""),
    confirm: "Switch",
  });
  if (!ok) return;
  const done = busy(`Switching to ${to === "breeze" ? "Breeze TTS 2" : "Qwen3-TTS + seed-vc"}…`,
    "Stopping one backend's servers and starting the other's.");
  try {
    const r = await api("/api/audio-backend", { json: { backend: to } });
    app.backend = r.backend;
    if (r.containers?.error) log(r.containers.error, "warn");
    toast(`Now working in ${to === "breeze" ? "Breeze TTS 2" : "Qwen3-TTS + seed-vc"}`);
    renderBackend();
    emit("backend", app.backend);
    await loadSummary();
  } catch (err) {
    toast(err.message);
    log(`Backend switch failed: ${err.message}`, "err");
  } finally { done(); }
});

// Setup links show what is configured; each opens its panel (setup.js).
async function renderSideLinks() {
  const breeze = app.backend === "breeze";
  const [llm, tts] = await Promise.all([settle(api("/api/llm/setup")), settle(api(`/api/audio/setup/${breeze ? "breeze" : "tts"}`))]);
  const on = cards => (cards || []).filter(c => c.enabled);
  const llmCards = on(llm?.cards);
  const llmMeta = llm ? `${llmCards.reduce((n, c) => n + (c.workers || 0), 0)} wkr · ${Math.round((llm.ctx_per_worker || 0) / 1000)}k` : "";
  const ttsMeta = tts ? `${on(tts.cards).length} card${on(tts.cards).length === 1 ? "" : "s"}` : "";
  const links = [
    ["llm", I.chip, "LLM", llmMeta], ["tts", I.mic, "TTS", ttsMeta],
    ...(breeze ? [] : [["seedvc", I.wave, "seed-vc", ""]]),
    ["servers", I.servers, "Model servers", ""], ["prompts", I.doc, "LLM prompts", ""], ["paths", I.folder, "Project paths", ""],
    // Only inside the desktop app (0.3+), which runs the check and its dialogs.
    ...(window.desktop?.checkUpdates ? [["updates", I.update, "Check for updates", ""]] : []),
  ];
  $("#side-links").innerHTML = joinHtml(links.map(([id, icon, label, meta]) =>
    html`<button class="side-link" data-ro-ok data-setup="${id}" data-label="${label}">${icon}${label}${meta ? html`<span class="meta">${meta}</span>` : ""}</button>`), "");
  summary.gpuLabels = Object.fromEntries((llm?.cards || []).map(c => [c.vendor, c.label]));
}

$("#side-links").addEventListener("click", e => {
  const link = e.target.closest("[data-setup]");
  if (link?.dataset.setup === "updates") { window.desktop.checkUpdates(); log("Checking for updates… The answer opens in a small window of its own, maybe on another screen."); return; }
  if (link) openSetup(link.dataset.setup, () => { renderSideLinks(); loadSummary(); });
});

// -- project menu --------------------------------------------------------
$("#project-menu").addEventListener("menu-open", () => {
  const info = app.projects;
  const items = joinHtml((info?.projects || []).map(p =>
    html`<button data-load="${p.path}"${p.path === info.current ? html` disabled style="opacity:.6"` : ""}>📘 ${p.name}${p.path === info.current ? html`<span class="spacer"></span><span class="tag">open</span>` : ""}</button>`), "");
  $("#project-menu").innerHTML = html`<div class="mh">Projects</div>${items || html`<div class="empty-note">No projects yet.</div>`}
    <hr><button data-proj="new">＋ New project…</button><button data-proj="open">📂 Open from a folder…</button>
    <hr><button data-proj="archive" ${info?.current ? "" : "disabled"}>🗄 Archive this project…</button><button data-proj="restore">↩ Restore an archived project…</button>
    <hr><button data-proj="delete" class="danger" ${(info?.projects || []).some(p => p.path !== info.current) ? "" : "disabled"}>🗑 Delete a project…</button>`;
});

const SWITCH_TEXT = "Applying its LLM and TTS setup and restarting the model servers on its folders. This takes a few seconds.";

// Every panel's data belongs to the project, so a switch reloads the page;
// a note the server sends back survives the reload in sessionStorage.
async function loadAndReload(path) {
  if (anyRunning()) { toast("Wait for the running job to finish before switching projects."); return; }
  log(`Loading ${path} -- the TTS containers are being rebound…`);
  const name = app.projects?.projects?.find(p => p.path === path)?.name || path.split("/").pop();
  const done = busy(`Opening ${name}…`, SWITCH_TEXT);
  try {
    const r = await api("/api/projects/load", { json: { path } });
    if (r.llm_setup) { try { sessionStorage.setItem("v2.notice", r.llm_setup); } catch { /* */ } }
    location.reload();             // the overlay stays up until the page goes
  } catch (err) {
    done();
    toast(err.message);
    log(`Could not load the project: ${err.message}`, "err");
  }
}

function pathModal({ title, lede, label, value, confirm, browse }) {
  return new Promise(resolve => {
    const el = openModal({ title, lede,
      body: html`<div class="field"><label>${label}</label><div class="row" style="flex-wrap:nowrap"><input class="input mono" id="pm-path" value="${value || ""}">
        ${browse ? html`<button class="btn" data-ro-ok id="pm-browse">Browse…</button>` : ""}</div></div>`,
      footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" id="pm-go">${confirm}</button>` });
    closeModal._pending = () => resolve(null);
    el.querySelector("#pm-go").addEventListener("click", () => { const v = el.querySelector("#pm-path").value.trim(); closeModal._pending = null; closeModal(); resolve(v || null); });
    el.querySelector("#pm-browse")?.addEventListener("click", async () => {
      const current = el.querySelector("#pm-path").value.trim();
      closeModal._pending = null;
      const chosen = await pickFolder({ title, hint: lede });
      resolve(await pathModal({ title, lede, label, confirm, browse, value: chosen ? browse(chosen, current) : current }));
    });
  });
}

// The folder picker shares the one modal, so browsing reopens this one with
// what was already typed.
function newProjectModal(name, root) {
  const el = openModal({ title: "New project", lede: "One project is one folder; the book's own name is used inside it.",
    body: html`<div class="field"><label>Project name</label><input class="input" id="np-name" value="${name}" placeholder="e.g. The Long Watch"></div>
      <div class="field" style="margin-top:10px"><label>Where it lives</label><div class="row" style="flex-wrap:nowrap"><input class="input mono" id="np-root" value="${root}"><button class="btn" data-ro-ok id="np-browse">Browse…</button></div></div>
      <div class="note warn" id="np-error"></div>`,
    footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" id="np-go">Create</button>` });
  el.querySelector("#np-name").focus();
  el.querySelector("#np-browse").addEventListener("click", async () => {
    const typed = el.querySelector("#np-name").value, at = el.querySelector("#np-root").value;
    const chosen = await pickFolder({ title: "Where should the project live?", start: at || null });
    newProjectModal(typed, chosen || at);
  });
  el.querySelector("#np-go").addEventListener("click", async () => {
    const n = el.querySelector("#np-name").value.trim(), r = el.querySelector("#np-root").value.trim();
    if (!n || !r) { el.querySelector("#np-error").textContent = "A name and a place are both needed."; return; }
    const done = busy(`Creating ${n}…`, SWITCH_TEXT);
    try {
      const created = await api("/api/projects", { json: { name: n, root: r } });
      if (created.note) { try { sessionStorage.setItem("v2.notice", created.note); } catch { /* */ } }
      location.reload();
    } catch (err) { done(); el.querySelector("#np-error").textContent = err.message; }
  });
}

// Stays open until the server accepts the restore: a name that is already
// taken is answered here, beside the box that fixes it.
function restoreModal(root) {
  const el = openModal({ title: "Restore an archived project", lede: "Unpacks a project archive into the projects folder. It isn't opened afterwards: pick it in the project menu when you want it.",
    body: html`<div class="field"><label>Archive (.tar)</label><input class="input mono" id="rs-path" value="${root}/"></div>
      <div class="field" style="margin-top:10px"><label>Project name</label><input class="input" id="rs-name" placeholder="Leave empty to keep the archive's own name"></div>
      <div class="note warn" id="rs-error" role="alert"></div>`,
    footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" id="rs-go">Restore</button>` });
  const go = el.querySelector("#rs-go"), error = el.querySelector("#rs-error"), name = el.querySelector("#rs-name");
  el.querySelector("#rs-path").focus();
  go.addEventListener("click", async () => {
    const archive = el.querySelector("#rs-path").value.trim();
    error.textContent = "";
    go.disabled = true;
    let started;
    try {
      started = await api("/api/projects/restore", { json: { archive, name: name.value.trim() || null } });
    } catch (err) {
      error.textContent = err.message;
      go.disabled = false;
      if (err.status === 409) name.focus();
      return;
    }
    if (go.isConnected) closeModal();
    try {
      const { result } = await attach(started.job_id, "restore");
      app.projects = await api("/api/projects");
      const missing = result?.missing?.length || 0;
      if (missing) log(`${missing} clip(s) listed in the archive were not in it; they will need rendering again.`, "err");
      toast(missing ? `Restored, but ${missing} clip(s) were missing from the archive` : "Restored -- open it from the project menu");
    } catch (err) { toast(err.message); }
  });
}

// Deleting is for good -- it is how a finished book gives its disk space
// back -- so the name has to be typed, and the size is shown first. The
// loaded project is not offered: its folders are mounted into the containers.
function deleteProjectModal(chosen) {
  const info = app.projects || {};
  const others = (info.projects || []).filter(p => p.path !== info.current);
  if (!others.length) return;
  const pick = others.find(p => p.path === chosen) || others[0];
  const el = openModal({ title: "Delete a project", lede: "Removes the project's folder from the disk: book text, notes, characters, scripts, voices, audio and exports. There is no undo.",
    body: html`<div class="field"><label>Project</label><select class="input" id="dp-path">${others.map(p =>
        html`<option value="${p.path}"${p === pick ? html` selected` : ""}>${p.name}</option>`)}</select></div>
      <p class="note mono" id="dp-where">${pick.path}</p>
      <p class="note warn" id="dp-size">Measuring…</p>
      <div class="field" style="margin-top:12px"><label>Type the name to confirm: <b id="dp-name" style="text-transform:none">${pick.name}</b></label>
        <input class="input" id="dp-confirm" autocomplete="off" spellcheck="false"></div>
      <div class="note warn" id="dp-error"></div>
      <p class="note">The loaded project is not listed -- open another one first to delete it.</p>`,
    footer: html`<button class="btn" data-close>Cancel</button><button class="btn danger" id="dp-go" disabled>Delete for good</button>` });
  const go = el.querySelector("#dp-go"), typed = el.querySelector("#dp-confirm");
  const arm = () => { go.disabled = typed.value.trim() !== pick.name; };
  typed.addEventListener("input", arm);
  el.querySelector("#dp-path").addEventListener("change", e => deleteProjectModal(e.target.value));
  // The modal element is shared: a measurement that lands after the user
  // picked another project must not label that one.
  const say = text => { if (el.querySelector("#dp-where")?.textContent === pick.path) el.querySelector("#dp-size").textContent = text; };
  api(`/api/projects/delete-info?path=${encodeURIComponent(pick.path)}`)
    .then(r => say(`${(r.bytes / 1e9).toFixed(r.bytes < 1e9 ? 2 : 1)} GB in ${r.files.toLocaleString()} files will be deleted.`))
    .catch(err => say(err.message));
  typed.focus();
  go.addEventListener("click", async () => {
    go.disabled = true;
    const done = busy(`Deleting ${pick.name}…`);
    try {
      const r = await api("/api/projects/delete", { json: { path: pick.path, confirm: typed.value.trim() } });
      closeModal();
      app.projects = await api("/api/projects");
      log(`Deleted ${r.deleted} -- ${(r.bytes / 1e9).toFixed(2)} GB in ${r.files.toLocaleString()} files.`, "ok");
      toast(`Deleted ${r.name}`);
    } catch (err) { el.querySelector("#dp-error").textContent = err.message; arm(); }
    finally { done(); }
  });
}

$("#project-menu").addEventListener("click", async e => {
  const load = e.target.closest("[data-load]");
  const act = e.target.closest("[data-proj]");
  if (!load && !act) return;
  closeMenus();
  if (load) { loadAndReload(load.dataset.load); return; }
  const info = app.projects || {};
  const current = info.projects?.find(p => p.path === info.current);
  if (act.dataset.proj === "open") {
    const chosen = await pickFolder({ title: "Open a project", hint: "Pick the project's folder -- the one holding its .absp file.", chooseLabel: "Open this project" });
    if (chosen) loadAndReload(chosen);
    return;
  }
  if (act.dataset.proj === "new") { newProjectModal("", info.root || ""); return; }
  if (act.dataset.proj === "delete") { deleteProjectModal(); return; }
  if (act.dataset.proj === "archive") {
    // Outside the projects root by default would be better, but the default
    // mirrors the classic UI's; the server refuses a destination inside the project.
    const dest = await pathModal({ title: "Archive this project", lede: "Writes the whole project -- text, notes, voices and audio -- into one .tar file.",
      label: "Write the archive to", value: `${info.root}/${current?.name || "project"}.tar`, confirm: "Archive",
      browse: (dir, prev) => `${dir}/${(prev.split("/").pop()) || `${current?.name || "project"}.tar`}` });
    if (!dest) return;
    try {
      const { job_id } = await api("/api/projects/archive", { json: { dest } });
      const payload = await attach(job_id, "archive");
      const r = payload.result || {};
      if (r.archive) log(`Wrote ${r.archive} -- ${(r.bytes / 1e9).toFixed(2)} GB from ${(r.original_bytes / 1e9).toFixed(2)} GB.`, "ok");
    } catch (err) { toast(err.message); }
    return;
  }
  if (act.dataset.proj === "restore") {
    restoreModal(info.root || "");
  }
});

// An install from before projects existed: one book spread over the vault,
// web/data and the shared TTS folders. Offered once, as a banner.
async function migrationBanner() {
  const banner = $("#migrate-banner");
  if (app.projects?.current) { banner.classList.add("hidden"); return; }
  let plan;
  try { plan = await api("/api/projects/migration-plan"); } catch { banner.classList.add("hidden"); return; }
  banner.classList.remove("hidden");
  $("#migrate-text").innerHTML = html`<b>This book is still spread across ${plan.moves.length} folders.</b> ${(plan.total_bytes / 1e9).toFixed(1)} GB would move into <code>${plan.project_dir}</code>.`;
  $("#migrate-review").onclick = async () => {
    const el = openModal({ title: "Move this book into one project folder", wide: true,
      lede: "Nothing is regenerated and nothing is deleted -- the two shared TTS folders are renamed aside, not emptied, so every other book stays where it is. The TTS containers restart at the end.",
      body: html`<dl class="kv small" style="grid-template-columns:200px 1fr">${plan.moves.map(m => html`<dt>${m.what}</dt><dd class="mono" style="overflow-wrap:anywhere">${m.from}</dd>`)}</dl>
        ${plan.problems.length ? html`<div class="callout warn" style="margin-top:10px"><div class="body"><b>Blocked:</b> ${plan.problems.join("; ")}</div></div>` : ""}`,
      footer: html`<button class="btn" data-close>Not now</button><button class="btn primary" id="mg-go" ${plan.problems.length ? "disabled" : ""}>Move it</button>` });
    el.querySelector("#mg-go").addEventListener("click", async () => {
      closeModal();
      try {
        const { job_id } = await api("/api/projects/migrate", { method: "POST" });
        await attach(job_id, "migrate");
        location.reload();
      } catch (err) { toast(err.message); }
    });
  };
}

// -- top bar -------------------------------------------------------------
function gpuName(g) {
  if (/NVIDIA/i.test(g.name)) return g.name.replace(/^NVIDIA (GeForce )?/i, "").replace(/ SUPER$/i, " S");
  const label = summary.gpuLabels?.[/AMD|Radeon/i.test(g.name) ? "amd" : "nvidia"];
  return (label || g.name).replace(/ AI PRO/i, "");
}

function renderStatus(s) {
  if (s.services) app.services = s.services;
  const gpus = s.gpus?.length ? s.gpus : (s.vram ? [{ name: "GPU", ...s.vram }] : []);
  $("#gpus").innerHTML = joinHtml(gpus.map(g => {
    const p = g.total ? Math.round((g.used / g.total) * 100) : 0;
    return html`<div class="gpu"><div class="l"><span>${gpuName(g)}</span><b>${(g.used / 1024).toFixed(1)} / ${Math.round(g.total / 1024)} GB</b></div>
      <div class="meter"><i style="width:${p}%;${p > 85 ? "background:var(--danger)" : ""}"></i></div></div>`;
  }), "");
  $("#dot-llm").className = "dot " + (s.llm_model ? "busy" : "ok");
  $("#st-llm").textContent = s.llm_model ? "loaded" : "idle";
  $("#st-llm").parentElement.title = s.llm_model ? `Resident: ${s.llm_model}` : "No model loaded";
  $("#dot-tts").className = "dot " + (s.tts_model ? "busy" : "ok");
  $("#st-tts").textContent = s.tts_model ? "loaded" : "idle";
  $("#st-tts").parentElement.title = s.tts_model ? `Resident: ${s.tts_model}` : "No model loaded";

  const stale = s.code_stale;
  const banner = $("#stale-banner");
  if (stale && banner.dataset.dismissed !== stale.message) {
    $("#stale-text").innerHTML = html`<b>Code changed on disk.</b> ${stale.message}`;
    banner.classList.remove("hidden");
  } else if (!stale) {
    banner.classList.add("hidden");
  }
  emit("status", s);
}
$("#stale-dismiss").addEventListener("click", () => {
  const banner = $("#stale-banner");
  banner.dataset.dismissed = $("#stale-text").textContent.replace(/^Code changed on disk\.\s*/, "");
  banner.classList.add("hidden");
});

// One status call at a time: a slow answer used to be overtaken by the next
// 3 s tick, and the calls stacked (7 in flight, 21 s each) until they filled
// the browser's slots for this server and audio could not load (2026-10-14).
let statusOut = false;
async function pollStatus() {
  if (statusOut) return;
  statusOut = true;
  try { renderStatus(await api("/api/status")); } catch { /* server restarting: keep the last reading */ }
  finally { statusOut = false; }
}

function serviceMenu(id, kind) {
  const menu = $(`#${id}`);
  menu.addEventListener("menu-open", () => {
    const llm = kind === "llm";
    const names = (...kinds) => kinds.flatMap(k => (app.services?.[k] || []).map(e => e.service)).join(" + ") || "none";
    menu.innerHTML = html`<div class="mh">${llm ? `LLM · ${names("llm")}` : `TTS · ${app.backend === "breeze" ? names("breeze") : names("tts", "seed_vc")}`}</div>
      <button data-svc="start"><span>▶</span><span>Start<span class="d">Bring ${llm ? "the LLM containers" : "the audio containers"} back up</span></span></button>
      <button data-svc="stop" class="danger"><span>⟲</span><span>Force-stop<span class="d">${llm ? "Cancel every text job and recreate the containers" : "Restart them, aborting any generation in flight"}</span></span></button>`;
  });
  menu.addEventListener("click", async e => {
    const btn = e.target.closest("[data-svc]");
    if (!btn) return;
    closeMenus();
    const llm = kind === "llm";
    if (btn.dataset.svc === "stop") {
      const ok = await confirmDialog({
        title: llm ? "Force-stop the LLM?" : "Restart the TTS containers?",
        text: llm ? "This cancels every running text job (extraction, chunking, enrichment, ...) and recreates the LLM containers on both cards. "
                    + "Finished work is kept; a re-run picks up where it stopped."
                  : "This aborts any generation or conversion in flight, across every running job.",
        confirm: llm ? "Force-stop" : "Restart", danger: true,
      });
      if (!ok) return;
    }
    const path = `/api/${kind}/${btn.dataset.svc === "start" ? "start" : "force-stop"}`;
    log(`${btn.dataset.svc === "start" ? "Starting" : "Force-stopping"} the ${kind.toUpperCase()} containers...`);
    try {
      const r = await api(path, { method: "POST" });
      log(`${kind.toUpperCase()}: done${r?.cancelled?.length ? ` -- cancelled ${r.cancelled.join(", ")}` : ""}.`, "ok");
    } catch (err) {
      log(`${kind.toUpperCase()} ${btn.dataset.svc} failed: ${err.message}`, "err");
    }
  });
}
serviceMenu("llm-menu", "llm");
serviceMenu("tts-menu", "tts");

function renderNotices() {
  const n = summary.notices.length;
  const badge = $("#notice-count");
  badge.textContent = n;
  badge.classList.toggle("hidden", !n);
  $("#notice-menu").innerHTML = html`<div class="mh">Needs a look</div>${n
    ? summary.notices.map(x => html`<button data-ro-ok data-goto="${x.step}"><span>${x.icon}</span><span>${x.text}<span class="d">${x.where}</span></span></button>`)
    : html`<div class="empty-note">Nothing needs a look right now.</div>`}`;
}
$("#notice-menu").addEventListener("click", e => {
  const btn = e.target.closest("[data-goto]");
  if (btn) { closeMenus(); location.hash = `#/${btn.dataset.goto}`; }
});

$("#emergency-btn").addEventListener("click", async () => {
  const ok = await confirmDialog({
    title: "Emergency stop",
    text: "Terminates the app's server process outright. Running jobs stop mid-unit; everything finished so far is kept on disk. "
        + (window.desktop ? "The window then offers to start the server again." : "You will have to start the server again by hand.")
        + "\n\nFor a stuck generation, prefer Force-stop in the LLM or TTS menu -- it keeps the app running.",
    confirm: "Terminate the server", danger: true,
  });
  if (!ok) return;
  try { await fetch("/api/emergency-stop", { method: "POST" }); } catch { /* the connection drops as it dies */ }
  log(window.desktop ? "Emergency stop sent." : "Emergency stop sent. Start the server again by hand.", "warn");
});

// The desktop app has no download bar: say how a download ended.
window.desktop?.onDownload?.(d => {
  if (d.state === "completed") { toast(`Saved ${d.file}`); log(`Saved ${d.path}`, "ok"); }
  else { toast(`Download failed: ${d.file}`); log(`Download of ${d.file} failed (${d.state}).`, "err"); }
});

// -- load ----------------------------------------------------------------
export async function loadProject() {
  const [config, projects, backend, settings] = await Promise.all([api("/api/config"), api("/api/projects"),
    settle(api("/api/audio-backend")), settle(api("/api/projects/settings"))]);
  app.config = config;
  app.projects = projects;
  app.settings = settings;
  app.backend = backend?.backend || projects.audio_backend || "qwen";
  applyReadOnly(config.read_only);
  renderBackend();
  emit("project", app);
  migrationBanner();
  try {
    const notice = sessionStorage.getItem("v2.notice");
    if (notice) { sessionStorage.removeItem("v2.notice"); log(notice, "warn"); toast(notice); }
  } catch { /* private window */ }
  await loadSummary();
}

export function startShell() {
  pollStatus();
  setInterval(pollStatus, 3000);
  on("job-done", () => loadSummary());
  // Steps also change from the classic UI or another tab.
  setInterval(() => { if (!document.hidden) loadSummary(); }, 60000);
}

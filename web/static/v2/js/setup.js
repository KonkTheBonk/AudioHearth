// The Setup panels the sidebar opens: LLM, TTS (Qwen or Breeze), seed-vc,
// model servers, LLM prompts and project paths. Same endpoints as the
// classic modals; each Apply that restarts containers says so first.

import { api, app, closeModal, confirmDialog, html, joinHtml, log, openModal } from "./core.js";

const gb = mib => (mib / 1024).toFixed(1);
const shortHost = url => { try { const u = new URL(url); return u.port ? `${u.hostname}:${u.port}` : u.hostname; } catch { return url; } };
const LEGEND = (mine = "this setup's estimate") => html`<div class="legend" style="margin-bottom:10px">
  <span><i style="background:var(--muted)"></i>already in use (desktop, other apps)</span><span><i style="background:var(--accent)"></i>${mine}</span>
  <span><i style="background:var(--surface-3)"></i>left free</span></div>`;
const bar = (svc, kind) => html`<div style="height:10px;border-radius:6px;background:var(--surface-3);overflow:hidden;display:flex;margin-top:10px">
  <div data-${kind}-others="${svc}" style="background:var(--muted)"></div><div data-${kind}-est="${svc}" style="background:var(--accent)"></div></div>
  <div class="note" data-${kind}-text="${svc}"></div>`;

// Cards grouped by computer: this one first, then each worker (its cards come
// with `worker` = the worker's name). A heading only once there is a worker.
const machineHeading = (cards, i) => {
  const c = cards[i], prev = cards[i - 1];
  if (!cards.some(x => x.worker) || (prev && prev.worker === c.worker)) return "";
  return html`<div class="small muted" style="margin:14px 0 4px;text-transform:uppercase;letter-spacing:.06em">${c.worker ? html`Worker ${c.worker}` : "This computer"}</div>`;
};
// A worker that does not answer at all is Offline, not a problem: the pools
// leave its cards out, and it gets this project's setup when it is back.
const OFFLINE = html`<span class="tag">Offline</span>`;
const workerTrouble = c => c.offline ? html`<div class="note">${OFFLINE} Its computer is off, or AudioHearth is not lending its cards there. Nothing waits for it: it gets this project's setup when it is back.</div>`
  : c.error ? html`<div class="note warn">${c.error} -- its cards keep what they have.</div>` : "";
const offlineResult = c => html`${c.label}: ${OFFLINE} -- gets this setup when it is back.`;

// Every panel locks itself while a request is in flight and reports into #setup-result.
async function busy(el, promise, text) {
  el.dataset.busy = "1";
  const controls = [...el.querySelectorAll("button, input, select")];
  controls.forEach(b => { b.dataset.wasDisabled = b.disabled ? "1" : ""; b.disabled = true; });
  const result = el.querySelector("#setup-result");
  result.innerHTML = html`<div class="callout info"><div class="body">${text}</div></div>`;
  try {
    return await promise();
  } catch (e) {
    result.innerHTML = html`<div class="callout warn"><div class="body">${e.message}</div></div>`;
    return null;
  } finally {
    delete el.dataset.busy;
    controls.forEach(b => { b.disabled = b.dataset.wasDisabled === "1"; });
  }
}

// Once a setup is applied there is nothing left to press but Close: Apply
// stayed where it was, looked unfinished, and was pressed again -- a restart
// and a model load each time (2026-12-28). It is back with the next edit, and
// stays when a card failed, to try again.
function footerState(el) {
  const apply = el.querySelector(".modal-f .btn.primary"), close = el.querySelector(".modal-f [data-close]");
  const show = applied => {
    apply.classList.toggle("hidden", applied);
    close.classList.toggle("primary", applied);
    close.textContent = applied ? "Close" : "Cancel";
    if (applied) close.focus();
    else el.querySelector(".setup-applied")?.remove();
  };
  el.addEventListener("input", () => show(false));
  return { edited: () => show(false), applied: r => show(!r.cards.some(c => c.error && !c.offline)) };
}
const APPLIED = r => r.cards.some(c => c.error && !c.offline) ? "" : html`<div class="setup-applied"><b style="color:var(--ok)">✓ Applied.</b> You can close this.</div>`;

// -- LLM --------------------------------------------------------------------
export async function llmSetup(onChange, result = null) {
  let d;
  try { d = await api("/api/llm/setup"); } catch (e) { openModal({ title: "LLM setup", lede: e.message, footer: html`<button class="btn" data-close>Close</button>` }); return; }
  const lim = d.limits;
  const running = Object.fromEntries(d.cards.map(c => [c.service, { workers: c.running_workers || c.workers, ctx: c.running_ctx || d.ctx_per_worker }]));
  const st = { ctx: d.ctx_per_worker, cards: Object.fromEntries(d.cards.map(c => [c.service, { enabled: c.enabled, workers: c.workers }])) };
  const estimate = (c, workers, ctx) => Math.round(c.vram.fixed + c.vram.per_1k * workers * ctx / 1000 + c.vram.per_worker * workers);
  const chips = [45000, 60000, 90000, 128000].filter(v => v >= lim.min_ctx && v <= lim.max_ctx);
  const el = openModal({
    title: "LLM setup", wide: true,
    lede: html`Which cards run <b>${d.model || "the model"}</b>, and how many workers each -- every text stage runs that many calls at once. One context size for every worker: calls are budgeted against the smallest, so a bigger one on a single card would cost VRAM and never be used. Saved with this project.`,
    body: html`${d.model_error ? html`<div class="callout warn" style="margin-bottom:10px"><div class="body">${d.model_error}</div></div>` : ""}
      ${d.cards.length ? "" : html`<div class="callout info" style="margin-bottom:10px"><div class="body">No card runs the LLM: this computer's cards are too small for it, and no computer lending its cards has one yet. Add one under <b>Model servers → Workers</b>; its cards then appear here.</div></div>`}
      <div class="field"><label>Context per worker (tokens)</label>
        <div class="row"><input class="input mono" id="llm-ctx" type="number" min="${lim.min_ctx}" max="${lim.max_ctx}" step="${lim.ctx_step}" value="${st.ctx}" style="width:130px">
          ${chips.map(v => html`<button class="chip-val" data-ctx="${v}">${v / 1000}k</button>`)}</div>
        <div class="note">${lim.min_ctx.toLocaleString()} to ${lim.max_ctx.toLocaleString()}. Below ${lim.min_ctx / 1000}k the largest calls (a long chapter in extraction, speaker resolution) no longer fit.</div></div>
      <div style="margin-top:14px">${LEGEND("this setup's model (estimate)")}</div>
      ${d.cards.map((c, i) => html`${machineHeading(d.cards, i)}<div class="card-row" style="grid-template-columns:1fr auto">
        <div><b>${c.label}</b><div class="small muted mono">${c.worker ? c.service.split("/").pop() : c.service}${c.reachable || c.offline ? "" : html` · <span style="color:var(--danger)">not answering</span>`}</div>${workerTrouble(c)}</div>
        <button class="switch ${c.enabled ? "on" : ""}" data-llm-on="${c.service}" title="Take this card out to keep it free for something else" aria-label="Use this card"></button>
        <div style="grid-column:1/-1"><div class="field"><label>Workers</label><input class="input mono" type="number" min="1" max="${lim.max_workers}" value="${c.workers}" data-llm-workers="${c.service}" style="width:90px"></div>
          ${bar(c.service, "llm")}
          ${c.measured?.measured_mib ? html`<div class="note">Last applied: measured ${gb(c.measured.measured_mib)} GB${c.measured.estimate_mib ? ` (estimated ${gb(c.measured.estimate_mib)} GB)` : ""}.</div>` : ""}</div>
      </div>`)}
      <div id="llm-total" class="small" style="margin-top:12px"></div><div id="setup-result" style="margin-top:10px"></div>`,
    footer: html`${d.custom ? html`<button class="btn ghost" id="llm-reset">Reset to the starting setup</button>` : ""}<span class="spacer"></span>
      <button class="btn" data-close>Cancel</button><button class="btn primary" id="llm-apply">Apply</button>`,
  });
  const footer = footerState(el);
  const update = () => {
    let workers = 0, over = false;
    for (const c of d.cards) {
      const mine = st.cards[c.service], total = c.total_mib || 1;
      const own = c.llm_resident ? estimate(c, running[c.service].workers, running[c.service].ctx) : 0;
      const others = Math.max(0, (c.used_mib || 0) - own), est = mine.enabled ? estimate(c, mine.workers, st.ctx) : 0;
      const tooBig = others + est > total;
      over = over || (mine.enabled && tooBig);
      if (mine.enabled) workers += mine.workers;
      const op = Math.min(100, (others / total) * 100);
      el.querySelector(`[data-llm-others="${c.service}"]`).style.width = `${op}%`;
      const e = el.querySelector(`[data-llm-est="${c.service}"]`);
      e.style.width = `${Math.min(100 - op, (est / total) * 100)}%`;
      e.style.background = tooBig ? "var(--danger)" : "var(--accent)";
      el.querySelector(`[data-llm-workers="${c.service}"]`).disabled = !mine.enabled;
      el.querySelector(`[data-llm-text="${c.service}"]`).innerHTML = c.total_mib == null ? "Card not found -- no VRAM reading."
        : !mine.enabled ? html`Not used -- left free (${gb(others)} of ${gb(total)} GB in use now).`
        : html`≈ <b>${gb(est)} GB</b> for the model · ${gb(others)} GB already in use · ${tooBig ? html`<b style="color:var(--danger)">${gb(others + est - total)} GB over</b> its ${gb(total)} GB -- the load will most likely fail` : `${gb(total - others - est)} GB left of ${gb(total)} GB`}`;
    }
    el.querySelector("#llm-total").innerHTML = workers ? html`<b>${workers} workers</b> × ${(st.ctx / 1000).toFixed(st.ctx % 1000 ? 1 : 0)}k tokens.${over ? html` <span style="color:var(--danger)">At least one card is estimated over its memory.</span>` : ""}`
      : html`<span style="color:var(--danger)">No card is running the model -- every text stage needs at least one.</span>`;
  };
  el.addEventListener("input", e => {
    if (e.target.id === "llm-ctx") st.ctx = parseInt(e.target.value, 10) || 0;
    const w = e.target.closest("[data-llm-workers]");
    if (w) st.cards[w.dataset.llmWorkers].workers = parseInt(w.value, 10) || 0;
    update();
  });
  const report = r => {
    el.querySelector("#setup-result").innerHTML = html`<div class="callout info"><div class="body">${APPLIED(r)}${joinHtml(r.cards.map(c => !c.enabled ? html`${c.label}: not used.`
      : c.offline ? offlineResult(c)
      : c.error ? html`<span style="color:var(--danger)">${c.label}: ${c.error}</span>`
      : html`${c.label}: ${c.workers} workers, measured <b>${c.measured_mib != null ? gb(c.measured_mib) : "?"} GB</b> (estimated ${gb(c.estimate_mib)} GB)${c.restarted ? "" : " -- unchanged, not restarted"}.`), html`<br>`)}</div></div>`;
    footer.applied(r);
    onChange?.();
  };
  el.addEventListener("click", async e => {
    const chip = e.target.closest("[data-ctx]");
    if (chip) { st.ctx = Number(chip.dataset.ctx); el.querySelector("#llm-ctx").value = st.ctx; update(); footer.edited(); return; }
    const on = e.target.closest("[data-llm-on]");
    if (on) { const m = st.cards[on.dataset.llmOn]; m.enabled = !m.enabled; on.classList.toggle("on", m.enabled); update(); footer.edited(); return; }
    if (e.target.closest("#llm-apply")) {
      if (!(st.ctx >= lim.min_ctx && st.ctx <= lim.max_ctx)) { el.querySelector("#setup-result").innerHTML = html`<div class="callout warn"><div class="body">Context per worker must be between ${lim.min_ctx.toLocaleString()} and ${lim.max_ctx.toLocaleString()}.</div></div>`; return; }
      if (!Object.values(st.cards).some(c => c.enabled)) return;
      const r = await busy(el, () => api("/api/llm/setup", { json: { ctx_per_worker: st.ctx, cards: st.cards } }),
        "Applying -- restarting the LLM containers, then loading the model once per card to measure it (about a minute)…");
      if (r) report(r);
      return;
    }
    if (e.target.closest("#llm-reset")) {
      const r = await busy(el, () => api("/api/llm/setup/reset", { method: "POST" }), "Restoring the starting setup…");
      if (r) await llmSetup(onChange, r);           // drawn again: the fields still held the old numbers
    }
  });
  update();
  if (result) report(result);
}

// -- TTS / Breeze / seed-vc ----------------------------------------------------
export async function audioSetup(kind, onChange, result = null) {
  const title = { tts: "TTS setup", breeze: "Breeze TTS setup", seed_vc: "seed-vc setup" }[kind];
  let d, llm;
  try { [d, llm] = await Promise.all([api(`/api/audio/setup/${kind}`), api("/api/llm/setup").catch(() => null)]); }
  catch (e) { openModal({ title, lede: e.message, footer: html`<button class="btn" data-close>Close</button>` }); return; }
  // A model the LLM has loaded on a card is not competition for it: every TTS
  // stage unloads the LLM before it renders (resource_monitor), so counting
  // it as "already in use" warned of an out-of-memory that never happens.
  const llmOn = Object.fromEntries((llm?.cards || []).filter(c => c.llm_resident).map(c => [c.vendor,
    c.measured?.measured_mib || Math.round(c.vram.fixed + c.vram.per_1k * c.workers * (llm.ctx_per_worker || 0) / 1000 + c.vram.per_worker * c.workers)]));
  const tts = kind === "tts", lim = d.limits;
  const st = Object.fromEntries(d.cards.map(c => [c.service, { enabled: c.enabled, lines: c.lines }]));
  const estimate = (c, lines) => (tts ? Math.round(c.vram.fixed + c.vram.per_char * lines * lim.chars_per_line) : c.vram.fixed);
  const lede = tts ? "Which cards narrate, and how many lines each renders per batch. Bigger batches render faster and need more VRAM (measured on the R9700: 1.0 lines/s at 12, 2.2 at 48). Voice design always runs on the primary."
    : kind === "breeze" ? "Which cards run Breeze TTS 2. Voice design spreads over every card that is on; either card can be the only one. The same seed gives a different voice on each card, so a voice is regenerated on the card that made it while that card is on. While this project is on Breeze, the Qwen3-TTS and seed-vc servers stay stopped."
    : "Which cards convert emotion packs. Each character's pack goes to whichever card is free (~50 s on the 4070, ~90 s on the R9700).";
  const el = openModal({
    title, wide: true, lede: `${lede} Switching a card off stops its container. Saved with this project.`,
    body: html`${LEGEND(tts ? "this setup's peak (estimate)" : "this server (estimate)")}
      ${d.cards.map((c, i) => html`${machineHeading(d.cards, i)}<div class="card-row" style="grid-template-columns:1fr auto">
        <div><b>${c.label}</b>${c.primary ? html` <span class="small muted">· primary -- registers and designs voices</span>` : ""}<div class="small muted mono">${c.worker ? c.service.split("/").pop() : c.service}</div>${workerTrouble(c)}</div>
        <button class="switch ${c.enabled ? "on" : ""}" data-au-on="${c.service}" ${c.primary ? html`disabled title="Registers and designs every voice -- always on"` : html`title="Off stops this card's container"`} aria-label="Use this card"></button>
        <div style="grid-column:1/-1">${tts ? html`<div class="field"><label>Lines per batch</label><input class="input mono" type="number" min="${lim.min_lines}" max="${lim.max_lines}" value="${c.lines}" data-au-lines="${c.service}" style="width:90px"></div>` : ""}
          ${bar(c.service, "au")}
          ${c.greedy ? html`<div class="note">ROCm also takes spare memory for kernel workspaces while this card works, so real use can climb above the estimate.</div>` : ""}
          ${c.measured?.error ? html`<div class="note warn">Last applied: ${c.measured.error}</div>` : c.measured?.peak_mib != null ? html`<div class="note">Last applied: peak ${gb(c.measured.peak_mib)} GB at ${c.measured.lines} lines per batch${c.measured.lines_per_second ? `, ${c.measured.lines_per_second} lines/s` : ""}.</div>` : ""}
          ${c.enabled && !c.running && !c.error && !c.offline ? html`<div class="note warn">Its container is not running -- Apply starts it.</div>` : ""}
          ${c.worker && tts ? html`<div class="note">On a worker: not measured -- the estimate is from this kind of card.</div>` : ""}</div>
      </div>`)}
      ${kind === "breeze" ? html`<div class="card-row" style="grid-template-columns:1fr"><div class="field"><label>Direction cfg</label>
        <input class="input mono" type="number" id="au-cfg" step="0.5" min="${d.direction_cfg_range[0]}" max="${d.direction_cfg_range[1]}" value="${d.direction_cfg}" style="width:90px"></div>
        <div class="note">How hard a directed line follows its direction (default ${d.direction_cfg_default}). Lower is gentler but may ignore the direction and vocal events; higher is more emphatic and can turn harsh. Every line is directed (narration without its own direction gets a default one), so changing it re-renders the whole book on the next run. Never below 2: near 1 the delivery goes flat.</div></div>` : ""}
      <div id="setup-result" style="margin-top:10px"></div>`,
    footer: html`${d.custom ? html`<button class="btn ghost" id="au-reset">Reset to default</button>` : ""}<span class="spacer"></span>
      <button class="btn" data-close>Cancel</button><button class="btn primary" id="au-apply">Apply</button>`,
  });
  const footer = footerState(el);
  const update = () => {
    for (const c of d.cards) {
      const mine = st[c.service], total = c.total_mib || 1;
      const llmMib = llmOn[c.vendor] || 0;
      const others = Math.max(0, (c.used_mib || 0) - (c.resident ? c.vram.fixed : 0) - llmMib), est = mine.enabled ? estimate(c, mine.lines) : 0;
      const tooBig = others + est > total, op = Math.min(100, (others / total) * 100);
      el.querySelector(`[data-au-others="${c.service}"]`).style.width = `${op}%`;
      const e = el.querySelector(`[data-au-est="${c.service}"]`);
      e.style.width = `${Math.min(100 - op, (est / total) * 100)}%`;
      e.style.background = tooBig ? "var(--danger)" : "var(--accent)";
      const li = el.querySelector(`[data-au-lines="${c.service}"]`);
      if (li) li.disabled = !mine.enabled;
      el.querySelector(`[data-au-text="${c.service}"]`).innerHTML = c.total_mib == null ? "Card not found -- no VRAM reading."
        : !mine.enabled ? html`Off -- container stopped, card left free (${gb(others)} of ${gb(total)} GB in use now).`
        : html`≈ <b>${gb(est)} GB</b> at peak · ${gb(others)} GB already in use · ${tooBig ? html`<b style="color:var(--danger)">${gb(others + est - total)} GB over</b> its ${gb(total)} GB -- expect out-of-memory retries` : `${gb(total - others - est)} GB left of ${gb(total)} GB`}${
          llmMib ? html`<br>The LLM is loaded on this card now (${gb(llmMib)} GB) and is not counted: every TTS stage unloads it before rendering.` : ""}`;
    }
  };
  const report = r => {
    el.querySelector("#setup-result").innerHTML = html`<div class="callout info"><div class="body">${APPLIED(r)}${joinHtml(r.cards.map(c => c.offline ? offlineResult(c)
      : c.error ? html`<span style="color:var(--danger)">${c.label}: ${c.error}</span>`
      : tts && c.enabled && c.peak_mib != null ? html`${c.label}: ${c.lines} lines per batch, peak <b>${gb(c.peak_mib)} GB</b> (estimated ${gb(c.estimate_mib)} GB), ${c.lines_per_second} lines/s.`
      : html`${c.label}: ${c.stopped ? "off, container stopped" : c.started ? "on, container started" : c.enabled ? "on" : "off"}${c.note ? html` -- ${c.note}` : ""}.`), html`<br>`)}</div></div>`;
    footer.applied(r);
    onChange?.();
  };
  el.addEventListener("input", e => { const li = e.target.closest("[data-au-lines]"); if (li) { st[li.dataset.auLines].lines = parseInt(li.value, 10) || 0; update(); } });
  el.addEventListener("click", async e => {
    const on = e.target.closest("[data-au-on]");
    if (on) { const m = st[on.dataset.auOn]; m.enabled = !m.enabled; on.classList.toggle("on", m.enabled); update(); footer.edited(); return; }
    const fail = msg => { el.querySelector("#setup-result").innerHTML = html`<div class="callout warn"><div class="body">${msg}</div></div>`; };
    if (e.target.closest("#au-apply")) {
      if (tts && Object.values(st).some(c => c.enabled && !(c.lines >= lim.min_lines && c.lines <= lim.max_lines))) { fail(`Lines per batch must be between ${lim.min_lines} and ${lim.max_lines}.`); return; }
      if (!Object.values(st).some(c => c.enabled)) { fail("At least one card has to stay on."); return; }
      const body = { cards: st };
      if (kind === "breeze") {
        const cfg = parseFloat(el.querySelector("#au-cfg").value), [lo, hi] = d.direction_cfg_range;
        if (!(cfg >= lo && cfg <= hi)) { fail(`The direction cfg must be between ${lo} and ${hi}.`); return; }
        body.direction_cfg = cfg;
      }
      const r = await busy(el, () => api(`/api/audio/setup/${kind}`, { json: body }),
        tts ? "Applying -- starting/stopping containers and rendering one worst-case batch per card to measure it…" : "Applying -- starting/stopping containers…");
      if (r) report(r);
      return;
    }
    if (e.target.closest("#au-reset")) {
      const r = await busy(el, () => api(`/api/audio/setup/${kind}/reset`, { method: "POST" }), "Restoring the default setup…");
      if (r) await audioSetup(kind, onChange, r);   // drawn again: the fields still held the old values
    }
  });
  update();
  if (result) report(result);
}

// -- model servers ----------------------------------------------------------------
const KIND_LABEL = { llm: "LLM", tts: "Qwen TTS", seed_vc: "seed-vc", breeze: "Breeze" };

// One server on a card: answering or not, in this machine's pools or not, busy.
function serviceChip(s) {
  const colour = s.running === false ? "var(--danger)" : s.running ? "var(--ok)" : "var(--muted)";
  const state = s.running === false ? "stopped" : s.running ? (s.in_flight ? `${s.in_flight} running` : "idle") : "unknown";
  const title = `${s.service}: ${state}${s.in_pool ? "" : ", not in this computer's pool"}${s.served ? `, ${s.served} served` : ""}`;
  return html`<span title="${title}" style="display:inline-flex;gap:6px;align-items:center;padding:3px 9px;border:1px solid var(--border);border-radius:99px;font-size:12px;${s.in_pool ? "" : "opacity:.55"}">
    <i style="width:7px;height:7px;border-radius:50%;background:${colour}"></i>${KIND_LABEL[s.kind] || s.kind}<span class="muted">${state}${s.in_pool ? "" : " · off"}</span></span>`;
}

export async function endpointsSetup(onChange) {
  let services;
  try { ({ services } = await api("/api/endpoints")); } catch (e) { openModal({ title: "Model servers", lede: e.message, footer: html`<button class="btn" data-close>Close</button>` }); return; }
  const el = openModal({
    title: "Model servers", wide: true,
    lede: "Every computer whose graphics cards this studio uses, and the servers on each card. Which cards are used, and how, is set in LLM Setup and TTS Setup.",
    body: html`<div id="topo" class="small muted">Asking every computer…</div>
      <div class="card-row" style="grid-template-columns:1fr">
        <div class="row"><b>Add a worker</b><span class="spacer"></span><span class="small muted">another computer lending its graphics cards</span></div>
        <div class="small muted">Run setup on the other computer and choose to lend its cards. Its screen shows the address and token to enter here. Its servers then join this computer's: narration, voice design and the LLM spread over them too.</div>
        ${app.readOnly ? "" : html`<div class="row" style="flex-wrap:nowrap"><input class="input mono" id="wk-address" placeholder="192.168.1.20:8700" style="max-width:220px">
          <input class="input mono" id="wk-token" placeholder="token" type="password">
          <button class="btn sm" id="wk-add">Add worker</button></div>`}
        <div class="small" id="wk-result"></div>
      </div>
      <details style="margin-top:12px"><summary class="small muted" style="cursor:pointer">Addresses (advanced)</summary>
      <div class="small muted" style="margin:8px 0">Where each service runs. Takes effect on the next request -- no restart; a job already running keeps the address it started with.</div>
      ${Object.entries(services).map(([key, s]) => {
        const extras = (s.backends || []).slice(1);
        return html`<div class="card-row" style="grid-template-columns:1fr">
        <div class="row"><b>${s.label}</b><span class="spacer"></span><span class="small muted mono">default ${s.default}</span></div>
        <div class="small muted">${s.help}</div>
        <div class="row" style="flex-wrap:nowrap"><input class="input mono" data-ep="${key}" value="${s.active}" ${s.locked_by_env ? "disabled" : ""}>
          <button class="btn sm" data-ep-test="${key}">Test</button></div>
        <div class="small" data-ep-result="${key}"></div>
        ${s.locked_by_env ? html`<div class="note">Pinned by <code>${s.env_var}</code> in the environment -- edit that, not this.</div>` : ""}
        ${extras.length ? html`<div class="note">+${extras.length} more configured (${extras.map(b => shortHost(b.base_url)).join(", ")})${key === "llm" ? " -- all in use: calls spread over every enabled LLM backend. Test checks only the first."
          : key === "tts" ? " -- narration renders on every enabled server that is up; the first alone registers and designs voices."
          : key === "breeze" ? " -- every enabled Breeze server designs and narrates." : " -- not used: this service uses only its first address."}</div>` : ""}
      </div>`;
      })}</details><div class="note warn" id="ep-error"></div>`,
    footer: html`<button class="btn" data-close>Close</button><button class="btn primary" id="ep-save">Save addresses</button>`,
  });
  // The computers, asked again every few seconds while the panel is open.
  // (Every panel gets its own element: open = this one is still on the page.)
  const open = () => el.isConnected && document.querySelector("#scrim")?.classList.contains("open");
  // Test connection results, by computer ("" = this one): kept across redraws.
  const tests = {};
  const testLine = key => {
    const t = tests[key];
    if (!t) return "";
    if (t.running) return html`<div class="small muted">Testing…</div>`;
    const down = (t.services || []).filter(x => !x.ok && !x.off).map(x => x.service);
    // Counted over the servers this project uses: a Breeze project's worker
    // also runs Qwen and seed-vc, and counting those read "8 of 4 servers up".
    const used = (t.services || []).filter(x => !x.off), up = used.filter(x => x.ok).length;
    const spare = (t.services || []).filter(x => x.off && x.ok).length;
    return html`<div class="small" style="color:${t.ok ? "var(--ok)" : "var(--danger)"}">${t.ok ? "✓" : "✕"} ${t.error ? t.error
      : `${t.ms != null ? `Answered in ${t.ms} ms · ` : ""}${up} of ${used.length} server${used.length === 1 ? "" : "s"} up`
        + `${spare ? ` (${spare} more running, not used by this project)` : ""}${down.length ? ` -- not answering: ${down.join(", ")}` : ""}`}
      <span class="muted">(${t.at})</span></div>`;
  };
  const drawTopology = async () => {
    const box = el.querySelector("#topo");
    if (!box) return;
    try {
      const { machines } = await api("/api/topology");
      if (!box.isConnected) return;
      box.classList.remove("muted");
      box.innerHTML = joinHtml(machines.map(m => html`<div class="card-row" style="grid-template-columns:1fr">
        <div class="row"><span style="color:${m.reachable ? "var(--ok)" : m.offline ? "var(--muted)" : "var(--danger)"}">${m.reachable ? "●" : "○"}</span><b>${m.name}</b>
          ${m.address ? html`<span class="small muted mono">${m.address}</span>` : ""}<span class="spacer"></span>
          <button class="btn sm ghost" data-ro-ok data-test-conn="${m.address || ""}">Test connection</button>
          ${m.address ? html`<span class="small muted">${m.reachable ? (m.in_flight ? `${m.in_flight} request(s) running` : "idle") : m.offline ? OFFLINE : "not answering"}</span>
            ${app.readOnly ? "" : html`<button class="btn sm ghost" data-wk-remove="${m.address}">Remove</button>`}` : ""}</div>
        ${testLine(m.address || "")}
        ${m.error ? html`<div class="note warn">${m.error}</div>` : ""}
        ${m.reachable && !m.cards.length ? html`<div class="small muted">No model servers on this computer.</div>` : ""}
        ${m.cards.map(c => html`<div style="margin-top:8px"><div class="small"><b>${c.label}</b>
            <span class="muted">${c.total_mib ? ` · ${gb(c.used_mib)} of ${gb(c.total_mib)} GB in use` : ""}</span></div>
          <div class="row" style="gap:6px;margin-top:5px;flex-wrap:wrap">${c.services.map(serviceChip)}</div></div>`)}
      </div>`), "");
    } catch (err) { box.textContent = err.message; }
  };
  drawTopology();
  const timer = setInterval(() => { if (!open()) { clearInterval(timer); return; } drawTopology(); }, 4000);
  el.addEventListener("click", async e => {
    const tc = e.target.closest("[data-test-conn]");
    if (tc) {
      const key = tc.dataset.testConn;
      tests[key] = { running: true };
      drawTopology();
      try { tests[key] = await api("/api/topology/test", { json: { address: key || null } }); }
      catch (err) { tests[key] = { ok: false, error: err.message }; }
      tests[key].at = new Date().toLocaleTimeString();
      drawTopology();
      return;
    }
    if (e.target.closest("#wk-add")) {
      const out = el.querySelector("#wk-result");
      out.textContent = "Connecting…";
      try {
        const r = await api("/api/workers", { json: { address: el.querySelector("#wk-address").value.trim(), token: el.querySelector("#wk-token").value.trim() } });
        out.innerHTML = html`<span style="color:var(--ok)">✓ Added ${r.address}: ${r.services.join(", ")}. Its cards are now in LLM Setup and TTS Setup.</span>`;
        el.querySelector("#wk-token").value = "";
        drawTopology();
        onChange?.();          // the sidebar's LLM / TTS counts include the new cards
      } catch (err) { out.innerHTML = html`<span style="color:var(--danger)">✕ ${err.message}</span>`; }
      return;
    }
    const rm = e.target.closest("[data-wk-remove]");
    if (rm) {
      try { await api("/api/workers/remove", { json: { address: rm.dataset.wkRemove } }); drawTopology(); onChange?.(); }
      catch (err) { el.querySelector("#wk-result").textContent = err.message; }
      return;
    }
    const t = e.target.closest("[data-ep-test]");
    if (t) {
      const key = t.dataset.epTest, out = el.querySelector(`[data-ep-result="${key}"]`);
      out.textContent = "Testing…";
      try {
        const r = await api(`/api/endpoints/${key}/test`, { json: { base_url: el.querySelector(`[data-ep="${key}"]`).value } });
        out.innerHTML = html`<span style="color:${r.ok ? "var(--ok)" : "var(--warn)"}">${r.ok ? "✓" : r.reachable ? "⚠" : "✕"} ${r.detail}</span>`;
      } catch (err) { out.innerHTML = html`<span style="color:var(--danger)">✕ ${err.message}</span>`; }
      return;
    }
    if (e.target.closest("#ep-save")) {
      try {
        for (const [key, s] of Object.entries(services)) {
          if (s.locked_by_env) continue;
          const value = el.querySelector(`[data-ep="${key}"]`).value.trim();
          if (value === s.active && (s.backends || []).length) continue;
          // Replace the first backend; keep the extras rather than dropping them.
          await api(`/api/endpoints/${key}`, { method: "PATCH", json: { backends: [{ base_url: value, enabled: true, label: "" }, ...(s.backends || []).slice(1)] } });
        }
      } catch (err) { el.querySelector("#ep-error").textContent = err.message; return; }
      closeModal();
      log("Model server addresses updated.", "ok");
    }
  });
}

// -- LLM prompts (read-only view) --------------------------------------------------
export async function promptsView() {
  let data;
  try { data = await api("/api/prompts"); } catch (e) { openModal({ title: "LLM prompts", lede: e.message, footer: html`<button class="btn" data-close>Close</button>` }); return; }
  const el = openModal({
    title: "LLM prompts", wide: true, lede: data.note,
    body: html`<div class="row" style="align-items:flex-start;flex-wrap:nowrap;gap:12px">
      <div class="list" style="width:230px;flex:none;border:1px solid var(--border);border-radius:10px;overflow:hidden;max-height:56vh;overflow-y:auto">
        ${data.prompts.map((p, i) => html`<div class="li" data-prompt="${i}" style="grid-template-columns:1fr;padding:8px 12px;font-size:13px">${p.stage}${p.live ? "" : html` <span class="muted">(unused)</span>`}</div>`)}</div>
      <div style="flex:1;min-width:0"><div class="small muted" id="prompt-meta" style="margin-bottom:6px"></div>
        <pre id="prompt-body" class="mono" style="margin:0;max-height:52vh;overflow:auto;white-space:pre-wrap;word-break:break-word;background:var(--bg);border:1px solid var(--border);border-radius:10px;padding:12px;font-size:12px"></pre></div></div>`,
    footer: html`<button class="btn" data-close>Close</button>`,
  });
  const show = i => {
    const p = data.prompts[i];
    el.querySelector("#prompt-meta").innerHTML = html`<b>${p.name}</b> -- ${p.chars.toLocaleString()} characters, read by ${p.used_by}${
      p.placeholders.length ? html`<br>fills in: ${joinHtml(p.placeholders.map(x => html`<code>{${x}}</code>`), ", ")}` : ""}${
      p.splits ? html`<br>split into a system and a user prompt on <code>---SEPARATOR---</code>` : ""}${
      p.inert_marker ? html`<br>⚠ contains <code>---SEPARATOR---</code> but this loader doesn't split on it -- the marker reaches the model as a literal line` : ""}`;
    el.querySelector("#prompt-body").textContent = p.text;
    el.querySelectorAll("[data-prompt]").forEach(r => r.classList.toggle("sel", Number(r.dataset.prompt) === i));
  };
  el.addEventListener("click", e => { const r = e.target.closest("[data-prompt]"); if (r) show(Number(r.dataset.prompt)); });
  if (data.prompts.length) show(0);
}

// -- project paths -------------------------------------------------------------------
export async function pathsView(onChange) {
  const [settings, config] = await Promise.all([api("/api/projects/settings").catch(() => null), api("/api/config").catch(() => null)]);
  const projects = app.projects || {};
  const legacyNotes = projects.legacy_notes;
  if (settings?.project) {
    const rows = (settings.paths || []).map(p => [p.what, p.path]).concat([["settings", settings.manifest || `${settings.project}/`]]);
    // Only where this install manages a stack: without one there is no link at all.
    const expected = projects.voices_mount;
    const mountOff = expected && projects.mounts && projects.mounts.voices && projects.mounts.voices !== expected;
    const el = openModal({
      title: "Project paths", wide: true, lede: "This project supplies its own paths. Everything lives inside its folder.",
      body: html`${settings.legacy_layout ? html`<div class="callout warn" style="margin-bottom:12px"><div class="body">This project is still on an older folder layout. Loading it moves everything into <code>Data/</code> -- source, LLM data, each audio backend's voices, clips and narration, exports, logs -- by rename; nothing re-renders.</div><button class="btn sm primary" id="pp-move">Move it now</button></div>` : ""}
        ${legacyNotes ? html`<div class="callout warn" style="margin-bottom:12px"><div class="body">This project keeps its notes at the project root, from before the book named its own folder. Moving them down puts every note where the steps look for it.</div><button class="btn sm primary" id="pp-notes">Move the notes</button></div>` : ""}
        ${mountOff ? html`<div class="callout warn" style="margin-bottom:12px"><div class="body">The TTS voices mount points at <code>${projects.mounts.voices}</code>, not this project. Load the project again to rebind it.</div></div>` : ""}
        <dl class="kv mono small" style="grid-template-columns:260px 1fr">${rows.map(([k, v]) => html`<dt style="font-family:var(--sans)">${k}</dt><dd style="overflow-wrap:anywhere">${v}</dd>`)}</dl>
        <div id="setup-result" style="margin-top:10px"></div>`,
      footer: html`<button class="btn" data-close>Close</button>`,
    });
    el.addEventListener("click", async e => {
      if (e.target.closest("#pp-move")) {
        const r = await busy(el, () => api("/api/projects/load", { json: { path: settings.project } }), "Moving -- the TTS containers are being rebound…");
        if (r) { location.reload(); }
      }
      if (e.target.closest("#pp-notes")) {
        const r = await busy(el, () => api("/api/projects/relocate-notes", { method: "POST" }), "Moving the notes…");
        if (r) { log("Notes moved into the book folder.", "ok"); closeModal(); onChange?.(); }
      }
    });
    return;
  }
  // No project loaded: the pre-project paths an un-migrated install still uses.
  const el = openModal({
    title: "Paths", lede: "Where this install kept its data before projects existed. Still used to find the book when migrating, and by an install that has not migrated yet.",
    body: html`<div class="field"><label>Output directory</label><input class="input mono" id="pp-output" value="${config?.output_dir || ""}"></div>
      <div class="field" style="margin-top:10px"><label>Obsidian vault path</label><input class="input mono" id="pp-vault" value="${config?.vault_path || ""}"></div>
      <div id="setup-result" style="margin-top:10px"></div>`,
    footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" id="pp-save">Save paths</button>`,
  });
  el.addEventListener("click", async e => {
    if (!e.target.closest("#pp-save")) return;
    const r = await busy(el, () => api("/api/config", { method: "PATCH", json: { output_dir: el.querySelector("#pp-output").value.trim(), vault_path: el.querySelector("#pp-vault").value.trim() } }), "Saving…");
    if (r) { closeModal(); log("Paths saved.", "ok"); onChange?.(); }
  });
}

// What a sidebar link opens.
export function openSetup(id, onChange) {
  if (id === "llm") return llmSetup(onChange);
  if (id === "tts") return audioSetup(app.backend === "breeze" ? "breeze" : "tts", onChange);
  if (id === "seedvc") return audioSetup("seed_vc", onChange);
  if (id === "servers") return endpointsSetup(onChange);
  if (id === "prompts") return promptsView();
  if (id === "paths") return pathsView(onChange);
  return confirmDialog({ title: "Unknown panel", text: id });
}

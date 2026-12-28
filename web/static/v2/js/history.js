// Undo and redo (GET/POST /api/undo; lib/undo.py says what a step is): the two
// buttons in the top bar, Ctrl+Z / Ctrl+Shift+Z, the "Undo" offered right after
// a change, and the History list.

import { $, api, app, closeMenus, emit, html, log, on, openModal, closeModal, toast } from "./core.js";
import { loadProject, summary } from "./shell.js";

let state = { available: false, steps: [], position: 0 };
let moving = false;

const undoStep = () => state.steps[state.position - 1];
const redoStep = () => state.steps[state.position];
const when = t => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const rendered = () => (summary.data.narration?.chapters || []).reduce((n, c) => n + (c.done || 0), 0);

function draw() {
  const u = undoStep(), r = redoStep();
  for (const [id, step, word, key] of [["undo-btn", u, "Undo", "Ctrl+Z"], ["redo-btn", r, "Redo", "Ctrl+Shift+Z"]]) {
    const btn = $(`#${id}`);
    btn.disabled = !step || moving;
    btn.title = step ? `${word}: ${step.label} (${key})` : `Nothing to ${word.toLowerCase()}`;
  }
  $("#history-btn").disabled = !state.steps.length;
}

function hideOffer() { $("#undo-offer").classList.remove("show"); }
function offer(step) {
  const el = $("#undo-offer");
  el.innerHTML = html`<span>${step.label}</span><button class="link-btn" data-undo-offer="${step.id}">Undo</button>`;
  el.classList.add("show");
  clearTimeout(offer._timer);
  offer._timer = setTimeout(hideOffer, 7000);
}

async function refresh(offerNew = false) {
  const last = state.steps.at(-1)?.id;
  try { state = await api("/api/undo"); } catch { return; }
  draw();
  const top = undoStep();
  if (offerNew && top && top.id !== last && !redoStep()) offer(top);
}

function askLostVoices(names) {
  return new Promise(resolve => {
    const one = names.length === 1;
    const el = openModal({
      title: one ? `The earlier voice of ${names[0]} is no longer available` : `${names.length} earlier voices are no longer available`,
      body: html`<p class="confirm-text">${one ? "" : html`${names.join(", ")}. `}Only the last 3 voice changes are kept. Undoing this restores the texts and the seed${one ? "" : "s"}, but not the clip${one ? "" : "s"}: ${one ? "the voice" : "each voice"} is marked and must be generated again on the Voices step before narrating. An imported or uploaded voice has to be imported again.</p>`,
      footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" data-anyway>Undo anyway</button>`,
    });
    closeModal._pending = resolve;
    $("[data-anyway]", el).addEventListener("click", () => {
      closeModal._pending = null;
      closeModal();
      resolve(true);
    });
  });
}

// Go to `position`; `shown` = the step the button or row named.
async function move(position, shown) {
  if (moving || !shown || app.readOnly) return;
  moving = true;
  draw();
  hideOffer();
  const back = position < state.position;
  try {
    let r = await api("/api/undo", { json: { position, step: shown.id } });
    if (r.needs_voices) {
      if (!await askLostVoices(r.needs_voices)) return;
      r = await api("/api/undo", { json: { position, step: shown.id, accept_lost_voices: true } });
    }
    const count = Math.abs(position - state.position);
    const said = `${back ? "Undone" : "Redone"}: ${count > 1 ? `${count} steps` : shown.label}`;
    state = r;
    const before = rendered();
    await loadProject();             // settings and the summary, then the page
    emit("undone");
    const due = before - rendered();
    toast(said);
    log(`${said}.${due > 0 ? ` ${due} rendered line${due === 1 ? " is" : "s are"} due again.` : ""}${r.lost_voices.length
      ? ` To generate again: ${r.lost_voices.join(", ")}.` : ""}`, "ok");
  } catch (e) {
    toast(e.message);
    log(`${back ? "Undo" : "Redo"} did nothing: ${e.message}`, "err");
  } finally {
    moving = false;
    await refresh();
  }
}
const undo = () => move(state.position - 1, undoStep());
const redo = () => move(state.position + 1, redoStep());

function showHistory() {
  // Newest first. Row n = the book after step n; 0 = before the first of them.
  const row = (n, step) => {
    const here = n === state.position, undone = n > state.position;
    return html`<div class="hist-row ${here ? "here" : ""} ${undone ? "undone" : ""}">
      <span class="mono small muted">${step ? when(step.time) : ""}</span>
      <div style="flex:1;min-width:0"><div>${step ? step.label : "Before these changes"}</div>${step ? html`<div class="small muted">${step.what}</div>` : ""}</div>
      ${here ? html`<span class="tag ok">the book now</span>` : html`<button class="btn sm" data-goto-step="${n}">${undone ? "Redo to here" : "Go back to here"}</button>`}</div>`;
  };
  const el = openModal({
    title: "History", wide: true,
    lede: "The last 20 changes to this book since the app was opened. Rendered audio is not part of it: lines whose text or voice goes back are rendered again.",
    body: html`<div class="hist">${state.steps.map((s, i) => row(i + 1, s)).reverse()}${row(0)}</div>`,
    footer: html`<button class="btn" data-close>Close</button>`,
  });
  el.addEventListener("click", e => {
    const btn = e.target.closest("[data-goto-step]");
    if (!btn) return;
    const to = Number(btn.dataset.gotoStep);
    closeModal();
    move(to, to < state.position ? state.steps[to] : state.steps[to - 1]);
  });
}

export function startHistory() {
  $("#undo-btn").addEventListener("click", undo);
  $("#redo-btn").addEventListener("click", redo);
  $("#history-btn").addEventListener("click", async () => { closeMenus(); await refresh(); if (state.steps.length) showHistory(); });
  $("#undo-offer").addEventListener("click", e => {
    const btn = e.target.closest("[data-undo-offer]");
    if (btn && undoStep()?.id === btn.dataset.undoOffer) undo();
    else hideOffer();
  });
  document.addEventListener("keydown", e => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    const key = e.key.toLowerCase();
    if (key !== "z" && key !== "y") return;
    // A text field has its own undo, and an open popup is not the book.
    if (e.target.closest?.("input, textarea, select, [contenteditable]") || $("#scrim").classList.contains("open")) return;
    e.preventDefault();
    (key === "y" || e.shiftKey) ? redo() : undo();
  });
  let timer;
  on("changed", () => { if (moving) return; clearTimeout(timer); timer = setTimeout(() => refresh(true), 150); });
  on("job-done", () => refresh(true));
  on("project", () => { hideOffer(); if (!moving) refresh(); });
}

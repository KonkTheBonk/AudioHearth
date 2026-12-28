// Step 1 -- Import: bring the book in (file or link), keep a serial up to
// date, manage the books of a series, check the text, detect chapters and
// choose which to narrate. Same endpoints as the classic Step 1; the project
// itself (new, open, archive) lives in the sidebar's project menu.

import { I, api, app, closeModal, confirmDialog, html, joinHtml, log, on, openModal, tip, toast } from "../core.js";
import { start } from "../jobs.js";
import { loadSummary } from "../shell.js";

let root = null;
let st = {};                 // loaded data, see refresh()
let update = null;           // the last "Check for updates" result
let edited = new Set();      // chapter indices edited upstream
let checked = "";            // names that check's fetch, so acting on it does not crawl again
let verifyIssues = null;     // issues from the last detect with verify on
let lastSkipPos = null, skipTimer = null, skipNote = "";
let chapterQuery = "", chapterBook = "all";
const opts = { verify: false, verifyThinking: true };

export async function render(container) {
  root = container;
  await refresh();
}

async function refresh() {
  const [chapters, volumes, hygiene, source, book, leftovers] = await Promise.all([
    api("/api/chapters").catch(() => ({ chapters: [] })),
    api("/api/volumes").catch(() => ({ volumes: [] })),
    api("/api/hygiene").catch(() => null),
    api("/api/crawl/source").catch(() => null),
    api("/api/book/status").catch(() => null),
    api("/api/audio/leftovers").catch(() => null),
  ]);
  st = { chapters: chapters.chapters || [], volumes: volumes.volumes || [], hygiene, source, book,
         hasText: !!book?.has_text, leftovers };
  draw();
}

function draw() {
  if (!root?.isConnected) return;
  const hasBook = st.hasText || st.volumes.length > 0;
  // A redraw replaces the chapter list, which put it back at the top after
  // every tick (laptop test, 2026-10-08): keep where it was.
  const listScroll = root.querySelector("#ch-scroll")?.scrollTop || 0;
  root.innerHTML = html`
  <div class="page-head"><div><div class="kicker">Step 1</div><h1>Import</h1>
    <p class="lede">Bring the book in, split it into chapters, and choose which ones to narrate.</p></div>
    <div class="head-actions">${hasBook ? (st.chapters.length
      ? html`<button class="btn" id="detect" title="Derive the chapter boundaries again; later work is named after them">Detect chapters again</button>`
      : html`<button class="btn primary lg" id="detect">Detect chapters</button>`) : ""}</div></div>
  <div class="stack">
    ${updateCallout()}
    ${booksCard(hasBook)}
    ${hasBook ? html`<div class="grid-2">${detectCard()}${hygieneCard()}</div>` : ""}
    ${verifyCallout()}
    ${leftoversCallout()}
    ${st.chapters.length ? chaptersCard() : ""}
  </div>`;
  const listEl = root.querySelector("#ch-scroll");
  if (listEl) listEl.scrollTop = listScroll;
}

// -- the serial ---------------------------------------------------------------
function updateCallout() {
  if (!update) return "";
  const r = update;
  const lines = [];
  if (r.reordered) {
    lines.push(html`<b>The chapters upstream are no longer in the order this book was built from.</b>`);
    if ((r.removed || []).length) lines.push(`No longer there: ${r.removed.map(c => c.heading).join(", ")}.`);
    lines.push("Appending takes only chapters this book has never seen and leaves the rest untouched.");
  } else if ((r.new || []).length) {
    lines.push(html`<b>${r.new.length} new chapter${r.new.length === 1 ? "" : "s"} on the serial:</b> ${r.new.map(c => c.heading).join(", ")}.`);
  }
  if ((r.edited || []).length) {
    lines.push(html`${r.edited.length} chapter${r.edited.length === 1 ? " was" : "s were"} edited upstream since import (${r.edited.map(c => c.heading).join(", ")}).
      They are left as they are -- use <b>Get latest</b> on each row below; later chapters move but are not rewritten.`);
  }
  const relabel = Object.entries(r.relabel || {});
  if (relabel.length) lines.push(html`One finished unit grows to take the new chapters in, so it is re-labelled and its notes, script and narration are renamed with it: ${joinHtml(relabel.map(([a, b]) => html`${a} → ${b}`), ", ")}.`);
  const actionable = r.reordered || (r.new || []).length;
  if (!lines.length) lines.push(html`<b>Up to date.</b> No new or edited chapters on the serial.`);
  return html`<div class="callout ${r.reordered ? "warn" : "accent"}">${r.reordered ? I.warn : I.info}
    <div class="body">${lines.map(l => html`<div>${l}</div>`)}
      ${actionable ? html`<div class="small muted" style="margin-top:4px">Checking and adding are separate on purpose: adding re-runs the stages the new chapters touch.</div>` : ""}</div>
    ${actionable ? html`<button class="btn sm primary" id="apply-update">${r.reordered ? "Append only what is new" : "Add them to the book"}</button>` : ""}
    <button class="btn sm ghost" data-ro-ok id="dismiss-update">${actionable ? "Not now" : "Dismiss"}</button></div>`;
}

// -- the books -----------------------------------------------------------------
function booksCard(hasBook) {
  const multi = st.volumes.length > 1;
  const src = st.source?.configured ? st.source : null;
  const rows = hasBook ? joinHtml(st.volumes.map(v => html`
    <div class="li" style="grid-template-columns:minmax(0,1fr) 150px 120px auto;cursor:default">
      <div style="min-width:0"><div style="font-weight:600">${multi ? `Book ${v.volume} — ` : ""}${v.title || st.book?.book_name || ""}</div>
        <div class="aliases">${v.source_file || (src ? "imported from a link" : "source file not recorded")}${v.ingested_at ? html` · imported ${v.ingested_at.slice(0, 10)}` : ""}</div></div>
      <div class="small muted mono">${v.chapter_start != null ? `chapters ${v.chapter_start}–${v.chapter_end}` : "chapters not detected"}</div>
      <div class="small muted mono">${(v.word_count || 0).toLocaleString()} words</div>
      <div class="row" style="gap:6px;justify-content:flex-end">
        ${multi ? html`<button class="btn sm" data-vol-detect="${v.volume}" title="Re-run chapter detection for this book only">Detect chapters</button>` : ""}
        ${st.chapters.length ? html`<button class="btn sm" data-vol-replace="${v.volume}" title="Swap this book's source file for another; its chapter-based work is deleted">Replace</button>` : ""}
        ${multi ? html`<button class="btn sm danger" data-vol-remove="${v.volume}">Remove</button>` : ""}</div>
    </div>`), "") : "";
  const linkValue = src?.url || "";
  const checking = !!src;
  return html`<div class="card">
    <div class="card-head"><h2>${hasBook ? (multi ? "Books in this project" : "The book") : "Bring a book in"}</h2>
      ${tip("Each book of a series keeps its own chapters; unit labels are per book (Book 2 01-03). A new file is an addition to the series, not a replacement.")}
      <span class="spacer"></span>${src ? html`<span class="small muted" title="${src.url}">serial · last checked ${(src.last_checked || "never").slice(0, 16).replace("T", " ")}</span>` : ""}</div>
    <div class="list">${rows}</div>
    <div style="padding:14px 16px">
      <div class="drop" id="drop">
        <div class="ico">${I.folder}</div>
        <div style="flex:1;min-width:220px"><div style="font-weight:600">${!hasBook ? "Drop the book here" : multi || st.chapters.length ? "Add another book to the series" : "Drop a different file, or add a second book"}</div>
          <div class="small muted">.epub · .mobi · .pdf · .rtf · .txt — or paste the address of a novel's page${!st.source?.installed && st.source ? " (lightnovel-crawler is not installed)" : ""}</div></div>
        <div class="row" style="flex:1;min-width:320px;flex-wrap:nowrap">
          <input class="input" id="crawl-url" value="${linkValue}" placeholder="https://… novel page" ${app.readOnly ? "readonly" : ""}>
          <button class="btn" id="crawl-btn" data-mode="${checking ? "check" : "import"}">${checking ? "Check for updates" : "Import link"}</button>
          <button class="btn" id="browse">Browse</button>
          <input type="file" id="file-in" hidden accept=".epub,.mobi,.pdf,.rtf,.txt">
        </div>
      </div>
      ${hasBook && !multi ? html`<div class="note">${st.chapters.length
        ? html`A file dropped here is added as <b>Book 2</b>: this book's chapters are renamed Book 1 (B1 1.01 …); characters, voices and emotion packs are kept.`
        : "Detect chapters before adding another book. A file dropped now replaces this one."}</div>` : ""}
    </div>
  </div>`;
}

function detectCard() {
  return html`<div class="card card-pad">
    <div class="row" style="margin-bottom:6px"><h3>Detection options</h3></div>
    <div class="row" style="justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--border);flex-wrap:nowrap">
      <div><div style="font-weight:600">Verify chapters with the LLM ${tip("After detection, the LLM reads the chapter list and flags numbering that skips or repeats, and chapters far longer or shorter than the rest.")}</div>
        <div class="small muted">Flags odd numbering and word-count outliers</div></div>
      <button class="switch ${opts.verify ? "on" : ""}" data-ro-ok data-opt="verify" aria-label="Verify chapters"></button></div>
    <div class="row ${opts.verify ? "" : "dimmed"}" style="justify-content:space-between;padding:8px 0;flex-wrap:nowrap">
      <div><div style="font-weight:600">Thinking for verify</div><div class="small muted">Off is faster and was more reliable here</div></div>
      <button class="switch ${opts.verifyThinking ? "on" : ""}" data-ro-ok data-opt="verifyThinking" aria-label="Thinking"></button></div>
  </div>`;
}

function hygieneCard() {
  const h = st.hygiene;
  const findings = h?.findings || [];
  return html`<div class="card card-pad">
    <div class="row" style="margin-bottom:8px"><h3>Text check</h3>
      ${tip("Things the converter left in the text that the narrator would read aloud: page numbers, running headers, URLs. Report first; nothing is removed until you tick it and press Clean up.")}
      ${findings.length ? html`<span class="tag warn">${h.total} found</span>` : html`<span class="tag ok">clean</span>`}<span class="spacer"></span>
      ${findings.length ? html`<button class="btn sm" data-ro-ok id="hyg-open">Review${h.can_apply ? html` &amp; clean` : ""}</button>` : ""}</div>
    <div class="small muted">${!h ? "Couldn't run the check." : findings.length
      ? joinHtml(findings.map(f => html`${f.count} ${f.label.toLowerCase()}`), " · ")
      : "Nothing found that would be read aloud by mistake."}</div>
    ${h && !h.can_apply && findings.length ? html`<div class="note">🔒 Review only: ${h.blocked_reason}</div>` : ""}
  </div>`;
}

function verifyCallout() {
  if (!verifyIssues) return "";
  if (!verifyIssues.length) return html`<div class="callout accent">${I.info}<div class="body"><b>Verified.</b> The LLM found nothing odd in the chapter list.</div><button class="btn sm ghost" data-ro-ok id="verify-dismiss">Dismiss</button></div>`;
  return html`<div class="callout warn">${I.warn}<div class="body"><b>${verifyIssues.length} possible issue${verifyIssues.length === 1 ? "" : "s"} in the chapter list</b>
    <ul style="margin:6px 0 0 18px;padding:0">${verifyIssues.map(i => html`<li>${typeof i === "string" ? i : (i.message || i.issue || JSON.stringify(i))}</li>`)}</ul></div>
    <button class="btn sm ghost" data-ro-ok id="verify-dismiss">Dismiss</button></div>`;
}

// -- chapters ------------------------------------------------------------------
function chaptersCard() {
  const list = st.chapters;
  const multi = list.some(c => (c.volume || 1) !== 1);
  const skipped = list.filter(c => c.skip).length;
  const q = chapterQuery.toLowerCase();
  const shown = list.map((c, pos) => ({ c, pos })).filter(({ c }) =>
    (!q || (c.heading || "").toLowerCase().includes(q) || String(c.index) === q)
    && (chapterBook === "all" || String(c.volume || 1) === chapterBook));
  let lastVol = null;
  const rows = joinHtml(shown.map(({ c, pos }) => {
    const vol = c.volume || 1;
    const sep = multi && vol !== lastVol ? html`<tr><td colspan="${edited.size ? 6 : 5}" style="background:var(--surface-2);font-weight:650;font-size:12px;text-transform:uppercase;letter-spacing:.8px">Book ${vol}${(() => { const v = st.volumes.find(x => x.volume === vol); return v?.title ? html` — ${v.title}` : ""; })()}</td></tr>` : "";
    lastVol = vol;
    return html`${sep}<tr class="${c.skip ? "skipped" : ""}">
      <td><input type="checkbox" class="cb" data-skip-pos="${pos}" ${c.skip ? "" : "checked"} ${app.readOnly ? "disabled" : ""}
        title="${c.skip ? "Skipped -- tick to process this chapter" : "Untick to skip a chapter you have already read or heard (shift-click for a range)"}"></td>
      <td class="num-col">${multi ? `${vol}.` : ""}${String(c.index).padStart(2, "0")}</td>
      <td><span class="h">${(c.heading || "").slice(0, 90)}</span>${c.skip ? html` <span class="tag" style="margin-left:6px">skipped</span>` : ""}</td>
      <td class="num-col">${(c.word_count || 0).toLocaleString()}</td>
      ${edited.size ? html`<td>${edited.has(c.index) ? html`<button class="btn sm" data-refresh-ch="${c.index}" title="Edited upstream since import. Pulls just this chapter; later chapters move but are not rewritten.">Get latest</button>` : ""}</td>` : ""}
    </tr>`;
  }), "");
  return html`<div class="card">
    <div class="card-head"><h2>Chapters</h2>
      <span class="sub">${list.length} detected${skipped ? ` · ${skipped} skipped` : ""} — untick chapters you have already read or heard; they are left out of every later step. Shift-click ticks or unticks a range.</span>
      ${tip("Skipping never relabels a unit that touches no skipped chapter, so finished work stays valid. A unit that mixes kept and skipped chapters is cut to the kept ones.")}
      <span class="spacer"></span>
      ${app.readOnly ? "" : html`<button class="btn sm" id="ch-all" title="Process every chapter">Include all</button>
      <button class="btn sm" id="ch-none" title="Untick every chapter, then tick the ones to process">Untick all</button>`}
      <div class="search" style="width:220px">${I.search}<input class="input" id="ch-filter" value="${chapterQuery}" placeholder="Filter chapters"></div>
      ${multi ? html`<select class="input" id="ch-book" style="width:120px"><option value="all">All books</option>${st.volumes.map(v =>
        html`<option value="${v.volume}" ${chapterBook === String(v.volume) ? "selected" : ""}>Book ${v.volume}</option>`)}</select>` : ""}
    </div>
    ${skipNote ? html`<div class="sel-bar" style="background:var(--surface-2);border-bottom-color:var(--border)">${skipNote}</div>` : ""}
    <div class="scroll-y" id="ch-scroll" style="max-height:560px"><table class="t">
      <thead><tr><th style="width:56px">Incl.</th><th style="width:70px;text-align:right">#</th><th>Heading</th><th style="width:100px;text-align:right">Words</th>${edited.size ? html`<th style="width:110px"></th>` : ""}</tr></thead>
      <tbody>${rows || html`<tr><td colspan="5" class="empty">No chapters match.</td></tr>`}</tbody></table></div>
  </div>`;
}

function toggleSkip(pos, include, shift) {
  const anchor = shift && lastSkipPos != null ? lastSkipPos : pos;
  for (let i = Math.min(anchor, pos); i <= Math.max(anchor, pos); i++) st.chapters[i].skip = !include;
  lastSkipPos = pos;
  draw();
  // One write for a run of clicks.
  clearTimeout(skipTimer);
  skipTimer = setTimeout(saveSkips, 400);
}

function setAllSkipped(skip) {
  for (const c of st.chapters) c.skip = skip;
  lastSkipPos = null;
  draw();
  clearTimeout(skipTimer);
  skipTimer = setTimeout(saveSkips, 400);
}

async function saveSkips() {
  const skipped = st.chapters.filter(c => c.skip).map(c => [c.volume || 1, c.index]);
  // A book keeps at least one chapter (the server refuses none): after
  // "Untick all", nothing is saved until the first chapter is ticked.
  if (skipped.length === st.chapters.length) {
    skipNote = "Now tick the chapters to process -- shift-click ticks a range. Nothing is saved until at least one is ticked.";
    draw();
    return;
  }
  try {
    const r = await api("/api/chapters/skip", { json: { skipped } });
    st.chapters = r.chapters;
    skipNote = (r.skipped ? `${r.skipped} chapter${r.skipped === 1 ? "" : "s"} skipped, ${r.units} unit${r.units === 1 ? "" : "s"} to process.`
      : `All chapters included, ${r.units} unit${r.units === 1 ? "" : "s"} to process.`)
      + (r.new_units.length ? html` Now included: ${r.new_units.join(", ")} -- later steps pick ${r.new_units.length === 1 ? "it" : "them"} up, reusing any work already on disk.` : "");
    draw();
    loadSummary();
  } catch (e) {
    toast(e.message);
    // Back to what is actually saved, so the ticks never lie.
    st.chapters = (await api("/api/chapters").catch(() => ({ chapters: st.chapters }))).chapters;
    draw();
  }
}

// -- audio left under old chapter labels (#53) -------------------------------------
const size = b => b >= 1e9 ? `${(b / 1e9).toFixed(2)} GB` : `${Math.max(1, Math.round(b / 1e6))} MB`;
const BACKEND_NAME = { qwen: "Qwen", breeze: "Breeze" };

function leftoversCallout() {
  const items = st.leftovers?.items || [];
  if (!items.length) return "";
  const labels = new Set(items.map(i => i.label)).size;
  return html`<div class="callout info">${I.info}<div class="body"><b>${size(st.leftovers.bytes)} of rendered audio</b> belongs to
    ${labels} chapter label${labels === 1 ? "" : "s"} this book no longer has -- left behind when the chapters were renamed or a book was removed.
    Nothing uses it. Review it before removing: a label can come back (a book being re-added).</div>
    <button class="btn sm" id="leftovers-open">Review…</button></div>`;
}

function leftoversModal() {
  const items = st.leftovers.items;
  const el = openModal({
    title: "Audio under old chapter labels", wide: true,
    lede: "Rendered clips and chapter files named after labels the book's chapters no longer produce. Ticked rows are removed; the rest stay.",
    body: html`<table class="t"><thead><tr><th style="width:36px"></th><th>Old label</th><th>Engine</th><th>Files</th><th>Size</th><th>Last changed</th></tr></thead>
      <tbody>${items.map((i, n) => html`<tr><td><input type="checkbox" class="cb" data-left="${n}" checked></td>
        <td class="mono">${i.label}</td><td>${BACKEND_NAME[i.backend] || i.backend}</td><td class="mono small">${i.files}</td>
        <td class="mono small">${size(i.bytes)}</td><td class="small muted">${i.modified ? new Date(i.modified * 1000).toLocaleDateString() : ""}</td></tr>`)}</tbody></table>`,
    footer: html`<span class="small muted" id="left-status"></span><span class="spacer"></span><button class="btn" data-close>Cancel</button>
      <button class="btn danger" id="left-remove">Remove selected</button>`,
  });
  el.querySelector("#left-remove").addEventListener("click", async () => {
    // By row number: the key was "backend NUL label", and the HTML parser turns
    // a NUL into U+FFFD, so no ticked row ever matched ("Nothing ticked").
    const chosen = [...el.querySelectorAll("[data-left]:checked")].map(x => items[Number(x.dataset.left)]);
    if (!chosen.length) { el.querySelector("#left-status").textContent = "Nothing ticked."; return; }
    const total = chosen.reduce((n, i) => n + i.bytes, 0);
    if (!(await confirmDialog({ title: "Remove this audio?", confirm: "Remove", danger: true,
      text: `${size(total)} under ${new Set(chosen.map(i => i.label)).size} old label(s) is deleted for good. Labels the book uses again by now are kept.` }))) return;
    try {
      const r = await api("/api/audio/leftovers/remove", { json: { items: chosen.map(i => ({ backend: i.backend, label: i.label })) } });
      log(`Removed leftover audio under ${r.removed} old label(s): ${size(r.bytes)} freed.`, "ok");
      toast(`${size(r.bytes)} freed.`);
    } catch (err) { toast(err.message); }
    closeModal();
    await refresh();
  });
}

// -- text check modal ------------------------------------------------------------
function hygieneModal() {
  const h = st.hygiene;
  const picked = new Set(h.findings.filter(f => f.recommended).map(f => f.rule));
  const el = openModal({
    title: "Text check", wide: true,
    lede: h.can_apply ? "Ticked items are the ones worth removing -- untick anything that belongs in the book. Cleanup rewrites the book text, so chapters are detected again afterwards."
                      : html`Review only: ${h.blocked_reason}`,
    body: joinHtml(h.findings.map(f => html`<div class="card-row" style="grid-template-columns:auto 1fr auto">
        <input type="checkbox" class="cb" data-hyg="${f.rule}" ${picked.has(f.rule) ? "checked" : ""} ${h.can_apply ? "" : "disabled"}>
        <div><b>${f.label}</b> <span class="tag">${f.count}</span><div class="small muted">${f.why}</div>
          <details style="margin-top:6px"><summary class="small muted" style="cursor:pointer">Examples</summary>
            <div class="mono small" style="margin-top:6px">${f.samples.map(s => html`<div>line ${s.line}: ${s.text}</div>`)}</div></details></div>
        <span></span></div>`), ""),
    footer: html`<span class="small muted" id="hyg-status"></span><span class="spacer"></span><button class="btn" data-close>${h.can_apply ? "Cancel" : "Close"}</button>
      ${h.can_apply ? html`<button class="btn primary" id="hyg-apply">Clean up selected</button>` : ""}`,
  });
  el.querySelector("#hyg-apply")?.addEventListener("click", async () => {
    const rules = [...el.querySelectorAll("[data-hyg]:checked")].map(x => x.dataset.hyg);
    if (!rules.length) { el.querySelector("#hyg-status").textContent = "Nothing ticked."; return; }
    try {
      const r = await api("/api/hygiene/apply", { json: { rules } });
      const removed = Object.entries(r.applied).filter(([, n]) => n).map(([k, n]) => `${n} ${k}`).join(", ");
      log(`Text cleanup: ${removed || "nothing changed"}. Detect chapters again.`, "ok");
      closeModal();
      await refresh();
      toast("Text cleaned -- detect chapters again");
    } catch (e) { el.querySelector("#hyg-status").textContent = e.message; }
  });
}

// A typed confirmation, not yes/no: removing or replacing a book can destroy
// many hours of rendered narration (same rule as the classic UI).
async function confirmTyped(volume, verb) {
  let impact;
  try { impact = await api(`/api/volumes/${volume}/impact`); } catch { impact = null; }
  const bits = impact ? [`${impact.chapters} chapters`, impact.scripted_chapters && `${impact.scripted_chapters} scripted`,
    impact.clips && `${impact.clips.toLocaleString()} generated clips`, impact.audio_seconds && `${(impact.audio_seconds / 3600).toFixed(1)} hours of audio`].filter(Boolean)
    : ["unknown contents"];
  const word = verb.toUpperCase();
  return new Promise(resolve => {
    const el = openModal({
      title: `${verb} book ${volume}${impact?.title ? html` — ${impact.title}` : ""}?`,
      body: html`<p class="confirm-text">This deletes: ${bits.join(", ")}.\nCharacters, voices and emotion packs are kept.</p>
        <div class="field" style="margin-top:12px"><label>Type ${word} to confirm</label><input class="input" id="typed" autocomplete="off"></div>`,
      footer: html`<button class="btn" data-close>Cancel</button><button class="btn danger" id="typed-go" disabled>${verb} book ${volume}</button>`,
    });
    closeModal._pending = resolve;
    const input = el.querySelector("#typed"), go = el.querySelector("#typed-go");
    input.addEventListener("input", () => { go.disabled = input.value.trim() !== word; });
    input.focus();
    go.addEventListener("click", () => { closeModal._pending = null; closeModal(); resolve(true); });
  });
}

// -- actions -----------------------------------------------------------------
async function ingestFile(file) {
  const appending = st.chapters.length > 0;
  const form = new FormData();
  form.append("file", file);
  log(`${appending ? "Adding" : "Importing"} ${file.name}…`);
  try {
    const r = await api(appending ? "/api/ingest/append" : "/api/ingest", { method: "POST", body: form });
    log(appending ? `Added as Book ${r.volume} (+${(r.word_count_added || 0).toLocaleString()} words)` : `Imported ${r.book_name}: ${(r.word_count || 0).toLocaleString()} words`, "ok");
    toast(appending ? `Added as Book ${r.volume}` : `Imported ${r.book_name}`);
    await refresh();
    loadSummary();
  } catch (e) {
    toast(e.message);
    log(`Import failed: ${e.message}`, "err");
  }
}

async function crawlButton() {
  const input = root.querySelector("#crawl-url");
  const url = input.value.trim();
  const src = st.source?.configured ? st.source.url : "";
  if (src && (!url || url === src)) {
    const payload = await start("/api/crawl/check", {}, "crawl_check").catch(e => { toast(e.message); return null; });
    if (payload?.status === "done") {
      update = payload.result || {};
      edited = new Set((update.edited || []).map(c => c.index));
      checked = update.checked || "";
      draw();
    }
    return;
  }
  if (!url) { toast("Paste the novel's page address first."); return; }
  const payload = await start("/api/ingest/url", { url }, "crawl").catch(e => { toast(e.message); return null; });
  if (payload?.status === "done") {
    const r = payload.result || {};
    const notes = [r.cover ? "cover art imported" : "no cover art (you can upload one at the export step)"];
    if ((r.skipped || []).length) notes.push(`${r.skipped.length} chapters had no text at all and were left out`);
    if ((r.flagged || []).length) notes.push(`${r.flagged.length} chapters the crawler flagged as incomplete (their text was used)`);
    log(`Imported ${r.book_name || "the book"}: ${notes.join(" · ")}`, "ok");
    await refresh();
    loadSummary();
  }
}

document.addEventListener("click", async e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const hit = sel => e.target.closest(sel);
  let b;
  if ((b = hit("[data-opt]"))) { opts[b.dataset.opt] = !opts[b.dataset.opt]; draw(); return; }
  if (hit("#browse")) { root.querySelector("#file-in").click(); return; }
  if (hit("#crawl-btn")) { crawlButton(); return; }
  if (hit("#hyg-open")) { hygieneModal(); return; }
  if (hit("#leftovers-open")) { leftoversModal(); return; }
  if (hit("#dismiss-update")) { update = null; draw(); return; }
  if (hit("#verify-dismiss")) { verifyIssues = null; draw(); return; }
  if ((b = hit("#apply-update"))) {
    b.disabled = true;
    const payload = await start("/api/crawl/apply", { ignore_reordering: !!update?.reordered, checked }, "crawl_apply").catch(err => { toast(err.message); return null; });
    if (payload?.status === "done") {
      const r = payload.result || {};
      log(r.applied ? `Added ${r.applied} chapters -- the book now has ${r.chapters}.${r.renamed ? ` ${r.renamed} files followed the re-labelled unit.` : ""}` : (r.message || "Nothing to add."), "ok");
      update = null;
      await refresh();
      loadSummary();
    } else b.disabled = false;
    return;
  }
  if ((b = hit("[data-refresh-ch]"))) {
    const index = Number(b.dataset.refreshCh);
    b.disabled = true;
    const payload = await start(`/api/crawl/chapter/${index}/refresh`, { checked }, "crawl_chapter", `Refreshing chapter ${index}`).catch(err => { toast(err.message); return null; });
    if (payload?.status === "done") {
      const r = payload.result || {};
      log(r.changed ? `Updated ${r.heading}.${r.renamed ? ` ${r.renamed} files followed the re-labelled unit.` : ""}` : (r.message || "Already current."), "ok");
      if (r.changed) edited.delete(index);
      await refresh();
    } else b.disabled = false;
    return;
  }
  if ((b = hit("#detect"))) {
    if (st.chapters.length && !(await confirmDialog({ title: "Detect chapters again?", confirm: "Detect",
      text: "Chapter boundaries are derived from the text again. Skipped chapters stay skipped where the same chapters are found.\n\n"
          + "If the boundaries move, unit labels change -- and every note, script and recording is named after its unit." }))) return;
    b.disabled = true;
    b.textContent = opts.verify ? "Detecting and verifying…" : "Detecting…";
    try {
      const r = await api(`/api/chapters/detect?verify=${opts.verify}&reasoning_effort=${opts.verifyThinking ? "low" : "none"}`, { method: "POST" });
      st.chapters = r.chapters || [];
      verifyIssues = opts.verify ? (r.issues || []) : null;
      log(`Detected ${st.chapters.length} chapters${opts.verify ? `; ${(r.issues || []).length} possible issue(s)` : ""}.`, "ok");
      await refresh();
      loadSummary();
    } catch (err) {
      toast(err.message);
      log(`Detection failed: ${err.message}`, "err");
      b.disabled = false;
    }
    return;
  }
  if ((b = hit("[data-vol-detect]"))) {
    const volume = b.dataset.volDetect;
    let impact = null;
    try { impact = await api(`/api/volumes/${volume}/impact`); } catch { /* shown generically */ }
    if (!(await confirmDialog({ title: `Re-detect chapters for book ${volume}?`, confirm: "Re-detect", danger: true,
      text: `This drops that book's ${impact ? `${impact.chapters} chapters${impact.scripted_chapters ? `, ${impact.scripted_chapters} scripted` : ""}` : "chapters"} and derives its boundaries again. Other books are untouched.` }))) return;
    try {
      const r = await api(`/api/volumes/${volume}/detect-chapters`, { method: "POST" });
      log(`Book ${volume}: detected ${r.detected} chapters${r.dropped_chapters ? `, dropped ${r.dropped_chapters} old unit(s)` : ""}.`, "ok");
      await refresh();
      loadSummary();
    } catch (err) { toast(err.message); }
    return;
  }
  if ((b = hit("[data-vol-remove]"))) {
    const volume = b.dataset.volRemove;
    if (!(await confirmTyped(volume, "Remove"))) return;
    try {
      const r = await api(`/api/volumes/${volume}`, { method: "DELETE" });
      const moved = Object.keys(r.renumbered || {}).length;
      log(`Removed book ${volume} (${r.removed_chapters} chapters)${moved ? `, renumbered ${moved} later book(s)` : ""}.`, "ok");
      await refresh();
      loadSummary();
    } catch (err) { toast(err.message); }
    return;
  }
  if ((b = hit("[data-vol-replace]"))) {
    const volume = b.dataset.volReplace;
    const input = Object.assign(document.createElement("input"), { type: "file", accept: ".epub,.mobi,.pdf,.rtf,.txt" });
    input.addEventListener("change", async () => {
      const file = input.files[0];
      if (!file || !(await confirmTyped(volume, "Replace"))) return;
      const form = new FormData();
      form.append("file", file);
      try {
        const r = await api(`/api/volumes/${volume}/replace`, { method: "POST", body: form });
        log(`Replaced book ${volume}: ${r.removed_chapters} old chapters dropped, ${r.new_chapters} new.`, "ok");
        await refresh();
        loadSummary();
      } catch (err) { toast(err.message); }
    });
    input.click();
    return;
  }
  if ((b = hit("[data-skip-pos]"))) toggleSkip(Number(b.dataset.skipPos), b.checked, e.shiftKey);
  if (hit("#ch-all")) setAllSkipped(false);
  if (hit("#ch-none")) setAllSkipped(true);
});

document.addEventListener("change", e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  if (e.target.id === "file-in" && e.target.files.length) { ingestFile(e.target.files[0]); e.target.value = ""; }
  if (e.target.id === "ch-book") { chapterBook = e.target.value; draw(); }
});
document.addEventListener("input", e => {
  if (!root?.isConnected || e.target.id !== "ch-filter") return;
  chapterQuery = e.target.value;
  const caret = e.target.selectionStart;
  draw();
  const f = root.querySelector("#ch-filter");
  f.focus();
  f.setSelectionRange(caret, caret);
});
document.addEventListener("keydown", e => {
  if (root?.isConnected && e.target.id === "crawl-url" && e.key === "Enter") crawlButton();
});
for (const type of ["dragover", "dragleave", "drop"]) {
  document.addEventListener(type, e => {
    const zone = e.target.closest?.("#drop");
    if (!zone || !root?.contains(zone) || app.readOnly) return;
    e.preventDefault();
    zone.classList.toggle("over", type === "dragover");
    if (type === "drop" && e.dataTransfer.files.length) ingestFile(e.dataTransfer.files[0]);
  });
}

on("job-done", ({ kind }) => {
  if (root?.isConnected && ["crawl", "crawl_apply", "crawl_chapter", "migrate", "restore"].includes(kind)) refresh();
});

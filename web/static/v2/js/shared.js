// Pieces more than one step uses: the script viewer and the re-chunk
// warning (Step 2's Script tab and Step 5's QC report both offer them).

import { I, api, app, closeModal, confirmDialog, html, joinHtml, openModal, raw } from "./core.js";
import { narratedHtml } from "./script_marks.js";

// Every Re-chunk asks through here (issue #48): what a fresh script throws
// away lives nowhere else, so the warning has to say so before the click.
export function confirmRechunk(label, what) {
  const layers = app.backend === "breeze" ? "accepted rewrite edits and vocal events" : "accepted rewrite edits";
  return confirmDialog({
    title: `Re-chunk chapter ${label}?`,
    text: `${what} Other chapters are untouched.\n\nFor this chapter the new script loses:\n`
        + "  - every speaker fixed by hand or by speaker resolution (they are stored only in the script)\n"
        + `  - its ${layers} (they are tied to the current lines and stop applying)\n\nLines whose text changes will need re-rendering.`,
    confirm: "Re-chunk", danger: true,
  });
}

export async function showScript(label) {
  const el = openModal({ title: html`Chapter ${label}`, lede: "Loading the script…", wide: true });
  let data;
  try {
    data = await api(`/api/chunking/script?label=${encodeURIComponent(label)}`);
  } catch (e) {
    el.querySelector(".modal-h p").textContent = `Couldn't load it: ${e.message}`;
    return;
  }
  // Shown as NARRATED: the chunker's line with every accepted layer applied.
  // Only the words a layer ADDED are coloured -- green a rewrite's, orange a
  // vocal event's -- and a red bar marks where generation starts a new clip
  // inside a line. A rewritten line keeps its original, struck through, below.
  const spoken = i => data.narrated?.[i] ?? data.lines[i].text;
  const before = i => data.rewritten?.[i] ?? spoken(i);
  const cutsOf = i => data.cuts?.[i] || [];
  const rewrites = data.lines.filter((l, i) => before(i) !== l.text).length;
  const events = data.lines.filter((l, i) => spoken(i) !== before(i)).length;
  const split = data.lines.filter((l, i) => cutsOf(i).length).length;
  const stale = new Set(data.stale || []);
  el.querySelector(".modal-h p").innerHTML = html`${data.line_count} lines · speakers: ${data.speakers.map(([n, c]) => `${n} (${c})`).join(", ") || "none"}${
    data.narrated ? html` · showing the narrated text: <mark class="rw">${rewrites} rewritten</mark> <mark class="ev">${events} with vocal events</mark>` : ""}${
    data.cuts ? html` · <span class="clip-cut"></span>${split} line${split === 1 ? "" : "s"} split across clips` : ""}${
    stale.size ? ` · ${stale.size} accepted edit(s) no longer apply` : ""}`;
  el.insertAdjacentHTML("beforeend", html`<div class="modal-b">
    <div class="search" style="margin-bottom:10px">${I.search}<input class="input" id="script-filter" placeholder="Filter by speaker, emotion or text"></div>
    <div id="script-lines" style="max-height:60vh;overflow-y:auto;border:1px solid var(--border);border-radius:10px">
      ${data.lines.map((l, i) => html`<div class="sline" style="grid-template-columns:44px 150px 90px minmax(0,1fr)">
        <span class="ix">${i}</span><span class="sp"><span>${l.speaker}</span></span><span><span class="tag">${l.emotion || "-"}</span></span>
        <span>${raw(narratedHtml(l.text, before(i), spoken(i), cutsOf(i)))}${before(i) !== l.text ? html`<span class="dir" style="text-decoration:line-through">${l.text}</span>` : ""}${stale.has(i) ? html` <span class="tag warn" title="The accepted rewrite for this line no longer matches it, so the original is narrated.">edit not applied</span>` : ""}${l.direction ? html`<span class="dir">${l.direction}</span>` : ""}</span></div>`)}
    </div></div>`);
  const input = el.querySelector("#script-filter");
  input.addEventListener("input", () => {
    const q = input.value.toLowerCase();
    for (const line of el.querySelectorAll("#script-lines > .sline")) line.style.display = !q || line.textContent.toLowerCase().includes(q) ? "" : "none";
  });
  input.focus();
}


// A folder on the machine running the server. A browser's own file dialog
// can't help: it hands over file CONTENT, not a path the server can read.
// The server lists directories (GET /api/browse, allowlist-gated) and this
// walks them. Resolves to the chosen path, or null.
// In the desktop app: the system's own folder dialog (desktop/src/preload.js).
// It opens where the in-app picker would (the server's default, the projects
// root), and the hint goes in its title -- GTK dialogs have nowhere else.
async function desktopPick({ title, hint, start, chooseLabel }) {
  let from = start;
  if (!from) { try { from = (await api("/api/browse")).path; } catch { /* the dialog's own default */ } }
  return window.desktop.pickFolder({ title: hint ? `${title} -- ${hint}` : title, start: from, chooseLabel });
}

export function pickFolder({ title, hint = "", start = null, chooseLabel = "Use this folder" }) {
  if (window.desktop?.pickFolder) return desktopPick({ title, hint, start, chooseLabel });
  return new Promise(resolve => {
    const el = openModal({
      title, lede: hint, wide: true,
      body: html`<div class="row" id="fp-roots" style="gap:6px"></div>
        <div class="mono small muted" id="fp-crumb" style="margin:10px 0 6px;word-break:break-all"></div>
        <div id="fp-list" class="list" style="max-height:340px;overflow:auto;border:1px solid var(--border);border-radius:10px"></div>
        <div class="note warn" id="fp-error"></div>`,
      footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" id="fp-choose">${chooseLabel}</button>`,
    });
    let current = null;
    const finish = value => { closeModal._pending = null; closeModal(); resolve(value); };
    closeModal._pending = resolve;
    async function show(path) {
      el.querySelector("#fp-error").textContent = "";
      let data;
      try { data = await api(`/api/browse${path ? `?path=${encodeURIComponent(path)}` : ""}`); }
      catch (e) { el.querySelector("#fp-error").textContent = e.message; return; }
      current = data.path;
      el.querySelector("#fp-crumb").textContent = data.path;
      el.querySelector("#fp-roots").innerHTML = joinHtml((data.roots || []).map(r =>
        html`<button class="chip" data-ro-ok data-fp="${r}" title="${r}">${r === "/" ? "/" : r.split("/").filter(Boolean).pop()}</button>`), "");
      const rows = (data.parent ? [html`<div class="li" data-fp="${data.parent}" style="grid-template-columns:1fr">../</div>`] : [])
        .concat(data.entries.map(e => html`<div class="li" data-fp="${e.path}" style="grid-template-columns:1fr auto">${e.name}/${e.is_project ? html`<span class="tag accent">project</span>` : html`<span></span>`}</div>`));
      el.querySelector("#fp-list").innerHTML = joinHtml(rows, "") || html`<div class="empty">Nothing to open here.</div>`;
    }
    el.addEventListener("click", e => {
      const row = e.target.closest("[data-fp]");
      if (row) show(row.dataset.fp);
      if (e.target.closest("#fp-choose")) finish(current);
    });
    show(start);
  });
}

// Step 5 -- Recording booth: render every script line, assemble each
// chapter, and find what still needs attention. Same endpoints as the
// classic Step 5; the layout is the redesign's.

import { I, api, app, html, log, on, tip, toast } from "../core.js";
import { start } from "../jobs.js";
import { confirmRechunk, showScript } from "../shared.js";
import { loadSummary, summary } from "../shell.js";

let root = null;
let chapters = [];          // /api/narration/status
let qc = null;              // the last QC pass: this session's, else the one saved with the book (#43)
let tts = null;             // the active backend's TTS setup, for the card tags
let filter = "all";
const open = new Set();     // expanded chapter labels
const doubled = {};         // label -> /api/narration/doubled result

const STATUS = {
  done: ["ok", "done"], partial: ["warn", "partial"], pending: ["", "not rendered"], blocked: ["warn", "blocked"],
  needs_rechunk: ["warn", "needs re-chunk (Step 2)"], not_chunked: ["", "needs script (Step 2)"],
  tts_unreachable: ["warn", "TTS unreachable"],
};
const skippedLines = c => Object.values(c.unmatched || {}).reduce((a, b) => a + b, 0);
const notReady = c => ["not_chunked", "needs_rechunk", "tts_unreachable"].includes(c.status);
// Chapters a regeneration would actually change. Not "has any finding":
// skipped lines are a script problem that re-rendering does not fix.
const REGEN_CHECKS = ["stale_clips", "not_rendered", "incomplete", "failed_chunks"];
const dirtyLabels = () => (qc?.chapters || []).filter(c => !c.finished && c.problems.some(p => REGEN_CHECKS.includes(p.check))).map(c => c.label);

function titles() {
  const map = {};
  for (const v of summary.data.exported?.volumes || []) for (const f of v.chapter_files || []) map[f.label] = f.title;
  return map;
}
function lineCounts() {
  return Object.fromEntries((summary.data.book?.phase_4 || []).map(u => [u.unit, u.line_count]));
}
// The report's counts after its problems changed in place -- the same rules as lib/qc.py's summary.
function recountQc() {
  const flagged = qc.chapters.filter(c => c.problems.some(p => p.severity === "warn"));
  const notes = qc.chapters.filter(c => c.problems.length && !flagged.includes(c));
  const s = qc.summary;
  s.flagged = flagged.length;
  s.informational = notes.length;
  s.clean = s.chapters - flagged.length - notes.length - (s.excluded_finished || 0);
  s.by_check = Object.fromEntries(Object.keys(s.by_check || {}).map(id =>
    [id, qc.chapters.reduce((n, c) => n + c.problems.filter(p => p.check === id).length, 0)]));
}
const qcDoubled = label => qc?.chapters?.find(c => c.label === label)?.problems.find(p => p.check === "doubled_clips")?.count || 0;
const doubledCount = label => doubled[label] ? doubled[label].flagged.length : qcDoubled(label);
const flagged = c => !c.accepted && (c.failed_chunks?.length || skippedLines(c) || c.stale_patch?.length
  || c.accepted_stale || dirtyLabels().includes(c.label) || doubledCount(c.label));

export async function render(container) {
  root = container;
  await refresh();
}

async function refresh() {
  try {
    const [status, setup, saved] = await Promise.all([
      api("/api/narration/status"),
      api(`/api/audio/setup/${app.backend === "breeze" ? "breeze" : "tts"}`).catch(() => null),
      qc ? null : api("/api/narration/qc-report").catch(() => null),
    ]);
    chapters = status.chapters || [];
    genericLabels = new Set(status.generic_labels || []);
    tts = setup;
    // A pass run before a restart or reload, or by the owner for a read-only visitor.
    const r = saved?.report;
    if (r && !qc) {
      const at = new Date(r.repaired_at || r.finished_at);
      qc = { ...r, when: at.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }), expanded: false };
    }
  } catch (e) {
    root.innerHTML = html`<div class="callout warn">${I.warn}<div class="body">${e.message}</div></div>`;
    return;
  }
  draw();
}

function draw() {
  if (!root?.isConnected) return;
  const total = chapters.length;
  const rendered = chapters.filter(c => c.status === "done").length;
  const pct = total ? Math.round((rendered / total) * 100) : 0;
  const ready = chapters.some(c => !notReady(c) && c.status !== "done" && !c.accepted);
  // The open chapters' players survive the redraw: the page redraws on every
  // finished chapter, every finished job and the minute's summary, and a new
  // <audio> stopped the one playing and sent it back to the start.
  const players = new Map([...root.querySelectorAll("[data-detail] audio")].map(a => [a.closest("[data-detail]").dataset.detail, a]));
  root.innerHTML = html`
  <div class="page-head"><div><div class="kicker">Step 5</div><h1>Recording booth</h1>
    <p class="lede">Render every script line in its speaker's voice and assemble each chapter.</p></div></div>

  <div class="card hero" style="margin-bottom:16px">
    <div class="ring" style="--p:${pct}"><div><b>${pct}%</b><small>${rendered}/${total} ch</small></div></div>
    <div class="txt"><h2>Narrate the book ${tip("Runs on every TTS server that is up; each card pulls the next batch, and a server that stops answering hands its batch back. Chapters marked finished are skipped.")}</h2>
      <div class="small muted" style="margin-top:4px">Every enabled TTS card pulls batches in parallel. Chapters marked finished are skipped.</div>
      <div class="row" style="margin-top:10px;gap:6px" id="booth-cards">${cardTags()}</div></div>
    <div class="row">
      <button class="btn lg primary" id="gen-all" ${ready ? "" : "disabled"} title="${ready ? "" : "Every chapter that can be rendered is done"}">🎙 Generate all chapters</button>
      <button class="btn" id="qc-run">🔍 QC pass</button>
    </div>
  </div>
  ${skippedCallout()}
  ${qcCard()}
  <div class="card">
    <div class="card-head"><h2>Chapters</h2><span class="sub">click a chapter to listen, check or mark it finished</span><span class="spacer"></span>
      <div class="chips">${chip("all", "All", total)}${chip("flagged", "Flagged", chapters.filter(flagged).length)}
        ${chip("todo", "Not rendered", chapters.filter(c => c.status !== "done").length)}${chip("finished", "Finished", chapters.filter(c => c.accepted).length)}</div></div>
    <div class="list" id="chapter-list">${chapterRows()}</div>
  </div>`;
  for (const [label, player] of players) {
    const fresh = root.querySelector(`[data-detail="${CSS.escape(label)}"] audio`);
    if (fresh && fresh.getAttribute("src") === player.getAttribute("src")) fresh.replaceWith(player);
  }
}

function cardTags() {
  const cards = (tts?.cards || []).filter(c => c.enabled);
  if (!cards.length) return html`<span class="tag">TTS setup not loaded</span>`;
  return html`${cards.map(c => html`<span class="tag ${c.running === false ? "" : "ok"}" title="${c.service}">${c.label.replace(/^(NVIDIA )?(GeForce )?/, "").replace(/ AI PRO/, "")} · ${c.running === false ? "stopped" : "up"}</span>`)}`;
}

const chip = (key, label, n) => html`<button class="chip ${filter === key ? "on" : ""}" data-ro-ok data-filter="${key}">${label} <span class="n">${n}</span></button>`;

let genericLabels = new Set();

function skippedCallout() {
  const affected = chapters.filter(c => skippedLines(c) > 0);
  if (!affected.length) return "";
  const lines = affected.reduce((a, c) => a + skippedLines(c), 0);
  const speakers = [...new Set(affected.flatMap(c => Object.keys(c.unmatched || {})))];
  // A pronoun or bare title ("SHE") gets no fallback voice -- it stands for a
  // different person line by line -- so only named labels can be auto-assigned.
  const generic = speakers.filter(s => genericLabels.has(s.toLowerCase().trim()));
  const named = speakers.length - generic.length;
  return html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body">
      <b>${lines} line${lines === 1 ? "" : "s"} will be skipped, not narrated</b> -- ${speakers.length} speaker label${speakers.length === 1 ? "" : "s"}
      (${speakers.slice(0, 6).join(", ")}${speakers.length > 6 ? ", …" : ""}) resolve to no character, across ${affected.length} chapter${affected.length === 1 ? "" : "s"}.
      Those chapters can still read “done”: the skipped lines are missing from both sides of the count.
      ${generic.length ? html`<div style="margin-top:6px">${generic.join(", ")} ${generic.length === 1 ? "is a pronoun or title" : "are pronouns or titles"}: no single voice can stand in for ${generic.length === 1 ? "it" : "them"}. <b>Propose identities</b> on the Speakers tab decides each of those lines from its passage.</div>` : ""}</div>
    <button class="btn sm" data-ro-ok data-goto="text" data-tab="speakers">Review speakers</button>
    ${named ? html`<button class="btn sm" id="orphans">Auto-assign fallback voices</button>` : ""}</div>`;
}

function qcCard() {
  if (!qc) {
    return html`<div class="card card-pad" style="margin-bottom:16px"><div class="row"><h3>QC pass</h3>
      ${tip("Runs every check across every chapter at once: what still needs rendering, failed or skipped lines, text missing from a script, and scans of the finished chapters for doubled clips and noise at clip ends. Reports only -- nothing is regenerated.")}
      <span class="small muted">Not run in this session yet. Results are not kept between sessions.</span></div></div>`;
  }
  const s = qc.summary, dirty = dirtyLabels();
  const byCheck = new Map();
  for (const ch of qc.chapters) for (const p of ch.problems) {
    if (!byCheck.has(p.check)) byCheck.set(p.check, { label: p.label, severity: p.severity, rows: [] });
    byCheck.get(p.check).rows.push({ ...p, chapter: ch.label });
  }
  const sections = [...byCheck.entries()].map(([id, sec]) => html`
    <div class="qc-sec"><div class="row" style="margin-bottom:6px"><b>${sec.label}</b>
      <span class="tag ${sec.severity === "info" ? "" : "warn"}">${sec.rows.length} chapter${sec.rows.length === 1 ? "" : "s"}</span>
      ${sec.severity === "info" ? html`<span class="small muted">a note, not a fault</span>` : ""}
      ${id === "clip_endings" && sec.rows.some(r => !r.kept) ? html`<span class="spacer"></span><button class="btn sm" id="qc-repair-endings" data-labels="${JSON.stringify(sec.rows.map(r => r.chapter))}"
        title="Render each of these clips again on another seed, then rebuild only the chapters that changed. Chapters marked finished are left alone.">Repair clip endings</button>` : ""}</div>
      ${sec.rows.map(r => html`<div class="qc-row"><b>${r.chapter}</b><span style="flex:1;min-width:240px">${r.detail}${
          (r.items || []).slice(0, 3).map(i => html` <span class="muted">#${i.index} “${i.text}”</span>`)}</span>
        ${r.action === "rechunk" ? html`<button class="btn sm" data-rechunk="${r.chapter}">Re-chunk</button>` : ""}</div>`)}</div>`);
  return html`<div class="card" style="margin-bottom:16px">
    <div class="card-head"><h2>Last QC pass</h2><span class="sub">${qc.when} · reports only, nothing regenerated</span><span class="spacer"></span>
      ${byCheck.size ? html`<button class="btn sm" data-ro-ok id="qc-toggle">${qc.expanded ? "Hide" : "Full"} report</button>` : ""}</div>
    <div class="card-pad">
      <div class="stats" style="grid-template-columns:repeat(4,1fr)">
        <div class="stat"><div class="v" style="color:var(--ok)">${s.clean}<small>/${s.chapters}</small></div><div class="k">chapters clean</div></div>
        <div class="stat"><div class="v" ${s.flagged ? html`style="color:var(--warn)"` : ""}>${s.flagged || 0}</div><div class="k">with problems</div></div>
        <div class="stat"><div class="v">${s.informational || 0}</div><div class="k">with notes</div></div>
        <div class="stat"><div class="v">${s.excluded_finished || 0}</div><div class="k">finished (excluded)</div></div>
      </div>
      ${dirty.length ? html`<div class="row" style="margin-top:14px"><span class="tag warn">${dirty.length} would change if regenerated</span>
        <span class="small muted">Runs them in one batch; chapters marked finished are excluded.</span><span class="spacer"></span>
        <button class="btn primary" id="qc-regen">Regenerate ${dirty.length} flagged chapter${dirty.length === 1 ? "" : "s"}</button></div>` : ""}
      ${qc.expanded ? html`<div style="margin-top:14px">${sections}</div>` : ""}
    </div></div>`;
}

function chapterRows() {
  const t = titles(), lines = lineCounts();
  const shown = chapters.filter(c => filter === "all" || (filter === "flagged" && flagged(c))
    || (filter === "todo" && c.status !== "done") || (filter === "finished" && c.accepted));
  if (!shown.length) return html`<div class="empty">No chapters ${filter === "all" ? "yet -- run scene chunking in Step 2 first" : "match"}.</div>`;
  // Group by book for a series ("Book 2 01-03"); a single book is one group.
  const groups = new Map();
  for (const c of shown) {
    const m = /^Book (\d+) /.exec(c.label);
    const key = m ? `Book ${m[1]}` : "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(c);
  }
  const dirty = new Set(dirtyLabels());
  return html`${[...groups].map(([book, list]) => html`
    ${book ? html`<div class="group-h" style="cursor:default">${book}<span class="mono muted">${list.filter(c => c.status === "done").length}/${list.length}</span></div>` : ""}
    ${list.map(c => row(c, t[c.label], lines[c.label], dirty.has(c.label)))}`)}`;
}

function row(c, title, lineCount, dirty) {
  const [cls, text] = c.accepted ? ["ok", "✓ finished"] : (STATUS[c.status] || ["", c.status]);
  const flags = [
    c.failed_chunks?.length ? html`<span class="tag warn">${c.failed_chunks.length} failed line${c.failed_chunks.length === 1 ? "" : "s"}</span>` : "",
    skippedLines(c) ? html`<span class="tag warn">${skippedLines(c)} skipped</span>` : "",
    c.stale_patch?.length ? html`<span class="tag warn" title="Accepted rewrites that no longer apply">rewrites not applied</span>` : "",
    c.accepted_stale ? html`<span class="tag warn" title="The chapter changed after it was marked finished">finished flag out of date</span>` : "",
    dirty ? html`<span class="tag warn">needs regeneration</span>` : "",
    c.voice_changed?.length ? html`<span class="tag warn" title="Redesigned since these lines were rendered: the next run re-renders them, nothing else">voice changed: ${c.voice_changed.join(", ")}</span>` : "",
    doubledCount(c.label) ? html`<span class="tag warn">${doubledCount(c.label)} doubled clip${doubledCount(c.label) === 1 ? "" : "s"}</span>` : "",
  ];
  const p = c.total_chunks ? Math.round((c.done_chunks / c.total_chunks) * 100) : 0;
  const isOpen = open.has(c.label);
  return html`
  <div class="li ch-li ${isOpen ? "open" : ""}" data-chapter="${c.label}" style="grid-template-columns:40px minmax(0,1.4fr) minmax(0,1.2fr) 170px 28px">
    ${c.has_audio ? html`<button class="play" data-ro-ok data-play="${c.label}" title="Play the chapter">${I.play}</button>` : html`<span class="play ghost" style="opacity:.35">${I.play}</span>`}
    <div style="min-width:0"><div style="font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${title || `Chapter ${c.label}`}</div>
      <div class="small muted mono">${c.label}${lineCount ? ` · ${lineCount} lines` : ""}</div></div>
    <div class="row" style="gap:6px"><span class="tag ${cls}">${text}</span>${flags}</div>
    <div>${c.total_chunks ? html`<div class="prog ${c.status === "done" ? "ok" : ""}"><i style="width:${p}%"></i></div>
      <div class="small muted mono" style="margin-top:3px">${c.done_chunks}/${c.total_chunks} chunks</div>` : ""}</div>
    <span class="muted" style="transform:rotate(${isOpen ? 90 : 0}deg);transition:transform .15s">${I.right}</span>
  </div>
  ${isOpen ? detail(c) : ""}`;
}

function detail(c) {
  const failed = c.failed_chunks || [];
  const unmatched = Object.entries(c.unmatched || {});
  const blocked = Object.entries(c.blocked || {});
  const d = doubled[c.label];
  return html`<div class="ch-detail" data-detail="${c.label}">
    ${c.has_audio ? html`<audio controls preload="none" style="width:100%" src="/api/narration/audio?label=${encodeURIComponent(c.label)}"></audio>` : ""}
    <div class="row">
      <label class="think"><button class="switch ${c.accepted ? "on" : ""}" data-accept="${c.label}" aria-label="Finished"></button>
        <span>Finished <span class="n">· excluded from Generate all, QC findings and bulk regeneration. Reversible.</span></span></label>
      <span class="spacer"></span>
      <button class="btn sm" data-ro-ok data-script="${c.label}">Open script</button>
      <button class="btn sm" data-ro-ok data-doubled="${c.label}" ${c.done_chunks ? "" : "disabled"} title="Find clips that say their text twice">Check doubled</button>
      <button class="btn sm primary" data-generate="${c.label}" ${notReady(c) ? "disabled" : ""}
        title="${notReady(c) ? (c.status === "tts_unreachable" ? "Start the TTS server first" : "Run scene chunking for this chapter first (Step 2)") : ""}">${c.status === "done" || c.status === "partial" ? "Regenerate" : "Generate"} chapter</button>
    </div>
    ${failed.length ? html`<div class="qc-sec"><div class="row" style="margin-bottom:4px"><b>Failed lines</b><span class="tag warn">${failed.length}</span></div>
      ${failed.map(f => html`<div class="qc-row"><b>#${f.index}</b><span>${f.error || "unknown error"}</span></div>`)}
      <div class="small muted" style="margin-top:6px">Generate again to retry them; everything already rendered is kept.</div></div>` : ""}
    ${unmatched.length ? html`<div class="qc-sec"><div class="row" style="margin-bottom:4px"><b>Speakers with no voice</b><span class="tag warn">${skippedLines(c)} lines skipped</span></div>
      ${unmatched.map(([s, n]) => html`<div class="qc-row"><b>${s}</b><span>${n} line${n === 1 ? "" : "s"}</span></div>`)}</div>` : ""}
    ${blocked.length ? html`<div class="qc-sec"><b>Blocked characters</b>${blocked.map(([who, why]) => html`<div class="qc-row"><b>${who}</b><span>${why}</span></div>`)}</div>` : ""}
    ${d ? html`<div class="qc-sec">${d.flagged.length
      ? html`<b>${d.flagged.length} clip${d.flagged.length === 1 ? "" : "s"} look doubled</b> <span class="small muted">(${d.checked} short clips checked) -- regenerate them by hand if they sound wrong</span>
         ${d.flagged.map(f => html`<div class="qc-row"><b>#${f.index}</b><span style="flex:1">${f.text}</span><span class="small muted mono">${f.seconds}s vs ${f.expected_seconds}s</span></div>`)}`
      : html`<span class="small">No doubled clips found (${d.checked} short clips checked of ${d.total_units}).</span>`}</div>` : ""}
  </div>`;
}

// -- actions ----------------------------------------------------------------
async function run(path, body, kind, label) {
  try {
    const payload = await start(path, body, kind, label);
    return payload;
  } catch (e) {
    toast(e.message);
    log(`${label || kind}: ${e.message}`, "err");
    return null;
  }
}

document.addEventListener("click", async e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const t = e.target;
  const hit = sel => t.closest(sel);
  let b;
  if ((b = hit("[data-filter]"))) { filter = b.dataset.filter; draw(); return; }
  if ((b = hit("[data-goto]"))) {
    // Open Step 2 on a given tab (it remembers its tab in localStorage).
    if (b.dataset.tab) { try { localStorage.setItem(`v2.${b.dataset.goto}.tab`, b.dataset.tab); } catch { /* private window */ } }
    location.hash = `#/${b.dataset.goto}`;
    return;
  }
  if (hit("#qc-toggle")) { qc.expanded = !qc.expanded; draw(); return; }
  if ((b = hit("[data-play]"))) {
    e.stopPropagation();
    open.add(b.dataset.play);
    draw();
    root.querySelector(`[data-detail="${CSS.escape(b.dataset.play)}"] audio`)?.play();
    return;
  }
  if (hit("#gen-all")) {
    hit("#gen-all").disabled = true;
    await run("/api/narration/generate-all", {}, "narration_batch", "Narrating every chapter");
    return;
  }
  if (hit("#qc-run")) {
    hit("#qc-run").disabled = true;
    await run("/api/narration/qc-pass", {}, "qc_pass");   // the report arrives through "job-done"
    draw();
    return;
  }
  if (hit("#qc-regen")) {
    hit("#qc-regen").disabled = true;
    await run("/api/narration/generate-chapters", { labels: dirtyLabels() }, "narration_batch", `Regenerating ${dirtyLabels().length} chapters`);
    return;
  }
  if (hit("#qc-repair-endings")) {
    const labels = JSON.parse(hit("#qc-repair-endings").dataset.labels || "[]");
    hit("#qc-repair-endings").disabled = true;
    await run("/api/narration/repair-endings", { labels }, "repair_endings", `Repairing clip endings in ${labels.length} chapter${labels.length === 1 ? "" : "s"}`);
    return;
  }
  if (hit("#orphans")) {
    hit("#orphans").disabled = true;
    await run("/api/narration/resolve-orphan-speakers", {}, "orphan_speakers");
    return;
  }
  if ((b = hit("[data-rechunk]"))) {
    const label = b.dataset.rechunk;
    if (!(await confirmRechunk(label, "Its current script is deleted and regenerated on the next scene-chunking run. That is what recovers the missing text -- re-rendering cannot, because the words are not in the script."))) return;
    try {
      await api("/api/chunking/reset-chapter", { json: { label } });
      b.textContent = "queued for re-chunk";
      b.disabled = true;
      log(`Chapter ${label}: chunking reset -- run scene chunking in Step 2 to regenerate it`, "warn");
    } catch (err) { toast(err.message); }
    return;
  }
  if ((b = hit("[data-accept]"))) {
    const c = chapters.find(x => x.label === b.dataset.accept);
    b.disabled = true;
    try {
      await api("/api/narration/accept-chapter", { json: { label: c.label, accepted: !c.accepted } });
      await refresh();
      loadSummary();
    } catch (err) { toast(err.message); b.disabled = false; }
    return;
  }
  if ((b = hit("[data-script]"))) { showScript(b.dataset.script); return; }
  if ((b = hit("[data-doubled]"))) {
    const label = b.dataset.doubled;
    b.disabled = true;
    b.textContent = "Checking…";
    try {
      doubled[label] = await api(`/api/narration/doubled?label=${encodeURIComponent(label)}`);
      draw();
    } catch (err) { toast(err.message); b.disabled = false; b.textContent = "Check doubled"; }
    return;
  }
  if ((b = hit("[data-generate]"))) {
    b.disabled = true;
    await run("/api/narration/generate", { label: b.dataset.generate }, "narration", `Narrating chapter ${b.dataset.generate}`);
    return;
  }
  if ((b = hit("[data-chapter]")) && !hit("button, audio, a")) {
    const label = b.dataset.chapter;
    open.has(label) ? open.delete(label) : open.add(label);
    draw();
  }
});

// Live progress during a long batch: update the one chapter that finished
// instead of re-reading the whole book's status after every chapter.
on("job-event", ({ event }) => {
  if (!root?.isConnected || event.phase !== "chapter_complete" || !event.label) return;
  const c = chapters.find(x => x.label === event.label);
  if (!c) return;
  Object.assign(c, {
    status: event.chapter_status ?? c.status, done_chunks: event.done_chunks ?? c.done_chunks,
    total_chunks: event.total_chunks ?? c.total_chunks, has_audio: true,
  });
  draw();
});
// Another project or backend has its own last pass (each saves one): the one
// on screen belonged to the previous.
on("project", () => { qc = null; });
on("backend", () => { qc = null; });
on("job-done", ({ kind, payload }) => {
  // Kept even while another step is showing, and taken from ANY QC job --
  // one re-attached after a reload included, not just the button's own.
  if (kind === "qc_pass" && payload?.result) {
    qc = { ...payload.result, when: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }), expanded: false };
    if (root?.isConnected) draw();
  }
  // The repair changed what the last QC pass reported: its findings become
  // the clips it could not fix, and the counts are redone (they stayed at
  // "31 with problems" after a repair that fixed 336 of 343). A cancelled
  // repair leaves the report alone; a new pass re-checks.
  if (kind === "repair_endings" && payload?.result) {
    const r = payload.result;
    if (qc && !r.cancelled) {
      for (const ch of qc.chapters) {
        const old = ch.problems.find(p => p.check === "clip_endings");
        ch.problems = ch.problems.filter(p => p.check !== "clip_endings");
        const kept = (r.kept || []).filter(k => k.label === ch.label);
        if (old && kept.length) ch.problems.push({ ...old, kept: true, count: kept.length, items: kept,
          detail: `${kept.length} clip(s) still end in noise on every seed tried` });
      }
      recountQc();
    }
    toast(`Clip endings: ${r.fixed} of ${r.found} fixed${r.kept?.length ? `, ${r.kept.length} still noisy` : ""}; ${r.rebuilt?.length || 0} chapter(s) rebuilt.`);
  }
  if (!root?.isConnected) return;
  if (["narration", "narration_batch", "orphan_speakers", "reassemble", "repair_endings"].includes(kind)) refresh();
});
on("summary", () => { if (root?.isConnected) draw(); });

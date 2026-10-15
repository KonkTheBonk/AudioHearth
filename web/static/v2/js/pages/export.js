// Step 6 -- Export: pacing, noise in pauses, export settings and one card
// per book. Same endpoints as the classic Step 6.

import { I, api, app, closeModal, confirmDialog, formatDuration, html, joinHtml, log, on, openModal, tip, toast } from "../core.js";
import { attach, start } from "../jobs.js";
import { loadSummary } from "../shell.js";

let root = null;
let data = null;        // /api/export/status
let pacing = null;      // /api/pacing
let noise = null;       // /api/narration/noise-report -> report
let showNoise = false;
const form = { destination: "", bitrate: null, speed: null, preview: null };

// The same set, order and wording as the classic modal. The last number is
// the slider's usual top; it stretches to fit a larger stored value, because
// a range input silently clamps -- opening and saving would cut the setting.
const PACING_FIELDS = [
  ["gap_paragraph_ms", "Paragraph break", "A new paragraph in the source text", 3000],
  ["gap_scene_break_ms", "Scene break", "A scene-break line in the source (***), which is never spoken", 4000],
  ["gap_narrator_switch_ms", "Narrator handoff", "Character to narrator, or back", 2000],
  ["gap_speaker_change_ms", "Speaker change", "A different character takes over", 2000],
  ["gap_same_speaker_ms", "Same speaker", "Same voice continuing", 1500],
  ["gap_trailing_off_ms", "Trailing off", "Previous line ended in an ellipsis", 2000],
  ["gap_interrupted_ms", "Interrupted", "Previous line was cut off mid-word (em dash)", 1000],
  ["trim_lead_ms", "Trim: lead-in kept", "Silence left before speech starts", 500],
  ["trim_tail_ms", "Trim: tail kept", "Silence left after speech ends", 500],
  ["fade_ms", "Fade ramp", "Declick at each trimmed edge; not a crossfade", 100],
];
const BITRATES = ["32k", "64k", "96k", "128k"];

export async function render(container) {
  root = container;
  await refresh();
}

async function refresh() {
  const [status, pace, report] = await Promise.all([
    api("/api/export/status").catch(e => ({ error: e.message })),
    api("/api/pacing").catch(() => null),
    api("/api/narration/noise-report").catch(() => ({ report: null })),
  ]);
  data = status;
  pacing = pace;
  noise = report?.report || null;
  if (form.speed === null) form.speed = data.speed ?? 1;
  if (form.bitrate === null) form.bitrate = data.bitrate || "64k";
  draw();
}

const files = () => (data.volumes || []).flatMap(v => (v.chapter_files || []).map(c => ({
  ...c, text: data.volumes.length > 1 ? `Book ${v.volume}: ${c.title}` : c.title })));

function draw() {
  if (!root?.isConnected) return;
  if (data.error) {
    root.innerHTML = html`${head()}<div class="callout warn">${I.warn}<div class="body">${data.error}</div></div>`;
    return;
  }
  const seconds = (data.volumes || []).reduce((n, v) => n + (v.seconds || 0), 0);
  const range = data.speed_range || [0.5, 2];
  const chapterFiles = files();
  if (!form.preview && chapterFiles.length) form.preview = chapterFiles[0].label;
  root.innerHTML = html`${head()}
  <div class="grid-2" style="margin-bottom:16px">
    ${pacingCard()}
    ${noiseCard()}
  </div>
  <div class="card card-pad" style="margin-bottom:16px">
    <h3 style="margin-bottom:14px">Export settings ${tip("Speed is baked into the exported audio without changing pitch, and remembered per project and per audio backend. The rendered chapters are not changed.")}</h3>
    <div class="grid-3">
      <div class="field"><label>Export folder</label><input class="input mono" id="ex-dest" value="${form.destination}" placeholder="${data.default_dir || ""}" ${app.readOnly ? "readonly" : ""}></div>
      <div class="field"><label>Bitrate</label><div class="seg" id="ex-bitrate">${BITRATES.map(b =>
        html`<button data-ro-ok data-bitrate="${b}" class="${form.bitrate === b ? "on" : ""}">${b}</button>`)}</div></div>
      <div class="field"><label>Narration speed · <span class="mono" id="ex-speed-val">${Number(form.speed).toFixed(2)}×</span></label>
        <input type="range" class="range" id="ex-speed" min="${range[0]}" max="${range[1]}" step="0.05" value="${form.speed}">
        <div class="note" id="ex-speed-hint">${speedHint(seconds)}</div></div>
    </div>
    <div class="row" style="margin-top:16px;padding-top:14px;border-top:1px solid var(--border)">
      <span class="small muted">Preview the speed on</span>
      <select class="input" id="ex-preview-ch" style="width:280px" ${chapterFiles.length ? "" : "disabled"}>${chapterFiles.length
        ? chapterFiles.map(c => html`<option value="${c.label}" ${c.label === form.preview ? "selected" : ""}>${c.text}</option>`)
        : html`<option>no rendered chapters yet</option>`}</select>
      <audio id="ex-preview" controls preload="none" style="flex:1;min-width:260px;height:34px" ${chapterFiles.length ? html`src="/api/narration/audio?label=${encodeURIComponent(form.preview)}"` : ""}></audio>
    </div>
  </div>
  <div class="stack">${joinHtml((data.volumes || []).map(volumeCard), "") || html`<div class="card empty">Nothing to export yet -- no book loaded.</div>`}</div>`;
  applyPreviewSpeed();
}

const head = () => html`<div class="page-head"><div><div class="kicker">Step 6</div><h1>Export</h1>
  <p class="lede">Set the pacing, check the audio, and package each book.</p></div></div>`;

function speedHint(seconds) {
  const speed = Number(form.speed);
  if (speed === 1 || !seconds) return "Normal speed.";
  return `${formatDuration(seconds)} → ${formatDuration(seconds / speed)} at ${speed.toFixed(2)}×`;
}

function pacingCard() {
  const s = pacing?.settings;
  const line = !s ? "Couldn't load the pacing settings."
    : s.enabled ? html`<span class="tag ok">on</span> paragraph ${s.gap_paragraph_ms} ms · handoff ${s.gap_narrator_switch_ms} ms · speaker ${s.gap_speaker_change_ms} ms · trim ${s.trim_lead_ms}/${s.trim_tail_ms} ms`
    : html`<span class="tag">off</span> chapters assemble as a plain butt-splice`;
  return html`<div class="card card-pad">
    <div class="row" style="margin-bottom:6px"><h3>Pacing</h3>${tip("Each clip's TTS silence is trimmed and a deliberate gap is inserted, chosen by what changed between the two lines. Changing it only re-assembles chapters; nothing is re-rendered.")}</div>
    <div class="small muted row" style="gap:6px">${line}</div>
    <div class="row" style="margin-top:14px"><button class="btn" data-ro-ok id="pace-edit">Edit pacing &amp; pauses</button>
      <button class="btn" id="reassemble" title="Re-splice every chapter from its existing clips with the current pacing. Chapters marked finished are skipped.">Re-assemble chapters</button></div>
  </div>`;
}

function noiseCard() {
  const t = noise?.totals;
  const rows = (noise?.chapters || []).filter(c => c.noisy || c.gated).sort((a, b) => b.switches - a.switches);
  return html`<div class="card card-pad">
    <div class="row" style="margin-bottom:6px"><h3>Noise in pauses</h3>${tip("Some clips carry a faint noise bed, others are digital silence, and the switch between them is what the ear catches. Denoise silences the pauses of noisy clips only -- speech is untouched and the originals are kept.")}
      <span class="spacer"></span>${t ? html`<span class="tag ${t.noisy ? "warn" : "ok"}">${t.noisy} noisy clip${t.noisy === 1 ? "" : "s"}</span>` : ""}</div>
    <div class="small muted">${t ? html`${t.switches} clean/noisy switch${t.switches === 1 ? "" : "es"} across ${t.judged} judged clips${t.gated ? ` · ${t.gated} denoised` : ""} · last check ${noise.checked_at.replace("T", " ").slice(0, 16)}` : "Not checked yet."}</div>
    <div class="row" style="margin-top:14px">
      <button class="btn" id="noise-check">Check noise levels</button>
      <button class="btn primary" id="denoise" ${t?.noisy ? "" : "disabled"}>Denoise</button>
      <button class="btn ghost" id="denoise-restore" ${t?.gated ? "" : "disabled"}>Restore originals</button>
      ${rows.length ? html`<span class="spacer"></span><button class="btn sm ghost" data-ro-ok id="noise-toggle">${showNoise ? "Hide" : "Show"} ${rows.length} chapter${rows.length === 1 ? "" : "s"}</button>` : ""}
    </div>
    ${showNoise && rows.length ? html`<table class="t" style="margin-top:12px"><thead><tr><th>Chapter</th><th>Noisy / judged</th><th>Switches</th><th>Denoised</th><th>Worst pause</th></tr></thead>
      <tbody>${rows.map(c => html`<tr><td class="mono">${c.label}</td><td class="num-col">${c.noisy} / ${c.judged}</td><td class="num-col">${c.switches}</td>
        <td class="num-col">${c.gated}</td><td class="num-col">${c.worst_pause_db == null ? "–" : `${c.worst_pause_db} dB`}</td></tr>`)}</tbody></table>
      <div class="note">A pause louder than ${noise.noisy_pause_db} dBFS counts as noisy.</div>` : ""}
  </div>`;
}

function volumeCard(v) {
  const m = v.metadata || {};
  const exported = joinHtml([
    v.exported ? html`<span class="tag ok" title="${v.exported.path}">.m4b · ${(v.exported.bytes / 1e6).toFixed(0)} MB · ${new Date(v.exported.modified * 1000).toLocaleDateString()}</span>` : "",
    v.chapters_exported ? html`<span class="tag ok" title="${v.chapters_exported.path}">${v.chapters_exported.files} chapter files · ${(v.chapters_exported.bytes / 1e6).toFixed(0)} MB · ${new Date(v.chapters_exported.modified * 1000).toLocaleDateString()}</span>` : "",
  ], "") || html`<span class="tag">not exported</span>`;
  const field = (key, label, extra = "") => html`<div class="field"><label>${label}</label>
    <input class="input ${extra}" data-meta="${key}" data-volume="${v.volume}" value="${m[key] || ""}"
      placeholder="${key === "title" ? v.source_title || "" : ""}" ${app.readOnly ? "readonly" : ""}></div>`;
  return html`<div class="card card-pad">
    <div class="row" style="align-items:flex-start;gap:18px;flex-wrap:nowrap">
      <div style="display:flex;flex-direction:column;gap:8px;align-items:center;flex:none">
        ${v.cover ? html`<img src="/api/export/cover?volume=${v.volume}&t=${Date.now()}" alt="Cover of book ${v.volume}" style="width:96px;height:144px;object-fit:cover;border-radius:6px;box-shadow:0 6px 18px rgba(0,0,0,.4)">`
                  : html`<div class="cover none">no cover<br>found</div>`}
        <button class="btn sm" data-cover="${v.volume}">${v.cover ? "Replace" : "Add cover"}</button>
        <input type="file" accept="image/jpeg,image/png" data-cover-input="${v.volume}" hidden>
        <span class="small muted" style="text-align:center;max-width:110px">${v.cover_source || (v.cover ? "cover set" : "none in the source file")}</span>
      </div>
      <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:12px">
        <div class="row"><h3>Book ${v.volume}</h3><span class="small muted">${v.chapters} chapter${v.chapters === 1 ? "" : "s"} rendered · ${formatDuration(v.seconds)}</span><span class="spacer"></span>${exported}</div>
        <div class="meta-grid">${field("title", "Title")}${field("author", "Author")}${field("series", "Series")}${field("series_index", "Book #", "mono")}${field("year", "Year", "mono")}</div>
        <div class="markers">Chapter marks: ${v.titles.slice(0, 4).join(" · ")}${v.titles.length > 4 ? ` · … ${v.titles.length - 4} more` : ""}</div>
        <div class="row">
          <button class="btn primary" data-export="volume" data-volume="${v.volume}" ${v.chapters ? "" : "disabled"}>Export .m4b</button>
          <button class="btn" data-export="chapters" data-volume="${v.volume}" ${v.chapters ? "" : "disabled"} title="One .m4a per chapter in a folder, cut at the same marks the .m4b embeds.">One file per chapter</button>
          ${v.exported ? html`<a class="btn" data-ro-ok href="/api/export/download?volume=${v.volume}" download>⬇ Download .m4b</a>` : ""}
        </div>
      </div>
    </div>
  </div>`;
}

function applyPreviewSpeed() {
  const player = root?.querySelector("#ex-preview");
  if (!player) return;
  player.preservesPitch = player.mozPreservesPitch = player.webkitPreservesPitch = true;
  // Both: a new source resets playbackRate to defaultPlaybackRate.
  player.defaultPlaybackRate = player.playbackRate = Number(form.speed) || 1;
}

function pacingModal() {
  const s = pacing.settings, d = pacing.defaults;
  const el = openModal({
    title: html`Pacing &amp; pauses`, wide: true,
    lede: "Each clip's TTS silence is trimmed and a deliberate gap inserted, chosen by what changed between the two lines. Values are milliseconds. Re-assemble chapters to apply them to audio that already exists -- nothing is re-rendered.",
    body: html`<div class="card-row" style="margin-bottom:12px"><div><b>Apply pacing</b><div class="small muted">Off assembles a plain butt-splice: no trimming and no inserted gaps.</div></div>
        <button class="switch ${s.enabled ? "on" : ""}" data-ro-ok id="pace-on" aria-label="Apply pacing"></button></div>
      <div id="pace-fields" class="${s.enabled ? "" : "dimmed"}">${PACING_FIELDS.map(([key, label, help, max]) => html`
        <div class="pace"><div class="lb">${label}<small>${help}</small></div>
          <input type="range" class="range" min="0" max="${Math.max(max, s[key], d[key])}" step="10" value="${s[key]}" data-pace="${key}">
          <span class="v" data-pace-v="${key}">${s[key]} ms</span></div>`)}</div>
      <div class="note warn" id="pace-error"></div>`,
    footer: html`<button class="btn ghost" id="pace-defaults">Defaults</button><span class="spacer"></span>
      <button class="btn" data-close>Cancel</button><button class="btn primary" id="pace-save">Save</button>`,
  });
  el.addEventListener("input", e => {
    const r = e.target.closest("[data-pace]");
    if (r) el.querySelector(`[data-pace-v="${r.dataset.pace}"]`).textContent = `${r.value} ms`;
  });
  el.querySelector("#pace-on").addEventListener("click", e => {
    e.currentTarget.classList.toggle("on");
    el.querySelector("#pace-fields").classList.toggle("dimmed", !e.currentTarget.classList.contains("on"));
  });
  el.querySelector("#pace-defaults").addEventListener("click", () => {
    for (const r of el.querySelectorAll("[data-pace]")) {
      r.value = d[r.dataset.pace];
      el.querySelector(`[data-pace-v="${r.dataset.pace}"]`).textContent = `${r.value} ms`;
    }
    el.querySelector("#pace-on").classList.toggle("on", !!d.enabled);
    el.querySelector("#pace-fields").classList.toggle("dimmed", !d.enabled);
  });
  el.querySelector("#pace-save").addEventListener("click", async () => {
    const settings = { enabled: el.querySelector("#pace-on").classList.contains("on") };
    for (const r of el.querySelectorAll("[data-pace]")) settings[r.dataset.pace] = Number(r.value);
    try {
      await api("/api/pacing", { method: "PATCH", json: { settings } });
    } catch (e) {
      el.querySelector("#pace-error").textContent = e.message;
      return;
    }
    closeModal();
    log("Pacing saved. Re-assemble chapters to apply it to the audio that already exists.", "ok");
    pacing = await api("/api/pacing").catch(() => pacing);
    draw();
  });
}

async function job(path, body, kind, label, btn) {
  if (btn) btn.disabled = true;
  try {
    await start(path, body, kind, label);
  } catch (e) {
    toast(e.message);
    log(`${label}: ${e.message}`, "err");
    if (btn) btn.disabled = false;
  }
}

document.addEventListener("click", async e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const hit = sel => e.target.closest(sel);
  let b;
  if (hit("#pace-edit")) { if (pacing) pacingModal(); return; }
  if ((b = hit("#reassemble"))) { job("/api/narration/reassemble", {}, "reassemble", "Re-assembling chapters", b); return; }
  if ((b = hit("#noise-check"))) { job("/api/narration/noise-check", undefined, "noise_check", "Checking noise in pauses", b); return; }
  if ((b = hit("#denoise"))) {
    if (!(await confirmDialog({ title: "Denoise the pauses?", confirm: "Denoise",
      text: "Silences the pauses of every noisy clip and re-assembles those chapters.\n\nSpeech and clean clips are not touched, the originals are kept (Restore originals puts them back), and nothing is re-rendered." }))) return;
    job("/api/narration/denoise", undefined, "denoise", "Denoising pauses", b); return;
  }
  if ((b = hit("#denoise-restore"))) {
    if (!(await confirmDialog({ title: "Restore the original clips?", confirm: "Restore",
      text: "Puts every denoised clip's original back and re-assembles those chapters." }))) return;
    job("/api/narration/denoise/restore", undefined, "denoise", "Restoring original clips", b); return;
  }
  if (hit("#noise-toggle")) { showNoise = !showNoise; draw(); return; }
  if ((b = hit("[data-bitrate]"))) { form.bitrate = b.dataset.bitrate; draw(); return; }
  if ((b = hit("[data-cover]"))) { root.querySelector(`[data-cover-input="${b.dataset.cover}"]`).click(); return; }
  if ((b = hit("[data-export]"))) {
    // Blur first, so a field still being edited is saved before the encode reads it.
    if (document.activeElement?.dataset?.meta) { document.activeElement.blur(); await new Promise(r => setTimeout(r, 150)); }
    const chapters = b.dataset.export === "chapters";
    for (const x of root.querySelectorAll("[data-export]")) x.disabled = true;
    try {
      const { job_id, destination } = await api(`/api/export/${chapters ? "chapters" : "volume"}`, { json: {
        volume: Number(b.dataset.volume), destination: form.destination || null, bitrate: form.bitrate, speed: Number(form.speed) || 1,
      } });
      log(`Exporting book ${b.dataset.volume}${chapters ? " as one file per chapter" : ""} to ${destination}`);
      await attach(job_id, "export", `Exporting book ${b.dataset.volume}${chapters ? " (per chapter)" : ""}`);
    } catch (err) {
      toast(err.message);
      log(`Export failed: ${err.message}`, "err");
      for (const x of root.querySelectorAll("[data-export]")) x.disabled = false;
    }
  }
});

document.addEventListener("change", async e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const input = e.target.closest("[data-cover-input]");
  if (input?.files.length) {
    const body = new FormData();
    body.append("volume", input.dataset.coverInput);
    body.append("file", input.files[0]);
    try {
      await api("/api/export/cover", { method: "POST", body });
      await refresh();
      loadSummary();
    } catch (err) { toast(`Cover upload failed: ${err.message}`); }
    return;
  }
  if (e.target.id === "ex-preview-ch") {
    form.preview = e.target.value;
    const player = root.querySelector("#ex-preview");
    const playing = !player.paused;
    player.src = `/api/narration/audio?label=${encodeURIComponent(form.preview)}`;
    applyPreviewSpeed();
    if (playing) player.play();
  }
});

document.addEventListener("input", e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  if (e.target.id === "ex-speed") {
    form.speed = Number(e.target.value);
    root.querySelector("#ex-speed-val").textContent = `${form.speed.toFixed(2)}×`;
    root.querySelector("#ex-speed-hint").textContent = speedHint((data.volumes || []).reduce((n, v) => n + (v.seconds || 0), 0));
    applyPreviewSpeed();   // live, while it plays
  }
  if (e.target.id === "ex-dest") form.destination = e.target.value.trim();
});

// Some browsers reset the rate with the source; re-apply on load and play.
for (const ev of ["loadedmetadata", "play"]) {
  document.addEventListener(ev, e => { if (e.target.id === "ex-preview") applyPreviewSpeed(); }, true);
}

// Metadata saves when a field is left changed, one field at a time: a
// half-typed title is never written, and there is no Save button to forget.
document.addEventListener("change", async e => {
  const input = e.target.closest?.("[data-meta]");
  if (!input || !root?.contains(input) || app.readOnly) return;
  try {
    await api("/api/export/metadata", { method: "PATCH", json: { volume: Number(input.dataset.volume), [input.dataset.meta]: input.value } });
  } catch (err) {
    log(`Couldn't save ${input.dataset.meta}: ${err.message}`, "err");
  }
});

on("job-done", ({ kind }) => {
  if (root?.isConnected && ["export", "reassemble", "noise_check", "denoise"].includes(kind)) refresh();
});

// Step 3 -- Voices: each main character's own voice, the shared archetype
// voices for the supporting cast, and (Qwen only) the generic emotion pool.
// Same endpoints as the classic Step 3. A voice is a clip plus the fields it
// was made from: Qwen designs from an instruct at a temperature, Breeze from
// its design text at a cfg.

import { I, api, app, avatar, closeModal, html, joinHtml, log, on, openModal, tip, toast } from "../core.js";
import { clipPlayer } from "../clip_player.js";
import { attach, start } from "../jobs.js";
import { pickFolder } from "../shared.js";
import { loadSummary } from "../shell.js";

const SIMILARITY_DEFAULT = 0.7;
let root = null;
let tab = "main";
const st = {
  characters: [], statuses: [], archetypes: [], pool: [],
  selected: null,          // "c<index>" | "a<name>"
  query: "", threshold: SIMILARITY_DEFAULT, similarity: null,
  edits: {},               // key -> {text, seed, param, instruct}: unsaved fields survive redraws
  gains: {}, gainLimits: { min_db: -12, max_db: 12, step_db: 0.5 },   // voice volume, by name (lib/voice_gain.py)
  gainEdits: {},           // key -> dB not saved yet
};
const breeze = () => app.backend === "breeze";
const TABS = () => [["main", "Main cast voices"], ...(breeze() ? [] : [["pool", "Emotion pool"]]), ["arch", "Archetypes"]];

// One player for the page: starting a clip stops the last (see clip_player.js).
let playing = null;
const player = clipPlayer(() => { playing = null; draw(); });
function play(url, key) {
  if (playing === key) { player.stop(); playing = null; draw(); return; }
  playing = key;
  draw();
  player.play(url).catch(e => {
    if (playing === key) { playing = null; draw(); }
    toast(`Couldn't play it: ${e.message}`);
  });
}

export async function render(container) {
  root = container;
  try { tab = localStorage.getItem("v2.voices.tab") || tab; } catch { /* private window */ }
  if (!TABS().some(([id]) => id === tab)) tab = "main";
  await refresh();
}

async function refresh() {
  const [chars, neutral, arch, pool, gains] = await Promise.all([
    api("/api/characters").catch(() => ({ characters: [] })),
    api("/api/voices/neutral/status").catch(() => ({ statuses: [] })),
    api("/api/voices/archetypes/status").catch(() => ({ archetypes: [] })),
    breeze() ? null : api("/api/voices/pool/clips").catch(() => ({ clips: [] })),
    api("/api/voices/gains").catch(() => null),
  ]);
  if (gains) { st.gains = gains.gains || {}; st.gainLimits = gains; }
  st.characters = chars.characters || [];
  st.statuses = neutral.statuses || [];
  st.archetypes = arch.archetypes || [];
  st.pool = pool?.clips || [];
  draw();
}

function draw() {
  if (!root?.isConnected) return;
  const body = tab === "main" ? mainTab() : tab === "pool" ? poolTab() : archTab();
  root.innerHTML = html`
  <div class="page-head"><div><div class="kicker">Step 3</div><h1>Voices</h1>
    <p class="lede">${breeze() ? "Design each main character's Breeze voice from its description. A seed sounds different on each card, so the card is recorded with it."
      : "Generate each main character's neutral voice -- the acoustic identity every later step clones from."}</p></div></div>
  <div class="tabs">${TABS().map(([id, label]) => html`<button class="tab ${tab === id ? "on" : ""}" data-ro-ok data-vtab="${id}">${label}</button>`)}</div>
  ${body}`;
}

const prettyArch = name => name.replace(/^generic_/, "").replace(/_/g, " ");
// The similarity check names archetype voices by their registry path
// ("<book>/generic_voices/generic_young_male_2/neutral").
const voiceName = n => { const m = /\/generic_voices\/([^/]+)\//.exec(n); return m ? prettyArch(m[1]) : n; };

// -- shared voice editor ------------------------------------------------------
// Builds the fields for a character (key "c<index>") or an archetype ("a<name>").
function voiceOf(key) {
  if (key[0] === "c") {
    const i = Number(key.slice(1)), c = st.characters[i], s = st.statuses[i] || {};
    return { key, kind: "character", index: i, name: c.name, status: s, meta: s.metadata || {}, exists: !!s.exists,
      seedOwn: breeze() ? c.breeze?.seed : c.voice_seed, audio: `/api/voices/neutral/audio?character=${encodeURIComponent(c.name)}` };
  }
  const a = st.archetypes.find(x => x.name === key.slice(1));
  return { key, kind: "archetype", name: a.name, status: a.neutral || {}, meta: (a.neutral || {}).metadata || {}, exists: !!a.neutral?.exists,
    seedOwn: a.voice_seed, pack: a.emotion_pack, archetype: a, audio: `/api/voices/neutral/audio?character=${encodeURIComponent(a.name)}` };
}

function fieldValues(v) {
  const e = st.edits[v.key] || {};
  const paramDefault = breeze() ? (v.meta.cfg_scale ?? v.status.cfg_default ?? 4) : (v.meta.temperature ?? v.status.temperature_default ?? 0.72);
  return {
    text: e.text ?? v.meta.text ?? v.status.reference_text_default ?? "",
    seed: e.seed ?? (v.kind === "archetype" ? (v.seedOwn ?? "") : (v.meta.seed ?? "")),
    param: e.param ?? paramDefault,
    instruct: e.instruct ?? v.meta.instruct ?? v.status.instruct_preview ?? "",
  };
}

function seedNote(v, seed) {
  if (seed === "" || seed === null || seed === undefined) {
    return ["", v.kind === "archetype" && v.exists ? "Empty = a fresh random seed on Regenerate (the same seed always gives the same voice)." : "Empty = a seed is picked on generate."];
  }
  const n = Number(seed);
  const seedOf = o => (breeze() ? o.breeze?.seed : o.voice_seed);
  const clash = st.characters.filter((o, j) => !(v.kind === "character" && j === v.index) && seedOf(o) === n);
  if (clash.length) return ["warn", `Seed ${n} is also ${clash.map(o => o.name).join(", ")}'s voice -- the two would start from the same voice. You can proceed anyway.`];
  return ["", breeze() ? "A seed is a different voice on each card; the card is recorded with it." : "Same seed + same instruct = the same voice again."];
}

function inspector(key) {
  const v = voiceOf(key);
  const f = fieldValues(v);
  const [noteCls, note] = seedNote(v, f.seed);
  const p = breeze() ? { label: "Design cfg", min: 2, max: 8, step: 0.1, lo: "gentler", hi: "follows the design harder" }
                     : { label: "Temperature", min: 0.3, max: 1.2, step: 0.01, lo: "steadier", hi: "more varied" };
  const server = v.meta.server ? v.meta.server.replace(/^https?:\/\/[^:]+/, "") : "";
  const close = v.kind === "character" && st.similarity ? st.similarity.flagged.filter(x => x.a === v.name || x.b === v.name) : [];
  const enriched = v.status.is_enriched !== false;
  const ro = app.readOnly ? "readonly" : "";
  return html`<aside class="card inspector" data-insp="${key}">
    <div class="insp-head">${avatar(v.name, true)}<div style="flex:1;min-width:0"><h2>${v.kind === "archetype" ? prettyArch(v.name) : v.name}</h2>
      <div class="aliases">${v.kind === "archetype" ? html`shared archetype · ${v.archetype.sex} / ${v.archetype.age_bucket}` : "neutral reference voice"}</div></div>
      <button class="btn sm icon ghost" data-ro-ok id="vi-close" title="Close">✕</button></div>
    <div class="insp-sec"><h4>Current clip ${v.exists ? html`<span class="tag ok">ready</span>` : html`<span class="tag">none yet</span>`}</h4>
      ${v.exists ? html`<div class="row"><button class="play" data-ro-ok data-play="${key}">${playing === key ? I.pause : I.play}</button>
        <span class="tag mono">seed ${v.meta.seed ?? v.seedOwn ?? "?"}</span><span class="tag mono">${breeze() ? html`cfg ${v.meta.cfg_scale ?? "?"}` : html`temp ${v.meta.temperature ?? "?"}`}</span>
        ${server ? html`<span class="tag mono" title="${v.meta.server}">${server}</span>` : ""}</div>` : html`<div class="small muted">Set the fields below, then generate.</div>`}
      ${close.length ? html`<div class="note warn">Sounds like ${joinHtml(close.map(x => html`<b>${voiceName(x.a === v.name ? x.b : x.a)}</b> (${x.score.toFixed(2)})`), ", ")} -- at or above the ${st.similarity.threshold.toFixed(2)} threshold.</div>` : ""}
      ${v.pack ? html`<div class="row" style="margin-top:10px;gap:6px">${joinHtml((v.pack.clips || []).filter(c => c.exists).map(c =>
        html`<button class="chip-val" data-ro-ok data-play-emo="${c.emotion}">${playing === `${key}:${c.emotion}` ? "❚❚" : "▶"} ${c.emotion}</button>`), "") || html`<span class="small muted">no emotion pack yet</span>`}</div>` : ""}
    </div>
    ${v.exists ? gainSection(v) : ""}
    <div class="insp-sec"><h4>${breeze() ? "Voice design" : "Instruct"} ${tip(breeze() ? "What Breeze designs the voice from: written by Enrich (the design, plus any invented accent). Edits here apply to this voice's next generation only." : "The instruction Qwen3-TTS voice design reads, built by Enrich from pitch, traits and vocal trait. Edits here apply to this voice's next generation only.")}</h4>
      <textarea class="input" rows="4" data-vf="instruct" ${ro} placeholder="${!enriched ? (breeze() ? "No Breeze design yet -- run Enrich or Extend to Breeze (Step 2), or write one here" : "Not enriched yet -- enrich this character first (Step 2)") : ""}">${f.instruct}</textarea>
      <div class="note">One fixed sound -- conditions like “when angry” are ignored by every engine.</div></div>
    <div class="insp-sec"><h4>Reference text ${tip("What the clip says. Later stages clone from the clip AND this transcript, so for an uploaded clip it must match exactly.")}</h4>
      <textarea class="input" rows="3" data-vf="text" ${ro}>${f.text}</textarea></div>
    <div class="insp-sec"><h4>Generation</h4>
      <div class="field"><label>Seed</label><div class="seed-row"><input class="input" data-vf="seed" value="${f.seed}" placeholder="auto" inputmode="numeric" ${ro}></div>
        <div class="note ${noteCls}" id="vi-seed-note">${note}</div></div>
      <div class="field" style="margin-top:14px"><label>${p.label}</label>
        <div class="param"><input type="range" class="range" data-vf="param" min="${p.min}" max="${p.max}" step="${p.step}" value="${f.param}"><span class="val" id="vi-param">${f.param}</span></div>
        <div class="param-foot"><span>${p.min} ${p.lo}</span><span>${p.hi} ${p.max}</span></div>
        ${breeze() ? html`<div class="note">Temperature is fixed per Breeze server; cfg is the dial.</div>` : ""}</div>
      <div class="row" style="margin-top:16px">
        <button class="btn primary" id="vi-generate" ${enriched || (breeze() && f.instruct.trim()) ? "" : html`disabled title="Enrich this character first (Step 2)"`}>${v.exists ? "Regenerate" : "Generate"}</button>
        ${v.kind === "archetype" && v.pack ? html`<button class="btn" id="vi-pack" ${v.exists ? "" : html`disabled title="Generate the neutral voice first"`}>${v.pack.count ? "Regenerate" : "Generate"} emotion pack</button>` : ""}
        ${st.edits[key] ? html`<button class="btn ghost" data-ro-ok id="vi-reset">Reset fields</button>` : ""}</div>
      ${v.kind === "character" && v.exists && !breeze() ? html`<div class="note">Regenerating replaces the clip; its emotion pack will need redoing in Step 4.</div>` : ""}
    </div>
    ${v.kind === "character" ? html`<div class="insp-sec"><h4>Use your own clip</h4>
      <div class="file-drop"><input type="file" accept="audio/*" id="vi-file" style="flex:1;min-width:0"><button class="btn sm" id="vi-upload">Upload &amp; use</button></div>
      <div class="note">The reference text above must be its exact transcript -- cloning conditions on it. Overwrites the current clip.</div></div>
    <div class="insp-sec row"><button class="btn sm" id="vi-import" title="${breeze() ? "Adopt a finished Breeze voice (clip + transcript) from this project or another" : "Adopt a finished voice pack (neutral + 16 emotions) from this project or another"}">Import pack…</button></div>` : ""}
  </aside>`;
}

// The voice's volume: added to the levelling every clip gets, so a voice that
// carries its own room (reverb) can be brought up to the rest. Preview plays
// the clip levelled exactly as a chapter will level it.
const fmtDb = db => `${db > 0 ? "+" : ""}${Number(db).toFixed(1)} dB`;
function gainSection(v) {
  const saved = st.gains[v.name] || 0;
  const now = st.gainEdits[v.key] ?? saved;
  const L = st.gainLimits;
  return html`<div class="insp-sec"><h4>Volume ${tip("Raises or lowers this voice against the others. Every clip is levelled to the same loudness; a voice with heavy reverb or breath gets there partly with that, so its words end up quieter -- raise it here. Rendered clips are untouched.")}</h4>
    <div class="param"><input type="range" class="range" id="vi-gain" min="${L.min_db}" max="${L.max_db}" step="${L.step_db}" value="${now}" ${app.readOnly ? "disabled" : ""}><span class="val" id="vi-gain-val">${fmtDb(now)}</span></div>
    <div class="row" style="margin-top:8px"><button class="btn sm" data-ro-ok id="vi-gain-preview">${playing === `${v.key}:gain` ? "❚❚ Stop" : "▶ Preview at this volume"}</button>
      ${app.readOnly ? "" : html`<button class="btn sm ${now !== saved ? "primary" : ""}" id="vi-gain-save" ${now !== saved ? "" : "disabled"}>Save</button>`}</div>
    <div class="note">${saved ? `Saved at ${fmtDb(saved)}. ` : ""}Chapters take a change the next time they are assembled: the next Recording booth run rebuilds the ones with this voice, nothing is re-rendered.</div></div>`;
}

// Which card made a voice, short enough for a card footer: "nvidia0", or
// "worker amd0" for a worker's ("http://192.168.50.128:8700/s/breeze-tts-amd0"
// used to be printed whole and pushed the status tag out of the card).
function serverLabel(url) {
  const s = String(url || "");
  const viaWorker = /\/s\/([^/?#]+)/.exec(s);
  const service = viaWorker ? viaWorker[1] : (/^https?:\/\/([^:/]+)/.exec(s) || [])[1] || "";
  const card = (/-((?:nvidia|amd)\d+)$/.exec(service) || [])[1];
  if (card) return (viaWorker ? "worker " : "") + card;
  return s.replace(/^https?:\/\/[^:]+/, "");
}

// -- main cast ----------------------------------------------------------------
function mainTab() {
  const main = st.characters.map((c, i) => i).filter(i => st.characters[i].voice_mode !== "archetype")
    .sort((x, y) => (st.characters[y].name === "Narrator") - (st.characters[x].name === "Narrator") || x - y);
  const ready = main.filter(i => st.statuses[i]?.exists && !st.statuses[i]?.outdated).length;
  const missing = main.length - ready;
  const outdated = main.filter(i => st.statuses[i]?.outdated && !st.statuses[i]?.undone).length;
  const undone = main.filter(i => st.statuses[i]?.undone).map(i => st.characters[i].name);
  const q = st.query.toLowerCase();
  const shown = main.filter(i => { const c = st.characters[i]; return !q || c.name.toLowerCase().includes(q) || (c.aliases || []).some(a => a.toLowerCase().includes(q)); });
  const flaggedNames = new Set((st.similarity?.flagged || []).flatMap(x => [x.a, x.b]));
  const sel = st.selected?.[0] === "c" ? st.selected : null;
  const sim = st.similarity;
  return html`
  <div class="card card-pad" style="margin-bottom:16px"><div class="row">
    <div class="prog ok" style="width:180px"><i style="width:${main.length ? (ready / main.length) * 100 : 0}%"></i></div>
    <span class="small muted mono">${ready}/${main.length} ready</span><span class="spacer"></span>
    <div class="search" style="width:220px">${I.search}<input class="input" id="v-search" value="${st.query}" placeholder="Search voices"></div>
    <label class="think" title="Pairs at or above this CAMPPlus similarity are flagged as sounding alike">Threshold <input class="input mono" id="v-threshold" value="${st.threshold}"></label>
    <button class="btn" data-ro-ok id="v-similarity" ${ready < 2 ? html`disabled title="Generate at least two voices first"` : ""}>Check similarity</button>
    <button class="btn primary" id="v-gen-all" ${missing ? "" : html`disabled title="Every main-cast character already has a voice"`}>Generate ${missing || "all"} missing${outdated ? ` (${outdated} outdated)` : ""}</button>
  </div></div>
  ${undone.length ? html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body"><b>To make again after an undo: ${undone.join(", ")}.</b>
    The texts and seed went back, but the earlier clip was no longer kept. Generate it here, or import or upload it again; narration waits until then.</div></div>` : ""}
  ${outdated ? html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body"><b>${outdated} voice${outdated === 1 ? " was" : "s were"} made from an older Breeze design.</b>
    Generate redoes ${outdated === 1 ? "it" : "them"} from the current casting (run Enrich voice profiles on Step 2 first if a card says it is not enriched). Narration waits until none is left, so a book is never voiced by two generations of designs; the chapters with their lines are rendered again.</div></div>` : ""}
  ${sim ? (sim.flagged.length
    ? html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body"><b>${sim.flagged.length} pair${sim.flagged.length === 1 ? "" : "s"} sound alike</b> at or above ${sim.threshold.toFixed(2)}: ${joinHtml(sim.flagged.slice(0, 6).map(x => html`${voiceName(x.a)} ↔ ${voiceName(x.b)} (${x.score.toFixed(2)})`), ", ")}${sim.flagged.length > 6 ? ", …" : ""}. Regenerate one of each pair with a new seed.</div></div>`
    : html`<div class="callout info" style="margin-bottom:16px">${I.info}<div class="body">No similar voices at ${sim.threshold.toFixed(2)} (${sim.checked.length} clips compared).</div></div>`) : ""}
  <div class="split ${sel ? "with-detail" : ""}"><div class="voice-grid">${joinHtml(shown.map(i => {
    const c = st.characters[i], s = st.statuses[i] || {}, key = `c${i}`, m = s.metadata || {};
    return s.exists ? html`<div class="vcard ${sel === key ? "sel" : ""}" data-voice="${key}" tabindex="0" role="button">
        <div class="vtop">${avatar(c.name)}<div style="flex:1;min-width:0"><div class="nm">${c.name}</div><div class="ds">${c.sex || "?"} · ${c.age || "?"}</div></div></div>
        <div class="row" style="flex-wrap:nowrap"><button class="play" data-ro-ok data-play="${key}">${playing === key ? I.pause : I.play}</button>
          <span class="small muted" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${m.instruct || ""}</span></div>
        <div class="vfoot"><span class="mono">seed ${m.seed ?? "?"}</span>${m.server ? html`<span class="tag mono srv" title="${m.server}">${serverLabel(m.server)}</span>` : ""}${st.gains[c.name] ? html`<span class="tag mono" title="Volume">${fmtDb(st.gains[c.name])}</span>` : ""}<span class="spacer"></span>
          ${s.outdated ? html`<span class="tag warn" title="${s.undone ? "An undo restored its texts and seed, not the clip -- Generate makes it again" : "Made from an older Breeze design -- Generate redoes it"}">${s.undone ? "make again" : "older design"}</span>` : flaggedNames.has(c.name) ? html`<span class="tag warn">similar</span>` : html`<span class="tag ok">ready</span>`}</div></div>`
      : html`<div class="vcard missing ${sel === key ? "sel" : ""}" data-voice="${key}" tabindex="0" role="button">
        <div class="vtop">${avatar(c.name)}<div style="flex:1"><div class="nm">${c.name}</div><div class="ds">no voice yet${s.is_enriched === false ? " · not enriched" : ""}</div></div></div>
        <div class="small muted">Click to tune before generating</div></div>`;
  }), "") || html`<div class="empty">${main.length ? "No voices match." : "No main cast yet -- extract characters and apply the tiering in Step 2."}</div>`}</div>
  ${sel ? inspector(sel) : ""}</div>`;
}

// -- archetypes -----------------------------------------------------------------
function archTab() {
  const list = st.archetypes;
  const neutralMissing = list.filter(a => !a.neutral?.exists || a.neutral?.outdated).length;
  const packMissing = list.filter(a => a.emotion_pack && a.emotion_pack.count < a.emotion_pack.total).length;
  const sel = st.selected?.[0] === "a" ? st.selected : null;
  return html`
  <div class="card card-pad" style="margin-bottom:16px"><div class="row">
    <div><h3>Archetype voices ${tip("13 shared voices -- young, middle-aged and elderly, male and female, plus a child -- for the supporting cast. Each supporting character is matched to one by sex and age.")}</h3>
      <div class="small muted">${list.length} shared voices for the supporting cast${breeze() ? "" : ", each with its own emotion pack"}</div></div><span class="spacer"></span>
    <button class="btn" id="a-import" title="Copy another project's finished archetype voices (and shared emotion references) into this book">Import from another project</button>
    <button class="btn ${packMissing && !breeze() ? "" : "primary"}" id="a-gen-neutral" ${neutralMissing ? "" : "disabled"}>Generate ${neutralMissing || "all"} missing voices</button>
    ${breeze() ? "" : html`<button class="btn primary" id="a-gen-packs" ${packMissing ? "" : "disabled"}>Generate ${packMissing || "all"} missing packs</button>`}
  </div></div>
  <div class="split ${sel ? "with-detail" : ""}"><div class="voice-grid">${joinHtml(list.map(a => {
    const key = `a${a.name}`, ok = a.neutral?.exists;
    return html`<div class="vcard ${ok ? "" : "missing"} ${sel === key ? "sel" : ""}" data-voice="${key}" tabindex="0" role="button">
      <div class="vtop"><div style="flex:1;min-width:0"><div class="nm">${prettyArch(a.name)}</div><div class="ds">${a.sex} · ${a.age_bucket}</div></div></div>
      <div class="row" style="flex-wrap:nowrap">${ok ? html`<button class="play ghost" data-ro-ok data-play="${key}">${playing === key ? I.pause : I.play}</button>` : html`<span class="small muted">no voice yet</span>`}${a.neutral?.outdated ? html`<span class="tag warn" title="${a.neutral.undone ? "An undo restored its texts and seed, not the clip -- Generate makes it again" : "Made from an older Breeze design -- Generate redoes it"}">${a.neutral.undone ? "make again" : "older design"}</span>` : ""}<span class="spacer"></span>
        ${a.emotion_pack ? html`<div class="pips" title="emotion pack ${a.emotion_pack.count}/${a.emotion_pack.total}">${Array.from({ length: a.emotion_pack.total }, (_, k) => html`<i class="${k < a.emotion_pack.count ? "on" : ""}"></i>`)}</div>` : ""}</div>
    </div>`;
  }), "") || html`<div class="empty">No archetypes yet.</div>`}</div>
  ${sel ? inspector(sel) : ""}</div>`;
}

// -- emotion pool (Qwen) -----------------------------------------------------------
function poolTab() {
  const clips = st.pool;
  const missing = clips.filter(c => !c.exists).length;
  const groups = new Map();
  for (const c of clips) { if (!groups.has(c.identity)) groups.set(c.identity, []); groups.get(c.identity).push(c); }
  return html`
  <div class="card card-pad" style="margin-bottom:16px"><div class="row">
    <div><h3>Generic emotion pool ${tip("Two shared performers in every emotion. Step 4 converts them onto each main character's own voice. Not book-specific, so importing them from another project saves generating them again.")}</h3>
      <div class="small muted">${clips.length} clips · converted onto each main character in Step 4</div></div><span class="spacer"></span>
    <button class="btn" id="p-import">Import from another project</button>
    <button class="btn primary" id="p-gen-all" ${missing ? "" : "disabled"}>${missing ? `Generate ${missing} missing` : `All ${clips.length} generated`}</button>
  </div></div>
  ${joinHtml([...groups].map(([identity, list]) => html`<div class="card card-pad" style="margin-bottom:16px">
    <div class="row" style="margin-bottom:12px"><h3>${identity}</h3><span class="tag ${list.every(c => c.exists) ? "ok" : "warn"}">${list.filter(c => c.exists).length}/${list.length}</span></div>
    <div class="emo-grid">${list.map(c => html`<div class="emo" data-pool="${identity}|${c.emotion}" title="${c.exists ? "Click to play; right side to regenerate" : "Not generated yet"}">
      ${c.exists ? html`<span>${playing === `p:${identity}:${c.emotion}` ? "❚❚" : "▶"}</span>` : html`<span class="muted">·</span>`}${c.emotion}<span class="spacer"></span>
      <button class="btn sm ghost" data-pool-gen="${identity}|${c.emotion}" title="${c.exists ? "Regenerate" : "Generate"}">${c.exists ? "↻" : "＋"}</button></div>`)}</div>
  </div>`), "") || html`<div class="card empty">No pool clips listed.</div>`}`;
}

// -- actions ------------------------------------------------------------------------
async function job(path, body, kind, label, btn) {
  if (btn) btn.disabled = true;
  try {
    const payload = await start(path, body, kind, label);
    if (payload.status === "failed") toast(`${label}: ${payload.error}`);
    return payload;
  } catch (e) {
    toast(e.message);
    if (btn) btn.disabled = false;
    return null;
  }
}

async function poolImport(categories, title) {
  const chosen = await pickFolder({ title, hint: "Pick the project to copy from. Its voices folder is found automatically." });
  if (!chosen) return;
  let info;
  try { info = await api(`/api/voices/pool-source?path=${encodeURIComponent(chosen)}`); } catch (e) { toast(e.message); return; }
  // Say what is there before copying, and refuse a source without what this
  // button imports rather than starting a job that can only come back empty.
  const usable = info.books.filter(b => !categories || categories.some(c => (b.counts[c] || 0) > 0));
  if (!usable.length) { toast(`Nothing to import from ${chosen}.`); return; }
  const book = usable.length === 1 ? usable[0] : await new Promise(resolve => {
    const el = openModal({ title: "Which book?", lede: "That folder holds more than one book.",
      body: joinHtml(usable.map((b, k) => html`<button class="card-row" data-book="${k}" style="width:100%;text-align:left;cursor:pointer"><b>${b.book}</b><span class="small muted">${Object.entries(b.counts).map(([c, n]) => `${n} ${c.replace("_", " ")}`).join(", ")}</span></button>`), ""),
      footer: html`<button class="btn" data-close>Cancel</button>` });
    closeModal._pending = () => resolve(null);
    el.addEventListener("click", e => { const b = e.target.closest("[data-book]"); if (b) { closeModal._pending = null; closeModal(); resolve(usable[Number(b.dataset.book)]); } });
  });
  if (!book) return;
  const payload = await job("/api/voices/archetypes/import-pool", { root: info.root, book: book.book, categories }, "voice_import", title);
  if (payload?.status === "done") {
    const r = payload.result || {};
    log(r.failed?.length ? `Imported ${r.imported?.length || 0} packs; ${r.failed.length} failed -- see the console above.` : `Imported ${r.imported?.length || 0} packs.`, r.failed?.length ? "warn" : "ok");
  }
  await refresh();
}

// The folder picker shares the one modal, so browsing elsewhere reopens this
// with the chosen root rather than returning into it.
async function importPackModal(index, browseRoot = "") {
  const name = st.characters[index].name;
  let selected = null, data = null;
  const el = openModal({ title: html`Import a voice pack → ${name}`, wide: true, lede: "Loading…", body: html`<div id="pk-body"></div>`,
    footer: html`<button class="btn" id="pk-browse" data-ro-ok>${browseRoot ? "Another folder…" : "Another project…"}</button>${browseRoot ? html`<button class="btn ghost" data-ro-ok id="pk-here">This project</button>` : ""}<span class="spacer"></span><button class="btn" data-close>Cancel</button><button class="btn primary" id="pk-go" disabled>Import pack</button>` });
  const paint = () => {
    el.querySelector(".modal-h p").innerHTML = data.scope === "book"
      ? html`Packs in this project that no current cast member is using -- where a renamed character leaves its finished pack behind. Importing copies every clip under ${name}'s name and adopts the pack's seed.`
      : html`Packs found under ${data.root}.`;
    el.querySelector("#pk-body").innerHTML = joinHtml(data.packs.map((pk, k) => html`<button class="card-row" data-pack="${k}" style="width:100%;text-align:left;cursor:pointer;${selected === k ? "border-color:var(--accent)" : ""}">
        <div><b>${pk.name}</b>${pk.instruct ? html`<div class="small muted">${pk.instruct}</div>` : ""}${browseRoot ? html`<div class="small muted">${pk.book}</div>` : ""}</div>
        <div class="row" style="gap:6px"><span class="tag ${pk.complete ? "ok" : "warn"}">${pk.clips}/${pk.total}</span>${pk.seed != null ? html`<span class="tag mono">seed ${pk.seed}</span>` : ""}</div></button>`), "")
      || html`<div class="empty">No unused packs found${browseRoot ? " there" : " in this project"}.</div>`;
    el.querySelector("#pk-go").disabled = selected === null;
  };
  const load = async () => {
    try { data = await api(`/api/voices/packs/available${browseRoot ? `?path=${encodeURIComponent(browseRoot)}` : ""}`); }
    catch (e) { el.querySelector(".modal-h p").textContent = e.message; return; }
    selected = null; paint();
  };
  el.addEventListener("click", async e => {
    const pk = e.target.closest("[data-pack]");
    if (pk) { selected = Number(pk.dataset.pack); paint(); return; }
    if (e.target.closest("#pk-here")) { importPackModal(index); return; }
    if (e.target.closest("#pk-browse")) {
      const chosen = await pickFolder({ title: "Browse for voice packs", hint: "Pick a project; its voices folder is used automatically.", start: browseRoot || null });
      importPackModal(index, chosen ? (chosen.endsWith("/voices") ? chosen : `${chosen}/voices`) : browseRoot);
      return;
    }
    if (e.target.closest("#pk-go")) {
      const pack = data.packs[selected];
      closeModal();
      const payload = await job("/api/voices/packs/import", { index, root: pack.root, book: pack.book, category: pack.category, name: pack.name }, "voice_import", `Importing a pack for ${name}`);
      if (payload?.status === "done") log(`${name} adopted the ${pack.name} pack.`, "ok");
      await refresh(); loadSummary();
    }
  });
  await load();
}

async function generate(key, btn) {
  const v = voiceOf(key), f = fieldValues(v);
  const paramKey = breeze() ? "cfg_scale" : "temperature";
  const num = x => (x === "" || x === null || x === undefined ? undefined : Number(x));
  btn.disabled = true;
  btn.textContent = "Generating…";
  const payload = v.kind === "character"
    ? await job("/api/voices/neutral/generate", { index: v.index, text: f.text || undefined, seed: num(f.seed), [paramKey]: num(f.param), instruct: f.instruct || undefined }, "voice_gen", `${v.exists ? "Regenerating" : "Generating"} ${v.name}`)
    : await job("/api/voices/archetypes/generate", { name: v.name, stage: "neutral", seed: num(f.seed), text: f.text || undefined, [paramKey]: num(f.param), instruct: f.instruct || undefined }, "archetype_single", `${v.exists ? "Regenerating" : "Generating"} ${v.name}`);
  if (payload?.status === "done") { delete st.edits[key]; st.similarity = null; }
  await refresh(); loadSummary();
}

document.addEventListener("click", async e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const hit = sel => e.target.closest(sel);
  let b;
  if ((b = hit("[data-vtab]"))) { tab = b.dataset.vtab; st.selected = null; try { localStorage.setItem("v2.voices.tab", tab); } catch { /* */ } draw(); return; }
  if ((b = hit("[data-play]"))) { e.stopPropagation(); play(voiceOf(b.dataset.play).audio, b.dataset.play); return; }
  if (hit("#vi-gain-preview")) {
    const v = voiceOf(st.selected), db = st.gainEdits[v.key] ?? st.gains[v.name] ?? 0;
    play(`/api/voices/gain/preview?character=${encodeURIComponent(v.name)}&gain_db=${db}`, `${v.key}:gain`);
    return;
  }
  if (hit("#vi-gain-save")) {
    const v = voiceOf(st.selected), db = Number(st.gainEdits[v.key] ?? 0);
    try {
      const r = await api("/api/voices/gain", { json: { character: v.name, gain_db: db } });
      if (r.gain_db) st.gains[v.name] = r.gain_db; else delete st.gains[v.name];
      delete st.gainEdits[v.key];
      log(`${v.name}: volume ${fmtDb(r.gain_db)}. Chapters with this voice take it on their next assembly.`, "ok");
      draw();
    } catch (err) { toast(err.message); }
    return;
  }
  if ((b = hit("[data-play-emo]"))) {
    const v = voiceOf(st.selected);
    play(`/api/voice-samples/audio?character=${encodeURIComponent(v.name)}&emotion=${encodeURIComponent(b.dataset.playEmo)}`, `${st.selected}:${b.dataset.playEmo}`);
    return;
  }
  if ((b = hit("[data-pool-gen]"))) {
    e.stopPropagation();
    const [identity, emotion] = b.dataset.poolGen.split("|");
    await job("/api/voices/pool/generate", { identity, emotion }, "pool_clip", `Generating ${identity} · ${emotion}`, b);
    await refresh();
    return;
  }
  if ((b = hit("[data-pool]"))) {
    const [identity, emotion] = b.dataset.pool.split("|");
    if (st.pool.find(c => c.identity === identity && c.emotion === emotion)?.exists) {
      play(`/api/voices/pool/audio?identity=${encodeURIComponent(identity)}&emotion=${encodeURIComponent(emotion)}`, `p:${identity}:${emotion}`);
    }
    return;
  }
  if ((b = hit("[data-voice]"))) { st.selected = st.selected === b.dataset.voice ? null : b.dataset.voice; draw(); return; }
  if (hit("#vi-close")) { st.selected = null; draw(); return; }
  if (hit("#vi-reset")) { delete st.edits[st.selected]; draw(); return; }
  if ((b = hit("#vi-generate"))) { generate(st.selected, b); return; }
  if ((b = hit("#vi-pack"))) {
    const v = voiceOf(st.selected);
    await job("/api/voices/archetypes/generate", { name: v.name, stage: "emotion_pack" }, "archetype_single", `Emotion pack for ${v.name}`, b);
    await refresh();
    return;
  }
  if ((b = hit("#vi-upload"))) {
    const v = voiceOf(st.selected), f = fieldValues(v), file = root.querySelector("#vi-file").files[0];
    if (!file) { toast("Choose an audio file first."); return; }
    if (!f.text.trim()) { toast("The reference text is required -- it must be the clip's exact transcript."); return; }
    const form = new FormData();
    form.append("index", v.index);
    form.append("reference_text", f.text.trim());
    if (f.seed !== "") form.append("seed", f.seed);
    form.append("file", file);
    b.disabled = true;
    try {
      const { job_id } = await api("/api/voices/neutral/upload", { method: "POST", body: form });
      await attach(job_id, "voice_gen", `Uploading a clip for ${v.name}`);
      delete st.edits[st.selected]; st.similarity = null;
    } catch (err) { toast(err.message); }
    await refresh(); loadSummary();
    return;
  }
  if (hit("#vi-import")) { importPackModal(voiceOf(st.selected).index); return; }
  if ((b = hit("#v-similarity"))) {
    b.disabled = true; b.textContent = "Checking…";
    try { st.similarity = await api("/api/voices/neutral/similarity", { json: { threshold: Number(st.threshold) || SIMILARITY_DEFAULT } }); }
    catch (err) { toast(err.message); }
    draw();
    return;
  }
  if ((b = hit("#v-gen-all"))) { await job("/api/voices/neutral/generate-all", undefined, "voice_gen_batch", "Generating every missing voice", b); st.similarity = null; await refresh(); loadSummary(); return; }
  if ((b = hit("#a-gen-neutral"))) { await job("/api/voices/archetypes/generate-all", { stage: "neutral" }, "archetype_pool_batch", "Generating archetype voices", b); await refresh(); return; }
  if ((b = hit("#a-gen-packs"))) { await job("/api/voices/archetypes/generate-all", { stage: "emotion_pack" }, "archetype_pool_batch", "Generating archetype emotion packs", b); await refresh(); return; }
  if ((b = hit("#p-gen-all"))) { await job("/api/voices/pool/generate-all", undefined, "pool_clip_batch", "Generating the emotion pool", b); await refresh(); return; }
  if (hit("#a-import")) { poolImport(null, "Import the archetype pool"); return; }
  if (hit("#p-import")) { poolImport(["emotion_references"], "Import the generic emotion pool"); }
});

document.addEventListener("keydown", e => {
  const card = e.target.closest?.("[data-voice]");
  if (card && root?.contains(card) && e.target === card && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); card.click(); }
});

document.addEventListener("input", e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  if (e.target.id === "v-search") {
    st.query = e.target.value;
    const caret = e.target.selectionStart;
    draw();
    const s = root.querySelector("#v-search"); s.focus(); s.setSelectionRange(caret, caret);
    return;
  }
  if (e.target.id === "v-threshold") { st.threshold = e.target.value; return; }
  if (e.target.id === "vi-gain" && st.selected) {
    const v = voiceOf(st.selected), db = Number(e.target.value), saved = st.gains[v.name] || 0;
    st.gainEdits[v.key] = db;
    root.querySelector("#vi-gain-val").textContent = fmtDb(db);
    const save = root.querySelector("#vi-gain-save");
    if (save) { save.disabled = db === saved; save.classList.toggle("primary", db !== saved); }
    return;
  }
  const f = e.target.closest?.("[data-vf]");
  if (f && st.selected) {
    st.edits[st.selected] = { ...(st.edits[st.selected] || {}), [f.dataset.vf]: f.value };
    if (f.dataset.vf === "param") root.querySelector("#vi-param").textContent = f.value;
    if (f.dataset.vf === "seed") {
      const [cls, note] = seedNote(voiceOf(st.selected), f.value.trim());
      const el = root.querySelector("#vi-seed-note"); el.className = `note ${cls}`; el.textContent = note;
    }
    if (f.dataset.vf === "instruct" && breeze()) {
      const g = root.querySelector("#vi-generate");
      if (g && voiceOf(st.selected).status.is_enriched === false) g.disabled = !f.value.trim();
    }
  }
});

on("job-done", ({ kind }) => {
  if (root?.isConnected && ["voice_gen", "voice_gen_batch", "voice_import", "archetype_single", "archetype_pool_batch", "pool_clip", "pool_clip_batch", "enrich", "discard_voices"].includes(kind)) refresh();
});
on("backend", () => { if (root?.isConnected) { st.selected = null; render(root); } });

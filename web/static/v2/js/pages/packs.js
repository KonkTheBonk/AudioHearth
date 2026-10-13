// Step 4 -- Emotion packs (Qwen only): seed-vc converts the shared emotion
// pool onto each main character's own voice. Same endpoints as the classic
// Step 4. A Breeze project never reaches this page (the step is greyed).

import { I, api, app, avatar, esc, on, tip, toast } from "../core.js";
import { clipPlayer } from "../clip_player.js";
import { start } from "../jobs.js";
import { loadSummary } from "../shell.js";

const CONSISTENCY_DEFAULT = 0.85;   // mirrors emotion_conversion.CONSISTENCY_THRESHOLD_DEFAULT
let root = null;
const st = { characters: [], statuses: [], pool: null, defaults: { v1: {}, v2: {} }, f0: null,
             open: new Set(), query: "", checks: {}, thresholds: {}, engine: {} };

// One player for the page (see clip_player.js).
let playing = null;
const player = clipPlayer(() => { playing = null; draw(); });
function play(name, emotion) {
  const key = `${name}:${emotion}`;
  if (playing === key) { player.stop(); playing = null; draw(); return; }
  playing = key;
  draw();
  player.play(`/api/voice-samples/audio?character=${encodeURIComponent(name)}&emotion=${encodeURIComponent(emotion)}`).catch(e => {
    if (playing === key) { playing = null; draw(); }
    toast(`Couldn't play it: ${e.message}`);
  });
}

export async function render(container) {
  root = container;
  await refresh();
}

async function refresh() {
  const [chars, packs, pool] = await Promise.all([
    api("/api/characters").catch(() => ({ characters: [] })),
    api("/api/emotion-pack/status").catch(e => ({ error: e.message })),
    api("/api/emotion-pack/pool-status").catch(() => null),
  ]);
  st.characters = chars.characters || [];
  st.statuses = packs.statuses || [];
  st.error = packs.error;
  st.pool = pool;
  if (packs.defaults) st.defaults = packs.defaults;
  if (packs.f0_available !== undefined) st.f0 = packs.f0_available;
  draw();
}

function draw() {
  if (!root?.isConnected) return;
  const head = `<div class="page-head"><div><div class="kicker">Step 4</div><h1>Emotion packs</h1>
    <p class="lede">Convert the shared emotion pool onto each main character's own voice with seed-vc.</p></div>
    <div class="head-actions"><button class="btn primary lg" id="pk-all">Generate missing packs</button></div></div>`;
  if (app.backend === "breeze") {
    root.innerHTML = `${head.replace('<button class="btn primary lg" id="pk-all">Generate missing packs</button>', "")}<div class="card empty">Breeze directs every line in free text, so it has no emotion packs. This step is skipped.</div>`;
    return;
  }
  if (st.error) { root.innerHTML = `${head}<div class="callout warn">${I.warn}<div class="body">${esc(st.error)}</div></div>`; return; }
  const main = st.characters.map((c, i) => i).filter(i => st.characters[i].voice_mode !== "archetype")
    .sort((x, y) => (st.characters[y].name === "Narrator") - (st.characters[x].name === "Narrator") || x - y);
  const full = main.filter(i => { const s = st.statuses[i]; return s && s.count >= s.total; }).length;
  const partial = main.filter(i => { const s = st.statuses[i]; return s && s.count > 0 && s.count < s.total; }).length;
  const missing = main.length - full;
  const d = st.defaults.v1 || {};
  const poolBlock = st.pool && !st.pool.ready;
  const q = st.query.toLowerCase();
  const shown = main.filter(i => { const c = st.characters[i]; return !q || c.name.toLowerCase().includes(q) || (c.aliases || []).some(a => a.toLowerCase().includes(q)); });
  root.innerHTML = head.replace('id="pk-all">', `id="pk-all" ${missing && !poolBlock ? "" : "disabled"}>`) + `
  ${poolBlock ? `<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body"><b>The shared emotion pool isn't ready.</b>
    Male missing: ${esc(st.pool.male.missing.join(", ") || "none")}; female missing: ${esc(st.pool.female.missing.join(", ") || "none")}. Generate it in Step 3 → Emotion pool first.</div>
    <button class="btn sm" data-ro-ok data-goto="voices">Open Step 3</button></div>` : ""}
  <div class="stats" style="margin-bottom:16px">
    <div class="stat"><div class="v">${full}<small>/${main.length}</small></div><div class="k">complete packs</div></div>
    <div class="stat"><div class="v">${partial}</div><div class="k">partial</div></div>
    <div class="stat"><div class="v">${missing}</div><div class="k">to generate</div></div>
    <div class="stat"><div class="v mono" style="font-size:15px;padding-top:6px">${esc(d.diffusion_steps ?? "?")} steps · cfg ${esc(d.inference_cfg_rate ?? "?")}</div>
      <div class="k">seed-vc v1 defaults · F0 ${d.f0_condition ? (d.auto_f0_adjust ? "on, pitch pinned" : "on, register free") : "off"}</div></div>
  </div>
  ${st.f0 === false && d.f0_condition ? `<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body">This seed-vc container was started without <code>SEEDVC_ENABLE_F0=1</code>, so the F0 settings will be rejected. Restart it with that variable set.</div></div>` : ""}
  <div class="card">
    <div class="card-head"><div class="search" style="flex:1">${I.search}<input class="input" id="pk-search" value="${esc(st.query)}" placeholder="Search by name or alias"></div></div>
    ${shown.map(i => row(i)).join("") || `<div class="empty">${main.length ? "No characters match." : "No main cast yet."}</div>`}
  </div>`;
}

function row(i) {
  const c = st.characters[i], s = st.statuses[i] || { count: 0, total: 16, clips: [] };
  const complete = s.count >= s.total, open = st.open.has(i);
  return `<div class="li" data-pkrow="${i}" style="grid-template-columns:36px minmax(0,1fr) 190px 60px auto;${open ? "background:var(--surface-2)" : ""}">
      ${avatar(c.name)}<div><div style="font-weight:600">${esc(c.name)}</div><div class="aliases">${s.count ? `${s.count} of ${s.total} emotions` : "no clips yet"}</div></div>
      <div class="pips">${Array.from({ length: s.total }, (_, k) => `<i class="${k < s.count ? "on" : ""}" title="${esc(s.clips?.[k]?.emotion || "")}"></i>`).join("")}</div>
      <div class="small mono muted">${s.count}/${s.total}</div>
      <div class="row" style="justify-content:flex-end"><button class="btn sm ${complete ? "" : "primary"}" data-pk-gen="${i}" data-force="${complete}">${complete ? "Regenerate all" : "Generate"}</button></div>
    </div>
    ${open ? detail(i, c, s) : ""}`;
}

function detail(i, c, s) {
  const chk = st.checks[i];
  return `<div class="ch-detail" style="padding-left:16px">
    <div class="row"><button class="btn sm" data-ro-ok data-pk-check="${i}">Check consistency</button>
      <label class="think">threshold <input class="input mono" data-pk-threshold="${i}" value="${st.thresholds[i] ?? CONSISTENCY_DEFAULT}"></label>
      ${tip("Scores every pair of this character's clips in CAMPPlus speaker space (the encoder seed-vc itself uses). A pair below the threshold risks sounding like someone other than the rest of the pack.")}
      ${chk ? (chk.flagged.length
        ? `<span class="tag warn">${chk.flagged.length} pair${chk.flagged.length === 1 ? "" : "s"} below ${chk.threshold.toFixed(2)}</span>`
        : `<span class="tag ok">consistent · ${chk.checked.length} clips</span>`) : ""}</div>
    ${chk?.flagged.length ? `<div class="qc-sec">${chk.flagged.map(p => `<div class="qc-row"><b>${esc(p.a)} / ${esc(p.b)}</b><span class="mono">${p.score.toFixed(3)}</span></div>`).join("")}
      <div class="note">Worst pairs first. Regenerate a flagged emotion, possibly with different seed-vc settings.</div></div>` : ""}
    <div style="display:flex;flex-direction:column;gap:6px">${(s.clips || []).map(clip => emotionRow(i, c, clip)).join("")}</div>
  </div>`;
}

const V1 = [["diffusion_steps", "steps", 1], ["inference_cfg_rate", "cfg", 0.01], ["length_adjust", "length", 0.01]];
const V2 = [["diffusion_steps", "steps", 1], ["similarity_cfg_rate", "sim cfg", 0.01], ["intelligibility_cfg_rate", "intel cfg", 0.01], ["length_adjust", "length", 0.01]];

function emotionRow(i, c, clip) {
  const key = `${i}:${clip.emotion}`;
  const playBtn = `<button class="play ${clip.exists ? "" : "ghost"}" data-ro-ok data-pk-play="${esc(c.name)}|${esc(clip.emotion)}" ${clip.exists ? "" : 'disabled style="opacity:.35"'} style="width:28px;height:28px">${playing === `${c.name}:${clip.emotion}` ? I.pause : I.play}</button>`;
  const head = `<div class="row" style="flex-wrap:nowrap">${playBtn}<b style="width:110px">${esc(clip.emotion)}</b><span class="tag ${clip.exists ? "ok" : "warn"}">${clip.exists ? "generated" : "no clip"}</span>`;
  if (clip.emotion === "neutral") return `<div class="qc-sec" style="padding:8px 12px">${head}<span class="small muted">a copy of the voice itself -- nothing to tune</span></div></div>`;
  const meta = clip.metadata || {};
  const version = st.engine[key] || meta.version || "v1";
  const defaults = (version === "v1" ? st.defaults.v1 : st.defaults.v2) || {};
  const stored = meta.version === version;   // recorded values only count for the same engine
  const val = k => (stored && meta[k] !== undefined ? meta[k] : defaults[k]);
  const f0Off = st.f0 === false;
  const fields = (version === "v1" ? V1 : V2).map(([k, label, step]) =>
    `<label class="think">${label} <input class="input mono" type="number" step="${step}" data-pk-field="${k}" value="${esc(val(k) ?? "")}" style="width:70px"></label>`).join("");
  const extras = version === "v2"
    ? `<label class="think"><input type="checkbox" class="cb" data-pk-field="convert_style" ${val("convert_style") ? "checked" : ""}> convert style</label>`
    : `<label class="think" title="${f0Off ? "Rejected: the container was started without SEEDVC_ENABLE_F0=1" : "Carry the source performance's pitch contour through conversion. Off collapses every emotion toward one register."}"><input type="checkbox" class="cb" data-pk-field="f0_condition" ${val("f0_condition") ? "checked" : ""} ${f0Off ? "disabled" : ""}> f0 condition</label>
       <label class="think" title="${f0Off ? "Rejected: the container was started without SEEDVC_ENABLE_F0=1" : "Pin the converted pitch to this character's register. Off is more expressive, but the character stops sounding like themselves when shouting."}"><input type="checkbox" class="cb" data-pk-field="auto_f0_adjust" ${val("auto_f0_adjust") ? "checked" : ""} ${f0Off ? "disabled" : ""}> auto f0 adjust</label>
       <label class="think" title="Semitones to transpose; only applied with f0 condition on">pitch <input class="input mono" type="number" step="1" data-pk-field="pitch_shift" value="${esc(stored && meta.pitch_shift !== undefined ? meta.pitch_shift : 0)}" style="width:56px" ${f0Off ? "disabled" : ""}></label>`;
  return `<div class="qc-sec" style="padding:8px 12px" data-pk-clip="${esc(key)}">${head}<span class="spacer"></span>
      <select class="input" data-pk-engine="${esc(key)}" style="width:70px"><option value="v1" ${version === "v1" ? "selected" : ""}>v1</option><option value="v2" ${version === "v2" ? "selected" : ""}>v2</option></select>
      <button class="btn sm primary" data-pk-clipgen="${esc(key)}">${clip.exists ? "Regenerate" : "Generate"}</button></div>
    <div class="row" style="gap:10px;margin-top:6px;padding-left:38px">${fields}${extras}</div></div>`;
}

async function job(path, body, kind, label, btn) {
  if (btn) btn.disabled = true;
  try {
    const payload = await start(path, body, kind, label);
    if (payload.status === "failed") toast(`${label}: ${payload.error}`);
  } catch (e) { toast(e.message); if (btn) btn.disabled = false; }
  await refresh();
  loadSummary();
}

document.addEventListener("click", async e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const hit = sel => e.target.closest(sel);
  let b;
  if ((b = hit("[data-goto]"))) { location.hash = `#/${b.dataset.goto}`; return; }
  if ((b = hit("#pk-all"))) { job("/api/emotion-pack/generate-all", undefined, "emotion_pack_batch", "Converting every missing pack", b); return; }
  if ((b = hit("[data-pk-play]"))) { const [n, emo] = b.dataset.pkPlay.split("|"); play(n, emo); return; }
  if ((b = hit("[data-pk-gen]"))) {
    const i = Number(b.dataset.pkGen);
    delete st.checks[i];    // the clips are about to change; a prior check would be stale
    st.open.add(i);
    job("/api/emotion-pack/generate", { index: i, force: b.dataset.force === "true" }, "emotion_pack", `Converting ${st.characters[i].name}'s pack`, b);
    return;
  }
  if ((b = hit("[data-pk-check]"))) {
    const i = Number(b.dataset.pkCheck);
    b.disabled = true; b.textContent = "Checking…";
    try { st.checks[i] = await api("/api/emotion-pack/check-consistency", { json: { index: i, threshold: Number(st.thresholds[i] ?? CONSISTENCY_DEFAULT) } }); }
    catch (err) { toast(err.message); }
    draw();
    return;
  }
  if ((b = hit("[data-pk-clipgen]"))) {
    const key = b.dataset.pkClipgen, [index, emotion] = [Number(key.split(":")[0]), key.split(":").slice(1).join(":")];
    const box = root.querySelector(`[data-pk-clip="${CSS.escape(key)}"]`);
    const body = { index, emotion, version: st.engine[key] || box.querySelector("[data-pk-engine]").value };
    box.querySelectorAll("[data-pk-field]").forEach(el => { if (!el.disabled) body[el.dataset.pkField] = el.type === "checkbox" ? el.checked : Number(el.value); });
    delete st.checks[index];
    job("/api/emotion-pack/generate-clip", body, "emotion_pack_clip", `Converting ${st.characters[index].name} · ${emotion}`, b);
    return;
  }
  if ((b = hit("[data-pkrow]")) && !hit("button, input, select")) {
    const i = Number(b.dataset.pkrow);
    st.open.has(i) ? st.open.delete(i) : st.open.add(i);
    draw();
  }
});

document.addEventListener("change", e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const sel = e.target.closest("[data-pk-engine]");
  if (sel) { st.engine[sel.dataset.pkEngine] = sel.value; draw(); }
});
document.addEventListener("input", e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  if (e.target.id === "pk-search") {
    st.query = e.target.value;
    const caret = e.target.selectionStart;
    draw();
    const s = root.querySelector("#pk-search"); s.focus(); s.setSelectionRange(caret, caret);
  }
  const t = e.target.closest("[data-pk-threshold]");
  if (t) st.thresholds[t.dataset.pkThreshold] = t.value;
});

on("job-done", ({ kind }) => {
  if (root?.isConnected && ["emotion_pack", "emotion_pack_batch", "emotion_pack_clip", "voice_gen", "voice_import"].includes(kind)) refresh();
});

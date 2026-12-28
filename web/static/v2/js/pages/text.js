// Step 2 -- Text processing. One step, several stages, each a tab:
// Cast (extract, enrich, review, merge), Script (scene chunking), Speakers,
// Tiering, Rewrites and Vocal events (Breeze only; after Rewrites, because the
// events are placed on the rewritten text). Same endpoints as the
// classic Step 2.

import { I, api, app, avatar, closeModal, confirmDialog, esc, html, joinHtml, log, on, openModal, raw, thinkingDefault, tip, toast } from "../core.js";
import { attach, start } from "../jobs.js";
import { reviewState } from "../rewrite_review.js";
import { confirmRechunk, showScript } from "../shared.js";
import { lineKey, lineResolutions, speakerRows } from "../speaker_rows.js";
import { loadSummary } from "../shell.js";

let root = null;
let tab = "cast";
const TABS = () => [
  ["cast", "Cast"], ["script", "Script"], ["speakers", "Speakers"], ["tiering", "Tiering"], ["rewrites", "Rewrites"],
  ...(app.backend === "breeze" ? [["vocal", "Vocal events"]] : []),
];
const BUILT = {};      // tab id -> {draw, refresh}; filled below

export async function render(container) {
  root = container;
  try { tab = localStorage.getItem("v2.text.tab") || tab; } catch { /* private window */ }
  if (!TABS().some(([id]) => id === tab)) tab = "cast";
  await (BUILT[tab]?.refresh || (() => {}))();
  draw();
}

function draw() {
  if (!root?.isConnected) return;
  const body = BUILT[tab].draw();
  root.innerHTML = html`
  <div class="page-head"><div><div class="kicker">Step 2</div><h1>Text processing</h1>
    <p class="lede">Find the cast, write the script, and get it ready for narration.</p></div>
    <div class="head-actions"><button class="btn danger" id="step-fresh" title="Delete this step's work for the book -- cast, notes, scripts -- and start it again">Start fresh…</button></div></div>
  ${breezeCallout()}
  <div class="tabs">${TABS().map(([id, label]) => html`<button class="tab ${tab === id ? "on" : ""}" data-ro-ok data-tab="${id}">${label}</button>`)}</div>
  ${body}`;
}


// -- Extend to Breeze ----------------------------------------------------------
// Text data made before Breeze lacks its fields: a design per character, a
// direction per script line. Only in Breeze mode, only while something is
// missing; extending writes those fields and nothing else.
let readiness = null;
function breezeCallout() {
  if (app.backend !== "breeze" || !readiness) return "";
  const cast = readiness.cast?.missing_design || 0, lines = readiness.scripts?.lines_missing || 0;
  if (!cast && !lines) return "";
  return html`<div class="callout accent" style="margin-bottom:16px">${I.info}<div class="body"><b>Breeze needs more.</b>
    ${cast ? `${cast} of ${readiness.cast.total} characters need a Breeze casting: no design yet, a design from before the current casting, or an age or sex that changed since. Their voices are redone on the Voices step. ` : ""}
    ${lines ? `${lines} of ${readiness.scripts.lines_total} script lines, in ${readiness.scripts.chapters_missing} chapters, have no direction of their own and narrate with a default one; extending gives each its own and changes no text or speaker. ` : ""}</div>
    ${cast ? html`<button class="btn sm" id="extend-cast">Cast for Breeze</button>` : ""}${lines ? html`<button class="btn sm" id="extend-scripts">Extend scripts</button>` : ""}</div>`;
}
async function loadReadiness() {
  readiness = app.backend === "breeze" ? await api("/api/breeze/readiness").catch(() => null) : null;
}

// =============================================================================
// Cast
// =============================================================================
const cast = {
  characters: [], stats: null, book: null,
  query: "", filter: "all", selected: null, checked: new Set(), closed: new Set(["supporting"]),
  drafts: {},            // index -> {field: value}: unsaved inspector edits survive redraws
  think: null, lastRun: null,
};

async function castRefresh() {
  const [chars, book, proposals] = await Promise.all([
    api("/api/characters").catch(() => ({ characters: [], stats: null })),
    api("/api/book/status").catch(() => null),
    api("/api/characters/proposals").catch(() => ({ proposals: [] })),
    loadReadiness(),
    api("/api/narrator").catch(() => null),
  ]).then(r => { cast.narrator = r[4]; return r; });
  cast.proposals = proposals.proposals || [];
  cast.characters = chars.characters || [];
  cast.stats = chars.stats;
  cast.book = book;
  if (cast.selected != null && !cast.characters[cast.selected]) cast.selected = null;
  cast.checked = new Set([...cast.checked].filter(i => cast.characters[i]));
  if (!cast.think) cast.think = { cook: thinkingDefault("cook", true), enrich: thinkingDefault("enrich", true) };
}

const isMain = c => c.voice_mode !== "archetype";
const enriched = c => c.pitch !== undefined && c.characteristics !== undefined;
// A Breeze design of the current casting version (older ones are cast again).
const hasBreeze = c => !!c.breeze?.design && (c.breeze.design_version || 1) >= (cast.stats?.breeze_design_version || 2);
const disagree = c => c.age_disagreement || c.sex_disagreement;
// Owns a voice (either backend's seed); clips alone are only known server-side.
const voiced = c => c.voice_seed != null || c.breeze?.seed != null;

// What the last extraction would have changed about established characters,
// had they not been frozen (lib/cast_proposals.py): Apply, Merge or Dismiss.
function proposalsCallout() {
  const open = cast.proposals || [];
  if (!open.length) return "";
  const row = p => {
    const text = p.kind === "narrator"
      ? html`<b>${p.name}</b>, read from the book: <span class="mono">${p.proposed.sex}, ${p.proposed.age}</span> -- ${p.proposed.voice_description}
         <span class="small muted">applying it casts the narrator again (Enrich), then Regenerate its voice on the Voices step</span>`
      : p.kind === "identity"
      ? html`<b>${p.name}</b>: ${p.field} <span class="mono">${p.current ?? "unknown"}</span> → <span class="mono">${p.proposed}</span>
         <span class="small muted">${app.backend === "breeze" ? "applying it casts the Breeze voice again" : "applying it redoes the voice profile"}</span>`
      : p.kind === "duplicate" ? html`${joinHtml(p.names.map(n => html`<b>${n}</b>`), " and ")} may be one person <span class="small muted">(${p.evidence || ""})</span>`
      : html`New <b>${p.name}</b> looks like established <b>${p.candidate}</b> <span class="small muted">(${p.evidence || ""})</span>`;
    const action = p.kind === "identity" || p.kind === "narrator" ? html`<button class="btn sm" data-prop-apply="${p.id}">Apply</button>`
      : html`<button class="btn sm" data-prop-merge="${p.id}" title="Opens Merge with both selected; the voiced one is kept unless you pick the other">Merge…</button>`;
    return html`<div class="row" style="gap:8px;margin-top:6px;flex-wrap:nowrap"><div style="flex:1;min-width:0">${text}</div>${action}
      <button class="btn sm ghost" data-prop-dismiss="${p.id}">Dismiss</button></div>`;
  };
  return html`<div class="callout info" style="margin-bottom:16px">${I.info}<div class="body"><b>${open.length} proposed change${open.length === 1 ? "" : "s"} to established characters.</b>
    Re-extraction never renames, merges, drops or re-casts a character already in the cast; this is what it would have done.
    ${open.map(row)}</div></div>`;
}

function castDraw() {
  const b = cast.book, chars = cast.characters, st = cast.stats || {};
  const a = b?.phase_a || [], aDone = a.filter(u => u.status === "done").length;
  const pb = b?.phase_b?.characters || [], bDone = pb.filter(x => x.status === "done").length;
  const extracted = a.length && aDone === a.length && b?.phase_b?.b1 === "done";
  const notEnriched = chars.filter(c => !(app.backend === "breeze" ? hasBreeze(c) : enriched(c))).length;
  // What THIS project's Enrich would redo: a Breeze project casts Breeze voices
  // and never touches the Qwen fields, so their staleness is no work for it
  // (seen: "2 to redo" that no Enrich run could clear).
  const stale = app.backend === "breeze"
    ? (st.breeze_to_cast || []).filter(i => chars[i] && hasBreeze(chars[i])).length
    : (st.stale_enrichment || []).length;
  const thinSet = new Set(st.thin_indices || []);
  return html`
  <div class="stages">
    ${stageCard("cook", "Extract characters",
      "Read every chapter for who speaks and who is described, cluster each character's aliases, and write one page per character. Resumes where it stopped.",
      "Extract characters", extracted ? html`<span class="tag ok">done · ${chars.length} characters</span>`
        : aDone ? html`<span class="tag accent">${aDone}/${a.length} chapters read${pb.length ? ` · ${bDone}/${pb.length} pages` : ""}</span>` : "",
      narratorLine(chars))}
    ${stageCard("enrich", "Enrich voice profiles",
      app.backend === "breeze" ? "Cast each character's Breeze voice: a design from who they are and how the text says they sound, set apart from the voices they could be confused with." : "Turn each description into Qwen's voice fields: age, pitch, traits.",
      "Enrich voice profiles", chars.length ? (notEnriched || stale ? html`${notEnriched ? html`<span class="tag accent">${notEnriched} not enriched</span>` : ""}${stale
        ? html`<span class="tag warn" title="${app.backend === "breeze" ? "Cast from an age or sex the identity no longer has" : "Enriched from an age or sex the identity no longer has, or an age the model ignored"}. Enrich redoes them.">${stale} to redo</span>` : ""}`
        : html`<span class="tag ok">all enriched</span>`) : "")}
  </div>
  ${cast.lastRun ? html`<div class="callout ${cast.lastRun.failed ? "warn" : "info"}" style="margin-bottom:16px">${cast.lastRun.failed ? I.warn : I.info}<div class="body">${cast.lastRun.text}</div>
    <button class="btn sm ghost" data-ro-ok id="lastrun-dismiss">Dismiss</button></div>` : ""}
  ${(b?.cast_issues || []).length ? html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body"><b>The cast and its notes disagree in ${b.cast_issues.length} way${b.cast_issues.length === 1 ? "" : "s"}.</b>
    This is leftover state from an earlier run, not something the model got wrong.<ul style="margin:6px 0 0 18px;padding:0">${b.cast_issues.map(i => html`<li>${i}</li>`)}</ul>
    ${(b.cast_orphans || []).map(page => html`<div class="row" style="gap:8px;margin-top:8px">
      <span class="small">Page <b>${page}</b> belongs to</span>
      <select class="input" data-fold-into="${page}" style="width:220px"><option value="">pick the character…</option>${chars.map(c => html`<option value="${c.name}">${c.name}</option>`)}</select>
      <button class="btn sm" data-fold="${page}" title="Its name becomes an alias of that character, its notes join that character's cluster, and the page is set aside (Characters/.merged), so the next extraction cannot bring it back.">Fold in</button></div>`)}</div></div>` : ""}
  ${proposalsCallout()}
  ${st.low_words_per_character || st.thin >= 5 ? html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body"><b>The cast looks suspicious.</b>
    ${st.low_words_per_character ? `Only ~${st.words_per_character} words per character (${(st.word_count || 0).toLocaleString()} words / ${st.total} characters) -- unusually many for this length. ` : ""}
    ${st.thin >= 5 ? `${st.thin} characters have almost no identifying information (no description, ≤1 alias, seen in ≤1 chapter).` : ""}</div>
    ${st.thin ? html`<button class="btn sm" data-ro-ok data-cfilter="thin">Show them</button>` : ""}</div>` : ""}
  ${(st.disagreements || []).length ? html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body"><b>${st.disagreements.length} character${st.disagreements.length === 1 ? "" : "s"}</b>
    with an age or sex that disagrees between chapters. Consolidation keeps the value seen most, not the best-evidenced one.</div>
    <button class="btn sm" id="agesex-open">Review</button></div>` : ""}
  ${chars.length ? castList(thinSet) : html`<div class="card empty">No cast yet -- run <b>Extract characters</b> once chapters are detected (Step 1).</div>`}`;
}

// Every stage card has the same shape (the approved design): what it does,
// then one footer row -- its thinking switch, and its button at the right.
function stageCard(key, title, desc, button, status, extra = "") {
  return html`<div class="card stage"><div class="row"><h3>${title}</h3>${status}</div><p>${desc}</p>${extra}
    <div class="stage-foot"><label class="think"><button class="switch ${cast.think[key] ? "on" : ""}" data-ro-ok data-think="${key}" aria-label="Thinking"></button>
      <span>Thinking</span></label>${tip("Lets the model reason before it answers. Off is faster, and was found more reliable for this kind of structured task; on can help a hard book.")}<span class="spacer"></span>
      <button class="btn ${key === "cook" ? "primary" : ""}" data-stage="${key}">${button}</button></div></div>`;
}

function castList(thinSet) {
  const q = cast.query.toLowerCase();
  const chars = cast.characters;
  const missing = c => !(app.backend === "breeze" ? hasBreeze(c) : enriched(c));
  const match = (c, i) => (!q || (c.name || "").toLowerCase().includes(q) || (c.aliases || []).some(a => a.toLowerCase().includes(q)))
    && (cast.filter === "all" || (cast.filter === "thin" && thinSet.has(i)) || (cast.filter === "agesex" && disagree(c)) || (cast.filter === "missing" && missing(c)));
  // Narrator first, then the file's own order: positions are identities
  // (names are not unique), so every control addresses a character by index.
  const order = chars.map((c, i) => i).sort((x, y) => isNarrator(chars[y]) - isNarrator(chars[x]) || x - y);
  const main = order.filter(i => isMain(chars[i])), sup = order.filter(i => !isMain(chars[i]));
  const chip = (key, label, n) => html`<button class="chip ${cast.filter === key ? "on" : ""}" data-ro-ok data-cfilter="${key}">${label} <span class="n">${n}</span></button>`;
  const row = i => {
    const c = chars[i];
    if (isNarrator(c)) return narratorRow(i, c);
    return html`<div class="li char-li ${cast.selected === i ? "sel" : ""}" data-char="${i}" tabindex="0" role="button" aria-label="${c.name}">
      <input type="checkbox" class="cb" data-check="${i}" ${cast.checked.has(i) ? "checked" : ""} aria-label="Select ${c.name}">
      ${avatar(c.name)}
      <div style="min-width:0"><div class="name-line">${c.name} ${disagree(c) ? html`<span class="tag warn">⚠ age/sex</span>` : ""} ${thinSet.has(i) ? html`<span class="tag">thin</span>` : ""}</div>
        <div class="aliases">${(c.aliases || []).filter(a => a !== c.name).slice(0, 5).join(", ") || "no aliases"}</div></div>
      <div class="chips hide-sm">${enriched(c) ? html`<span class="tag">qwen</span>` : ""}${hasBreeze(c) ? html`<span class="tag">breeze</span>` : ""}</div>
      <div class="small muted mono hide-sm" style="text-align:right">${(c.chapters_present || []).length} ch</div>
      <div class="small hide-sm" style="text-align:right">${isMain(c) ? html`<span class="tag accent">own voice</span>` : html`<span class="tag" title="${c.archetype || ""}">archetype</span>`}</div>
      <span class="muted">${I.right}</span></div>`;
  };
  const group = (key, label, list, total) => {
    const shown = list.filter(i => match(chars[i], i));
    return html`<div class="group-h ${cast.closed.has(key) ? "closed" : ""}" data-group="${key}">${label} <span class="mono muted">${shown.length}${shown.length !== total ? ` / ${total}` : ""}</span><span class="chev">${I.chev}</span></div>
      ${cast.closed.has(key) && !q && cast.filter === "all" ? "" : (shown.length ? shown.map(row) : html`<div class="empty">No matches</div>`)}`;
  };
  const sel = cast.selected != null ? cast.selected : null;
  return html`<div class="split ${sel != null ? "with-detail" : ""}">
    <div class="card" style="overflow:hidden">
      <div class="card-head" style="gap:12px">
        <div class="search" style="flex:1;min-width:200px">${I.search}<input class="input" id="char-search" value="${cast.query}" placeholder="Search by name or alias (e.g. “unknown”)"></div>
        <div class="chips">${chip("all", "All", chars.length)}${chip("thin", "Thin", thinSet.size)}${chip("agesex", "⚠ age/sex", chars.filter(disagree).length)}
          ${chip("missing", app.backend === "breeze" ? "No Breeze design" : "Not enriched", chars.filter(missing).length)}</div>
      </div>
      ${cast.checked.size ? html`<div class="sel-bar"><b>${cast.checked.size} selected</b><span class="spacer"></span>
        <button class="btn sm primary" id="merge-open" ${cast.checked.size < 2 ? html`disabled title="Select at least two"` : ""}>🔗 Merge into one character</button>
        <button class="btn sm ghost" data-ro-ok id="check-clear">Clear</button></div>` : ""}
      <div class="list-head char-li"><span></span><span></span><span>Character</span><span>Fields</span><span style="text-align:right">Seen in</span><span style="text-align:right">Voice</span><span></span></div>
      ${group("main", "Main cast", main, main.length)}
      ${group("supporting", "Supporting cast", sup, sup.length)}
    </div>
    ${sel != null ? inspector(sel) : ""}
  </div>`;
}

// Aliases: names the book also uses for this character -- notes and script
// lines under them are matched to it. One that another character also claims
// matches neither (it is ambiguous), so it is marked with who else has it.
const aliasKey = a => String(a || "").toLowerCase().replace(/[’']/g, "'").trim().replace(/\s+/g, " ");
function aliasList(i) {
  const d = cast.drafts[i] || {};
  return d.aliases ?? cast.characters[i].aliases ?? [];
}
function aliasEditor(i, d, ro) {
  const others = new Map();
  cast.characters.forEach((o, k) => {
    if (k === i) return;
    for (const a of [o.name, ...(o.aliases || [])]) if (a) others.set(aliasKey(a), o.name);
  });
  // A name you gave someone (a merge, Speakers) is theirs, whoever else has it.
  const given = c => new Set((c.claimed_aliases || []).map(aliasKey));
  const mine = given(cast.characters[i]);
  const chips = joinHtml(aliasList(i).map((a, k) => {
    const key = aliasKey(a), also = mine.has(key) ? "" : others.get(key);
    const owner = also && cast.characters.find((o, k) => k !== i && given(o).has(key))?.name;
    return html`<span class="tag ${also ? "warn" : ""}" title="${owner ? `You gave this name to ${owner}, so script lines under it are ${owner}'s` : also ? `${also} is also called this, so it names neither of them` : ""}">${a}${owner ? html` · means ${owner}` : also ? html` · also ${also}` : ""}${ro ? ""
      : html` <button class="alias-x" data-alias-remove="${k}" aria-label="Remove ${a}">×</button>`}</span>`;
  }), " ");
  return html`<div class="field" style="margin-top:10px"><label title="Other names the book uses for this character. Notes and script lines under these names are matched to it. An alias another character also has matches neither of them, unless you gave it to one by merging or in Speakers.">Aliases</label>
    <div class="row" style="gap:6px;flex-wrap:wrap">${chips || html`<span class="small muted">none</span>`}
      ${ro ? "" : html`<input class="input" id="alias-add" placeholder="Add an alias -- Enter" style="width:190px">`}</div></div>`;
}
function setAliases(i, aliases) {
  const original = cast.characters[i].aliases || [];
  cast.drafts[i] = cast.drafts[i] || {};
  if (JSON.stringify(aliases) === JSON.stringify(original)) delete cast.drafts[i].aliases;
  else cast.drafts[i].aliases = aliases;
  if (!Object.keys(cast.drafts[i]).length) delete cast.drafts[i];
  draw();
}

function inspector(i) {
  const c = cast.characters[i];
  const d = cast.drafts[i] || {};
  const val = f => d[f] ?? c[f] ?? "";
  const dirty = Object.keys(d).length > 0;
  const ro = app.readOnly ? "readonly" : "";
  const br = c.breeze || {}, inv = br.invented;
  const qwen = enriched(c) ? html`<dl class="kv"><dt>age</dt><dd>${c.age_number ?? ""} (${c.age_bucket ?? ""})${c.age_override
        ? html`<div class="small muted" title="Enrichment chose another age than the identity's">≠ identity: ${c.age_override}</div>` : ""}${(cast.stats?.stale_enrichment || []).includes(i)
        ? html`<div class="small" style="color:var(--warn)">Doesn't match the identity's age or sex -- ${app.backend === "breeze" ? "Enrich redoes it in a Qwen project" : "Enrich voice profiles redoes it"}.</div>` : ""}</dd>
      <dt>pitch</dt><dd>${c.pitch ?? ""}${c.pitch_source ? html` <span class="muted small">(${c.pitch_source})</span>` : ""}</dd>
      <dt>traits</dt><dd>${(c.characteristics || []).join(", ")}</dd><dt>vocal trait</dt><dd>${c.vocal_trait ?? "(none)"}</dd>
      <dt>seed</dt><dd class="mono">${c.voice_seed ?? "chosen when the voice is designed"}</dd></dl>`
    : html`<div class="small muted">Not resolved yet -- run Enrich.</div>`;
  const prof = br.profile || {};
  const breeze = br.design || c.accent ? html`<dl class="kv">${br.design && !hasBreeze(c)
        ? html`<dt></dt><dd class="small" style="color:var(--warn)">An older design -- Enrich voice profiles casts it again, and the Voices step redoes the voice.</dd>`
        : (cast.stats?.breeze_to_cast || []).includes(i) && br.design
        ? html`<dt></dt><dd class="small" style="color:var(--warn)">Cast from an age or sex the identity no longer has -- Enrich voice profiles casts it again.</dd>` : ""}
      <dt>accent</dt><dd>${prof.accent ? html`${prof.accent}${prof.accent_invented ? html` <span class="muted small">(invented to set them apart)</span>` : ""}` : c.accent ? c.accent : html`<span class="muted">(none in the text)</span>`}</dd>
      ${prof.age ? html`<dt>age</dt><dd>${prof.age} (${prof.age_bucket ?? ""})${prof.age_override ? html`<div class="small muted">≠ identity: ${prof.age_override}</div>` : ""}</dd>` : ""}
      ${prof.role ? html`<dt>role</dt><dd>${prof.role}</dd>` : ""}
      ${(prof.manner || []).length ? html`<dt>manner</dt><dd>${prof.manner.join(", ")}</dd>` : ""}
      <dt>design</dt><dd>${br.design ?? ""}</dd>
      ${inv ? html`<dt>invented</dt><dd>${[inv.accent, inv.texture].filter(Boolean).join("; ") || "(nothing)"}${(inv.among || []).length ? html` <span class="muted small">-- to tell apart from ${inv.among.slice(0, 5).join(", ")}${inv.among.length > 5 ? ` and ${inv.among.length - 5} more` : ""}</span>` : ""}</dd>
        ${inv.same_origin_as ? html`<dt>same origin as</dt><dd>${inv.same_origin_as}</dd>` : ""}<dt>design used</dt><dd>${inv.design ?? ""}</dd>` : ""}
      <dt>seed</dt><dd class="mono">${br.seed ?? "chosen when the voice is designed"}</dd></dl>`
    : html`<div class="small muted">No Breeze design yet -- run Enrich in a Breeze project.</div>`;
  const block = (backend, title, content) => html`<div class="insp-sec"><h4>${title}${app.backend === backend ? html` <span class="tag accent">active</span>` : ""}</h4>${content}</div>`;
  return html`<aside class="card inspector" data-insp="${i}">
    <div class="insp-head">${avatar(c.name, true)}<div style="flex:1;min-width:0"><h2>${c.name}</h2><div class="aliases">${(c.aliases || []).join(", ") || "no aliases"}</div></div>
      <button class="btn sm icon ghost" data-ro-ok id="insp-close" title="Close">✕</button></div>
    <div class="insp-sec"><div class="row" style="gap:6px">
      ${isNarrator(c) ? html`<span class="tag ok">Narrator · own voice</span>` : html`<span class="tag ${isMain(c) ? "accent" : ""}">${isMain(c) ? "Main · own voice" : html`Supporting · ${c.archetype || "archetype"}`}</span>
      <span class="tag">${(c.chapters_present || []).length} chapters</span>`}${disagree(c) ? html`<span class="tag warn">age/sex disagree</span>` : ""}</div></div>
    ${isNarrator(c) ? narratorSection(c) : ""}
    <div class="insp-sec"><h4>Identity</h4>
      <div class="grid-2" style="gap:10px"><div class="field"><label>Age</label><input class="input" data-draft="age" value="${val("age")}" ${ro}></div>
        <div class="field"><label>Sex</label><input class="input" data-draft="sex" value="${val("sex")}" ${ro}></div></div>
      ${disagree(c) ? html`<div class="note warn">Seen as ${[c.age_disagreement && `age ${(c.age_values || []).join(" / ")}`, c.sex_disagreement && `sex ${(c.sex_values || []).join(" / ")}`].filter(Boolean).join("; ")} across chapters.</div>` : ""}
      ${aliasEditor(i, d, ro)}
      <div class="field" style="margin-top:10px"><label>Voice description</label><textarea class="input" rows="3" data-draft="voice_description" ${ro}>${val("voice_description")}</textarea></div>
      <div class="field" style="margin-top:10px"><label>Character arc</label><textarea class="input" rows="3" data-draft="character_arc" ${ro}>${val("character_arc")}</textarea></div>
      <div class="small muted" style="margin-top:8px">Appears in: <span class="mono">${(c.chapters_present || []).join(", ") || "--"}</span></div>
    </div>
    ${block("qwen", "Qwen3-TTS + seed-vc", qwen)}
    ${block("breeze", "Breeze TTS 2", breeze)}
    <div class="insp-sec row"><button class="btn primary" id="insp-save" ${dirty ? "" : "disabled"}>Save changes</button>
      ${dirty ? html`<button class="btn ghost" data-ro-ok id="insp-discard">Discard</button>` : ""}<span class="spacer"></span>
      ${isMain(c) ? html`<button class="btn ghost" data-ro-ok data-goto="voices">Open voice →</button>` : ""}</div>
    ${c.voice_transfer ? html`<div class="insp-sec row"><span class="small" style="flex:1;color:var(--warn)">${c.voice_transfer.status === "failed"
        ? html`Copying ${c.voice_transfer.from}'s clips to this character failed: ${c.voice_transfer.error || ""}. The seed and design are already here; only the clips are missing.`
        : c.voice_transfer.retryable
        ? html`${c.voice_transfer.from}'s clips still need to be copied to this character. No job is running for this book; retry to finish the copy.`
        : html`${c.voice_transfer.from}'s clips are pending while a job is running for this book. Refresh when it finishes.`}</span>
      ${c.voice_transfer.retryable ? html`<button class="btn sm" id="insp-transfer-retry">Retry</button>` : ""}</div>` : ""}
    ${isNarrator(c) ? "" : html`<div class="insp-sec row"><span class="small muted" style="flex:1">${c.rederive_from_text
        ? "The next extraction re-derives this character's age, sex and description from the text, once. The name and voice stay."
        : "Frozen: extraction adds aliases and chapters but never changes the name, age, sex or voice."}</span>
      <button class="btn sm" id="insp-rederive" title="Unfreeze for the next extraction only">${c.rederive_from_text ? "Keep frozen" : "Re-derive from text"}</button></div>`}
  </aside>`;
}

// The Narrator treated as a character (lib/narrator_analysis.py): off by
// default, and off is exactly the fixed, neutral narrator of before.
const isNarrator = c => (c?.name || "").trim().toLowerCase() === "narrator";
const narratorSwitch = on => html`<button class="switch ${on ? "on" : ""}" data-narrator-toggle aria-label="Read the narrator from the book"></button>`;
// What the narrator is, in one line: the list's second line and the Extract card's.
function narratorMode(c) {
  const prof = cast.narrator?.profile;
  return !c?.treat_as_character ? "Fixed, neutral narrator" : prof ? prof.mode_text : "Read from the book -- not analysed yet";
}

function narratorRow(i, c) {
  const on = !!c.treat_as_character;
  return html`<div class="li char-li narrator-li ${cast.selected === i ? "sel" : ""}" data-char="${i}" tabindex="0" role="button" aria-label="${c.name}">
    <span></span>
    ${avatar(c.name)}
    <div style="min-width:0"><div class="name-line">${c.name}</div><div class="aliases">${narratorMode(c)}</div></div>
    <div class="row hide-sm" style="gap:8px;justify-content:flex-end">${on ? html`<button class="btn sm ghost" data-narrator-analyse title="Read the narration and decide the narrator, without a whole extraction">Analyse now</button>` : ""}
      <span class="small muted">Read from the book</span>${narratorSwitch(on)}</div>
    <div class="small muted mono hide-sm" style="text-align:right">every ch</div>
    <div class="small hide-sm" style="text-align:right"><span class="tag ok">narrator</span></div>
    <span class="muted">${I.right}</span></div>`;
}

// The Extract card's line: the switch changes what that job does and how long it takes.
function narratorLine(chars) {
  const c = chars.find(isNarrator);
  if (!c) return html`<div class="stage-note small muted">Narrator: fixed, neutral. Once characters are extracted you can have it read from the book -- any time before scene chunking.</div>`;
  return html`<div class="stage-note row small" style="gap:8px"><span><span class="muted">Narrator:</span> ${narratorMode(c)}${c.treat_as_character
      ? html` <span class="muted">-- extraction also reads how each part is narrated (a minute or two more)</span>` : ""}</span>
    <span class="spacer"></span><span class="muted">Read from the book</span>${narratorSwitch(!!c.treat_as_character)}</div>`;
}

function narratorSection(c) {
  const st = cast.narrator || {}, on = !!c.treat_as_character, prof = st.profile;
  const reads = st.readings || { current: 0, total: 0 }, dirs = st.directions || { chapters: 0, lines: 0 };
  return html`<div class="insp-sec">
    <div class="row"><b style="flex:1">Read from the book</b>${narratorSwitch(on)}</div>
    <div class="small muted" style="margin-top:4px">${on
      ? "Extraction also reads how each part of the book is narrated -- point of view, who \"I\" is, looking back or as it happens, the tone -- and casts the narrator from that. Chunking directs narrator lines in that voice. About a minute or two more per extraction."
      : "Off: a fixed, neutral narrator that nothing in the book shapes. On: the narrator is cast from how the book is told, and its lines are directed as a performance."}</div>
    ${on ? html`<dl class="kv" style="margin-top:8px">
      <dt>read</dt><dd>${reads.current} of ${reads.total} part(s)</dd>
      ${prof ? html`<dt>narration</dt><dd>${prof.mode_text || ""}</dd><dt>voice</dt><dd>${prof.voice_description || ""} <span class="muted small">(${prof.sex}, ${prof.age})</span></dd>`
        : html`<dt></dt><dd class="small muted">Not analysed yet.</dd>`}</dl>
      <div class="row" style="gap:8px;margin-top:6px">
        <button class="btn sm" data-narrator-analyse title="Read the narration and decide the narrator, without a whole extraction">Analyse now</button>
        <button class="btn sm" id="insp-narrator-directions" ${dirs.chapters ? "" : "disabled"}
          title="Rewrite the direction of NARRATOR lines only, in chapters chunked before this narration. Those lines re-render; nothing else changes.">Redo narrator directions${dirs.chapters ? ` (${dirs.chapters} chapter${dirs.chapters === 1 ? "" : "s"}, ${dirs.lines} lines)` : ""}</button>
      </div>` : ""}
  </div>`;
}

// -- cast modals ---------------------------------------------------------------
// Start fresh resets the whole step, not just extraction: notes, the cast
// and its enrichment, and (unless kept) the scripts with the rewrites,
// speaker fixes and vocal events stored beside them.
function startFreshModal() {
  const scripts = (cast.book?.phase_4 || []).filter(u => u.status === "done").length;
  return new Promise(resolve => {
    const el = openModal({
      title: "Start Step 2 fresh?",
      lede: "Deletes this step's work for the book so it can be run again from Extract characters. The book's text and chapters are kept, and no voice or audio is touched.",
      body: html`<ul style="margin:0 0 12px 18px;padding:0;color:var(--text-2)">
          <li>every character note, the consolidated cast and its enrichment (voice fields, Breeze designs)</li>
          <li id="fresh-scripts-item">${scripts ? `the scene-chunking scripts (${scripts} units), with their accepted rewrites, speaker fixes and vocal events` : "the scene-chunking scripts (none yet)"}</li></ul>
        ${scripts ? html`<label class="row" style="align-items:flex-start;flex-wrap:nowrap;gap:10px;cursor:pointer">
          <input type="checkbox" class="cb" id="fresh-keep" style="margin-top:3px">
          <span>Keep the scripts <span class="small muted" style="display:block">Only when re-clustering the same cast. Scripts outliving their cast name speakers that may no longer exist.</span></span></label>` : ""}`,
      footer: html`<button class="btn" data-close>Cancel</button><button class="btn danger" id="fresh-go">Delete and start fresh</button>`,
    });
    closeModal._pending = resolve;
    el.querySelector("#fresh-keep")?.addEventListener("change", e => {
      el.querySelector("#fresh-scripts-item").style.textDecoration = e.target.checked ? "line-through" : "";
    });
    el.querySelector("#fresh-go").addEventListener("click", () => {
      const choice = { scripts: !el.querySelector("#fresh-keep")?.checked };
      closeModal._pending = null;
      closeModal();
      resolve(choice);
    });
  });
}

function ageSexModal() {
  const flagged = cast.stats?.disagreements || [];
  const picks = new Map();   // "index:field" -> value
  const chip = (index, field, value) => html`<button class="chip-val" data-pick="${index}:${field}" data-value="${value}">${value}</button>`;
  const el = openModal({
    title: `${flagged.length} character${flagged.length === 1 ? "" : "s"} with an age/sex disagreement`, wide: true,
    lede: "Each chapter's notes gave a different raw value, and consolidation kept the one seen most -- a nickname like “kid” repeated a few times can outvote one correct observation. Pick a value, or Suggest to re-run consolidation for just that character with the evidence-aware prompt.",
    body: joinHtml(flagged.map(f => html`<div class="card-row" data-flag="${f.index}" style="grid-template-columns:1fr auto">
        <div><b>${f.name}</b>
          ${f.age_disagreement ? html`<div class="row" style="gap:6px;margin-top:6px"><span class="small muted" style="width:30px">age</span>${f.age_values.map(v => chip(f.index, "age", v))}</div>` : ""}
          ${f.sex_disagreement ? html`<div class="row" style="gap:6px;margin-top:6px"><span class="small muted" style="width:30px">sex</span>${f.sex_values.map(v => chip(f.index, "sex", v))}</div>` : ""}
          <div class="sugg hidden" style="margin-top:8px"></div></div>
        <div class="row" style="gap:6px"><button class="btn sm" data-suggest="${f.index}">✨ Suggest</button>
          <button class="btn sm ghost" data-ro-ok data-jump="${f.index}">Open</button></div></div>`), ""),
    footer: html`<span class="spacer"></span><button class="btn" data-close>Close</button><button class="btn primary hidden" id="agesex-submit"></button>`,
  });
  const submit = el.querySelector("#agesex-submit");
  const refresh = () => { submit.classList.toggle("hidden", !picks.size); submit.textContent = `Save ${picks.size} change${picks.size === 1 ? "" : "s"}`; };
  el.addEventListener("click", async e => {
    const c = e.target.closest("[data-pick]");
    if (c) {
      const key = c.dataset.pick, same = picks.get(key) === c.dataset.value;
      el.querySelectorAll(`[data-pick="${key}"]`).forEach(x => x.classList.remove("on"));
      if (same) picks.delete(key); else { picks.set(key, c.dataset.value); c.classList.add("on"); }
      refresh();
      return;
    }
    const j = e.target.closest("[data-jump]");
    if (j) { closeModal(); cast.selected = Number(j.dataset.jump); cast.closed.delete(isMain(cast.characters[cast.selected]) ? "main" : "supporting"); draw(); return; }
    const s = e.target.closest("[data-suggest]");
    if (s) {
      const index = Number(s.dataset.suggest);
      s.disabled = true; s.textContent = "Thinking…";
      try {
        const payload = await start(`/api/characters/${index}/suggest`, undefined, "reconsolidate", `Suggesting age/sex for ${cast.characters[index]?.name}`);
        if (payload.status !== "done") throw new Error(payload.error || "no suggestion");
        const box = el.querySelector(`[data-flag="${index}"] .sugg`);
        box.classList.remove("hidden");
        box.innerHTML = html`Suggested: <span class="small muted">age</span> ${chip(index, "age", payload.result.age)} <span class="small muted">sex</span> ${chip(index, "sex", payload.result.sex)}`;
      } catch (err) { toast(`Suggest failed: ${err.message}`); }
      s.disabled = false; s.textContent = "✨ Suggest";
      return;
    }
    if (e.target.closest("#agesex-submit")) {
      submit.disabled = true;
      // One PATCH per character: the chosen value AND clearing that field's
      // disagreement flag, which is what drops it from the warning list.
      const byIndex = new Map();
      for (const [key, value] of picks) {
        const [index, field] = key.split(":");
        byIndex.set(index, { ...(byIndex.get(index) || {}), [field]: value, [`${field}_disagreement`]: false });
      }
      const failed = [];
      for (const [index, patch] of byIndex) {
        try { await api(`/api/characters/${index}`, { method: "PATCH", json: patch }); } catch (err) { failed.push(`${index}: ${err.message}`); }
      }
      closeModal();
      if (failed.length) toast(`Some changes failed: ${failed.join("; ")}`);
      log(`Age/sex review: ${picks.size - failed.length} change(s) across ${byIndex.size} character(s).`, "ok");
      await castRefresh(); draw();
    }
  });
}

// Merge: adopt everyone into one existing character (it survives verbatim,
// voice included; the rest become its aliases) or build a new one field by
// field. Ported from the classic openMergeModal; see its comments for why
// adopting is the only safe way to merge a character that owns a voice.
const MERGE_FIELDS = [
  ["name", "Name"], ["age", "Age"], ["sex", "Sex"], ["voice_description", "Voice description", "text"],
  ["character_arc", "Character arc", "text"], ["is_human", "Is human"], ["age_bucket", "Age bucket"], ["age_number", "Age number"],
  ["pitch", "Pitch"], ["pitch_source", "Pitch source"], ["characteristics", "Characteristics"], ["vocal_trait", "Vocal trait"],
];
function fmt(v, keepUnknown) {
  if (v === null || v === undefined) return null;
  if (Array.isArray(v)) return v.length ? v.join(", ") : null;
  if (typeof v === "boolean") return v ? "true" : "false";
  const s = String(v).trim();
  return !s || (!keepUnknown && s.toLowerCase() === "unknown") ? null : s;
}
function mergeModal() {
  const indices = [...cast.checked].sort((a, b) => a - b);
  const members = indices.map(i => cast.characters[i]);
  const aliases = [...new Set(members.flatMap(m => m.aliases || []))];
  const chapters = [...new Set(members.flatMap(m => m.chapters_present || []))].sort();
  const used = MERGE_FIELDS.filter(([key]) => members.some(m => fmt(m[key], key === "name") !== null));
  // The voiced character is kept by default: merging it away used to lose
  // its seed and clips (the Yula case). The user can pick another.
  const withVoice = members.map((m, k) => (voiced(m) ? k : -1)).filter(k => k >= 0);
  let parent = withVoice.length ? withVoice[0] : null;
  const picked = {};
  const el = openModal({
    title: `Merge ${members.length} characters`, wide: true,
    lede: html`Either <b>adopt into one character</b> -- it survives exactly as it is, including its voice, and the others become its aliases -- or pick which value to keep per field; unpicked fields are dropped, never guessed. Aliases and chapters are combined either way.`,
    body: html`<div class="card-row" style="grid-template-columns:1fr"><div class="small"><b>Combined:</b> aliases ${aliases.join(", ") || "(none)"} · chapters ${chapters.join(", ") || "(none)"}</div></div>
      <div class="card-row" style="grid-template-columns:120px 1fr"><b>Adopt into</b><div class="row" style="gap:6px">${members.map((m, k) =>
        html`<button class="chip-val ${k === parent ? "on" : ""}" data-parent="${k}">${m.name || "(unnamed)"}${voiced(m) ? " 🔊" : ""}</button>`)}</div></div>
      <div id="merge-fields">
        <div class="card-row" style="grid-template-columns:120px 1fr"><b>Or a new name</b><input class="input" id="merge-name" placeholder="Leave blank to pick a name below"></div>
        ${used.map(([key, label, type]) => {
          const seen = new Set();
          return html`<div class="card-row" style="grid-template-columns:120px 1fr"><b>${label}${type ? html` <span class="small muted">(several)</span>` : ""}</b><div class="row" style="gap:6px">${members.map((m, k) => {
            const v = fmt(m[key], key === "name");
            if (v === null || seen.has(v)) return "";
            seen.add(v);
            return html`<button class="chip-val" data-field="${key}" data-member="${k}">${v.length > 120 ? `${v.slice(0, 120)}…` : v}</button>`;
          })}</div></div>`;
        })}
      </div>
      <div class="note" id="merge-note"></div>`,
    footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" id="merge-go" disabled>Merge</button>`,
  });
  const go = el.querySelector("#merge-go"), note = el.querySelector("#merge-note"), nameIn = el.querySelector("#merge-name");
  const childAliases = () => {
    const p = members[parent];
    const out = aliases.slice();
    for (const m of members) if (m !== p && m.name && m.name !== p.name && !out.includes(m.name)) out.push(m.name);
    return out.filter(a => a !== p.name);
  };
  // A kept character with no voice takes the first voiced member's (server:
  // character_modeling.adopt_voice). Under a new name it is a new voice to
  // narration -- the name is part of every rendered line's identity.
  const voiceNote = keptName => {
    const kept = parent !== null ? members[parent] : null;
    const donor = (!kept || !voiced(kept)) ? members.find(m => voiced(m) && m.name !== keptName) : null;
    const lost = kept && voiced(kept) ? members.filter(m => m !== kept && voiced(m)).map(m => m.name) : [];
    return (donor ? ` ${keptName || "The merged character"} takes ${donor.name}'s voice; their lines re-render, because a voice's name is part of every rendered line.` : "")
      + (lost.length ? ` ${lost.join(", ")}'s voice is not kept.` : "");
  };
  const update = () => {
    el.querySelector("#merge-fields").classList.toggle("hidden", parent !== null);
    if (parent !== null) {
      go.disabled = false; go.textContent = `Adopt into ${members[parent].name}`;
      note.textContent = `${members[parent].name} is kept as it is. Becoming aliases: ${members.filter((m, k) => k !== parent).map(m => m.name).join(", ")}.`
        + voiceNote(members[parent].name);
    } else {
      const named = nameIn.value.trim() || picked.name !== undefined;
      go.disabled = !named; go.textContent = nameIn.value.trim() ? `Merge as “${nameIn.value.trim()}”` : "Merge";
      note.textContent = named ? voiceNote(nameIn.value.trim() || members[picked.name]?.name).trim() : "Pick a name (or type a new one) to merge field by field.";
    }
  };
  el.addEventListener("click", async e => {
    const p = e.target.closest("[data-parent]");
    if (p) {
      const k = Number(p.dataset.parent);
      el.querySelectorAll("[data-parent]").forEach(x => x.classList.remove("on"));
      parent = parent === k ? null : k;
      if (parent !== null) p.classList.add("on");
      update(); return;
    }
    const f = e.target.closest("[data-field]");
    if (f) {
      const key = f.dataset.field, k = Number(f.dataset.member);
      const text = MERGE_FIELDS.find(x => x[0] === key)[2] === "text";
      if (text) {
        picked[key] = picked[key] || new Set();
        picked[key].has(k) ? picked[key].delete(k) : picked[key].add(k);
        f.classList.toggle("on", picked[key].has(k));
      } else {
        const same = picked[key] === k;
        el.querySelectorAll(`[data-field="${key}"]`).forEach(x => x.classList.remove("on"));
        if (same) delete picked[key]; else { picked[key] = k; f.classList.add("on"); }
      }
      update(); return;
    }
    if (e.target.closest("#merge-go")) {
      let merged;
      if (parent !== null) merged = { ...members[parent], aliases: childAliases(), chapters_present: chapters };
      else {
        merged = { aliases, chapters_present: chapters };
        for (const [key, , type] of used) {
          if (type === "text") {
            const chosen = [...(picked[key] || [])].sort((a, b) => a - b).map(k => members[k][key]);
            if (chosen.length) merged[key] = chosen.join(" ");
          } else if (picked[key] !== undefined) merged[key] = members[picked[key]][key];
        }
        if (nameIn.value.trim()) merged.name = nameIn.value.trim();
      }
      go.disabled = true;
      try {
        const r = await api("/api/characters/merge", { json: { indices, merged, names: members.map(m => m.name || "") } });
        closeModal();
        log(`Merged ${members.map(m => m.name).join(", ")} into ${merged.name}.`
          + (r.adopted_voice_from ? ` It takes ${r.adopted_voice_from}'s voice.` : ""), "ok");
        if (r.job_id) attach(r.job_id, "voice_import", `Moving ${r.adopted_voice_from}'s voice to ${merged.name}`).then(() => castRefresh()).then(() => draw());
        cast.checked.clear(); cast.selected = null; cast.drafts = {};
        await castRefresh(); draw(); loadSummary();
      } catch (err) { note.textContent = err.message; go.disabled = false; }
    }
  });
  nameIn.addEventListener("input", update);
  update();
}

// -- cast events -----------------------------------------------------------------
async function castClick(e) {
  const hit = sel => e.target.closest(sel);
  let b;
  if ((b = hit("[data-think]"))) { cast.think[b.dataset.think] = !cast.think[b.dataset.think]; draw(); return true; }
  if ((b = hit("[data-stage]"))) {
    const key = b.dataset.stage, effort = cast.think[key] ? "low" : "none";
    b.disabled = true;
    const payload = key === "cook"
      ? await start("/api/characters/extract", { force: false, reasoning_effort: effort }, "extract").catch(err => ({ status: "failed", error: err.message }))
      : await start(`/api/characters/enrich?reasoning_effort=${effort}`, undefined, "enrich").catch(err => ({ status: "failed", error: err.message }));
    cast.lastRun = payload.status === "failed" ? { failed: true, text: `${key === "cook" ? "Extraction" : "Enrichment"} failed: ${payload.error}` }
      : payload.summaries?.length ? { text: payload.summaries.map(s => s.message).join(" ") } : null;
    await castRefresh(); draw(); loadSummary();
    return true;
  }
  if (hit("#lastrun-dismiss")) { cast.lastRun = null; draw(); return true; }
  if ((b = hit("[data-cfilter]"))) { cast.filter = cast.filter === b.dataset.cfilter && b.dataset.cfilter !== "all" ? "all" : b.dataset.cfilter; draw(); return true; }
  if ((b = hit("[data-group]"))) { const g = b.dataset.group; cast.closed.has(g) ? cast.closed.delete(g) : cast.closed.add(g); draw(); return true; }
  if ((b = hit("[data-check]"))) { const i = Number(b.dataset.check); b.checked ? cast.checked.add(i) : cast.checked.delete(i); draw(); return true; }
  if (hit("#check-clear")) { cast.checked.clear(); draw(); return true; }
  if (hit("#merge-open")) { mergeModal(); return true; }
  if ((b = hit("[data-prop-apply]"))) {
    const p = cast.proposals.find(x => x.id === b.dataset.propApply);
    const narrator = p.kind === "narrator";
    if (!(await confirmDialog(narrator
      ? { title: "Use the narrator read from the book?", confirm: "Apply",
          text: `The Narrator becomes: ${p.proposed.sex}, ${p.proposed.age} -- ${p.proposed.voice_description}\n\nIts current design is dropped: Enrich casts it again, then Regenerate the Narrator on the Voices step. Every narrator line re-renders with the new voice.` }
      : { title: `Change ${p.name}'s ${p.field}?`, confirm: "Apply",
          text: `${p.field} becomes “${p.proposed}” (now “${p.current ?? "unknown"}”). ${app.backend === "breeze" ? "Enrich then casts the Breeze voice again, and the Voices step redoes it." : "Enrich then redoes the voice profile."}` }))) return true;
    try { await api(`/api/characters/proposals/${encodeURIComponent(p.id)}/apply`, { method: "POST" }); log(narrator ? "Narrator: the voice read from the book is applied -- run Enrich next." : `${p.name}: ${p.field} is now ${p.proposed}.`, "ok"); }
    catch (err) { toast(err.message); }
    await castRefresh(); draw(); loadSummary();
    return true;
  }
  if ((b = hit("[data-prop-dismiss]"))) {
    try { await api(`/api/characters/proposals/${encodeURIComponent(b.dataset.propDismiss)}/dismiss`, { method: "POST" }); } catch (err) { toast(err.message); }
    await castRefresh(); draw();
    return true;
  }
  if ((b = hit("[data-prop-merge]"))) {
    const p = cast.proposals.find(x => x.id === b.dataset.propMerge);
    const names = p.kind === "duplicate" ? p.names : [p.candidate, p.name];
    const indices = names.map(n => cast.characters.findIndex(c => c.name === n));
    if (indices.some(i => i < 0)) { toast("One of them is no longer in the cast -- dismiss this."); return true; }
    cast.checked = new Set(indices);
    mergeModal();
    return true;
  }
  if ((b = hit("#insp-transfer-retry"))) {
    const c = cast.characters[cast.selected];
    b.disabled = true;
    try {
      const r = await api("/api/characters/voice-transfer/retry", { json: { name: c.name } });
      await attach(r.job_id, "voice_import", `Moving ${c.voice_transfer.from}'s voice to ${c.name}`);
    } catch (err) { toast(err.message); }
    await castRefresh(); draw();
    return true;
  }
  if ((b = hit("[data-narrator-toggle]"))) {
    const c = cast.characters.find(isNarrator) || {};
    b.disabled = true;
    try { cast.narrator = await api("/api/narrator/toggle", { json: { on: !c.treat_as_character } }); await castRefresh(); draw(); }
    catch (err) { toast(err.message); b.disabled = false; }
    return true;
  }
  if ((b = hit("[data-narrator-analyse]"))) {
    b.disabled = true;
    const payload = await start(`/api/narrator/analyse?reasoning_effort=${cast.think?.cook ? "low" : "none"}`, {}, "narrator").catch(err => { toast(err.message); return null; });
    const r = payload?.result;
    if (r?.outcome === "proposed") log("Narrator: the voice read from the book is proposed on the Cast tab (the Narrator already has a voice).", "ok");
    else if (r?.outcome === "applied") log("Narrator: the voice read from the book is applied -- run Enrich to cast it.", "ok");
    await castRefresh(); draw(); loadSummary();
    return true;
  }
  if ((b = hit("#insp-narrator-directions"))) {
    const dirs = cast.narrator?.directions || {};
    if (!(await confirmDialog({ title: "Redo the narrator's directions?", confirm: "Redo directions",
      text: `${dirs.lines} narrator line(s) in ${dirs.chapters} chapter(s) get a new direction for this narrator. Only their direction changes: those lines re-render, and every other line and finished chapter stays as it is.` }))) return true;
    b.disabled = true;
    await start(`/api/narrator/directions?reasoning_effort=${cast.think?.cook ? "low" : "none"}`, {}, "narrator_directions").catch(err => { toast(err.message); return null; });
    await castRefresh(); draw(); loadSummary();
    return true;
  }
  if ((b = hit("#insp-rederive"))) {
    const i = cast.selected, c = cast.characters[i];
    b.disabled = true;
    try {
      await api(`/api/characters/${i}`, { method: "PATCH", json: { rederive_from_text: !c.rederive_from_text } });
      await castRefresh(); draw();
    } catch (err) { toast(err.message); b.disabled = false; }
    return true;
  }
  if (hit("#agesex-open")) { ageSexModal(); return true; }
  if (hit("#insp-close")) { cast.selected = null; draw(); return true; }
  if (hit("#insp-discard")) { delete cast.drafts[cast.selected]; draw(); return true; }
  if ((b = hit("[data-alias-remove]"))) {
    const i = cast.selected;
    setAliases(i, aliasList(i).filter((_, k) => k !== Number(b.dataset.aliasRemove)));
    return true;
  }
  if ((b = hit("#insp-save"))) {
    const i = cast.selected;
    b.disabled = true;
    try {
      await api(`/api/characters/${i}`, { method: "PATCH", json: cast.drafts[i] || {} });
      delete cast.drafts[i];
      toast(`Saved ${cast.characters[i].name}`);
      await castRefresh(); draw();
    } catch (err) { toast(err.message); b.disabled = false; }
    return true;
  }
  if ((b = hit("[data-char]")) && !hit("input, button")) {
    const i = Number(b.dataset.char);
    cast.selected = cast.selected === i ? null : i;
    draw();
    return true;
  }
  return false;
}

BUILT.cast = { draw: castDraw, refresh: castRefresh, click: castClick };

// =============================================================================
// Script -- scene chunking
// =============================================================================
const script = { units: [], think: null, picked: null, live: null };

async function scriptRefresh() {
  const book = await api("/api/book/status").catch(() => null);
  script.units = book?.phase_4 || [];
  script.live = null;
  if (script.think === null) script.think = thinkingDefault("chunk", false);
}

function scriptDraw() {
  const units = script.units, done = units.filter(u => u.status === "done");
  const shownDone = script.live ? script.live.done : done.length, total = script.live ? script.live.total : units.length;
  const pct = total ? Math.round((shownDone / total) * 100) : 0;
  const lines = done.reduce((n, u) => n + (u.line_count || 0), 0);
  const picked = units.find(u => u.unit === script.picked);
  const books = new Map();
  for (const u of units) {
    const m = /^Book (\d+) /.exec(u.unit), key = m ? `Book ${m[1]}` : "";
    if (!books.has(key)) books.set(key, []);
    books.get(key).push(u);
  }
  return html`
  <div class="card hero" style="margin-bottom:16px">
    <div class="ring" style="--p:${pct}"><div><b>${pct}%</b><small>${shownDone}/${total} units</small></div></div>
    <div class="txt"><h2>Scene chunking</h2>
      <div class="small muted" style="margin-top:4px">Turn each unit's prose into a script of speaker-tagged lines. Units already chunked are skipped; editing a script never re-chunks it.</div>
      <div class="small" style="margin-top:6px">${units.length ? `${done.length} of ${units.length} units on disk · ${lines.toLocaleString()} lines` : "Needs chapters and a cast first."}</div>
      <div style="margin-top:12px"><label class="think"><button class="switch ${script.think ? "on" : ""}" data-ro-ok id="chunk-think" aria-label="Thinking"></button>
        <span>Thinking <span class="n">· off by default: faster, and more reliable for this task</span></span></label></div></div>
    <div class="row"><button class="btn primary lg" id="chunk-run" ${units.length && done.length < units.length ? "" : "disabled"}>Run scene chunking</button></div>
  </div>
  <div class="card card-pad">
    <div class="row" style="margin-bottom:14px"><h3>Units on disk</h3><span class="small muted">click one to read or redo it</span><span class="spacer"></span>
      <div class="legend"><span><i style="background:var(--ok)"></i>chunked</span><span><i style="background:var(--surface-3)"></i>not yet</span></div></div>
    ${joinHtml([...books].map(([book, list]) => html`<div style="margin-bottom:14px">${book ? html`<div class="small muted" style="margin-bottom:6px">${book}</div>` : ""}
      <div class="heat" style="grid-template-columns:repeat(auto-fill,minmax(34px,1fr))">${list.map(u =>
        html`<button class="cell ${u.status === "done" ? "done" : ""}" data-ro-ok data-unit="${u.unit}" title="${u.unit} · ${u.status === "done" ? `${u.line_count ?? "?"} lines` : "not chunked"}"
          style="border:0;${u.unit === script.picked ? "outline:2px solid var(--accent);outline-offset:1px;" : ""}font-size:9.5px;color:${u.status === "done" ? "#0d2618" : "var(--muted)"};font-family:var(--mono);overflow:hidden">${u.unit.replace(/^Book \d+ /, "")}</button>`)}</div></div>`), "")
      || html`<div class="empty">No units yet.</div>`}
    ${picked ? html`<div class="qc-sec" style="margin-top:6px"><div class="row"><b>Unit ${picked.unit}</b>
        <span class="tag ${picked.status === "done" ? "ok" : ""}">${picked.status === "done" ? `${picked.line_count ?? "?"} lines` : "not chunked yet"}</span><span class="spacer"></span>
        ${picked.status === "done" ? html`<button class="btn sm" data-ro-ok data-script="${picked.unit}">Open script</button>
          <button class="btn sm danger" data-rechunk-unit="${picked.unit}" data-lines="${picked.line_count ?? "?"}">Re-chunk this unit…</button>` : ""}</div></div>` : ""}
  </div>
  <div class="row" style="margin-top:16px"><span class="spacer"></span>
    <button class="btn sm danger" id="chunk-reset" ${done.length ? "" : "disabled"}>Reset scene chunking…</button></div>`;
}

async function scriptClick(e) {
  const hit = sel => e.target.closest(sel);
  let b;
  if (hit("#chunk-think")) { script.think = !script.think; draw(); return; }
  if ((b = hit("[data-unit]"))) { script.picked = script.picked === b.dataset.unit ? null : b.dataset.unit; draw(); return; }
  if ((b = hit("[data-script]"))) { showScript(b.dataset.script); return; }
  if ((b = hit("#chunk-run"))) {
    b.disabled = true;
    const payload = await start(`/api/chunking/run?reasoning_effort=${script.think ? "low" : "none"}`, undefined, "chunk").catch(err => { toast(err.message); return null; });
    if (payload?.summaries?.length) log(payload.summaries.map(x => x.message).join(" "), "ok");
    await scriptRefresh(); draw(); loadSummary();
    return;
  }
  if ((b = hit("[data-rechunk-unit]"))) {
    const label = b.dataset.rechunkUnit;
    if (!(await confirmRechunk(label, `Its current script (${b.dataset.lines} lines) is deleted and regenerated on the next scene-chunking run.`))) return;
    try {
      const r = await api("/api/chunking/reset-chapter", { json: { label } });
      log(`Unit ${label}: chunking reset (${r.removed.join(", ")}). Run scene chunking to redo it.`, "warn");
      await scriptRefresh(); draw(); loadSummary();
    } catch (err) { toast(err.message); }
    return;
  }
  if (hit("#chunk-reset")) {
    if (!(await confirmDialog({ title: "Reset scene chunking?", danger: true, confirm: "Delete every script",
      text: "Permanently deletes every generated script for this book, with the speaker fixes and accepted rewrites tied to them. Characters and chapters are kept; audio is kept, but chapters re-render where lines change." }))) return;
    try {
      await api("/api/chunking/reset", { method: "POST" });
      log("Every scene-chunking script deleted for this book.", "warn");
      await scriptRefresh(); draw(); loadSummary();
    } catch (err) { toast(err.message); }
  }
}

BUILT.script = { draw: scriptDraw, refresh: scriptRefresh, click: scriptClick };

// =============================================================================
// Speakers -- the names in the script that match nobody in the cast, one row
// each, and the names auto-assign gave a stand-in voice (speaker_rows.js).
// =============================================================================
const speakers = { summary: null, identity: null, proposal: null, think: null, chunk: null,
  open: new Set(), other: new Set(), picks: new Map() };

async function speakersRefresh() {
  const [summary, identity, book] = await Promise.all([
    api("/api/speakers/unresolved").catch(e => ({ error: e.message })),
    api("/api/characters/unresolved-speakers").catch(e => ({ error: e.message })),
    api("/api/book/status").catch(() => null),
  ]);
  speakers.summary = summary;
  speakers.identity = identity;
  const units = book?.phase_4 || [];
  speakers.chunk = { done: units.filter(u => u.status === "done").length, total: units.length };
  if (speakers.think === null) speakers.think = thinkingDefault("resolve", true);
}

const nLines = n => `${n} line${n === 1 ? "" : "s"}`;
const speakerList = () => speakerRows(speakers.summary || {}, speakers.identity || {}, speakers.proposal);

function forgetSuggestions() {
  speakers.proposal = null;
  speakers.open.clear(); speakers.other.clear(); speakers.picks.clear();
}

function speakersDraw() {
  const d = speakers.summary || {}, id = speakers.identity || {}, ch = speakers.chunk || { done: 0, total: 0 };
  // Neither panel can say anything true before there are scripts to read:
  // "every speaker resolves" over zero scripts is a clear-looking wrong answer.
  if (!ch.done) return html`<div class="card empty">Needs scene chunking first -- 0 of ${ch.total} units have a script to read.</div>`;
  const partial = ch.done < ch.total ? html`<div class="callout warn" style="margin-bottom:16px">${I.warn}<div class="body">Scene chunking is not finished (${ch.done} of ${ch.total} units). These counts cover the chunked units only.</div></div>` : "";
  const rows = d.error ? [] : speakerList(), stand = id.auto_assigned || [];
  const text = d.error ? d.error : !rows.length ? "Every line belongs to someone in the cast. Nothing to do here."
    : html`<b>${rows.length} name${rows.length === 1 ? "" : "s"}</b> in the script match${rows.length === 1 ? "es" : ""} nobody in the cast. Until you say who they are, ${d.line_count === 1 ? "that line is" : `those ${nLines(d.line_count)} are`} <b>skipped in the audio</b>.`;
  return html`${partial}
  <div class="card hero" style="margin-bottom:16px">
    <div class="ring" style="--p:${d.total_lines ? Math.round(100 - (d.line_count / d.total_lines) * 100) : 100}"><div><b>${d.line_count ?? 0}</b><small>unplaced</small></div></div>
    <div class="txt"><h2>Who says these lines? ${tip("Propose identities asks the model about each unplaced line, with the whole cast and the passage around it. It only suggests: nothing changes until you press a button on a name below. A wrong speaker renders cleanly in the wrong voice, so the model may decline a line instead of guessing.")}</h2>
      <div class="small muted" style="margin-top:4px">${text}</div>
      <div style="margin-top:12px"><label class="think"><button class="switch ${speakers.think ? "on" : ""}" data-ro-ok id="resolve-think" aria-label="Thinking"></button>
        <span>Thinking <span class="n">· worth it here: these are the lines the first pass could not place</span></span></label></div></div>
    <div class="row"><button class="btn primary" id="resolve-run" ${rows.length ? "" : "disabled"}>Propose identities</button></div>
  </div>
  ${rows.length ? html`<div class="card" style="margin-bottom:16px">
    <div class="card-head"><h2>Names to place</h2><span class="sub">Changing a speaker renders nothing by itself -- render those chapters again afterwards</span><span class="spacer"></span>
      ${rows.some(r => r.suggested) ? html`<button class="btn sm ghost" data-ro-ok id="resolve-discard">Discard suggestions</button>` : ""}
      ${(id.unresolved || []).length ? html`<button class="btn sm" id="orphans" title="Gives every name still here the nearest generic voice by sex and age, one model call each, so its lines are narrated instead of skipped">Give the rest stand-in voices</button>` : ""}</div>
    ${rows.map(speakerRow)}</div>` : ""}
  ${standIns(stand, id)}`;
}

function castOptions(first, except) {
  const all = speakers.identity?.characters || [], top = [...new Set(first)].filter(x => all.includes(x));
  return html`${top.map(x => html`<option value="${x}">${x} (suggested)</option>`)}${all.filter(x => !top.includes(x) && x !== except).map(x => html`<option value="${x}">${x}</option>`)}`;
}

function whoPicker(n, kind, first, except, button) {
  return html`<select class="input" data-assign-char="${kind}${n}" aria-label="Character" style="width:240px"><option value="">Someone in the cast…</option>${castOptions(first, except)}</select>
    <select class="input" data-assign-arch="${kind}${n}" aria-label="Stand-in voice" style="width:240px"><option value="">…or a stand-in voice</option>${(speakers.identity?.archetypes || []).map(x => html`<option value="${x}">${x}</option>`)}</select>
    <button class="btn sm" data-assign="${kind}${n}">${button}</button>
    <button class="btn sm ghost" data-assign-narrator="${kind}${n}" title="Read these lines in the Narrator's voice">It's the Narrator</button>`;
}

function speakerRow(r, n) {
  const open = speakers.open.has(r.label), other = speakers.other.has(r.label) || !r.suggested;
  const all = r.count === 1 ? "this line" : `all ${r.count} lines`;
  const left = [r.unanswered ? `${nLines(r.unanswered)} ha${r.unanswered === 1 ? "s" : "ve"} no answer` : "",
    r.undecided ? `${nLines(r.undecided)} could be one of several people` : ""].filter(Boolean).join(", ");
  const said = !r.suggested ? "" : r.people.length
    ? html`Suggested: ${joinHtml(r.people.map(p => html`<b>${p.name}</b> for ${nLines(p.count)}`), ", ")}${left ? ` · ${left}` : ""}.
      ${r.people.length > 1 ? " Two people may share this name, or one answer is wrong: check the lines before applying." : ""}`
    : `No confident suggestion: ${left}.`;
  // Whole name -> the name itself is given away, later chapters included. A
  // pronoun, or a name two people share, goes line by line.
  const whole = r.suggested && r.only && !r.generic;
  const some = r.suggested && r.people.length && !whole ? lineResolutions(r).length : 0;
  return html`<div class="li" style="grid-template-columns:minmax(0,1fr);cursor:default">
    <div class="row" style="gap:8px"><b>${r.label}</b><span class="small muted">${nLines(r.count)} in ${r.chapters} chapter${r.chapters === 1 ? "" : "s"}</span></div>
    ${r.contested.length ? html`<div class="small">${joinHtml(r.contested.map(x => html`<b>${x}</b>`), " and ")} are both called this in the cast. Pick one and the name is theirs from now on.</div>` : ""}
    ${said ? html`<div class="small">${said}</div>` : ""}
    ${open ? "" : r.lines.slice(0, 3).map(x => html`<div class="small muted">“${x.text}”</div>`)}
    ${open ? speakerLines(r, n) : ""}
    <div class="row" style="gap:8px;margin-top:4px;flex-wrap:wrap">
      ${whole && !open ? html`<button class="btn sm primary" data-give="${n}" title="Every line under this name, in later chapters too">Give ${all} to ${r.only}</button>` : ""}
      ${some && !open ? html`<button class="btn sm primary" data-save-lines="${n}">Apply the ${some} suggested line${some === 1 ? "" : "s"}</button>` : ""}
      ${!r.generic && !open && other ? whoPicker(n, "u", [...r.contested, ...r.suggestions], null, `Give ${all}`) : ""}
      <button class="btn sm ${other && !r.generic && !open ? "ghost" : ""}" data-ro-ok data-lines="${n}">${open ? "Close the list" : "Choose line by line"}</button>
      ${r.generic || open || other ? "" : html`<button class="btn sm ghost" data-ro-ok data-other="${n}">Someone else…</button>`}
    </div></div>`;
}

function speakerLines(r, n) {
  const count = lineResolutions(r, speakers.picks).length;
  return html`<div style="margin-top:6px">${r.lines.map(x => {
      const key = lineKey(x.unit, x.index), pick = speakers.picks.has(key) ? speakers.picks.get(key) : x.name || "";
      const first = [x.name, ...x.options.map(o => o.name), ...r.people.map(p => p.name), ...r.contested].filter(Boolean);
      const sure = new Map(x.options.filter(o => o.confidence != null).map(o => [o.name, ` ${o.confidence}%`]));
      const all = speakers.identity?.characters || [], top = [...new Set(first)];
      return html`<div class="row" style="gap:12px;padding:6px 0;border-top:1px solid var(--border)">
        <span class="mono small muted" style="width:120px;flex:none">${x.unit} #${x.index}</span>
        <span class="small" style="flex:1;min-width:0">“${x.text}”${x.why ? html`<br><span class="muted">${x.why}</span>` : ""}</span>
        <select class="input" data-line-pick="${n}" data-unit="${x.unit}" data-index="${x.index}" aria-label="Who says line ${x.index}" style="width:260px;flex:none">
          <option value="" ${pick ? "" : "selected"}>Nobody yet -- skipped in the audio</option>
          ${top.map(name => html`<option value="${name}" ${pick === name ? "selected" : ""}>${name}${sure.get(name) || ""} (suggested)</option>`)}
          ${all.filter(name => !top.includes(name)).map(name => html`<option value="${name}" ${pick === name ? "selected" : ""}>${name}</option>`)}</select></div>`;
    })}
    <div class="row" style="gap:8px;margin-top:8px"><button class="btn sm primary" data-save-lines="${n}" ${count ? "" : "disabled"}>Save ${nLines(count)}</button>
      ${count < r.count ? html`<span class="small muted">${nLines(r.count - count)} stay${r.count - count === 1 ? "s" : ""} unplaced</span>` : ""}</div></div>`;
}

// Names auto-assign already gave a generic voice: narrated, nothing pending.
function standIns(rows, id) {
  if (id.error) return html`<div class="card empty">${id.error}</div>`;
  if (!rows.length) return "";
  return html`<div class="card"><div class="card-head"><h2>Names with a stand-in voice</h2>
      ${tip("Walk-ons that got the nearest generic voice. Their lines are narrated; change one only if it is really someone in the cast or the voice doesn't fit.")}
      <span class="sub">${rows.length} · narrated, nothing to do unless one is wrong</span></div>
    ${rows.map((a, n) => html`<div class="li" style="grid-template-columns:minmax(0,1fr);cursor:default">
      <div class="row" style="gap:8px"><b>${a.name}</b><span class="tag">${a.archetype || "?"}</span></div>
      ${(a.samples || []).slice(0, 3).map(t => html`<div class="small muted">“${t}”</div>`)}
      <div class="row" style="gap:8px;margin-top:4px;flex-wrap:wrap">${whoPicker(n, "s", [], a.name, "Change")}</div></div>`)}</div>`;
}

async function speakersClick(e) {
  const hit = sel => e.target.closest(sel);
  let b;
  if (hit("#resolve-think")) { speakers.think = !speakers.think; draw(); return; }
  if ((b = hit("#resolve-run"))) {
    b.disabled = true;
    const payload = await start(`/api/speakers/resolve?reasoning_effort=${speakers.think ? "low" : "none"}&dry_run=true`, undefined, "resolve_speakers", "Proposing speaker identities").catch(err => { toast(err.message); return null; });
    if (payload?.status === "done") { forgetSuggestions(); speakers.proposal = payload.result || {}; }
    await speakersRefresh(); draw();
    return;
  }
  if (hit("#resolve-discard")) { forgetSuggestions(); draw(); return; }
  if ((b = hit("#orphans"))) {
    b.disabled = true;
    await start("/api/narration/resolve-orphan-speakers", {}, "orphan_speakers", "Assigning fallback voices").catch(err => toast(err.message));
    await speakersRefresh(); draw(); loadSummary();
    return;
  }
  const rows = speakerList();
  if ((b = hit("[data-lines]"))) {
    const label = rows[Number(b.dataset.lines)].label;
    if (!speakers.open.delete(label)) speakers.open.add(label);
    draw(); return;
  }
  if ((b = hit("[data-other]"))) { speakers.other.add(rows[Number(b.dataset.other)].label); draw(); return; }
  if ((b = hit("[data-save-lines]"))) {
    const row = rows[Number(b.dataset.saveLines)], resolutions = lineResolutions(row, speakers.picks);
    if (!resolutions.length) { toast("No line has a speaker picked."); return; }
    b.disabled = true;
    try {
      const r = await api("/api/speakers/apply", { json: { resolutions } });
      const missed = resolutions.length - r.changed.lines;
      log(`${row.label}: ${nLines(r.changed.lines)} placed${missed ? `, ${missed} changed meanwhile and left alone` : ""}. Rendered chapters re-render exactly those lines.`, "ok");
      speakers.open.delete(row.label);
      await speakersRefresh(); draw(); loadSummary();
    } catch (err) { toast(err.message); b.disabled = false; }
    return;
  }
  let speaker, body;
  if ((b = hit("[data-give]"))) {
    const row = rows[Number(b.dataset.give)];
    speaker = row.label;
    body = { target: row.only, mode: "alias" };
  } else if ((b = hit("[data-assign], [data-assign-narrator]"))) {
    const at = b.dataset.assign ?? b.dataset.assignNarrator, n = Number(at.slice(1));
    // The raw script label is what gets attached: a stand-in is named
    // "Man In Coveralls" while the script says "MAN IN COVERALLS".
    speaker = at[0] === "u" ? rows[n].label : speakers.identity.auto_assigned[n].name.toUpperCase();
    const character = root.querySelector(`[data-assign-char="${at}"]`)?.value, archetype = root.querySelector(`[data-assign-arch="${at}"]`)?.value;
    if (b.hasAttribute("data-assign-narrator")) body = { target: "", mode: "narrator" };
    else if (character) body = { target: character, mode: "alias" };
    else if (archetype) body = { target: archetype, mode: "archetype" };
    else { toast("Pick someone in the cast or a stand-in voice first."); return; }
  } else return;
  b.disabled = true;
  try {
    await api("/api/characters/assign-speaker", { json: { speaker, ...body } });
    log(`${speaker} → ${body.mode === "narrator" ? "Narrator" : body.target}. Rendered chapters re-render exactly those lines.`, "ok");
    await speakersRefresh(); draw(); loadSummary();
  } catch (err) { toast(err.message); b.disabled = false; }
}

// Kept across redraws, so opening another name does not lose a pick.
document.addEventListener("change", e => {
  const p = root?.isConnected && tab === "speakers" && e.target.closest?.("[data-line-pick]");
  if (!p) return;
  speakers.picks.set(lineKey(p.dataset.unit, Number(p.dataset.index)), p.value);
  draw();
});

BUILT.speakers = { draw: speakersDraw, refresh: speakersRefresh, click: speakersClick };

// =============================================================================
// Tiering -- who gets their own voice
// =============================================================================
const tier = { minChars: null, minChapters: null, tally: null, characters: [], note: "" };

async function tierRefresh() {
  const t = app.settings?.cast_tiering || {};
  if (tier.minChars === null) { tier.minChars = t.min_chars ?? 3000; tier.minChapters = t.min_chapters ?? 2; }
  tier.characters = (await api("/api/characters").catch(() => ({ characters: [] }))).characters || [];
}

function tierDraw() {
  const t = tier.tally;
  let preview = html`<div class="small muted">Compute the cast to see who would change tier at these numbers.</div>`;
  if (t) {
    // The same rule classify-cast applies, recomputed here so its effect is
    // visible BEFORE anyone is demoted: failing EITHER number demotes.
    const walkOn = n => (t.chars[n] || 0) < tier.minChars || (t.chapters[n] || 0) < tier.minChapters;
    const names = Object.keys(t.counts).filter(n => n !== "Narrator");
    const demoted = names.filter(walkOn);
    const individual = new Set(tier.characters.filter(c => c.voice_mode === "individual").map(c => c.name));
    const losing = demoted.filter(n => individual.has(n)).sort((a, b) => (t.chars[b] || 0) - (t.chars[a] || 0));
    const gaining = names.filter(n => !walkOn(n) && !individual.has(n)).sort((a, b) => (t.chars[b] || 0) - (t.chars[a] || 0));
    const row = n => html`<div class="qc-row"><b>${n}</b><span class="mono small">${(t.chars[n] || 0).toLocaleString()} chars · ${t.chapters[n] || 0} ch · ${t.counts[n]} lines</span></div>`;
    preview = html`<div class="stats" style="grid-template-columns:repeat(3,1fr)">
        <div class="stat"><div class="v">${names.length - demoted.length}</div><div class="k">main cast</div></div>
        <div class="stat"><div class="v">${demoted.length}</div><div class="k">supporting</div></div>
        <div class="stat"><div class="v" ${losing.length ? html`style="color:var(--warn)"` : ""}>${losing.length}</div><div class="k">would lose a voice</div></div></div>
      ${t.note ? html`<div class="note ${t.chunking.complete ? "" : "warn"}">${t.note}</div>` : ""}
      ${losing.length ? html`<div class="qc-sec" style="margin-top:12px"><b style="color:var(--warn)">Would lose an already-generated voice</b> <span class="small muted">-- they will sound different from any chapter already rendered</span>${losing.map(row)}</div>` : ""}
      ${gaining.length ? html`<div class="qc-sec" style="margin-top:12px"><b>Would be promoted</b> <span class="small muted">-- and need a voice generated</span>${gaining.map(row)}</div>` : ""}
      ${!losing.length && !gaining.length ? html`<div class="note">No character changes tier at these numbers.</div>` : ""}`;
  }
  const field = (id, label, value, step, hint) => html`<div class="field" style="margin-top:12px"><label>${label}</label>
    <div class="row" style="flex-wrap:nowrap"><input type="range" class="range" data-tier="${id}" min="0" max="${id === "minChars" ? 20000 : 30}" step="${step}" value="${value}">
      <input class="input mono" data-tier="${id}" style="width:96px" value="${value}"></div><div class="note">${hint}</div></div>`;
  return html`<div class="grid-2">
    <div class="card card-pad">
      <h2>Who gets their own voice ${tip("A main-cast character gets an individual voice (and, in Qwen, an emotion pack); supporting characters share one of the 13 archetype voices.")}</h2>
      <p class="small muted" style="margin:6px 0 0">Stay main cast only if both are true -- failing either one demotes.</p>
      ${field("minChars", "Minimum spoken characters", tier.minChars, 100, "Below this a character is demoted, however many chapters it appears in.")}
      ${field("minChapters", "Minimum chapters", tier.minChapters, 1, "Must appear in at least this many, however much it says there.")}
      <div class="row" style="margin-top:18px"><button class="btn" id="tier-compute">Compute cast</button>
        <button class="btn primary" id="tier-apply" ${t?.chunking?.complete ? "" : html`disabled title="${t ? "Finish scene chunking first, or characters in the unchunked chapters count as zero lines" : "Compute the cast first"}"`}>Apply split</button></div>
    </div>
    <div class="card card-pad"><h3 style="margin-bottom:12px">Preview of the split</h3>${preview}</div>
  </div>
  <div class="row" style="margin-top:16px"><span class="spacer"></span>
    <button class="btn sm danger" id="tier-discard" title="Deletes the individual voices of characters now in the supporting cast; their seeds are kept">Discard individual voices of the supporting cast…</button></div>`;
}

async function tierClick(e) {
  const hit = sel => e.target.closest(sel);
  let b;
  if ((b = hit("#tier-compute"))) {
    b.disabled = true;
    try {
      const r = await api("/api/characters/line-counts");
      const unmatched = Object.keys(r.unmatched || {}).length;
      const chunking = r.chunking || { complete: true };
      tier.tally = { counts: r.counts, chars: r.chars || {}, chapters: r.chapters || {}, chunking,
        note: `Tallied ${Object.keys(r.counts).length} characters${unmatched ? ` (${unmatched} unmatched speaker labels -- see Speakers)` : ""}.`
          + (chunking.complete ? "" : ` Scene chunking is only ${chunking.done}/${chunking.total}: Apply is off until it finishes, or characters in the unchunked chapters would be demoted.`) };
    } catch (err) { toast(err.message); }
    draw();
    return;
  }
  if (hit("#tier-apply")) {
    if (!(await confirmDialog({ title: "Apply this split?", confirm: "Apply split",
      text: `Every character is reclassified: staying main cast needs at least ${tier.minChars} spoken characters AND at least ${tier.minChapters} chapters -- failing either means a shared archetype voice.` }))) return;
    try {
      const r = await api("/api/characters/classify-cast", { json: { min_chars: tier.minChars, min_chapters: tier.minChapters } });
      const sup = r.applied.filter(a => a.voice_mode === "archetype").length;
      log(`Split applied: ${r.applied.length - sup} main cast, ${sup} supporting.${(r.walk_ons || []).length ? ` Demoted as walk-ons: ${r.walk_ons.join(", ")}.` : ""}`, "ok");
      app.settings = await api("/api/projects/settings").catch(() => app.settings);
      await tierRefresh(); draw(); loadSummary();
    } catch (err) { toast(err.message); }
    return;
  }
  if (hit("#tier-discard")) {
    const n = tier.characters.filter(c => c.voice_mode === "archetype").length;
    if (!n) { toast("No supporting cast yet -- apply a split first."); return; }
    if (!(await confirmDialog({ title: "Discard the supporting cast's own voices?", danger: true, confirm: "Discard voices",
      text: `Deletes the individually generated voice files (neutral clip and emotion pack) of all ${n} supporting characters. Their seeds are kept, so a voice can be regenerated later.` }))) return;
    const payload = await start("/api/characters/discard-unused-voices", undefined, "discard_voices").catch(err => { toast(err.message); return null; });
    if (payload?.status === "done") log(`Discarded voices for ${payload.result.discarded.length} characters; ${payload.result.untouched.length} had nothing to remove.`, "ok");
    loadSummary();
  }
}

BUILT.tiering = { draw: tierDraw, refresh: tierRefresh, click: tierClick };

// =============================================================================
// Vocal events (Breeze only)
// =============================================================================
const vocal = { think: null };

async function vocalRefresh() {
  await loadReadiness();
  if (vocal.think === null) vocal.think = thinkingDefault("chunk", false);
}

// Guessed ("implied") events per book; the text's own ("he said, laughing") are always kept.
const DENSITY_LABEL = { off: "Off", few: "Few", normal: "Normal", more: "More", extreme: "Extreme" };

function densityPicker(v) {
  const per = v.densities || {};
  return html`<div class="row" style="gap:8px;margin-top:12px;flex-wrap:wrap"><span class="small">Guessed events</span>
    <div class="seg">${Object.keys(DENSITY_LABEL).map(k => html`<button data-ve-density="${k}" class="${v.density === k ? "on" : ""}"
      title="${per[k] ? `At most one per ${per[k]} dialogue lines of a chapter` : "None: only sounds the text names"}">${DENSITY_LABEL[k]}</button>`)}</div>
    ${tip("How many sounds the model may add where the text names none, at a moment that calls for one. Sounds the narration names (“he said, laughing”) are always added. Lowering it picks again from what the model already proposed, with no model call; raising it past what a chapter was asked for needs Add vocal events, which keeps the events already there. Extreme also lets a character repeat a sound within a chapter.")}</div>`;
}

function vocalDraw() {
  const v = readiness?.vocal_events;
  if (!v) return html`<div class="card empty">Vocal events are a Breeze feature, and need scripts first.</div>`;
  const reworded = v.reworded || 0, below = v.below || 0;
  const total = v.done + reworded + below + v.stale + v.missing, todo = reworded + below + v.stale + v.missing;
  const pct = total ? Math.round(((v.done + reworded) / total) * 100) : 0;
  return html`<div class="card hero">
    <div class="ring" style="--p:${pct}"><div><b>${pct}%</b><small>${v.done + reworded}/${total} ch</small></div></div>
    <div class="txt"><h2>Vocal events <span class="tag">Breeze only</span> ${tip("The model names a sound and where it goes; code inserts it into the speaker's own line, on a layer of its own above the Breeze rewrites. Qwen never reads it -- it would say the word aloud.")}</h2>
      <div class="small muted" style="margin-top:4px">Add sounds like <code>(laughing)</code> or <code>(sighs)</code> to the speakers' own lines.</div>
      <div class="small" style="margin-top:6px">${v.events} events, ${v.implied} of them guessed${reworded ? html` · <b>${reworded}</b> chapter${reworded === 1 ? " has" : "s have"} reworded lines (only those are checked again)` : ""}${below ? html` · <b>${below}</b> need${below === 1 ? "s" : ""} more for this density` : ""}${v.stale ? html` · <b>${v.stale}</b> re-chunked, redone whole` : ""}${v.missing ? ` · ${v.missing} not done yet` : ""}.</div>
      ${densityPicker(v)}
      <div style="margin-top:12px"><label class="think"><button class="switch ${vocal.think ? "on" : ""}" data-ro-ok id="vocal-think" aria-label="Thinking"></button><span>Thinking</span></label></div></div>
    <div class="row"><button class="btn lg primary" id="vocal-run" ${todo ? "" : "disabled"}>Add vocal events</button>
      <button class="btn" id="vocal-redo" ${total ? "" : "disabled"} title="Recompute every chapter, including the ones already done">Redo all chapters</button>
      ${v.events || v.stale ? html`<button class="btn danger" id="vocal-remove" title="Guessed ones and those the text names">Remove all vocal events…</button>` : ""}</div>
  </div>
  ${vocalChapters(v.chapters || [])}`;
}

const VOCAL_STATE = { done: ["ok", "done"], reworded: ["warn", "reworded"], below: ["warn", "needs more"],
  stale: ["warn", "re-chunked"], missing: ["", "not done"] };

// Every chapter, opened as a diff of the script against what Breeze reads.
function vocalChapters(rows) {
  if (!rows.length) return "";
  const ends = rows.reduce((n, r) => n + r.at_end, 0);
  return html`<div class="card">
    <div class="card-head"><h2>Chapters</h2><span class="sub">Open one to see every line Breeze reads differently from the script${ends ? html` · <b>${ends}</b> line${ends === 1 ? "" : "s"} end on a sound` : ""}</span></div>
    <div class="list-head ve-li"><span>Chapter</span><span>Events</span><span>Guessed</span><span>End on a sound</span><span></span></div>
    <div class="list">${rows.map(r => {
      const [cls, word] = VOCAL_STATE[r.status] || ["", r.status];
      return html`<div class="li ve-li" data-ve-label="${r.label}" tabindex="0" role="button" aria-label="Chapter ${r.label}">
        <span class="row" style="gap:8px;min-width:0"><b>${r.label}</b><span class="tag ${cls}"
          ${r.status === "reworded" ? html`title="${r.reworded} line${r.reworded === 1 ? "" : "s"} changed since the events were added; their events are checked again, the rest are kept"` : ""}>${r.status === "reworded" ? `${r.reworded} line${r.reworded === 1 ? "" : "s"} reworded` : word}</span></span>
        ${["stale", "missing"].includes(r.status) ? html`<span class="mono">–</span><span class="mono">–</span>` : html`<span class="mono">${r.events}</span><span class="mono">${r.implied}</span>`}
        <span class="mono">${r.at_end ? html`<span class="tag warn">${r.at_end}</span>` : "0"}</span><span class="muted">›</span></div>`;
    })}</div>
  </div>`;
}

const LAYER_TAG = { rewrite: "info", "breeze rewrite": "accent", event: "ok" };

async function vocalDiff(label) {
  let r;
  try { r = await api(`/api/breeze/vocal-events/diff?label=${encodeURIComponent(label)}`); } catch (e) { toast(e.message); return; }
  const ends = r.rows.filter(x => x.at_end).length;
  const row = x => {
    const [b, a] = wordDiff(x.before, x.after), ev = x.event;
    return html`<div class="ve-row" ${x.at_end ? "data-at-end" : ""}><div class="dl h">line ${x.index} · ${x.speaker || ""}
        ${joinHtml(x.layers.map(l => html`<span class="tag ${LAYER_TAG[l] || ""}">${l}</span>`), " ")}
        ${ev ? html`<span class="mono">${ev.tag || ""}</span> ${ev.source || ""}${ev.source === "implied" ? ` · strength ${ev.strength}` : ""}` : ""}
        ${x.at_end ? html`<span class="tag warn">ends on a sound</span>` : ""}</div>
      <div style="display:grid;grid-template-columns:1fr 1fr"><div class="dl">${b}</div><div class="dl" style="border-left:1px solid var(--border)">${a}</div></div></div>`;
  };
  const el = openModal({
    title: html`Chapter ${label} — ${r.rows.length} line${r.rows.length === 1 ? "" : "s"} changed`, wide: true,
    lede: html`The chunked script on the left, what Breeze reads on the right, with every layer applied: the shared rewrites, the Breeze rewrites and the vocal events.${r.stale ? html` <b>${r.stale}</b> event${r.stale === 1 ? "" : "s"} no longer appl${r.stale === 1 ? "ies" : "y"} -- ${r.stale === 1 ? "its line" : "their lines"} changed since; Add vocal events checks those lines again and keeps the rest.` : ""}`,
    body: r.rows.length ? html`${ends ? html`<label class="small row" style="gap:6px;margin-bottom:10px"><input type="checkbox" class="cb" id="ve-ends"> Only the ${ends} line${ends === 1 ? "" : "s"} ending on a sound</label>` : ""}
      <div class="diff" id="ve-diff">${r.rows.map(row)}</div>`
      : html`<div class="empty">Breeze reads this chapter exactly as the script has it.</div>`,
    footer: html`<button class="btn" data-close>Close</button>`,
  });
  el.querySelector("#ve-ends")?.addEventListener("change", e => {
    el.querySelectorAll("#ve-diff .ve-row:not([data-at-end])").forEach(n => { n.hidden = e.target.checked; });
  });
}

async function vocalClick(e) {
  const hit = sel => e.target.closest(sel);
  if (hit("#vocal-think")) { vocal.think = !vocal.think; draw(); return; }
  const density = hit("[data-ve-density]");
  if (density) {
    if (density.classList.contains("on")) return;
    try {
      const r = await api("/api/breeze/vocal-events/density", { json: { density: density.dataset.veDensity } });
      toast(`Density ${DENSITY_LABEL[r.density]}: ${r.reselected} chapter${r.reselected === 1 ? "" : "s"} picked again from stored proposals`
        + (r.need_run ? `; ${r.need_run} need Add vocal events for more` : "") + ".");
    } catch (err) { toast(err.message); }
    await vocalRefresh(); draw(); loadSummary();
    return;
  }
  const chapter = hit("[data-ve-label]");
  if (chapter) { vocalDiff(chapter.dataset.veLabel); return; }
  if (hit("#vocal-remove")) {
    const v = readiness.vocal_events;
    if (!(await confirmDialog({ title: "Remove all vocal events?", confirm: "Remove all", danger: true,
      text: `Removes all ${v.events} sounds, the ${v.implied} guessed ones and the ${v.events - v.implied} the text names. Your rewrites stay. `
        + "Audio already rendered keeps its sounds until you render those chapters again; only the lines that had one are redone. "
        + "Undo brings them back until the app is closed; after that, Add vocal events has to run again. To drop only the guessed ones, set Guessed events to Off instead." }))) return;
    try {
      const r = await api("/api/breeze/vocal-events/remove", { method: "POST" });
      log(`Removed ${r.events} vocal events from ${r.chapters} chapters. Render those chapters again to take the sounds out of the audio.`, "ok");
    } catch (err) { toast(err.message); }
    await vocalRefresh(); draw(); loadSummary();
    return;
  }
  const redo = !!hit("#vocal-redo");
  if (!redo && !hit("#vocal-run")) return;
  if (redo && !(await confirmDialog({ title: "Redo vocal events for every chapter?", confirm: "Redo all",
    text: "The current events are replaced. Chapters whose events change re-render those lines." }))) return;
  e.target.closest("button").disabled = true;
  await start(`/api/breeze/vocal-events?reasoning_effort=${vocal.think ? "low" : "none"}&force=${redo}`, undefined, "vocal_events").catch(err => toast(err.message));
  await vocalRefresh(); draw(); loadSummary();
}

BUILT.vocal = { draw: vocalDraw, refresh: vocalRefresh, click: vocalClick };

// =============================================================================
// Rewrites -- plain-English edits, reviewed as a diff before they count
// =============================================================================
const rw = { data: null, scope: "both", open: new Set(), think: null, outcome: null, all: false };
const rwScope = () => (app.backend === "breeze" ? rw.scope : "both");

async function rwRefresh() {
  rw.data = await api("/api/enhancements").catch(e => ({ error: e.message }));
  if (rw.think === null) rw.think = thinkingDefault("enhance", false);
}

function rwDraw() {
  const d = rw.data || {};
  if (d.error) return html`<div class="card empty">${d.error}</div>`;
  const scope = rwScope();
  const layer = scope === "breeze" ? (d.breeze || {}) : d;
  const prompts = (d.prompts || []).filter(x => (x.scope || "both") === scope);
  const pending = layer.pending || { chapters: [], lines: 0 }, accepted = layer.accepted || { chapters: [], lines: 0 };
  const review = reviewState(pending, accepted);
  const complete = (d.chunking || {}).complete !== false;
  const active = prompts.filter(x => x.enabled !== false);
  const refused = prompts.map((x, i) => (x.check && x.check.ok === false ? i + 1 : 0)).filter(Boolean);
  const inc = layer.incremental || { covered: 0, to_run: 0, applied: 0 };
  const runBlock = !active.length ? "Enable at least one prompt first"
    : !complete ? "Finish scene chunking first -- unchunked chapters would silently be skipped"
    : pending.lines ? `${pending.lines} rewritten lines are waiting for review. Accept or Reject them first -- running again would discard them.`
    : !rw.all && inc.covered && !inc.to_run ? "Every chapter in range already has this pass, and nothing changed since. Turn on Re-run every chapter to redo it." : "";
  const chapters = d.chapters || [];
  const card = (x, i) => {
    const on = x.enabled !== false, open = rw.open.has(x.id), span = x.span || {};
    const chk = x.check;
    const verdict = chk?.ok === true ? html`<span class="tag ok" title="The model said it will apply this">pre-flight ok</span>`
      : chk?.ok === false ? html`<span class="tag danger" title="${chk.reason}">refused</span>` : chk ? html`<span class="tag" title="${chk.reason}">unclear</span>` : html`<span class="tag">not checked</span>`;
    const range = x.stale_span ? html`<span class="tag danger" title="This range names a chapter that no longer exists, so the prompt covers nothing. Pick it again.">range is stale -- covers 0 chapters</span>`
      : (span.from || span.to) ? html`<span class="tag">${span.from || "start"} → ${span.to || "end"} · ${x.covers_chapters} chapters</span>` : "";
    return html`<div class="card card-pad" style="${on ? "" : "opacity:.55"}">
      <div class="row" style="flex-wrap:nowrap;align-items:flex-start">
        <span class="mono muted small" style="padding-top:2px;width:18px">${i + 1}</span>
        <div style="flex:1;min-width:0"><div style="white-space:pre-wrap">${x.text}</div>
          <div class="row" style="gap:6px;margin-top:8px">${verdict}${range}${on ? "" : html`<span class="tag">disabled</span>`}</div></div>
        <button class="btn sm ghost" data-ro-ok data-rw-open="${x.id}" title="Edit, reorder or limit to a range of chapters">${open ? "Close" : "Edit"}</button>
        <button class="switch ${on ? "on" : ""}" data-rw-toggle="${x.id}" title="${on ? "Disable this pass without deleting it" : "Enable this pass"}" aria-label="Enabled"></button>
        <button class="btn sm icon ghost" data-rw-del="${x.id}" title="Remove">✕</button></div>
      ${open ? html`<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border);display:flex;flex-direction:column;gap:10px">
        <textarea class="input" rows="3" data-rw-text="${x.id}">${x.text}</textarea>
        <div class="row"><span class="small muted">Apply from</span>
          <select class="input" style="width:200px" data-rw-from="${x.id}"><option value="">the book's start</option>${chapters.map(c => html`<option ${c === span.from ? "selected" : ""}>${c}</option>`)}</select>
          <span class="small muted">to</span>
          <select class="input" style="width:200px" data-rw-to="${x.id}"><option value="">the book's end</option>${chapters.map(c => html`<option ${c === span.to ? "selected" : ""}>${c}</option>`)}</select></div>
        <div class="note">Leave both open for the whole book. A range means the pass reads only those chapters, so a spot fix costs a handful of calls instead of hundreds.</div>
        <div class="row"><button class="btn sm primary" data-rw-save="${x.id}" title="Editing the text clears its pre-flight verdict, which was taken against the old wording">Save</button>
          <button class="btn sm" data-rw-move="-1" data-rw-id="${x.id}" ${i ? "" : "disabled"}>↑ Earlier</button>
          <button class="btn sm" data-rw-move="1" data-rw-id="${x.id}" ${i < prompts.length - 1 ? "" : "disabled"}>↓ Later</button>
          <span class="small muted">Order is priority inside one combined instruction; moving a prompt invalidates nothing.</span></div></div>` : ""}
    </div>`;
  };
  const status = [
    pending.lines ? html`<b>${pending.lines}</b> lines rewritten across ${pending.chapters.length} chapters, waiting for review -- narration is unaffected until you Accept.` : "",
    review.reviewable && !review.lines ? `The pass finished ${review.completed} chapter${review.completed === 1 ? "" : "s"} with nothing to change. Accept records ${review.completed === 1 ? "it" : "them"} as done, so the next run skips ${review.completed === 1 ? "it" : "them"}${review.retracts ? ` -- and removes the earlier accepted edits of ${review.retracts} of them` : ""}.` : "",
    accepted.lines ? `Live: ${accepted.lines} lines across ${accepted.chapters.length} chapters narrate from rewritten text.` : "",
    accepted.echoed ? `${accepted.echoed} of them ${accepted.echoed === 1 ? "has" : "have"} a speaker name the model echoed in front of the line; it is left out when the line is read.` : "",
    !review.reviewable && !accepted.lines && prompts.length ? "Saved, but not applied yet -- narration reads the original script." : "",
  ].filter(Boolean);
  return html`
  <div class="card">
    <div class="card-head"><h2>Rewrite passes</h2><span class="sub">Plain-English edits to the script, reviewed as a diff before they count.</span>
      ${tip("Every enabled prompt is applied together, as one instruction, over every chapter in its range. Only a line's text can change -- never its speaker, emotion or position -- and an edit that drops words, answers for the wrong line or adds brackets is refused (#46).")}
      <span class="spacer"></span>
      ${app.backend === "breeze" ? html`<div class="seg" style="width:260px"><button data-ro-ok data-rw-scope="both" class="${scope === "both" ? "on" : ""}">All narration</button><button data-ro-ok data-rw-scope="breeze" class="${scope === "breeze" ? "on" : ""}">Breeze only</button></div>` : ""}</div>
    <div class="card-pad stack">
      ${scope === "breeze" ? html`<div class="small muted">A second layer for edits only Breeze can perform -- inline vocal events like “(laughing) Yes!”, which Qwen would read aloud. It applies on top of the shared layer.</div>` : ""}
      ${joinHtml(prompts.map(card), "") || html`<div class="empty">${scope === "breeze" ? "No Breeze-only passes yet. Breeze narrates the same text as every backend." : "No rewrite passes yet. Narration uses the chunked script as it is."}</div>`}
      <div class="row">
        <button class="btn sm" id="rw-add">＋ Add prompt</button>
        <button class="btn sm ghost" id="rw-import" title="Copy prompts written for another project's book">Import from another project…</button>
        ${scope === "breeze" && d.vocal_events_prompt && !prompts.some(x => x.text === d.vocal_events_prompt) ? html`<button class="btn sm" id="rw-add-events" title="A ready-made prompt: narration like “he said, laughing” becomes “(laugh)” on the speaker's own line">＋ Add vocal-events prompt</button>` : ""}
        <span class="spacer"></span>
        <label class="think" title="Off: only chapters whose script, prompt text or range changed since the pass was accepted run again. On: every chapter in range, e.g. to redo the book with thinking."><button class="switch ${rw.all ? "on" : ""}" data-ro-ok id="rw-all" aria-label="Re-run every chapter"></button><span>Re-run every chapter</span></label>
        <label class="think"><button class="switch ${rw.think ? "on" : ""}" data-ro-ok id="rw-think" aria-label="Thinking"></button><span>Thinking</span></label>
        <button class="btn" id="rw-check" ${prompts.length ? "" : "disabled"} title="Ask the model up front whether it will apply each prompt">Check prompts</button>
        <button class="btn primary" id="rw-run" ${runBlock ? html`disabled title="${runBlock}"` : ""} data-refused="${refused.join(",")}">${pending.lines ? "Apply prompts (review pending first)" : "Apply prompts"}</button>
      </div>
      ${status.length ? html`<div class="small">${joinHtml(status, html`<br>`)}</div>` : ""}
      ${rw.outcome ? html`<div class="callout ${rw.outcome.warn ? "warn" : "info"}">${rw.outcome.warn ? I.warn : I.info}<div class="body">${rw.outcome.html}</div></div>` : ""}
      ${review.diff || review.reviewable ? html`<div class="row">
        ${review.diff ? html`<button class="btn" data-ro-ok id="rw-diff" data-state="${review.diff}">Review ${review.diff === "pending" ? "the pending" : "the accepted"} changes</button>` : ""}
        ${review.reviewable ? html`<button class="btn primary" id="rw-accept">Accept</button><button class="btn" id="rw-reject">Reject</button>` : ""}</div>` : ""}
    </div>
  </div>
  <div class="row" style="margin-top:16px"><span class="spacer"></span>
    <button class="btn sm danger" id="rw-discard" ${prompts.length || pending.lines || accepted.lines ? "" : "disabled"}>Discard every prompt and rewritten script…</button></div>`;
}

// Word-level diff, so a one-word edit in a 300-character line is visible.
function wordDiff(before, after) {
  const A = before.split(/(\s+)/), B = after.split(/(\s+)/), n = A.length, m = B.length;
  const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) dp[i][j] = A[i] === B[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  let i = 0, j = 0, a = "", b = "";
  while (i < n && j < m) {
    if (A[i] === B[j]) { a += esc(A[i]); b += esc(B[j]); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) a += `<mark class="del">${esc(A[i++])}</mark>`;
    else b += `<mark class="add">${esc(B[j++])}</mark>`;
  }
  while (i < n) a += `<mark class="del">${esc(A[i++])}</mark>`;
  while (j < m) b += `<mark class="add">${esc(B[j++])}</mark>`;
  // Built as strings for speed (a long line is thousands of tokens), every
  // token escaped on the way in -- hence raw.
  return [raw(a), raw(b)];
}

async function rwDiff(stateName) {
  let r;
  try { r = await api(`/api/enhancements/diff?state=${stateName}&scope=${rwScope()}`); } catch (e) { toast(e.message); return; }
  openModal({
    title: `${r.total} rewritten line${r.total === 1 ? "" : "s"} — ${stateName}`, wide: true,
    lede: `Original on the left, rewritten on the right. Only the text changes; speaker, emotion and line order are never touched.${r.total > r.rows.length ? ` Showing the first ${r.rows.length}.` : ""}`,
    body: html`<div class="diff">${r.rows.map(x => {
      const [b, a] = wordDiff(x.before || "", x.after || "");
      return html`<div class="dl h">${x.label} · line ${x.index} · ${x.speaker}</div>
        <div style="display:grid;grid-template-columns:1fr 1fr"><div class="dl">${b}</div><div class="dl" style="border-left:1px solid var(--border)">${a}</div></div>`;
    })}</div>`,
    footer: html`<button class="btn" data-close>Close</button>`,
  });
}

// Prompts written for another project's book (#50). Shown in full and ticked
// one by one: a prompt changes what gets narrated, and one written against an
// author's tic is no use here. Only the instruction comes across -- for the
// whole book, not the other book's chapter range -- never its edits.
async function rwImportModal() {
  let data;
  try { data = await api("/api/enhancements/import-sources"); } catch (e) { toast(e.message); return; }
  const sources = data.sources || [];
  const el = openModal({
    title: "Import rewrite prompts", wide: true,
    lede: "Prompts from your other projects. Tick the ones that fit this book: each comes across as an instruction for the whole book, switched on. "
      + "Its edits in the other book are not copied -- run the pass here to make them.",
    body: sources.length ? joinHtml(sources.map(src => html`<div style="margin-bottom:14px"><b>${src.project}</b> <span class="small muted">${src.book}</span>
        ${src.prompts.map(pr => html`<label class="card-row" style="grid-template-columns:auto 1fr;cursor:pointer;margin-top:6px">
          <input type="checkbox" class="cb" data-imp-project="${src.project}" data-imp-id="${pr.id}">
          <div><div style="white-space:pre-wrap">${pr.text}</div>
            <div class="small muted" style="margin-top:4px">${pr.scope === "breeze" ? "Breeze only" : "All narration"}${pr.enabled ? "" : " · switched off there"}</div></div></label>`)}</div>`), "")
      : html`<div class="empty">None of your other projects has rewrite prompts yet.</div>`,
    footer: html`<span class="small muted" id="imp-status"></span><span class="spacer"></span><button class="btn" data-close>Cancel</button>
      ${sources.length ? html`<button class="btn primary" id="imp-go">Import selected</button>` : ""}`,
  });
  el.querySelector("#imp-go")?.addEventListener("click", async () => {
    const byProject = new Map();
    for (const box of el.querySelectorAll("[data-imp-id]:checked")) {
      byProject.set(box.dataset.impProject, [...(byProject.get(box.dataset.impProject) || []), box.dataset.impId]);
    }
    if (!byProject.size) { el.querySelector("#imp-status").textContent = "Nothing ticked."; return; }
    let added = 0, skipped = 0;
    try {
      for (const [project, ids] of byProject) {
        const r = await api("/api/enhancements/import", { json: { project, ids } });
        added += r.added; skipped += r.skipped;
      }
    } catch (e) { toast(e.message); return; }
    closeModal();
    toast(`${added} prompt${added === 1 ? "" : "s"} imported${skipped ? `, ${skipped} already here` : ""}.`);
    await rwRefresh(); draw();
  });
}

function rwAddModal() {
  const el = openModal({
    title: "Add a rewrite pass",
    lede: "Describe the edit in plain English, as you would to a copy editor. Every prompt is applied together in one pass, so scope it in the sentence itself -- “for Orin's lines, …” -- and the model works it out.",
    body: html`<textarea class="input" id="rw-new" rows="5" placeholder="e.g. Replace abbreviations with spoken forms: m'lord becomes My lord, STR. becomes Strength, 1/10 becomes one out of ten."></textarea>`,
    footer: html`<button class="btn" data-close>Cancel</button><button class="btn primary" id="rw-new-save" disabled>Save prompt</button>`,
  });
  const text = el.querySelector("#rw-new"), save = el.querySelector("#rw-new-save");
  text.addEventListener("input", () => { save.disabled = !text.value.trim(); });
  text.focus();
  save.addEventListener("click", async () => {
    save.disabled = true;
    try {
      await api("/api/enhancements", { json: { text: text.value.trim(), scope: rwScope() } });
      closeModal();
      await rwRefresh(); draw();
    } catch (e) { toast(e.message); save.disabled = false; }
  });
}

async function rwClick(e) {
  const hit = sel => e.target.closest(sel);
  let b;
  const patch = async (id, payload) => {
    try { await api(`/api/enhancements/${encodeURIComponent(id)}`, { method: "PATCH", json: payload }); await rwRefresh(); draw(); }
    catch (err) { toast(err.message); }
  };
  if ((b = hit("[data-rw-scope]"))) { rw.scope = b.dataset.rwScope; draw(); return; }
  if ((b = hit("[data-rw-open]"))) { const id = b.dataset.rwOpen; rw.open.has(id) ? rw.open.delete(id) : rw.open.add(id); draw(); return; }
  if ((b = hit("[data-rw-toggle]"))) {
    const x = (rw.data.prompts || []).find(y => y.id === b.dataset.rwToggle);
    patch(x.id, { enabled: x.enabled === false }); return;
  }
  if ((b = hit("[data-rw-del]"))) {
    if (!(await confirmDialog({ title: "Remove this rewrite pass?", confirm: "Remove", text: "Accepted changes stay in the scripts until a new pass replaces them." }))) return;
    try { await api(`/api/enhancements/${encodeURIComponent(b.dataset.rwDel)}`, { method: "DELETE" }); await rwRefresh(); draw(); } catch (err) { toast(err.message); }
    return;
  }
  if ((b = hit("[data-rw-save]"))) {
    const id = b.dataset.rwSave, q = sel => root.querySelector(`[${sel}="${CSS.escape(id)}"]`);
    patch(id, { text: q("data-rw-text").value.trim(), span: { from: q("data-rw-from").value || null, to: q("data-rw-to").value || null } });
    return;
  }
  if ((b = hit("[data-rw-move]"))) { patch(b.dataset.rwId, { move: Number(b.dataset.rwMove) }); return; }
  if (hit("#rw-add")) { rwAddModal(); return; }
  if (hit("#rw-import")) { rwImportModal(); return; }
  if (hit("#rw-add-events")) {
    try { await api("/api/enhancements", { json: { text: rw.data.vocal_events_prompt, scope: "breeze" } }); await rwRefresh(); draw(); } catch (err) { toast(err.message); }
    return;
  }
  if (hit("#rw-think")) { rw.think = !rw.think; draw(); return; }
  if (hit("#rw-all")) { rw.all = !rw.all; draw(); return; }
  if ((b = hit("#rw-check"))) {
    b.disabled = true; b.textContent = "Asking the model…";
    try { await api("/api/enhancements/check", { json: { reasoning_effort: rw.think ? "low" : "none", scope: rwScope() } }); } catch (err) { toast(err.message); }
    await rwRefresh(); draw();
    return;
  }
  if ((b = hit("#rw-run"))) {
    const refused = b.dataset.refused;
    const d = rw.data || {}, inc = (rwScope() === "breeze" ? (d.breeze || {}) : d).incremental || {};
    const count = rw.all ? `All ${inc.covered} chapters in range run again.`
      : `${inc.to_run} of ${inc.covered} chapters need this pass${inc.applied ? ` (${inc.applied} already applied)` : ""}.`;
    if (!(await confirmDialog({ title: "Apply every enabled prompt?", confirm: "Apply prompts",
      text: (refused ? `Pre-flight: prompt ${refused} was refused by the model; running anyway may leave that edit unapplied.\n\n` : "")
          + `${count} One combined pass over each. It uses the LLM, which shares the GPUs with the TTS servers -- run it before narrating, not alongside.\n\nNothing changes until you review the diff and Accept.` }))) return;
    b.disabled = true;
    const payload = await start("/api/enhancements/run", { reasoning_effort: rw.think ? "low" : "none", scope: rwScope(), all: rw.all }, "enhance").catch(err => { toast(err.message); return null; });
    const r = payload?.result || {};
    rw.outcome = r.refused ? { warn: true, html: html`<b>The model refused this instruction.</b> Nothing was changed. It said: <i>${r.refusal_text || ""}</i><br>Reword the prompt -- how strictly a request like this is refused depends on its wording.` }
      : payload?.status === "done" ? { warn: !!(r.refused_batches || (r.incomplete || []).length || r.rejected), html: joinHtml([
          `${r.total_changes} lines rewritten across ${(r.chapters || []).length} chapters.` + (r.skipped ? ` ${r.skipped} chapters already had this pass and were skipped.` : ""),
          r.refused_batches ? html`<b>Partly refused:</b> ${r.refused_batches} of ${r.total_batches} batches were declined, so parts of the book were left unchanged -- the diff will look fine, it will just be incomplete.` : "",
          (r.incomplete || []).length ? html`<b>${r.incomplete.length} chapter${r.incomplete.length === 1 ? " was" : "s were"} left as ${r.incomplete.length === 1 ? "it was" : "they were"}</b> because part of ${r.incomplete.length === 1 ? "it" : "them"} failed: ${r.incomplete.slice(0, 10).join(", ")}. Run the pass again for ${r.incomplete.length === 1 ? "it" : "them"}.${
            r.incomplete.slice(0, 5).filter(l => r.incomplete_reasons?.[l]).map(l => html`<div class="small muted mono" style="margin-top:4px">${l}: ${r.incomplete_reasons[l]}</div>`)}` : "",
          r.rejected ? `${r.rejected} rewrites were refused because they dropped words, answered for the wrong line or added brackets; those lines keep their text.` : "",
        ].filter(Boolean), html`<br>`) } : null;
    await rwRefresh(); draw();
    return;
  }
  if ((b = hit("#rw-diff"))) { rwDiff(b.dataset.state); return; }
  if (hit("#rw-accept")) {
    const d = rw.data || {}, layer = rwScope() === "breeze" ? (d.breeze || {}) : d;
    const review = reviewState(layer.pending || {}, layer.accepted || {});
    if (!(await confirmDialog({ title: "Accept the rewrite?", confirm: "Accept",
      text: (review.lines ? "Narration reads the rewritten text from now on. Chapters already rendered re-render the lines whose text changed."
                          : `The pass changed no line. Accepting records its ${review.completed} chapter(s) as done, so the next run skips them.`)
          + (review.retracts ? `\n\n${review.retracts} chapter(s) the pass found nothing to change in lose their earlier accepted edits.` : "") }))) return;
    try { const r = await api(`/api/enhancements/accept?scope=${rwScope()}`, { method: "POST" }); log(`Accepted ${r.accepted} chapter patches.`, "ok"); rw.outcome = null; }
    catch (err) { toast(err.message); }
    await rwRefresh(); draw(); loadSummary();
    return;
  }
  if (hit("#rw-reject")) {
    if (!(await confirmDialog({ title: "Throw this rewrite away?", confirm: "Reject", danger: true, text: "The prompts stay, so you can edit them and run again." }))) return;
    try { await api(`/api/enhancements/reject?scope=${rwScope()}`, { method: "POST" }); rw.outcome = null; } catch (err) { toast(err.message); }
    await rwRefresh(); draw();
    return;
  }
  if (hit("#rw-discard")) {
    if (!(await confirmDialog({ title: "Discard every prompt and rewritten script?", confirm: "Discard all", danger: true,
      text: "Narration goes back to the original chunked text. The original scripts are untouched either way." }))) return;
    try { const r = await api("/api/enhancements/discard-all", { method: "POST" }); log(`Discarded every prompt and ${r.enhanced_files_removed} rewritten scripts.`, "warn"); rw.outcome = null; }
    catch (err) { toast(err.message); }
    await rwRefresh(); draw(); loadSummary();
  }
}

BUILT.rewrites = { draw: rwDraw, refresh: rwRefresh, click: rwClick };

// =============================================================================
// shared events
// =============================================================================
document.addEventListener("click", async e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  const hit = sel => e.target.closest(sel);
  let b;
  if ((b = hit("[data-tab]"))) {
    tab = b.dataset.tab;
    try { localStorage.setItem("v2.text.tab", tab); } catch { /* private window */ }
    await (BUILT[tab]?.refresh || (() => {}))();
    draw();
    return;
  }
  if ((b = hit("[data-goto]"))) { location.hash = `#/${b.dataset.goto}`; return; }
  if (hit("#step-fresh")) {
    if (!cast.book) await castRefresh();
    const choice = await startFreshModal();
    if (!choice) return;
    try {
      await api(`/api/characters/reset?scripts=${choice.scripts}`, { method: "POST" });
      log(`Step 2 reset: character data deleted${choice.scripts ? ", and the scene-chunking scripts" : "; the scripts were kept"}. Run Extract characters to start again.`, "warn");
      cast.selected = null; cast.checked.clear(); cast.drafts = {};
      tab = "cast";
      await castRefresh(); draw(); loadSummary();
    } catch (err) { toast(err.message); }
    return;
  }
  if ((b = hit("[data-fold]"))) {
    const page = b.dataset.fold, into = root.querySelector(`[data-fold-into="${CSS.escape(page)}"]`)?.value;
    if (!into) { toast("Pick the character this page belongs to."); return; }
    b.disabled = true;
    try {
      const r = await api("/api/characters/fold-page", { json: { page, into } });
      log(`${page} folded into ${into}: ${r.clusters_folded} cluster(s) joined, page${r.pages_set_aside.length === 1 ? "" : "s"} set aside.`
        + (r.adopted_voice_from ? ` ${into} takes the voice left under ${page}; its lines re-render.` : ""), "ok");
      if (r.job_id) attach(r.job_id, "voice_import", `Moving ${page}'s voice to ${into}`).then(() => castRefresh()).then(() => draw());
      await castRefresh(); draw(); loadSummary();
    } catch (err) { toast(err.message); b.disabled = false; }
    return;
  }
  if ((b = hit("#extend-cast"))) {
    b.disabled = true;
    await start(`/api/characters/enrich?reasoning_effort=${thinkingDefault("enrich", true) ? "low" : "none"}&extend_only=true`, undefined, "enrich", "Extending the cast to Breeze").catch(err => toast(err.message));
    await loadReadiness(); await (BUILT[tab]?.refresh || (() => {}))(); draw();
    return;
  }
  if ((b = hit("#extend-scripts"))) {
    b.disabled = true;
    await start(`/api/breeze/extend-scripts?reasoning_effort=${thinkingDefault("chunk", false) ? "low" : "none"}`, undefined, "extend_directions").catch(err => toast(err.message));
    await loadReadiness(); draw();
    return;
  }
  if (BUILT[tab]?.click) await BUILT[tab].click(e);
});

document.addEventListener("keydown", e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  if (e.target.id === "alias-add" && e.key === "Enter" && cast.selected != null) {
    e.preventDefault();
    const value = e.target.value.trim(), i = cast.selected, now = aliasList(i);
    if (value && aliasKey(value) !== aliasKey(cast.characters[i].name) && !now.some(a => aliasKey(a) === aliasKey(value))) {
      setAliases(i, [...now, value]);
      root.querySelector("#alias-add")?.focus();
    } else e.target.value = "";
    return;
  }
  // Rows are keyboard-operable: Enter or Space opens the inspector (or a chapter's diff).
  const row = e.target.closest?.("[data-char], [data-ve-label]");
  if (row && e.target === row && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); row.click(); }
});

document.addEventListener("input", e => {
  if (!root?.isConnected || !root.contains(e.target)) return;
  if (e.target.id === "char-search") {
    cast.query = e.target.value;
    const caret = e.target.selectionStart;
    draw();
    const s = root.querySelector("#char-search");
    s.focus(); s.setSelectionRange(caret, caret);
    return;
  }
  const tf = e.target.closest?.("[data-tier]");
  if (tf) {
    const v = Math.max(0, Number(tf.value) || 0);
    tier[tf.dataset.tier] = v;
    root.querySelectorAll(`[data-tier="${tf.dataset.tier}"]`).forEach(x => { if (x !== tf) x.value = v; });
    if (tier.tally) {   // live preview; keep the focused field where it is
      const caret = tf.selectionStart, focused = tf.type !== "range";
      draw();
      if (focused) { const f = root.querySelector(`input.input[data-tier="${tf.dataset.tier}"]`); f.focus(); f.setSelectionRange(caret, caret); }
    }
    return;
  }
  const d = e.target.closest?.("[data-draft]");
  if (d && cast.selected != null) {
    const i = cast.selected, field = d.dataset.draft, c = cast.characters[i];
    cast.drafts[i] = cast.drafts[i] || {};
    if ((c[field] ?? "") === d.value) delete cast.drafts[i][field]; else cast.drafts[i][field] = d.value;
    if (!Object.keys(cast.drafts[i]).length) delete cast.drafts[i];
    const save = root.querySelector("#insp-save");
    if (save) save.disabled = !cast.drafts[i];
  }
});

on("job-done", async ({ kind }) => {
  if (!root?.isConnected) return;
  const waitingForClips = tab === "cast" && cast.characters.some(c => c.voice_transfer);
  if ((waitingForClips || ["extract", "narrator", "narrator_directions", "enrich", "extend_directions", "reconsolidate", "vocal_events", "chunk", "resolve_speakers", "orphan_speakers"].includes(kind)) && BUILT[tab]?.refresh) {
    await BUILT[tab].refresh(); draw();
  }
});
on("backend", () => { if (root?.isConnected) render(root); });
// Live unit count during a chunking run: per-unit events carry no `unit` key.
on("job-event", ({ kind, event }) => {
  if (kind !== "chunk" || event.unit || !event.total || !root?.isConnected || tab !== "script") return;
  script.live = { done: event.current || 0, total: event.total };
  draw();
});

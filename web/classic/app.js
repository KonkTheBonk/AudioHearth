const state = {
  verifyChapters: false, characters: [], selected: new Set(), forceFresh: false,
  neutralVoicesLoaded: false, emotionPackLoaded: false, narrationLoaded: false,
  poolLoaded: false,
};

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    // FastAPI returns validation errors as a LIST of objects, which
    // stringifies to "[object Object]" and tells the user nothing. Flatten
    // them into the field and the reason.
    const detail = body.detail;
    let message;
    if (Array.isArray(detail)) {
      message = detail.map(d => {
        const field = Array.isArray(d.loc) ? d.loc.filter(p => p !== "body").join(".") : "";
        return field ? `${field}: ${d.msg}` : d.msg;
      }).join("; ");
    } else if (detail && typeof detail === "object") {
      message = JSON.stringify(detail);
    } else {
      message = detail;
    }
    throw new Error(message || `${res.status} ${res.statusText}`);
  }
  return res.json();
}

function showStep(i) {
  document.querySelectorAll("[data-panel]").forEach(p => {
    p.style.display = p.dataset.panel === String(i) ? "flex" : "none";
  });
  document.querySelectorAll(".ab-step-num").forEach((el, idx) => {
    el.classList.toggle("active", idx === i);
  });
  if (i === 1) loadBreezeReadiness();
  if (i === 2 && !state.neutralVoicesLoaded) loadNeutralVoices();
  if (i === 2 && !state.poolLoaded) loadEmotionPool();
  if (i === 2 && !state.archetypePoolLoaded) loadArchetypePool();
  if (i === 3 && !state.emotionPackLoaded) loadEmotionPackStatus();
  if (i === 4 && !state.narrationLoaded) loadNarrationStatus();
  if (i === 5 && !state.exportLoaded) { loadExportStatus(); refreshPacingSummary(); }
}
document.querySelectorAll(".ab-step-btn").forEach(btn => {
  btn.addEventListener("click", () => showStep(Number(btn.dataset.step)));
});

// -- section help ------------------------------------------------------------
// A ? beside a section (button.ab-help-btn, data-help=<key>) opens a bubble
// with HELP[key]: `body` always, then the `qwen` or `breeze` part for the
// project's backend. Keep these in step with PIPELINE.md when a step changes.

const HELP = {
  project: { title: "Projects", body: `
    <p>One project is one folder holding a book or a series: its text, character notes, voices, audio and exports.</p>
    <p>Load one from the list, open one kept anywhere else, or start a new one. <b>Archive</b> packs a project into one
    .tar file (audio stored as lossless FLAC, about half the size) and <b>Restore</b> puts it back.</p>
    <p>Switching projects restarts the audio servers so they point at the new project, so it waits for any running job.</p>` },
  backend: { title: "Audio backend", body: `
    <p>Which engine designs the voices and narrates this project:</p>
    <ul><li><b>Qwen3-TTS + seed-vc</b>: voices designed from structured fields; emotion comes from per-character
    emotion packs (Step 4).</li>
    <li><b>Breeze TTS 2</b>: voices designed from a written description, accents included; every line is performed
    from a short delivery direction. No emotion packs.</li></ul>
    <p>Each backend keeps its audio in its own folder, so switching deletes nothing, and only the chosen backend's
    servers run. Anything Breeze renders is for research and non-commercial use only.</p>` },
  import: { title: "Import your book", body: `
    <p>Drop an epub, mobi, pdf, rtf or txt file, or paste the address of a web serial (needs lightnovel-crawler).
    A serial's chapters arrive already split, so it needs no chapter detection.</p>
    <p>Once a serial is imported, the link button becomes <b>Check for updates</b>: it finds new chapters and chapters the
    author has edited, and adds them without disturbing finished work.</p>
    <p>If the book already has data, <b>Resume</b> carries on from it and <b>Start Fresh</b> discards it.</p>` },
  volumes: { title: "Books in a series", body: `
    <p>A series is one project with an entry per book, so characters and voices carry over from book to book.</p>
    <p>Each book can have its chapters re-detected or its file replaced on its own; the other books keep their work.
    Chapters never group across two books.</p>` },
  paths: { title: "Paths", body: `
    <p>Where everything for the loaded project lives. The editable fields only matter for an install that hasn't
    moved into projects yet.</p>` },
  "model-servers": { title: "Model servers", body: `
    <p>The addresses of the LLM, TTS, seed-vc and Breeze servers, and which of them are on. Every enabled server of a
    kind is used at the same time, one per GPU.</p>` },
  verify: { title: "Verify chapters with LLM", body: `
    <p>Optional. One LLM pass over the detected chapter list that flags suspicious boundaries, such as skipped numbers
    or chapters far longer or shorter than the rest. It only reports.</p>` },
  detect: { title: "Detect chapters", body: `
    <p>Splits the text into chapters: an epub's own table of contents when it has one, otherwise a heading detector,
    falling back to even sections for a book with no headings.</p>
    <p>Re-detecting keeps the chapters you chose to skip.</p>` },
  hygiene: { title: "Text check", body: `
    <p>Finds what a narrator shouldn't read aloud: web addresses, leftover markup, page numbers, repeated PDF headers
    or watermarks, a table of contents.</p>
    <p>Nothing changes until you tick an item and press <b>Clean up selected</b>. Cleanup is only offered before a later
    step has used the text, because editing it afterwards would shift everything built on it.</p>` },
  chapters: { title: "Chapters", body: `
    <p>Untick chapters you've already read or heard: every later step leaves them out. Shift-click ticks or unticks a range.</p>
    <p>Work already done on a chapter you skip stays on disk and comes back if you tick it again.</p>
    <p>Later steps work on <i>units</i> rather than chapters: short chapters are merged up to about 2,000 words and very
    long ones are split. A unit's name comes from its chapters, e.g. <code>1-3</code> or <code>13.02</code>.</p>` },
  "extend-breeze": { title: "Extend to Breeze", body: `
    <p>This book's text work was done before the Breeze fields existed.</p>
    <ul><li><b>Extend cast</b> writes a Breeze voice description for each character.</li>
    <li><b>Extend scripts</b> adds a delivery direction to each script line.</li></ul>
    <p>Neither changes any text, speaker or Qwen field.</p>` },
  "llm-setup": { title: "LLM Setup", body: `
    <p>Which GPUs run the language model, how many workers each runs in parallel, and one context size for all of them.
    <b>Apply</b> restarts the model servers and measures the memory they use.</p>
    <p>Every text step on this page uses this setup. The model is unloaded automatically before any audio step.</p>` },
  cook: { title: "Cook the book", body: `
    <p>Finds the cast in three passes:</p>
    <ul><li><b>Phase A</b> reads each unit and writes a note per character in it.</li>
    <li><b>Phase B1</b> groups aliases (&ldquo;the captain&rdquo;, &ldquo;Torin&rdquo;) into one person.</li>
    <li><b>Phase B2</b> writes one profile per character: sex, age, accent, voice description.</li></ul>
    <p>Re-running skips whatever is done and still valid, so a crash or a stop costs nothing. <b>Thinking</b> lets the
    model reason first; off is faster and was more reliable here. <b>Reset &amp; clean up</b> deletes the character
    data and keeps the text and chapters.</p>` },
  enrich: { title: "Enrich voice profiles", body: `
    <p>Turns each main character's profile into what a voice is designed from. A description must name one fixed sound:
    &ldquo;when angry, he&hellip;&rdquo; is rejected, because no TTS engine can act on a condition. Needed before Step 3.</p>`,
    qwen: `<p>Qwen: an age bucket, pitch, timbre and any speech quirk.</p>`,
    breeze: `<p>Breeze: a written description with accent and texture. Characters too alike in sex, age and pitch get an
    invented accent or texture so the ear can tell them apart; the most prominent one keeps their own.</p>` },
  "cast-list": { title: "The cast", body: `
    <p>Every character found, main cast first. Click a character to read or edit their profile. Tick two or more to
    <b>merge</b> characters who are really one person.</p>
    <p>A warning above the list flags a cast that looks wrong, or characters whose age or sex disagree across chapters.</p>` },
  chunking: { title: "Scene chunking", body: `
    <p>Turns each unit's prose into a script: one line per speech or stretch of narration, with the speaker, the text
    exactly as written, emotion tags and a short delivery direction.</p>
    <p>Units are read in order with the end of the previous chunk as context, so a conversation keeps its speakers.
    A unit is redone only when its source text changed.</p>` },
  identity: { title: "Characters without a clear identity", body: `
    <p>Script speakers that couldn't be matched to the cast, and fallback entries that were given a generic voice.
    Read a sample, then attach the label to a real character or pick a better archetype voice.</p>` },
  resolve: { title: "Speaker resolution", body: `
    <p>Asks the model again about each line whose speaker couldn't be placed: once per line, with the whole cast and
    about 2,400 characters of script on each side, since a speaker is often named after they speak.</p>
    <p>It's a dry run: nothing changes until you apply the proposals. It declines when unsure, because a line in a
    fallback voice is easy to notice and a line in the wrong character's voice isn't.</p>` },
  tiering: { title: "Cast tiering", body: `
    <p>Main-cast characters get their own voice; the supporting cast share 13 archetype voices.</p>
    <p>A character stays main cast only if they speak at least the set amount of dialogue <b>and</b> appear in at least the
    set number of chapters, so a two-page walk-on doesn't take a voice slot.</p>
    <p><b>Compute cast</b> tallies the scripts (run it after chunking) and <b>Apply split</b> saves the result.
    <b>Discard</b> deletes the individual voices of characters now in the supporting cast.</p>` },
  "vocal-events": { title: "Vocal events (Breeze)", body: `
    <p>Adds sounds Breeze can perform, like (laugh), (sigh) or (gasps), to the speakers' own lines: always where the
    narration says so (&ldquo;he said, laughing&rdquo;), and sparingly elsewhere. Only the event is inserted; no
    words change.</p>
    <p>Run it after chunking and rewrites. A chapter whose text changes later is redone on the next run.</p>` },
  rewrites: { title: "Rewrite passes", body: `
    <p>Plain-English instructions applied to the script, e.g. &ldquo;replace m'lord with my lord&rdquo;.
    <b>Check prompts</b> asks the model whether it will follow each one; <b>Apply prompts</b> runs every enabled prompt
    in one pass and shows the changes as a diff to accept or reject.</p>
    <p>The original script is never changed: accepted edits are stored as patches, and only the lines they touch are
    re-narrated. Run them before narrating.</p>`,
    breeze: `<p>In Breeze mode a prompt can apply to all narration or to Breeze only, e.g. for sounds Qwen would read aloud.</p>` },
  "tts-setup": { title: "TTS Setup", body: `
    <p>Which GPUs run the TTS server. Switching a card off stops its container; <b>Apply</b> starts or stops containers
    and measures the memory each card uses.</p>`,
    qwen: `<p>Also how many lines each card renders per batch: bigger batches are faster and need more memory. The
    4070's server designs every voice, so it can't be switched off.</p>`,
    breeze: `<p>Also the <b>direction strength</b> (cfg, default 4): higher is more expressive, lower is gentler but may
    ignore directions and vocal events. Changing it re-renders every directed line on the next run.</p>` },
  neutral: { title: "Neutral voices", body: `
    <p>One reference clip per main character, designed from their profile and a seed. Each clip is checked: its pitch
    must suit the character's sex and age, and a new seed is drawn if it doesn't.</p>
    <p><b>Check for Voice Similarity</b> compares every pair and flags those at or above the threshold (default 0.7) as
    sounding alike. Expand a character to listen, or regenerate with a new seed.</p>`,
    qwen: `<p>Qwen designs every voice on the 4070's server.</p>`,
    breeze: `<p>Breeze designs on every card that's on. The same seed gives a different voice on each card, so a voice is
    regenerated on the card that made it.</p>` },
  "emotion-pool": { title: "Generic emotion pool (Qwen)", body: `
    <p>Two shared performers, Generic Male and Generic Female, each recorded in 15 emotions. Step 4 converts these
    onto every character's own voice, so one performance becomes everyone's.</p>
    <p>Not tied to a book: import it from another project instead of generating it again.</p>` },
  archetypes: { title: "Archetype voices", body: `
    <p>13 shared voices (young, middle-aged and elderly, male and female, plus a child) for the supporting cast. Each
    supporting character is matched to one by sex and age.</p>`,
    qwen: `<p>Each archetype needs a neutral voice and an emotion pack.</p>`,
    breeze: `<p>Each is designed from a fixed description with no accent; no emotion pack is needed.</p>` },
  packs: { title: "Emotion packs (Qwen)", body: `
    <p>seed-vc converts the generic emotion pool onto each main character's neutral voice, giving them their own 15
    emotional registers. Narration then clones the one each line is tagged with.</p>
    <p>Expand a character to listen to each clip, and tune or regenerate one. Pitch conditioning must be on in the
    seed-vc container, or the emotional range of pitch collapses.</p>` },
  "seedvc-setup": { title: "seed-vc Setup", body: `
    <p>Which GPUs run seed-vc. Packs are spread over every card that is on, one character at a time.</p>` },
  narrate: { title: "Generate all chapters", body: `
    <p>Renders every script line in its speaker's voice on every TTS card that's on, then assembles each chapter.</p>
    <p>A clip is reused while its text and voice haven't changed, so re-running only fills gaps and redoes what changed.
    Clips that loop or run on are re-rendered automatically and noted in the project's error log.</p>
    <p>Expand a chapter below to listen, regenerate it, or mark it finished.</p>`,
    qwen: `<p>Each line clones the speaker's clip for its emotion.</p>`,
    breeze: `<p>Each line with a direction is performed from it, at the direction strength set in TTS Setup.</p>` },
  qc: { title: "QC pass", body: `
    <p>Checks every chapter for problems that are easy to miss by ear: chapters not rendered or incomplete, failed or
    skipped lines, audio older than its script, rewrites that no longer line up, chapters marked finished that have
    changed since, and the same clip twice. It reports and changes nothing.</p>` },
  orphans: { title: "Unmatched speakers", body: `
    <p>Lines whose speaker matches no character aren't narrated. This works out each unmatched speaker's sex and age
    from the text and gives them the nearest archetype voice.</p>` },
  pacing: { title: "Pacing and re-assembly", body: `
    <p>The pause after each clip depends on what follows: the same speaker, a reply, narration, a paragraph or scene
    break, an interruption. <b>Advanced</b> edits those values for this book.</p>
    <p><b>Re-assemble chapters</b> rebuilds chapters from their existing clips with the current pacing. Nothing is
    re-rendered, so it takes seconds per chapter.</p>` },
  noise: { title: "Background noise", body: `
    <p>Some clips carry a faint hiss in their pauses while others are silent, and the switch between them is audible.</p>
    <ul><li><b>Check noise levels</b> measures every clip's pauses and changes nothing.</li>
    <li><b>Denoise</b> silences the pauses of the noisy clips only, leaving speech alone, keeps the originals, and
    re-assembles the chapters that changed.</li>
    <li><b>Restore originals</b> undoes it.</li></ul>` },
  "export-settings": { title: "Export settings", body: `
    <ul><li><b>Export folder</b>: where files are written; empty means the project's export folder.</li>
    <li><b>Bitrate</b>: 64 kbps is plenty for speech.</li>
    <li><b>Narration speed</b>: applied while exporting, pitch kept; the rendered chapters don't change. Remembered per
    project and backend.</li></ul>
    <p>Pick a chapter under <b>preview speed on</b> to hear the speed before exporting.</p>` },
  export: { title: "Mastering & export", body: `
    <p>Each book is packaged as one .m4b, or as one file per chapter, with chapter marks, cover art and the metadata you
    enter below. Marks follow the book's own chapters, not the processing units.</p>
    <p>Export only packages finished chapters; it never re-renders anything.</p>` },
};

let helpPop = null;

function closeHelp() {
  if (!helpPop) return;
  helpPop.btn.setAttribute("aria-expanded", "false");
  helpPop.el.remove();
  helpPop = null;
}

function openHelp(btn) {
  const entry = HELP[btn.dataset.help];
  if (!entry) return;
  const el = document.createElement("div");
  el.className = "ab-help-pop";
  el.setAttribute("role", "dialog");
  el.innerHTML = `<div class="ab-help-pop-title">${entry.title}</div>${entry.body}${entry[state.audioBackend] || ""}`;
  document.body.appendChild(el);
  // Below the ?, or above it when the viewport has no room underneath; never
  // past either edge of the page.
  const r = btn.getBoundingClientRect();
  const width = document.documentElement.clientWidth;
  const left = Math.max(16, Math.min(r.left - 12, width - el.offsetWidth - 16));
  const fitsBelow = r.bottom + 8 + el.offsetHeight <= window.innerHeight || r.top < el.offsetHeight + 8;
  const top = fitsBelow ? r.bottom + 8 : r.top - el.offsetHeight - 8;
  el.style.left = `${left + window.scrollX}px`;
  el.style.top = `${top + window.scrollY}px`;
  btn.setAttribute("aria-expanded", "true");
  helpPop = { el, btn };
}

// Capture phase, so a ? inside a clickable header (a collapsible list, the
// text check) opens its bubble without also toggling the header.
document.addEventListener("click", ev => {
  const btn = ev.target.closest(".ab-help-btn");
  if (btn) {
    ev.preventDefault();
    ev.stopPropagation();
    const same = helpPop && helpPop.btn === btn;
    closeHelp();
    if (!same) openHelp(btn);
  } else if (helpPop && !helpPop.el.contains(ev.target)) {
    closeHelp();
  }
}, true);
document.addEventListener("keydown", ev => { if (ev.key === "Escape") closeHelp(); });
window.addEventListener("resize", closeHelp);

// -- back to top ------------------------------------------------------------

const toTopBtn = document.getElementById("to-top-btn");
window.addEventListener("scroll", () => {
  toTopBtn.classList.toggle("visible", window.scrollY > 400);
});
toTopBtn.addEventListener("click", () => window.scrollTo({ top: 0, behavior: "smooth" }));

// -- bottom console ------------------------------------------------------------

const consoleWrap = document.getElementById("console-wrap");
const consoleBody = document.getElementById("console-body");
document.getElementById("console-header").addEventListener("click", () => {
  consoleWrap.classList.toggle("open");
});
function consoleLog(message) {
  const line = document.createElement("div");
  line.textContent = message;
  consoleBody.appendChild(line);
  consoleBody.scrollTop = consoleBody.scrollHeight;
}

// -- config / status ------------------------------------------------------------

async function refreshConfig() {
  const cfg = await api("/api/config");
  document.getElementById("path-output").value = cfg.output_dir;
  document.getElementById("path-vault").value = cfg.vault_path;
  document.getElementById("book-tag").textContent = cfg.book_name || "no book loaded";
  if (cfg.read_only) enableReadOnlyMode();
  await refreshProjects();
  return cfg;
}

// -- read-only mode ------------------------------------------------------------
// Cosmetic only: the server rejects every state-changing verb by itself
// (web/access.py), and it has to, because nothing here can be trusted.
// This exists so a read-only visitor sees why a button won't work instead
// of clicking it and collecting a 403.
//
// Deny-by-default over an allowlist of "safe" controls, mirroring the
// server's block-by-verb: every button is disabled unless it is explicitly
// marked as read-only-safe. Enumerating the mutating buttons instead would
// mean a new one ships live in read-only mode by omission -- the same
// failure the server-side middleware is shaped to avoid.
//
// The allowlist is by marker, never by label. A first cut treated any "▶ …"
// button as playback and let "▶ Start LLM" through, which restarts a
// container -- so playback buttons now carry data-read-only-ok where
// they're built, and nothing is inferred from text.
// Kept in step with access.READ_ONLY_ALLOWED_POSTS: the similarity checks
// are marked safe here because the server genuinely permits them. Marking
// a button safe that the server still blocks would just move the 403 from
// "can't click" to "clicked and failed".
const READ_ONLY_SAFE = [
  ".ab-step-btn",         // step navigation
  "#to-top-btn",
  "[data-read-only-ok]",  // playback + the similarity checks, set where they're built
];

const READ_ONLY_TITLE = "Read-only mode -- this instance can't change anything";

function isReadOnlySafe(el) {
  return READ_ONLY_SAFE.some(sel => el.matches(sel));
}

function applyReadOnlyTo(root) {
  const nodes = root.nodeType === 1 ? [root, ...root.querySelectorAll("button, input[type=file]")] : [];
  for (const el of nodes) {
    if (!el.matches || !el.matches("button, input[type=file]")) continue;
    if (el.tagName === "BUTTON" && isReadOnlySafe(el)) continue;
    if (el.disabled) continue;
    el.disabled = true;
    if (!el.title) el.title = READ_ONLY_TITLE;
  }
}

let readOnlyActive = false;
function enableReadOnlyMode() {
  if (readOnlyActive) return;
  readOnlyActive = true;
  document.body.classList.add("ab-readonly");
  document.getElementById("read-only-banner").style.display = "flex";
  applyReadOnlyTo(document.body);
  // childList: most controls are rebuilt on every render. attributes: the
  // renderers also *re-enable* buttons directly ("Generate all" flips
  // itself on once something is missing), which a one-shot pass loses --
  // that alone left seven live buttons on the first attempt. Re-disabling
  // inside the observer is self-terminating, since applyReadOnlyTo skips
  // anything already disabled.
  new MutationObserver(muts => {
    for (const m of muts) {
      if (m.type === "attributes") applyReadOnlyTo(m.target);
      for (const node of m.addedNodes) applyReadOnlyTo(node);
    }
  }).observe(document.body, {
    childList: true, subtree: true, attributes: true, attributeFilter: ["disabled"],
  });
}

// -- projects ------------------------------------------------------------------
// A project is one self-contained folder (lib/projects.py). Loading one
// repoints the vault, the book text and BOTH TTS bind mounts at once, so the
// server refuses it while anything is running -- this only has to report that
// refusal, not prevent it.

async function refreshProjects() {
  let info;
  reportFailure(refreshCrawlSource());
  try {
    info = await api("/api/projects");
  } catch (e) {
    document.getElementById("project-status").textContent = e.message;
    return null;
  }
  state.projects = info;

  const picker = document.getElementById("project-picker");
  picker.innerHTML = info.projects.length
    ? info.projects.map(p => `<option value="${p.path}"${p.path === info.current ? " selected" : ""}>${p.name}</option>`).join("")
    : `<option value="">no projects under ${info.root}</option>`;

  const current = info.projects.find(p => p.path === info.current);
  document.getElementById("project-title").textContent =
    current ? current.name : (info.current ? info.current : "No project loaded");
  document.getElementById("project-sub").textContent =
    info.current ? info.current : `Projects root: ${info.root}`;

  // The mounts and the loaded project can disagree -- a manual podman
  // restart, or a switch that half-failed. The symptom is that everything
  // renders into the wrong project's folder, which is silent, so say it.
  const warn = document.getElementById("mount-warning");
  // The Qwen link, as the server computes it for the project's layout. No
  // link at all = an install that manages no stack: nothing to disagree.
  const expected = info.voices_mount;
  warn.textContent = (expected && info.mounts.voices && info.mounts.voices !== expected)
    ? `The TTS voices mount points at ${info.mounts.voices}, not this project. Load the project again to rebind it.`
    : "";

  renderAudioBackend(info.current ? info.audio_backend : null);
  await refreshMigrationBanner(info);
  return info;
}

// -- audio backend -----------------------------------------------------------
// Qwen3-TTS + seed-vc or Breeze TTS 2, per project. The server keeps one audio
// tree per backend, so a switch is a reload into the other tree, never a move.

const BACKEND_NOTES = {
  qwen: "Qwen3-TTS designs each voice and seed-vc gives it 16 emotion clips; narration picks the clip per line.",
  breeze: "Breeze TTS 2 designs voices (accents included) and directs every line in free text -- no emotion " +
          "packs, so the seed_vc step is hidden. Everything Breeze renders is non-commercial: its weights " +
          "licence covers the audio, and every Breeze export says so in its metadata.",
};

function renderAudioBackend(backend) {
  document.getElementById("backend-row").hidden = !backend;
  state.audioBackend = backend || "qwen";
  document.querySelectorAll("[data-backend-choice]").forEach(btn => {
    const on = btn.dataset.backendChoice === state.audioBackend;
    btn.classList.toggle("btn-primary", on);
    btn.classList.toggle("btn-secondary", !on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  });
  document.getElementById("backend-note").textContent = backend ? BACKEND_NOTES[backend] : "";
  // Inline display, not `hidden`: .ab-step-btn's own display:flex outranks it.
  document.querySelectorAll("[data-backend-only]").forEach(el => {
    el.style.display = el.dataset.backendOnly === state.audioBackend ? "" : "none";
  });
}

document.querySelectorAll("[data-backend-choice]").forEach(btn => {
  btn.addEventListener("click", async () => {
    const backend = btn.dataset.backendChoice;
    if (backend === state.audioBackend) return;
    const status = document.getElementById("backend-status");
    status.textContent = "Switching -- stopping one backend's servers and starting the other's...";
    try {
      const r = await api("/api/audio-backend", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ backend }),
      });
      if (r.containers?.error) alert(`Switched, but: ${r.containers.error}\n\nOpen TTS Setup on the Voice step and Apply to retry.`);
      location.reload();                  // every audio panel belongs to the other tree
    } catch (e) {
      status.textContent = e.message;
    }
  });
});

async function refreshMigrationBanner(info) {
  const banner = document.getElementById("migrate-banner");
  if (info.current) { banner.hidden = true; return; }
  let plan;
  try {
    plan = await api("/api/projects/migration-plan");
  } catch (e) {
    banner.hidden = true;                 // no book ingested yet
    return;
  }
  const gb = (plan.total_bytes / 1e9).toFixed(1);
  const where = plan.moves.map(m => `${m.what}: ${m.from}`).join("\n");
  document.getElementById("migrate-summary").innerHTML =
    `${gb} GB across ${plan.moves.length} locations would move into <strong>${plan.project_dir}</strong>. ` +
    `Nothing is regenerated and nothing is deleted -- the two shared TTS folders are renamed aside, ` +
    `not emptied, so every other book stays where it is.` +
    (plan.problems.length ? `<div style="margin-top:6px">Blocked: ${plan.problems.join("; ")}</div>` : "") +
    `<div style="margin-top:6px;font-size:12px;white-space:pre-line;color:var(--color-neutral-700)">${where}</div>`;
  document.getElementById("migrate-btn").disabled = plan.problems.length > 0;
  banner.hidden = false;
}

document.getElementById("load-project-btn").addEventListener("click", async () => {
  const path = document.getElementById("project-picker").value;
  if (!path) return;
  const status = document.getElementById("project-status");
  status.textContent = "Switching -- the TTS containers are being rebound...";
  try {
    const loaded = await api("/api/projects/load", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
    if (loaded.llm_setup) alert(loaded.llm_setup);   // its LLM setup fell back to the starting one
    location.reload();                    // every panel's data belongs to the old project
  } catch (e) {
    status.textContent = e.message;
  }
});

// Opening a project that lives outside the projects root. Discovery only
// globs that one directory, so without this a project kept beside it is
// invisible to the dropdown with no way to reach it from the UI.
async function openProjectFromFolder() {
  const status = document.getElementById("project-status");
  const chosen = await pickFolder({
    title: "Open a project",
    hint: "Pick the project's folder -- the one holding its .absp file.",
    chooseLabel: "Open this project",
  });
  if (!chosen) return;
  status.textContent = "Switching -- the TTS containers are being rebound...";
  try {
    const loaded = await api("/api/projects/load", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: chosen }),
    });
    if (loaded.llm_setup) alert(loaded.llm_setup);   // its LLM setup fell back to the starting one
    location.reload();
  } catch (e) {
    // The endpoint says plainly when a folder holds no manifest, which is
    // the mistake worth naming rather than a generic failure.
    status.textContent = e.message;
  }
}

document.getElementById("open-project-btn").addEventListener("click",
  () => reportFailure(openProjectFromFolder()));

document.getElementById("new-project-btn").addEventListener("click", async () => {
  const name = await askText("Name for the new project (this becomes the folder name):");
  if (!name) return;
  const root = await askText("Where should it live?", state.projects ? state.projects.root : "");
  if (!root) return;
  const status = document.getElementById("project-status");
  status.textContent = "Creating...";
  try {
    const created = await api("/api/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, root }),
    });
    if (created.note) alert(created.note);
    location.reload();
  } catch (e) {
    status.textContent = e.message;
  }
});

document.getElementById("archive-project-btn").addEventListener("click", async () => {
  const info = state.projects;
  if (!info || !info.current) { alert("Load a project first."); return; }
  const name = info.projects.find(p => p.path === info.current)?.name || "project";
  // Outside the projects root by default: an archive sitting beside the
  // projects gets listed as one, backed up into the next archive, and swept
  // by anything that cleans a project folder.
  const dest = await askText("Write the archive where?", `${info.root}/${name}.tar`);
  if (!dest) return;
  const status = document.getElementById("project-status");
  try {
    const { job_id } = await api("/api/projects/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dest }),
    });
    runJob(job_id, {
      summaryEl: status,
      onEvent: (payload) => { if (payload.message) status.textContent = payload.message; },
      onDone: (payload) => {
        const r = payload.result || {};
        status.textContent = r.archive
          ? `Wrote ${r.archive} -- ${(r.bytes / 1e9).toFixed(2)} GB from ${(r.original_bytes / 1e9).toFixed(2)} GB.`
          : "Done.";
      },
    });
  } catch (e) {
    status.textContent = e.message;
  }
});

document.getElementById("restore-project-btn").addEventListener("click", async () => {
  const info = state.projects;
  const source = await askText("Path to a project archive (.tar):", info ? `${info.root}/` : "");
  if (!source) return;
  const status = document.getElementById("project-status");
  try {
    const { job_id } = await api("/api/projects/restore", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ archive: source }),
    });
    runJob(job_id, {
      summaryEl: status,
      onEvent: (payload) => { if (payload.message) status.textContent = payload.message; },
      // Deliberately not loaded afterwards: restoring is not the same
      // decision as switching, and switching restarts the TTS containers.
      onDone: async () => { await refreshProjects(); },
    });
  } catch (e) {
    status.textContent = e.message;
  }
});

document.getElementById("migrate-btn").addEventListener("click", async () => {
  if (!confirm(
    "Move this book into a single project folder?\n\n" +
    "Nothing is regenerated and nothing is deleted, but tens of gigabytes are " +
    "moved and the TTS containers are restarted at the end. Do not close this page."
  )) return;
  const btn = document.getElementById("migrate-btn");
  btn.disabled = true;
  const status = document.getElementById("migrate-status");
  try {
    const { job_id } = await api("/api/projects/migrate", { method: "POST" });
    runJob(job_id, {
      summaryEl: status,
      onEvent: (payload) => { if (payload.message) status.textContent = payload.message; },
      onDone: () => location.reload(),
    });
  } catch (e) {
    status.textContent = e.message;
    btn.disabled = false;
  }
});

document.getElementById("save-paths-btn").addEventListener("click", async () => {
  await api("/api/config", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      vault_path: document.getElementById("path-vault").value,
      output_dir: document.getElementById("path-output").value,
    }),
  });
  await refreshConfig();
});

// -- advanced: the baked-in LLM prompts ----------------------------------------
// Viewing only. The prompts are what the pipeline actually sends, and being
// able to read them without going digging is most of the value; editing needs
// import-time reloading, placeholder validation and a pristine copy to
// restore from, none of which exist yet (see PROMPT_STAGES in server.py).

async function showPromptsModal() {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  modal.style.maxWidth = "980px";
  modal.innerHTML = `<div class="ab-modal-title">LLM prompts</div><div class="ab-modal-sub">Loading...</div>`;
  backdrop.appendChild(modal);
  document.body.appendChild(backdrop);
  backdrop.addEventListener("click", e => { if (e.target === backdrop) backdrop.remove(); });

  let data;
  try {
    data = await api("/api/prompts");
  } catch (e) {
    modal.innerHTML = `<div class="ab-modal-title">LLM prompts</div><div class="ab-modal-sub">Couldn't load: ${e.message}</div>`;
    return;
  }

  const tabs = data.prompts.map((p, i) => `
    <button class="btn btn-secondary" data-prompt-tab="${i}" data-read-only-ok
            style="padding:4px 10px;font-size:12px;text-align:left">
      ${escapeHtml(p.stage)}${p.live ? "" : " (unused)"}
    </button>`).join("");

  modal.innerHTML = `
    <div class="ab-modal-title">LLM prompts</div>
    <div class="ab-modal-sub">${escapeHtml(data.note)}</div>
    <div style="display:flex;gap:var(--space-4);align-items:flex-start;flex-wrap:wrap">
      <div style="display:flex;flex-direction:column;gap:6px;min-width:240px;flex:0 0 240px">${tabs}</div>
      <div style="flex:1;min-width:320px">
        <div id="prompt-meta" style="font-size:12px;color:var(--color-neutral-700);margin-bottom:6px"></div>
        <pre id="prompt-body" style="max-height:52vh;overflow:auto;white-space:pre-wrap;word-break:break-word;
             background:var(--color-surface-2);border:1px solid var(--color-divider);border-radius:8px;
             padding:var(--space-3);font-size:12px;margin:0"></pre>
      </div>
    </div>
    <div class="ab-modal-actions"><button class="btn btn-secondary" id="prompts-close" data-read-only-ok>Close</button></div>`;

  modal.querySelector("#prompts-close").addEventListener("click", () => backdrop.remove());

  const show = i => {
    const p = data.prompts[i];
    modal.querySelector("#prompt-meta").innerHTML =
      `<strong>${escapeHtml(p.name)}</strong> -- ${p.chars.toLocaleString()} chars, read by ${escapeHtml(p.used_by)}` +
      (p.placeholders.length ? `<br>fills in: ${p.placeholders.map(x => `<code>{${escapeHtml(x)}}</code>`).join(", ")}` : "") +
      (p.splits ? `<br>split into a system and a user prompt on <code>---SEPARATOR---</code>` : "") +
      (p.inert_marker ? `<br>⚠️ contains <code>---SEPARATOR---</code> but this loader doesn't split on it -- the marker is sent to the model as a literal line` : "");
    modal.querySelector("#prompt-body").textContent = p.text;
    for (const b of modal.querySelectorAll("[data-prompt-tab]")) {
      b.classList.toggle("btn-primary", Number(b.dataset.promptTab) === i);
      b.classList.toggle("btn-secondary", Number(b.dataset.promptTab) !== i);
    }
  };
  for (const b of modal.querySelectorAll("[data-prompt-tab]")) {
    b.addEventListener("click", () => show(Number(b.dataset.promptTab)));
  }
  if (data.prompts.length) show(0);
}

document.getElementById("advanced-prompts-btn").addEventListener("click", showPromptsModal);

// -- pacing (Step 6) ---------------------------------------------------------
// Every value here is a millisecond duration judged by ear, not a measured
// optimum, and how much air a book wants is a property of its prose -- so the
// whole rule set is exposed rather than baked in.

const PACING_FIELDS = [
  ["gap_paragraph_ms", "Paragraph break", "A new paragraph in the source text"],
  ["gap_scene_break_ms", "Scene break", "A scene-break line in the source (***), which is never spoken"],
  ["gap_narrator_switch_ms", "Narrator handoff", "Character to narrator, or back"],
  ["gap_speaker_change_ms", "Speaker change", "A different character takes over"],
  ["gap_same_speaker_ms", "Same speaker", "Same voice continuing"],
  ["gap_trailing_off_ms", "Trailing off", "Previous line ended in an ellipsis"],
  ["gap_interrupted_ms", "Interrupted", "Previous line was cut off mid-word (em dash)"],
  ["trim_lead_ms", "Trim: lead-in kept", "Silence left before speech starts"],
  ["trim_tail_ms", "Trim: tail kept", "Silence left after speech ends"],
  ["fade_ms", "Fade ramp", "Declick at each trimmed edge; not a crossfade"],
];

async function refreshPacingSummary() {
  const el = document.getElementById("pacing-summary");
  if (!el) return;
  try {
    const { settings } = await api("/api/pacing");
    el.textContent = settings.enabled
      ? `pacing on \u2014 paragraph ${settings.gap_paragraph_ms}ms, speaker ${settings.gap_speaker_change_ms}ms, trim ${settings.trim_lead_ms}/${settings.trim_tail_ms}ms`
      : "pacing off \u2014 chapters assemble as a plain butt-splice";
  } catch (e) { el.textContent = ""; }
}

async function showPacingModal() {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  backdrop.appendChild(modal);
  document.body.appendChild(backdrop);
  backdrop.addEventListener("click", e => { if (e.target === backdrop) backdrop.remove(); });

  let data;
  try { data = await api("/api/pacing"); }
  catch (e) {
    modal.innerHTML = `<div class="ab-modal-title">Pacing</div><div class="ab-modal-sub">Couldn't load: ${e.message}</div>`;
    return;
  }
  const s = data.settings;

  modal.innerHTML = `
    <div class="ab-modal-title">Pacing &amp; pauses</div>
    <div class="ab-modal-sub">
      Chapter audio is assembled by trimming the silence the TTS left on each clip and inserting a deliberate gap,
      chosen by what changed between the two lines. Values are milliseconds. Changing them affects the next
      assembly &mdash; use "Re-assemble chapters" to apply them to audio that already exists, which re-splices
      without re-rendering anything.
    </div>
    <div class="ab-char-card" style="background:var(--color-neutral-100);cursor:default">
      <div>
        <div style="font-weight:700">Apply pacing</div>
        <div style="font-size:13px;color:var(--color-neutral-700)">Off assembles exactly as before: a plain butt-splice, no trimming and no inserted gaps</div>
      </div>
      <button class="ab-toggle${s.enabled ? " on" : ""}" id="pacing-enabled" data-read-only-ok><span class="ab-toggle-knob"></span></button>
    </div>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px;margin-top:var(--space-3)">
      ${PACING_FIELDS.map(([key, label, help]) => `
        <label style="display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--color-neutral-700)">
          <span style="font-weight:600;color:var(--color-text)">${label}</span>
          <input class="input" type="number" min="0" max="5000" step="10" data-pacing="${key}" value="${s[key]}">
          <span>${help}</span>
        </label>`).join("")}
    </div>
    <div id="pacing-error" style="font-size:13px;color:var(--color-accent-700)"></div>
    <div class="ab-modal-actions">
      <button class="btn btn-secondary" id="pacing-reset">Reset to defaults</button>
      <button class="btn btn-secondary" id="pacing-close" data-read-only-ok>Close</button>
      <button class="btn btn-primary" id="pacing-save">Save</button>
    </div>`;

  modal.querySelector("#pacing-close").addEventListener("click", () => backdrop.remove());
  const toggle = modal.querySelector("#pacing-enabled");
  toggle.addEventListener("click", () => toggle.classList.toggle("on"));
  modal.querySelector("#pacing-reset").addEventListener("click", () => {
    for (const input of modal.querySelectorAll("[data-pacing]")) input.value = data.defaults[input.dataset.pacing];
    toggle.classList.toggle("on", !!data.defaults.enabled);
  });
  modal.querySelector("#pacing-save").addEventListener("click", async () => {
    const settings = { enabled: toggle.classList.contains("on") };
    for (const input of modal.querySelectorAll("[data-pacing]")) settings[input.dataset.pacing] = Number(input.value);
    try {
      await api("/api/pacing", {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ settings }),
      });
    } catch (e) {
      modal.querySelector("#pacing-error").textContent = e.message;
      return;
    }
    backdrop.remove();
    refreshPacingSummary();
    consoleLog("Pacing settings saved. Re-assemble chapters to apply them to existing audio.");
  });
}

document.getElementById("pacing-advanced-btn").addEventListener("click", showPacingModal);
document.getElementById("reassemble-btn").addEventListener("click", async () => {
  const btn = document.getElementById("reassemble-btn");
  btn.disabled = true;
  try {
    const { job_id } = await api("/api/narration/reassemble", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
    });
    attachJob("reassemble", job_id);
  } catch (e) {
    document.getElementById("reassemble-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

// -- background noise in pauses -------------------------------------------------
// The report is saved server-side (noise_report.json), so it is reloaded with
// the export panel rather than lost with the job.

async function loadNoiseReport() {
  const line = document.getElementById("noise-summary-line");
  const panel = document.getElementById("noise-report");
  const denoiseBtn = document.getElementById("denoise-btn");
  const restoreBtn = document.getElementById("denoise-restore-btn");
  let report = null;
  try { ({ report } = await api("/api/narration/noise-report")); } catch (e) { /* no book yet */ }
  if (!report) {
    line.textContent = "not checked yet";
    panel.innerHTML = "";
    denoiseBtn.disabled = restoreBtn.disabled = true;
    return;
  }
  const t = report.totals;
  line.textContent = `last check ${report.checked_at.replace("T", " ")}: ${t.noisy} of ${t.judged} clips with a noise bed, `
    + `${t.switches} clean/noisy switch(es)${t.gated ? `, ${t.gated} denoised` : ""}`;
  denoiseBtn.disabled = !t.noisy;
  restoreBtn.disabled = !t.gated;
  const rows = report.chapters.filter(c => c.noisy || c.gated).sort((a, b) => b.switches - a.switches);
  panel.innerHTML = rows.length ? `
    <details style="margin-top:var(--space-3)">
      <summary style="cursor:pointer;font-size:13px">${rows.length} chapter(s) with noisy or denoised clips</summary>
      <table class="ab-table" style="margin-top:var(--space-2);font-size:13px;width:100%">
        <tr><th style="text-align:left">chapter</th><th>noisy / judged</th><th>switches</th><th>denoised</th><th>worst pause</th></tr>
        ${rows.map(c => `<tr><td>${escapeHtml(c.label)}</td><td style="text-align:center">${c.noisy} / ${c.judged}</td>
          <td style="text-align:center">${c.switches}</td><td style="text-align:center">${c.gated}</td>
          <td style="text-align:center">${c.worst_pause_db == null ? "&ndash;" : c.worst_pause_db + " dB"}</td></tr>`).join("")}
      </table>
      <div style="font-size:12px;color:var(--color-neutral-700);margin-top:4px">A pause louder than ${report.noisy_pause_db} dBFS
        counts as noisy. Denoise silences those pauses only; speech and clean clips are left alone.</div>
    </details>` : "";
}

async function startNoiseJob(path, kind, confirmText) {
  if (confirmText && !confirm(confirmText)) return;
  try {
    const { job_id } = await api(path, { method: "POST" });
    attachJob(kind, job_id);
  } catch (e) {
    document.getElementById("noise-summary").innerHTML = `<div class="ab-summary">Failed: ${escapeHtml(e.message)}</div>`;
  }
}

document.getElementById("noise-check-btn").addEventListener("click", () =>
  startNoiseJob("/api/narration/noise-check", "noise_check"));
document.getElementById("denoise-btn").addEventListener("click", () =>
  startNoiseJob("/api/narration/denoise", "denoise",
    "Silence the pauses of every noisy clip and re-assemble those chapters?\n\nSpeech and clean clips are not touched, " +
    "the originals are kept (Restore originals puts them back), and nothing is re-rendered."));
document.getElementById("denoise-restore-btn").addEventListener("click", () =>
  startNoiseJob("/api/narration/denoise/restore", "denoise",
    "Put every denoised clip's original back and re-assemble those chapters?"));

// -- export (Step 6) ---------------------------------------------------------

// The speed preview plays the assembled chapter -- the very file the export
// packages -- through the browser's own pitch-preserving time-stretch. Not
// ffmpeg's atempo, but the same pace, and it follows the field while playing,
// so judging a speed takes seconds instead of an 8-minute export.
function exportPreviewSpeed() {
  const speed = Number(document.getElementById("export-speed").value);
  return speed >= 0.5 && speed <= 2 ? speed : 1;
}

function applyExportPreviewSpeed() {
  const player = document.getElementById("export-preview");
  if (!player) return;
  player.preservesPitch = player.mozPreservesPitch = player.webkitPreservesPitch = true;
  // Both: a new source resets playbackRate to defaultPlaybackRate.
  player.defaultPlaybackRate = player.playbackRate = exportPreviewSpeed();
}

function renderExportPreviewChapters(volumes) {
  const select = document.getElementById("export-preview-chapter");
  const player = document.getElementById("export-preview");
  if (!select) return;
  const previous = select.value;
  const files = volumes.flatMap(v => (v.chapter_files || []).map(c => ({
    ...c, text: volumes.length > 1 ? `Book ${v.volume}: ${c.title}` : c.title })));
  select.innerHTML = files.length
    ? files.map(c => `<option value="${escapeHtml(c.label)}">${escapeHtml(c.text)}</option>`).join("")
    : `<option value="">no rendered chapters yet</option>`;
  if (files.some(c => c.label === previous)) select.value = previous;
  select.disabled = player.disabled = !files.length;
  // The status reloads after every export and metadata edit; only a different
  // chapter may replace what is playing.
  if (select.value !== (player.dataset.label || "")) setExportPreviewSource();
}

function setExportPreviewSource() {
  const select = document.getElementById("export-preview-chapter");
  const player = document.getElementById("export-preview");
  if (!select?.value) { player?.removeAttribute("src"); delete player.dataset.label; return; }
  player.dataset.label = select.value;
  player.src = `/api/narration/audio?label=${encodeURIComponent(select.value)}`;
  applyExportPreviewSpeed();
}

document.getElementById("export-preview-chapter")?.addEventListener("change", () => {
  const player = document.getElementById("export-preview");
  const playing = !player.paused;
  setExportPreviewSource();
  if (playing) player.play();
});
// Re-applied on every load and play: some browsers reset the rate with the source.
for (const ev of ["loadedmetadata", "play"]) {
  document.getElementById("export-preview")?.addEventListener(ev, applyExportPreviewSpeed);
}

function updateExportSpeedHint() {
  const hint = document.getElementById("export-speed-hint");
  const speed = Number(document.getElementById("export-speed").value);
  if (!hint) return;
  if (!(speed >= 0.5 && speed <= 2)) { hint.textContent = "between 0.5 and 2"; return; }
  hint.textContent = speed === 1 || !state.exportSeconds ? ""
    : `${(state.exportSeconds / 3600).toFixed(2)}h → ${(state.exportSeconds / speed / 3600).toFixed(2)}h at ${speed}×`;
}

document.getElementById("export-speed")?.addEventListener("input", (ev) => {
  ev.target.dataset.edited = "1";
  updateExportSpeedHint();
  applyExportPreviewSpeed();          // live, while it plays
});

async function loadExportStatus() {
  const list = document.getElementById("export-list");
  if (!list) return;
  let data;
  try {
    data = await api("/api/export/status");
  } catch (e) {
    list.innerHTML = `<div class="ab-summary">Couldn't load: ${e.message}</div>`;
    return;
  }
  state.exportLoaded = true;
  const dirEl = document.getElementById("export-dir");
  if (!dirEl.value) dirEl.placeholder = data.default_dir;
  // The speed this project last exported at, for this backend -- unless the
  // field has been edited since the page loaded.
  const speedEl = document.getElementById("export-speed");
  if (!speedEl.dataset.edited) speedEl.value = data.speed ?? 1;
  [speedEl.min, speedEl.max] = data.speed_range || [0.5, 2];
  state.exportSeconds = data.volumes.reduce((n, v) => n + (v.seconds || 0), 0);
  updateExportSpeedHint();
  renderExportPreviewChapters(data.volumes);
  loadNoiseReport();

  if (!data.volumes.length) {
    list.innerHTML = `<div class="ab-summary">Nothing to export yet &mdash; no book loaded.</div>`;
    return;
  }

  list.innerHTML = data.volumes.map(v => {
    const m = v.metadata || {};
    const hours = (v.seconds / 3600).toFixed(2);
    const done = v.exported
      ? `<span class="tag tag-accent-2">exported ${(v.exported.bytes / 1e6).toFixed(0)} MB</span>`
      : `<span class="tag tag-neutral">not exported</span>`;
    // Covers are portrait (~2:3), so constrain the height and let the width
    // follow rather than forcing a box the art doesn't fit.
    const thumb = v.cover
      ? `<img src="/api/export/cover?volume=${v.volume}&t=${Date.now()}" alt="cover"
              style="max-height:128px;max-width:256px;border-radius:6px;border:1px solid var(--color-divider);flex:none">`
      : `<div style="width:84px;height:128px;flex:none;border-radius:6px;border:1px dashed var(--color-divider);
                 display:flex;align-items:center;justify-content:center;font-size:11px;
                 color:var(--color-neutral-700);text-align:center">no<br>cover</div>`;
    return `
      <div class="ab-char-card" style="display:flex;align-items:flex-start;gap:var(--space-4);cursor:default">
        ${thumb}
        <div style="flex:1;min-width:0">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <div style="font-weight:700;flex:1">Book ${v.volume}</div>
          <span style="font-size:12px;color:var(--color-neutral-700)">${v.chapters} chapter(s), ${hours}h</span>
          ${done}
        </div>
        <div style="font-size:12px;color:var(--color-neutral-700);margin-top:2px">
          from ingest: ${escapeHtml(v.source_title || "")}
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px;margin-top:10px">
          ${[["title", "Title", m.title || ""], ["author", "Author", m.author || ""],
             ["series", "Series", m.series || ""], ["series_index", "Book # in series", m.series_index || ""],
             ["year", "Year", m.year || ""]].map(([field, label, value]) => `
            <label style="display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--color-neutral-700)">
              ${label}
              <input class="input" data-export-field="${field}" data-volume="${v.volume}"
                     value="${escapeHtml(value)}" placeholder="${field === "title" ? escapeHtml(v.source_title || "") : ""}">
            </label>`).join("")}
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px">
          <button class="btn btn-primary" data-export-run="${v.volume}">Export book ${v.volume}</button>
          <button class="btn btn-secondary" data-export-chapters="${v.volume}"
                  title="One .m4a per chapter in a folder, cut at the same marks the .m4b embeds.">One file per chapter</button>
          <button class="btn btn-secondary" data-export-cover="${v.volume}">${v.cover ? "Replace cover" : "Add cover"}</button>
          <input type="file" accept="image/jpeg,image/png" data-export-cover-input="${v.volume}" style="display:none">
          ${v.exported ? `<a class="btn btn-secondary" href="/api/export/download?volume=${v.volume}" download>Download</a>` : ""}
          <span style="font-size:12px;color:var(--color-neutral-700)" data-export-note="${v.volume}">
            ${v.cover_source || (v.cover ? "cover set" : "no cover found in the source file")}</span>
        </div>
        <div style="font-size:12px;color:var(--color-neutral-700);margin-top:8px">
          chapter markers: ${v.titles.slice(0, 3).map(escapeHtml).join(" &middot; ")}${v.titles.length > 3 ? " &middot; ..." : ""}
        </div>
        </div>
      </div>`;
  }).join("");

  // Metadata saves on blur -- one field at a time, so a half-typed title is
  // never written and there is no save button to forget.
  for (const input of list.querySelectorAll("[data-export-field]")) {
    input.addEventListener("blur", async () => {
      try {
        await api("/api/export/metadata", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ volume: Number(input.dataset.volume), [input.dataset.exportField]: input.value }),
        });
      } catch (e) {
        consoleLog(`Couldn't save ${input.dataset.exportField}: ${e.message}`);
      }
    });
  }

  for (const btn of list.querySelectorAll("[data-export-cover]")) {
    btn.addEventListener("click", () =>
      list.querySelector(`[data-export-cover-input="${btn.dataset.exportCover}"]`).click());
  }
  for (const input of list.querySelectorAll("[data-export-cover-input]")) {
    input.addEventListener("change", async () => {
      if (!input.files.length) return;
      const form = new FormData();
      form.append("volume", input.dataset.exportCoverInput);
      form.append("file", input.files[0]);
      try {
        await api("/api/export/cover", { method: "POST", body: form });
        state.exportLoaded = false;
        await loadExportStatus();
      } catch (e) {
        alert(`Cover upload failed: ${e.message}`);
      }
    });
  }

  // Both delivery shapes take the same request and the same job panel; they
  // differ only in which endpoint packages the audio.
  async function startExport(endpoint, volume) {
    // Blur first so an edit still focused is saved before the encode reads it.
    if (document.activeElement && document.activeElement.dataset.exportField) document.activeElement.blur();
    await new Promise(r => setTimeout(r, 120));
    for (const b of list.querySelectorAll(EXPORT_BUTTONS)) b.disabled = true;
    try {
      const { job_id, destination } = await api(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          volume: Number(volume),
          destination: document.getElementById("export-dir").value || null,
          bitrate: document.getElementById("export-bitrate").value,
          speed: Number(document.getElementById("export-speed").value) || 1,
        }),
      });
      consoleLog(`Exporting to ${destination}`);
      attachJob("export", job_id);
    } catch (e) {
      document.getElementById("export-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
      for (const b of list.querySelectorAll(EXPORT_BUTTONS)) b.disabled = false;
    }
  }

  for (const btn of list.querySelectorAll("[data-export-run]")) {
    btn.addEventListener("click", () =>
      reportFailure(startExport("/api/export/volume", btn.dataset.exportRun)));
  }
  for (const btn of list.querySelectorAll("[data-export-chapters]")) {
    btn.addEventListener("click", () =>
      reportFailure(startExport("/api/export/chapters", btn.dataset.exportChapters)));
  }
}

// -- text hygiene --------------------------------------------------------------
// Everything the converter left in the text that the TTS model would read
// out loud. Report first, act only on an explicit tick: "remove every URL"
// is right for a PDF footer and wrong for a book that quotes one in dialogue,
// and only the person who knows the book can tell those apart.

const hygieneSelected = new Set();
// Survives a re-render: after a cleanup runs, loadHygiene() redraws the card,
// and snapping it shut would hide the result the user just asked for.
let hygieneExpanded = false;

function setHygieneExpanded(open) {
  hygieneExpanded = open;
  document.getElementById("hygiene-body").style.display = open ? "block" : "none";
  document.getElementById("hygiene-caret").textContent = open ? "▾" : "▸";
}

document.getElementById("hygiene-header").addEventListener("click", () => setHygieneExpanded(!hygieneExpanded));

// -- Second pass over unresolved speaker labels (#21) -------------------------
//
// Two calls on purpose. The dry run proposes and writes nothing; applying is a
// separate, explicit call carrying back only what a human kept. Re-running to
// apply would be worse than useless -- the model can answer differently the
// second time, which would make the review meaningless.

async function refreshResolveSummary() {
  const el = document.getElementById("resolve-summary");
  if (!el) return;
  try {
    const d = await api("/api/speakers/unresolved");
    if (!d.chunked_units) {
      el.textContent = "Nothing is chunked yet -- this pass reads finished scripts.";
      return;
    }
    if (!d.label_count) {
      el.textContent = `Every speaker in ${d.chunked_units} chunked unit(s) resolves to a cast member. Nothing to ask about.`;
      return;
    }
    const pct = d.total_lines ? ((d.line_count / d.total_lines) * 100).toFixed(1) : "?";
    el.innerHTML = `<strong>${d.label_count} label(s)</strong> covering ${d.line_count} line(s) ` +
      `of ${d.total_lines} (${pct}%) across ${d.chunked_units} unit(s), in ` +
      `${d.passage_count} passage(s) &mdash; one call each. ` +
      `Commonest: ${d.labels.slice(0, 5).map(l => `${escapeHtml(l.speaker)} (${l.count})`).join(", ")}.`;
  } catch (e) {
    el.textContent = `Could not read unresolved speakers: ${e.message}`;
  }
}

function renderResolveProposal(result) {
  const box = document.getElementById("resolve-proposal");
  // Two kinds of output, kept apart. `resolved_keys` are answers the model
  // committed to -- pre-checked. `choices` are lines it narrowed to two or
  // three candidates but would not decide; nothing is selected until a human
  // picks, because an unpicked line keeps its generic voice, which is visible,
  // while a wrong pick is silent.
  const rows = (result && result.resolved_keys) || [];
  const choices = (result && result.choices) || [];
  const stillOpen = (result && result.unresolved) || [];

  if (!rows.length && !choices.length) {
    box.innerHTML = `<div style="font-size:13px">Nothing could be identified with confidence. ` +
      `${stillOpen.length} label(s) stay on the generic-voice path, which is the intended outcome ` +
      `when the passage does not actually say who is speaking.</div>`;
    return;
  }

  const byLabel = new Map();
  for (const [unit, line, name, label] of rows) {
    if (!byLabel.has(label)) byLabel.set(label, []);
    byLabel.get(label).push({ unit, line, name });
  }

  const pct = (c) => (c === null || c === undefined) ? "" : ` <span style="opacity:.65">${c}%</span>`;

  box.innerHTML =
    `<div style="font-size:13px;margin-bottom:8px">` +
    `<strong>${rows.length} line(s) identified</strong>` +
    (choices.length ? `, <strong>${choices.length}</strong> narrowed to a shortlist` : "") +
    `, ${stillOpen.length} label(s) left unidentified. ` +
    `Uncheck anything you disagree with &mdash; nothing has been written yet.</div>` +

    [...byLabel.entries()].map(([label, items]) => `
      <div style="margin-bottom:10px">
        ${items.map(({ unit, line, name }) => `
          <label style="display:flex;gap:8px;align-items:center;padding:3px 0;font-size:13px">
            <input type="checkbox" class="resolve-pick" data-unit="${escapeHtml(unit)}"
                   data-line="${line}" data-name="${escapeHtml(name)}" checked>
            <code>${escapeHtml(label)}</code> &rarr; <strong>${escapeHtml(name)}</strong>
            <span style="opacity:.6">on line #${line} of ${escapeHtml(unit)}</span>
          </label>`).join("")}
      </div>`).join("") +

    (choices.length ? `
      <div style="margin-top:14px;border-top:1px solid var(--color-divider);padding-top:10px">
        <div style="font-size:13px;margin-bottom:8px"><strong>Undecided &mdash; pick one, or leave all
        unpicked to keep the generic voice.</strong></div>
        ${choices.map((c, n) => `
          <div style="padding:5px 0;font-size:13px" data-choice="${n}">
            <code>${escapeHtml(c.label)}</code>
            <span style="opacity:.6">on line #${c.index} of ${escapeHtml(c.unit)}</span>
            <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px">
              ${c.options.map(o => `
                <button type="button" class="btn btn-secondary resolve-option"
                        data-choice="${n}" data-unit="${escapeHtml(c.unit)}"
                        data-line="${c.index}" data-name="${escapeHtml(o.name)}"
                        style="padding:4px 10px;font-size:12px">
                  ${escapeHtml(o.name)}${pct(o.confidence)}
                </button>`).join("")}
            </div>
            ${c.why ? `<div style="opacity:.6;font-size:12px;margin-top:3px">${escapeHtml(c.why)}</div>` : ""}
          </div>`).join("")}
      </div>` : "") +

    `<button class="btn btn-primary" id="resolve-apply-btn" style="margin-top:12px">Apply selected</button>`;

  // One option per choice: clicking a second deselects the first, and clicking
  // the selected one clears it, so "none of these" stays reachable.
  box.querySelectorAll(".resolve-option").forEach(btn => {
    btn.addEventListener("click", () => {
      const group = box.querySelectorAll(`.resolve-option[data-choice="${btn.dataset.choice}"]`);
      const wasOn = btn.classList.contains("ab-option-on");
      group.forEach(b => b.classList.remove("ab-option-on"));
      if (!wasOn) btn.classList.add("ab-option-on");
    });
  });

  document.getElementById("resolve-apply-btn").addEventListener("click", async (ev) => {
    const picks = [...box.querySelectorAll(".resolve-pick:checked")]
      .map(cb => [cb.dataset.unit, Number(cb.dataset.line), cb.dataset.name]);
    box.querySelectorAll(".resolve-option.ab-option-on").forEach(b => {
      picks.push([b.dataset.unit, Number(b.dataset.line), b.dataset.name]);
    });
    if (!picks.length) return alert("Nothing selected.");
    ev.target.disabled = true;
    try {
      const r = await api("/api/speakers/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ resolutions: picks }),
      });
      consoleLog(`Applied ${r.applied} resolution(s): ${r.changed.lines} line(s) reassigned across ${r.changed.units.length} unit(s).`);
      box.innerHTML = `<div style="font-size:13px">Applied. ${r.changed.lines} line(s) reassigned. ` +
        `Any chapter already rendered now shows as dirty for exactly those lines, which is correct -- ` +
        `they must be re-rendered in the new voice.</div>`;
      await refreshResolveSummary();
      await refreshIdentityList();
    } catch (e) {
      alert(`Apply failed: ${e.message}`);
      ev.target.disabled = false;
    }
  });
}

async function proposeSpeakerIdentities() {
  const btn = document.getElementById("resolve-propose-btn");
  const box = document.getElementById("resolve-proposal");
  btn.disabled = true;
  box.innerHTML = "";
  try {
    const params = new URLSearchParams({
      reasoning_effort: state.thinkingResolve ? "low" : "none",
      dry_run: "true",
    });
    const { job_id } = await api(`/api/speakers/resolve?${params}`, { method: "POST" });
    const payload = await attachNeutralVoiceJob(job_id);   // same job/SSE plumbing
    if (payload.status === "failed") return;
    renderResolveProposal(payload.result);
  } catch (e) {
    alert(`Could not start the pass: ${e.message}`);
  } finally {
    btn.disabled = false;
  }
}

document.getElementById("resolve-propose-btn")?.addEventListener("click", proposeSpeakerIdentities);

function escapeHtml(s) {
  return String(s).replace(/[&<>"]/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[ch]));
}

async function loadHygiene() {
  const section = document.getElementById("hygiene-section");
  let report;
  try {
    report = await api("/api/hygiene");
  } catch (e) {
    section.style.display = "none";
    return;
  }
  if (!report.findings.length) {
    section.style.display = "none";
    return;
  }
  section.style.display = "block";
  hygieneSelected.clear();
  // Ticked regardless of can_apply. Selecting is a local, harmless act -- it
  // sends nothing -- and a card full of dead controls reads as broken rather
  // than as blocked. The block lives on the apply button, which is the only
  // thing that actually touches the text.
  for (const f of report.findings) if (f.recommended) hygieneSelected.add(f.rule);

  document.getElementById("hygiene-count").textContent = report.total;
  document.getElementById("hygiene-summary").textContent = report.can_apply
    ? `${report.findings.length} kind(s) of thing that would be spoken aloud. Click to review.`
    : `${report.findings.length} kind(s) found -- review only, this book is past the point where the text can be edited.`;
  setHygieneExpanded(hygieneExpanded);

  const blockedBanner = report.can_apply ? "" : `
    <div class="ab-char-card" style="display:block;background:var(--color-accent-100,var(--color-neutral-100));
         border-color:var(--color-accent);cursor:default">
      <div style="font-weight:700">🔒 Review only <span class="tag tag-warn">can't clean up</span></div>
      <div style="font-size:13px;color:var(--color-neutral-700);margin-top:2px">${escapeHtml(report.blocked_reason)}</div>
    </div>`;

  document.getElementById("hygiene-list").innerHTML = blockedBanner + `
    <div style="font-size:13px;color:var(--color-neutral-700)">
      Ticked items are the ones worth removing -- untick anything that belongs in the book.
    </div>` + report.findings.map(f => `
    <div class="ab-char-card" style="display:block;background:var(--color-neutral-100);cursor:default">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px">
        <div>
          <div style="font-weight:700">${escapeHtml(f.label)} <span class="tag tag-neutral">${f.count}</span></div>
          <div style="font-size:13px;color:var(--color-neutral-700);margin-top:2px">${f.why}</div>
        </div>
        <button class="ab-toggle${hygieneSelected.has(f.rule) ? " on" : ""}" data-hyg-toggle="${f.rule}"
                data-read-only-ok><span class="ab-toggle-knob"></span></button>
      </div>
      <div style="margin-top:8px">
        <button class="btn btn-secondary" data-hyg-samples="${f.rule}" data-read-only-ok
                style="padding:2px 8px;font-size:12px">Show examples</button>
        <div data-hyg-sample-list="${f.rule}" style="display:none;margin-top:6px;font-size:12px;font-family:var(--font-mono,monospace);color:var(--color-neutral-800)">
          ${f.samples.map(s => `<div style="padding:2px 0">line ${s.line}: ${escapeHtml(s.text)}</div>`).join("")}
        </div>
      </div>
    </div>`).join("");

  for (const btn of document.querySelectorAll("[data-hyg-toggle]")) {
    btn.addEventListener("click", () => {
      const rule = btn.dataset.hygToggle;
      if (hygieneSelected.has(rule)) hygieneSelected.delete(rule); else hygieneSelected.add(rule);
      btn.classList.toggle("on", hygieneSelected.has(rule));
    });
  }
  for (const btn of document.querySelectorAll("[data-hyg-samples]")) {
    btn.addEventListener("click", () => {
      const list = document.querySelector(`[data-hyg-sample-list="${btn.dataset.hygSamples}"]`);
      const open = list.style.display !== "none";
      list.style.display = open ? "none" : "block";
      btn.textContent = open ? "Show examples" : "Hide examples";
    });
  }

  const applyBtn = document.getElementById("hygiene-apply-btn");
  applyBtn.disabled = !report.can_apply;
  document.getElementById("hygiene-status").textContent = report.can_apply
    ? "Cleanup rewrites the book text, so chapters have to be detected again afterwards."
    : report.blocked_reason;
}

document.getElementById("hygiene-apply-btn").addEventListener("click", async () => {
  if (!hygieneSelected.size) {
    document.getElementById("hygiene-status").textContent = "Nothing ticked.";
    return;
  }
  const status = document.getElementById("hygiene-status");
  status.textContent = "Cleaning...";
  try {
    const r = await api("/api/hygiene/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rules: [...hygieneSelected] }),
    });
    const removed = Object.entries(r.applied).filter(([, n]) => n).map(([k, n]) => `${n} ${k}`).join(", ");
    consoleLog(`Text cleanup: ${removed || "nothing changed"}.`);
    // chapters.json is deleted by the apply -- reflect that instead of
    // leaving a table on screen whose offsets no longer mean anything.
    document.getElementById("chapters-list").innerHTML = "";
    document.getElementById("chapters-status").textContent = "Text changed -- detect chapters again.";
    await loadHygiene();
    status.textContent = `Removed ${removed || "nothing"}. Now re-detect chapters.`;
  } catch (e) {
    status.textContent = e.message;
  }
});

// -- advanced: model server addresses ------------------------------------------
// The three services this project talks to all live at a localhost port by
// default, which stops being true the moment anything runs on another
// machine. Editing happens here rather than per-stage because the address is
// a property of the deployment, not of the book.

function shortHost(url) {
  try {
    const u = new URL(url);
    return u.port ? `${u.hostname}:${u.port}` : u.hostname;
  } catch (e) { return url; }
}

// -- LLM Setup ------------------------------------------------------------
// Which cards run the model, how many workers each, and ONE context size for
// every worker (a call is budgeted against the smallest slot in the pool, so a
// bigger slot on one card would be VRAM spent for nothing). Saved per project;
// Apply recreates the LLM containers and loads once per card to measure.

function llmEstimateMib(card, workers, ctx) {
  const v = card.vram;
  return Math.round(v.fixed + v.per_1k * workers * ctx / 1000 + v.per_worker * workers);
}

const gb = mib => (mib / 1024).toFixed(1);

async function refreshLLMSetupSummary() {
  const el = document.getElementById("llm-setup-summary");
  if (!el) return;
  try {
    const d = await api("/api/llm/setup");
    el.textContent = d.summary + (d.custom ? "" : " (starting setup)");
  } catch (e) {
    el.textContent = "";
  }
}

async function showLLMSetupModal() {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  modal.innerHTML = `<div class="ab-modal-title">LLM Setup</div><div class="ab-modal-sub">Loading...</div>`;
  backdrop.appendChild(modal);
  document.body.appendChild(backdrop);
  backdrop.addEventListener("click", e => { if (e.target === backdrop && !modal.dataset.busy) backdrop.remove(); });

  let d;
  try {
    d = await api("/api/llm/setup");
  } catch (e) {
    modal.innerHTML = `<div class="ab-modal-title">LLM Setup</div><div class="ab-modal-sub">Couldn't load: ${escapeHtml(e.message)}</div>`;
    return;
  }
  const lim = d.limits;
  // What runs NOW, to take the model's own share back out of "in use" when it
  // is resident -- otherwise the bar would count our model twice.
  const running = Object.fromEntries(d.cards.map(c => [c.service, { workers: c.workers, ctx: d.ctx_per_worker }]));
  const st = { ctx: d.ctx_per_worker,
               cards: Object.fromEntries(d.cards.map(c => [c.service, { enabled: c.enabled, workers: c.workers }])) };

  const cardRow = c => `
    <div class="ab-char-card" style="display:block;background:var(--color-neutral-100);cursor:default" data-card="${c.service}">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <button class="ab-toggle${c.enabled ? " on" : ""}" data-llm-enable="${c.service}" title="Take this card out to keep it free for something else"><span class="ab-toggle-knob"></span></button>
        <div style="font-weight:700;flex:1">${escapeHtml(c.label)}</div>
        <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:var(--color-neutral-700)">
          workers
          <input class="input" type="number" min="1" max="${lim.max_workers}" step="1" value="${c.workers}"
                 data-llm-workers="${c.service}" style="width:80px;padding:6px 8px">
        </label>
      </div>
      <div style="margin-top:10px;height:14px;border-radius:7px;background:var(--color-bg);border:1px solid var(--color-neutral-300);overflow:hidden;display:flex">
        <div data-llm-others="${c.service}" style="background:var(--color-accent-2)"></div>
        <div data-llm-est="${c.service}" style="background:var(--color-accent)"></div>
      </div>
      <div data-llm-text="${c.service}" style="font-size:12px;color:var(--color-neutral-700);margin-top:6px"></div>
      ${c.measured && c.measured.measured_mib
        ? `<div style="font-size:12px;color:var(--color-neutral-700);margin-top:2px">Last applied: measured ${gb(c.measured.measured_mib)} GB`
          + (c.measured.estimate_mib ? ` (estimated ${gb(c.measured.estimate_mib)} GB)` : "") + `.</div>`
        : ""}
      ${c.reachable ? "" : c.offline
        ? `<div style="font-size:12px;color:#a89984;margin-top:2px">Offline: its computer is off or not lending its cards. It gets this project's setup when it is back.</div>`
        : `<div style="font-size:12px;color:#fb4934;margin-top:2px">This card's LLM container is not answering.</div>`}
    </div>`;

  const chips = [40000, 60000, 90000, 128000].filter(v => v >= lim.min_ctx && v <= lim.max_ctx);
  modal.innerHTML = `
    <div class="ab-modal-title">LLM Setup</div>
    <div class="ab-modal-sub">
      Which cards run <b>${escapeHtml(d.model || "the model")}</b>, and how many workers each. Every text stage runs
      that many calls at once. One context size for every worker: calls are budgeted against the smallest, so a
      bigger one on a single card would cost VRAM and never be used. Saved with this project.
    </div>
    ${d.model_error ? `<div class="ab-summary" style="color:#fb4934">${escapeHtml(d.model_error)}</div>` : ""}
    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
      <label style="font-size:13px;color:var(--color-neutral-700)">Context per worker (tokens)</label>
      <input class="input" type="number" id="llm-ctx" min="${lim.min_ctx}" max="${lim.max_ctx}" step="${lim.ctx_step}"
             value="${st.ctx}" style="width:120px;padding:6px 8px">
      ${chips.map(v => `<button class="btn btn-secondary" data-llm-chip="${v}" style="padding:4px 10px;font-size:12px">${v / 1000}k</button>`).join("")}
    </div>
    <div style="font-size:12px;color:var(--color-neutral-700);margin-top:-8px">
      ${lim.min_ctx.toLocaleString()} to ${lim.max_ctx.toLocaleString()}. Below ${lim.min_ctx / 1000}k the largest calls
      (a long chapter in the cook, speaker resolution) no longer fit and fail.
    </div>
    <div style="display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--color-neutral-700);margin-bottom:-8px">
      ${[["var(--color-accent-2)", "already in use (desktop, other apps)"],
         ["var(--color-accent)", "this setup's model (estimate)"],
         ["var(--color-bg)", "left free"]].map(([color, what]) =>
        `<span style="display:flex;align-items:center;gap:6px"><span style="width:12px;height:12px;border-radius:3px;background:${color};border:1px solid var(--color-neutral-300)"></span>${what}</span>`).join("")}
    </div>
    <div style="display:flex;flex-direction:column;gap:var(--space-3)">${d.cards.map(cardRow).join("")}</div>
    <div id="llm-total" style="font-size:13px"></div>
    <div id="llm-result"></div>
    <div class="ab-modal-actions">
      ${d.custom ? `<button class="btn btn-secondary" id="llm-reset" style="margin-right:auto">Reset to starting setup</button>` : ""}
      <button class="btn btn-secondary" id="llm-close" data-read-only-ok>Cancel</button>
      <button class="btn btn-primary" id="llm-apply">Apply</button>
    </div>`;

  const update = () => {
    let workers = 0, over = false;
    for (const c of d.cards) {
      const mine = st.cards[c.service];
      const total = c.total_mib || 1;
      const ownNow = c.llm_resident ? llmEstimateMib(c, running[c.service].workers, running[c.service].ctx) : 0;
      const others = Math.max(0, (c.used_mib || 0) - ownNow);
      const est = mine.enabled ? llmEstimateMib(c, mine.workers, st.ctx) : 0;
      const doesNotFit = others + est > total;
      over = over || (mine.enabled && doesNotFit);
      if (mine.enabled) workers += mine.workers;
      modal.querySelector(`[data-llm-others="${c.service}"]`).style.width = `${Math.min(100, others / total * 100)}%`;
      const estBar = modal.querySelector(`[data-llm-est="${c.service}"]`);
      estBar.style.width = `${Math.min(100 - Math.min(100, others / total * 100), est / total * 100)}%`;
      estBar.style.background = doesNotFit ? "#fb4934" : "var(--color-accent)";
      modal.querySelector(`[data-llm-workers="${c.service}"]`).disabled = !mine.enabled;
      modal.querySelector(`[data-llm-text="${c.service}"]`).innerHTML = c.total_mib == null
        ? "Card not found -- no VRAM reading."
        : mine.enabled
          ? `≈ <b>${gb(est)} GB</b> for the model &middot; ${gb(others)} GB already in use &middot; `
            + (doesNotFit ? `<b style="color:#fb4934">${gb(others + est - total)} GB over</b> its ${gb(total)} GB -- the load will most likely fail`
                          : `${gb(total - others - est)} GB left of ${gb(total)} GB`)
          : `Not used -- left free (${gb(others)} GB of ${gb(total)} GB in use now).`;
    }
    modal.querySelector("#llm-total").innerHTML = workers
      ? `<b>${workers} worker(s)</b> &times; ${(st.ctx / 1000).toFixed(st.ctx % 1000 ? 1 : 0)}k tokens.`
        + (over ? ` <span style="color:#fb4934">At least one card is estimated over its memory.</span>` : "")
      : `<span style="color:#fb4934">No card is running the model -- every text stage needs at least one.</span>`;
  };

  const ctxInput = modal.querySelector("#llm-ctx");
  ctxInput.addEventListener("input", () => { st.ctx = parseInt(ctxInput.value, 10) || 0; update(); });
  for (const chip of modal.querySelectorAll("[data-llm-chip]")) {
    chip.addEventListener("click", () => { st.ctx = parseInt(chip.dataset.llmChip, 10); ctxInput.value = st.ctx; update(); });
  }
  for (const btn of modal.querySelectorAll("[data-llm-enable]")) {
    btn.addEventListener("click", () => {
      const mine = st.cards[btn.dataset.llmEnable];
      mine.enabled = !mine.enabled;
      btn.classList.toggle("on", mine.enabled);
      update();
    });
  }
  for (const input of modal.querySelectorAll("[data-llm-workers]")) {
    input.addEventListener("input", () => { st.cards[input.dataset.llmWorkers].workers = parseInt(input.value, 10) || 0; update(); });
  }
  update();

  const result = modal.querySelector("#llm-result");
  const closeBtn = modal.querySelector("#llm-close");
  closeBtn.addEventListener("click", () => backdrop.remove());

  const showResult = r => {
    const lines = r.cards.map(c => {
      if (!c.enabled) return `<div>${escapeHtml(c.label)}: not used.</div>`;
      if (c.error) return `<div style="color:#fb4934">${escapeHtml(c.label)}: ${escapeHtml(c.error)}</div>`;
      return `<div>${escapeHtml(c.label)}: ${c.workers} worker(s), measured <b>${c.measured_mib != null ? gb(c.measured_mib) : "?"} GB</b>`
        + ` (estimated ${gb(c.estimate_mib)} GB)${c.restarted ? "" : " -- unchanged, not restarted"}.</div>`;
    });
    result.innerHTML = `<div class="ab-summary">${lines.join("")}</div>`;
  };

  const run = async (path, body, busyText) => {
    modal.dataset.busy = "1";
    for (const b of modal.querySelectorAll("button, input")) b.disabled = true;
    result.innerHTML = `<div class="ab-summary">${busyText}</div>`;
    try {
      const r = await api(path, body ? { method: "POST", headers: { "Content-Type": "application/json" },
                                         body: JSON.stringify(body) } : { method: "POST" });
      showResult(r);
      refreshLLMSetupSummary();
      closeBtn.textContent = "Close";
    } catch (e) {
      result.innerHTML = `<div class="ab-summary" style="color:#fb4934">${escapeHtml(e.message)}</div>`;
    } finally {
      delete modal.dataset.busy;
      for (const b of modal.querySelectorAll("button, input")) b.disabled = false;
      update();
    }
  };

  modal.querySelector("#llm-apply").addEventListener("click", () => {
    if (!(st.ctx >= lim.min_ctx && st.ctx <= lim.max_ctx)) {
      result.innerHTML = `<div class="ab-summary" style="color:#fb4934">Context per worker must be between ${lim.min_ctx.toLocaleString()} and ${lim.max_ctx.toLocaleString()}.</div>`;
      return;
    }
    if (!Object.values(st.cards).some(c => c.enabled)) return;
    if (!confirm("Apply this LLM setup?\n\nThe LLM containers restart, then each card loads the model once so its real "
                 + "memory use can be measured -- about a minute. Nothing else may be running.")) return;
    run("/api/llm/setup", { ctx_per_worker: st.ctx, cards: st.cards },
        "Applying -- restarting the LLM containers and measuring each card...");
  });
  modal.querySelector("#llm-reset")?.addEventListener("click", () => {
    if (!confirm("Go back to the starting setup (the hand-kept ai-tts presets) for this project?")) return;
    run("/api/llm/setup/reset", null, "Restoring the starting setup...");
  });
}

document.getElementById("llm-setup-btn").addEventListener("click", showLLMSetupModal);

// -- TTS / seed-vc Setup ---------------------------------------------------
// Same shape as the LLM Setup: one row per card, on/off and (TTS only) lines
// per batch, a VRAM bar per card. Off stops that card's container. Saved per
// project; see lib/audio_setup.py.

function vramLegend() {
  return `<div style="display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--color-neutral-700);margin-bottom:-8px">
    ${[["var(--color-accent-2)", "already in use (desktop, other apps)"],
       ["var(--color-accent)", "this setup's peak (estimate)"],
       ["var(--color-bg)", "left free"]].map(([color, what]) =>
      `<span style="display:flex;align-items:center;gap:6px"><span style="width:12px;height:12px;border-radius:3px;background:${color};border:1px solid var(--color-neutral-300)"></span>${what}</span>`).join("")}
  </div>`;
}

// The "TTS" buttons and summaries mean the active backend's servers: Qwen's
// qwen3-tts pair, or in a Breeze project the breeze-tts pair.
function audioSetupKind(kind) {
  return kind === "tts" && state.audioBackend === "breeze" ? "breeze" : kind;
}

async function refreshAudioSetupSummaries() {
  for (const kind of ["tts", "seed_vc"]) {
    const spans = document.querySelectorAll(`[data-audio-summary="${kind}"]`);
    if (!spans.length) continue;
    let text = "";
    try {
      const d = await api(`/api/audio/setup/${audioSetupKind(kind)}`);
      text = d.summary + (d.custom ? "" : " (default setup)");
    } catch (e) { /* leave empty */ }
    for (const span of spans) span.textContent = text;
  }
}

async function showAudioSetupModal(kind) {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  const title = { tts: "TTS Setup", seed_vc: "seed-vc Setup", breeze: "Breeze TTS Setup" }[kind];
  modal.innerHTML = `<div class="ab-modal-title">${title}</div><div class="ab-modal-sub">Loading...</div>`;
  backdrop.appendChild(modal);
  document.body.appendChild(backdrop);
  backdrop.addEventListener("click", e => { if (e.target === backdrop && !modal.dataset.busy) backdrop.remove(); });

  let d;
  try {
    d = await api(`/api/audio/setup/${kind}`);
  } catch (e) {
    modal.innerHTML = `<div class="ab-modal-title">${title}</div><div class="ab-modal-sub">Couldn't load: ${escapeHtml(e.message)}</div>`;
    return;
  }
  const isTTS = kind === "tts";
  const lim = d.limits;
  const st = Object.fromEntries(d.cards.map(c => [c.service, { enabled: c.enabled, lines: c.lines }]));
  const estimate = (c, lines) => isTTS
    ? Math.round(c.vram.fixed + c.vram.per_char * lines * lim.chars_per_line)
    : c.vram.fixed;

  const measuredLine = c => {
    const m = c.measured;
    if (!m) return "";
    if (m.error) return `<div style="font-size:12px;color:#fb4934;margin-top:2px">Last applied: ${escapeHtml(m.error)}</div>`;
    if (m.peak_mib == null) return "";
    return `<div style="font-size:12px;color:var(--color-neutral-700);margin-top:2px">Last applied: peak ${gb(m.peak_mib)} GB at
      ${m.lines} lines per batch${m.lines_per_second ? `, ${m.lines_per_second} lines/s` : ""}.</div>`;
  };

  const cardRow = c => `
    <div class="ab-char-card" style="display:block;background:var(--color-neutral-100);cursor:default">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <button class="ab-toggle${c.enabled ? " on" : ""}" data-audio-enable="${c.service}" ${c.primary ? "disabled" : ""}
                title="${c.primary ? "Registers and designs every voice -- always on" : "Off stops this card's container, leaving the card free"}"><span class="ab-toggle-knob"></span></button>
        <div style="font-weight:700;flex:1">${escapeHtml(c.label)}${c.primary ? ` <span style="font-weight:400;font-size:12px;color:var(--color-neutral-700)">(primary -- registers and designs voices)</span>` : ""}</div>
        ${isTTS ? `<label style="display:flex;align-items:center;gap:6px;font-size:13px;color:var(--color-neutral-700)">
          lines per batch
          <input class="input" type="number" min="${lim.min_lines}" max="${lim.max_lines}" step="1" value="${c.lines}"
                 data-audio-lines="${c.service}" style="width:80px;padding:6px 8px">
        </label>` : ""}
      </div>
      <div style="margin-top:10px;height:14px;border-radius:7px;background:var(--color-bg);border:1px solid var(--color-neutral-300);overflow:hidden;display:flex">
        <div data-audio-others="${c.service}" style="background:var(--color-accent-2)"></div>
        <div data-audio-est="${c.service}" style="background:var(--color-accent)"></div>
      </div>
      <div data-audio-text="${c.service}" style="font-size:12px;color:var(--color-neutral-700);margin-top:6px"></div>
      ${c.greedy ? `<div style="font-size:12px;color:var(--color-neutral-700);margin-top:2px">ROCm also takes spare memory for kernel
        workspaces while this card ${kind === "seed_vc" ? "converts" : "renders"}, so real use can climb above the estimate, toward what is free.</div>` : ""}
      ${measuredLine(c)}
      ${c.enabled && !c.running ? `<div style="font-size:12px;color:#fb4934;margin-top:2px">Its container is not running -- Apply starts it.</div>` : ""}
    </div>`;

  modal.innerHTML = `
    <div class="ab-modal-title">${title}</div>
    <div class="ab-modal-sub">${isTTS
      ? "Which cards narrate, and how many lines each one renders per batch. Bigger batches render faster and need more VRAM (measured on the R9700: 1.0 lines/s at 12, 2.2 at 48). Voice design always runs on the primary."
      : kind === "breeze"
        ? "Which cards run Breeze TTS 2. Voice design spreads over every card that is on; either card can be the only one. The same seed gives a different voice on each card, so a voice is always regenerated on the card that made it while that card is on. While this project is on Breeze, the Qwen3-TTS and seed-vc servers stay stopped."
        : "Which cards convert emotion packs. Each character's pack goes to whichever card is free (~50 s on the 4070, ~90 s on the R9700)."}
      Switching a card off stops its container. Saved with this project.</div>
    ${vramLegend()}
    <div style="display:flex;flex-direction:column;gap:var(--space-3)">${d.cards.map(cardRow).join("")}</div>
    ${kind === "breeze" ? `
    <div class="ab-char-card" style="display:block;background:var(--color-neutral-100);cursor:default;margin-top:var(--space-3)">
      <label style="display:flex;align-items:center;gap:8px;font-weight:700">
        Direction cfg
        <input class="input" type="number" id="audio-direction-cfg" step="0.5"
               min="${d.direction_cfg_range[0]}" max="${d.direction_cfg_range[1]}" value="${d.direction_cfg}"
               style="width:80px;padding:6px 8px">
      </label>
      <div style="font-size:12px;color:var(--color-neutral-700);margin-top:4px">How hard a directed line follows its
        direction (default ${d.direction_cfg_default}). Lower is gentler but may ignore the direction and vocal events;
        higher is more emphatic and can turn harsh. Every line is directed (narration without its own direction gets a
        default one), so changing it re-renders the whole book on the next run. Never below 2.</div>
    </div>` : ""}
    <div id="audio-result"></div>
    <div class="ab-modal-actions">
      ${d.custom ? `<button class="btn btn-secondary" id="audio-reset" style="margin-right:auto">Reset to default</button>` : ""}
      <button class="btn btn-secondary" id="audio-close" data-read-only-ok>Cancel</button>
      <button class="btn btn-primary" id="audio-apply">Apply</button>
    </div>`;

  const update = () => {
    for (const c of d.cards) {
      const mine = st[c.service];
      const total = c.total_mib || 1;
      // A model already loaded on this card is part of used_mib; take its
      // resident share back out so the bar does not count this server twice.
      const others = Math.max(0, (c.used_mib || 0) - (c.resident ? c.vram.fixed : 0));
      const est = mine.enabled ? estimate(c, mine.lines) : 0;
      const doesNotFit = others + est > total;
      const othersPct = Math.min(100, others / total * 100);
      modal.querySelector(`[data-audio-others="${c.service}"]`).style.width = `${othersPct}%`;
      const bar = modal.querySelector(`[data-audio-est="${c.service}"]`);
      bar.style.width = `${Math.min(100 - othersPct, est / total * 100)}%`;
      bar.style.background = doesNotFit ? "#fb4934" : "var(--color-accent)";
      const linesInput = modal.querySelector(`[data-audio-lines="${c.service}"]`);
      if (linesInput) linesInput.disabled = !mine.enabled;
      modal.querySelector(`[data-audio-text="${c.service}"]`).innerHTML = c.total_mib == null
        ? "Card not found -- no VRAM reading."
        : mine.enabled
          ? `≈ <b>${gb(est)} GB</b> at peak &middot; ${gb(others)} GB already in use &middot; `
            + (doesNotFit ? `<b style="color:#fb4934">${gb(others + est - total)} GB over</b> its ${gb(total)} GB -- expect out-of-memory retries`
                          : `${gb(total - others - est)} GB left of ${gb(total)} GB`)
          : `Off -- container stopped, card left free (${gb(others)} GB of ${gb(total)} GB in use now).`;
    }
  };

  for (const btn of modal.querySelectorAll("[data-audio-enable]")) {
    btn.addEventListener("click", () => {
      const mine = st[btn.dataset.audioEnable];
      mine.enabled = !mine.enabled;
      btn.classList.toggle("on", mine.enabled);
      update();
    });
  }
  for (const input of modal.querySelectorAll("[data-audio-lines]")) {
    input.addEventListener("input", () => { st[input.dataset.audioLines].lines = parseInt(input.value, 10) || 0; update(); });
  }
  update();

  const result = modal.querySelector("#audio-result");
  const closeBtn = modal.querySelector("#audio-close");
  closeBtn.addEventListener("click", () => backdrop.remove());

  const showResult = r => {
    const lines = r.cards.map(c => {
      const what = c.stopped ? "off, container stopped" : c.started ? "on, container started" : (c.enabled ? "on" : "off");
      if (c.error) return `<div style="color:#fb4934">${escapeHtml(c.label)}: ${escapeHtml(c.error)}</div>`;
      if (isTTS && c.enabled && c.peak_mib != null) {
        return `<div>${escapeHtml(c.label)}: ${c.lines} lines per batch, peak <b>${gb(c.peak_mib)} GB</b>`
          + ` (estimated ${gb(c.estimate_mib)} GB), ${c.lines_per_second} lines/s.</div>`;
      }
      return `<div>${escapeHtml(c.label)}: ${what}${c.note ? ` -- ${escapeHtml(c.note)}` : ""}.</div>`;
    });
    result.innerHTML = `<div class="ab-summary">${lines.join("")}</div>`;
  };

  const run = async (path, body, busyText) => {
    modal.dataset.busy = "1";
    for (const b of modal.querySelectorAll("button, input")) b.disabled = true;
    result.innerHTML = `<div class="ab-summary">${busyText}</div>`;
    try {
      const r = await api(path, body ? { method: "POST", headers: { "Content-Type": "application/json" },
                                         body: JSON.stringify(body) } : { method: "POST" });
      showResult(r);
      refreshAudioSetupSummaries();
      closeBtn.textContent = "Close";
    } catch (e) {
      result.innerHTML = `<div class="ab-summary" style="color:#fb4934">${escapeHtml(e.message)}</div>`;
    } finally {
      delete modal.dataset.busy;
      for (const b of modal.querySelectorAll("button, input")) {
        b.disabled = b.dataset.audioEnable ? d.cards.find(c => c.service === b.dataset.audioEnable)?.primary : false;
      }
      update();
    }
  };

  modal.querySelector("#audio-apply").addEventListener("click", () => {
    if (isTTS && Object.values(st).some(c => c.enabled && !(c.lines >= lim.min_lines && c.lines <= lim.max_lines))) {
      result.innerHTML = `<div class="ab-summary" style="color:#fb4934">Lines per batch must be between ${lim.min_lines} and ${lim.max_lines}.</div>`;
      return;
    }
    if (!Object.values(st).some(c => c.enabled)) {
      result.innerHTML = `<div class="ab-summary" style="color:#fb4934">At least one card has to stay on.</div>`;
      return;
    }
    if (!confirm(isTTS
      ? `Apply this TTS setup?\n\nCards switched on or off have their containers started or stopped, and each card renders one worst-case batch so its real peak can be measured -- under a minute. Nothing else may be running.`
      : `Apply this ${title}?\n\nCards switched on or off have their containers started or stopped. Nothing else may be running.`)) return;
    const body = { cards: st };
    if (kind === "breeze") {
      const cfg = parseFloat(modal.querySelector("#audio-direction-cfg").value);
      const [lo, hi] = d.direction_cfg_range;
      if (!(cfg >= lo && cfg <= hi)) {
        result.innerHTML = `<div class="ab-summary" style="color:#fb4934">The direction cfg must be between ${lo} and ${hi}.</div>`;
        return;
      }
      body.direction_cfg = cfg;
    }
    run(`/api/audio/setup/${kind}`, body,
        isTTS ? "Applying -- starting/stopping containers and measuring each card..." : "Applying -- starting/stopping containers...");
  });
  modal.querySelector("#audio-reset")?.addEventListener("click", () => {
    if (!confirm(`Go back to the default ${title} (every card on${isTTS ? ", 12 lines per batch" : ""}) for this project?`)) return;
    run(`/api/audio/setup/${kind}/reset`, null, "Restoring the default setup...");
  });
}

for (const btn of document.querySelectorAll("[data-audio-setup]")) {
  btn.addEventListener("click", () => showAudioSetupModal(audioSetupKind(btn.dataset.audioSetup)));
}

async function refreshEndpointsSummary() {
  const summary = document.getElementById("endpoints-summary");
  try {
    const { services } = await api("/api/endpoints");
    summary.textContent = Object.values(services)
      .map(s => `${s.label} ${shortHost(s.active)}`).join("  ·  ");
  } catch (e) {
    summary.textContent = "";
  }
}

async function showEndpointsModal() {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  modal.innerHTML = `<div class="ab-modal-title">Model servers</div><div class="ab-modal-sub">Loading...</div>`;
  backdrop.appendChild(modal);
  document.body.appendChild(backdrop);
  backdrop.addEventListener("click", e => { if (e.target === backdrop) backdrop.remove(); });

  let services;
  try {
    ({ services } = await api("/api/endpoints"));
  } catch (e) {
    modal.innerHTML = `<div class="ab-modal-title">Model servers</div><div class="ab-modal-sub">Couldn't load: ${e.message}</div>`;
    return;
  }

  const rows = Object.entries(services).map(([key, s]) => {
    // Extra backends are shown but not edited here (endpoints.json holds
    // the list). The LLM uses all of them, TTS narration too (lib/endpoints.py).
    const extras = (s.backends || []).slice(1);
    const extraNote = extras.length
      ? `<div style="font-size:12px;color:var(--color-neutral-700);margin-top:4px">
           +${extras.length} more configured (${extras.map(b => shortHost(b.base_url)).join(", ")})${key === "llm"
             ? " -- all in use: calls are spread across every enabled LLM backend. The Test button checks only this first one."
             : key === "tts"
             ? " -- narration only: chapters render on every enabled server that is up; this first one alone registers and designs voices."
             : " -- not used: this service uses only its first address."}
         </div>`
      : "";
    const envNote = s.locked_by_env
      ? `<div style="font-size:12px;color:var(--color-neutral-700);margin-top:4px">
           Pinned by <code>${s.env_var}</code> in the environment -- edit that, not this.
         </div>`
      : "";
    return `
      <div class="ab-char-card" style="display:block;background:var(--color-neutral-100);cursor:default">
        <div style="display:flex;justify-content:space-between;align-items:baseline;gap:10px">
          <div style="font-weight:700">${s.label}</div>
          <div style="font-size:12px;color:var(--color-neutral-700)">default ${s.default}</div>
        </div>
        <div style="font-size:13px;color:var(--color-neutral-700);margin-top:2px">${s.help}</div>
        <div style="display:flex;gap:8px;margin-top:8px;align-items:center">
          <input class="input" data-ep-input="${key}" value="${s.active}" ${s.locked_by_env ? "disabled" : ""}>
          <button class="btn btn-secondary" data-ep-test="${key}" style="flex:none">Test</button>
        </div>
        <div style="font-size:13px;margin-top:6px" data-ep-result="${key}"></div>
        ${envNote}${extraNote}
      </div>`;
  }).join("");

  modal.innerHTML = `
    <div class="ab-modal-title">Model servers</div>
    <div class="ab-modal-sub">
      Where each service runs. Takes effect on the next request -- no restart, and a job already
      running keeps using the address it started with.
    </div>
    <div style="display:flex;flex-direction:column;gap:var(--space-3)">${rows}</div>
    <div class="ab-char-card" style="display:block;background:var(--color-neutral-100);cursor:default;opacity:.75">
      <div style="font-weight:700">Several LLM backends at once</div>
      <div style="font-size:13px;color:var(--color-neutral-700);margin-top:2px">
        Every enabled LLM backend is used. Backends serving the same model id form one pool, and each
        call goes to the one with the most free slots -- e.g. one Gemma per GPU, five slots each.
        Configured: ${(services.llm && services.llm.backends || []).filter(b => b.enabled !== false)
          .map(b => escapeHtml(b.label || b.base_url)).join(" &middot; ") || "none"}.
        This box edits only the first. Narration likewise spreads over every enabled TTS server;
        seed-vc uses only its first.
      </div>
    </div>
    <div id="ep-error" style="font-size:13px;color:var(--color-accent-700)"></div>
    <div class="ab-modal-actions">
      <button class="btn btn-secondary" id="ep-close" data-read-only-ok>Close</button>
      <button class="btn btn-primary" id="ep-save">Save</button>
    </div>`;

  modal.querySelector("#ep-close").addEventListener("click", () => backdrop.remove());

  for (const btn of modal.querySelectorAll("[data-ep-test]")) {
    btn.addEventListener("click", async () => {
      const key = btn.dataset.epTest;
      const out = modal.querySelector(`[data-ep-result="${key}"]`);
      out.style.color = "var(--color-neutral-700)";
      out.textContent = "Testing...";
      try {
        const r = await api(`/api/endpoints/${key}/test`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ base_url: modal.querySelector(`[data-ep-input="${key}"]`).value }),
        });
        out.style.color = r.ok ? "var(--color-accent-2-900)" : "var(--color-accent-700)";
        out.textContent = `${r.ok ? "✅" : r.reachable ? "⚠️" : "❌"} ${r.detail}`;
      } catch (e) {
        out.style.color = "var(--color-accent-700)";
        out.textContent = `❌ ${e.message}`;
      }
    });
  }

  modal.querySelector("#ep-save").addEventListener("click", async () => {
    const err = modal.querySelector("#ep-error");
    err.textContent = "";
    try {
      for (const [key, s] of Object.entries(services)) {
        if (s.locked_by_env) continue;
        const value = modal.querySelector(`[data-ep-input="${key}"]`).value.trim();
        if (value === s.active && (s.backends || []).length) continue;
        // Replace the first backend, keep any extras that were staged for
        // the future multi-backend case rather than silently dropping them.
        const rest = (s.backends || []).slice(1);
        await api(`/api/endpoints/${key}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ backends: [{ base_url: value, enabled: true, label: "" }, ...rest] }),
        });
      }
    } catch (e) {
      err.textContent = e.message;
      return;
    }
    backdrop.remove();
    await refreshEndpointsSummary();
    consoleLog("Model server addresses updated.");
  });
}

document.getElementById("advanced-endpoints-btn").addEventListener("click", showEndpointsModal);

// A server that has been running since before a code change keeps executing
// the old version, with nothing anywhere saying so. Persistent banner rather
// than a console line: the console scrolls, and this stays true until someone
// restarts. Logged once per distinct file set so a long session doesn't repeat
// itself every three seconds.
let _lastCodeStale = null;
function renderCodeStale(stale) {
  const bar = document.getElementById("code-stale-bar");
  if (!bar) return;
  if (!stale) {
    bar.hidden = true;
    _lastCodeStale = null;
    return;
  }
  bar.hidden = false;
  bar.textContent = stale.message;
  const key = (stale.files || []).join("|");
  if (key !== _lastCodeStale) {
    _lastCodeStale = key;
    consoleLog(`WARNING: ${stale.message}`);
  }
}

// One status call at a time (see v2 shell.js pollStatus).
let statusOut = false;
async function pollStatus() {
  if (statusOut) return;
  statusOut = true;
  try {
    const s = await api("/api/status");
    if (s.gpus && s.gpus.length) {
      // One reading and one bar per card: the LLM, TTS and seed-vc all span
      // both now, and a single bar could only ever describe one of them.
      const short = n => /NVIDIA/.test(n) ? n.replace(/^NVIDIA GeForce /, "") : n;
      document.getElementById("status-vram").innerHTML = "VRAM " + s.gpus.map(g =>
        `<span style="display:inline-flex;align-items:center;gap:5px;margin-left:8px">${escapeHtml(short(g.name))} `
        + `${(g.used / 1024).toFixed(1)}/${(g.total / 1024).toFixed(0)} GB`
        + `<progress class="ab-vram-bar${g.used / g.total > 0.85 ? " high" : ""}" max="${g.total}" value="${g.used}"></progress></span>`
      ).join("");
      document.getElementById("vram-bar").style.display = "none";
    } else if (s.vram) {
      document.getElementById("status-vram").textContent = `VRAM ${s.vram.used}/${s.vram.total} MiB`;
      const bar = document.getElementById("vram-bar");
      bar.style.display = "";
      bar.max = s.vram.total;
      bar.value = s.vram.used;
      bar.classList.toggle("high", s.vram.used / s.vram.total > 0.85);
    }
    document.getElementById("status-llm").textContent = s.llm_model ? `LLM: ${s.llm_model}` : "LLM idle";
    document.getElementById("dot-llm").classList.toggle("on", !!s.llm_model);
    document.getElementById("status-tts").textContent = s.tts_model ? `TTS: ${s.tts_model}` : "TTS idle";
    document.getElementById("dot-tts").classList.toggle("on", !!s.tts_model);
    document.getElementById("status-jobs").textContent = `${s.active_jobs} job(s)`;
    document.getElementById("dot-jobs").classList.toggle("busy", s.active_jobs > 0);
    renderCodeStale(s.code_stale);
  } catch (e) {
    // Backend unreachable (e.g. mid emergency-stop) -- just leave the panel stale, don't spam errors.
  } finally {
    statusOut = false;
  }
}
setInterval(pollStatus, 3000);

document.getElementById("start-llm-btn").addEventListener("click", async () => {
  consoleLog("Starting the LLM containers (llm-4070, llm-r9700)...");
  try {
    await api("/api/llm/start", { method: "POST" });
    consoleLog("LLM containers are up.");
  } catch (e) {
    consoleLog(`Start failed: ${e.message}`);
  }
});

document.getElementById("force-stop-llm-btn").addEventListener("click", async () => {
  if (!confirm("Stop the LLM? This cancels every running text job (extraction, chunking, enrichment, ...) and recreates the LLM containers on both cards. Finished work is kept; a re-run picks up where it stopped.")) return;
  consoleLog("Force-stopping LLM (recreating llm-4070 and llm-r9700)...");
  try {
    const r = await api("/api/llm/force-stop", { method: "POST" });
    consoleLog(`LLM stopped${r.cancelled.length ? ` -- cancelled: ${r.cancelled.join(", ")}` : ""}; ` +
               "containers recreated, the model loads again on the next call.");
  } catch (e) {
    consoleLog(`Force-stop failed: ${e.message}`);
  }
});

document.getElementById("start-tts-btn").addEventListener("click", async () => {
  consoleLog("Starting TTS containers (podman-compose up -d)...");
  try {
    await api("/api/tts/start", { method: "POST" });
    consoleLog("TTS containers are up.");
  } catch (e) {
    consoleLog(`Start failed: ${e.message}`);
  }
});

document.getElementById("force-stop-tts-btn").addEventListener("click", async () => {
  if (!confirm("Restart the qwen3-tts + seed-vc containers? This aborts any in-flight generation or conversion across every running job.")) return;
  consoleLog("Force-stopping TTS (restarting containers)...");
  try {
    await api("/api/tts/force-stop", { method: "POST" });
    consoleLog("TTS containers restarted.");
  } catch (e) {
    consoleLog(`Force-stop failed: ${e.message}`);
  }
});

document.getElementById("emergency-stop-btn").addEventListener("click", async () => {
  if (!confirm("Terminate the backend process outright? You'll need to restart the server manually.")) return;
  try {
    await fetch("/api/emergency-stop", { method: "POST" });
  } catch (e) {
    // expected -- the connection drops as the process dies
  }
  consoleLog("Emergency stop sent. Restart the server manually.");
});

// -- toggle ------------------------------------------------------------

const verifyToggle = document.getElementById("toggle-verify");
verifyToggle.addEventListener("click", () => {
  state.verifyChapters = !state.verifyChapters;
  verifyToggle.classList.toggle("on", state.verifyChapters);
});

// Per-step "thinking" toggles -- reasoning_effort "low" (on) vs "none"
// (off). Found live that "low" isn't actually a reliable low ceiling on
// this server for open-ended structured-output tasks (a real run failed on
// every single chunk, the model spending its whole completion budget on
// reasoning); "none" fixed it and ran ~3-4x faster. Chunking defaults off
// to match; the others default on since they're proven fine as-is and this
// just makes the choice visible/overridable instead of hardcoded.
function wireThinkingToggle(buttonId, stateKey, defaultOn) {
  state[stateKey] = defaultOn;
  const btn = document.getElementById(buttonId);
  btn.classList.toggle("on", defaultOn);
  btn.addEventListener("click", () => {
    state[stateKey] = !state[stateKey];
    btn.classList.toggle("on", state[stateKey]);
  });
}
wireThinkingToggle("toggle-thinking-verify", "thinkingVerify", true);
wireThinkingToggle("toggle-thinking-cook", "thinkingCook", true);
wireThinkingToggle("toggle-thinking-enrich", "thinkingEnrich", true);
wireThinkingToggle("toggle-thinking-chunk", "thinkingChunk", false);
wireThinkingToggle("toggle-thinking-resolve", "thinkingResolve", true);

// Which control belongs to which recorded stage. One table so restoring and
// displaying cannot disagree about it.
const STAGE_CONTROLS = {
  verify:  { toggle: "toggle-thinking-verify",  key: "thinkingVerify" },
  cook:    { toggle: "toggle-thinking-cook",    key: "thinkingCook" },
  enrich:  { toggle: "toggle-thinking-enrich",  key: "thinkingEnrich" },
  chunk:   { toggle: "toggle-thinking-chunk",   key: "thinkingChunk" },
  resolve: { toggle: "toggle-thinking-resolve", key: "thinkingResolve" },
  // Wired separately below, with its own id -- listed here so restoring it
  // is not forgotten.
  enhance: { toggle: "enhance-thinking", key: "thinkingEnhance" },
};

// Put the controls back to what actually produced this project's artifacts.
// Recorded per stage when the stage RUNS, so a series reopened a year later
// generates volume 4 the way volumes 1-3 were generated rather than with
// whatever the shipped defaults have become. The model is no longer per stage:
// every stage runs on the project's LLM Setup (see showLLMSetupModal).
async function restoreProjectSettings() {
  let settings;
  try {
    settings = await api("/api/projects/settings");
  } catch (e) {
    return null;
  }
  state.projectSettings = settings;
  if (!settings.project) return settings;

  for (const [stage, ctl] of Object.entries(STAGE_CONTROLS)) {
    const stored = settings.stages[stage];
    if (!stored) continue;
    if (stored.reasoning_effort !== undefined && ctl.toggle) {
      const on = stored.reasoning_effort !== "none";
      state[ctl.key] = on;
      const btn = document.getElementById(ctl.toggle);
      if (btn) btn.classList.toggle("on", on);
    }
  }

  // The pre-project path fields are inert once a project is loaded -- both
  // config.vault_path() and config.output_dir() come from the project. Show
  // where things actually are instead of an editable control that does
  // nothing. The fields stay in the DOM: save-paths-btn's handler and
  // refreshConfig both address them, and the migration still reads the
  // stored output_dir to find the book.
  const legacy = document.getElementById("legacy-paths");
  const shown = document.getElementById("project-paths");
  const dir = settings.project;
  if (legacy && shown) {
    legacy.style.display = "none";
    shown.style.display = "block";
    // From the server, which computes them with the helpers that read and
    // write the files -- a list kept here went stale twice.
    const rows = (settings.paths || []).map(p => [p.what, p.path]);
    rows.push(["settings", settings.manifest || `${dir}/`]);
    const legacyNote = settings.legacy_layout
      ? `<div class="ab-resume-banner" style="margin:8px 0">This project is still on an older folder layout.
           Loading it moves everything into <code>Data/</code> (a rename -- nothing re-renders).
           <button class="btn btn-primary" id="move-layout-btn" style="margin-left:8px">Move it now</button></div>`
      : "";
    document.getElementById("project-paths-list").innerHTML = legacyNote + rows
      .map(([what, where]) => `<div><span style="display:inline-block;min-width:260px;color:var(--color-neutral-700);font-family:inherit">${escapeHtml(what)}</span>${escapeHtml(where)}</div>`)
      .join("");
    document.getElementById("move-layout-btn")?.addEventListener("click", async (ev) => {
      ev.target.disabled = true;
      ev.target.textContent = "Moving -- the TTS containers are being rebound...";
      try {
        await api("/api/projects/load", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: dir }),
        });
        location.reload();
      } catch (e) {
        ev.target.disabled = false;
        ev.target.textContent = "Move it now";
        alert(e.message);
      }
    });
  }

  const tiering = settings.cast_tiering || {};
  for (const [id, value] of [["cast-tier-min-chars", tiering.min_chars],
                             ["cast-tier-min-chapters", tiering.min_chapters]]) {
    const el = document.getElementById(id);
    if (el && value !== undefined) el.value = value;
  }
  return settings;
}



// -- Step 1: ingest + chapters ------------------------------------------------------------

function setDropLoaded(bookName, wordCount) {
  document.getElementById("drop-zone").classList.add("loaded");
  document.getElementById("drop-icon").style.display = "block";
  document.getElementById("drop-title").textContent = bookName;
  document.getElementById("drop-sub").textContent =
    wordCount != null ? `Loaded -- ${wordCount.toLocaleString()} words` : "Loaded";
  document.getElementById("browse-btn").textContent = "Choose a different file";
}

async function checkResumable(bookName) {
  const status = await api(`/api/book/status?name=${encodeURIComponent(bookName)}`);
  renderVolumes(status.volumes, status.has_chapters);
  const banner = document.getElementById("resume-banner");
  const doneA = (status.phase_a || []).filter(u => u.status === "done").length;
  const totalA = (status.phase_a || []).length;
  const doneB = (status.phase_b?.characters || []).filter(c => c.status === "done").length;
  const totalB = (status.phase_b?.characters || []).length;
  renderChunkStatus(status);
  renderCastIssues(status.cast_issues);
  loadEnhancements();     // fire-and-forget: the panel is independent of the resume banner
  const hasProgress = doneA > 0 || totalB > 0 || (status.characters_enriched || 0) > 0;
  if (!hasProgress) {
    banner.style.display = "none";
    return;
  }
  document.getElementById("resume-summary").textContent =
    `Phase A: ${doneA}/${totalA || "?"} unit(s) extracted. ` +
    `Phase B: ${doneB}/${totalB || "?"} character(s) consolidated. ` +
    `${status.characters_enriched || 0} enriched.`;
  banner.style.display = "block";
}

// characters.json and Characters/*.md are written from the same profile, so a
// divergence is stale state rather than a model failure -- and it is silent by
// nature: an orphan note sits inert until B2's skip_existing resurrects it by
// name, generations later. Shown above the cast rather than logged, because it
// stays true until someone acts on it and the console scrolls away.
function renderCastIssues(issues) {
  const box = document.getElementById("cast-issues");
  if (!box) return;
  if (!issues || !issues.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  box.innerHTML =
    `<strong>The cast and its notes disagree in ${issues.length} way(s).</strong> ` +
    `This is leftover state from an earlier run, not something the model got wrong. ` +
    `<ul style="margin:6px 0 0 18px">` +
    issues.map(i => `<li>${escapeHtml(i)}</li>`).join("") +
    `</ul>`;
}

// Scene chunking has no equivalent of the resume banner's on-load summary --
// found live that reloading the page (or restarting the server) after a
// chunking job finished gave no indication it had ever completed, only a
// blank "Run scene chunking" button as if nothing had happened.

async function showScriptModal(label) {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  modal.innerHTML = `<div class="ab-modal-title">Chapter ${label}</div><div class="ab-modal-sub">Loading script...</div>`;
  backdrop.appendChild(modal);
  backdrop.addEventListener("click", (ev) => { if (ev.target === backdrop) backdrop.remove(); });
  const onEsc = (ev) => { if (ev.key === "Escape") { backdrop.remove(); document.removeEventListener("keydown", onEsc); } };
  document.addEventListener("keydown", onEsc);
  document.body.appendChild(backdrop);

  let data;
  try {
    data = await api(`/api/chunking/script?label=${encodeURIComponent(label)}`);
  } catch (e) {
    modal.innerHTML = `<div class="ab-modal-title">Chapter ${label}</div><div class="ab-modal-sub">Couldn't load: ${e.message}</div>`;
    return;
  }

  const esc = (t) => String(t ?? "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  const speakers = data.speakers.map(([n, c]) => `${esc(n)} (${c})`).join(", ");
  const rows = data.lines.map((l, i) => `
    <div style="display:flex;gap:8px;padding:5px 0;border-bottom:1px solid var(--color-divider)">
      <span style="color:var(--color-neutral-700);font-size:11px;min-width:36px;text-align:right">${i}</span>
      <span style="min-width:150px;font-weight:600;font-size:12px">${esc(l.speaker)}</span>
      <span style="min-width:78px"><span class="tag tag-neutral" style="font-size:11px">${esc(l.emotion || "-")}</span></span>
      <span style="flex:1;font-size:13px">${esc(l.text)}</span>
    </div>`).join("");

  modal.innerHTML = `
    <div class="ab-modal-title">Chapter ${label} -- ${data.line_count} line(s)</div>
    <div class="ab-modal-sub">Speakers: ${speakers || "none"}</div>
    <input class="input" id="script-filter" placeholder="Filter by speaker, emotion or text..." style="padding:6px 10px">
    <div id="script-lines" style="max-height:60vh;overflow-y:auto">${rows}</div>
    <div class="ab-modal-actions"><button class="btn btn-secondary" id="script-close" data-read-only-ok>Close</button></div>`;
  modal.querySelector("#script-close").addEventListener("click", () => backdrop.remove());
  const filter = modal.querySelector("#script-filter");
  filter.addEventListener("input", () => {
    const q = filter.value.toLowerCase();
    for (const row of modal.querySelectorAll("#script-lines > div")) {
      row.style.display = !q || row.textContent.toLowerCase().includes(q) ? "flex" : "none";
    }
  });
}

// Every Re-chunk button asks through here (issue #48): what a fresh script
// throws away lives nowhere else, so the warning has to say so before the
// click, not after.
function confirmRechunk(label, what) {
  const layers = state.audioBackend === "breeze" ? "accepted rewrite edits and vocal events" : "accepted rewrite edits";
  return confirm(`Re-chunk Chapter ${label}?\n\n${what} Other chapters are untouched.\n\n`
    + "For this chapter the new script loses:\n"
    + "  - every speaker fixed by hand or by speaker resolution (they are stored only in the script)\n"
    + `  - its ${layers} (they are tied to the current lines and stop applying)\n\n`
    + "Lines whose text changes will need re-rendering.");
}

function renderChunkStatus(status) {
  const el = document.getElementById("chunk-status");
  const resetBtn = document.getElementById("chunk-reset-btn");
  const listToggle = document.getElementById("chunk-list-toggle");
  const listEl = document.getElementById("chunk-list");
  const phase4 = status.phase_4 || [];
  const doneUnits = phase4.filter(u => u.status === "done");
  const total = phase4.length;
  // For the character reset's dialog: scripts left behind by a cast reset
  // name speakers that no longer exist.
  state.scriptUnitsOnDisk = phase4.filter(u => u.status === "done" || u.line_count).length;
  resetBtn.disabled = doneUnits.length === 0;
  // Cached because two panels below this one -- cast tiering and the identity
  // list -- read scripts that only exist once chunking has produced them, and
  // both previously presented themselves as usable before that was true.
  state.chunkProgress = { done: doneUnits.length, total };
  applyChunkDependencyGates();

  if (total === 0) {
    el.textContent = "";
    listToggle.style.display = "none";
    listEl.innerHTML = "";
    return;
  }

  const totalLines = doneUnits.reduce((sum, u) => sum + (u.line_count || 0), 0);
  el.textContent = doneUnits.length === total
    ? `✓ Scene chunking complete -- ${doneUnits.length}/${total} unit(s), ${totalLines.toLocaleString()} line(s) total.`
    : `Scene chunking: ${doneUnits.length}/${total} unit(s) done so far, ${totalLines.toLocaleString()} line(s) so far.`;

  // Per-chapter breakdown -- what's actually on disk, not just an
  // aggregate count, so a reload/restart still shows real visual
  // feedback of the work already done, not just a blank "Run" button.
  document.getElementById("chunk-list-count").textContent = total;
  listToggle.style.display = "flex";
  listEl.innerHTML = "";
  for (const u of phase4) {
    const row = document.createElement("div");
    row.style.cssText = "display:flex;justify-content:space-between;align-items:center;padding:6px 10px;background:var(--color-neutral-100);border-radius:8px;font-size:13px";
    const label = document.createElement("span");
    label.textContent = `Chapter ${u.unit}`;
    row.appendChild(label);
    if (u.status === "done") {
      // Spot-checking a chunked chapter shouldn't mean hunting for the JSON
      // on disk -- the whole point of the on-disk list is seeing what's
      // really there.
      row.style.cursor = "pointer";
      row.title = "Click to read this chapter's chunked script";
      row.addEventListener("click", () => showScriptModal(u.unit));
    }
    const badge = document.createElement("span");
    if (u.status === "done") {
      badge.className = "tag tag-accent-2";
      badge.textContent = `${u.line_count ?? "?"} line(s)`;
    } else {
      badge.className = "tag tag-warn";
      badge.textContent = "pending";
    }
    row.appendChild(badge);

    // Per-unit reset: one bad chapter shouldn't need a whole-book re-chunk.
    // Deleting its script + hash marker is what makes run_phase_4 treat it
    // as pending again, so the next run redoes just this one (optionally
    // with thinking on).
    if (u.status === "done") {
      const reset = document.createElement("button");
      reset.className = "btn btn-secondary";
      reset.style.cssText = "padding:2px 10px;font-size:12px;margin-left:8px";
      reset.textContent = "Reset";
      reset.title = "Delete this chapter's chunking so it re-runs on the next scene-chunking pass";
      reset.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        if (!confirmRechunk(u.unit, `Its current script (${u.line_count ?? "?"} lines) is deleted and regenerated on the next scene-chunking run.`)) return;
        reset.disabled = true;
        try {
          const res = await fetch("/api/chunking/reset-chapter", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ label: u.unit }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || "reset failed");
          consoleLog(`Chapter ${u.unit}: chunking reset (${data.removed.join(", ")})`);
          await checkResumable((await refreshConfig()).book_name);
        } catch (e) {
          alert(`Reset failed: ${e.message}`);
          reset.disabled = false;
        }
      });
      row.appendChild(reset);
    }
    listEl.appendChild(row);
  }
}

// -- Rewrite passes (user-authored edits over the chunked script) ------------

// Which rewrite layer the panel shows and acts on. Only Breeze mode offers the
// choice; in Qwen mode the Breeze-only layer is never rendered, so the panel
// always works on the shared one.
function rewriteScope() {
  return state.audioBackend === "breeze" ? (state.rewriteScope || "both") : "both";
}

document.querySelectorAll("[data-rewrite-scope]").forEach(btn => {
  btn.addEventListener("click", () => {
    state.rewriteScope = btn.dataset.rewriteScope;
    loadEnhancements();
  });
});

document.getElementById("enhance-vocal-events-btn").addEventListener("click", async () => {
  try {
    await api("/api/enhancements", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: state.vocalEventsPrompt, scope: "breeze" }),
    });
    await loadEnhancements();
  } catch (e) {
    alert(`Could not add it: ${e.message}`);
  }
});

async function loadEnhancements() {
  const listEl = document.getElementById("enhance-list");
  const runBtn = document.getElementById("enhance-run-btn");
  const discardBtn = document.getElementById("enhance-discard-btn");
  const statusEl = document.getElementById("enhance-status");
  let data;
  try {
    data = await api("/api/enhancements");
  } catch {
    return;  // no book selected yet -- leave the panel empty rather than erroring
  }
  const scope = rewriteScope();
  const layer = scope === "breeze" ? (data.breeze || {}) : data;
  const prompts = (data.prompts || []).filter(p => (p.scope || "both") === scope);
  const pending = layer.pending || { chapters: [], lines: 0 };
  const accepted = layer.accepted || { chapters: [], lines: 0 };
  const chapters = data.chapters || [];
  state.vocalEventsPrompt = data.vocal_events_prompt;
  document.querySelectorAll("[data-rewrite-scope]").forEach(btn => {
    const on = btn.dataset.rewriteScope === scope;
    btn.classList.toggle("btn-primary", on);
    btn.classList.toggle("btn-secondary", !on);
  });
  document.getElementById("enhance-vocal-events-btn").style.display =
    scope === "breeze" && !prompts.some(p => p.text === data.vocal_events_prompt) ? "inline-flex" : "none";
  state.enhancementsLoaded = true;
  state.enhanceExpanded = state.enhanceExpanded || new Set();

  const esc = s => (s || "").replace(/[<>&]/g, c => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;" }[c]));
  listEl.innerHTML = prompts.length ? "" : (scope === "breeze"
    ? `<div class="ab-summary">No Breeze-only passes yet. Breeze narrates the same text as every other backend.</div>`
    : `<div class="ab-summary">No rewrite passes yet. Narration uses the chunked script as-is.</div>`);
  prompts.forEach((p, i) => {
    const on = p.enabled !== false;
    // A verdict is only about the text it was taken against -- editing the
    // prompt makes it meaningless, so it's shown as unchecked again.
    const chk = p.check && p.check.text_sha === undefined ? p.check
      : (p.check && p.check.ok !== undefined ? p.check : null);
    let badge = "";
    if (chk && chk.ok === true) badge = `<span class="tag tag-neutral" title="The model said it will apply this">pre-flight ok</span>`;
    else if (chk && chk.ok === false) badge = `<span class="tag" style="background:#d08770;color:#fff" title="${esc(chk.reason)}">refused</span>`;
    else if (chk) badge = `<span class="tag tag-neutral" title="${esc(chk.reason)}">unclear</span>`;

    const span = p.span || {};
    const scoped = span.from || span.to;
    let scopeBadge = "";
    if (p.stale_span) {
      scopeBadge = `<span class="tag" style="background:#d08770;color:#fff" title="This span names a chapter that no longer exists, so the prompt currently covers nothing. Re-pick the range.">span is stale &mdash; covers 0 chapters</span>`;
    } else if (scoped) {
      scopeBadge = `<span class="tag tag-neutral">${esc(span.from || "start")} &rarr; ${esc(span.to || "end")} &middot; ${p.covers_chapters} chapter(s)</span>`;
    }
    const expanded = state.enhanceExpanded.has(p.id);

    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = `cursor:default;align-items:flex-start;flex-direction:column;gap:var(--space-3)${on ? "" : ";opacity:.45"}`;

    const head = document.createElement("div");
    head.style.cssText = "display:flex;gap:var(--space-3);align-items:flex-start;width:100%";
    head.innerHTML =
      `<div style="flex:1;display:flex;gap:var(--space-3);align-items:flex-start;cursor:pointer">` +
      `<span class="tag tag-neutral" style="flex:none">${i + 1}</span>` +
      `<div><div style="white-space:pre-wrap">${esc(p.text)}</div>` +
      (badge || scopeBadge || !on
        ? `<div style="margin-top:6px;display:flex;gap:6px;align-items:center;flex-wrap:wrap">${badge}${scopeBadge}` +
          (on ? "" : `<span class="tag tag-neutral">disabled</span>`) + `</div>` : "") +
      `</div></div>`;
    head.querySelector("div").addEventListener("click", () => {
      state.enhanceExpanded.has(p.id) ? state.enhanceExpanded.delete(p.id) : state.enhanceExpanded.add(p.id);
      loadEnhancements();
    });

    const controls = document.createElement("div");
    controls.style.cssText = "display:flex;gap:var(--space-3);align-items:center;flex:none";
    const caret = document.createElement("button");
    caret.className = "btn btn-secondary";
    caret.textContent = expanded ? "▴" : "▾";
    caret.title = expanded ? "Collapse" : "Edit, reorder or limit to a chapter range";
    caret.onclick = () => {
      state.enhanceExpanded.has(p.id) ? state.enhanceExpanded.delete(p.id) : state.enhanceExpanded.add(p.id);
      loadEnhancements();
    };
    const toggle = document.createElement("button");
    toggle.className = `ab-toggle${on ? " on" : ""}`;
    toggle.title = on ? "Disable this pass without deleting it" : "Enable this pass";
    toggle.innerHTML = `<span class="ab-toggle-knob"></span>`;
    toggle.onclick = async () => {
      toggle.disabled = true;
      try {
        await api(`/api/enhancements/${p.id}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !on }),
        });
        await loadEnhancements();
      } catch (e) { alert(`Could not toggle: ${e.message}`); toggle.disabled = false; }
    };
    const del = document.createElement("button");
    del.className = "btn btn-secondary";
    del.textContent = "Remove";
    del.onclick = async () => {
      if (!confirm("Remove this rewrite pass?")) return;
      await api(`/api/enhancements/${p.id}`, { method: "DELETE" });
      await loadEnhancements();
    };
    controls.appendChild(caret);
    controls.appendChild(toggle);
    controls.appendChild(del);
    head.appendChild(controls);
    card.appendChild(head);

    if (expanded) {
      const body = document.createElement("div");
      body.style.cssText = "width:100%;display:flex;flex-direction:column;gap:var(--space-3);border-top:1px solid var(--color-divider);padding-top:var(--space-3)";
      const opts = ["<option value=''>(book start)</option>"]
        .concat(chapters.map(c => `<option value="${esc(c)}">${esc(c)}</option>`)).join("");
      const optsEnd = ["<option value=''>(book end)</option>"]
        .concat(chapters.map(c => `<option value="${esc(c)}">${esc(c)}</option>`)).join("");
      body.innerHTML =
        `<textarea class="input" rows="3" style="width:100%;resize:vertical">${esc(p.text)}</textarea>` +
        `<div style="display:flex;gap:var(--space-3);align-items:center;flex-wrap:wrap;font-size:13px;color:var(--color-neutral-700)">` +
        `<span>apply from</span><select class="input" style="max-width:220px">${opts}</select>` +
        `<span>to</span><select class="input" style="max-width:220px">${optsEnd}</select>` +
        `<span style="font-size:12px;color:var(--color-neutral-600)">leave both at the defaults for the whole book &mdash; a range means the pass only reads those chapters, so a spot fix costs a handful of calls instead of hundreds</span>` +
        `</div>`;
      const [textEl] = body.getElementsByTagName("textarea");
      const [fromEl, toEl] = body.getElementsByTagName("select");
      fromEl.value = span.from || "";
      toEl.value = span.to || "";

      const row = document.createElement("div");
      row.style.cssText = "display:flex;gap:var(--space-3);align-items:center;flex-wrap:wrap";
      const mk = (label, title, fn) => {
        const b = document.createElement("button");
        b.className = "btn btn-secondary";
        b.textContent = label; b.title = title; b.onclick = fn;
        return b;
      };
      const patch = async (payload, btn) => {
        if (btn) btn.disabled = true;
        try {
          await api(`/api/enhancements/${p.id}`, {
            method: "PATCH", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          await loadEnhancements();
        } catch (e) { alert(`Could not save: ${e.message}`); if (btn) btn.disabled = false; }
      };
      const save = document.createElement("button");
      save.className = "btn btn-primary";
      save.textContent = "Save";
      save.title = "Editing the text clears its pre-flight verdict, since that was taken against the old wording";
      save.onclick = () => patch({ text: textEl.value.trim(), span: { from: fromEl.value || null, to: toEl.value || null } }, save);
      row.appendChild(save);
      // Reordering is free here: order is only rule priority inside one
      // combined instruction, so moving a card invalidates nothing.
      row.appendChild(mk("↑ Promote", "Apply earlier in the combined instruction", ev => patch({ move: -1 }, ev.target)));
      row.appendChild(mk("↓ Demote", "Apply later in the combined instruction", ev => patch({ move: 1 }, ev.target)));
      body.appendChild(row);
      card.appendChild(body);
    }
    listEl.appendChild(card);
  });

  const complete = (data.chunking || {}).complete !== false;
  const active = prompts.filter(p => p.enabled !== false);
  // Blocked while a pending result is unreviewed: run_all wipes patches/pending
  // on entry, so a second Apply would silently destroy a set you had just read
  // through -- the review gate defeated by the button next to it.
  runBtn.disabled = !active.length || !complete || !!pending.lines;
  runBtn.textContent = pending.lines ? "Apply prompts (review pending first)" : "Apply prompts";
  runBtn.title = !active.length ? "Enable at least one prompt first"
    : (!complete ? "Finish scene chunking first -- unchunked chapters would silently be skipped"
    : (pending.lines ? `${pending.lines} rewritten line(s) are waiting for review. Accept or Reject them first -- running again would discard them.` : ""));
  const checkBtn = document.getElementById("enhance-check-btn");
  checkBtn.disabled = !prompts.length;
  checkBtn.title = prompts.length ? "Ask the model up front whether it will apply each prompt" : "Add a prompt first";
  state.enhanceRefused = prompts.filter(p => p.check && p.check.ok === false).map((p, i) => prompts.indexOf(p) + 1);
  state.enhanceIncremental = data.incremental || null;
  discardBtn.disabled = !prompts.length && !pending.lines && !accepted.lines;
  discardBtn.title = discardBtn.disabled ? "Nothing to discard" : "";

  // Pending exists -> review gate. Accepted -> what narration actually reads.
  // A finished pass that changed nothing is reviewable too: its chapters count
  // as applied only once accepted, and accepting can retract earlier edits
  // (same rule as v2's rewrite_review.js; PR #82 review).
  const completed = (pending.completed || []).length, retracts = (pending.retracts || []).length;
  const reviewable = pending.lines || completed;
  for (const [id, shown] of [["enhance-diff-btn", pending.lines || accepted.lines],
                             ["enhance-accept-btn", reviewable],
                             ["enhance-reject-btn", reviewable]]) {
    document.getElementById(id).style.display = shown ? "inline-flex" : "none";
  }
  state.enhancePendingLines = pending.lines;
  state.enhanceEmptyPass = !pending.lines && completed ? { completed, retracts } : null;

  const parts = [];
  if (pending.lines) parts.push(`<b>${pending.lines}</b> line(s) rewritten across ${pending.chapters.length} chapter(s), awaiting review &mdash; narration is unaffected until you Accept.`);
  if (!pending.lines && completed) parts.push(`The pass finished ${completed} chapter(s) with nothing to change. Accept records them as done, so the next run skips them${retracts ? ` &mdash; and removes the earlier accepted edits of ${retracts} of them` : ""}.`);
  if (accepted.lines) parts.push(`Live: ${accepted.lines} line(s) across ${accepted.chapters.length} chapter(s) currently narrate from rewritten text.`);
  if (!parts.length && prompts.length) parts.push("Saved, but not applied yet &mdash; narration uses the original script.");
  statusEl.innerHTML = parts.join("<br>");
}

// Word-level diff so a one-word edit buried in a 300-char paragraph is
// visible. Without it the two columns read as identical and the review gate
// stops working -- you cannot approve what you cannot see changed.
function highlightWordDiff(before, after) {
  const esc = s => (s || "").replace(/[<>&]/g, c => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;" }[c]));
  const A = before.split(/(\s+)/), B = after.split(/(\s+)/);
  // Longest common subsequence over tokens; scripts lines are short enough
  // that the O(n*m) table is irrelevant next to the network round trip.
  const n = A.length, m = B.length;
  const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--)
    for (let j = m - 1; j >= 0; j--)
      dp[i][j] = A[i] === B[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  const mark = (t, cls) => `<mark style="background:${cls};color:inherit;border-radius:3px;padding:0 2px">${esc(t)}</mark>`;
  let i = 0, j = 0, outA = "", outB = "";
  while (i < n && j < m) {
    if (A[i] === B[j]) { outA += esc(A[i]); outB += esc(B[j]); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { outA += mark(A[i], "#8b4a3b"); i++; }
    else { outB += mark(B[j], "#3d6b4a"); j++; }
  }
  while (i < n) outA += mark(A[i++], "#8b4a3b");
  while (j < m) outB += mark(B[j++], "#3d6b4a");
  return [outA, outB];
}

function openEnhanceDiff(stateName) {
  api(`/api/enhancements/diff?state=${stateName}&scope=${rewriteScope()}`).then(result => {
    const backdrop = document.createElement("div");
    backdrop.className = "ab-modal-backdrop";
    const modal = document.createElement("div");
    modal.className = "ab-modal";
    backdrop.appendChild(modal);
    const close = () => { backdrop.remove(); document.removeEventListener("keydown", onKey); };
    const onKey = ev => { if (ev.key === "Escape") close(); };
    document.addEventListener("keydown", onKey);
    backdrop.addEventListener("click", ev => { if (ev.target === backdrop) close(); });
    const esc = s => (s || "").replace(/[<>&]/g, c => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;" }[c]));
    modal.innerHTML =
      `<div class="ab-modal-title">${result.total} rewritten line(s) &mdash; ${stateName}</div>` +
      `<div class="ab-modal-sub">Original on the left, rewritten on the right. Only the text field changes; speaker, emotion and line order are never touched.` +
      (result.total > result.rows.length ? ` Showing the first ${result.rows.length}.` : "") + `</div>` +
      result.rows.map(r => {
        const [b, a] = highlightWordDiff(r.before || "", r.after || "");
        return `<div class="ab-diff-row"><div class="ab-diff-label">${esc(r.label)} #${r.index}<br><span style="opacity:.7">${esc(r.speaker)}</span></div>` +
          `<div style="display:grid;grid-template-columns:1fr 1fr;gap:var(--space-3);flex:1">` +
          `<div class="ab-diff-auto">${b}</div>` +
          `<div class="ab-diff-auto" style="border-color:var(--color-accent-700)">${a}</div></div></div>`;
      }).join("");
    const actions = document.createElement("div");
    actions.className = "ab-modal-actions";
    const closeBtn = document.createElement("button");
    closeBtn.className = "btn btn-secondary";
    closeBtn.textContent = "Close";
    closeBtn.onclick = close;
    actions.appendChild(closeBtn);
    modal.appendChild(actions);
    document.body.appendChild(backdrop);
  }).catch(e => alert(`Could not load the diff: ${e.message}`));
}

document.getElementById("enhance-diff-btn").addEventListener("click", () => {
  openEnhanceDiff(state.enhancePendingLines ? "pending" : "accepted");
});

document.getElementById("enhance-accept-btn").addEventListener("click", async () => {
  const empty = state.enhanceEmptyPass;
  if (!confirm(empty
      ? `Accept the rewrite?\n\nThe pass changed no line. Accepting records its ${empty.completed} chapter(s) as done, so the next run skips them.`
        + (empty.retracts ? `\n\n${empty.retracts} chapter(s) lose their earlier accepted edits.` : "")
      : "Accept the rewrite?\n\nNarration will read the rewritten text from now on. Any chapter already rendered will need re-rendering, because its text has changed.")) return;
  try {
    const r = await api(`/api/enhancements/accept?scope=${rewriteScope()}`, { method: "POST" });
    document.getElementById("enhance-summary").innerHTML = `<div class="ab-summary">Accepted ${r.accepted} chapter patch(es).</div>`;
    await loadEnhancements();
  } catch (e) {
    alert(`Could not accept: ${e.message}`);
  }
});

document.getElementById("enhance-reject-btn").addEventListener("click", async () => {
  if (!confirm("Throw away this rewrite? The prompts stay so you can edit and re-run.")) return;
  try {
    await api(`/api/enhancements/reject?scope=${rewriteScope()}`, { method: "POST" });
    await loadEnhancements();
  } catch (e) {
    alert(`Could not reject: ${e.message}`);
  }
});

function openEnhancementModal() {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  backdrop.appendChild(modal);
  const close = () => { backdrop.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = ev => { if (ev.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);
  backdrop.addEventListener("click", ev => { if (ev.target === backdrop) close(); });

  modal.innerHTML = `
    <div class="ab-modal-title">Add a rewrite pass</div>
    <div class="ab-modal-sub">Describe the edit in plain English, as you would to a copy editor. Every prompt in the list is applied together in one pass,
      so scope it in the sentence itself &mdash; "for Orin's lines, ..." &mdash; and the model works it out.</div>
    <textarea class="input" id="enhance-text" rows="5" style="width:100%;resize:vertical"
      placeholder="e.g. Replace abbreviations with spoken forms: m'lord becomes My lord, STR. becomes Strength, 1/10 becomes one out of ten."></textarea>`;

  const actions = document.createElement("div");
  actions.className = "ab-modal-actions";
  const cancel = document.createElement("button");
  cancel.className = "btn btn-secondary";
  cancel.textContent = "Cancel";
  cancel.onclick = close;
  const save = document.createElement("button");
  save.className = "btn btn-primary";
  save.textContent = "Save prompt";
  save.disabled = true;
  const textEl = modal.querySelector("#enhance-text");
  textEl.addEventListener("input", () => { save.disabled = !textEl.value.trim(); });
  save.onclick = async () => {
    save.disabled = true;
    try {
      await api("/api/enhancements", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: textEl.value.trim(), scope: rewriteScope() }),
      });
      close();
      await loadEnhancements();
    } catch (e) {
      alert(`Could not save: ${e.message}`);
      save.disabled = false;
    }
  };
  actions.appendChild(cancel);
  actions.appendChild(save);
  modal.appendChild(actions);
  document.body.appendChild(backdrop);
  textEl.focus();
}

document.getElementById("enhance-add-btn").addEventListener("click", openEnhancementModal);

document.getElementById("enhance-thinking").addEventListener("click", () => {
  state.thinkingEnhance = !state.thinkingEnhance;
  document.getElementById("enhance-thinking").classList.toggle("on", state.thinkingEnhance);
});

function enhanceRunSettings() {
  return {
    reasoning_effort: state.thinkingEnhance ? "low" : "none",
    scope: rewriteScope(),
  };
}

document.getElementById("enhance-check-btn").addEventListener("click", async () => {
  const btn = document.getElementById("enhance-check-btn");
  btn.disabled = true;
  const statusEl = document.getElementById("enhance-status");
  statusEl.textContent = "Asking the model whether it will apply each prompt...";
  try {
    await api("/api/enhancements/check", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(enhanceRunSettings()),
    });
    await loadEnhancements();
  } catch (e) {
    alert(`Check failed: ${e.message}`);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("enhance-run-btn").addEventListener("click", async () => {
  // The pre-flight is advisory -- it names the problem prompt but never blocks,
  // because a model refusing the DESCRIPTION of a task it would perform is the
  // likelier error here than the reverse.
  const refused = state.enhanceRefused || [];
  const warn = refused.length
    ? `Pre-flight: prompt ${refused.join(", ")} was refused by the model.\nRunning anyway may leave that edit unapplied.\n\n`
    : "";
  // Only chapters whose script, prompt or range changed since the pass was
  // accepted run again (script_enhancement.plan); the v2 UI can force all.
  const inc = state.enhanceIncremental;
  const count = inc ? `\n\n${inc.to_run} of ${inc.covered} chapter(s) need this pass${inc.applied ? ` (${inc.applied} already applied)` : ""}.` : "";
  if (!confirm(`${warn}Apply every enabled prompt as one combined pass?${count}\n\nThis uses the LLM, which shares the GPU with the TTS stack -- do it before narrating, not alongside.\n\nNothing changes until you review the diff and Accept.`)) return;
  try {
    const { job_id } = await api("/api/enhancements/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(enhanceRunSettings()),
    });
    attachJob("enhance", job_id);
  } catch (e) {
    alert(`Could not start: ${e.message}`);
  }
});

document.getElementById("enhance-discard-btn").addEventListener("click", async () => {
  if (!confirm("Delete every rewrite pass and every rewritten script?\n\nNarration goes back to the original chunked text. The original scripts are untouched either way.")) return;
  try {
    const r = await api("/api/enhancements/discard-all", { method: "POST" });
    document.getElementById("enhance-summary").innerHTML =
      `<div class="ab-summary">Discarded all prompts and removed ${r.enhanced_files_removed} rewritten script(s).</div>`;
    await loadEnhancements();
  } catch (e) {
    alert(`Could not discard: ${e.message}`);
  }
});

document.getElementById("chunk-list-toggle").addEventListener("click", () => {
  document.getElementById("chunk-list").classList.toggle("collapsed");
});

document.getElementById("chunk-reset-btn").addEventListener("click", async () => {
  if (!confirm(
    "Reset scene chunking? This permanently deletes all generated scripts on disk " +
    "for this book. Characters and chapters are kept."
  )) return;
  const btn = document.getElementById("chunk-reset-btn");
  btn.disabled = true;
  try {
    await api("/api/chunking/reset", { method: "POST" });
    document.getElementById("chunk-summary").innerHTML = "";
    consoleLog("Reset complete -- all scene-chunking output deleted for this book.");
    const cfg = await refreshConfig();
    if (cfg.book_name) await checkResumable(cfg.book_name);
  } catch (e) {
    alert(`Reset failed: ${e.message}`);
    btn.disabled = false;
  }
});

document.getElementById("resume-btn").addEventListener("click", () => {
  state.forceFresh = false;
  document.getElementById("resume-banner").style.display = "none";
  consoleLog("Resuming -- already-completed work will be skipped automatically.");
});
document.getElementById("start-fresh-btn").addEventListener("click", () => {
  if (!confirm("Start fresh? This discards all Phase A/B progress for this book on the next run.")) return;
  state.forceFresh = true;
  document.getElementById("resume-banner").style.display = "none";
  consoleLog("Start Fresh armed -- the next 'Cook the book' run will clear prior progress first.");
});

const fileInput = document.getElementById("file-input");
document.getElementById("browse-btn").addEventListener("click", () => fileInput.click());

const appendInput = document.getElementById("append-book-input");
document.getElementById("append-book-btn").addEventListener("click", () => appendInput.click());
appendInput.addEventListener("change", () => {
  if (appendInput.files.length) appendBook(appendInput.files[0]);
  appendInput.value = "";
});
fileInput.addEventListener("change", async () => {
  const file = fileInput.files[0];
  if (!file) return;
  const statusEl = document.getElementById("ingest-status");
  statusEl.textContent = `Uploading ${file.name}...`;
  const form = new FormData();
  form.append("file", file);
  try {
    const result = await api("/api/ingest", { method: "POST", body: form });
    setDropLoaded(result.book_name, result.word_count);
    statusEl.textContent = "";
    await refreshConfig();
    document.getElementById("detect-chapters-btn").disabled = false;
    document.getElementById("reset-btn").disabled = false;
    if (result.chapters) {
      renderChapters(result.chapters);
      document.getElementById("chunk-btn").disabled = false;
    }
    await checkResumable(result.book_name);
    await loadHygiene();
  } catch (e) {
    statusEl.textContent = `Failed: ${e.message}`;
  }
});

// --- Importing and updating a book from a link ---------------------------
//
// A crawled book arrives with its chapter boundaries already known, so this
// path never runs chapter detection: the result carries the chapters the way
// the native-epub branch of the file ingest does.

async function runCrawlImport() {
  const statusEl = document.getElementById("ingest-status");
  const url = (document.getElementById("crawl-url").value || "").trim();
  if (!url) {
    statusEl.textContent = "Paste the novel's page address first.";
    return;
  }
  statusEl.textContent = "";
  document.getElementById("crawl-summary").textContent = "";
  const { job_id } = await api("/api/ingest/url", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });
  attachJob("crawl", job_id);
}

async function onCrawlImported(payload) {
  const statusEl = document.getElementById("ingest-status");
  if (payload.status === "failed") { statusEl.textContent = `Failed: ${payload.error}`; return; }
  if (payload.status === "cancelled") { statusEl.textContent = "Cancelled."; return; }
  const r = payload.result || {};
  if (!r.book_name) return;
  setDropLoaded(r.book_name, r.word_count);
  await refreshConfig();
  document.getElementById("detect-chapters-btn").disabled = false;
  document.getElementById("reset-btn").disabled = false;
  if (r.chapters) {
    renderChapters(r.chapters);
    document.getElementById("chunk-btn").disabled = false;
  }
  // The crawler exits 0 even when part of the book did not arrive, so
  // anything left out is said here rather than left in the console.
  const notes = [];
  // The crawler's own log says "N image(s) failed to download" when it cannot
  // re-fetch a cover it already has, which reads like the book arrived
  // without one. This is the answer that is actually true.
  notes.push(r.cover ? "cover art imported" : "no cover art (you can upload one at the export step)");
  if ((r.skipped || []).length) {
    notes.push(`${r.skipped.length} chapter(s) had no text at all and were left out`);
  }
  if ((r.flagged || []).length) {
    notes.push(`${r.flagged.length} chapter(s) the crawler flagged as incomplete (their text was used)`);
  }
  document.getElementById("crawl-summary").textContent = notes.join(" · ");
  await checkResumable(r.book_name);
  await loadHygiene();
  await refreshCrawlSource();
}

// One button, two states. A separate "Check for updates" sitting up in the
// project row made people connect two controls that act on the same address,
// in two different parts of the page; this keeps the address and the action
// that uses it together.
function updateCrawlButtonMode() {
  const btn = document.getElementById("crawl-btn");
  const input = document.getElementById("crawl-url");
  if (!btn || !input) return;
  const typed = (input.value || "").trim();
  const source = state.crawlSource || "";
  // Checking only makes sense against the address this book came from. A
  // different one in the box means "import that instead", so the button has
  // to say so rather than quietly checking the old source.
  const checking = !!source && (typed === "" || typed === source);
  btn.dataset.mode = checking ? "check" : "import";
  btn.textContent = checking ? "Check for updates" : "Import from link";
}

async function refreshCrawlSource() {
  const input = document.getElementById("crawl-url");
  if (!input) return;
  let info;
  try {
    info = await api("/api/crawl/source");
  } catch (e) {
    state.crawlSource = "";
    updateCrawlButtonMode();
    return;
  }
  state.crawlSource = info.configured ? info.url : "";
  // The address lives in the project manifest, so it survives a reload -- show
  // it rather than making someone find the link again to check for a chapter.
  if (info.configured && !input.value.trim()) input.value = info.url;
  input.title = info.configured ? `Last checked: ${info.last_checked || "never"}` : "";
  const row = document.getElementById("crawl-row");
  if (row) {
    row.title = info.installed ? "" : "lightnovel-crawler is not installed on this machine.";
  }
  updateCrawlButtonMode();
}

async function checkForUpdates() {
  document.getElementById("update-banner").style.display = "none";
  document.getElementById("update-summary").textContent = "Checking...";
  const { job_id } = await api("/api/crawl/check", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  attachJob("crawl_check", job_id);
}

function renderUpdateBanner(payload) {
  const banner = document.getElementById("update-banner");
  const detail = document.getElementById("update-detail");
  const summary = document.getElementById("update-summary");
  if (payload.status !== "done") {
    summary.textContent = payload.status === "failed" ? `Check failed: ${payload.error}` : "Cancelled.";
    banner.style.display = "none";
    return;
  }
  const r = payload.result || {};
  state.pendingUpdate = r;
  // Drives the per-chapter "Get latest" buttons in the chapter table.
  state.editedChapters = new Set((r.edited || []).map(c => c.index));
  const lines = [];
  if (r.reordered) {
    lines.push("The chapters upstream are no longer in the order this book was built from.");
    if ((r.removed || []).length) {
      lines.push(`No longer there: ${r.removed.map(c => c.heading).join(", ")}`);
    }
    lines.push("Appending takes only chapters this book has never seen and leaves the rest untouched. " +
               "To rebuild the parts that moved, reset those chapters and import again.");
  } else if ((r.new || []).length) {
    lines.push(`${r.new.length} new chapter(s): ${r.new.map(c => c.heading).join(", ")}`);
  }
  if ((r.edited || []).length) {
    // Flagged, never applied: re-writing a chapter in place would shift every
    // offset after it and invalidate the rest of the book's finished work.
    lines.push(`Edited upstream since import: ${r.edited.map(c => c.heading).join(", ")}. ` +
               "These are left as they are.");
  }
  const relabel = Object.entries(r.relabel || {});
  if (relabel.length) {
    lines.push(`One finished unit grows to take the new chapters in, so it is re-labelled and its ` +
               `notes, script and narration are renamed with it: ${relabel.map(([a, b]) => `${a} → ${b}`).join(", ")}`);
  }
  detail.replaceChildren();
  for (const line of lines) {
    const div = document.createElement("div");
    div.textContent = line;          // remote text: never innerHTML
    detail.appendChild(div);
  }
  const actionable = r.reordered || (r.new || []).length;
  banner.style.display = actionable ? "flex" : "none";
  document.getElementById("apply-update-btn").textContent =
    r.reordered ? "Append only what is new" : "Add them to the book";
  summary.textContent = actionable
    ? ""
    : ((r.edited || []).length ? "No new chapters." : "Up to date.");
  if ((r.edited || []).length) {
    reportFailure((async () => {
      const { chapters } = await api("/api/chapters");
      if (chapters && chapters.length) renderChapters(chapters);
    })());
  }
}

async function applyUpdate() {
  const pending = state.pendingUpdate || {};
  document.getElementById("update-banner").style.display = "none";
  document.getElementById("update-summary").textContent = "";
  const { job_id } = await api("/api/crawl/apply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    // Only ever sent after the banner has said what a reordering means.
    body: JSON.stringify({ ignore_reordering: !!pending.reordered }),
  });
  attachJob("crawl_apply", job_id);
}

async function onUpdateApplied(payload) {
  const summary = document.getElementById("update-summary");
  if (payload.status !== "done") {
    summary.textContent = payload.status === "failed" ? `Failed: ${payload.error}` : "Cancelled.";
    return;
  }
  const r = payload.result || {};
  state.pendingUpdate = null;
  summary.textContent = r.applied
    ? `Added ${r.applied} chapter(s) — the book now has ${r.chapters}.` +
      (r.renamed ? ` ${r.renamed} file(s) followed the re-labelled unit.` : "")
    : (r.message || "Nothing to add.");
  await refreshConfig();
  await refreshCrawlSource();
  try {
    const { chapters } = await api("/api/chapters");
    if (chapters && chapters.length) renderChapters(chapters);
  } catch (e) {
    consoleLog(`Could not refresh the chapter list: ${e.message}`);
  }
}

async function refreshOneChapter(index, btn) {
  const summary = document.getElementById("update-summary");
  summary.textContent = `Fetching chapter ${index}...`;
  const { job_id } = await api(`/api/crawl/chapter/${index}/refresh`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  // No progress bar: one chapter is a single short fetch. It still goes
  // through runJob so a failure surfaces instead of vanishing.
  runJob(job_id, {
    summaryEl: summary,
    actionBtn: btn,
    onDone: async (payload) => {
      if (payload.status !== "done") {
        summary.textContent = payload.status === "failed" ? `Failed: ${payload.error}` : "Cancelled.";
        return;
      }
      const r = payload.result || {};
      summary.textContent = r.changed
        ? `Updated ${r.heading}.` + (r.renamed ? ` ${r.renamed} file(s) followed the re-labelled unit.` : "")
        : (r.message || "Already current.");
      if (r.changed && state.editedChapters) state.editedChapters.delete(index);
      try {
        const { chapters } = await api("/api/chapters");
        if (chapters && chapters.length) renderChapters(chapters);
      } catch (e) {
        consoleLog(`Could not refresh the chapter list: ${e.message}`);
      }
    },
  });
}

function runCrawlButton() {
  const mode = document.getElementById("crawl-btn").dataset.mode;
  return reportFailure(mode === "check" ? checkForUpdates() : runCrawlImport());
}

document.getElementById("crawl-btn").addEventListener("click", () => runCrawlButton());
document.getElementById("crawl-url").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") runCrawlButton();
});
document.getElementById("crawl-url").addEventListener("input", updateCrawlButtonMode);
document.getElementById("apply-update-btn").addEventListener("click", () => reportFailure(applyUpdate()));
document.getElementById("dismiss-update-btn").addEventListener("click", () => {
  document.getElementById("update-banner").style.display = "none";
});

function renderChapters(chapterList) {
  const el = document.getElementById("chapters-list");
  el.innerHTML = "";
  state.chapterRows = chapterList;
  const tags = document.createElement("div");
  tags.style.cssText = "display:flex;gap:8px;flex-wrap:wrap;align-items:center";
  const countTag = document.createElement("span");
  countTag.className = "tag tag-accent-2";
  const skipped = chapterList.filter(c => c.skip).length;
  countTag.textContent = skipped ? `${chapterList.length} chapter(s) · ${skipped} skipped` : `${chapterList.length} chapter(s)`;
  tags.appendChild(countTag);
  const hint = document.createElement("span");
  hint.style.cssText = "font-size:13px;color:var(--color-neutral-700)";
  hint.textContent = "Untick chapters you have already read or heard -- they are left out of every later step.";
  tags.appendChild(hint);
  tags.insertAdjacentHTML("beforeend", '<button type="button" class="ab-help-btn" data-help="chapters" '
    + 'data-read-only-ok aria-label="What is this?">?</button>');
  el.appendChild(tags);

  const table = document.createElement("table");
  table.className = "table";
  table.style.marginTop = "12px";
  // The Book column only appears once there's more than one book -- a normal
  // single-book project renders exactly as it always did.
  const multiVolume = chapterList.some(c => (c.volume || 1) !== 1);
  // Only present after a "Check for updates" found chapters the author has
  // rewritten since import. An edit inside one chapter costs one unit to
  // redo, so it is offered per chapter rather than as a whole-book action.
  const edited = state.editedChapters || new Set();
  const editCol = edited.size ? "<th></th>" : "";
  table.innerHTML = multiVolume
    ? `<tr><th>Include</th><th>Book</th><th>#</th><th>Heading</th><th>Words</th>${editCol}</tr>`
    : `<tr><th>Include</th><th>#</th><th>Heading</th><th>Words</th>${editCol}</tr>`;

  let lastVolume = null;
  chapterList.forEach((c, pos) => {
    const vol = c.volume || 1;
    // A separator row at each book boundary: chapter numbers restart per
    // book, so without it "27, 1, 2" reads like a numbering bug.
    if (multiVolume && vol !== lastVolume) {
      const meta = (state.volumes || []).find(v => v.volume === vol);
      const sep = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = edited.size ? 6 : 5;
      td.style.cssText = "background:var(--color-neutral-100);font-weight:700;padding-top:10px";
      td.textContent = `Book ${vol}${meta && meta.title ? " — " + meta.title : ""}`;
      sep.appendChild(td);
      table.appendChild(sep);
      lastVolume = vol;
    }
    const row = document.createElement("tr");
    // Escaped: a heading crawled off a website is remote text.
    const cells = `<td>${c.index}</td><td>${escapeHtml((c.heading || "").slice(0, 70))}</td>` +
      `<td>${c.word_count}</td>`;
    row.innerHTML = multiVolume ? `<td style="color:var(--color-neutral-700)">B${vol}</td>${cells}` : cells;
    const include = document.createElement("td");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = !c.skip;
    box.title = c.skip ? "Skipped -- tick to process this chapter" : "Untick to skip a chapter you have already read";
    box.addEventListener("click", ev => toggleChapterSkip(pos, box.checked, ev.shiftKey));
    include.appendChild(box);
    row.prepend(include);
    if (c.skip) row.style.opacity = "0.45";
    if (edited.size) {
      const cell = document.createElement("td");
      if (edited.has(c.index)) {
        row.style.background = "var(--color-neutral-100)";
        const btn = document.createElement("button");
        btn.className = "btn btn-secondary";
        btn.style.cssText = "padding:2px 8px;font-size:12px";
        btn.textContent = "Get latest";
        btn.title = "Edited upstream since import. Pulls just this chapter; "
          + "later chapters move but are not rewritten.";
        btn.onclick = () => reportFailure(refreshOneChapter(c.index, btn));
        cell.appendChild(btn);
      }
      row.appendChild(cell);
    }
    table.appendChild(row);
  });
  el.appendChild(table);
}

// Skipped chapters are saved as a whole set (POST /api/chapters/skip), a
// moment after the last click so a run of clicks is one write.
function toggleChapterSkip(pos, include, shift) {
  const rows = state.chapterRows || [];
  const anchor = shift && state.lastSkipPos != null ? state.lastSkipPos : pos;
  for (let i = Math.min(anchor, pos); i <= Math.max(anchor, pos); i++) rows[i].skip = !include;
  state.lastSkipPos = pos;
  renderChapters(rows);
  clearTimeout(state.skipSaveTimer);
  state.skipSaveTimer = setTimeout(() => reportFailure(saveChapterSkips()), 400);
}

async function saveChapterSkips() {
  const status = document.getElementById("chapters-status");
  const skipped = (state.chapterRows || []).filter(c => c.skip).map(c => [c.volume || 1, c.index]);
  let r;
  try {
    r = await api("/api/chapters/skip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skipped }),
    });
  } catch (e) {
    // Back to what is actually saved, so the ticks never lie.
    const { chapters } = await api("/api/chapters");
    if (chapters) renderChapters(chapters);
    throw e;
  }
  renderChapters(r.chapters);
  status.textContent = (r.skipped ? `${r.skipped} chapter(s) skipped, ${r.units} unit(s) to process.`
    : `All chapters included, ${r.units} unit(s) to process.`)
    + (r.new_units.length ? ` New unit(s): ${r.new_units.join(", ")} -- run the later steps for them.` : "");
}

function renderVolumes(volumes, hasChapters) {
  const section = document.getElementById("volumes-section");
  const list = document.getElementById("volumes-list");
  const dropZone = document.getElementById("drop-zone");
  const appendRow = document.getElementById("append-row");
  const warning = document.getElementById("append-warning");
  if (!section) return;

  state.volumes = volumes || [];
  const multi = state.volumes.length > 1;

  // One book: the drop zone still makes sense (it doubles as "choose a
  // different file"). Two or more: a new file is an addition, not a
  // replacement, so the cards take the drop zone's place and each book
  // gets its own Replace.
  dropZone.style.display = multi ? "none" : "";
  section.style.display = multi ? "block" : "none";
  appendRow.style.display = state.volumes.length ? "flex" : "none";
  document.getElementById("append-book-btn").disabled = !hasChapters;
  warning.textContent = !state.volumes.length ? ""
    : !hasChapters ? "Detect chapters before adding another book."
    : multi ? ""
    : "Adding a book renames this book's chapters to Book 1 (B1 1.01 …). Characters, voices and emotion packs are kept.";

  list.innerHTML = "";
  if (!multi) return;
  for (const v of state.volumes) {
    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = "background:var(--color-neutral-100);cursor:default;align-items:center";
    const range = (v.chapter_start != null && v.chapter_end != null)
      ? `chapters ${v.chapter_start}–${v.chapter_end}` : "chapters not detected";
    const src = v.source_file ? ` · ${v.source_file}` : "";
    const info = document.createElement("div");
    info.style.flex = "1";
    info.innerHTML = `<div style="font-weight:700">Book ${v.volume} — ${v.title || ""}</div>` +
      `<div style="font-size:13px;color:var(--color-neutral-700)">${range} · ${(v.word_count || 0).toLocaleString()} words${src}</div>`;
    const actions = document.createElement("div");
    actions.style.cssText = "display:flex;gap:8px";
    const replaceBtn = document.createElement("button");
    replaceBtn.className = "btn btn-secondary";
    replaceBtn.style.cssText = "padding:6px 12px;font-size:13px";
    replaceBtn.textContent = "Replace";
    replaceBtn.title = "Swap this book's source file for a different one";
    replaceBtn.addEventListener("click", () => replaceBook(v.volume));
    const detectBtn = document.createElement("button");
    detectBtn.className = "btn btn-secondary";
    detectBtn.style.cssText = "padding:6px 12px;font-size:13px";
    detectBtn.textContent = "Detect chapters";
    detectBtn.title = "Re-run chapter detection for this book only, leaving the other books untouched";
    detectBtn.addEventListener("click", () => detectBookChapters(v.volume));
    const removeBtn = document.createElement("button");
    removeBtn.className = "btn ab-btn-danger";
    removeBtn.style.cssText = "padding:6px 12px;font-size:13px";
    removeBtn.textContent = "Remove";
    removeBtn.title = "Remove this book from the project";
    removeBtn.addEventListener("click", () => removeBook(v.volume));
    actions.appendChild(detectBtn);
    actions.appendChild(replaceBtn);
    actions.appendChild(removeBtn);
    card.appendChild(info);
    card.appendChild(actions);
    list.appendChild(card);
  }
}

async function detectBookChapters(volume) {
  const status = document.getElementById("append-status");
  const info = await volumeImpactText(volume).catch(() => ({ summary: "its chapters" }));
  if (!confirm(`Re-detect chapters for Book ${volume}?\n\nThis drops that book's ${info.summary} and re-derives its chapter boundaries. Other books are untouched.`)) return;
  status.textContent = `Detecting chapters for Book ${volume}…`;
  try {
    const res = await fetch(`/api/volumes/${volume}/detect-chapters`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "detection failed");
    status.textContent = `Book ${volume}: detected ${data.detected} chapter(s)` +
      (data.dropped_chapters ? `, dropped ${data.dropped_chapters} old unit(s)` : "");
    renderVolumes(data.volumes, true);
    renderChapters(data.chapters);
    if (typeof checkResumable === "function") checkResumable(data.book_name);
  } catch (e) {
    status.textContent = `Failed: ${e.message}`;
  }
}

async function volumeImpactText(volume) {
  const i = await api(`/api/volumes/${volume}/impact`);
  const bits = [`${i.chapters} chapter(s)`];
  if (i.scripted_chapters) bits.push(`${i.scripted_chapters} scripted`);
  if (i.clips) bits.push(`${i.clips.toLocaleString()} generated clip(s)`);
  if (i.audio_seconds) bits.push(`${(i.audio_seconds / 3600).toFixed(1)} hours of audio`);
  return { title: i.title, summary: bits.join(", ") };
}

// Deliberately a typed confirmation, not a yes/no: removing a book can
// destroy many hours of rendered narration, and that is unrecoverable
// without a full re-run.

// prompt(), as an in-page dialog. The desktop app's window (Electron) does not
// implement window.prompt -- it returns nothing, so every flow built on it
// silently did nothing there. Resolves to the text, or null when cancelled.
function askText(message, value = "") {
  return new Promise((resolve) => {
    const backdrop = document.createElement("div");
    backdrop.className = "ab-modal-backdrop";
    const modal = document.createElement("div");
    modal.className = "ab-modal";
    modal.style.maxWidth = "560px";
    const text = document.createElement("div");
    text.className = "ab-modal-sub";
    text.style.whiteSpace = "pre-line";
    text.textContent = message;
    const input = document.createElement("input");
    input.className = "input";
    input.style.width = "100%";
    input.value = value;
    const actions = document.createElement("div");
    actions.className = "ab-modal-actions";
    const cancel = document.createElement("button");
    cancel.className = "btn btn-secondary";
    cancel.textContent = "Cancel";
    cancel.dataset.readOnlyOk = "";
    const ok = document.createElement("button");
    ok.className = "btn btn-primary";
    ok.textContent = "OK";
    actions.append(cancel, ok);
    modal.append(text, input, actions);
    backdrop.appendChild(modal);
    const finish = (answer) => {
      backdrop.remove();
      document.removeEventListener("keydown", onKeydown, true);
      resolve(answer);
    };
    // Enter submits only from the text box: on a focused Cancel it must
    // cancel, as prompt() did -- confirmDestructive deletes a book on OK.
    function onKeydown(ev) {
      if (ev.key === "Escape") { ev.stopPropagation(); ev.preventDefault(); finish(null); }
    }
    input.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.isComposing) { ev.preventDefault(); finish(input.value); }
    });
    document.addEventListener("keydown", onKeydown, true);
    backdrop.addEventListener("click", (ev) => { if (ev.target === backdrop) finish(null); });
    cancel.addEventListener("click", () => finish(null));
    ok.addEventListener("click", () => finish(input.value));
    document.body.appendChild(backdrop);
    input.focus();
    input.select();
  });
}

async function confirmDestructive(volume, verb) {
  const word = verb.toUpperCase();
  let info;
  try {
    info = await volumeImpactText(volume);
  } catch (e) {
    info = { title: `Book ${volume}`, summary: "unknown contents" };
  }
  const answer = await askText(
    `${verb} Book ${volume} — ${info.title}?\n\nThis deletes: ${info.summary}.\n` +
    `Characters, voices and emotion packs are kept.\n\n` +
    `Type ${word} to confirm:`);
  return answer === word;
}

async function removeBook(volume) {
  if (!(await confirmDestructive(volume, "Remove"))) return;
  const status = document.getElementById("append-status");
  status.textContent = `Removing Book ${volume}…`;
  try {
    const res = await fetch(`/api/volumes/${volume}`, { method: "DELETE" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "remove failed");
    const moved = Object.keys(data.renumbered || {}).length;
    status.textContent = `Removed Book ${volume} (${data.removed_chapters} chapter(s))` +
      (moved ? `, renumbered ${moved} later book(s)` : "");
    renderVolumes(data.volumes, true);
    renderChapters(data.chapters);
    if (typeof checkResumable === "function") checkResumable(data.book_name);
  } catch (e) {
    status.textContent = `Failed: ${e.message}`;
  }
}

function replaceBook(volume) {
  const input = document.getElementById("replace-book-input");
  input.onchange = async () => {
    const file = input.files[0];
    input.value = "";
    if (!file) return;
    if (!(await confirmDestructive(volume, "Replace"))) return;
    const status = document.getElementById("append-status");
    status.textContent = `Replacing Book ${volume}…`;
    const form = new FormData();
    form.append("file", file);
    try {
      const res = await fetch(`/api/volumes/${volume}/replace`, { method: "POST", body: form });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "replace failed");
      status.textContent = `Replaced Book ${volume}: ${data.removed_chapters} old chapter(s) dropped, ${data.new_chapters} new`;
      renderVolumes(data.volumes, true);
      renderChapters(data.chapters);
      if (typeof checkResumable === "function") checkResumable(data.book_name);
    } catch (e) {
      status.textContent = `Failed: ${e.message}`;
    }
  };
  input.click();
}

async function appendBook(file) {
  const status = document.getElementById("append-status");
  const btn = document.getElementById("append-book-btn");
  const form = new FormData();
  form.append("file", file);
  btn.disabled = true;
  status.textContent = "Converting and appending…";
  try {
    const res = await fetch("/api/ingest/append", { method: "POST", body: form });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "append failed");
    status.textContent = `Added as Book ${data.volume} (+${data.word_count_added.toLocaleString()} words)` +
      (data.migration && data.migration.renamed ? `, renamed ${data.migration.renamed} path(s) to Book 1` : "");
    renderVolumes(data.volumes, true);
    renderChapters(data.chapters);
    // Phase A/chunking totals just grew, so the resume banner needs to be
    // recomputed or it keeps claiming the project is fully processed.
    if (typeof checkResumable === "function") checkResumable(data.book_name);
    await loadHygiene();
  } catch (e) {
    status.textContent = `Failed: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
}

document.getElementById("detect-chapters-btn").addEventListener("click", async () => {
  const statusEl = document.getElementById("chapters-status");
  statusEl.textContent = "Detecting...";
  try {
    const verifyEffort = state.thinkingVerify ? "low" : "none";
    const result = await api(`/api/chapters/detect?verify=${state.verifyChapters}&reasoning_effort=${verifyEffort}`, { method: "POST" });
    renderChapters(result.chapters);
    if (result.issues && result.issues.length) {
      statusEl.textContent = `${result.issues.length} possible issue(s) found -- see console.`;
      console.warn("Chapter verify issues:", result.issues);
    } else {
      statusEl.textContent = "Done.";
    }
    document.getElementById("chunk-btn").disabled = false;
  } catch (e) {
    statusEl.textContent = `Failed: ${e.message}`;
  }
});

// -- SSE job runner ------------------------------------------------------------

// Formats a seconds count as e.g. "42s" or "3m07s" -- used by the
// elapsed/ETA line under a job's progress bar.
function formatDuration(seconds) {
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return `${m}m${String(s).padStart(2, "0")}s`;
}

// Update one narration card in place, mid-batch. Deliberately narrow: it
// touches only the status tag and the chunk count, leaving the row's buttons
// and any expanded detail alone, so a refresh cannot interrupt something the
// user is doing on another chapter while a long run continues.
function updateNarrationCard(label, { status, done_chunks, total_chunks }) {
  const card = document.querySelector(`[data-chapter-label="${CSS.escape(label)}"]`);
  if (!card) return;
  const tag = card.querySelector('[data-role="status"]');
  const chunks = card.querySelector('[data-role="chunks"]');
  if (tag && status) {
    tag.textContent = status;
    tag.className = `tag ${NARRATION_STATUS_TAG[status] || "tag-neutral"}`;
  }
  if (chunks && total_chunks != null) chunks.textContent = `${done_chunks}/${total_chunks} chunk(s)`;
  // Keep the cached copy in step, or the next full render would flash the
  // stale number back before its own fetch resolves.
  const cached = (state.narrationChapters || []).find(c => c.label === label);
  if (cached) Object.assign(cached, { status, done_chunks, total_chunks });
}

function runJob(jobId, { progressWrapEl, progressEl, summaryEl, cancelBtn, actionBtn, onDone, onEvent }) {
  if (progressWrapEl) progressWrapEl.style.display = "block";
  let etaEl = null;
  if (progressWrapEl) {
    etaEl = progressWrapEl.querySelector(".ab-progress-eta");
    if (!etaEl) {
      etaEl = document.createElement("div");
      etaEl.className = "ab-progress-eta";
      progressWrapEl.appendChild(etaEl);
    }
    etaEl.textContent = "";
  }
  if (cancelBtn) {
    // Cancel takes the primary button's PLACE for the duration of the job,
    // rather than appearing beside the settings where it used to live.
    //
    // Found live: with a cook running, the operator reached for Force-stop LLM
    // and Emergency stop, then considered pkill, and reported not knowing a
    // Cancel existed. It did -- revealed in place, and its place was the middle
    // of the config row between the model dropdown and the thinking toggle.
    // The two destructive controls sit in the top bar behind clear glyphs, so
    // the only safe way to stop a stage was also the only hidden one.
    //
    // Moved by code rather than by markup so every stage in JOB_UI gets it at
    // once; they all already declare both buttons.
    if (actionBtn) {
      actionBtn.insertAdjacentElement("afterend", cancelBtn);
      // Take over the primary's footprint too. The action buttons are sized
      // per stage (the cook button is 12px/28px at 16px type); a default-sized
      // secondary dropped into that slot reads as a minor control, which is
      // the impression this issue is about correcting.
      cancelBtn.style.padding = actionBtn.style.padding;
      cancelBtn.style.fontSize = actionBtn.style.fontSize;
      actionBtn.dataset.prevDisplay = actionBtn.style.display || "";
      actionBtn.style.display = "none";
    }
    cancelBtn.style.display = "inline-flex";
    cancelBtn.onclick = () => {
      // Says explicitly that finished work survives. Not knowing that is the
      // main reason to reach for something more drastic than this button.
      if (confirm("Cancel this job?\n\nIt stops at the next checkpoint, not instantly -- " +
                  "with N workers, up to N units in flight finish first.\n\n" +
                  "Everything already finished is saved and will be skipped when you resume. " +
                  "Nothing completed is lost.")) {
        api(`/api/jobs/${jobId}/cancel`, { method: "POST" });
        consoleLog("Cancel requested -- stopping at the next checkpoint. Finished units are saved.");
        cancelBtn.disabled = true;
        cancelBtn.textContent = "Cancelling...";
      }
    };
  }

  // Both exit paths below call this: the job may end by finishing, failing, or
  // by the cancel that was just requested, and the button must come back in
  // every one of them.
  function restoreActionButton() {
    if (cancelBtn) {
      cancelBtn.style.display = "none";
      cancelBtn.disabled = false;
      cancelBtn.textContent = "Cancel";
    }
    if (actionBtn) actionBtn.style.display = actionBtn.dataset.prevDisplay || "";
  }
  const summaries = [];
  const startedAt = Date.now();
  let baseline = null;   // {skipped, total} from a resumable stage's start event
  // Per-unit sub-progress, one entry per in-flight worker.
  const subProgress = new Map();
  let subEl = null;
  function renderSubProgress() {
    if (!progressWrapEl) return;
    if (!subEl) {
      subEl = document.createElement("div");
      subEl.className = "ab-progress-sub";
      progressWrapEl.appendChild(subEl);
    }
    subEl.textContent = [...subProgress.values()].join("   ");
  }
  // Some phases (currently just B1 clustering) are one monolithic LLM call
  // with no per-unit progress to report -- the backend marks the start of
  // one with a "..._running" phase instead of a current/total pair. Rather
  // than leaving the progress bar frozen at wherever the previous phase
  // left it with no sign anything's happening, switch to a native
  // indeterminate bar (a <progress> with no `value` renders as a busy
  // animation) and tick elapsed time via a timer, since no further events
  // arrive until the call actually finishes.
  let indeterminateTimer = null;
  let indeterminateSince = null;
  function enterIndeterminate(label) {
    if (indeterminateTimer) return;
    if (progressEl) {
      progressEl.removeAttribute("value");
      progressEl.classList.add("ab-progress--indeterminate");
    }
    indeterminateSince = Date.now();
    const tick = () => {
      if (etaEl) etaEl.textContent = `${label} -- ${formatDuration((Date.now() - indeterminateSince) / 1000)} elapsed (no step-by-step progress for this phase)`;
    };
    tick();
    indeterminateTimer = setInterval(tick, 1000);
  }
  function exitIndeterminate() {
    if (indeterminateTimer) {
      clearInterval(indeterminateTimer);
      indeterminateTimer = null;
    }
  }
  const source = new EventSource(`/api/jobs/${jobId}/events`);
  source.onmessage = (ev) => {
    const event = JSON.parse(ev.data);
    if (event.message) consoleLog(event.message);
    // Scene chunking emits TWO current/total streams. Per-unit completions
    // carry no `unit` key; per-chunk progress *within* a unit carries one.
    // With N units running in parallel the chunk stream fires hundreds of
    // times more often and from a different worker each time, so the bar
    // tracked whichever worker spoke last -- "11/25" meaning one unit's
    // eleventh chunk, against a total that changed as the bar jumped between
    // workers. It read as overall progress and was not.
    //
    // Sub-progress is still useful, just not as the headline: it goes to a
    // second line, keyed by unit so parallel workers do not overwrite
    // each other.
    if (event.unit && event.total) {
      subProgress.set(event.unit, `${event.unit} ${event.current || 0}/${event.total}`);
      renderSubProgress();
      return;
    }
    if (progressEl && event.total) {
      exitIndeterminate();
      progressEl.classList.remove("ab-progress--indeterminate");
      // Measured from the baseline a resumable stage declares (`skipped`),
      // as the v2 dock does: already-done units are not this run's work.
      if (typeof event.skipped === "number") baseline = { skipped: event.skipped, total: event.total };
      else if (baseline && baseline.total !== event.total) baseline = null;
      const skipped = baseline ? baseline.skipped : 0;
      progressEl.max = Math.max(1, event.total - skipped);
      progressEl.value = Math.max(0, (event.current || 0) - skipped);
      if (etaEl) {
        const current = Math.max(0, (event.current || 0) - skipped);
        const elapsedS = (Date.now() - startedAt) / 1000;
        // Rate is a running average over the whole job so far, not just the
        // latest event -- noisy per-unit timing (some chunks/characters take
        // far longer than others) would otherwise make the ETA jump around.
        if (current > 0 && elapsedS >= 3) {
          const rate = current / elapsedS;
          const remainingS = Math.max(0, (progressEl.max - current) / rate);
          etaEl.textContent = `${current}/${progressEl.max}${skipped ? ` · ${skipped} already done` : ""} · ${formatDuration(elapsedS)} elapsed · ~${formatDuration(remainingS)} left`;
        } else {
          etaEl.textContent = `${current}/${progressEl.max}${skipped ? ` · ${skipped} already done` : ""}`;
        }
      }
    } else if (event.phase && event.phase.endsWith("_running")) {
      enterIndeterminate(event.message || event.phase);
    }
    if (event.phase && event.phase.endsWith("_complete")) {
      exitIndeterminate();
      summaries.push(event);
    }
    // Per-event hook, so a long-running job can refresh part of the page as
    // it goes instead of only at the end. Guarded: a throwing handler must
    // not tear down the event stream and leave the job looking dead.
    if (onEvent) {
      try { onEvent(event); } catch (e) { consoleLog(`progress handler error: ${e.message}`); }
    }
  };
  source.addEventListener("done", (ev) => {
    const payload = JSON.parse(ev.data);
    source.close();
    exitIndeterminate();
    if (progressEl) progressEl.classList.remove("ab-progress--indeterminate");
    restoreActionButton();
    if (etaEl) etaEl.textContent = "";
    if (summaryEl) renderSummary(summaryEl, payload, summaries);
    onDone(payload, summaries);
  });
  source.onerror = () => {
    source.close();
    exitIndeterminate();
    restoreActionButton();
  };
}

function renderSummary(el, payload, summaries) {
  if (payload.status === "failed") {
    el.innerHTML = `<div class="ab-summary" style="border-color:#fb4934;background:rgba(251,73,52,.1)">Failed: ${payload.error}</div>`;
    return;
  }
  if (!summaries.length) {
    el.innerHTML = `<div class="ab-summary">Done (${payload.status}).</div>`;
    return;
  }
  const parts = summaries.map(s => s.message).join(" ");
  el.innerHTML = `<div class="ab-summary">${parts}</div>`;
}

// -- Step 2: characters ------------------------------------------------------------

// One place describing each job kind's UI elements and what to do when it
// finishes -- shared by the click handlers below (starting a fresh job)
// and by reattachActiveJobs() (re-attaching to one already running after a
// page reload, since jobs.py now keeps full history instead of a one-shot
// queue a reload could silently drain).
// Both export buttons are disabled for the duration of either export: they
// write into the same destination and share one job panel.
const EXPORT_BUTTONS = "[data-export-run], [data-export-chapters]";

const JOB_UI = {
  // A crawl is the only job that can run before the project holds a book, so
  // its progress belongs in the import panel rather than a stage panel.
  crawl: {
    button: "crawl-btn",
    progressWrap: "crawl-progress-wrap",
    progress: "crawl-progress",
    summary: "crawl-summary",
    cancel: null,
    onDone: async (payload) => { await onCrawlImported(payload); },
  },
  crawl_check: {
    // The same button as `crawl`: it reads "Import from link" until the book
    // has a source, and "Check for updates" after.
    button: "crawl-btn",
    progressWrap: "crawl-progress-wrap",
    progress: "crawl-progress",
    summary: "update-summary",
    cancel: null,
    onDone: async (payload) => { renderUpdateBanner(payload); },
  },
  crawl_apply: {
    button: "apply-update-btn",
    progressWrap: "crawl-progress-wrap",
    progress: "crawl-progress",
    summary: "update-summary",
    cancel: null,
    onDone: async (payload) => { await onUpdateApplied(payload); },
  },
  enhance: {
    button: "enhance-run-btn",
    progressWrap: "enhance-progress-wrap",
    progress: "enhance-progress",
    summary: "enhance-summary",
    cancel: null,
    onDone: async (payload) => {
      const r = payload?.result || {};
      const box = document.getElementById("enhance-summary");
      if (r.refused) {
        box.innerHTML = `<div class="ab-summary" style="color:#d08770"><b>The model refused this instruction.</b> Nothing was changed.<br>` +
          `It said: <i>${(r.refusal_text || "").replace(/[<>&]/g, c => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;" }[c]))}</i><br>` +
          `Reword the prompt &mdash; how strictly a request like this is refused depends on its wording.</div>`;
      } else if (r.refused_batches) {
        box.innerHTML = `<div class="ab-summary" style="color:#d08770"><b>Partially refused:</b> ${r.refused_batches} of ${r.total_batches} batches were declined, ` +
          `so parts of the book were left unchanged. Review carefully before accepting &mdash; the diff will look fine, it will just be incomplete.</div>`;
      }
      await loadEnhancements();
    },
  },
  extract: {
    button: "cook-btn",
    progressWrap: "cook-progress-wrap",
    progress: "cook-progress",
    summary: "cook-summary",
    cancel: "cook-cancel-btn",
    onDone: async (payload) => {
      if (payload.status !== "failed") {
        await loadCharacters();
        document.getElementById("enrich-btn").disabled = false;
      }
    },
  },
  enrich: {
    button: "enrich-btn",
    progressWrap: "enrich-progress-wrap",
    progress: "enrich-progress",
    summary: "enrich-summary",
    cancel: "enrich-cancel-btn",
    onDone: async (payload) => {
      if (payload.status !== "failed") await loadCharacters();
      await loadBreezeReadiness();
    },
  },
  vocal_events: {
    button: "vocal-events-btn",
    progressWrap: "vocal-events-progress-wrap",
    progress: "vocal-events-progress",
    summary: "vocal-events-summary",
    cancel: "vocal-events-cancel-btn",
    onDone: async () => { await loadBreezeReadiness(); },
  },
  extend_directions: {
    button: "breeze-extend-scripts-btn",
    progressWrap: "breeze-extend-progress-wrap",
    progress: "breeze-extend-progress",
    summary: "breeze-extend-job-summary",
    cancel: "breeze-extend-cancel-btn",
    onDone: async () => { await loadBreezeReadiness(); },
  },
  narration_batch: {
    button: "narration-generate-all-btn",
    progressWrap: "narration-progress-wrap",
    progress: "narration-progress",
    summary: "narration-summary",
    cancel: "narration-cancel-btn",
    // A batch run is hours long. Without this the chapter list only refreshes
    // when the WHOLE run ends, so a chapter finished 40 minutes ago still
    // shows its stale pre-run count and there is no way to tell progress from
    // a stall. Updates just the one card, deliberately: re-fetching the whole
    // book's status costs a TTS registry round trip per call and would run
    // dozens of times over a long batch.
    onEvent: (event) => {
      if (event.phase !== "chapter_complete" || !event.label) return;
      updateNarrationCard(event.label, {
        status: event.chapter_status,
        done_chunks: event.done_chunks,
        total_chunks: event.total_chunks,
      });
    },
    onDone: async () => {
      state.narrationLoaded = false;
      await loadNarrationStatus();
    },
  },
  chunk: {
    button: "chunk-btn",
    progressWrap: "chunk-progress-wrap",
    progress: "chunk-progress",
    summary: "chunk-summary",
    cancel: "chunk-cancel-btn",
    // The "N of M unit(s) done" line is rendered from /api/book/status, which
    // is only fetched on book load -- so during a run it kept reporting the
    // count from before the run started (0/28 while five were already on
    // disk). Unit-completion events carry the live count; use them.
    onEvent: (event) => {
      if (event.unit || !event.total) return;   // per-chunk noise, not a unit completion
      const el = document.getElementById("chunk-status");
      if (el) el.textContent = `Scene chunking: ${event.current || 0}/${event.total} unit(s) written to disk.`;
      if (state.chunkProgress) {
        state.chunkProgress = { done: event.current || 0, total: event.total };
        applyChunkDependencyGates();
      }
    },
    onDone: async () => {
      // Re-read the authoritative counts (line totals, per-unit list) now that
      // the run is over; the live line above only ever knew unit counts.
      try {
        const cfg = await api("/api/config");
        if (cfg.book_name) await checkResumable(cfg.book_name);
        await refreshIdentityList();
      } catch (e) { /* panel stays as the run left it */ }
    },
  },
  noise_check: {
    button: "noise-check-btn",
    progressWrap: "noise-progress-wrap",
    progress: "noise-progress",
    summary: "noise-summary",
    cancel: "noise-check-cancel-btn",
    onDone: async () => { await loadNoiseReport(); },
  },
  denoise: {
    button: "denoise-btn",
    progressWrap: "noise-progress-wrap",
    progress: "noise-progress",
    summary: "noise-summary",
    cancel: "denoise-cancel-btn",
    onDone: async () => {
      await loadNoiseReport();
      state.exportLoaded = false;
      await loadExportStatus();
    },
  },
  reassemble: {
    button: "reassemble-btn",
    progressWrap: "reassemble-progress-wrap",
    progress: "reassemble-progress",
    summary: "reassemble-summary",
    cancel: "reassemble-cancel-btn",
    onDone: async (payload) => {
      if (payload.status !== "failed" && payload.result) {
        const r = payload.result;
        const trimmed = r.reassembled.reduce((a, c) => a + c.trimmed_seconds, 0);
        const inserted = r.reassembled.reduce((a, c) => a + c.inserted_seconds, 0);
        document.getElementById("reassemble-summary").innerHTML =
          `<div class="ab-summary">Re-assembled ${r.reassembled.length} chapter(s), ${(r.seconds / 3600).toFixed(2)}h &mdash; ` +
          `trimmed ${Math.round(trimmed)}s of clip-edge silence, inserted ${Math.round(inserted)}s of deliberate gaps` +
          `${r.skipped.length ? `. Skipped ${r.skipped.length} (finished or not rendered)` : ""}.</div>`;
      }
      state.exportLoaded = false;
      await loadExportStatus();
    },
  },
  export: {
    button: "export-job-anchor",
    progressWrap: "export-progress-wrap",
    progress: "export-progress",
    summary: "export-summary",
    cancel: "export-cancel-btn",
    onDone: async (payload) => {
      if (payload.status !== "failed" && payload.result) {
        const r = payload.result;
        // Two shapes: one .m4b (`path`) or a folder of chapter files
        // (`directory`). Reading r.path unconditionally threw on the latter.
        const what = r.directory
          ? `${r.chapters} file(s) into ${escapeHtml(r.directory.split("/").pop())}/`
          : `${escapeHtml(String(r.path || "").split("/").pop())}`;
        const failed = (r.failed || []).length
          ? ` <b>${r.failed.length} chapter(s) failed to encode.</b>` : "";
        document.getElementById("export-summary").innerHTML =
          `<div class="ab-summary">Wrote ${what} &mdash; ${(r.bytes / 1e6).toFixed(0)} MB, ` +
          `${r.chapters} chapter(s), ${(r.seconds / 3600).toFixed(2)}h.${failed}</div>`;
      }
      for (const b of document.querySelectorAll(EXPORT_BUTTONS)) b.disabled = false;
      state.exportLoaded = false;
      await loadExportStatus();
    },
  },
  qc_pass: {
    button: "qc-pass-btn",
    progressWrap: "qc-pass-progress-wrap",
    progress: "qc-pass-progress",
    summary: "qc-pass-summary",
    cancel: "qc-pass-cancel-btn",
    onDone: async (payload) => {
      if (payload.status !== "failed" && payload.result) renderQcReport(payload.result);
    },
  },
  orphan_speakers: {
    button: "orphan-speakers-btn",
    progressWrap: "orphan-speakers-progress-wrap",
    progress: "orphan-speakers-progress",
    summary: "orphan-speakers-summary",
    cancel: "orphan-speakers-cancel-btn",
    onDone: async (payload) => {
      if (payload.status !== "failed" && payload.result) {
        const { added, failed } = payload.result;
        const bits = [`<div class="ab-summary">Added ${added.length} fallback voice(s)${failed.length ? `, ${failed.length} failed` : ""}.</div>`];
        if (added.length) {
          bits.push(`<div style="font-size:12px;color:var(--color-neutral-700);margin-top:4px">${added.map(a => `${a.name} (${a.sex}/${a.age_bucket} -> ${a.archetype}, ${a.line_count} line(s))`).join("; ")}</div>`);
        }
        document.getElementById("orphan-speakers-summary").innerHTML = bits.join("");
      }
      state.narrationLoaded = false;
      await loadNarrationStatus();   // redraws the skipped-lines banner
      state.identityData = null;     // the list is stale once stubs exist
      refreshIdentityBadge();
    },
  },
};

function attachJob(kind, jobId) {
  const cfg = JOB_UI[kind];
  const btn = document.getElementById(cfg.button);
  // Still disabled as well as hidden: a stage whose cancel is null (enhance)
  // keeps its button visible, and it must not be clickable twice.
  btn.disabled = true;
  runJob(jobId, {
    progressWrapEl: document.getElementById(cfg.progressWrap),
    progressEl: document.getElementById(cfg.progress),
    summaryEl: document.getElementById(cfg.summary),
    cancelBtn: document.getElementById(cfg.cancel),
    actionBtn: btn,
    onEvent: cfg.onEvent,
    onDone: async (payload, summaries) => {
      btn.disabled = false;
      await cfg.onDone(payload, summaries);
    },
  });
}

async function reattachActiveJobs(bookName) {
  const { jobs: active } = await api(`/api/jobs/active?book_name=${encodeURIComponent(bookName)}`);
  for (const { job_id, kind } of active) {
    if (JOB_UI[kind]) attachJob(kind, job_id);
  }
}

document.getElementById("cook-btn").addEventListener("click", async () => {
  const btn = document.getElementById("cook-btn");
  btn.disabled = true;
  document.getElementById("cook-summary").innerHTML = "";
  try {
    const { job_id } = await api("/api/characters/extract", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        force: state.forceFresh,
        reasoning_effort: state.thinkingCook ? "low" : "none",
      }),
    });
    state.forceFresh = false;
    attachJob("extract", job_id);
  } catch (e) {
    document.getElementById("cook-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

// A dialog rather than confirm(): when scripts exist it offers to delete them
// in the same reset. Left behind, every speaker in them names a character the
// reset removed -- found live: the cast went to 0 while 36 old scripts kept
// the Extend banner and Step 5's "skipped lines" counting the old run.
function confirmCharacterReset() {
  const scripts = state.scriptUnitsOnDisk || 0;
  return new Promise(resolve => {
    const backdrop = document.createElement("div");
    backdrop.className = "ab-modal-backdrop";
    const modal = document.createElement("div");
    modal.className = "ab-modal";
    modal.style.maxWidth = "620px";
    modal.innerHTML = `
      <div class="ab-modal-title">Reset this book's character run?</div>
      <div class="ab-modal-sub">This permanently deletes all extracted character notes, the consolidated cast,
        and any enrichment data on disk for this book. The source text and detected chapters are kept, and no
        audio is touched.</div>
      ${scripts ? `
      <label style="display:flex;gap:10px;align-items:flex-start;margin:12px 0">
        <input type="checkbox" id="reset-scripts" checked style="width:18px;height:18px;margin-top:2px">
        <span>Also delete the scene-chunking scripts (${scripts} chapter(s)) and their rewrite patches.
          <span class="ab-prop-label">They were made with the cast being deleted -- their speakers will not
          match a new run. Untick to keep them, e.g. when only re-clustering the same book.</span></span>
      </label>` : ""}
      <div class="ab-modal-actions">
        <button class="btn btn-secondary" id="reset-cancel" data-read-only-ok>Cancel</button>
        <button class="btn ab-btn-danger" id="reset-go">Reset</button>
      </div>`;
    backdrop.appendChild(modal);
    document.body.appendChild(backdrop);
    const done = value => { backdrop.remove(); resolve(value); };
    backdrop.addEventListener("click", e => { if (e.target === backdrop) done(null); });
    modal.querySelector("#reset-cancel").addEventListener("click", () => done(null));
    modal.querySelector("#reset-go").addEventListener("click", () =>
      done({ scripts: Boolean(modal.querySelector("#reset-scripts")?.checked) }));
  });
}

document.getElementById("reset-btn").addEventListener("click", async () => {
  const choice = await confirmCharacterReset();
  if (!choice) return;
  const btn = document.getElementById("reset-btn");
  btn.disabled = true;
  try {
    await api(`/api/characters/reset?scripts=${choice.scripts}`, { method: "POST" });
    document.getElementById("cook-summary").innerHTML = "";
    document.getElementById("enrich-summary").innerHTML = "";
    document.getElementById("enrich-btn").disabled = true;
    await loadCharacters();
    consoleLog("Reset complete -- all character-extraction data deleted for this book"
               + (choice.scripts ? ", and its scene-chunking scripts." : "."));
    if (choice.scripts) {
      document.getElementById("chunk-summary").innerHTML = "";
      const cfg = await refreshConfig();
      if (cfg.book_name) await checkResumable(cfg.book_name);
    }
  } catch (e) {
    alert(`Reset failed: ${e.message}`);
  } finally {
    btn.disabled = false;
  }
});

async function loadCharacters() {
  const { characters, stats } = await api("/api/characters");
  state.characters = characters;
  state.selected.clear();
  state.lastStats = stats;
  // Cast identity/order may have changed (a merge reorders indices), so every
  // panel that renders BY POSITION has to refetch. That comment used to sit on
  // the neutral-voices flag alone, but renderEmotionPackStatus indexes the
  // same way (state.emotionPackStatuses?.[i]) and its tab-switch guard only
  // fetches when the flag is false -- so after a merge it kept showing each
  // row a different character's pack status, permanently, until a reload.
  state.neutralVoicesLoaded = false;
  state.emotionPackLoaded = false;
  state.emotionPackStatuses = null;
  renderCharacters(stats);
  document.getElementById("chunk-btn").disabled = characters.length === 0 || !document.getElementById("chapters-list").children.length;
}

document.getElementById("char-search").addEventListener("input", () => {
  renderCharacters(state.lastStats);
});

function renderCastWarning(stats) {
  const el = document.getElementById("cast-warning");
  if (!stats || (!stats.low_words_per_character && stats.thin < 5)) {
    el.style.display = "none";
    return;
  }
  const bits = [];
  if (stats.low_words_per_character) {
    bits.push(`only ~${stats.words_per_character} words per character (${stats.word_count.toLocaleString()} words / ${stats.total} characters) -- unusually many for this length`);
  }
  if (stats.thin >= 5) {
    bits.push(`${stats.thin} character(s) with almost no identifying information (no description, ${'≤'}1 alias, seen in ${'≤'}1 chapter)`);
  }
  el.textContent = `⚠ Cast looks suspicious: ${bits.join("; ")}. Worth a look before moving on.`;
  el.style.display = "block";
}

function renderAgeSexWarning(stats) {
  const el = document.getElementById("age-sex-warning");
  const flagged = stats?.disagreements || [];
  if (!flagged.length) {
    el.style.display = "none";
    el.onclick = null;
    return;
  }
  el.style.display = "block";
  el.textContent = `⚠ ${flagged.length} character(s) with age or sex disagreement across chapters -- click to review`;
  el.onclick = () => openAgeSexModal(flagged);
}

function openAgeSexModal(flagged) {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  backdrop.appendChild(modal);

  function closeModal() {
    backdrop.remove();
    document.removeEventListener("keydown", onKeydown);
  }
  function onKeydown(ev) {
    if (ev.key === "Escape") closeModal();
  }
  document.addEventListener("keydown", onKeydown);
  backdrop.addEventListener("click", (ev) => {
    if (ev.target === backdrop) closeModal();
  });

  function valueChip(index, field, value) {
    return `<button class="btn btn-secondary ab-value-chip" data-apply-index="${index}" data-apply-field="${field}" data-apply-value="${escapeHtml(value)}" style="padding:3px 10px;font-size:12px">${escapeHtml(value)}</button>`;
  }

  const rowsHtml = flagged.map(f => `
    <div class="ab-diff-row" data-flag-index="${f.index}" style="flex-direction:column;align-items:stretch;gap:8px">
      <div class="ab-diff-label">${f.name}</div>
      <div class="ab-diff-auto" style="display:flex;flex-direction:column;gap:6px">
        ${f.age_disagreement ? `<div>age: ${f.age_values.map(v => valueChip(f.index, "age", v)).join(" ")}</div>` : ""}
        ${f.sex_disagreement ? `<div>sex: ${f.sex_values.map(v => valueChip(f.index, "sex", v)).join(" ")}</div>` : ""}
      </div>
      <div class="ab-suggestion" style="display:none;font-size:13px"></div>
      <div style="display:flex;gap:8px">
        <button class="btn btn-secondary" data-suggest-index="${f.index}" style="padding:4px 10px;font-size:12px">Suggest</button>
        <button class="btn btn-secondary" data-jump-index="${f.index}" style="padding:4px 10px;font-size:12px">Jump to character</button>
      </div>
    </div>
  `).join("");

  modal.innerHTML = `
    <div class="ab-modal-title">${flagged.length} character(s) with age/sex disagreement</div>
    <div class="ab-modal-sub">These characters' per-chapter notes gave conflicting raw age/sex values before consolidation picked one --
      worth a quick sanity check, since consolidation favors whichever value appeared most, not whichever was best-evidenced
      (a condescending nickname like "kid" repeated a few times can outvote a single correct observation). Click a value to fill it
      in, or Suggest to re-run consolidation for just this character with the current (evidence-aware) prompt.</div>
    <div style="display:flex;flex-direction:column;gap:var(--space-4)">${rowsHtml}</div>
  `;

  // Selections accumulate in the modal instead of each click closing it and
  // jumping to a card: with 8 flagged characters that was 8 round trips to
  // resolve what is really one review pass.
  const picks = new Map();   // `${index}:${field}` -> value

  function pickKey(index, field) { return `${index}:${field}`; }

  function refreshSubmit() {
    const submit = modal.querySelector("#agesex-submit");
    if (!submit) return;
    submit.style.display = picks.size ? "inline-flex" : "none";
    submit.textContent = `Submit ${picks.size} change(s)`;
  }

  function wireChips(root) {
    root.querySelectorAll(".ab-value-chip").forEach(btn => {
      btn.addEventListener("click", () => {
        const index = Number(btn.dataset.applyIndex);
        const field = btn.dataset.applyField;
        const value = btn.dataset.applyValue;
        const key = pickKey(index, field);
        const already = picks.get(key) === value;
        // One value per (character, field) -- clear siblings first.
        modal.querySelectorAll(`.ab-value-chip[data-apply-index="${index}"][data-apply-field="${field}"]`)
          .forEach(sib => sib.classList.remove("btn-primary"));
        if (already) {
          picks.delete(key);
        } else {
          picks.set(key, value);
          btn.classList.add("btn-primary");
        }
        refreshSubmit();
      });
    });
  }
  wireChips(modal);

  async function submitPicks() {
    const submit = modal.querySelector("#agesex-submit");
    submit.disabled = true;
    submit.textContent = "Saving...";
    // Group by character: one PATCH each, carrying the chosen value AND
    // clearing that field's disagreement flag -- the warning list is built
    // from those flags, so clearing them is what makes a resolved character
    // disappear from it rather than nagging forever.
    const byIndex = new Map();
    for (const [key, value] of picks) {
      const [index, field] = key.split(":");
      const patch = byIndex.get(index) || {};
      patch[field] = value;
      patch[`${field}_disagreement`] = false;
      byIndex.set(index, patch);
    }
    const failed = [];
    for (const [index, patch] of byIndex) {
      try {
        await api(`/api/characters/${index}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(patch),
        });
      } catch (e) {
        failed.push(`${index}: ${e.message}`);
      }
    }
    closeModal();
    if (failed.length) alert(`Some changes failed:\n${failed.join("\n")}`);
    // Reload so the warning bubble recomputes from the saved flags -- if
    // nothing is left flagged, renderAgeSexWarning hides it entirely.
    await loadCharacters();
    consoleLog(`Age/sex review: applied ${picks.size - failed.length} change(s) across ${byIndex.size} character(s).`);
  }

  modal.querySelectorAll("[data-jump-index]").forEach(btn => {
    btn.addEventListener("click", () => {
      closeModal();
      jumpToCharacterCard(Number(btn.dataset.jumpIndex));
    });
  });

  modal.querySelectorAll("[data-suggest-index]").forEach(btn => {
    btn.addEventListener("click", async () => {
      const index = Number(btn.dataset.suggestIndex);
      btn.disabled = true;
      const originalLabel = btn.textContent;
      btn.textContent = "Thinking…";
      try {
        const { job_id } = await api(`/api/characters/${index}/suggest`, { method: "POST" });
        const payload = await attachNeutralVoiceJob(job_id);
        if (payload.status !== "done") {
          alert(`Suggestion failed: ${payload.error || "unknown error"}`);
          return;
        }
        const suggestion = payload.result;
        const row = modal.querySelector(`.ab-diff-row[data-flag-index="${index}"]`);
        const box = row.querySelector(".ab-suggestion");
        box.style.display = "block";
        box.innerHTML = `
          <div style="color:var(--color-neutral-700);margin-bottom:4px">Suggested (re-consolidated with the current prompt):</div>
          <div>age: ${valueChip(index, "age", suggestion.age)} &nbsp; sex: ${valueChip(index, "sex", suggestion.sex)}</div>
        `;
        wireChips(box);
      } catch (e) {
        alert(`Suggest failed: ${e.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = originalLabel;
      }
    });
  });

  const actions = document.createElement("div");
  actions.className = "ab-modal-actions";
  // Submit lives in the modal's existing actions row -- adding a second row
  // is what produced two Close buttons. Hidden until something is selected.
  const submitBtn = document.createElement("button");
  submitBtn.className = "btn btn-primary";
  submitBtn.id = "agesex-submit";
  submitBtn.style.display = "none";
  submitBtn.onclick = submitPicks;
  actions.appendChild(submitBtn);
  const closeBtn = document.createElement("button");
  closeBtn.className = "btn btn-secondary";
  closeBtn.textContent = "Close";
  closeBtn.dataset.readOnlyOk = "1";
  closeBtn.onclick = closeModal;
  actions.appendChild(closeBtn);
  modal.appendChild(actions);

  document.body.appendChild(backdrop);
}

function jumpToCharacterCard(index) {
  showStep(1);
  document.getElementById("char-search").value = "";
  renderCharacters(state.lastStats);
  const card = document.getElementById(`character-card-${index}`);
  if (!card) return;
  const groupBody = card.closest(".ab-collapse-body");
  if (groupBody) groupBody.classList.remove("collapsed");
  card.querySelector(".props").style.display = "block";
  card.scrollIntoView({ behavior: "smooth", block: "center" });
  card.classList.add("ab-jump-highlight");
  setTimeout(() => card.classList.remove("ab-jump-highlight"), 2000);
}

const ENRICHED_FIELDS = ["pitch", "characteristics"];

function characterMatchesQuery(c, query) {
  if (!query) return true;
  if ((c.name || "").toLowerCase().includes(query)) return true;
  return (c.aliases || []).some(a => a.toLowerCase().includes(query));
}

// Narrator pinned to the top of every character list, everywhere one's
// rendered -- returns indices into state.characters (not the characters
// themselves), so callers that need index-stable identity (checkbox
// selection, save, generate -- see the index-vs-name note above
// renderCharacters) can iterate this instead of state.characters directly
// without disturbing what "index" actually means for any of that.
function narratorFirstOrder() {
  return state.characters
    .map((c, index) => index)
    .sort((a, b) => {
      const aIsNarrator = state.characters[a].name === "Narrator";
      const bIsNarrator = state.characters[b].name === "Narrator";
      if (aIsNarrator === bIsNarrator) return a - b;  // stable otherwise
      return aIsNarrator ? -1 : 1;
    });
}

// The two audio backends' fields, each in its own block. Both are shown in
// either mode -- a project can hold both backends' voices -- and the active
// backend's block is marked. Read-only, like the enrichment fields always were:
// they come from an LLM pass, and the card's free-text editor is for the
// profile they are derived from.
function backendBlock(backend, title, rows) {
  const active = state.audioBackend === backend;
  const body = rows
    ? rows.map(([label, html]) =>
        `<div class="ab-edit-row"><span class="ab-prop-label">${label}</span><span>${html}</span></div>`).join("")
    : `<div class="ab-prop-label">Not resolved yet -- run Enrich${backend === "breeze" ? " (or Extend to Breeze)" : ""}.</div>`;
  return `<div class="ab-backend-block${active ? " active" : ""}">
    <div class="ab-backend-title">${title}${active ? ' <span class="tag tag-neutral">active</span>' : ""}</div>
    ${body}</div>`;
}

function breezeRows(c) {
  const breeze = c.breeze || {};
  const invented = breeze.invented;
  const rows = [
    ["accent", c.accent ? escapeHtml(c.accent) : '<span class="ab-prop-label">(none in the text)</span>'],
    ["design", escapeHtml(breeze.design ?? "")],
  ];
  if (invented) {
    // Not from the text: added so this voice is told apart from cast members
    // who would otherwise sound alike. The design above stays evidence-only;
    // this one is what the voice is designed from.
    const added = [invented.accent, invented.texture].filter(Boolean).map(escapeHtml).join("; ");
    const among = invented.among || [];
    const amongText = among.slice(0, 5).join(", ") + (among.length > 5 ? ` and ${among.length - 5} more` : "");
    rows.push(["invented", `${added || "(nothing)"}${among.length
      ? ` <span class="ab-prop-label">-- to tell apart from ${escapeHtml(amongText)}</span>` : ""}`]);
    if (invented.same_origin_as) rows.push(["same origin as", escapeHtml(invented.same_origin_as)]);
    rows.push(["design used", escapeHtml(invented.design ?? "")]);
  }
  rows.push(["seed", escapeHtml(breeze.seed ?? "(chosen when the voice is designed)")]);
  return rows;
}

// Identified by position in state.characters, not by name -- names aren't
// unique (a cast can have several literal "Unknown" entries, exactly the
// kind of junk merge exists to clean up), so a name-keyed Set/PATCH
// silently collapsed distinct characters together. See server.py's
// merge_characters/update_character docstrings. Every card keeps its
// *true* index into state.characters regardless of search filtering or
// which group (main/supporting) it renders into -- checkbox selection,
// save, and merge all address characters by that real index.
function buildCharacterCard(index) {
  const c = state.characters[index];
  const card = document.createElement("div");
  card.id = `character-card-${index}`;
  const initial = (c.name || "?")[0].toUpperCase();
  const isEnriched = ENRICHED_FIELDS.every(f => c[f] !== undefined);
  const breeze = c.breeze || {};
  const hasBreeze = Boolean(breeze.design);
  const hasDisagreement = c.age_disagreement || c.sex_disagreement;
  const isArchetype = c.voice_mode === "archetype";
  card.innerHTML = `
    <div class="ab-char-card" style="background:var(--color-neutral-100)">
      <div style="display:flex;gap:12px;align-items:center">
        <input type="checkbox" data-index="${index}" style="width:18px;height:18px">
        <div style="width:44px;height:44px;border-radius:999px;background:var(--color-accent-2-200);display:flex;align-items:center;justify-content:center;font-weight:700;color:var(--color-accent-2-900)">${initial}</div>
        <div>
          <div style="font-weight:700;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            ${c.name}
            ${isEnriched ? '<span class="tag tag-accent-2" title="Qwen3-TTS voice fields resolved">qwen</span>' : ""}
            ${hasBreeze ? '<span class="tag tag-accent-2" title="Breeze TTS 2 voice design written">breeze</span>' : ""}
            ${hasDisagreement ? '<span class="tag tag-warn">⚠ age/sex</span>' : ""}
            ${isArchetype ? `<span class="tag tag-neutral">→ ${c.archetype}</span>` : ""}
          </div>
          <div style="font-size:13px;color:var(--color-neutral-700)">${(c.aliases || []).slice(0, 4).join(", ")}</div>
        </div>
      </div>
      <span class="toggle-expand" style="font-weight:700;color:var(--color-accent-700);cursor:pointer">▾</span>
    </div>
    <div class="props" style="display:none;padding:var(--space-4);border:1px solid var(--color-divider);border-top:none;border-radius:0 0 var(--radius-lg) var(--radius-lg)">
      <div class="ab-edit-row"><span class="ab-prop-label">chapters</span><span>${(c.chapters_present || []).join(", ")}</span></div>
      <div class="ab-edit-row"><span class="ab-prop-label">age</span><input class="input" data-field="age" value="${c.age ?? ""}"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">sex</span><input class="input" data-field="sex" value="${c.sex ?? ""}"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">voice_description</span><textarea class="input" data-field="voice_description" style="min-height:56px">${c.voice_description ?? ""}</textarea></div>
      <div class="ab-edit-row"><span class="ab-prop-label">character_arc</span><textarea class="input" data-field="character_arc" style="min-height:70px">${c.character_arc ?? ""}</textarea></div>
      <div class="ab-edit-row"><span class="ab-prop-label">voice_mode</span><span>${c.voice_mode ?? "individual"}${isArchetype ? ` (${escapeHtml(c.archetype)})` : ""}</span></div>
      ${backendBlock("qwen", "Qwen3-TTS + seed-vc", isEnriched ? [
        ["age", `${escapeHtml(c.age_number ?? "")} (${escapeHtml(c.age_bucket ?? "")})`],
        ["pitch", `${escapeHtml(c.pitch ?? "")}${c.pitch_source ? ` <span class="ab-prop-label">(${escapeHtml(c.pitch_source)})</span>` : ""}`],
        ["characteristics", escapeHtml((c.characteristics || []).join(", "))],
        ["vocal_trait", escapeHtml(c.vocal_trait ?? "(none)")],
        ["seed", escapeHtml(c.voice_seed ?? "(chosen when the voice is designed)")],
      ] : null)}
      ${backendBlock("breeze", "Breeze TTS 2", hasBreeze || c.accent ? breezeRows(c) : null)}
      <button class="btn btn-primary" style="margin-top:10px" data-save="${index}">Save changes</button>
    </div>
  `;
  card.querySelector(".ab-char-card").addEventListener("click", (ev) => {
    if (ev.target.tagName === "INPUT") return;
    const props = card.querySelector(".props");
    props.style.display = props.style.display === "none" ? "block" : "none";
  });
  card.querySelector("input[type=checkbox]").addEventListener("click", (ev) => {
    ev.stopPropagation();
    const i = Number(ev.target.dataset.index);
    if (ev.target.checked) state.selected.add(i); else state.selected.delete(i);
    document.getElementById("merge-btn").style.display = state.selected.size >= 2 ? "inline-flex" : "none";
  });
  card.querySelector("[data-save]").addEventListener("click", async (ev) => {
    const i = Number(ev.target.dataset.save);
    const updates = {};
    card.querySelectorAll("[data-field]").forEach(input => { updates[input.dataset.field] = input.value; });
    await api(`/api/characters/${i}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(updates),
    });
    await loadCharacters();
  });
  return card;
}

function renderCharacters(stats) {
  const query = document.getElementById("char-search").value.trim().toLowerCase();
  renderCastWarning(stats);
  renderAgeSexWarning(stats);

  const mainEl = document.getElementById("character-list-main");
  const supportingEl = document.getElementById("character-list-supporting");
  mainEl.innerHTML = "";
  supportingEl.innerHTML = "";

  let mainCount = 0, supportingCount = 0, mainVisible = 0, supportingVisible = 0;
  for (const index of narratorFirstOrder()) {
    const c = state.characters[index];
    const isSupporting = c.voice_mode === "archetype";
    if (isSupporting) supportingCount++; else mainCount++;
    if (!characterMatchesQuery(c, query)) continue;
    const card = buildCharacterCard(index);
    if (isSupporting) {
      supportingEl.appendChild(card);
      supportingVisible++;
    } else {
      mainEl.appendChild(card);
      mainVisible++;
    }
  }
  document.getElementById("char-count-main").textContent = query ? `${mainVisible} / ${mainCount}` : mainCount;
  document.getElementById("char-count-supporting").textContent = query ? `${supportingVisible} / ${supportingCount}` : supportingCount;
}

document.getElementById("char-list-toggle-main").addEventListener("click", () => {
  document.getElementById("character-list-main").classList.toggle("collapsed");
});
document.getElementById("char-list-toggle-supporting").addEventListener("click", () => {
  document.getElementById("character-list-supporting").classList.toggle("collapsed");
});

// -- Step 4: seed_vc emotion taxonomy ------------------------------------------------------------

// Mirrors lib/voice_samples.py's EMOTIONS -- order matters only for a
// stable pill layout, not for correctness (the backend validates against
// its own copy regardless of what order the UI sends).
const VOICE_EMOTIONS = [
  "neutral", "amused", "awe", "contemptuous", "despairing", "fearful",
  "furious", "joyful", "pensive", "sad", "sensual", "surprised",
  "tender", "tense", "triumphant", "weary",
];

// -- Step 3: neutral voice generation ------------------------------------------------------------

// Mirrors lib/voice_generation.py's SIMILARITY_THRESHOLD_DEFAULT -- the
// conventional speaker-verification same-speaker threshold, cross-checked
// against this cast by cast_neutral_similarity.py (see PROJECT_PLAN.md
// item 33). Just the initial value shown in the editable field, not
// enforced client-side -- the server default (whatever the field is left
// at, or blank) is what actually governs a check.
const SIMILARITY_THRESHOLD_DEFAULT = 0.7;

async function loadNeutralVoices() {
  const { statuses } = await api("/api/voices/neutral/status");
  state.neutralVoiceStatuses = statuses;
  state.neutralVoicesLoaded = true;
  renderNeutralVoices();
}

// Lightweight per-card job attachment -- unlike the page-level job kinds
// (extract/enrich/chunk), a single neutral-voice generation doesn't need a
// shared progress bar or reconnect-after-reload support (it's a single
// fast TTS call, not a multi-hour stage), just "wait for done, then
// refresh." Still goes through the same job/SSE endpoint as everything
// else -- reused, not duplicated.
function attachNeutralVoiceJob(jobId) {
  return new Promise((resolve) => {
    const source = new EventSource(`/api/jobs/${jobId}/events`);
    source.onmessage = (ev) => {
      const event = JSON.parse(ev.data);
      if (event.message) consoleLog(event.message);
    };
    source.addEventListener("done", (ev) => {
      source.close();
      const payload = JSON.parse(ev.data);
      if (payload.status === "failed") alert(`Generation failed: ${payload.error}`);
      resolve(payload);
    });
    source.onerror = () => {
      source.close();
      resolve({ status: "failed", error: "connection lost" });
    };
  });
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
}

// -- Voice pack import ---------------------------------------------------------------------------
//
// A pack (the neutral anchor plus its 15 emotion conversions) is addressed on
// disk by the character's name, so a rename strands a finished one: "Jack
// Sanguis" became "Jax Sanguis" and its 16 clips became unreachable while the
// panel reported "no clip". This is how a character adopts one.
//
// The default list is packs in THIS book that no cast member owns, which is
// where a rename leaves its orphan. Browsing to another project's voices root
// is the cross-project case, and the path goes through the same allowlist that
// guards the settings paths -- the app has no auth of its own.

async function showImportPackModal(index, characterName) {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  backdrop.appendChild(modal);
  document.body.appendChild(backdrop);
  backdrop.addEventListener("click", e => { if (e.target === backdrop) backdrop.remove(); });

  let browseRoot = "";
  let selected = null;

  async function render() {
    modal.innerHTML = `<div class="ab-modal-title">Import voice pack</div><div class="ab-modal-sub">Loading…</div>`;
    let data;
    try {
      data = await api(`/api/voices/packs/available${browseRoot ? `?path=${encodeURIComponent(browseRoot)}` : ""}`);
    } catch (e) {
      modal.innerHTML = `<div class="ab-modal-title">Import voice pack</div>
        <div class="ab-modal-sub">Couldn't load: ${escapeHtml(e.message)}</div>
        <div class="ab-modal-actions"><button class="btn btn-secondary" data-close data-read-only-ok>Close</button></div>`;
      modal.querySelector("[data-close]").addEventListener("click", () => backdrop.remove());
      return;
    }

    const rows = data.packs.map((pk, i) => `
      <div class="ab-char-card" data-pack="${i}" style="flex-direction:column;align-items:stretch;gap:6px;cursor:pointer;${selected === i ? "outline:2px solid var(--color-accent-700)" : ""}">
        <div style="display:flex;align-items:center;gap:8px">
          <div style="font-weight:700;flex:1">${escapeHtml(pk.name)}</div>
          <span class="tag ${pk.complete ? "tag-accent-2" : "tag-warn"}">${pk.clips}/${pk.total}</span>
          ${pk.seed != null ? `<span class="tag">seed ${pk.seed}</span>` : ""}
        </div>
        ${pk.instruct ? `<div style="font-size:12px;color:var(--color-neutral-700)">${escapeHtml(pk.instruct)}</div>` : ""}
        ${pk.book !== data.packs[0]?.book || browseRoot ? `<div style="font-size:11px;color:var(--color-neutral-700)">${escapeHtml(pk.book)}</div>` : ""}
      </div>`).join("");

    modal.innerHTML = `
      <div class="ab-modal-title">Import voice pack → ${escapeHtml(characterName)}</div>
      <div class="ab-modal-sub">
        ${data.scope === "book"
          ? "Packs in this project that no current cast member is using — where a renamed character leaves its finished pack behind."
          : `Packs found under ${escapeHtml(data.root)}.`}
        Importing copies every clip and re-registers it under ${escapeHtml(characterName)}'s name, and adopts the pack's voice seed so a later Regenerate reproduces the same voice.
      </div>
      <div style="max-height:340px;overflow-y:auto;display:flex;flex-direction:column;gap:8px;margin:var(--space-3) 0">
        ${rows || `<div style="color:var(--color-neutral-700);font-size:13px">No unused packs found${browseRoot ? " under that path" : " in this project"}.</div>`}
      </div>
      <div class="ab-edit-row" style="border-top:1px solid var(--color-divider);padding-top:10px">
        <span class="ab-prop-label">another project</span>
        <div style="display:flex;gap:8px;flex:1;flex-wrap:wrap;align-items:center">
          <button class="btn btn-secondary" id="pack-browse-btn" data-read-only-ok style="padding:6px 14px;font-size:13px">Browse…</button>
          <span style="font-size:12px;color:var(--color-neutral-700);font-family:var(--font-mono,monospace);word-break:break-all;flex:1;min-width:0">${escapeHtml(browseRoot || "")}</span>
          ${browseRoot ? `<button class="btn btn-secondary" id="pack-browse-clear" data-read-only-ok style="padding:6px 14px;font-size:13px">Back to this project</button>` : ""}
        </div>
      </div>
      <div class="ab-modal-actions">
        <button class="btn btn-primary" id="pack-import-btn" ${selected === null ? "disabled" : ""} style="padding:6px 14px">Import pack</button>
        <button class="btn btn-secondary" data-close data-read-only-ok style="padding:6px 14px">Cancel</button>
      </div>`;

    modal.querySelectorAll("[data-pack]").forEach(card => {
      card.addEventListener("click", () => { selected = Number(card.dataset.pack); render(); });
    });
    modal.querySelector("[data-close]").addEventListener("click", () => backdrop.remove());
    modal.querySelector("#pack-browse-btn").addEventListener("click", async () => {
      // A directory picker rather than a text field. The source is a path on
      // the machine running the backend, which a browser's own file dialog
      // cannot produce -- it hands over file content, not a location.
      const chosen = await pickFolder({
        title: "Browse for voice packs",
        hint: "Pick a project. Its voices folder is used automatically; pick a voices folder directly if this is a pre-project install.",
        start: browseRoot || null,
      });
      if (!chosen) return;
      // Accept either the project or its voices/ directly, so neither choice
      // is wrong.
      browseRoot = chosen.endsWith("/voices") ? chosen : `${chosen}/voices`;
      selected = null;
      render();
    });
    modal.querySelector("#pack-browse-clear")?.addEventListener("click", () => {
      browseRoot = ""; selected = null; render();
    });

    modal.querySelector("#pack-import-btn").addEventListener("click", async (ev) => {
      const pack = data.packs[selected];
      if (!pack) return;
      const btn = ev.currentTarget;
      btn.disabled = true;
      btn.textContent = "Importing…";
      try {
        const { job_id } = await api("/api/voices/packs/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ index, root: pack.root, book: pack.book, category: pack.category, name: pack.name }),
        });
        const payload = await attachNeutralVoiceJob(job_id);
        if (payload.status !== "failed") {
          backdrop.remove();
          // Both panels move: Step 3's "no clip" badge and Step 4's "0/16".
          // One import fills both, so refreshing only the panel the button
          // lives on would leave the other reporting a gap that is gone.
          //
          // loadCharacters() is first because the import writes the pack's seed
          // onto the character, and it NULLS both status sets rather than
          // refetching them -- so the two explicit loads after it are what
          // actually repopulates the cards, not a nicety.
          await loadCharacters();
          await loadNeutralVoices();
          await loadEmotionPackStatus();
        }
      } catch (e) {
        alert(`Import failed: ${e.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = "Import pack";
      }
    });
  }

  render();
}

// The per-voice dial and the description, by backend: Qwen designs from an
// instruct at a temperature, Breeze from its design text at a cfg (how hard the
// voice follows the description -- temperature is fixed per Breeze server).
function voiceDesignFields(status, meta) {
  const breeze = state.audioBackend === "breeze";
  return breeze
    ? { paramLabel: "cfg", paramKey: "cfg_scale", step: "0.1",
        paramValue: meta.cfg_scale ?? status.cfg_default ?? "", instructLabel: "design" }
    : { paramLabel: "temperature", paramKey: "temperature", step: "0.01",
        paramValue: meta.temperature ?? status.temperature_default ?? "", instructLabel: "instruct" };
}

function renderNeutralVoices() {
  const listEl = document.getElementById("neutral-voice-list");
  const player = document.getElementById("neutral-voice-player");
  listEl.innerHTML = "";

  // Supporting-cast characters (voice_mode="archetype") use a shared
  // generic-cast voice instead -- they never need an individually
  // generated neutral clip, so they're excluded from this list entirely
  // (not just visually de-emphasized), same for the "Generate all missing"
  // button below.
  const mainCastIndices = state.characters
    .map((c, i) => i)
    .filter(i => state.characters[i].voice_mode !== "archetype");
  const statuses = mainCastIndices.map(i => state.neutralVoiceStatuses?.[i]).filter(Boolean);
  const missingCount = statuses.filter(s => !s.exists).length;
  const generatedCount = statuses.filter(s => s.exists).length;
  document.getElementById("neutral-voice-count").textContent = mainCastIndices.length;

  const generateAllBtn = document.getElementById("neutral-generate-all-btn");
  generateAllBtn.disabled = missingCount === 0;
  generateAllBtn.title = missingCount === 0 ? "Every main-cast character already has a neutral clip" : "";

  const similarityBtn = document.getElementById("neutral-similarity-btn");
  similarityBtn.disabled = generatedCount < 2;
  similarityBtn.title = generatedCount < 2 ? "Generate at least two neutral clips first" : "";

  const thresholdInput = document.getElementById("neutral-similarity-threshold");
  if (thresholdInput.value === "") thresholdInput.value = SIMILARITY_THRESHOLD_DEFAULT;

  renderSimilarityWarning();

  const query = document.getElementById("neutral-voice-search").value.trim().toLowerCase();
  for (const index of narratorFirstOrder()) {
    const c = state.characters[index];
    if (c.voice_mode === "archetype") continue;
    if (!characterMatchesQuery(c, query)) continue;
    const status = state.neutralVoiceStatuses?.[index]
      || { exists: false, is_enriched: false, metadata: null, instruct_preview: null, reference_text_default: "", temperature_default: 0.72 };
    const meta = status.metadata || {};
    const fields = voiceDesignFields(status, meta);
    const breeze = state.audioBackend === "breeze";

    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = "flex-direction:column;align-items:stretch;gap:10px;cursor:default";

    const header = document.createElement("div");
    header.style.cssText = "display:flex;align-items:center;gap:8px";
    header.innerHTML = `
      <div style="font-weight:700;flex:1">${c.name}</div>
      <span class="tag ${status.exists ? "tag-accent-2" : "tag-warn"}">${status.exists ? "generated" : "no clip"}</span>
    `;

    const genBtn = document.createElement("button");
    genBtn.className = "btn btn-primary";
    genBtn.style.cssText = "padding:6px 14px;font-size:13px";
    genBtn.textContent = status.exists ? "Regenerate" : "Generate";
    if (!status.is_enriched) {
      genBtn.disabled = true;
      genBtn.title = breeze
        ? "No Breeze voice design yet -- run Enrich, or Extend to Breeze, on Step 2 (or write one in the design field below)"
        : "Enrich this character first (Step 2)";
    }
    header.appendChild(genBtn);

    const playBtn = document.createElement("button");
    playBtn.className = "btn btn-secondary";
    playBtn.style.cssText = "padding:6px 14px;font-size:13px";
    playBtn.textContent = "▶ Play";
    playBtn.dataset.readOnlyOk = "1";
    playBtn.disabled = !status.exists;
    playBtn.addEventListener("click", () => {
      player.src = `/api/voices/neutral/audio?character=${encodeURIComponent(c.name)}&t=${Date.now()}`;
      player.style.display = "block";
      player.play();
    });
    header.appendChild(playBtn);

    const uploadToggleBtn = document.createElement("button");
    uploadToggleBtn.className = "btn btn-secondary";
    uploadToggleBtn.style.cssText = "padding:6px 14px;font-size:13px";
    uploadToggleBtn.textContent = "Upload";
    uploadToggleBtn.title = "Use an existing audio file (a recording, or a clip already processed elsewhere) as this character's neutral voice instead of generating one";
    header.appendChild(uploadToggleBtn);

    const importBtn = document.createElement("button");
    importBtn.className = "btn btn-secondary";
    importBtn.style.cssText = "padding:6px 14px;font-size:13px";
    importBtn.textContent = "Import pack";
    importBtn.title = breeze
      ? "Adopt a finished Breeze voice -- the anchor clip and its transcript -- from this project or another one, instead of designing it again"
      : "Adopt a finished voice pack -- neutral clip and all 16 emotions -- from this project or another one, instead of generating it again";
    importBtn.addEventListener("click", (ev) => { ev.stopPropagation(); showImportPackModal(index, c.name); });
    header.appendChild(importBtn);

    const chevron = document.createElement("span");
    chevron.textContent = "▾";
    chevron.style.cssText = "font-weight:700;color:var(--color-accent-700);cursor:pointer";
    header.appendChild(chevron);
    card.appendChild(header);

    const body = document.createElement("div");
    body.style.cssText = "display:none;flex-direction:column;gap:8px;padding-top:8px;border-top:1px solid var(--color-divider)";
    body.innerHTML = `
      <div class="ab-edit-row"><span class="ab-prop-label">text</span><textarea class="input" data-field="text" style="min-height:70px"></textarea></div>
      <div class="ab-edit-row"><span class="ab-prop-label">seed</span><input class="input" type="number" data-field="seed"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">${fields.paramLabel}</span><input class="input" type="number" step="${fields.step}" data-field="param"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">${fields.instructLabel}</span><textarea class="input" data-field="instruct" style="min-height:56px"></textarea></div>
      <div class="ab-seed-warning" style="display:none;color:var(--color-accent-700);font-size:12px"></div>
      <div class="ab-upload-row" style="border-top:1px solid var(--color-divider);padding-top:8px;margin-top:4px">
        <div class="ab-edit-row"><span class="ab-prop-label">upload clip</span>
          <div style="display:flex;gap:8px;align-items:center;flex:1;flex-wrap:wrap">
            <input type="file" accept="audio/*" data-field="upload-file" style="flex:1;min-width:200px">
            <button class="btn btn-secondary" data-upload-btn style="padding:6px 14px;font-size:13px;white-space:nowrap">Upload &amp; use</button>
          </div>
        </div>
        <div style="font-size:12px;color:var(--color-neutral-700);margin-top:4px">Uses the "text" field above as the clip's exact transcript -- required, cloning conditions on it. Overwrites any existing neutral clip for this character.</div>
      </div>
    `;
    body.querySelector('[data-field="text"]').value = meta.text ?? status.reference_text_default;
    const seedInput = body.querySelector('[data-field="seed"]');
    seedInput.value = meta.seed ?? "";
    seedInput.placeholder = "auto-assigned on generate";
    body.querySelector('[data-field="param"]').value = fields.paramValue;
    const instructField = body.querySelector('[data-field="instruct"]');
    instructField.value = meta.instruct ?? status.instruct_preview ?? "";
    if (!status.is_enriched) instructField.placeholder = breeze
      ? "no Breeze design yet -- run Enrich or Extend to Breeze on Step 2, or write one by hand"
      : "not enriched yet -- enrich this character first, or write one by hand";
    // Breeze: a hand-written description is enough to design from. (Qwen's
    // generation also needs the enrichment fields themselves.)
    if (breeze) instructField.addEventListener("input", () => {
      if (!status.is_enriched) genBtn.disabled = !instructField.value.trim();
    });
    card.appendChild(body);

    header.addEventListener("click", (ev) => {
      if (ev.target === genBtn || ev.target === playBtn || ev.target === uploadToggleBtn || ev.target === importBtn) return;
      body.style.display = body.style.display === "none" ? "flex" : "none";
    });
    uploadToggleBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      body.style.display = "flex";
      body.querySelector(".ab-upload-row").scrollIntoView({ behavior: "smooth", block: "nearest" });
    });

    // Seed-collision warning -- purely client-side (state.characters already
    // has every character's voice_seed), non-blocking. seed-vc's downstream
    // identity conversion can still tell two same-seed characters apart, so
    // this is informational, not a hard stop -- the user can proceed anyway.
    const warnEl = body.querySelector(".ab-seed-warning");
    function checkSeedCollision() {
      const val = seedInput.value ? Number(seedInput.value) : null;
      if (val === null) {
        warnEl.style.display = "none";
        return;
      }
      // The backend's own seed: a Breeze voice's is breeze.seed, not voice_seed.
      const seedOf = o => breeze ? o.breeze?.seed : o.voice_seed;
      const collisions = state.characters.filter((other, j) => j !== index && seedOf(other) === val);
      if (collisions.length) {
        warnEl.textContent = `⚠ Seed ${val} is also used by ${collisions.map(o => o.name).join(", ")}. You can proceed anyway.`;
        warnEl.style.display = "block";
      } else {
        warnEl.style.display = "none";
      }
    }
    seedInput.addEventListener("input", checkSeedCollision);
    checkSeedCollision();

    genBtn.addEventListener("click", async () => {
      genBtn.disabled = true;
      const originalLabel = genBtn.textContent;
      genBtn.textContent = "Generating…";
      try {
        const textVal = body.querySelector('[data-field="text"]').value;
        const seedVal = seedInput.value;
        const paramVal = body.querySelector('[data-field="param"]').value;
        const instructVal = instructField.value;
        const { job_id } = await api("/api/voices/neutral/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            index,
            text: textVal || undefined,
            seed: seedVal !== "" ? Number(seedVal) : undefined,
            [fields.paramKey]: paramVal !== "" ? Number(paramVal) : undefined,
            instruct: instructVal || undefined,
          }),
        });
        await attachNeutralVoiceJob(job_id);
        await loadCharacters();   // voice_seed may have just been persisted
        state.similarityResult = null;  // a changed clip can change any pair's score
        await loadNeutralVoices();
      } catch (e) {
        alert(`Generate failed: ${e.message}`);
        genBtn.disabled = false;
        genBtn.textContent = originalLabel;
      }
    });

    const uploadFileInput = body.querySelector('[data-field="upload-file"]');
    const uploadBtn = body.querySelector("[data-upload-btn]");
    uploadBtn.addEventListener("click", async () => {
      if (!uploadFileInput.files.length) {
        alert("Choose an audio file first.");
        return;
      }
      const refText = body.querySelector('[data-field="text"]').value.trim();
      if (!refText) {
        alert("The \"text\" field above is required for an upload -- it must be the clip's exact transcript.");
        return;
      }
      uploadBtn.disabled = true;
      const originalLabel = uploadBtn.textContent;
      uploadBtn.textContent = "Uploading…";
      try {
        const formData = new FormData();
        formData.append("index", index);
        formData.append("reference_text", refText);
        if (seedInput.value !== "") formData.append("seed", seedInput.value);
        formData.append("file", uploadFileInput.files[0]);
        const { job_id } = await api("/api/voices/neutral/upload", { method: "POST", body: formData });
        await attachNeutralVoiceJob(job_id);
        await loadCharacters();
        state.similarityResult = null;
        await loadNeutralVoices();
      } catch (e) {
        alert(`Upload failed: ${e.message}`);
      } finally {
        uploadBtn.disabled = false;
        uploadBtn.textContent = originalLabel;
      }
    });

    listEl.appendChild(card);
  }
}

document.getElementById("neutral-voice-list-toggle").addEventListener("click", () => {
  document.getElementById("neutral-voice-list").classList.toggle("collapsed");
});

document.getElementById("neutral-voice-search").addEventListener("input", (ev) => {
  if (ev.target.value.trim()) document.getElementById("neutral-voice-list").classList.remove("collapsed");
  renderNeutralVoices();
});

document.getElementById("neutral-generate-all-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = "Generating…";
  try {
    const { job_id } = await api("/api/voices/neutral/generate-all", { method: "POST" });
    await attachNeutralVoiceJob(job_id);
    await loadCharacters();
    state.similarityResult = null;
    await loadNeutralVoices();
  } catch (e) {
    alert(`Batch generation failed: ${e.message}`);
  } finally {
    btn.textContent = originalLabel;
    // disabled state itself gets recomputed by the loadNeutralVoices() render above
  }
});

document.getElementById("neutral-similarity-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  const thresholdInput = document.getElementById("neutral-similarity-threshold");
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = "Checking…";
  try {
    const threshold = thresholdInput.value !== "" ? Number(thresholdInput.value) : undefined;
    const result = await api("/api/voices/neutral/similarity", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ threshold }),
    });
    state.similarityResult = result;
    renderSimilarityWarning();
  } catch (e) {
    alert(`Similarity check failed: ${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = originalLabel;
  }
});

function renderSimilarityWarning() {
  const warningEl = document.getElementById("neutral-similarity-warning");
  const result = state.similarityResult;
  if (!result) {
    warningEl.style.display = "none";
    warningEl.onclick = null;
    return;
  }
  if (result.flagged.length === 0) {
    warningEl.style.display = "block";
    warningEl.style.cursor = "default";
    warningEl.style.background = "var(--color-accent-2-100)";
    warningEl.style.borderColor = "var(--color-accent-2)";
    warningEl.textContent = `Check OK, no similar voices found (threshold ${result.threshold.toFixed(2)}, ${result.checked.length} clip(s) compared)`;
    warningEl.onclick = null;
    return;
  }
  warningEl.style.display = "block";
  warningEl.style.cursor = "pointer";
  warningEl.style.background = "var(--color-accent-100)";
  warningEl.style.borderColor = "var(--color-accent-500)";
  warningEl.textContent =
    `⚠ ${result.flagged.length} voice pair(s) at or above ${result.threshold.toFixed(2)} similarity -- click to view`;
  warningEl.onclick = () => openSimilarityModal(result);
}

function openSimilarityModal(result) {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  backdrop.appendChild(modal);

  function closeModal() {
    backdrop.remove();
    document.removeEventListener("keydown", onKeydown);
  }
  function onKeydown(ev) {
    if (ev.key === "Escape") closeModal();
  }
  document.addEventListener("keydown", onKeydown);
  backdrop.addEventListener("click", (ev) => {
    if (ev.target === backdrop) closeModal();
  });

  const rowsHtml = result.flagged.map(p => `
    <div class="ab-diff-row">
      <div class="ab-diff-label">${p.a} / ${p.b}</div>
      <div class="ab-diff-auto">similarity ${p.score.toFixed(3)}</div>
    </div>
  `).join("");

  modal.innerHTML = `
    <div class="ab-modal-title">${result.flagged.length} similar voice pair(s) -- threshold ${result.threshold.toFixed(2)}</div>
    <div class="ab-modal-sub">These characters' neutral clips scored at or above the same-speaker threshold in CAMPPlus
      speaker-embedding space (the encoder seed-vc itself uses for identity) -- they risk sounding like the same person
      downstream. Worst pairs first.</div>
    <div style="display:flex;flex-direction:column;gap:var(--space-3)">${rowsHtml}</div>
  `;

  const actions = document.createElement("div");
  actions.className = "ab-modal-actions";
  const closeBtn = document.createElement("button");
  closeBtn.className = "btn btn-secondary";
  closeBtn.textContent = "Close";
  closeBtn.dataset.readOnlyOk = "1";
  closeBtn.onclick = closeModal;
  actions.appendChild(closeBtn);
  modal.appendChild(actions);

  document.body.appendChild(backdrop);
}

// -- Step 3: generic emotion pool (shared, project-wide) ------------------------------------------------------------

async function loadEmotionPool() {
  const { clips } = await api("/api/voices/pool/clips");
  state.poolClips = clips;
  state.poolLoaded = true;
  renderEmotionPool();
}

function renderEmotionPool() {
  const listEl = document.getElementById("pool-clip-list");
  const player = document.getElementById("pool-clip-player");
  listEl.innerHTML = "";

  const clips = state.poolClips || [];
  const missingCount = clips.filter(c => !c.exists).length;
  document.getElementById("pool-clip-count").textContent = clips.length;
  const generateAllBtn = document.getElementById("pool-generate-all-btn");
  generateAllBtn.disabled = missingCount === 0;
  generateAllBtn.title = missingCount === 0 ? "Every pool clip already exists" : "";

  let lastIdentity = null;
  for (const clip of clips) {
    if (clip.identity !== lastIdentity) {
      lastIdentity = clip.identity;
      const groupHeader = document.createElement("div");
      groupHeader.className = "card-kicker";
      groupHeader.style.cssText = "margin-top:var(--space-2)";
      groupHeader.textContent = clip.identity;
      listEl.appendChild(groupHeader);
    }

    const meta = clip.metadata || {};
    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = "flex-direction:column;align-items:stretch;gap:10px;cursor:default";

    const header = document.createElement("div");
    header.style.cssText = "display:flex;align-items:center;gap:8px";
    header.innerHTML = `
      <div style="font-weight:700;flex:1">${clip.emotion}</div>
      <span class="tag ${clip.exists ? "tag-accent-2" : "tag-warn"}">${clip.exists ? "generated" : "no clip"}</span>
    `;

    const genBtn = document.createElement("button");
    genBtn.className = "btn btn-primary";
    genBtn.style.cssText = "padding:6px 14px;font-size:13px";
    genBtn.textContent = clip.exists ? "Regenerate" : "Generate";
    header.appendChild(genBtn);

    const playBtn = document.createElement("button");
    playBtn.className = "btn btn-secondary";
    playBtn.style.cssText = "padding:6px 14px;font-size:13px";
    playBtn.textContent = "▶ Play";
    playBtn.dataset.readOnlyOk = "1";
    playBtn.disabled = !clip.exists;
    playBtn.addEventListener("click", () => {
      player.src = `/api/voices/pool/audio?identity=${encodeURIComponent(clip.identity)}&emotion=${encodeURIComponent(clip.emotion)}&t=${Date.now()}`;
      player.style.display = "block";
      player.play();
    });
    header.appendChild(playBtn);

    const chevron = document.createElement("span");
    chevron.textContent = "▾";
    chevron.style.cssText = "font-weight:700;color:var(--color-accent-700);cursor:pointer";
    header.appendChild(chevron);
    card.appendChild(header);

    const body = document.createElement("div");
    body.style.cssText = "display:none;flex-direction:column;gap:8px;padding-top:8px;border-top:1px solid var(--color-divider)";
    body.innerHTML = `
      <div class="ab-edit-row"><span class="ab-prop-label">text</span><textarea class="input" data-field="text" style="min-height:70px"></textarea></div>
      <div class="ab-edit-row"><span class="ab-prop-label">seed</span><input class="input" type="number" data-field="seed"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">temperature</span><input class="input" type="number" step="0.01" data-field="temperature"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">instruct</span><textarea class="input" data-field="instruct" style="min-height:56px"></textarea></div>
    `;
    body.querySelector('[data-field="text"]').value = meta.text ?? clip.reference_text_default;
    body.querySelector('[data-field="seed"]').value = meta.seed ?? clip.seed_default;
    body.querySelector('[data-field="temperature"]').value = meta.temperature ?? clip.temperature_default;
    const instructField = body.querySelector('[data-field="instruct"]');
    instructField.value = meta.instruct ?? clip.instruct_preview ?? "";
    card.appendChild(body);

    header.addEventListener("click", (ev) => {
      if (ev.target === genBtn || ev.target === playBtn) return;
      body.style.display = body.style.display === "none" ? "flex" : "none";
    });

    genBtn.addEventListener("click", async () => {
      genBtn.disabled = true;
      const originalLabel = genBtn.textContent;
      genBtn.textContent = "Generating…";
      try {
        const textVal = body.querySelector('[data-field="text"]').value;
        const seedVal = body.querySelector('[data-field="seed"]').value;
        const tempVal = body.querySelector('[data-field="temperature"]').value;
        const instructVal = instructField.value;
        const { job_id } = await api("/api/voices/pool/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            identity: clip.identity, emotion: clip.emotion,
            text: textVal || undefined,
            seed: seedVal !== "" ? Number(seedVal) : undefined,
            temperature: tempVal !== "" ? Number(tempVal) : undefined,
            instruct: instructVal || undefined,
          }),
        });
        await attachNeutralVoiceJob(job_id);
        state.poolLoaded = false;
        await loadEmotionPool();
      } catch (e) {
        alert(`Generate failed: ${e.message}`);
        genBtn.disabled = false;
        genBtn.textContent = originalLabel;
      }
    });

    listEl.appendChild(card);
  }
}

document.getElementById("pool-clip-list-toggle").addEventListener("click", () => {
  document.getElementById("pool-clip-list").classList.toggle("collapsed");
});

document.getElementById("pool-generate-all-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = "Generating…";
  try {
    const { job_id } = await api("/api/voices/pool/generate-all", { method: "POST" });
    await attachNeutralVoiceJob(job_id);
    state.poolLoaded = false;
    await loadEmotionPool();
  } catch (e) {
    alert(`Batch generation failed: ${e.message}`);
  } finally {
    btn.textContent = originalLabel;
  }
});

// -- Step 3: generic archetype pool (shared, project-wide, narration-ready) ------------------------------------------------------------

async function loadArchetypePool() {
  const { archetypes } = await api("/api/voices/archetypes/status");
  state.archetypes = archetypes;
  state.archetypePoolLoaded = true;
  renderArchetypePool();
}

function renderArchetypePool() {
  const listEl = document.getElementById("archetype-list");
  const player = document.getElementById("archetype-player");
  listEl.innerHTML = "";

  const archetypes = state.archetypes || [];
  document.getElementById("archetype-count").textContent = archetypes.length;

  const neutralMissing = archetypes.filter(a => !a.neutral.exists).length;
  const neutralBtn = document.getElementById("archetype-neutral-generate-all-btn");
  neutralBtn.disabled = neutralMissing === 0;
  neutralBtn.title = neutralMissing === 0 ? "Every archetype already has a neutral clip" : "";

  // Breeze voices have no emotion pack (emotion_pack is null).
  const packMissing = archetypes.filter(a => a.emotion_pack && a.emotion_pack.count < a.emotion_pack.total).length;
  const packBtn = document.getElementById("archetype-pack-generate-all-btn");
  packBtn.disabled = packMissing === 0;
  packBtn.title = packMissing === 0 ? "Every archetype already has a full emotion pack" : "";

  for (const a of archetypes) {
    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = "flex-direction:column;align-items:stretch;gap:10px;cursor:default";

    const header = document.createElement("div");
    header.style.cssText = "display:flex;align-items:center;gap:8px;flex-wrap:wrap;cursor:pointer";
    header.innerHTML = `
      <div style="font-weight:700;flex:1">${a.name}</div>
      <span class="tag tag-neutral">${a.sex} / ${a.age_bucket}</span>
      <span class="tag ${a.neutral.exists ? "tag-accent-2" : "tag-warn"}">neutral: ${a.neutral.exists ? "generated" : "no clip"}</span>
      ${a.emotion_pack ? `<span class="tag ${a.emotion_pack.count === a.emotion_pack.total ? "tag-accent-2" : "tag-warn"}">pack: ${a.emotion_pack.count}/${a.emotion_pack.total}</span>` : ""}
    `;

    // Always present (not conditional on having pack clips) -- the seed
    // field needs to exist even for an archetype with no clips generated
    // yet, and this is also where a manually-typed seed override lives.
    // text/temperature/instruct mirror the main-cast neutral-voice card's
    // same fields exactly (renderNeutralVoices above) -- added so an
    // archetype stuck on the acoustic gate can be poked at manually the
    // same way a real character already can, instead of only ever
    // resolving seed+the computed default instruct.
    const meta = a.neutral.metadata || {};
    const fields = voiceDesignFields(a.neutral, meta);
    const body = document.createElement("div");
    body.style.cssText = "display:none;flex-direction:column;gap:8px;padding-top:8px;border-top:1px solid var(--color-divider)";
    body.innerHTML = `
      <div class="ab-edit-row"><span class="ab-prop-label">text</span><textarea class="input" data-field="text" style="min-height:70px"></textarea></div>
      <div class="ab-edit-row"><span class="ab-prop-label">seed</span><input class="input" type="number" data-field="seed" style="max-width:160px"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">${fields.paramLabel}</span><input class="input" type="number" step="${fields.step}" data-field="param" style="max-width:160px"></div>
      <div class="ab-edit-row"><span class="ab-prop-label">${fields.instructLabel}</span><textarea class="input" data-field="instruct" style="min-height:56px"></textarea></div>
      <div style="font-size:12px;color:var(--color-neutral-700)">Leave seed blank on Regenerate to draw a fresh random seed automatically; enter a specific value to pin one instead.</div>
      <div class="ab-emotion-clips" style="display:flex;flex-wrap:wrap;gap:6px"></div>
    `;
    body.querySelector('[data-field="text"]').value = meta.text ?? a.neutral.reference_text_default ?? "";
    const seedInput = body.querySelector('[data-field="seed"]');
    seedInput.value = a.voice_seed ?? "";
    seedInput.placeholder = "random on regenerate";
    body.querySelector('[data-field="param"]').value = fields.paramValue;
    const instructField = body.querySelector('[data-field="instruct"]');
    instructField.value = meta.instruct ?? a.neutral.instruct_preview ?? "";
    const clipsContainer = body.querySelector(".ab-emotion-clips");
    for (const clip of a.emotion_pack?.clips || []) {
      if (!clip.exists) continue;
      const clipBtn = document.createElement("button");
      clipBtn.className = "btn btn-secondary";
      clipBtn.style.cssText = "padding:4px 10px;font-size:12px";
      clipBtn.textContent = `▶ ${clip.emotion}`;
      clipBtn.dataset.readOnlyOk = "1";
      clipBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        player.src = `/api/voice-samples/audio?character=${encodeURIComponent(a.name)}&emotion=${encodeURIComponent(clip.emotion)}&t=${Date.now()}`;
        player.style.display = "block";
        player.play();
      });
      clipsContainer.appendChild(clipBtn);
    }

    const neutralGenBtn = document.createElement("button");
    neutralGenBtn.className = "btn btn-secondary";
    neutralGenBtn.style.cssText = "padding:6px 12px;font-size:13px";
    neutralGenBtn.textContent = a.neutral.exists ? "Regen neutral" : "Gen neutral";
    neutralGenBtn.title = a.neutral.exists
      ? "Regenerating draws a fresh random seed by default -- generation is deterministic, so reusing the same seed can never fix a wrong-sounding voice. Enter a specific seed below to override instead."
      : "";
    neutralGenBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      neutralGenBtn.disabled = true;
      try {
        const seedVal = seedInput.value.trim();
        const textVal = body.querySelector('[data-field="text"]').value;
        const paramVal = body.querySelector('[data-field="param"]').value;
        const instructVal = instructField.value;
        const { job_id } = await api("/api/voices/archetypes/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: a.name, stage: "neutral",
            seed: seedVal !== "" ? Number(seedVal) : undefined,
            text: textVal || undefined,
            [fields.paramKey]: paramVal !== "" ? Number(paramVal) : undefined,
            instruct: instructVal || undefined,
          }),
        });
        await attachNeutralVoiceJob(job_id);
        state.archetypePoolLoaded = false;
        await loadArchetypePool();
      } catch (e) {
        alert(`Generate failed: ${e.message}`);
        neutralGenBtn.disabled = false;
      }
    });
    header.appendChild(neutralGenBtn);

    const packGenBtn = document.createElement("button");
    packGenBtn.className = "btn btn-primary";
    packGenBtn.style.cssText = "padding:6px 12px;font-size:13px";
    packGenBtn.hidden = !a.emotion_pack;     // Breeze: no packs
    packGenBtn.textContent = a.emotion_pack?.count > 0 ? "Regen pack" : "Gen pack";
    packGenBtn.disabled = !a.neutral.exists;
    packGenBtn.title = a.neutral.exists ? "" : "Generate the neutral voice first";
    packGenBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      packGenBtn.disabled = true;
      try {
        const { job_id } = await api("/api/voices/archetypes/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: a.name, stage: "emotion_pack" }),
        });
        await attachNeutralVoiceJob(job_id);
        state.archetypePoolLoaded = false;
        await loadArchetypePool();
      } catch (e) {
        alert(`Generate failed: ${e.message}`);
        packGenBtn.disabled = false;
      }
    });
    header.appendChild(packGenBtn);

    const playBtn = document.createElement("button");
    playBtn.className = "btn btn-secondary";
    playBtn.style.cssText = "padding:6px 12px;font-size:13px";
    playBtn.textContent = "▶ neutral";
    playBtn.dataset.readOnlyOk = "1";
    playBtn.disabled = !a.neutral.exists;
    playBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      player.src = `/api/voices/neutral/audio?character=${encodeURIComponent(a.name)}&t=${Date.now()}`;
      player.style.display = "block";
      player.play();
    });
    header.appendChild(playBtn);

    card.appendChild(header);
    card.appendChild(body);
    header.addEventListener("click", (ev) => {
      if (ev.target === neutralGenBtn || ev.target === packGenBtn || ev.target === playBtn) return;
      body.style.display = body.style.display === "none" ? "flex" : "none";
    });

    listEl.appendChild(card);
  }
}

document.getElementById("archetype-list-toggle").addEventListener("click", () => {
  document.getElementById("archetype-list").classList.toggle("collapsed");
});

document.getElementById("archetype-neutral-generate-all-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = "Generating…";
  try {
    const { job_id } = await api("/api/voices/archetypes/generate-all", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stage: "neutral" }),
    });
    await attachNeutralVoiceJob(job_id);
    state.archetypePoolLoaded = false;
    await loadArchetypePool();
  } catch (e) {
    alert(`Batch generation failed: ${e.message}`);
  } finally {
    btn.textContent = originalLabel;
  }
});

document.getElementById("archetype-pack-generate-all-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = "Generating…";
  try {
    const { job_id } = await api("/api/voices/archetypes/generate-all", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stage: "emotion_pack" }),
    });
    await attachNeutralVoiceJob(job_id);
    state.archetypePoolLoaded = false;
    await loadArchetypePool();
  } catch (e) {
    alert(`Batch generation failed: ${e.message}`);
  } finally {
    btn.textContent = originalLabel;
  }
});

// -- folder picker -------------------------------------------------------------
// Replaces the typed-path prompts. A browser's own file dialog cannot help
// here: it returns file CONTENT, not a path the server can read, and these
// pickers exist to name a directory on the machine running the backend. So
// the server lists directories (GET /api/browse, allowlist-gated, names only)
// and this walks them.
//
// Resolves to a { root, book } pair -- the shape every voice import wants --
// or null if cancelled. Since a project keeps its clips in <project>/voices/,
// picking the project itself is the common case and is what "Use this folder"
// does; the two-level form is still reachable by walking into voices/.

function pickFolder({ title, hint, start = null, chooseLabel = "Use this folder" }) {
  return new Promise((resolve) => {
    const backdrop = document.createElement("div");
    backdrop.className = "ab-modal-backdrop";
    const modal = document.createElement("div");
    modal.className = "ab-modal";
    modal.style.maxWidth = "640px";
    modal.innerHTML = `
      <div style="font-weight:700;font-size:16px">${title}</div>
      <div style="font-size:13px;color:var(--color-neutral-700);margin-top:4px">${hint || ""}</div>
      <div id="fp-roots" style="margin-top:var(--space-3);display:flex;gap:6px;flex-wrap:wrap"></div>
      <div id="fp-crumb" style="margin-top:var(--space-2);font-family:var(--font-mono,monospace);font-size:12px;word-break:break-all;color:var(--color-neutral-700)"></div>
      <div id="fp-list" style="margin-top:var(--space-2);max-height:320px;overflow:auto;border:1px solid var(--color-neutral-200);border-radius:6px"></div>
      <div id="fp-error" style="margin-top:8px;font-size:13px;color:var(--color-warn,#c76a00)"></div>
      <div style="margin-top:var(--space-4);display:flex;gap:8px;justify-content:flex-end">
        <button class="btn btn-secondary" id="fp-cancel">Cancel</button>
        <button class="btn btn-primary" id="fp-choose">${chooseLabel}</button>
      </div>`;
    backdrop.appendChild(modal);
    document.body.appendChild(backdrop);

    let current = null;
    const close = (value) => { backdrop.remove(); resolve(value); };

    async function show(path) {
      const err = modal.querySelector("#fp-error");
      err.textContent = "";
      let data;
      try {
        data = await api(`/api/browse${path ? `?path=${encodeURIComponent(path)}` : ""}`);
      } catch (e) {
        err.textContent = e.message;
        return;
      }
      current = data.path;
      modal.querySelector("#fp-crumb").textContent = data.path;
      // Shortcuts to the places worth starting from. The endpoint has always
      // sent these; without them a picker that opens at the projects root can
      // only ever go deeper, which is a dead end for anyone keeping a project
      // somewhere else on their disk.
      const rootsEl = modal.querySelector("#fp-roots");
      rootsEl.replaceChildren();
      for (const root of data.roots || []) {
        const chip = document.createElement("button");
        chip.className = "btn btn-secondary";
        chip.style.cssText = "padding:2px 8px;font-size:11px";
        chip.textContent = root === "/" ? "/" : root.split("/").filter(Boolean).pop();
        chip.title = root;
        chip.addEventListener("click", () => show(root));
        rootsEl.appendChild(chip);
      }
      const rows = [];
      if (data.parent) {
        rows.push(`<div class="fp-row" data-path="${data.parent}" style="padding:8px 12px;cursor:pointer;border-bottom:1px solid var(--color-neutral-200)">../</div>`);
      }
      for (const e of data.entries) {
        // A project is what these pickers are usually looking for, so say so
        // rather than making someone recognise it by name.
        const tag = e.is_project ? ` <span class="tag tag-neutral" style="font-size:11px">project</span>` : "";
        rows.push(`<div class="fp-row" data-path="${escapeHtml(e.path)}" style="padding:8px 12px;cursor:pointer;border-bottom:1px solid var(--color-neutral-200)">${escapeHtml(e.name)}/${tag}</div>`);
      }
      if (!data.entries.length && !data.parent) {
        rows.push(`<div style="padding:12px;font-size:13px;color:var(--color-neutral-700)">Nothing to open here.</div>`);
      }
      const list = modal.querySelector("#fp-list");
      list.innerHTML = rows.join("");
      list.querySelectorAll(".fp-row").forEach((row) => {
        row.addEventListener("click", () => show(row.dataset.path));
      });
    }

    modal.querySelector("#fp-cancel").addEventListener("click", () => close(null));
    modal.querySelector("#fp-choose").addEventListener("click", () => close(current));
    backdrop.addEventListener("click", (e) => { if (e.target === backdrop) close(null); });
    show(start);
  });
}

// A voice import addresses a source as (voices root, book folder). The picker
// hands back one folder, so the server resolves the pair -- see
// /api/voices/pool-source. Deliberately NOT worked out here: the first
// version split the path in JavaScript, landed one level above the voices
// root, and the import then reported success having copied nothing.
async function pickVoiceSource(title, needs) {
  const chosen = await pickFolder({
    title,
    hint: "Pick the project to copy from. Its voices folder is found automatically.",
  });
  if (!chosen) return null;

  let info;
  try {
    info = await api(`/api/voices/pool-source?path=${encodeURIComponent(chosen)}`);
  } catch (e) {
    alert(e.message);
    return null;
  }

  // Say what is actually there before copying it, and refuse a source that
  // does not hold what this button imports rather than starting a job that
  // can only come back empty.
  const usable = info.books.filter(b => !needs || needs.some(c => (b.counts[c] || 0) > 0));
  if (!usable.length) {
    alert(`Nothing to import from ${chosen}.\n\n` +
          info.books.map(b => `${b.book}: ${Object.entries(b.counts).map(([k, v]) => `${v} ${k}`).join(", ") || "no shared pool"}`).join("\n"));
    return null;
  }
  let book = usable[0];
  if (usable.length > 1) {
    const which = await askText(`That folder holds more than one book:\n\n${usable.map(b => b.book).join("\n")}\n\nWhich one?`, usable[0].book);
    if (!which) return null;
    book = usable.find(b => b.book === which);
    if (!book) { alert(`${which} is not one of them.`); return null; }
  }
  const summary = Object.entries(book.counts)
    .filter(([c]) => !needs || needs.includes(c))
    .map(([c, n]) => `${n} ${c.replace("_", " ")}`).join(" and ");
  if (!confirm(`Copy ${summary} from ${book.book}?`)) return null;
  return { root: info.root, book: book.book };
}

// Nothing awaits an event listener's promise, so a throw inside an async one
// is swallowed and the click simply does nothing. Every async handler that
// can fail should hand its promise here instead of dropping it.
function reportFailure(promise) {
  return promise.catch((e) => {
    console.error(e);
    alert(`That didn't work: ${e.message}`);
  });
}

async function runPoolImport(ev, { categories, title, onDone, progressWrap, progress, summary }) {
  // Captured BEFORE the first await. `currentTarget` is only set while the
  // event is being dispatched -- the moment a handler yields, the browser
  // resets it to null. Reading it after picking a folder threw
  // "Cannot read properties of null", and because nothing awaits a listener's
  // promise the rejection went nowhere: the dialog appeared, OK did nothing,
  // and no error was shown. The prompt() this replaced was synchronous, which
  // is why the same line was safe there.
  const btn = ev.currentTarget;
  const originalLabel = btn.textContent;

  const source = await pickVoiceSource(title, categories);
  if (!source) return;
  btn.disabled = true;
  btn.textContent = "Importing…";

  const summaryEl = document.getElementById(summary);
  summaryEl.innerHTML = `<div class="ab-summary">Starting…</div>`;
  try {
    const { job_id } = await api("/api/voices/archetypes/import-pool", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ root: source.root, book: source.book, categories }),
    });
    // runJob, not attachNeutralVoiceJob: that one only writes to the bottom
    // console, which is collapsed by default. A 13-archetype pool is 208
    // registrations -- one HTTP round trip each -- so with no visible
    // progress the page looks hung, and the only way to tell it was working
    // was to hard-reload and watch packs appear.
    await new Promise((resolve) => runJob(job_id, {
      progressWrapEl: document.getElementById(progressWrap),
      progressEl: document.getElementById(progress),
      summaryEl,
      onEvent: (event) => {
        // runJob sends `message` to the bottom console, which is collapsed by
        // default -- so the line that says WHICH clip is being registered has
        // to be surfaced here or the card shows only a moving bar.
        if (event.message) {
          summaryEl.innerHTML = `<div class="ab-summary">${escapeHtml(event.message)}</div>`;
        }
        // Fill the panel in as packs land, rather than leaving it empty
        // until the whole pool finishes.
        if (event.imported_pack) refreshAfterImport(event.imported_pack.category);
      },
      onDone: async (payload) => {
        if (payload.status !== "failed") {
          const imported = payload.result?.imported?.length || 0;
          const failed = payload.result?.failed?.length || 0;
          // "Finished" having copied nothing is the failure this path was
          // rebuilt around, so a zero has to be as visible as an error.
          summaryEl.innerHTML = `<div class="ab-summary">${
            failed ? `\u26a0\ufe0f Imported ${imported} pack(s); ${failed} failed -- see the console.`
                   : `\u2705 Imported ${imported} pack(s).`}</div>`;
          await onDone();
        }
        resolve();
      },
    }));
  } catch (e) {
    summaryEl.innerHTML = `<div class="ab-summary">Failed: ${escapeHtml(e.message)}</div>`;
    throw e;
  } finally {
    btn.disabled = false;
    btn.textContent = originalLabel;
  }
}

// Both pools live in the same folder tree, and an archetype import writes to
// both -- so refresh whichever panel the pack landed in, throttled because a
// pool emits one of these per pack.
let _importRefreshAt = 0;
function refreshAfterImport(category) {
  const now = Date.now();
  if (now - _importRefreshAt < 1500) return;
  _importRefreshAt = now;
  if (category === "emotion_references") {
    state.poolLoaded = false;
    loadEmotionPool();
  } else {
    state.archetypePoolLoaded = false;
    loadArchetypePool();
  }
}

document.getElementById("pool-import-btn").addEventListener("click", (ev) =>
  // Emotion references only. A book that just wants the conversion sources
  // should not also inherit 13 archetype voices it may tier differently.
  reportFailure(runPoolImport(ev, {
    categories: ["emotion_references"],
    title: "Import the generic emotion pool",
    progressWrap: "pool-import-progress-wrap",
    progress: "pool-import-progress",
    summary: "pool-import-summary",
    onDone: async () => { state.poolLoaded = false; await loadEmotionPool(); },
  })));

document.getElementById("archetype-import-pool-btn").addEventListener("click", (ev) =>
  // The book-level counterpart to a character's "Import pack". Archetypes are
  // duplicated per book by an explicit earlier decision (see voice_paths.py),
  // so a second book in a series otherwise regenerates all 13 archetype voices
  // and both shared emotion-reference sets from scratch. Takes both halves;
  // the emotion-pool button above takes only its own.
  reportFailure(runPoolImport(ev, {
    categories: null,
    title: "Import the archetype pool",
    progressWrap: "archetype-import-progress-wrap",
    progress: "archetype-import-progress",
    summary: "archetype-import-summary",
    // An archetype import brings the emotion references too, so both panels
    // are stale at the end, not just this one.
    onDone: async () => {
      state.archetypePoolLoaded = false;
      state.poolLoaded = false;
      await loadArchetypePool();
      await loadEmotionPool();
    },
  })));


// -- Cast tiering (main vs. supporting cast) ------------------------------------------------------------

async function computeLineCounts() {
  const btn = document.getElementById("tally-lines-btn");
  btn.disabled = true;
  try {
    const result = await api("/api/characters/line-counts");
    state.lineCounts = result.counts;
    state.charCounts = result.chars || {};
    state.chapterCounts = result.chapters || {};
    const chunking = result.chunking || { complete: true };
    const applyBtn = document.getElementById("apply-cast-tier-btn");
    // An unchunked chapter contributes no lines, which is indistinguishable
    // from "this character never speaks" -- so tiering now would quietly
    // demote real characters. Same condition the endpoint enforces.
    applyBtn.disabled = !chunking.complete;
    applyBtn.title = chunking.complete
      ? ""
      : `Scene chunking is ${chunking.done}/${chunking.total} -- finish it first, or characters in the remaining chapters will be demoted by mistake`;
    const unmatchedCount = Object.keys(result.unmatched).length;
    state.castTallyNote = `Tallied ${Object.keys(result.counts).length} character(s)` +
      (unmatchedCount ? ` (${unmatchedCount} unmatched speaker label(s) -- see console log)` : "") +
      (chunking.complete ? "" :
        ` -- but scene chunking is only ${chunking.done}/${chunking.total}. Apply split is disabled until it finishes, otherwise characters in the unchunked chapters count as zero lines and get demoted.`);
    renderCastTierPreview();
    if (unmatchedCount) consoleLog(`Unmatched speakers: ${JSON.stringify(result.unmatched)}`);
  } catch (e) {
    alert(`Line count failed: ${e.message}`);
  } finally {
    btn.disabled = false;
  }
}
document.getElementById("tally-lines-btn").addEventListener("click", computeLineCounts);

function castTierSettings() {
  return {
    min_chars: Number(document.getElementById("cast-tier-min-chars").value) || 0,
    min_chapters: Number(document.getElementById("cast-tier-min-chapters").value) || 0,
  };
}

// Live preview of the split, recomputed client-side from the same two numbers
// the endpoint applies -- so the rule is something you can see the effect of
// BEFORE it demotes anyone. Worth the duplicated arithmetic: classify-cast
// rewrites every character's voice_mode, and a demoted character that already
// has clips will sound different from the finished audiobook on any
// re-render, which is not a thing to discover afterwards.
function renderCastTierPreview() {
  const summary = document.getElementById("cast-tier-summary");
  const { min_chars, min_chapters } = castTierSettings();
  if (!state.lineCounts) return;
  // Both required to stay main cast -- failing EITHER demotes.
  const isWalkOn = n => (state.charCounts[n] || 0) < min_chars
    || (state.chapterCounts[n] || 0) < min_chapters;

  const names = Object.keys(state.lineCounts).filter(n => n !== "Narrator");
  const demoted = names.filter(isWalkOn);
  const main = names.length - demoted.length;

  // Only list what actually CHANGES. Listing every demoted character means
  // listing the whole supporting cast (79 rows here), most of which was
  // already supporting and is not news -- the wall of text buries the two
  // rows that cost something.
  const isIndividual = new Set((state.characters || []).filter(c => c.voice_mode === "individual").map(c => c.name));
  const losing = demoted.filter(n => isIndividual.has(n));
  const gaining = names.filter(n => !isWalkOn(n) && !isIndividual.has(n));

  const row = (n, tag) => `<tr><td style="padding:2px 10px 2px 0">${n}${tag}</td>` +
    `<td style="padding:2px 10px 2px 0;text-align:right">${(state.charCounts[n] || 0).toLocaleString()} chars</td>` +
    `<td style="padding:2px 10px 2px 0;text-align:right">${state.chapterCounts[n] || 0} chap</td>` +
    `<td style="padding:2px 0;text-align:right;color:var(--color-neutral-600)">${state.lineCounts[n]} lines</td></tr>`;

  summary.style.display = "block";
  summary.innerHTML = `<div>${state.castTallyNote || ""}</div>` +
    `<div style="margin-top:6px"><b>${main}</b> main cast (own voice) &middot; <b>${demoted.length}</b> supporting (shared archetype).</div>` +
    (losing.length
      ? `<div style="margin-top:10px;color:#d08770"><b>${losing.length}</b> would LOSE an already-generated voice and move onto a shared one ` +
        `&mdash; they will sound different from any chapter already rendered:</div>` +
        `<table style="margin-top:4px;font-size:12px">` +
        losing.sort((a, b) => (state.charCounts[b] || 0) - (state.charCounts[a] || 0)).map(n => row(n, "")).join("") + `</table>`
      : "") +
    (gaining.length
      ? `<div style="margin-top:10px"><b>${gaining.length}</b> would be promoted and need a voice generated:</div>` +
        `<table style="margin-top:4px;font-size:12px">` +
        gaining.sort((a, b) => (state.charCounts[b] || 0) - (state.charCounts[a] || 0)).map(n => row(n, "")).join("") + `</table>`
      : "") +
    (losing.length || gaining.length
      ? ""
      : `<div style="margin-top:8px">No character changes tier at these settings.</div>`);
}

for (const id of ["cast-tier-min-chars", "cast-tier-min-chapters"]) {
  document.getElementById(id).addEventListener("input", renderCastTierPreview);
}
renderCastTierPreview();  // keep the "at least N chapters" hint honest before any tally

document.getElementById("apply-cast-tier-btn").addEventListener("click", async () => {
  const settings = castTierSettings();
  const { min_chars, min_chapters } = settings;
  if (!confirm(`Reclassify every character: staying main cast needs at least ${min_chars} spoken character(s) AND at least ` +
      `${min_chapters} chapter(s) -- failing either one means a shared archetype voice. Continue?`)) return;
  const btn = document.getElementById("apply-cast-tier-btn");
  btn.disabled = true;
  try {
    const result = await api("/api/characters/classify-cast", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(settings),
    });
    const supportingCount = result.applied.filter(a => a.voice_mode === "archetype").length;
    const walkOns = result.walk_ons || [];
    document.getElementById("cast-tier-summary").innerHTML =
      `Applied: ${result.applied.length - supportingCount} main cast, ${supportingCount} supporting cast ` +
      `(main cast needs ${min_chars}+ spoken characters and ${min_chapters}+ chapters).` +
      (walkOns.length ? `<div style="margin-top:6px">Demoted as walk-ons: ${walkOns.join(", ")}.</div>` : "");
    await loadCharacters();
    // Cast tiering rewrites voice_mode across the cast, which is precisely
    // what the identity panel reports on -- it creates the auto-assigned
    // entries and changes which speakers count as unmatched. The panel
    // caches into state.identityData and only refetches when that is empty,
    // so without this it kept rendering the pre-tiering answer and showed
    // "all speakers resolve" while 27 speakers across 73 lines did not.
    // Found live; the stale badge survived until a hard reload.
    await refreshIdentityList();
  } catch (e) {
    alert(`Apply split failed: ${e.message}`);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("discard-voices-btn").addEventListener("click", async () => {
  const supportingCount = state.characters.filter(c => c.voice_mode === "archetype").length;
  if (!supportingCount) {
    alert("No supporting-cast characters yet -- apply a cast split first.");
    return;
  }
  if (!confirm(`Delete individually-generated voice files (neutral + emotion pack) for all ${supportingCount} supporting-cast character(s)? This deletes real files, but regenerating later is still possible -- their voice_seed is kept.`)) return;
  const btn = document.getElementById("discard-voices-btn");
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = "Discarding…";
  try {
    const { job_id } = await api("/api/characters/discard-unused-voices", { method: "POST" });
    const payload = await attachNeutralVoiceJob(job_id);
    const summary = document.getElementById("cast-tier-summary");
    summary.style.display = "block";
    if (payload.status === "done") {
      const result = payload.result;
      summary.textContent = `Discarded voices for ${result.discarded.length} character(s), ${result.untouched.length} had nothing to remove.`;
    } else {
      summary.textContent = `Discard failed: ${payload.error || "unknown error"}`;
    }
    state.neutralVoicesLoaded = false;
    state.emotionPackLoaded = false;
  } catch (e) {
    alert(`Discard failed: ${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = originalLabel;
  }
});

// -- Step 4: seed_vc (per-character emotion pack conversion) ------------------------------------------------------------

// Starting point for a per-emotion clip's tunable seed-vc parameters when no
// metadata has been recorded yet (or when switching the engine selector to a
// version that clip wasn't actually generated with).
//
// These are only a fallback for a server too old to send them: the real
// values arrive with GET /api/emotion-pack/status as `defaults`, because a
// hardcoded copy here silently drifts from lib/emotion_conversion.py -- as it
// did, showing 100 steps / 0.7 cfg long after the pipeline moved to 15 / 0.5.
let SEED_VC_V1_DEFAULTS = { diffusion_steps: 15, inference_cfg_rate: 0.5, length_adjust: 1.0, f0_condition: true, auto_f0_adjust: true };
let SEED_VC_V2_DEFAULTS = { diffusion_steps: 100, similarity_cfg_rate: 0.7, intelligibility_cfg_rate: 0.7, convert_style: false, length_adjust: 1.0 };

// Whether the seed-vc container was started with SEEDVC_ENABLE_F0=1. null =
// the server didn't say (older build), which is shown as unknown rather than
// guessed either way -- the F0 params are hard-rejected when it's off.
let seedVcF0Available = null;

function renderSeedVcDefaults() {
  const el = document.getElementById("seedvc-defaults");
  if (!el) return;
  const d = SEED_VC_V1_DEFAULTS;
  const f0 = d.f0_condition
    ? `<strong>F0 conditioning on</strong>${d.auto_f0_adjust ? ", auto-adjust on (pitch pinned to the character)" : ", auto-adjust <strong>off</strong> (keeps the source register -- expressive but drifts identity)"}`
    : "<strong>F0 conditioning off</strong> (emotions collapse toward one register)";
  let warn = "";
  if (seedVcF0Available === false && d.f0_condition) {
    warn = `<div style="margin-top:6px;color:#fb4934">⚠ This seed-vc container was started without <code>SEEDVC_ENABLE_F0=1</code>, so the F0 settings will be rejected. Restart it with that variable set.</div>`;
  } else if (seedVcF0Available === null) {
    warn = `<div style="margin-top:6px;color:var(--color-neutral-700)">F0 support not reported by this seed-vc build — if generation fails with a 400, restart the container with <code>SEEDVC_ENABLE_F0=1</code>.</div>`;
  }
  el.innerHTML = `<strong>Conversion settings</strong> (seed-vc ${"v1"}): ${d.diffusion_steps} steps, cfg ${d.inference_cfg_rate}. ${f0}.${warn}`;
}

// Which character cards are currently expanded -- tracked across re-
// renders (unlike the Voice tab's cards) because regenerating a single
// emotion clip here re-fetches and fully rebuilds the whole list, and
// losing the expand state on every single-clip regenerate would mean
// re-clicking through 15 other emotions to get back to where you were.
state.expandedEmotionPackCards = new Set();

// Mirrors lib/emotion_conversion.py's CONSISTENCY_THRESHOLD_DEFAULT.
const CONSISTENCY_THRESHOLD_DEFAULT = 0.85;

// Per-character consistency-check results, keyed by index -- persisted
// across re-renders same as expandedEmotionPackCards, and explicitly
// invalidated wherever that character's clips actually change (both the
// per-character and per-emotion regenerate handlers below), since a stale
// result would otherwise keep showing after the thing it measured changed.
state.emotionConsistencyResults = {};

async function loadEmotionPackStatus() {
  const [packs, poolStatus] = await Promise.all([
    api("/api/emotion-pack/status"),
    api("/api/emotion-pack/pool-status"),
  ]);
  state.emotionPackStatuses = packs.statuses;
  state.emotionPoolStatus = poolStatus;
  // Take the backend's own constants when it sends them, so the tuning
  // fields start from what a pack-level generate would actually use.
  if (packs.defaults?.v1) SEED_VC_V1_DEFAULTS = packs.defaults.v1;
  if (packs.defaults?.v2) SEED_VC_V2_DEFAULTS = packs.defaults.v2;
  if (packs.f0_available !== undefined) seedVcF0Available = packs.f0_available;
  renderSeedVcDefaults();
  state.emotionPackLoaded = true;
  renderEmotionPackStatus();
}

// Builds one emotion's Play button + (for non-neutral emotions) its
// engine selector, tunable parameter fields, and Regenerate button. The
// parameter fields swap to the appropriate set for whichever engine is
// currently selected -- v1 (diffusion_steps/inference_cfg_rate) vs v2
// (diffusion_steps/similarity_cfg_rate/intelligibility_cfg_rate/
// convert_style), both sharing length_adjust.
function buildEmotionRow(index, characterName, clip, player) {
  const row = document.createElement("div");
  row.style.cssText = "border:1px solid var(--color-divider);border-radius:8px;padding:10px;display:flex;flex-direction:column;gap:8px";

  const header = document.createElement("div");
  header.style.cssText = "display:flex;align-items:center;gap:8px";
  header.innerHTML = `
    <div style="font-weight:600;flex:1">${clip.emotion}</div>
    <span class="tag ${clip.exists ? "tag-accent-2" : "tag-warn"}">${clip.exists ? "generated" : "no clip"}</span>
  `;
  const playBtn = document.createElement("button");
  playBtn.className = "btn btn-secondary";
  playBtn.style.cssText = "padding:4px 10px;font-size:12px";
  playBtn.textContent = "▶ Play";
  playBtn.dataset.readOnlyOk = "1";
  playBtn.disabled = !clip.exists;
  playBtn.addEventListener("click", () => {
    player.src = `/api/voice-samples/audio?character=${encodeURIComponent(characterName)}&emotion=${encodeURIComponent(clip.emotion)}&t=${Date.now()}`;
    player.style.display = "block";
    player.play();
  });
  header.appendChild(playBtn);
  row.appendChild(header);

  if (clip.emotion === "neutral") return row;  // plain copy of the anchor -- no seed-vc parameters to tune

  const meta = clip.metadata || {};
  const controls = document.createElement("div");
  controls.style.cssText = "display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:12px;padding-top:6px;border-top:1px solid var(--color-divider)";

  const versionLabel = document.createElement("label");
  versionLabel.style.cssText = "display:flex;align-items:center;gap:4px";
  versionLabel.innerHTML = `engine <select class="input" style="width:auto;padding:4px 8px;font-size:12px"><option value="v1">v1</option><option value="v2">v2</option></select>`;
  const versionSelect = versionLabel.querySelector("select");
  versionSelect.value = meta.version || "v1";
  controls.appendChild(versionLabel);

  const paramsContainer = document.createElement("div");
  paramsContainer.style.cssText = "display:flex;flex-wrap:wrap;gap:8px;align-items:center";
  controls.appendChild(paramsContainer);

  function renderParamFields(version) {
    paramsContainer.innerHTML = "";
    const defaults = version === "v1" ? SEED_VC_V1_DEFAULTS : SEED_VC_V2_DEFAULTS;
    const useStored = meta.version === version;  // only trust recorded values if they came from this same engine
    const fields = version === "v1"
      ? [["diffusion_steps", "steps"], ["inference_cfg_rate", "cfg"], ["length_adjust", "length"]]
      : [["diffusion_steps", "steps"], ["similarity_cfg_rate", "sim cfg"], ["intelligibility_cfg_rate", "intel cfg"], ["length_adjust", "length"]];
    for (const [key, label] of fields) {
      const val = useStored && meta[key] !== undefined ? meta[key] : defaults[key];
      const l = document.createElement("label");
      l.style.cssText = "display:flex;align-items:center;gap:4px";
      l.innerHTML = `${label} <input class="input" type="number" step="${key === "diffusion_steps" ? "1" : "0.01"}" data-field="${key}" style="width:64px;padding:4px 6px;font-size:12px" value="${val}">`;
      paramsContainer.appendChild(l);
    }
    if (version === "v2") {
      const checked = (useStored && meta.convert_style !== undefined ? meta.convert_style : defaults.convert_style) ? "checked" : "";
      const cbLabel = document.createElement("label");
      cbLabel.style.cssText = "display:flex;align-items:center;gap:4px";
      cbLabel.innerHTML = `<input type="checkbox" data-field="convert_style" ${checked}> convert_style`;
      paramsContainer.appendChild(cbLabel);
    }
    if (version === "v1") {
      // v1-only, and only honoured with SEEDVC_ENABLE_F0=1 on the container.
      // f0_condition is what carries the source's pitch contour through
      // conversion at all; auto_f0_adjust then pins the result to this
      // character's own register. Turning auto OFF is the expressive setting
      // and the one that drifts identity -- measured, so the titles say so
      // rather than leaving it to be rediscovered by ear.
      const f0Fields = [
        ["f0_condition", "f0_condition",
         "Carry the source performance's pitch contour through conversion. Off collapses every emotion toward one register."],
        ["auto_f0_adjust", "auto_f0_adjust",
         "Pin the converted clip's pitch to this character's own register. Off keeps the source performer's register: much more expressive, but the character stops sounding like themselves when shouting."],
      ];
      for (const [key, label, title] of f0Fields) {
        const stored = useStored && meta[key] !== undefined ? meta[key] : defaults[key];
        const l = document.createElement("label");
        l.style.cssText = "display:flex;align-items:center;gap:4px";
        l.title = title;
        l.innerHTML = `<input type="checkbox" data-field="${key}" ${stored ? "checked" : ""}> ${label}`;
        if (seedVcF0Available === false) {
          l.querySelector("input").disabled = true;
          l.title = "This seed-vc container was started without SEEDVC_ENABLE_F0=1, so these are rejected.";
          l.style.opacity = "0.5";
        }
        paramsContainer.appendChild(l);
      }
      const ps = useStored && meta.pitch_shift !== undefined ? meta.pitch_shift : 0;
      const psLabel = document.createElement("label");
      psLabel.style.cssText = "display:flex;align-items:center;gap:4px";
      psLabel.title = "Semitones to transpose, only applied when f0_condition is on. 0 = no shift.";
      psLabel.innerHTML = `pitch <input class="input" type="number" step="1" data-field="pitch_shift" style="width:56px;padding:4px 6px;font-size:12px" value="${ps}">`;
      if (seedVcF0Available === false) psLabel.style.opacity = "0.5";
      paramsContainer.appendChild(psLabel);
    }
  }
  renderParamFields(versionSelect.value);
  versionSelect.addEventListener("change", () => renderParamFields(versionSelect.value));

  const regenBtn = document.createElement("button");
  regenBtn.className = "btn btn-primary";
  regenBtn.style.cssText = "padding:4px 10px;font-size:12px";
  regenBtn.textContent = clip.exists ? "Regenerate" : "Generate";
  regenBtn.addEventListener("click", async () => {
    regenBtn.disabled = true;
    const originalLabel = regenBtn.textContent;
    regenBtn.textContent = "Generating…";
    try {
      const body = { index, emotion: clip.emotion, version: versionSelect.value };
      paramsContainer.querySelectorAll("[data-field]").forEach(el => {
        body[el.dataset.field] = el.type === "checkbox" ? el.checked : Number(el.value);
      });
      const { job_id } = await api("/api/emotion-pack/generate-clip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      await attachNeutralVoiceJob(job_id);
      state.expandedEmotionPackCards.add(index);
      delete state.emotionConsistencyResults[index];  // this character's clips just changed -- any prior check is stale
      state.emotionPackLoaded = false;
      await loadEmotionPackStatus();
    } catch (e) {
      alert(`Generate failed: ${e.message}`);
      regenBtn.disabled = false;
      regenBtn.textContent = originalLabel;
    }
  });
  controls.appendChild(regenBtn);
  row.appendChild(controls);

  return row;
}

function openConsistencyModal(characterName, result) {
  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  backdrop.appendChild(modal);

  function closeModal() {
    backdrop.remove();
    document.removeEventListener("keydown", onKeydown);
  }
  function onKeydown(ev) {
    if (ev.key === "Escape") closeModal();
  }
  document.addEventListener("keydown", onKeydown);
  backdrop.addEventListener("click", (ev) => {
    if (ev.target === backdrop) closeModal();
  });

  const rowsHtml = result.flagged.map(p => `
    <div class="ab-diff-row">
      <div class="ab-diff-label">${p.a} / ${p.b}</div>
      <div class="ab-diff-auto">similarity ${p.score.toFixed(3)}</div>
    </div>
  `).join("");

  modal.innerHTML = `
    <div class="ab-modal-title">${characterName}: ${result.flagged.length} inconsistent clip pair(s) -- threshold ${result.threshold.toFixed(2)}</div>
    <div class="ab-modal-sub">These emotion clips scored below the same-person threshold against each other in CAMPPlus
      speaker-embedding space -- they risk sounding like someone other than the rest of ${characterName}'s pack.
      Worst pairs first; consider regenerating a flagged emotion, possibly with different seed-vc parameters.</div>
    <div style="display:flex;flex-direction:column;gap:var(--space-3)">${rowsHtml}</div>
  `;

  const actions = document.createElement("div");
  actions.className = "ab-modal-actions";
  const closeBtn = document.createElement("button");
  closeBtn.className = "btn btn-secondary";
  closeBtn.textContent = "Close";
  closeBtn.dataset.readOnlyOk = "1";
  closeBtn.onclick = closeModal;
  actions.appendChild(closeBtn);
  modal.appendChild(actions);

  document.body.appendChild(backdrop);
}

// The per-character "Check Similarity" row shown at the top of an expanded
// card's body -- the intra-character opposite of the Voice tab's cross-
// character similarity check (see check_character_emotion_consistency's
// docstring): here a HIGH score is good (same person), so a pair scoring
// BELOW the threshold is what gets flagged.
function buildConsistencyCheckControls(index, characterName) {
  const wrap = document.createElement("div");
  wrap.style.cssText = "display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding-bottom:8px;border-bottom:1px solid var(--color-divider)";

  const checkBtn = document.createElement("button");
  checkBtn.className = "btn btn-secondary";
  checkBtn.style.cssText = "padding:6px 14px;font-size:13px";
  checkBtn.textContent = "Check Similarity";
  checkBtn.dataset.readOnlyOk = "1";  // reads existing clips, writes nothing

  const thresholdInput = document.createElement("input");
  thresholdInput.className = "input";
  thresholdInput.type = "number";
  thresholdInput.step = "0.01";
  thresholdInput.min = "0";
  thresholdInput.max = "1";
  thresholdInput.style.cssText = "width:80px;padding:6px 8px;font-size:13px";
  thresholdInput.value = CONSISTENCY_THRESHOLD_DEFAULT;

  const thresholdLabel = document.createElement("label");
  thresholdLabel.style.cssText = "display:flex;align-items:center;gap:6px;font-size:13px;color:var(--color-neutral-700)";
  thresholdLabel.textContent = "threshold";
  thresholdLabel.appendChild(thresholdInput);

  const resultEl = document.createElement("div");
  resultEl.className = "ab-summary";
  resultEl.style.cssText = "display:none;width:100%;cursor:pointer";

  function renderResult() {
    const result = state.emotionConsistencyResults[index];
    if (!result) {
      resultEl.style.display = "none";
      resultEl.onclick = null;
      return;
    }
    if (result.flagged.length === 0) {
      resultEl.style.display = "block";
      resultEl.style.cursor = "default";
      resultEl.style.background = "var(--color-accent-2-100)";
      resultEl.style.borderColor = "var(--color-accent-2)";
      resultEl.textContent = `Check OK, every clip sounds consistent (threshold ${result.threshold.toFixed(2)}, ${result.checked.length} clip(s) compared)`;
      resultEl.onclick = null;
      return;
    }
    resultEl.style.display = "block";
    resultEl.style.cursor = "pointer";
    resultEl.style.background = "var(--color-accent-100)";
    resultEl.style.borderColor = "var(--color-accent-500)";
    resultEl.textContent = `⚠ ${result.flagged.length} clip pair(s) sound like a different person -- below ${result.threshold.toFixed(2)} -- click to view`;
    resultEl.onclick = () => openConsistencyModal(characterName, result);
  }
  renderResult();

  checkBtn.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    checkBtn.disabled = true;
    const originalLabel = checkBtn.textContent;
    checkBtn.textContent = "Checking…";
    try {
      const threshold = thresholdInput.value !== "" ? Number(thresholdInput.value) : undefined;
      const result = await api("/api/emotion-pack/check-consistency", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ index, threshold }),
      });
      state.emotionConsistencyResults[index] = result;
      renderResult();
    } catch (e) {
      alert(`Similarity check failed: ${e.message}`);
    } finally {
      checkBtn.disabled = false;
      checkBtn.textContent = originalLabel;
    }
  });

  wrap.appendChild(checkBtn);
  wrap.appendChild(thresholdLabel);
  wrap.appendChild(resultEl);
  return wrap;
}

function renderEmotionPackStatus() {
  const listEl = document.getElementById("emotion-pack-list");
  const bannerEl = document.getElementById("emotion-pool-banner");
  const generateAllBtn = document.getElementById("emotion-pack-generate-all-btn");
  const player = document.getElementById("emotion-pack-player");
  listEl.innerHTML = "";

  const pool = state.emotionPoolStatus;
  if (pool && !pool.ready) {
    bannerEl.style.display = "block";
    bannerEl.textContent =
      `⚠ Shared emotion pool not ready -- male missing [${pool.male.missing.join(", ") || "none"}], ` +
      `female missing [${pool.female.missing.join(", ") || "none"}]. Run generate_generic_emotion_pool.py once before using this stage.`;
    generateAllBtn.disabled = true;
    generateAllBtn.title = "Shared emotion pool isn't ready yet";
    return;
  }
  bannerEl.style.display = "none";

  // Supporting-cast characters (voice_mode="archetype") use the shared
  // generic-cast pack instead -- excluded from this list entirely, same
  // rationale as renderNeutralVoices.
  const mainCastIndices = state.characters
    .map((c, i) => i)
    .filter(i => state.characters[i].voice_mode !== "archetype");
  const statuses = mainCastIndices.map(i => state.emotionPackStatuses?.[i]).filter(Boolean);
  const missingCount = statuses.filter(s => s.count < s.total).length;
  document.getElementById("emotion-pack-count").textContent = mainCastIndices.length;
  generateAllBtn.disabled = missingCount === 0;
  generateAllBtn.title = missingCount === 0 ? "Every main-cast character already has a full emotion pack" : "";

  const query = document.getElementById("emotion-pack-search").value.trim().toLowerCase();
  for (const index of narratorFirstOrder()) {
    const c = state.characters[index];
    if (c.voice_mode === "archetype") continue;
    if (!characterMatchesQuery(c, query)) continue;
    const status = state.emotionPackStatuses?.[index] || { count: 0, total: VOICE_EMOTIONS.length, clips: [] };
    const complete = status.count === status.total;

    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = "flex-direction:column;align-items:stretch;gap:10px;cursor:default";

    const header = document.createElement("div");
    header.style.cssText = "display:flex;align-items:center;gap:8px";
    header.innerHTML = `
      <div style="font-weight:700;flex:1">${c.name}</div>
      <span class="tag ${complete ? "tag-accent-2" : "tag-warn"}">${status.count}/${status.total}</span>
    `;

    const genBtn = document.createElement("button");
    genBtn.className = "btn btn-primary";
    genBtn.style.cssText = "padding:6px 14px;font-size:13px";
    genBtn.textContent = complete ? "Regenerate all" : "Generate";
    genBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      genBtn.disabled = true;
      const originalLabel = genBtn.textContent;
      genBtn.textContent = "Generating…";
      try {
        const { job_id } = await api("/api/emotion-pack/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ index, force: complete }),
        });
        await attachNeutralVoiceJob(job_id);
        state.expandedEmotionPackCards.add(index);
        delete state.emotionConsistencyResults[index];  // this character's clips just changed -- any prior check is stale
        state.emotionPackLoaded = false;
        await loadEmotionPackStatus();
      } catch (e) {
        alert(`Generate failed: ${e.message}`);
        genBtn.disabled = false;
        genBtn.textContent = originalLabel;
      }
    });
    header.appendChild(genBtn);

    const chevron = document.createElement("span");
    chevron.textContent = "▾";
    chevron.style.cssText = "font-weight:700;color:var(--color-accent-700);cursor:pointer";
    header.appendChild(chevron);
    card.appendChild(header);

    const body = document.createElement("div");
    body.style.cssText = "display:none;flex-direction:column;gap:8px;padding-top:8px;border-top:1px solid var(--color-divider)";
    body.appendChild(buildConsistencyCheckControls(index, c.name));
    const clips = status.clips || [];
    for (const clip of clips) {
      body.appendChild(buildEmotionRow(index, c.name, clip, player));
    }
    card.appendChild(body);

    const isExpanded = state.expandedEmotionPackCards.has(index);
    body.style.display = isExpanded ? "flex" : "none";
    header.addEventListener("click", (ev) => {
      if (ev.target === genBtn) return;
      const nowOpen = body.style.display === "none";
      body.style.display = nowOpen ? "flex" : "none";
      if (nowOpen) state.expandedEmotionPackCards.add(index);
      else state.expandedEmotionPackCards.delete(index);
    });

    listEl.appendChild(card);
  }
}

document.getElementById("emotion-pack-list-toggle").addEventListener("click", () => {
  document.getElementById("emotion-pack-list").classList.toggle("collapsed");
});

document.getElementById("emotion-pack-search").addEventListener("input", (ev) => {
  if (ev.target.value.trim()) document.getElementById("emotion-pack-list").classList.remove("collapsed");
  renderEmotionPackStatus();
});

document.getElementById("emotion-pack-generate-all-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = "Generating…";
  try {
    const { job_id } = await api("/api/emotion-pack/generate-all", { method: "POST" });
    await attachNeutralVoiceJob(job_id);
    state.emotionPackLoaded = false;
    await loadEmotionPackStatus();
  } catch (e) {
    alert(`Batch generation failed: ${e.message}`);
  } finally {
    btn.textContent = originalLabel;
  }
});


// -- Characters without a clear identity ------------------------------------

async function refreshIdentityList() {
  // Invalidate the cache, then reload only if the panel is actually open --
  // a collapsed panel picks it up on expand via the check in its toggle.
  state.identityData = null;
  const body = document.getElementById("identity-body");
  if (body && !body.classList.contains("collapsed")) await loadIdentityList();
  // The second-pass summary reads the same scripts, so it goes stale for the
  // same reasons -- a chunking run finishing, or labels being applied.
  await refreshResolveSummary();
}


async function loadIdentityList() {
  const list = document.getElementById("identity-list");
  const count = document.getElementById("identity-count");
  if (!list) return;
  list.innerHTML = "Loading...";
  let data;
  try {
    data = await api("/api/characters/unresolved-speakers");
  } catch (e) {
    list.innerHTML = `<div style="color:var(--color-neutral-700)">Couldn't load: ${e.message}</div>`;
    return;
  }
  state.identityData = data;
  const rows = [
    ...data.unresolved.map(r => ({ kind: "unresolved", label: r.speaker, sub: `${r.line_count} line(s), unmatched`,
                                   samples: r.samples, suggestions: r.suggestions })),
    ...data.auto_assigned.map(a => ({ kind: "auto", label: a.name, sub: `auto-assigned ${a.archetype || "?"}`,
                                      samples: a.samples, suggestions: [] })),
  ];
  setIdentityBadge(data);
  list.innerHTML = "";
  if (!rows.length) {
    list.innerHTML = '<div style="color:var(--color-neutral-700)">Nothing to review -- every speaker resolves to a character.</div>';
    return;
  }
  for (const row of rows) {
    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = "flex-direction:column;align-items:stretch;gap:8px;cursor:default";
    const samples = (row.samples || []).map(t => `<div style="font-size:12px;color:var(--color-neutral-700)">&ldquo;${t.replace(/</g, "&lt;")}&rdquo;</div>`).join("");
    card.innerHTML = `<div style="display:flex;align-items:center;gap:8px">
        <span style="font-weight:700">${row.label}</span>
        <span class="tag ${row.kind === "unresolved" ? "tag-warn" : "tag-neutral"}">${row.sub}</span>
      </div>${samples}`;

    const actions = document.createElement("div");
    actions.style.cssText = "display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:4px";

    const charSel = document.createElement("select");
    charSel.className = "input";
    charSel.style.cssText = "padding:5px 8px;font-size:13px;max-width:230px";
    charSel.innerHTML = '<option value="">-- attach to character --</option>' +
      (row.suggestions || []).map(n => `<option value="${n}">${n}  (suggested)</option>`).join("") +
      data.characters.map(n => `<option value="${n}">${n}</option>`).join("");

    const archSel = document.createElement("select");
    archSel.className = "input";
    archSel.style.cssText = "padding:5px 8px;font-size:13px;max-width:230px";
    archSel.innerHTML = '<option value="">-- or pick an archetype --</option>' +
      data.archetypes.map(a => `<option value="${a}">${a}</option>`).join("");

    const apply = document.createElement("button");
    apply.className = "btn btn-secondary";
    apply.style.cssText = "padding:5px 12px;font-size:13px";
    apply.textContent = "Apply";
    apply.addEventListener("click", () => assignSpeaker(row, charSel.value, archSel.value, apply));

    const narr = document.createElement("button");
    narr.className = "btn btn-secondary";
    narr.style.cssText = "padding:5px 12px;font-size:13px";
    narr.textContent = "→ Narrator";
    narr.title = "Treat these lines as narration rather than a character";
    narr.addEventListener("click", () => assignSpeaker(row, "", "", narr, "narrator"));

    actions.appendChild(charSel);
    actions.appendChild(archSel);
    actions.appendChild(apply);
    actions.appendChild(narr);
    card.appendChild(actions);
    list.appendChild(card);
  }
}

async function assignSpeaker(row, character, archetype, btn, forceMode) {
  // The raw script label is what must be attached, not the display name --
  // an auto-assigned stub is named e.g. "Man In Coveralls" while the script
  // still says "MAN IN COVERALLS", and only the latter matches at synthesis.
  const speaker = row.kind === "unresolved" ? row.label : row.label.toUpperCase();
  let mode = forceMode || (character ? "alias" : archetype ? "archetype" : null);
  if (!mode) { alert("Pick a character or an archetype first."); return; }
  const target = mode === "alias" ? character : mode === "archetype" ? archetype : "";
  btn.disabled = true;
  try {
    const res = await fetch("/api/characters/assign-speaker", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ speaker, target, mode }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "assign failed");
    await loadIdentityList();
    await loadCharacters();
  } catch (e) {
    alert(`Assign failed: ${e.message}`);
    btn.disabled = false;
  }
}

document.getElementById("identity-header").addEventListener("click", () => {
  const body = document.getElementById("identity-body");
  body.classList.toggle("collapsed");
  if (!body.classList.contains("collapsed") && !state.identityData) loadIdentityList();
});

// The count in the collapsed header used to read "--" until someone opened
// the section, so the one place that would have said "5 speakers have no
// voice" only said it after you already suspected something. It costs one
// ~130ms request, so it loads eagerly instead and turns into a warning tag
// when there is actually something to see.
// Cast tiering and the identity list both read the chunked scripts. Until those
// exist, neither can do its job -- and the failure was silent in different ways:
// tiering offered a Compute button that could only ever 409, and the identity
// badge reported "all speakers resolve", which is true and meaningless when
// there is nothing to read. A clear-looking result in a state where the check
// cannot run is worse than no result, because it invites moving on.
function applyChunkDependencyGates() {
  const p = state.chunkProgress;
  if (!p || !p.total) return;
  const blocked = p.done < p.total;
  const why = p.done === 0
    ? `Needs scene chunking -- 0 of ${p.total} unit(s) are chunked, so there are no scripts to read yet.`
    : `Needs scene chunking to finish -- ${p.done} of ${p.total} unit(s) done. Characters in the rest would count as having zero lines.`;
  // "Apply split" has its own gate (it needs a computed tally first) and
  // manages its own disabled state, so only Compute is forced here --
  // clearing its disabled flag would let a split be applied on no data.
  for (const id of ["tally-lines-btn"]) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.disabled = blocked;
    btn.title = blocked ? why : "";
  }
  const note = document.getElementById("cast-tier-blocked");
  if (note) {
    note.hidden = !blocked;
    note.textContent = why;
  }
}

// One definition, because there were two: loadIdentityList wrote this badge
// too, without the chunking qualifier, so expanding the panel replaced
// "19 unmatched (5/28 chunked)" with the unqualified version -- the count
// silently stopped saying it was provisional.
function setIdentityBadge(data) {
  const count = document.getElementById("identity-count");
  if (!count) return;
  const p = state.chunkProgress;
  if (p && p.total && p.done === 0) {
    // Never "all speakers resolve" here: nothing resolved because nothing was
    // read. Distinguishing the two is the whole point.
    count.textContent = "needs scene chunking";
    count.className = "tag tag-neutral";
    return;
  }
  const n = data.unresolved.length;
  const partial = p && p.total && p.done < p.total ? ` (${p.done}/${p.total} chunked)` : "";
  count.textContent = n
    ? `\u26a0 ${n} unmatched / ${data.auto_assigned.length} auto-assigned${partial}`
    : `all speakers resolve / ${data.auto_assigned.length} auto-assigned${partial}`;
  count.className = n ? "tag tag-warn" : "tag tag-neutral";
}

async function refreshIdentityBadge() {
  if (!document.getElementById("identity-count")) return;
  try {
    setIdentityBadge(await api("/api/characters/unresolved-speakers"));
  } catch (e) {
    document.getElementById("identity-count").textContent = "--";
  }
}
document.getElementById("identity-refresh-btn").addEventListener("click", loadIdentityList);

// -- Step 5: Recording booth (final chapter narration) ------------------------------------------------------------

const NARRATION_STATUS_TAG = {
  done: "tag-accent-2", partial: "tag-warn", pending: "tag-neutral",
  blocked: "tag-warn", needs_rechunk: "tag-warn", not_chunked: "tag-neutral",
  tts_unreachable: "tag-warn",
};

async function loadNarrationStatus() {
  const { chapters } = await api("/api/narration/status");
  state.narrationChapters = chapters;
  state.narrationLoaded = true;
  renderNarrationStatus();
}

// A chapter can read "done -- 187/187 chunks" while silently dropping lines:
// a speaker label that resolves to no character is skipped, and BOTH the
// numerator and the denominator shrink with it, so the ratio stays perfect.
// That is exactly how 27 lines of one character went unnoticed. These two
// renderers exist so the count on screen can never be the whole story.

function skippedLineCount(chapter) {
  return Object.values(chapter.unmatched || {}).reduce((a, b) => a + b, 0);
}

function skippedBadge(chapter) {
  const n = skippedLineCount(chapter);
  if (!n) return "";
  const who = Object.keys(chapter.unmatched).join(", ");
  return `<span class="tag tag-warn" title="No voice resolves for: ${who}. These lines are skipped, not narrated."
                data-role="skipped">\u26a0 ${n} line(s) skipped</span>`;
}

function renderSkippedBanner(chapters) {
  const el = document.getElementById("narration-skipped-banner");
  if (!el) return;
  const affected = chapters.filter(c => skippedLineCount(c) > 0);
  if (!affected.length) {
    el.style.display = "none";
    el.innerHTML = "";
    return;
  }
  const totalLines = affected.reduce((a, c) => a + skippedLineCount(c), 0);
  const speakers = [...new Set(affected.flatMap(c => Object.keys(c.unmatched || {})))];
  el.style.display = "block";
  el.innerHTML = `
    <div style="font-weight:700">\u26a0 ${totalLines} line(s) will be skipped, not narrated</div>
    <div style="font-size:13px;color:var(--color-neutral-700);margin-top:4px">
      ${speakers.length} speaker label(s) resolve to no character:
      <strong>${speakers.map(s => s.replace(/</g, "&lt;")).join(", ")}</strong>,
      across ${affected.length} chapter(s): ${affected.map(c => c.label).join(", ")}.
      These chapters can still report <em>done</em> with a full chunk count \u2014 the skipped lines are
      missing from both sides of the ratio, so the number looks right either way.
    </div>
    <div style="margin-top:var(--space-3);display:flex;gap:8px;flex-wrap:wrap">
      <button class="btn btn-primary" id="skipped-fix-btn" style="padding:6px 14px;font-size:13px">Auto-assign fallback voices</button>
      <button class="btn btn-secondary" id="skipped-review-btn" data-read-only-ok style="padding:6px 14px;font-size:13px">Review them in Step 2</button>
    </div>`;
  el.querySelector("#skipped-fix-btn").addEventListener("click", () => {
    document.getElementById("orphan-speakers-btn").click();
  });
  el.querySelector("#skipped-review-btn").addEventListener("click", () => {
    showStep(1);
    const body = document.getElementById("identity-body");
    if (body && body.classList.contains("collapsed")) document.getElementById("identity-header").click();
    document.getElementById("identity-header").scrollIntoView({ behavior: "smooth", block: "center" });
  });
}

// Groups findings by CHECK rather than by chapter: "11 chapters have failed
// chunks" is the actionable shape, where 61 per-chapter lines is a list to
// scroll past. Both registries come from the server (/api/narration/qc-checks
// and the report itself), so a check added in lib/qc.py shows up here with no
// frontend change.
function renderQcReport(result) {
  const el = document.getElementById("qc-pass-report");
  if (!el) return;
  state.qcResult = result;
  const { summary, chapters } = result;
  const flagged = chapters.filter(c => c.problems.length);

  // Chapters a regeneration would actually change. Deliberately not "has any
  // finding": skipped lines are a script problem that re-rendering will not
  // fix, so including them would send you round a loop that changes nothing.
  const dirty = chapters.filter(c => !c.finished &&
    c.problems.some(p => ["stale_clips", "not_rendered", "incomplete", "failed_chunks"].includes(p.check)));
  state.qcDirtyLabels = dirty.map(c => c.label);
  markDirtyChapters();

  const bits = [`${summary.clean} of ${summary.chapters} chapter(s) clean`];
  if (summary.flagged) bits.push(`${summary.flagged} with problems`);
  if (summary.informational) bits.push(`${summary.informational} with notes`);
  if (summary.excluded_finished) bits.push(`${summary.excluded_finished} finished (excluded)`);

  if (!flagged.length) {
    el.innerHTML = `<div class="ab-summary">\u2705 ${bits.join(", ")}.</div>`;
    return;
  }

  const byCheck = new Map();
  for (const ch of flagged) {
    for (const p of ch.problems) {
      if (!byCheck.has(p.check)) byCheck.set(p.check, { label: p.label, rows: [] });
      byCheck.get(p.check).rows.push({
        label: ch.label, detail: p.detail, severity: p.severity, action: p.action,
      });
    }
  }

  const sections = [...byCheck.values()].map(({ label, rows }) => `
    <div class="ab-char-card" style="display:block;background:var(--color-neutral-100);cursor:default;margin-top:var(--space-3)">
      <div style="font-weight:700">${label}
        <span class="tag ${rows[0].severity === "info" ? "tag-neutral" : "tag-warn"}">${rows.length} chapter(s)</span>
        ${rows[0].severity === "info" ? '<span style="font-size:12px;color:var(--color-neutral-700);font-weight:400">&nbsp;note, not a fault</span>' : ""}
      </div>
      <div style="margin-top:6px;font-size:13px;color:var(--color-neutral-700);display:flex;flex-direction:column;gap:3px">
        ${rows.map(r => `<div><strong>${r.label}</strong> &mdash; ${r.detail}` +
          // A finding the reader cannot act on is just noise. Where the check
          // knows the remedy, offer it here rather than describing it and
          // leaving them to find the right control somewhere else.
          (r.action === "rechunk"
            ? ` <button class="btn btn-secondary qc-rechunk" data-label="${r.label}"
                 style="padding:2px 8px;font-size:12px;margin-left:6px">Re-chunk</button>`
            : "") + `</div>`).join("")}
      </div>
    </div>`).join("");

  // Collapsed by default. 32 chapters x three lines of explanation is a wall
  // that pushes everything else off screen, and the headline is the part you
  // read every time.
  el.innerHTML = `
    <div class="ab-summary" id="qc-report-header" style="cursor:pointer;display:flex;align-items:center;gap:8px">
      <span style="flex:1">${bits.join(", ")}.</span>
      ${dirty.length ? `<span class="tag tag-warn">${dirty.length} would change if regenerated</span>` : ""}
      <span id="qc-report-caret">\u25b8</span>
    </div>
    ${dirty.length ? `<div style="margin-top:var(--space-3);display:flex;gap:8px;align-items:center;flex-wrap:wrap">
      <button class="btn btn-primary" id="qc-regen-btn" style="padding:6px 14px;font-size:13px">
        Regenerate ${dirty.length} flagged chapter(s)</button>
      <span style="font-size:12px;color:var(--color-neutral-700)">Runs them in one batch. Chapters marked finished are excluded.</span>
    </div>` : ""}
    <div id="qc-report-body" style="display:none">${sections}</div>`;

  // Delegated: the rows are rebuilt on every report, so per-button listeners
  // would leak and go stale.
  el.querySelectorAll(".qc-rechunk").forEach((btn) => {
    btn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const label = btn.dataset.label;
      if (!confirmRechunk(label, "Its current script is deleted and regenerated on the next scene-chunking run. "
                 + "That is what recovers the missing text -- re-rendering cannot, because the words are not in the script.")) return;
      btn.disabled = true;
      try {
        const res = await fetch("/api/chunking/reset-chapter", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ label }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "reset failed");
        btn.textContent = "queued for re-chunk";
        consoleLog(`Chapter ${label}: chunking reset -- run scene chunking to regenerate it`);
      } catch (e) {
        btn.disabled = false;
        alert(`Re-chunk failed: ${e.message}`);
      }
    });
  });

  const header = el.querySelector("#qc-report-header");
  header.addEventListener("click", () => {
    const body = el.querySelector("#qc-report-body");
    const open = body.style.display !== "none";
    body.style.display = open ? "none" : "block";
    el.querySelector("#qc-report-caret").textContent = open ? "\u25b8" : "\u25be";
  });

  const regen = el.querySelector("#qc-regen-btn");
  if (regen) {
    regen.addEventListener("click", async () => {
      regen.disabled = true;
      try {
        const { job_id } = await api("/api/narration/generate-chapters", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ labels: state.qcDirtyLabels }),
        });
        attachJob("narration_batch", job_id);
      } catch (e) {
        document.getElementById("qc-pass-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
        regen.disabled = false;
      }
    });
  }
}

// Badges the chapter cards themselves, so the dirty state is visible where
// the Regenerate button for that chapter is -- not only inside the report.
function markDirtyChapters() {
  const labels = new Set(state.qcDirtyLabels || []);
  for (const card of document.querySelectorAll("[data-chapter-label]")) {
    const existing = card.querySelector('[data-role="dirty"]');
    if (existing) existing.remove();
    if (!labels.has(card.dataset.chapterLabel)) continue;
    const tag = document.createElement("span");
    tag.className = "tag tag-warn";
    tag.dataset.role = "dirty";
    tag.textContent = "needs regeneration";
    tag.title = "The QC pass found chunks whose current text has no matching clip";
    const chunks = card.querySelector('[data-role="chunks"]');
    if (chunks) chunks.after(tag);
  }
}

document.getElementById("qc-pass-btn").addEventListener("click", async () => {
  const btn = document.getElementById("qc-pass-btn");
  document.getElementById("qc-pass-report").innerHTML = "";
  btn.disabled = true;
  try {
    const { job_id } = await api("/api/narration/qc-pass", { method: "POST" });
    attachJob("qc_pass", job_id);
  } catch (e) {
    document.getElementById("qc-pass-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

function renderNarrationStatus() {
  const listEl = document.getElementById("narration-list");
  const player = document.getElementById("narration-player");
  listEl.innerHTML = "";

  const chapters = state.narrationChapters || [];
  renderSkippedBanner(chapters);
  const generateAllBtn = document.getElementById("narration-generate-all-btn");
  const anyReady = chapters.some(c => c.status !== "not_chunked" && c.status !== "needs_rechunk" && c.status !== "done");
  generateAllBtn.disabled = chapters.length === 0 || !anyReady;

  for (const chapter of chapters) {
    const card = document.createElement("div");
    card.className = "ab-char-card";
    card.style.cssText = "flex-direction:column;align-items:stretch;gap:10px;cursor:default";

    // Stable hooks so a finished chapter can be updated in place mid-batch
    // (see JOB_UI.narration_batch.onEvent) without re-rendering the list.
    card.dataset.chapterLabel = chapter.label;
    const header = document.createElement("div");
    header.style.cssText = "display:flex;align-items:center;gap:8px";
    header.innerHTML = `
      <div style="font-weight:700;flex:1">Chapter ${chapter.label}</div>
      <span class="tag ${chapter.accepted ? "tag-accent-2" : (NARRATION_STATUS_TAG[chapter.status] || "tag-neutral")}" data-role="status">${chapter.accepted ? "finished" : chapter.status}</span>
      <span style="font-size:12px;color:var(--color-neutral-700)" data-role="chunks">${chapter.done_chunks}/${chapter.total_chunks} chunk(s)</span>
      ${skippedBadge(chapter)}
    `;

    // tts_unreachable is a server-down report, not a chapter problem -- it
    // says nothing about whether this chapter is chunked or has voices, so
    // it can't be generated from and mustn't be read as either.
    const ttsDown = chapter.status === "tts_unreachable";
    const notReady = chapter.status === "not_chunked" || chapter.status === "needs_rechunk" || ttsDown;
    const genBtn = document.createElement("button");
    genBtn.className = "btn btn-primary";
    genBtn.style.cssText = "padding:6px 14px;font-size:13px";
    genBtn.textContent = chapter.status === "done" || chapter.status === "partial" ? "Regenerate" : "Generate";
    if (notReady) {
      genBtn.disabled = true;
      if (ttsDown) genBtn.title = "The TTS server is unreachable -- start it (Start TTS, top of page) before generating";
      else genBtn.title = chapter.status === "not_chunked" ? "Run scene chunking for this chapter first (Step 2)" : "Re-run scene chunking for this chapter first (Step 2)";
    }
    header.appendChild(genBtn);

    // "Accepted" opts a chapter out of Generate all. For chapters whose
    // remaining failures provably cannot succeed (bare URLs in back matter
    // hit the runaway cap on every seed), retrying them every run is pure
    // cost -- but the chapter should still read as deliberate, not done.
    // Shown for every chapter, not just partial ones. "Finished" means "I
    // have listened to this and I am not going back" -- which is exactly the
    // thing you want to say about a chapter that already reads as done, and
    // the old condition made it unsayable for precisely those.
    {
      const acceptWrap = document.createElement("label");
      acceptWrap.style.cssText = "display:flex;align-items:center;gap:6px;font-size:12px;color:var(--color-neutral-700)";
      const acceptBtn = document.createElement("button");
      acceptBtn.className = "ab-toggle" + (chapter.accepted ? " on" : "");
      acceptBtn.innerHTML = '<span class="ab-toggle-knob"></span>';
      acceptBtn.title = "Mark finished -- excluded from Generate all, QC findings and any bulk regeneration. Reversible.";
      acceptBtn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        acceptBtn.disabled = true;
        try {
          const res = await fetch("/api/narration/accept-chapter", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ label: chapter.label, accepted: !chapter.accepted }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || "failed");
          state.narrationLoaded = false;
          await loadNarrationStatus();
        } catch (e) {
          alert(`Failed: ${e.message}`);
          acceptBtn.disabled = false;
        }
      });
      acceptWrap.appendChild(acceptBtn);
      acceptWrap.appendChild(document.createTextNode("finished"));
      // The header itself is the expand/collapse hit area (see below), so the
      // toggle must not double as "show details".
      acceptWrap.addEventListener("click", ev => ev.stopPropagation());
      header.appendChild(acceptWrap);
    }

    const playBtn = document.createElement("button");
    playBtn.className = "btn btn-secondary";
    playBtn.style.cssText = "padding:6px 14px;font-size:13px";
    playBtn.textContent = "▶ Play";
    playBtn.dataset.readOnlyOk = "1";
    playBtn.disabled = !chapter.has_audio;
    playBtn.addEventListener("click", () => {
      player.src = `/api/narration/audio?label=${encodeURIComponent(chapter.label)}&t=${Date.now()}`;
      player.style.display = "block";
      player.play();
    });
    header.appendChild(playBtn);

    // On demand, not part of the status payload: it decodes every short clip
    // in the chapter. Report-only -- it never regenerates anything (see
    // lib/audio_qc.py for why the rule hasn't earned that yet).
    const doubledBtn = document.createElement("button");
    doubledBtn.className = "btn btn-secondary";
    doubledBtn.style.cssText = "padding:6px 14px;font-size:13px";
    doubledBtn.textContent = "Check doubled";
    doubledBtn.title = "Find clips that say their text twice -- the runaway cap can't catch these, "
      + "because doubling a short clip still leaves it well under its length ceiling";
    doubledBtn.disabled = chapter.done_chunks === 0;
    doubledBtn.dataset.readOnlyOk = "1";  // reads rendered clips, writes nothing
    doubledBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      doubledBtn.disabled = true;
      const original = doubledBtn.textContent;
      doubledBtn.textContent = "Checking…";
      try {
        const r = await api(`/api/narration/doubled?label=${encodeURIComponent(chapter.label)}`);
        let box = card.querySelector(".ab-doubled-result");
        if (!box) {
          box = document.createElement("div");
          box.className = "ab-doubled-result ab-summary";
          box.style.cssText = "margin-top:8px;font-size:12px";
          card.appendChild(box);
        }
        if (!r.flagged.length) {
          box.style.borderColor = "var(--color-accent-2)";
          box.innerHTML = `No doubled clips found (${r.checked} short clip(s) checked of ${r.total_units}).`;
        } else {
          box.style.borderColor = "#fabd2f";
          box.innerHTML = `<strong>${r.flagged.length} clip(s) look doubled</strong> `
            + `(${r.checked} short clip(s) checked). Regenerate these by hand if they sound wrong:<br>`
            + r.flagged.map(f =>
                `&nbsp;&nbsp;#${f.index} <code>${escapeHtml(f.text)}</code> — ${f.seconds}s vs ${f.expected_seconds}s expected `
                + `(${f.duration_ratio}×), ${f.bursts} bursts where the text justifies ${f.text_segments}`
              ).join("<br>");
        }
      } catch (e) {
        alert(`Check failed: ${e.message}`);
      } finally {
        doubledBtn.disabled = false;
        doubledBtn.textContent = original;
      }
    });
    header.appendChild(doubledBtn);

    const hasDetails = chapter.failed_chunks.length || Object.keys(chapter.unmatched).length || Object.keys(chapter.blocked).length;
    const chevron = document.createElement("span");
    chevron.textContent = hasDetails ? "▾" : "";
    chevron.style.cssText = "font-weight:700;color:var(--color-accent-700);cursor:pointer;min-width:14px";
    header.appendChild(chevron);
    card.appendChild(header);

    if (hasDetails) {
      const body = document.createElement("div");
      body.style.cssText = "display:none;flex-direction:column;gap:6px;padding-top:8px;border-top:1px solid var(--color-divider);font-size:12px;color:var(--color-neutral-700)";
      const bits = [];
      if (chapter.failed_chunks.length) {
        bits.push(`<div><strong>Failed chunks:</strong> ${chapter.failed_chunks.map(f => `#${f.index} (${f.error || "unknown error"})`).join(", ")}</div>`);
      }
      if (Object.keys(chapter.unmatched).length) {
        bits.push(`<div><strong>Unmatched speakers:</strong> ${Object.entries(chapter.unmatched).map(([s, n]) => `${s} (${n} line(s))`).join(", ")}</div>`);
      }
      if (Object.keys(chapter.blocked).length) {
        bits.push(`<div><strong>Blocked characters:</strong> ${Object.entries(chapter.blocked).map(([c2, reason]) => `${c2}: ${reason}`).join("; ")}</div>`);
      }
      body.innerHTML = bits.join("");
      card.appendChild(body);
      header.addEventListener("click", (ev) => {
        if (ev.target === genBtn || ev.target === playBtn) return;
        body.style.display = body.style.display === "none" ? "flex" : "none";
      });
    }

    genBtn.addEventListener("click", async () => {
      genBtn.disabled = true;
      const originalLabel = genBtn.textContent;
      genBtn.textContent = "Generating…";
      try {
        const { job_id } = await api("/api/narration/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ label: chapter.label }),
        });
        await attachNeutralVoiceJob(job_id);
        state.narrationLoaded = false;
        await loadNarrationStatus();
      } catch (e) {
        alert(`Generate failed: ${e.message}`);
        genBtn.disabled = false;
        genBtn.textContent = originalLabel;
      }
    });

    listEl.appendChild(card);
  }
}

document.getElementById("narration-generate-all-btn").addEventListener("click", async () => {
  const btn = document.getElementById("narration-generate-all-btn");
  btn.disabled = true;
  document.getElementById("narration-summary").innerHTML = "";
  try {
    const { job_id } = await api("/api/narration/generate-all", { method: "POST" });
    attachJob("narration_batch", job_id);
  } catch (e) {
    document.getElementById("narration-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

document.getElementById("orphan-speakers-btn").addEventListener("click", async () => {
  const btn = document.getElementById("orphan-speakers-btn");
  btn.disabled = true;
  document.getElementById("orphan-speakers-summary").innerHTML = "";
  try {
    const { job_id } = await api("/api/narration/resolve-orphan-speakers", { method: "POST" });
    attachJob("orphan_speakers", job_id);
  } catch (e) {
    document.getElementById("orphan-speakers-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
  markDirtyChapters();  // survives a redraw of the list
});

// Scalar/short fields worth a per-field diff choice when merging. Aliases
// and chapters_present are deliberately excluded here -- they're unioned
// automatically instead (see openMergeModal), there's no real "conflict"
// to resolve for either. The enrichment fields (is_human onward) only
// show up as a row when at least one selected character actually has
// them -- most won't, if they haven't been through "Enrich voice
// profiles" yet.
// `type: "text"` fields (the free-text narrative ones) allow picking
// *multiple* source values, concatenated together -- e.g. two chapters'
// independently-written voice_description snippets both being worth
// keeping. Every other field stays single-pick: a character can't
// meaningfully have two "sex" values at once, and the enrichment fields
// (pitch etc.) come from a fixed vocabulary where picking one source's
// whole value makes more sense than blending text.
const MERGE_FIELDS = [
  { key: "name", label: "Name" },
  { key: "age", label: "Age" },
  { key: "sex", label: "Sex" },
  { key: "voice_description", label: "Voice description", type: "text" },
  { key: "character_arc", label: "Character arc", type: "text" },
  { key: "is_human", label: "Is human" },
  { key: "age_bucket", label: "Age bucket" },
  { key: "age_number", label: "Age number" },
  { key: "pitch", label: "Pitch" },
  { key: "pitch_source", label: "Pitch source" },
  { key: "characteristics", label: "Characteristics" },
  { key: "vocal_trait", label: "Vocal trait" },
];

// null means "nothing worth showing a chip for" -- an empty/"unknown"
// value shouldn't get its own diff option, there's nothing to pick.
// `keepUnknown` is for the name field specifically: a character literally
// named "Unknown" is exactly the case merge exists to clean up, so that
// value still needs to be pickable -- filtering it out the same way as an
// unset age/sex left no way to ever pick a name and merge became
// permanently stuck disabled.
function formatMergeFieldValue(v, { keepUnknown = false } = {}) {
  if (v === null || v === undefined) return null;
  if (Array.isArray(v)) return v.length ? v.join(", ") : null;
  if (typeof v === "boolean") return v ? "true" : "false";
  const s = String(v).trim();
  if (!s || (!keepUnknown && s.toLowerCase() === "unknown")) return null;
  return s;
}

// Perforce-style diff/merge: every field starts blank (discarded) rather
// than pre-picking a "best" candidate -- the point is a deliberate choice
// per field, including choosing to keep nothing, which is exactly what's
// needed to consolidate a pile of thin/junk characters into one entry
// without also keeping whichever one happened to have *a* non-"unknown"
// voice_description. Requested directly in place of the old one-click
// auto-merge (which always guessed "first non-unknown value wins").
function openMergeModal(indices) {
  const members = indices.map(i => state.characters[i]).filter(Boolean);
  if (members.length < 2) return;

  // Single-pick fields: picked[key] is a member index. Text fields:
  // picked[key] is a Set of member indices (order-independent -- joined in
  // member order at merge time, not click order).
  const picked = {};

  // Adopt mode: one member is the parent and survives VERBATIM, the rest
  // become aliases. Not just a convenience over picking every field by hand
  // -- it is the only safe way to merge a character that owns a voice.
  // MERGE_FIELDS is the field-picker's whole vocabulary and it does not
  // include voice_seed/voice_mode/archetype, so a hand-built merge starts
  // from {} and drops them with no chip to click and no warning. Live, that
  // meant merging anything into the Narrator silently discarded its
  // voice_seed -- the identity behind every narration clip in the book.
  // Spreading the parent object keeps whatever it has, including fields no
  // one thought to list here.
  let parentIdx = null;

  const aliases = [];
  for (const m of members) for (const a of m.aliases || []) if (!aliases.includes(a)) aliases.push(a);
  const chaptersPresent = Array.from(new Set(members.flatMap(m => m.chapters_present || []))).sort();

  const backdrop = document.createElement("div");
  backdrop.className = "ab-modal-backdrop";
  const modal = document.createElement("div");
  modal.className = "ab-modal";
  backdrop.appendChild(modal);

  function closeModal() {
    backdrop.remove();
    document.removeEventListener("keydown", onKeydown);
  }
  function onKeydown(ev) {
    if (ev.key === "Escape") closeModal();
  }
  document.addEventListener("keydown", onKeydown);
  backdrop.addEventListener("click", (ev) => {
    if (ev.target === backdrop) closeModal();
  });

  modal.innerHTML = `
    <div class="ab-modal-title">Merge ${members.length} characters</div>
    <div class="ab-modal-sub">Either <b>adopt into one character</b> -- it survives exactly as it is, including its voice, and the others
      become aliases of it -- or pick which character's value to keep per field, where unpicked fields are discarded rather than guessed.
      Voice description/character arc allow picking more than one source, concatenated. Aliases and chapters are combined automatically.</div>
    <div class="ab-diff-row"><div class="ab-diff-label">Auto-combined</div>
      <div class="ab-diff-auto">Aliases: ${aliases.join(", ") || "(none)"}<br>Chapters: ${chaptersPresent.join(", ") || "(none)"}</div>
    </div>
    <div class="ab-diff-row">
      <div class="ab-diff-label">Or merge as a brand-new name</div>
      <input class="input" id="merge-new-name" placeholder="Leave blank to use a picked name below instead">
    </div>`;

  const newNameRow = modal.querySelector("#merge-new-name").closest(".ab-diff-row");

  const parentRow = document.createElement("div");
  parentRow.className = "ab-diff-row";
  parentRow.innerHTML = `<div class="ab-diff-label">Adopt into</div>`;
  const parentOptions = document.createElement("div");
  parentOptions.className = "ab-diff-options";
  parentRow.appendChild(parentOptions);
  modal.insertBefore(parentRow, newNameRow);

  const rowsEl = document.createElement("div");
  rowsEl.style.cssText = "display:flex;flex-direction:column;gap:var(--space-3)";
  modal.appendChild(rowsEl);

  // Children keep nothing but their names, which become the parent's aliases
  // -- that is what makes their script lines resolve to the parent, since
  // resolve_chapter_units maps raw speaker labels through the alias index at
  // render time. The scripts themselves are never touched, so no re-chunk.
  function childAliasNames() {
    const parent = members[parentIdx];
    const out = aliases.slice();
    for (const m of members) {
      if (m === parent) continue;
      if (m.name && m.name !== parent.name && !out.includes(m.name)) out.push(m.name);
    }
    return out.filter(a => a !== parent.name);
  }

  function refreshMode() {
    const adopting = parentIdx !== null;
    rowsEl.style.display = adopting ? "none" : "";
    newNameRow.style.display = adopting ? "none" : "";
    acceptAsBtn.style.display = adopting ? "none" : "";
    acceptBtn.disabled = adopting ? false : picked.name === undefined;
    acceptBtn.textContent = adopting ? `Adopt into ${members[parentIdx].name}` : "Accept merge";
    parentRow.querySelector(".ab-diff-auto")?.remove();
    if (adopting) {
      const note = document.createElement("div");
      note.className = "ab-diff-auto";
      note.textContent = `${members[parentIdx].name} is kept as-is. Discarded and turned into aliases: ${childAliasNames()
        .filter(a => members.some(m => m.name === a)).join(", ")}`;
      parentRow.appendChild(note);
    }
  }

  members.forEach((m, i) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "ab-diff-chip";
    chip.textContent = m.name || "(unnamed)";
    chip.addEventListener("click", () => {
      const wasSelected = parentIdx === i;
      parentOptions.querySelectorAll(".ab-diff-chip").forEach(c => c.classList.remove("selected"));
      parentIdx = wasSelected ? null : i;
      if (!wasSelected) chip.classList.add("selected");
      refreshMode();
    });
    parentOptions.appendChild(chip);
  });

  const usedFields = MERGE_FIELDS.filter(f =>
    members.some(m => formatMergeFieldValue(m[f.key], { keepUnknown: f.key === "name" }) !== null)
  );

  const actions = document.createElement("div");
  actions.className = "ab-modal-actions";
  const cancelBtn = document.createElement("button");
  cancelBtn.className = "btn btn-secondary";
  cancelBtn.textContent = "Cancel";
  cancelBtn.onclick = closeModal;
  const acceptBtn = document.createElement("button");
  acceptBtn.className = "btn btn-primary";
  acceptBtn.textContent = "Accept merge";
  acceptBtn.disabled = true;
  const acceptAsBtn = document.createElement("button");
  acceptAsBtn.className = "btn btn-primary";
  acceptAsBtn.textContent = "Accept merge as new name";
  acceptAsBtn.disabled = true;

  const newNameInput = modal.querySelector("#merge-new-name");
  newNameInput.addEventListener("input", () => {
    acceptAsBtn.disabled = !newNameInput.value.trim();
  });

  for (const field of usedFields) {
    const row = document.createElement("div");
    row.className = "ab-diff-row";
    const label = document.createElement("div");
    label.className = "ab-diff-label";
    label.textContent = field.label;
    row.appendChild(label);
    const options = document.createElement("div");
    options.className = "ab-diff-options";
    row.appendChild(options);

    if (field.type === "text") picked[field.key] = new Set();

    const seenValues = new Set(); // skip a second chip for an identical value
    members.forEach((m, i) => {
      const display = formatMergeFieldValue(m[field.key], { keepUnknown: field.key === "name" });
      if (display === null || seenValues.has(display)) return;
      seenValues.add(display);
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "ab-diff-chip";
      chip.textContent = display;
      chip.addEventListener("click", () => {
        if (field.type === "text") {
          const set = picked[field.key];
          if (set.has(i)) { set.delete(i); chip.classList.remove("selected"); }
          else { set.add(i); chip.classList.add("selected"); }
        } else {
          const wasSelected = picked[field.key] === i;
          options.querySelectorAll(".ab-diff-chip").forEach(c => c.classList.remove("selected"));
          if (wasSelected) {
            delete picked[field.key];
          } else {
            picked[field.key] = i;
            chip.classList.add("selected");
          }
        }
        acceptBtn.disabled = parentIdx === null && picked.name === undefined;
      });
      options.appendChild(chip);
    });
    rowsEl.appendChild(row);
  }

  function buildMerged(nameOverride) {
    if (parentIdx !== null) {
      // Spread the whole parent, not a field-by-field copy -- see parentIdx's
      // comment: anything MERGE_FIELDS doesn't know about must survive.
      return { ...members[parentIdx], aliases: childAliasNames(), chapters_present: chaptersPresent };
    }
    const merged = { aliases, chapters_present: chaptersPresent };
    for (const field of usedFields) {
      if (field.type === "text") {
        const chosen = Array.from(picked[field.key]).sort((a, b) => a - b).map(i => members[i][field.key]);
        if (chosen.length) merged[field.key] = chosen.join(" ");
      } else if (picked[field.key] !== undefined) {
        merged[field.key] = members[picked[field.key]][field.key];
      }
    }
    if (nameOverride) merged.name = nameOverride;
    return merged;
  }

  async function submitMerge(merged, triggerBtn) {
    acceptBtn.disabled = true;
    acceptAsBtn.disabled = true;
    try {
      await api("/api/characters/merge", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ indices, merged }),
      });
      closeModal();
      document.getElementById("merge-btn").style.display = "none";
      await loadCharacters();
    } catch (e) {
      alert(`Merge failed: ${e.message}`);
      acceptBtn.disabled = parentIdx === null && picked.name === undefined;
      acceptAsBtn.disabled = !newNameInput.value.trim();
    }
  }

  acceptBtn.onclick = () => submitMerge(buildMerged());
  acceptAsBtn.onclick = () => submitMerge(buildMerged(newNameInput.value.trim()));

  actions.appendChild(cancelBtn);
  actions.appendChild(acceptAsBtn);
  actions.appendChild(acceptBtn);
  modal.appendChild(actions);

  document.body.appendChild(backdrop);
}

document.getElementById("merge-btn").addEventListener("click", () => {
  openMergeModal(Array.from(state.selected));
});

// -- Extend to Breeze ----------------------------------------------------------
// Text data made before Breeze existed lacks its fields: a voice design per
// character, a direction per script line. Shown in Breeze mode only, and only
// while something is missing.

function renderVocalEventsStatus(v) {
  const el = document.getElementById("vocal-events-status");
  if (!el || !v) return;
  const reworded = v.reworded || 0, below = v.below || 0;
  const total = v.done + reworded + below + v.stale + v.missing;
  const todo = reworded + below + v.stale + v.missing;
  el.innerHTML = `${v.done + reworded}/${total} chapter(s) done &mdash; ${v.events} event(s), ${v.implied} of them implied` +
    (reworded ? `; <b>${reworded}</b> chapter(s) with reworded lines (only those are checked again)` : "") +
    (below ? `; <b>${below}</b> chapter(s) need more for the density` : "") +
    (v.stale ? `; <b>${v.stale}</b> chapter(s) re-chunked, redone whole` : "") +
    (v.missing ? `; ${v.missing} not done yet` : "") + ".";
  document.getElementById("vocal-events-btn").disabled = !todo;
}

async function startVocalEvents(force) {
  const btn = document.getElementById("vocal-events-btn");
  btn.disabled = true;
  try {
    const effort = state.thinkingChunk ? "low" : "none";
    const { job_id } = await api(`/api/breeze/vocal-events?reasoning_effort=${effort}&force=${force}`, { method: "POST" });
    attachJob("vocal_events", job_id);
  } catch (e) {
    document.getElementById("vocal-events-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
}

document.getElementById("vocal-events-btn").addEventListener("click", () => startVocalEvents(false));
document.getElementById("vocal-events-redo-btn").addEventListener("click", () => {
  if (confirm("Recompute vocal events for every chapter? The current events are replaced.")) startVocalEvents(true);
});

async function loadBreezeReadiness() {
  const banner = document.getElementById("breeze-extend-banner");
  if (state.audioBackend !== "breeze") { banner.hidden = true; return; }
  let r;
  try {
    r = await api("/api/breeze/readiness");
  } catch {
    banner.hidden = true;                 // no book yet
    return;
  }
  renderVocalEventsStatus(r.vocal_events);
  const cast = r.cast.missing_design, lines = r.scripts.lines_missing;
  banner.hidden = !cast && !lines;
  const parts = [];
  if (cast) parts.push(`<b>${cast}</b> of ${r.cast.enriched} enriched character(s) have no Breeze voice design.`);
  if (lines) parts.push(`<b>${lines}</b> of ${r.scripts.lines_total} script line(s), in ${r.scripts.chapters_missing} chapter(s), have no direction.`);
  document.getElementById("breeze-extend-summary").innerHTML = parts.join("<br>") +
    `<div style="margin-top:4px">This book was processed before Breeze. Extending writes only the Breeze fields &mdash; ` +
    `drafted from what Qwen already has, then checked by the LLM &mdash; and changes no text, speaker or Qwen field.</div>`;
  document.getElementById("breeze-extend-cast-btn").disabled = !cast;
  document.getElementById("breeze-extend-scripts-btn").disabled = !lines;
}

document.getElementById("breeze-extend-cast-btn").addEventListener("click", async () => {
  const btn = document.getElementById("breeze-extend-cast-btn");
  btn.disabled = true;
  try {
    const effort = state.thinkingEnrich ? "low" : "none";
    const { job_id } = await api(`/api/characters/enrich?reasoning_effort=${effort}&extend_only=true`, { method: "POST" });
    attachJob("enrich", job_id);          // same job, same progress area as Enrich
  } catch (e) {
    document.getElementById("breeze-extend-job-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

document.getElementById("breeze-extend-scripts-btn").addEventListener("click", async () => {
  const btn = document.getElementById("breeze-extend-scripts-btn");
  btn.disabled = true;
  try {
    const effort = state.thinkingChunk ? "low" : "none";
    const { job_id } = await api(`/api/breeze/extend-scripts?reasoning_effort=${effort}`, { method: "POST" });
    attachJob("extend_directions", job_id);
  } catch (e) {
    document.getElementById("breeze-extend-job-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

document.getElementById("enrich-btn").addEventListener("click", async () => {
  const btn = document.getElementById("enrich-btn");
  btn.disabled = true;
  document.getElementById("enrich-summary").innerHTML = "";
  try {
    const enrichEffort = state.thinkingEnrich ? "low" : "none";
    const { job_id } = await api(`/api/characters/enrich?reasoning_effort=${enrichEffort}`, { method: "POST" });
    attachJob("enrich", job_id);
  } catch (e) {
    document.getElementById("enrich-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

// -- Step 2: scene chunking ------------------------------------------------------------

document.getElementById("chunk-btn").addEventListener("click", async () => {
  const btn = document.getElementById("chunk-btn");
  btn.disabled = true;
  document.getElementById("chunk-summary").innerHTML = "";
  try {
    const chunkEffort = state.thinkingChunk ? "low" : "none";
    const { job_id } = await api(`/api/chunking/run?reasoning_effort=${chunkEffort}`, { method: "POST" });
    attachJob("chunk", job_id);
  } catch (e) {
    document.getElementById("chunk-summary").innerHTML = `<div class="ab-summary">Failed: ${e.message}</div>`;
    btn.disabled = false;
  }
});

// -- init ------------------------------------------------------------

(async () => {
  const cfg = await refreshConfig();
  await restoreProjectSettings();
  refreshLLMSetupSummary();
  refreshAudioSetupSummaries();
  refreshEndpointsSummary();
  if (cfg.book_name) {
    document.getElementById("detect-chapters-btn").disabled = false;
    document.getElementById("reset-btn").disabled = false;
    setDropLoaded(cfg.book_name, null);
    const { chapters: existingChapters } = await api("/api/chapters");
    if (existingChapters) renderChapters(existingChapters);
    await loadCharacters();
    if (state.characters.length) document.getElementById("enrich-btn").disabled = false;
    await checkResumable(cfg.book_name);
    await reattachActiveJobs(cfg.book_name);
    await loadHygiene();
    refreshIdentityBadge();
  }
  showStep(0);
  pollStatus();
})();

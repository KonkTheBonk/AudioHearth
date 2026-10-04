// Entry point: wire the frame, load the project, route between steps.
// A step's page is a module in pages/ exporting render(container, ctx);
// steps not built yet fall back to pages/placeholder.js.

import { $, log, on, wireGlobal } from "./core.js";
import { reattachActive } from "./jobs.js";
import { STEPS, loadProject, setActiveStep, startShell, summary } from "./shell.js";
import * as placeholder from "./pages/placeholder.js";
import * as booth from "./pages/booth.js";
import * as exportPage from "./pages/export.js";
import * as importPage from "./pages/import.js";
import * as text from "./pages/text.js";
import * as voices from "./pages/voices.js";
import * as packs from "./pages/packs.js";

const PAGES = { import: importPage, text, voices, packs, booth, export: exportPage };   // id -> module; the rest are placeholders until built

const LAST = "v2.step";
function stepFromHash() {
  const id = location.hash.replace(/^#\/?/, "");
  if (STEPS.some(s => s.id === id)) return id;
  try { return localStorage.getItem(LAST) || "import"; } catch { return "import"; }
}

let current = null;
async function route() {
  const id = stepFromHash();
  if (summary.steps[id]?.state === "skipped") { location.hash = "#/booth"; return; }
  current = id;
  try { localStorage.setItem(LAST, id); } catch { /* private window */ }
  setActiveStep(id);
  const step = STEPS.find(s => s.id === id);
  const page = PAGES[id] || placeholder;
  // A fresh container per visit: pages decide whether they are still showing
  // by whether their container is still in the document, so a late redraw
  // from the page just left can never land on this one.
  const content = $("#content");
  content.innerHTML = "";
  const host = document.createElement("div");
  content.appendChild(host);
  window.scrollTo(0, 0);
  try {
    await page.render(host, { step });
  } catch (e) {
    host.innerHTML = `<div class="callout warn">${e.message}</div>`;
    log(`Step ${step.n} failed to draw: ${e.message}`, "err");
  }
}

$("#steps").addEventListener("click", e => {
  const btn = e.target.closest("[data-step]");
  if (btn && !btn.disabled) location.hash = `#/${btn.dataset.step}`;
});
window.addEventListener("hashchange", route);
// A step whose data changed underneath it redraws (job finished, other tab).
on("summary", () => { if (current && !PAGES[current]) route(); });
on("backend", () => route());

wireGlobal();
startShell();
try {
  await loadProject();
} catch (e) {
  log(`Could not load the project: ${e.message}`, "err");
}
await route();
reattachActive();

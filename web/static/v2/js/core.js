// Shared plumbing for every v2 page: the API call, escaping, menus, tips,
// the modal, toasts and the console. Pages import what they need; nothing
// here knows about a particular step.

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

export function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
}

// Markup from data (issue #30): html`...` escapes every value put into it,
// unless the value is itself html`...` or raw(...) -- so a value is text by
// default, and markup only when it was BUILT as markup. Most of what the pages
// show is LLM output over a user-supplied book; an unescaped ${} was stored
// XSS. Arrays render item by item (no .join("")); null, undefined and false
// render nothing. The result is an object: assign it to innerHTML, or put it
// in another html`...`. Joining it into a string with + or .join() makes it
// TEXT again -- tests/test_html_escaping.py checks the source for that.
class Html {
  constructor(s) { this.s = s; }
  toString() { return this.s; }
}
function part(value) {
  if (value instanceof Html) return value.s;
  if (Array.isArray(value)) return value.map(part).join("");
  if (value === null || value === undefined || value === false) return "";
  return esc(value);
}
export function html(strings, ...values) {
  let out = strings[0];
  for (let i = 0; i < values.length; i++) out += part(values[i]) + strings[i + 1];
  return new Html(out);
}
// Markup this code wrote itself (icons) or that was escaped on the way in
// (script_marks.js). Never a server value.
export const raw = s => new Html(String(s ?? ""));
// items.join(sep) for markup: each item and the separator escaped unless
// html. Empty -> "" (falsy, like the string it replaces), so a
// `joinHtml(rows, "") || html\`<div class="empty">...\`` fallback still works.
export function joinHtml(items, sep = ",") {
  const s = items.map(part).join(part(sep));
  return s ? new Html(s) : "";
}

// Same error flattening as the classic app's api(): FastAPI returns
// validation errors as a LIST, which stringifies to "[object Object]".
export async function api(path, opts = {}) {
  const init = { ...opts };
  if (init.json !== undefined) {
    init.method = init.method || "POST";
    init.headers = { "Content-Type": "application/json", ...(init.headers || {}) };
    init.body = JSON.stringify(init.json);
    delete init.json;
  }
  const res = await fetch(path, init);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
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
    const error = new Error(message || `${res.status} ${res.statusText}`);
    error.status = res.status;
    throw error;
  }
  if (init.method && init.method !== "GET" && !path.startsWith("/api/undo")) emit("changed");
  return res.json();
}

// One event bus for the app: "project" (loaded project changed), "backend",
// "job-done" ({kind, payload}), "changed" (a request that may change the book
// succeeded), "undone" (the book went back or forward), "status" (the polled /api/status).
export const bus = new EventTarget();
export const emit = (name, detail) => bus.dispatchEvent(new CustomEvent(name, { detail }));
export const on = (name, fn) => bus.addEventListener(name, e => fn(e.detail));

export const app = { readOnly: false, config: null, projects: null, backend: "qwen", settings: null };

// A stage's thinking switch starts where it was last run (the server records
// each stage's reasoning_effort in the project), else at the stage's default.
export function thinkingDefault(stage, fallback) {
  const effort = app.settings?.stages?.[stage]?.reasoning_effort;
  return effort === undefined ? fallback : effort !== "none";
}

export const I = {
  play: raw('<svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><path d="M7 4v16l13-8z"/></svg>'),
  pause: raw('<svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14"/><rect x="14" y="5" width="4" height="14"/></svg>'),
  dots: raw('<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>'),
  search: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></svg>'),
  warn: raw('<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0zM12 9v4M12 17h.01"/></svg>'),
  info: raw('<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>'),
  gear: raw('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>'),
  chev: raw('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="m6 9 6 6 6-6"/></svg>'),
  right: raw('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="m9 6 6 6-6 6"/></svg>'),
  check: raw('<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2"><path d="M20 6 9 17l-5-5"/></svg>'),
  chip: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M9 9h6v6H9zM9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/></svg>'),
  mic: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v4"/></svg>'),
  wave: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M2 12h3l3-8 4 16 3-8h7"/></svg>'),
  servers: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><path d="M6 6.5h.01M6 17.5h.01"/></svg>'),
  doc: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/></svg>'),
  update: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>'),
  folder: raw('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>'),
};

export const tip = text => html`<button class="tip" data-tip="${text}">?</button>`;

// A name always gets the same of the three palette tones.
export function avatarTone(name) {
  let h = 0;
  for (const ch of String(name || "")) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return `t${h % 3}`;
}
export const avatar = (name, lg) =>
  html`<div class="avatar ${avatarTone(name)}${lg ? " lg" : ""}">${(String(name || "?").trim()[0] || "?").toUpperCase()}</div>`;

export function formatDuration(seconds) {
  seconds = Math.max(0, Math.round(seconds || 0));
  const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
  if (h) return `${h} h ${String(m).padStart(2, "0")} min`;
  if (m) return `${m} min ${String(s).padStart(2, "0")} s`;
  return `${s} s`;
}

// -- console --------------------------------------------------------------
export function log(message, cls = "") {
  const pre = $("#console-pre");
  const line = document.createElement("div");
  const ts = new Date().toTimeString().slice(0, 8);
  line.innerHTML = html`<span class="ts">${ts}</span> <span class="${cls}">${message}</span>`;
  pre.appendChild(line);
  while (pre.childElementCount > 2000) pre.firstElementChild.remove();
  pre.scrollTop = pre.scrollHeight;
}

// -- toast ----------------------------------------------------------------
export function toast(message) {
  const t = $("#toast");
  t.textContent = message;
  t.classList.add("show");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("show"), 2600);
}

// -- menus ----------------------------------------------------------------
export function closeMenus() { $$(".menu.open").forEach(m => m.classList.remove("open")); }

export function openMenu(menu, anchor, alignRight = true) {
  closeMenus();
  menu.classList.add("open");
  const r = anchor.getBoundingClientRect();
  const w = menu.offsetWidth;
  const left = alignRight ? Math.max(8, r.right - w) : Math.min(r.left, window.innerWidth - w - 8);
  menu.style.left = `${left}px`;
  menu.style.top = `${r.bottom + 6}px`;
}

// -- modal ----------------------------------------------------------------
// openModal({title, lede, body, footer, wide}) -> the modal element. Buttons
// with data-close close it. confirmDialog resolves true/false.
export function openModal({ title, lede = "", body = "", footer = "", wide = false }) {
  // A new element every time. The listeners a panel adds to it go with it: on
  // one shared element they stayed, so the second merge also sent the first
  // one again, by list positions that had since become other characters
  // (2026-12-28: 4 merges ran as 15 and swallowed 11 unrelated entries).
  const old = $("#modal"), el = old.cloneNode(false);
  old.replaceWith(el);
  el.className = "modal" + (wide ? " wide" : "");
  el.innerHTML = html`<div class="modal-h"><div style="flex:1"><h2>${title}</h2>${lede ? html`<p>${lede}</p>` : ""}</div>
      <button class="btn sm icon ghost" data-close title="Close">✕</button></div>
    ${body ? html`<div class="modal-b">${body}</div>` : ""}
    ${footer ? html`<div class="modal-f">${footer}</div>` : ""}`;
  $("#scrim").classList.add("open");
  return el;
}
export function closeModal() {
  $("#scrim").classList.remove("open");
  const resolve = closeModal._pending;
  closeModal._pending = null;
  if (resolve) resolve(false);
}

// busy(title, text) -> stop(). A blocking overlay for a wait the user caused
// and cannot cut short -- a project or backend switch recreates containers
// for 5-30 s. Its own element, so Escape and the modal scrim cannot close it.
export function busy(title, text = "") {
  const el = document.createElement("div");
  el.className = "scrim open busy-scrim";
  el.innerHTML = html`<div class="modal busy" role="alertdialog" aria-busy="true"><div class="modal-h"><span class="spinner"></span>
    <div style="flex:1"><h2>${title}</h2>${text ? html`<p>${text}</p>` : ""}<p class="busy-elapsed mono"></p></div></div></div>`;
  document.body.append(el);
  const started = Date.now(), out = el.querySelector(".busy-elapsed");
  const timer = setInterval(() => { out.textContent = `${Math.round((Date.now() - started) / 1000)} s`; }, 1000);
  return () => { clearInterval(timer); el.remove(); };
}

export function confirmDialog({ title, text, confirm = "Confirm", danger = false }) {
  return new Promise(resolve => {
    const el = openModal({
      title,
      body: html`<p class="confirm-text">${text}</p>`,
      footer: html`<button class="btn" data-close>Cancel</button>
               <button class="btn ${danger ? "danger" : "primary"}" data-confirm>${confirm}</button>`,
    });
    closeModal._pending = resolve;
    $("[data-confirm]", el).addEventListener("click", () => {
      closeModal._pending = null;
      $("#scrim").classList.remove("open");
      resolve(true);
    });
  });
}

// -- global wiring: menus, tips, modal close, console toggle --------------
export function wireGlobal() {
  document.addEventListener("click", e => {
    const opener = e.target.closest("[data-menu]");
    if (opener) {
      e.stopPropagation();
      const menu = document.getElementById(opener.dataset.menu);
      if (menu.classList.contains("open")) { closeMenus(); return; }
      menu.dispatchEvent(new Event("menu-open"));
      openMenu(menu, opener, opener.id !== "project-card");
      return;
    }
    if (!e.target.closest(".menu")) closeMenus();
    if (e.target.closest("[data-close]") || e.target.id === "scrim") closeModal();
  });
  document.addEventListener("keydown", e => {
    if (e.key === "Escape") { closeMenus(); closeModal(); }
    if (e.key === "`" && !e.target.closest("input, textarea, select")) toggleConsole();
  });
  $("#console-toggle").addEventListener("click", toggleConsole);

  // Tips work on hover AND focus/tap, so they reach keyboard and touch users.
  const pop = $("#tip-pop");
  const show = btn => {
    pop.textContent = btn.dataset.tip;
    pop.style.display = "block";
    const r = btn.getBoundingClientRect();
    pop.style.left = `${Math.min(r.left, window.innerWidth - pop.offsetWidth - 12)}px`;
    pop.style.top = `${r.bottom + 8}px`;
  };
  const hide = () => { pop.style.display = "none"; };
  document.addEventListener("mouseover", e => { const b = e.target.closest(".tip"); b ? show(b) : hide(); });
  document.addEventListener("focusin", e => { const b = e.target.closest(".tip"); if (b) show(b); });
  document.addEventListener("focusout", hide);
  window.addEventListener("scroll", hide, { passive: true });
}

export function toggleConsole() {
  const c = $("#console");
  c.classList.toggle("open");
  document.documentElement.style.setProperty("--dock-h", c.classList.contains("open") ? "220px" : "0px");
}

// Read-only: the server refuses every change anyway (web/access.py); this
// only greys out what would 403, so a visitor sees why instead of clicking.
// Deny-by-default in v2.css -- a button that is safe carries data-ro-ok.
export function applyReadOnly(on) {
  app.readOnly = !!on;
  document.body.classList.toggle("ro", app.readOnly);
  $("#readonly-banner").classList.toggle("hidden", !app.readOnly);
}

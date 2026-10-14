// The job dock: one place that follows every long stage. A job's event
// history is replayed by the server over SSE, so attaching late (a reload,
// another tab) shows the same progress as having watched from the start.

import { $, api, confirmDialog, emit, formatDuration, log, on } from "./core.js";

const KIND_LABELS = {   // every kind web/server.py passes to _start_job
  crawl: "Importing from link", crawl_check: "Checking the serial", crawl_apply: "Adding new chapters",
  crawl_chapter: "Refreshing a chapter", migrate: "Moving into a project folder", restore: "Restoring a project",
  archive: "Archiving the project", extract: "Extracting characters", reconsolidate: "Re-consolidating characters",
  enrich: "Enriching voice profiles", chunk: "Scene chunking", enhance: "Rewrite pass",
  extend_directions: "Extending scripts to Breeze", vocal_events: "Adding vocal events",
  narrator: "Analysing the narrator", narrator_directions: "Redoing the narrator's directions",
  orphan_speakers: "Assigning fallback voices", resolve_speakers: "Resolving speakers",
  voice_gen: "Generating a voice", voice_gen_batch: "Generating voices", voice_import: "Importing voices",
  discard_voices: "Discarding supporting voices", archetype_single: "Generating an archetype voice",
  archetype_pool_batch: "Generating archetype voices", pool_clip: "Generating a pool clip",
  pool_clip_batch: "Generating the emotion pool", emotion_pack: "Converting an emotion pack",
  emotion_pack_batch: "Converting emotion packs", emotion_pack_clip: "Converting one emotion clip",
  narration: "Narrating a chapter", narration_batch: "Narrating", qc_pass: "QC pass",
  reassemble: "Re-assembling chapters", repair_endings: "Repairing clip endings", export: "Exporting", noise_check: "Checking noise in pauses",
  denoise: "Denoising pauses",
};
export const jobLabel = kind => KIND_LABELS[kind] || (kind ? kind.replace(/_/g, " ") : "Job");

const running = new Map();   // job_id -> {kind, label, source, ...}
let shown = null;            // the job the dock is showing

function render() {
  // The server runs one job per book at a time, so while one runs every
  // control that would start another is greyed out (v2.css) instead of
  // answering with a 409 when pressed.
  document.body.classList.toggle("job-running", running.size > 0);
  const job = shown && running.get(shown);
  const dot = $("#job-dot"), title = $("#job-title"), detail = $("#job-detail");
  const prog = $("#job-prog"), cancel = $("#job-cancel");
  if (!job) {
    dot.className = "dot";
    title.textContent = "No job running";
    detail.textContent = "Long stages run here; reloading the page re-attaches.";
    detail.classList.add("idle");
    prog.classList.add("hidden");
    cancel.classList.add("hidden");
    return;
  }
  dot.className = "dot busy";
  const others = running.size - 1;
  title.textContent = job.label + (others > 0 ? ` (+${others} more)` : "");
  detail.classList.remove("idle");
  detail.textContent = job.detail || "starting…";
  prog.classList.toggle("hidden", !job.total);
  if (job.total) prog.querySelector("i").style.width = `${Math.min(100, progress(job).fraction * 100)}%`;
  cancel.classList.remove("hidden");
  cancel.disabled = !!job.cancelling;
  cancel.textContent = job.cancelling ? "Cancelling…" : "Cancel";
}

$("#job-cancel").addEventListener("click", async () => {
  const job = shown && running.get(shown);
  if (!job) return;
  const ok = await confirmDialog({
    title: "Cancel this job?",
    text: "It stops at the next checkpoint, not instantly -- with N workers, up to N units in flight finish first.\n\n"
        + "Everything already finished is saved and skipped when you run it again. Nothing completed is lost.",
    confirm: "Cancel the job", danger: true,
  });
  if (!ok) return;
  job.cancelling = true;
  render();
  try {
    await api(`/api/jobs/${job.id}/cancel`, { method: "POST" });
    log("Cancel requested -- stopping at the next checkpoint. Finished units are saved.", "warn");
  } catch (e) {
    job.cancelling = false;
    log(`Cancel failed: ${e.message}`, "err");
    render();
  }
});

// What the bar shows: only the work THIS run does. A resumable stage counts
// its already-done units in current/total and states them once as `skipped`;
// measured from 0, one new chapter of 32 opened at 97% and sat there until it
// finished, which read as a freeze. Units in flight add the fraction their
// own events report (`done` when sent as a step starts, else `current`).
function progress(job) {
  const base = job.base ? job.base.skipped : 0;
  const todo = Math.max(0, job.total - base);
  let inflight = 0;
  for (const share of job.inflight.values()) inflight += share;
  const done = Math.min(todo, Math.max(0, job.current - base) + inflight);
  return { base, todo, done, fraction: todo ? done / todo : 1 };
}

function describe(job) {
  const { base, todo, done } = progress(job);
  const elapsed = (Date.now() - job.startedAt) / 1000;
  const eta = done > 0 && elapsed >= 3 ? ` · ~${formatDuration((todo - done) / (done / elapsed))} left` : "";
  const already = base ? ` · ${base} already done` : "";
  return `${Math.max(0, job.current - base)}/${todo}${already} · ${formatDuration(elapsed)} elapsed${eta}`;
}

// Follow one job. Resolves with the server's final payload ({status, ...}).
export function attach(jobId, kind, label) {
  if (running.has(jobId)) return running.get(jobId).done;
  const job = { id: jobId, kind, label: label || jobLabel(kind), current: 0, total: 0, detail: "", startedAt: Date.now(),
                summaries: [],      // each phase's "_complete" event: what the run reports about itself
                base: null,         // {skipped, total}: the baseline a resumable stage declared
                inflight: new Map() };   // unit -> fraction of it done, while it runs
  running.set(jobId, job);
  shown = jobId;
  render();
  job.done = new Promise(resolve => {
    const source = new EventSource(`/api/jobs/${jobId}/events`);
    job.source = source;
    let tick = null;
    source.onmessage = ev => {
      const event = JSON.parse(ev.data);
      if (event.message) log(event.message);
      // Per-unit progress inside a parallel stage carries `unit`; it is not
      // the job's progress (see the classic runJob for why), so it only
      // feeds the detail line.
      if (event.unit_done) job.inflight.delete(event.unit_done);
      if (event.unit && event.total) {
        const finished = event.done ?? event.current ?? 0;
        job.inflight.set(event.unit, Math.max(0, Math.min(1, finished / event.total)));
        job.detail = `${event.unit} ${event.current || 0}/${event.total}` + (job.total ? ` · ${describe(job)}` : "");
      } else if (event.total) {
        clearInterval(tick); tick = null;
        if (typeof event.skipped === "number") job.base = { skipped: event.skipped, total: event.total };
        else if (job.base && job.base.total !== event.total) job.base = null;   // the next phase counts something else
        if (event.total !== job.total) job.inflight.clear();
        job.current = event.current || 0;
        job.total = event.total;
        job.detail = describe(job);
      } else if (event.phase && event.phase.endsWith("_running")) {
        // One long call with no steps (B1 clustering): show elapsed time.
        const since = Date.now(), what = event.message || event.phase;
        clearInterval(tick);
        tick = setInterval(() => { job.detail = `${what} -- ${formatDuration((Date.now() - since) / 1000)}`; render(); }, 1000);
      } else if (event.message) {
        job.detail = event.message;
      }
      if (event.phase && event.phase.endsWith("_complete")) job.summaries.push(event);
      emit("job-event", { id: jobId, kind, event });
      render();
    };
    source.addEventListener("done", ev => {
      const payload = JSON.parse(ev.data);
      payload.summaries = job.summaries;
      source.close();
      clearInterval(tick);
      finish(jobId, payload);
      resolve(payload);
    });
    source.onerror = () => {
      // The stream closes when the server restarts; the job died with it.
      source.close();
      clearInterval(tick);
      if (running.has(jobId)) {
        const payload = { status: "failed", error: "Lost the connection to the server." };
        finish(jobId, payload);
        resolve(payload);
      }
    };
  });
  return job.done;
}

function finish(jobId, payload) {
  const job = running.get(jobId);
  running.delete(jobId);
  if (shown === jobId) shown = running.keys().next().value || null;
  render();
  if (payload.status === "failed") log(`${job.label} failed: ${payload.error}`, "err");
  else if (payload.status === "cancelled") log(`${job.label} cancelled. Finished work is saved.`, "warn");
  else log(`${job.label} finished.`, "ok");
  emit("job-done", { id: jobId, kind: job.kind, payload });
}

// POST to start a job, then follow it. Returns the final payload.
export async function start(path, body, kind, label) {
  const { job_id } = await api(path, { json: body || {} });
  return attach(job_id, kind, label);
}

export async function reattachActive() {
  try {
    const { jobs } = await api("/api/jobs/active");
    for (const { job_id, kind } of jobs) attach(job_id, kind);
  } catch (e) {
    log(`Could not list running jobs: ${e.message}`, "err");
  }
}

export const anyRunning = () => running.size > 0;

// A job started from another tab or browser was only found on page load.
// The status poll counts running jobs; when it sees more than this page
// follows, pick them up. Throttled: a refused attach must not retry every poll.
let lastLook = 0;
on("status", s => {
  if (!s || (s.active_jobs || 0) <= running.size || Date.now() - lastLook < 5000) return;
  lastLook = Date.now();
  reattachActive();
});

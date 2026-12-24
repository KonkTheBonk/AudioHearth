"use strict";
// The setup wizard's state and steps, run in the main process for the setup
// page (pages/setup.html). No Electron import: main.js hands in what needs it
// (the folder dialog, progress events) and wires the IPC.
//
// Steps, each recorded in <userData>/setup.json as it completes, so closing the
// window mid-setup comes back to the same place:
//   hardware -> engine -> folders -> install (files, network, pull, start, checks)
//   -> models (licences, downloads) -> check (one real job per server) -> done
// Done = install.json written; from then on the app starts that install.
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const hardware = require("./hardware");
const engineCheck = require("./engine");
const compose = require("./compose");
const deploy = require("./deploy");
const registry = require("./registry");
const models = require("./models");
const smoke = require("./smoke");
const updates = require("./update");
const storage = require("./storage");
const { defaultSocketPath } = require("../controller");

const STEPS = ["role", "hardware", "engine", "folders", "install", "models", "check", "done"];

// What setup ticks to begin with: the LLM and Breeze, on every card that can
// run them. Qwen3-TTS and seed-vc are the user's to add -- with everything
// ticked a new user was offered 71 GB of downloads. Qwen is the voice engine
// only where no card can run Breeze.
function defaultSelection(cards) {
  const can = (card, kind) => !!(card.capabilities[kind] && card.capabilities[kind].ok);
  const voice = cards.some(c => can(c, "breeze")) ? "breeze" : "tts";
  return Object.fromEntries(cards.map(c => [c.id, ["llm", voice].filter(k => can(c, k))]));
}

// What a finished setup is, for leave(): everything the steps can change
// before Install does anything.
const CHOICES = ["step", "role", "cards", "selection", "engine", "engineCheck", "installDir", "booksDir", "mirrorDir",
  "storage", "foldersError", "installError", "modelsError", "checkResults"];
function restored(state) {
  const { before, ...rest } = state;
  if (!before) return state;
  for (const key of CHOICES) if (key in before) rest[key] = before[key]; else delete rest[key];
  return rest;
}

class Wizard {
  // images: the release's images.json. paths: {progress, install} files.
  // emit(event, payload): progress to the page.
  constructor({ images, progressFile, installFile, appVersion, emit = () => {} }) {
    Object.assign(this, { images, progressFile, installFile, appVersion, emit });
    this.state = this.load();
    // A retry finishes the attempted release, even if the channel moved meanwhile.
    if (this.state.updatePending && this.state.updatePending.version === 1) this.images = this.state.updatePending.images;
    this.abort = null;
    this.updateVerified = false;
  }

  load() {
    let state;
    try { state = JSON.parse(fs.readFileSync(this.progressFile, "utf8")); } catch { return { step: "role" }; }
    state = restored(state);               // setup was reopened and the app closed: nothing was installed
    // Before every install could take both roles, a worker's booksDir WAS its
    // mirror: it has no Books folder yet (switchRole asks for one).
    if (state.installDir && state.booksDir && !state.mirrorDir
        && path.resolve(state.booksDir) === path.join(path.resolve(state.installDir), "mirror")) {
      state.mirrorDir = path.resolve(state.booksDir);
      state.booksDir = null;
    }
    return state;
  }

  save(patch = {}) {
    Object.assign(this.state, patch);
    fs.mkdirSync(path.dirname(this.progressFile), { recursive: true });
    fs.writeFileSync(`${this.progressFile}.tmp`, JSON.stringify(this.state, null, 2));
    fs.renameSync(`${this.progressFile}.tmp`, this.progressFile);
    return this.view();
  }

  // What the page shows: the state plus what it needs to draw each step.
  view() {
    const s = this.state;
    return { ...s, steps: STEPS, appVersion: this.appVersion, defaults: this.defaults(),
      sizes: this.sizes(), licences: s.selection ? models.licences({ models: this.images.models }, this.kinds()) : [] };
  }

  defaults() {
    return { installDir: path.join(os.homedir(), ".local", "share", "audiohearth"),
      booksDir: path.join(os.homedir(), "Audiobooks") };
  }

  kinds() {
    return [...new Set(Object.values(this.state.selection || {}).flat())];
  }

  chosenCards() {
    return (this.state.cards || []).map(c => ({ ...c, kinds: (this.state.selection || {})[c.id] || [] }))
      .filter(c => c.kinds.length);
  }

  // Bytes on disk: the images to pull (unpacked) and the models to download.
  sizes() {
    const cards = this.chosenCards();
    const vendors = new Set(cards.map(c => c.vendor));
    const kindImage = { llm: "llm", tts: "qwen", seed_vc: "seed-vc", breeze: "breeze" };
    const wanted = new Set(cards.flatMap(c => c.kinds.map(k => `${kindImage[k]}:${c.vendor}`)));
    const images = (this.images.images || []).filter(i => i.kind === "studio" || wanted.has(`${i.kind}:${i.vendor}`))
      .reduce((a, i) => a + (i.size || 0), 0);
    const modelBytes = this.kinds().length ? models.files({ models: this.images.models }, this.kinds(), "/m").reduce((a, f) => a + f.size, 0) : 0;
    return { images, models: modelBytes, vendors: [...vendors] };
  }

  // -- steps --------------------------------------------------------------

  // "studio": this computer runs AudioHearth. "worker": it lends its
  // cards to another one (local/Worker_Plan.md).
  chooseRole(role) {
    if (!["studio", "worker"].includes(role)) throw new Error(`Unknown role ${role}.`);
    return this.save({ role, step: "hardware" });
  }

  get worker() { return this.state.role === "worker"; }

  // What a role's model servers mount as /projects: the Books folder for
  // "studio", the agent's mirror for "worker". Always two folders: a mirror
  // inside the books would put the other computer's files among this one's.
  mirrorDir() {
    return this.state.mirrorDir || (this.state.installDir ? path.join(path.resolve(this.state.installDir), "mirror") : null);
  }
  servedDir(role = this.state.role) {
    return role === "worker" ? this.mirrorDir() : this.state.booksDir;
  }

  async scan() {
    const cards = await hardware.scan();
    const withCaps = cards.map(c => ({ ...c, capabilities: hardware.capabilities(c, this.images) }));
    const selection = this.state.selection || defaultSelection(withCaps);
    return this.save({ cards: withCaps, selection });
  }

  // Whether any card here can run the LLM at all. An 8 GB card cannot hold the
  // model's weights; such a computer gets its LLM from a worker (#25).
  llmPossible() {
    return (this.state.cards || []).some(c => c.capabilities && c.capabilities.llm && c.capabilities.llm.ok);
  }

  // Only what each card can run; anything else in `selection` is dropped.
  clean(selection) {
    const clean = {};
    for (const card of this.state.cards || []) {
      const allowed = Object.entries(card.capabilities).filter(([, v]) => v.ok).map(([k]) => k);
      clean[card.id] = ((selection || {})[card.id] || []).filter(k => allowed.includes(k));
    }
    return clean;
  }

  // The boxes as ticked so far: kept, so the sizes follow; not yet a choice.
  preview(selection) {
    return this.save({ selection: this.clean(selection) });
  }

  choose(selection) {
    const clean = this.clean(selection);
    const kinds = Object.values(clean).flat();
    // No card here can hold the LLM (about 10 GB): setup still goes on, and
    // the text steps use the LLM of a computer that lends its cards (#25).
    if (!kinds.includes("llm") && this.llmPossible()) throw new Error("Choose a card for the LLM -- every book needs it.");
    if (!kinds.includes("breeze") && !kinds.includes("tts")) throw new Error("Choose a card for a voice engine: Breeze TTS 2 or Qwen3-TTS.");
    if (kinds.includes("seed_vc") && !kinds.includes("tts")) throw new Error("seed-vc works with Qwen3-TTS only; choose Qwen3-TTS too, or untick seed-vc.");
    return this.save({ selection: clean, step: "engine" });
  }

  async checkEngine(engine) {
    const result = await engineCheck.check(engine, this.chosenCards(), undefined,
      { agentPort: this.worker ? compose.AGENT_PORT : null });
    // Notes (a firewall that cannot be asked) keep the step open to be read.
    return this.save({ engine, engineCheck: result, step: result.ok && !result.warnings.length ? "folders" : "engine" });
  }

  acceptEngine() {
    if (!(this.state.engineCheck && this.state.engineCheck.ok)) throw new Error("The engine check has not passed.");
    return this.save({ step: "folders" });
  }

  async folders({ installDir, booksDir, advance = true }) {
    // Every install can take either role (the app asks each launch), so even a
    // worker-first setup keeps a Books folder for the days it makes audiobooks.
    // A worker's servers serve the mirror the agent fills, <install>/mirror.
    for (const [label, dir] of [["install", installDir], ["books", booksDir]]) {
      if (!dir || !path.isAbsolute(dir)) throw new Error(`The ${label} folder must be a full path.`);
    }
    const mirrorDir = path.join(path.resolve(installDir), "mirror");
    if (path.resolve(installDir) === path.resolve(booksDir)) throw new Error("Use two different folders.");
    if (path.resolve(booksDir) === mirrorDir) throw new Error("The Books folder cannot be the install folder's mirror: that is where another computer's files go when this one lends its cards.");
    fs.mkdirSync(installDir, { recursive: true });
    fs.mkdirSync(booksDir, { recursive: true });
    if (this.worker) fs.mkdirSync(mirrorDir, { recursive: true });
    const capacity = await this.storagePreflight({ installDir, booksDir: this.worker ? mirrorDir : booksDir });
    return this.save({ installDir: path.resolve(installDir), booksDir: path.resolve(booksDir), mirrorDir, storage: capacity,
      foldersError: capacity.messages.join("\n") || null, step: advance && capacity.status !== "insufficient" ? "install" : "folders" });
  }

  // Public to update orchestration too: H1 owns update() and can call this
  // before its first mutation. Always refresh, rather than trust saved capacity.
  async storagePreflight({ installDir = this.state.installDir, booksDir = this.servedDir() } = {}) {
    const refs = new Set(this.refs());
    return storage.preflight({ engine: this.state.engine, installDir, booksDir, worker: this.worker,
      images: (this.images.images || []).filter(i => refs.has(i.ref)),
      files: models.files({ models: this.images.models }, this.kinds(), path.join(installDir, "models")) });
  }

  // A worker's token: kept across re-runs (a main machine that added this
  // worker keeps working), made once otherwise.
  token(role = this.state.role) {
    if (role !== "worker") return null;
    if (!this.state.token) {
      let existing = null;
      try { existing = fs.readFileSync(path.join(this.state.installDir, "state", "worker.token"), "utf8").trim(); } catch { /* first setup */ }
      this.save({ token: existing || crypto.randomBytes(24).toString("base64url") });
    }
    return this.state.token;
  }

  plan({ role = this.state.role || "studio", images = this.images } = {}) {
    return { role, token: this.token(role), engine: this.state.engine, uid: process.getuid(), gid: process.getgid(), gpuGroups: gpuGroups(),
      booksDir: this.servedDir(role), controllerDir: path.dirname(defaultSocketPath()), images,
      cards: this.chosenCards() };
  }

  previousStudioProject(studioFile) {
    // Saved ownership wins; interrupted setup may have written its Compose
    // file before saving rendered/install records, so retain that fallback.
    if (this.state.rendered && this.state.rendered.studioProject) return this.state.rendered.studioProject;
    try {
      const installed = JSON.parse(fs.readFileSync(this.installFile, "utf8"));
      if (installed.studioProject) return installed.studioProject;
    } catch { /* no completed install yet */ }
    try {
      const name = fs.readFileSync(studioFile, "utf8").match(/^name:\s*["']?([a-z0-9][a-z0-9_-]*)["']?\s*(?:#.*)?$/m);
      return name ? name[1] : null;
    } catch { return null; }
  }

  // Files, network, images, containers, checks. Returns the view.
  async install() {
    const { engine, installDir } = this.state;
    const capacity = await this.storagePreflight();
    this.save({ storage: capacity });
    if (capacity.status === "insufficient") return this.save({ installError: capacity.messages.join("\n") });
    // Before anything is downloaded or replaced: with a stale driver list the new
    // servers could not start, and the old, working ones would be gone.
    const stale = engineCheck.cdiProblem(this.chosenCards());
    if (stale) return this.save({ installError: null, engineCheck: { ...this.state.engineCheck, ok: false, problems: [stale] }, step: "engine" });
    this.save({ before: null });           // from here on the install changes: there is no going back to the old one
    const rendered = compose.render(this.plan());
    const report = (phase, detail) => this.emit("setup:progress", { phase, ...detail });
    // Installing again (an update): a web-app container left from before
    // would start on the old image -- take it down; the next start makes a new one.
    const studioFile = path.join(installDir, "compose.studio.yaml");
    if (rendered.studioProject && fs.existsSync(studioFile)) {
      report("files", { message: "Removing the previous web-app container" });
      const previousStudio = this.previousStudioProject(studioFile);
      if (!previousStudio) throw new Error("Cannot determine the previous web-app project; its Compose file was left unchanged.");
      const down = await deploy.composeDown(engine, previousStudio, studioFile);
      if (down.code !== 0) throw new Error(`Could not remove the previous web-app container:\n${down.out}`);
    }
    report("files", { message: "Writing the install folder" });
    deploy.writeInstall(installDir, rendered);
    fs.mkdirSync(path.dirname(defaultSocketPath()), { recursive: true, mode: 0o700 });
    await deploy.ensureNetwork(engine, rendered.network);
    const refs = this.refs();
    const sizeOf = ref => (this.images.images.find(i => i.ref === ref) || {}).size || null;
    for (const [i, ref] of refs.entries()) {
      report("pull", { message: `Downloading image ${i + 1} of ${refs.length}`, index: i, count: refs.length, ref, expected: sizeOf(ref) });
      const r = await deploy.pull(engine, ref, p => report("pull", { ...p, index: i, count: refs.length, expected: sizeOf(ref) }));
      if (!r.ok) return this.save({ installError: `Could not download ${ref}:\n${registry.explain(r.output)}` });
    }
    report("start", { message: "Starting the model servers" });
    await deploy.composeUp(engine, rendered.project, path.join(installDir, "compose.yaml"));
    const health = await deploy.waitHealthy(rendered.ports, { onStatus: s => report("health", s) });
    if (!health.ok) return this.save({ installError: `These servers did not answer: ${health.unhealthy.join(", ")}.` });
    const gpus = {};
    const services = JSON.parse(rendered.files["state/cards.json"]).services;
    const vendor = id => this.chosenCards().find(c => c.id === id).vendor;
    for (const s of services) {
      gpus[s.service] = await deploy.seesGpu(engine, s.service, s.kind, vendor(s.card));
      report("gpu", { service: s.service, ...gpus[s.service] });
    }
    const blind = Object.entries(gpus).filter(([, g]) => !g.ok).map(([s]) => s);
    if (blind.length) return this.save({ installError: `These servers do not see their card: ${blind.join(", ")}.`, gpus });
    if (rendered.agentPort) {
      report("health", { service: "worker-agent", message: "Checking the worker agent" });
      const until = Date.now() + 120000;
      let ping = null;
      while (Date.now() < until && !(ping && ping.status === 200)) {
        ping = await deploy.getJson(`http://127.0.0.1:${rendered.agentPort}/ping`, 3000);
        if (!(ping && ping.status === 200)) await new Promise(r => setTimeout(r, 2000));
      }
      if (!(ping && ping.status === 200)) return this.save({ installError: `The worker agent did not answer on port ${rendered.agentPort}.` });
    }
    return this.save({ rendered: { project: rendered.project, studioProject: rendered.studioProject, ports: rendered.ports, services,
      role: rendered.role, agentPort: rendered.agentPort },
      gpus, installError: null, step: "models" });
  }

  // Every image the plan uses, studio first (the smallest; also the access test).
  refs() {
    const studio = this.images.images.find(i => i.kind === "studio").ref;
    const kindImage = { llm: "llm", tts: "qwen", seed_vc: "seed-vc", breeze: "breeze" };
    const rest = this.chosenCards().flatMap(c => c.kinds.map(k =>
      this.images.images.find(i => i.kind === kindImage[k] && i.vendor === c.vendor).ref));
    return [...new Set([studio, ...rest])];
  }

  async downloadModels({ forceVerify = false } = {}) {
    if (this.abort) throw new Error("A model download or repair is already running.");
    this.abort = new AbortController();
    try {
      const capacity = await this.storagePreflight();
      this.save({ storage: capacity });
      if (capacity.status === "insufficient") return this.save({ modelsError: capacity.messages.join("\n"), step: "models" });
      this.abort.signal.throwIfAborted();
      const r = await models.download({ lock: { models: this.images.models }, kinds: this.kinds(),
        modelsDir: path.join(this.state.installDir, "models"), signal: this.abort.signal,
        forceVerify: forceVerify === true,
        onProgress: p => this.emit("setup:progress", { phase: "models", ...p }) });
      return this.save({ modelsError: r.ok ? null : r.failed.join("\n"), step: !r.ok ? "models" : this.state.before ? "install" : "check",
        modelsVerified: !!(r.ok && this.state.before) });
    } finally {
      this.abort = null;
    }
  }

  cancel() { if (this.abort) this.abort.abort(); }

  async check() {
    const { ports, services } = this.state.rendered;
    const r = await smoke.run({ booksDir: this.servedDir(this.state.rendered.role), services, ports,
      onStatus: s => this.emit("setup:progress", { phase: "check", ...s }) });
    return this.save({ checkResults: r.results, step: r.ok ? "done" : "check" });
  }

  // An update that recreates servers on an NVIDIA card needs a driver list that
  // is current (./cdi.js); one that touches none of them does not.
  requireDriverList(services, rendered) {
    const off = updates.disabledServices(this.state.installDir, rendered);
    const used = new Set(JSON.parse(rendered.files["state/cards.json"]).services
      .filter(s => services.includes(s.service) && !off.includes(s.service)).map(s => s.card));
    const stale = engineCheck.cdiProblem(this.chosenCards().filter(c => used.has(c.id)));
    if (stale) throw new Error(`${stale.title}. ${stale.detail}\n\nRun this in a terminal (it asks for your password), then try again:\n${stale.commands.join("\n")}`);
  }

  // Keep the attempted configuration separate from install.json's successful
  // release. The journal is saved before pulls or file writes; retries use its
  // frozen target and affected services, never a diff against overwritten files.
  // startStudio must start/check through the desktop's ownership-aware lifecycle
  // and reject on startup/health errors. It runs before stamp() is allowed.
  async update({ onProgress = () => {}, startStudio, startWorker } = {}) {
    this.updateVerified = false;
    if (!this.state.rendered || !this.state.installDir || !this.state.engine) throw new Error("This computer has no finished setup to update.");
    const { engine, installDir } = this.state;
    let pending = this.state.updatePending;
    if (pending && pending.version !== 1) throw new Error("This update's recovery record is not supported by this app.");
    // Space first, before the journal or any pull: an update that cannot fit
    // fails with nothing changed. The same check as setup (storage.js), on the
    // release being installed; capacity it cannot measure lets it continue, as
    // setup does, and says so.
    const capacity = await this.storagePreflight();
    this.save({ storage: capacity });
    if (capacity.status === "insufficient") {
      throw Object.assign(new Error(`Not enough disk space for this update.\n${capacity.messages.join("\n")}`), { storage: capacity });
    }
    if (capacity.status === "unknown") {
      onProgress({ phase: "storage", message: "Some storage capacity could not be measured; continuing without that check." });
    }
    if (!pending) {
      const rendered = compose.render(this.plan());
      const diff = updates.changes(rendered, installDir);
      const services = [...(diff.services["compose.yaml"] || [])];
      for (const rel of diff.files.filter(f => /^llm\/presets-[a-z0-9]+\.ini$/.test(f))) {
        const id = rel.slice("llm/presets-".length, -".ini".length);
        let active = null;
        try { active = fs.readlinkSync(path.join(installDir, "llm", `active-${id}.ini`)); } catch { /* none */ }
        if ((!active || active === `presets-${id}.ini`) && !services.includes(`llm-${id}`)) services.push(`llm-${id}`);
      }
      // A model can change without an image or Compose definition changing.
      // Restart/check the backends that consume changed pinned model entries.
      if (this.state.appliedImages) {
        const before = new Map((this.state.appliedImages.models || []).map(m => [m.id, m]));
        const backend = { llm: "llm", tts: "qwen", seed_vc: "seed-vc", breeze: "breeze" };
        const changedBackends = new Set((this.images.models || []).filter(m => JSON.stringify(before.get(m.id)) !== JSON.stringify(m)).flatMap(m => m.backends));
        for (const c of JSON.parse(rendered.files["state/cards.json"]).services) {
          if (changedBackends.has(backend[c.kind]) && !services.includes(c.service)) services.push(c.service);
        }
      }
      let studio = (diff.services["compose.studio.yaml"] || []).length > 0;
      // Before journals existed, a failed update could already have overwritten
      // every file. When the recorded release lags but no diff remains, recover
      // conservatively once rather than accepting an unverified old attempt.
      const installed = JSON.parse(fs.readFileSync(this.installFile, "utf8"));
      if (!this.state.appliedImages && (installed.release || installed.app_version) !== (this.images.release || this.images.app_version)
          && !services.length && !studio && !diff.files.length) {
        services.push(...Object.keys(updates.serviceBlocks(rendered.files["compose.yaml"])));
        studio = !!rendered.studioProject;
      }
      // The web app's project as it runs now, by its recorded name: an install
      // from before the AudioHearth rename runs "audiobook-studio". A new name is
      // a new container, so the old one must go first or it keeps port 8000.
      const previousStudio = this.previousStudioProject(path.join(installDir, "compose.studio.yaml"));
      this.requireDriverList(services, rendered);         // before the journal: nothing has changed yet
      if (previousStudio && rendered.studioProject && previousStudio !== rendered.studioProject) studio = true;
      pending = { version: 1, images: this.images, appVersion: this.appVersion, rendered, previousStudio,
        services, studio, files: diff.files, stage: "planned", verified: false };
      this.save({ updatePending: pending });
    }
    const rendered = pending.rendered;
    const stage = name => { pending.stage = name; pending.verified = false; this.save({ updatePending: pending }); };
    // Re-read on each attempt: a failed update must not revive disabled servers.
    const off = updates.disabledServices(installDir, rendered);
    const services = pending.services.filter(s => !off.includes(s));
    const studio = pending.studio;
    this.requireDriverList(services, rendered);
    const refs = [...new Set([...(studio ? updates.imagesOf(rendered, "compose.studio.yaml", ["studio"]) : []),
      ...updates.imagesOf(rendered, "compose.yaml", services)])];
    const sizeOf = ref => (this.images.images.find(i => i.ref === ref) || {}).size || null;
    stage("pull");
    for (const [i, ref] of refs.entries()) {
      onProgress({ phase: "pull", message: `Downloading image ${i + 1} of ${refs.length}`, index: i, count: refs.length, ref, expected: sizeOf(ref) });
      const r = await deploy.pull(engine, ref, p => onProgress({ phase: "pull", ...p, index: i, count: refs.length, expected: sizeOf(ref) }));
      if (!r.ok) throw new Error(`Could not download ${ref}:\n${registry.explain(r.output, 8)}`);
    }
    stage("models");
    const m = await models.download({ lock: { models: this.images.models }, kinds: this.kinds(),
      modelsDir: path.join(installDir, "models"), onProgress: p => onProgress({ phase: "models", ...p }) });
    if (!m.ok) throw new Error(`Could not download the models:\n${m.failed.join("\n")}`);
    stage("files");
    if (studio && fs.existsSync(path.join(installDir, "compose.studio.yaml"))) {
      onProgress({ phase: "files", message: "Removing the previous web-app container" });
      const down = await deploy.composeDown(engine, pending.previousStudio || rendered.studioProject, path.join(installDir, "compose.studio.yaml"));
      if (down.code !== 0) throw new Error(`Could not remove the previous web-app container:\n${down.out}`);
    }
    onProgress({ phase: "files", message: "Writing the install folder" });
    deploy.writeInstall(installDir, rendered);
    await deploy.ensureNetwork(engine, rendered.network);
    const cards = JSON.parse(rendered.files["state/cards.json"]).services;
    let results = [];
    if (services.length) {
      stage("start");
      onProgress({ phase: "start", message: `Restarting ${services.join(", ")}` });
      await deploy.composeUp(engine, rendered.project, path.join(installDir, "compose.yaml"), services);
      stage("health");
      const ports = Object.fromEntries(Object.entries(rendered.ports).filter(([s]) => services.includes(s)));
      const health = await deploy.waitHealthy(ports, { onStatus: st => onProgress({ phase: "health", ...st }) });
      if (!health.ok) throw new Error(`These servers did not answer after the update: ${health.unhealthy.join(", ")}.`);
      if (services.includes("worker-agent")) {
        await updates.waitEndpoint(() => deploy.getJson(`http://127.0.0.1:${rendered.agentPort}/ping`, 3000),
          r => r && r.status === 200, "The worker agent did not answer after the update.");
      }
      let changed = cards.filter(c => services.includes(c.service));
      // seed-vc's smoke job needs a reference produced by the Qwen check.
      if (changed.some(c => c.kind === "seed_vc") && !changed.some(c => c.kind === "tts")) {
        changed = [...changed, ...cards.filter(c => c.kind === "tts" && !off.includes(c.service))];
      }
      if (changed.length) {
        stage("smoke");
        const r = await smoke.run({ booksDir: this.servedDir(), services: changed, ports: rendered.ports,
          onStatus: st => onProgress({ phase: "check", ...st }) });
        results = r.results;
        if (!r.ok) throw Object.assign(new Error(`The check failed after the update: ${r.results.filter(x => !x.ok).map(x => `${x.service}: ${x.detail}`).join("; ")}`), { results });
      }
    }
    // Studio is stopped by the caller even for a models-only update. Its
    // required restart/health check is part of the transaction, not post-stamp.
    if (rendered.studioProject) {
      stage("studio");
      if (!startStudio) throw new Error("The update needs the desktop to start and check Studio before it can finish.");
      await startStudio(rendered);
    }
    if (rendered.role === "worker") {
      stage("worker");
      if (!startWorker) throw new Error("The update needs the desktop to start and check the worker before it can finish.");
      await startWorker();
    }
    pending.stage = "verified";
    pending.verified = true;
    this.save({ rendered: { project: rendered.project, studioProject: rendered.studioProject, ports: rendered.ports, services: cards,
      role: rendered.role, agentPort: rendered.agentPort }, checkResults: results.length ? results : this.state.checkResults,
      updatePending: pending });
    this.updateVerified = true;
    return { services, studio, files: pending.files, results };
  }

  // The install, for main.js's production mode.
  finish() {
    if (this.state.step !== "done") throw new Error("Setup is not finished.");
    const { installDir, booksDir, engine, rendered } = this.state;
    const worker = rendered.role === "worker";
    const install = { version: 1, app_version: this.appVersion, release: this.images.release || this.images.app_version,
      completed: new Date().toISOString(), engine, installDir, booksDir, mirrorDir: this.mirrorDir(),
      role: worker ? "worker" : "studio", agentPort: rendered.agentPort || null,
      compose: path.join(installDir, "compose.yaml"), studioCompose: worker ? null : path.join(installDir, "compose.studio.yaml"),
      project: rendered.project, studioProject: rendered.studioProject };
    fs.writeFileSync(`${this.installFile}.tmp`, JSON.stringify(install, null, 2));
    fs.renameSync(`${this.installFile}.tmp`, this.installFile);
    this.save({ appliedImages: this.images });
    return install;
  }

  // install.json after an update: the app and the release this computer runs now.
  stamp() {
    const pending = this.state.updatePending;
    if (!pending || !pending.verified || !this.updateVerified) throw new Error("The update has not passed its startup and verification checks.");
    const install = JSON.parse(fs.readFileSync(this.installFile, "utf8"));
    Object.assign(install, { app_version: this.appVersion, release: this.images.release || this.images.app_version,
      updated: new Date().toISOString() });
    if (pending.rendered && pending.rendered.studioProject) install.studioProject = pending.rendered.studioProject;
    fs.writeFileSync(`${this.installFile}.tmp`, JSON.stringify(install, null, 2));
    fs.renameSync(`${this.installFile}.tmp`, this.installFile);
    // Commit the success record first. A crash before clearing the journal is
    // safe: retry verifies the same target again instead of dropping work.
    this.save({ updatePending: null, appliedImages: this.images });
    return install;
  }

  // The role for this launch: main.js asks every time the app opens, and the
  // same computer can make audiobooks one day and lend its cards the next.
  // Both roles run the same images and models. What differs is what the model
  // servers mount as /projects (servedDir), and the web-app container versus
  // the worker agent. A mount is fixed when a container is CREATED, so the old
  // role's containers are taken down first: started again as they were, a
  // worker's servers would serve this computer's own books to the other one.
  // Rendered from the release this computer RUNS (appliedImages), never a
  // newer one fetched but not installed: that is an update's job.
  async switchRole(role, { booksDir } = {}) {
    if (!["studio", "worker"].includes(role)) throw new Error(`Unknown role ${role}.`);
    if (this.state.step !== "done" || !this.state.rendered) {
      throw new Error("This computer's setup record is unfinished or missing, so its role cannot change here. Choose the role it has now, or run File → Set up this machine… again.");
    }
    if (this.state.updatePending) throw new Error("An update has not finished. Finish it first (Check for updates), then choose again.");
    const current = this.state.rendered.role || this.state.role || "studio";
    if (role === current) return { changed: false };
    const { installDir, engine } = this.state;
    const install = JSON.parse(fs.readFileSync(this.installFile, "utf8"));
    let images = this.state.appliedImages;
    if (!images) {
      // Installed before appliedImages was recorded: the bundled list only if it is that release.
      if (String(install.release) !== String(this.images.release || this.images.app_version)) {
        throw new Error(`This computer runs release ${install.release}. Update it first (Check for updates), then choose again.`);
      }
      images = this.images;
    }
    if (role === "studio") {
      const books = booksDir || this.state.booksDir;
      if (!books) throw Object.assign(new Error("Choose where this computer keeps its books."), { needsBooks: true });
      if (!path.isAbsolute(books)) throw Object.assign(new Error("The Books folder must be a full path."), { needsBooks: true });
      const resolved = path.resolve(books);
      if (resolved === path.resolve(installDir) || resolved === this.mirrorDir()) {
        throw Object.assign(new Error("Use a Books folder of its own: not the install folder, nor its mirror."), { needsBooks: true });
      }
      fs.mkdirSync(resolved, { recursive: true });
      this.save({ booksDir: resolved });
    }
    const rendered = compose.render(this.plan({ role, images }));
    const was = this.state.rendered;
    for (const [project, file] of [[was.project, path.join(installDir, "compose.yaml")], [was.studioProject, path.join(installDir, "compose.studio.yaml")]]) {
      if (!project || !fs.existsSync(file)) continue;
      const r = await deploy.composeDown(engine, project, file);
      if (r && r.code !== 0) {
        throw new Error(`Could not take down the ${project} containers, so the role was not changed:\n${String(r.out || "").trim().split("\n").slice(-12).join("\n")}`);
      }
    }
    deploy.writeInstall(installDir, rendered);
    fs.mkdirSync(this.servedDir(role), { recursive: true });
    const services = JSON.parse(rendered.files["state/cards.json"]).services;
    this.save({ role, rendered: { project: rendered.project, studioProject: rendered.studioProject, ports: rendered.ports, services,
      role: rendered.role, agentPort: rendered.agentPort } });
    Object.assign(install, { role: rendered.role, agentPort: rendered.agentPort || null, booksDir: this.state.booksDir,
      mirrorDir: this.mirrorDir(), studioProject: rendered.studioProject,
      studioCompose: rendered.studioProject ? path.join(installDir, "compose.studio.yaml") : null });
    fs.writeFileSync(`${this.installFile}.tmp`, JSON.stringify(install, null, 2));
    fs.renameSync(`${this.installFile}.tmp`, this.installFile);
    return { changed: true, install };
  }

  // "Set up this machine…" on a finished setup. It used to just go back to
  // Install, so looking and leaving left the setup unfinished, and the role
  // could no longer change (the laptop, 2026-12-24).
  reopen() {
    if (this.state.step !== "done") return this.view();
    const before = Object.fromEntries(CHOICES.filter(k => k in this.state).map(k => [k, this.state[k]]));
    return this.save({ before, step: "install", installError: null, modelsVerified: false });
  }

  // Out of a reopened setup, back to how it was.
  leave() {
    if (!this.state.before) throw new Error("Setup is not finished: install first.");
    this.state = restored(this.state);
    return this.save();
  }

  // The model list of a finished setup: licences, verify and repair.
  openModels() {
    if (!this.state.before) throw new Error("Install the servers first.");
    this.state = { ...restored(this.state), before: this.state.before };      // the installed kinds, not half-made choices
    return this.save({ step: "models" });
  }

  back(step) {
    if (!STEPS.includes(step) || STEPS.indexOf(step) > STEPS.indexOf(this.state.step)) return this.view();
    return this.save({ step });
  }
}

// The host's render and video groups, by number: what Docker's group_add needs
// for an AMD card (a name would resolve inside the container).
function gpuGroups() {
  try {
    return fs.readFileSync("/etc/group", "utf8").split("\n").map(l => l.split(":"))
      .filter(f => f[0] === "render" || f[0] === "video").map(f => Number(f[2])).filter(Number.isFinite);
  } catch { return []; }
}

module.exports = { defaultSelection, Wizard, STEPS };

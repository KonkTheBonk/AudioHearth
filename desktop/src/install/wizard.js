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
const models = require("./models");
const smoke = require("./smoke");
const updates = require("./update");
const storage = require("./storage");
const { defaultSocketPath } = require("../controller");

const STEPS = ["role", "hardware", "engine", "folders", "install", "models", "check", "done"];

class Wizard {
  // images: the release's images.json. paths: {progress, install} files.
  // emit(event, payload): progress to the page.
  constructor({ images, progressFile, installFile, appVersion, emit = () => {} }) {
    Object.assign(this, { images, progressFile, installFile, appVersion, emit });
    this.state = this.load();
    this.abort = null;
  }

  load() {
    try { return JSON.parse(fs.readFileSync(this.progressFile, "utf8")); } catch { return { step: "role" }; }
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
    return { installDir: path.join(os.homedir(), ".local", "share", "audiobook-studio"),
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

  // "studio": this computer runs Audiobook Studio. "worker": it lends its
  // cards to another one (local/Worker_Plan.md).
  chooseRole(role) {
    if (!["studio", "worker"].includes(role)) throw new Error(`Unknown role ${role}.`);
    return this.save({ role, step: "hardware" });
  }

  get worker() { return this.state.role === "worker"; }

  async scan() {
    const cards = await hardware.scan();
    const withCaps = cards.map(c => ({ ...c, capabilities: hardware.capabilities(c, this.images) }));
    // Default: every kind each card can run. The user unticks what they do not want.
    const selection = this.state.selection || Object.fromEntries(withCaps.map(c =>
      [c.id, Object.entries(c.capabilities).filter(([, v]) => v.ok).map(([k]) => k)]));
    return this.save({ cards: withCaps, selection });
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
    if (!kinds.includes("llm")) throw new Error("Choose a card for the LLM -- every book needs it.");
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
    // A worker has no books: its servers serve a mirror the agent fills.
    if (this.worker && installDir && path.isAbsolute(installDir)) booksDir = path.join(installDir, "mirror");
    for (const [label, dir] of [["install", installDir], ["books", booksDir]]) {
      if (!dir || !path.isAbsolute(dir)) throw new Error(`The ${label} folder must be a full path.`);
    }
    if (path.resolve(installDir) === path.resolve(booksDir)) throw new Error("Use two different folders.");
    fs.mkdirSync(installDir, { recursive: true });
    fs.mkdirSync(booksDir, { recursive: true });
    const capacity = await this.storagePreflight({ installDir, booksDir });
    return this.save({ installDir: path.resolve(installDir), booksDir: path.resolve(booksDir), storage: capacity,
      foldersError: capacity.messages.join("\n") || null, step: advance && capacity.status !== "insufficient" ? "install" : "folders" });
  }

  // Public to update orchestration too: H1 owns update() and can call this
  // before its first mutation. Always refresh, rather than trust saved capacity.
  async storagePreflight({ installDir = this.state.installDir, booksDir = this.state.booksDir } = {}) {
    const refs = new Set(this.refs());
    return storage.preflight({ engine: this.state.engine, installDir, booksDir, worker: this.worker,
      images: (this.images.images || []).filter(i => refs.has(i.ref)),
      files: models.files({ models: this.images.models }, this.kinds(), path.join(installDir, "models")) });
  }

  // A worker's token: kept across re-runs (a main machine that added this
  // worker keeps working), made once otherwise.
  token() {
    if (!this.worker) return null;
    if (!this.state.token) {
      let existing = null;
      try { existing = fs.readFileSync(path.join(this.state.installDir, "state", "worker.token"), "utf8").trim(); } catch { /* first setup */ }
      this.save({ token: existing || crypto.randomBytes(24).toString("base64url") });
    }
    return this.state.token;
  }

  plan() {
    return { role: this.state.role || "studio", token: this.token(), engine: this.state.engine, uid: process.getuid(), gid: process.getgid(), gpuGroups: gpuGroups(),
      booksDir: this.state.booksDir, controllerDir: path.dirname(defaultSocketPath()), images: this.images,
      cards: this.chosenCards() };
  }

  // Files, network, images, containers, checks. Returns the view; a refused
  // pull leaves `needsLogin` set (the page shows the login command).
  async install() {
    const { engine, installDir } = this.state;
    const capacity = await this.storagePreflight();
    this.save({ storage: capacity });
    if (capacity.status === "insufficient") return this.save({ installError: capacity.messages.join("\n"), needsLogin: null });
    const rendered = compose.render(this.plan());
    const report = (phase, detail) => this.emit("setup:progress", { phase, ...detail });
    // Installing again (an update): a web-app container left from before
    // would start on the old image -- take it down; the next start makes a new one.
    const studioFile = path.join(installDir, "compose.studio.yaml");
    if (rendered.studioProject && fs.existsSync(studioFile)) {
      report("files", { message: "Removing the previous web-app container" });
      await deploy.composeDown(engine, rendered.studioProject, studioFile);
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
      if (r.denied) {
        // Whether the engine has a login at all decides the advice: log in,
        // or the login it has was refused (wrong account, token without access).
        const status = await deploy.loginStatus(engine, ref);
        return this.save({ needsLogin: { command: deploy.loginCommand(engine, ref), engine, ...status,
          error: r.output.trim().split("\n").filter(l => l.trim()).slice(-3).join("\n") }, installError: null });
      }
      if (!r.ok) return this.save({ installError: `Could not download ${ref}:\n${r.output.trim().split("\n").slice(-12).join("\n")}`, needsLogin: null });
    }
    report("start", { message: "Starting the model servers" });
    await deploy.composeUp(engine, rendered.project, path.join(installDir, "compose.yaml"));
    const health = await deploy.waitHealthy(rendered.ports, { onStatus: s => report("health", s) });
    if (!health.ok) return this.save({ installError: `These servers did not answer: ${health.unhealthy.join(", ")}.`, needsLogin: null });
    const gpus = {};
    const services = JSON.parse(rendered.files["state/cards.json"]).services;
    const vendor = id => this.chosenCards().find(c => c.id === id).vendor;
    for (const s of services) {
      gpus[s.service] = await deploy.seesGpu(engine, s.service, s.kind, vendor(s.card));
      report("gpu", { service: s.service, ...gpus[s.service] });
    }
    const blind = Object.entries(gpus).filter(([, g]) => !g.ok).map(([s]) => s);
    if (blind.length) return this.save({ installError: `These servers do not see their card: ${blind.join(", ")}.`, gpus, needsLogin: null });
    if (rendered.agentPort) {
      report("health", { service: "worker-agent", message: "Checking the worker agent" });
      const until = Date.now() + 120000;
      let ping = null;
      while (Date.now() < until && !(ping && ping.status === 200)) {
        ping = await deploy.getJson(`http://127.0.0.1:${rendered.agentPort}/ping`, 3000);
        if (!(ping && ping.status === 200)) await new Promise(r => setTimeout(r, 2000));
      }
      if (!(ping && ping.status === 200)) return this.save({ installError: `The worker agent did not answer on port ${rendered.agentPort}.`, needsLogin: null });
    }
    return this.save({ rendered: { project: rendered.project, studioProject: rendered.studioProject, ports: rendered.ports, services,
      role: rendered.role, agentPort: rendered.agentPort },
      gpus, needsLogin: null, installError: null, step: "models" });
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
      return this.save({ modelsError: r.ok ? null : r.failed.join("\n"), step: r.ok ? "check" : "models" });
    } finally {
      this.abort = null;
    }
  }

  cancel() { if (this.abort) this.abort.abort(); }

  async check() {
    const { ports, services } = this.state.rendered;
    const r = await smoke.run({ booksDir: this.state.booksDir, services, ports,
      onStatus: s => this.emit("setup:progress", { phase: "check", ...s }) });
    return this.save({ checkResults: r.results, step: r.ok ? "done" : "check" });
  }

  // An update in place (update.js): this install's own choices rendered with
  // this.images -- the release being installed. Only what changed is pulled,
  // recreated and checked; a model is downloaded only if the release changed
  // one. The caller has stopped the web app (it restarts it on the new image).
  // Returns {services, studio, files, results}; throws with `needsLogin` set
  // when the registry refuses a pull.
  async update({ onProgress = () => {} } = {}) {
    if (!this.state.rendered || !this.state.installDir || !this.state.engine) throw new Error("This computer has no finished setup to update.");
    const { engine, installDir } = this.state;
    const rendered = compose.render(this.plan());
    const diff = updates.changes(rendered, installDir);
    const services = [...(diff.services["compose.yaml"] || [])];
    // A starting preset that changed reaches its LLM only through a recreate --
    // unless the LLM Setup points the card at its own copy.
    for (const rel of diff.files.filter(f => /^llm\/presets-[a-z0-9]+\.ini$/.test(f))) {
      const id = rel.slice("llm/presets-".length, -".ini".length);
      let active = null;
      try { active = fs.readlinkSync(path.join(installDir, "llm", `active-${id}.ini`)); } catch { /* none */ }
      if ((!active || active === `presets-${id}.ini`) && !services.includes(`llm-${id}`)) services.push(`llm-${id}`);
    }
    const studio = (diff.services["compose.studio.yaml"] || []).length > 0;
    const refs = [...new Set([...(studio ? updates.imagesOf(rendered, "compose.studio.yaml", ["studio"]) : []),
      ...updates.imagesOf(rendered, "compose.yaml", services)])];
    const sizeOf = ref => (this.images.images.find(i => i.ref === ref) || {}).size || null;
    for (const [i, ref] of refs.entries()) {
      onProgress({ phase: "pull", message: `Downloading image ${i + 1} of ${refs.length}`, index: i, count: refs.length, ref, expected: sizeOf(ref) });
      const r = await deploy.pull(engine, ref, p => onProgress({ phase: "pull", ...p, index: i, count: refs.length, expected: sizeOf(ref) }));
      if (r.denied) throw Object.assign(new Error(`The registry refused ${ref}. Log in again with:\n${deploy.loginCommand(engine, ref)}`), { needsLogin: true });
      if (!r.ok) throw new Error(`Could not download ${ref}:\n${r.output.trim().split("\n").slice(-8).join("\n")}`);
    }
    const m = await models.download({ lock: { models: this.images.models }, kinds: this.kinds(),
      modelsDir: path.join(installDir, "models"), onProgress: p => onProgress({ phase: "models", ...p }) });
    if (!m.ok) throw new Error(`Could not download the models:\n${m.failed.join("\n")}`);
    if (studio && fs.existsSync(path.join(installDir, "compose.studio.yaml"))) {
      onProgress({ phase: "files", message: "Removing the previous web-app container" });
      await deploy.composeDown(engine, rendered.studioProject, path.join(installDir, "compose.studio.yaml"));
    }
    onProgress({ phase: "files", message: "Writing the install folder" });
    deploy.writeInstall(installDir, rendered);
    await deploy.ensureNetwork(engine, rendered.network);
    const cards = JSON.parse(rendered.files["state/cards.json"]).services;
    let results = [];
    if (services.length) {
      onProgress({ phase: "start", message: `Restarting ${services.join(", ")}` });
      await deploy.composeUp(engine, rendered.project, path.join(installDir, "compose.yaml"), services);
      const ports = Object.fromEntries(Object.entries(rendered.ports).filter(([s]) => services.includes(s)));
      const health = await deploy.waitHealthy(ports, { onStatus: st => onProgress({ phase: "health", ...st }) });
      if (!health.ok) throw new Error(`These servers did not answer after the update: ${health.unhealthy.join(", ")}.`);
      const changed = cards.filter(c => services.includes(c.service));
      if (changed.length) {
        const r = await smoke.run({ booksDir: this.state.booksDir, services: changed, ports: rendered.ports,
          onStatus: st => onProgress({ phase: "check", ...st }) });
        results = r.results;
        if (!r.ok) throw Object.assign(new Error(`The check failed after the update: ${r.results.filter(x => !x.ok).map(x => `${x.service}: ${x.detail}`).join("; ")}`), { results });
      }
    }
    this.save({ rendered: { project: rendered.project, studioProject: rendered.studioProject, ports: rendered.ports, services: cards,
      role: rendered.role, agentPort: rendered.agentPort }, checkResults: results.length ? results : this.state.checkResults });
    return { services, studio, files: diff.files, results };
  }

  // The install, for main.js's production mode.
  finish() {
    if (this.state.step !== "done") throw new Error("Setup is not finished.");
    const { installDir, booksDir, engine, rendered } = this.state;
    const worker = rendered.role === "worker";
    const install = { version: 1, app_version: this.appVersion, release: this.images.release || this.images.app_version,
      completed: new Date().toISOString(), engine, installDir, booksDir,
      role: worker ? "worker" : "studio", agentPort: rendered.agentPort || null,
      compose: path.join(installDir, "compose.yaml"), studioCompose: worker ? null : path.join(installDir, "compose.studio.yaml"),
      project: rendered.project, studioProject: rendered.studioProject };
    fs.writeFileSync(`${this.installFile}.tmp`, JSON.stringify(install, null, 2));
    fs.renameSync(`${this.installFile}.tmp`, this.installFile);
    return install;
  }

  // install.json after an update: the app and the release this computer runs now.
  stamp() {
    const install = JSON.parse(fs.readFileSync(this.installFile, "utf8"));
    Object.assign(install, { app_version: this.appVersion, release: this.images.release || this.images.app_version,
      updated: new Date().toISOString() });
    fs.writeFileSync(`${this.installFile}.tmp`, JSON.stringify(install, null, 2));
    fs.renameSync(`${this.installFile}.tmp`, this.installFile);
    return install;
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

module.exports = { Wizard, STEPS };

"use strict";
// The install's files, from the setup wizard's choices and the bundled
// images.json (servers/tools/images.py). A pure function: nothing here touches
// the disk or a container engine, so it is tested with node --test.
//
//   <install>/compose.yaml          model servers, compose project "audiobook-models":
//                                   one service per (kind, card)
//   <install>/compose.studio.yaml   the web app, its own project "audiohearth"
//                                   (the server stops and starts the model servers
//                                   through the app's controller; it must never take
//                                   itself down with them)
//   <install>/state/                AUDIOBOOK_STATE_DIR: config.json, endpoints.json,
//                                   cards.json (lib/cards.py reads it)
//   <install>/llm/                  LLM presets, one per card, and active-<card>.ini links
//   <install>/models/               downloaded by the app (models.lock.json), read-only
//   <install>/cache/<service>/      each server's HOME: MIOpen's kernel caches
//
// Both projects share the network "audiobook" (the app creates it), so the web
// app reaches a model server as http://<service>:<port>; every model server is
// also published on 127.0.0.1 for the wizard's own checks. The web app gets no
// engine socket and no host network -- only 127.0.0.1:8000; NVIDIA cards only to be read.
//
// Per-service settings are the development machine's (servers/docker-compose.yaml),
// where each was found; comments there say why.

const PROJECT = "audiobook-models";
// The web app's project AND container name. Installs made before the rename
// run LEGACY_STUDIO_PROJECT until an update replaces it (Wizard.update takes
// the old project down by its recorded name first).
const STUDIO_PROJECT = "audiohearth";
const LEGACY_STUDIO_PROJECT = "audiobook-studio";
const NETWORK = "audiobook";
const KINDS = ["llm", "tts", "seed_vc", "breeze"];
// images.json's kind for each server kind.
const IMAGE_KIND = { llm: "llm", tts: "qwen", seed_vc: "seed-vc", breeze: "breeze" };
const SERVICE_PREFIX = { llm: "llm", tts: "qwen3-tts", seed_vc: "seed-vc", breeze: "breeze-tts" };
const INNER_PORT = { llm: 8080, tts: 8090, seed_vc: 8091, breeze: 7860 };
const FIRST_HOST_PORT = 18100;
// A worker's agent (web/worker_agent.py): the one port a worker opens to the LAN.
const AGENT_PORT = 8700;
// One id for the pooled model in every card's preset: llm.py pools the backends
// that serve the same id.
const LLM_MODEL_ID = "Gemma 4 12B QAT - Audiobook";
const LLM_DIR = "gemma-4-12B-it-qat-MTP-GGUF";
// lib/cards.py's VRAM_COST for the LLM, and the slot every worker gets: 60k
// tokens, room for the largest prompts (~21k) and their reasoning.
const LLM_COST = { nvidia: { fixed: 7065, per_1k: 12.96, per_worker: 221 }, amd: { fixed: 7152, per_1k: 12.69, per_worker: 227 } };
const LLM_SLOT = 60000;
const LLM_MAX_WORKERS = 5;
// Kept free beside the LLM: the desktop, if this card drives the display (the
// development machine's 4070 preset budgets 3.5 GiB for it; Chrome, Discord and
// a compositor held ~2 GB when a 5-worker load failed there, 2026-10-08), and
// each other model server on the card, which holds ~300 MB of CUDA context idle.
const DESKTOP_RESERVE_MIB = 3584;
const IDLE_SERVER_MIB = 350;

class PlanError extends Error {}

function imageFor(images, kind, vendor) {
  const found = (images.images || []).find(i => i.kind === kind && (kind === "studio" || i.vendor === vendor));
  if (!found) throw new PlanError(`images.json has no ${kind} image${vendor ? ` for ${vendor}` : ""}.`);
  return found.ref;
}

function serviceName(kind, card) { return `${SERVICE_PREFIX[kind]}-${card.id}`; }

// Workers the card's LLM gets at 60k each, from the measured cost, after the
// reserves above. The LLM Setup popup can change it later.
function llmWorkers(card) {
  const c = LLM_COST[card.vendor];
  const per = c.per_1k * LLM_SLOT / 1000 + c.per_worker;
  const others = (card.kinds || []).filter(k => k !== "llm").length;
  const budget = card.vram_mib - DESKTOP_RESERVE_MIB - IDLE_SERVER_MIB * others;
  return Math.max(1, Math.min(LLM_MAX_WORKERS, Math.floor((budget - c.fixed) / per)));
}

// One Breeze request = one generate() call (lines, characters). Measured: a
// 16 GB card 32 / 8,500 (11.2 GiB peak), a 32 GB card 48 / 11,000. Smaller
// cards get proportionally less; the server's OOM restart catches a miss.
function breezeBatch(card) {
  if (card.vram_mib >= 30000) return [48, 11000];
  if (card.vram_mib >= 15000) return [32, 8500];
  if (card.vram_mib >= 11000) return [16, 4000];
  return [8, 2000];
}

function llmPreset(card) {
  const workers = llmWorkers(card);
  return [
    `; Written by AudioHearth's setup for ${card.label} (${card.id}).`,
    "; The STARTING POINT: the LLM Setup popup writes its own copy to custom/ and points",
    `; active-${card.id}.ini at it; "Reset" points it back here. The model id must be the`,
    "; same on every card -- it is what makes them one pool.",
    `[${LLM_MODEL_ID}]`,
    `device = ${card.vendor === "nvidia" ? "CUDA0" : "ROCm0"}`,
    `m = /models/${LLM_DIR}/gemma-4-12B-it-qat-UD-Q4_K_XL.gguf`,
    "n-gpu-layers = 99",
    "spec-type = draft-mtp",
    `spec-draft-model = /models/${LLM_DIR}/mtp-gemma-4-12B-it.gguf`,
    "spec-draft-n-max = 4",
    `ctx-size = ${workers * LLM_SLOT}`,
    `parallel = ${workers}`,
    "cache-type-k = q8_0",
    "cache-type-v = q8_0",
    "",
  ].join("\n");
}

// The parts that differ by engine and vendor.
function common(plan, card) {
  const s = {
    security_opt: ["label=disable", "no-new-privileges"],
    networks: [NETWORK],
  };
  if (card) {
    s.devices = card.vendor === "nvidia" ? [`nvidia.com/gpu=${card.index}`] : ["/dev/kfd:/dev/kfd", `${card.render}:${card.render}`];
  }
  // Rootless Podman: the container's root IS the user, so files land as the
  // user. Docker's daemon is root: run as the user explicitly.
  if (plan.engine === "docker") {
    s.user = `${plan.uid}:${plan.gid}`;
    if (card && card.vendor === "amd" && plan.gpuGroups && plan.gpuGroups.length) s.group_add = plan.gpuGroups.map(String);
  }
  return s;
}

function modelService(plan, card, kind, port) {
  const name = serviceName(kind, card);
  const nvidia = card.vendor === "nvidia";
  const env = { HOME: "/cache" };
  const volumes = [`./cache/${name}:/cache`];
  const s = { image: imageFor(plan.images, IMAGE_KIND[kind], card.vendor), container_name: name };
  if (kind === "llm") {
    s.command = `--models-preset /presets/active-${card.id}.ini --models-max 1 --host 0.0.0.0 --port 8080 --flash-attn on --sleep-idle-seconds 900`;
    volumes.push("./models/llm:/models:ro", "./llm:/presets:ro");
    s.restart = "unless-stopped";
  } else {
    volumes.push(`${plan.booksDir}:/projects`);
    env.PROJECTS_DIR = "/projects";
    if (!nvidia) env.MIOPEN_FIND_MODE = "FAST";
    if (kind === "tts") {
      volumes.push("./models/qwen3-tts:/models:ro");
      Object.assign(env, { TTS_IDLE_UNLOAD_SECONDS: "600", TTS_DEFAULT_DTYPE: "auto" });
      if (nvidia) env.PYTORCH_CUDA_ALLOC_CONF = "expandable_segments:True";
      s.restart = "on-failure";            // an out-of-memory error exits 75 for a clean restart
    } else if (kind === "seed_vc") {
      volumes.push("./models/seed-vc/hf:/models/hf:ro");
      Object.assign(env, { SEEDVC_IDLE_UNLOAD_SECONDS: "600", SEEDVC_ENABLE_F0: "1" });
      s.cap_drop = ["ALL"];
      s.restart = "no";
    } else {
      const [lines, chars] = breezeBatch(card);
      volumes.push("./models/breeze-tts:/models/breeze-tts:ro", "./models/campplus:/models/campplus:ro");
      Object.assign(env, { BREEZE_MODEL_DIR: "/models/breeze-tts", BREEZE_IDLE_UNLOAD_SECONDS: "600",
        HF_HUB_OFFLINE: "1", TRANSFORMERS_OFFLINE: "1", BREEZE_MAX_BATCH: String(lines), BREEZE_BATCH_CHARS: String(chars) });
      if (nvidia) env.PYTORCH_CUDA_ALLOC_CONF = "expandable_segments:True";
      s.cap_drop = ["ALL"];
      s.restart = "on-failure";
    }
  }
  s.ports = [`127.0.0.1:${port}:${INNER_PORT[kind]}`];
  s.environment = env;
  s.volumes = volumes;
  return Object.assign(s, common(plan, card));
}

function studioService(plan) {
  return Object.assign({
    image: imageFor(plan.images, "studio"),
    container_name: STUDIO_PROJECT,
    // The image binds 127.0.0.1 (stage A ran on the host network); here the
    // port is published on the host's 127.0.0.1 only, so 0.0.0.0 inside is safe.
    command: ["python", "-m", "uvicorn", "server:app", "--app-dir", "/app/web",
      "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "5"],
    ports: ["127.0.0.1:8000:8000"],
    environment: {
      HOME: "/state/home",
      AUDIOBOOK_STATE_DIR: "/state",
      AUDIOBOOK_PROJECTS_ROOT: "/projects",
      AUDIOBOOK_LLM_PRESETS: "/llm",
      AUDIOBOOK_CONTROLLER: "unix:///run/audiobook/controller.sock",
      AUDIOBOOK_START_MODEL_SERVERS: "1",
      AUDIOBOOK_HOST_ROOTS: "/projects",
    },
    volumes: [
      "./state:/state",
      `${plan.booksDir}:/projects`,
      "./llm:/llm",
      "/etc/localtime:/etc/localtime:ro",
      // The directory, not the socket: the app makes the socket, possibly after
      // this container started, and a missing file would mount as a folder.
      `${plan.controllerDir}:/run/audiobook`,
    ],
    healthcheck: {
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/identity"],
      interval: "10s", timeout: "3s", start_period: "30s", retries: 3,
    },
    // Started and stopped by the desktop app, which offers a restart after a
    // crash; an automatic restart would be an instance the app does not own.
    restart: "no",
  }, common(plan, null), nvidiaForMonitoring(plan));
}

// The web app runs nothing on a GPU, but reads every NVIDIA card through NVML
// (which the toolkit injects with the device): the GPU meters, the LLM and TTS
// Setup's VRAM bars and measurements. Without it the laptop's LLM Setup said
// "Card not found" and drew a false "over its memory" (2026-10-08). AMD cards
// are read from sysfs, which every container sees.
function nvidiaForMonitoring(plan) {
  return (plan.cards || []).some(c => c.vendor === "nvidia" && (c.kinds || []).length)
    ? { devices: ["nvidia.com/gpu=all"] } : {};
}

// A worker lends its cards to another AudioHearth (local/Worker_Plan.md):
// no web app; its model servers serve the agent's MIRROR (passed as booksDir,
// mounted at /projects as the books folder is), and the agent is published on
// the LAN. Every other service setting is the same as a studio install's.
// The main machine's LLM and TTS Setup reach this worker's cards through the
// agent, which applies them as a studio does its own: the LLM presets (./llm)
// and the containers, through the worker app's controller.
function agentService(plan) {
  return Object.assign({
    image: imageFor(plan.images, "studio"),
    container_name: "audiobook-worker-agent",
    command: ["python", "-m", "uvicorn", "worker_agent:app", "--app-dir", "/app/web",
      "--host", "0.0.0.0", "--port", String(AGENT_PORT)],
    // Every interface: this is the port the main machine connects to. The
    // agent refuses every request without the token.
    ports: [`${AGENT_PORT}:${AGENT_PORT}`],
    environment: { HOME: "/state/home", WORKER_TOKEN_FILE: "/state/worker.token", WORKER_MIRROR: "/projects",
      WORKER_CARDS: "/state/cards.json", AUDIOBOOK_STATE_DIR: "/state", AUDIOBOOK_PROJECTS_ROOT: "/projects",
      AUDIOBOOK_LLM_PRESETS: "/llm", AUDIOBOOK_CONTROLLER: "unix:///run/audiobook/controller.sock" },
    volumes: ["./state:/state", `${plan.booksDir}:/projects`, "./llm:/llm", `${plan.controllerDir}:/run/audiobook`],
    restart: "unless-stopped",
  }, common(plan, null), nvidiaForMonitoring(plan));
}

function validate(plan) {
  const needed = plan.role === "worker" ? ["engine", "booksDir", "controllerDir", "images", "token"] : ["engine", "booksDir", "controllerDir", "images"];
  for (const key of needed) {
    if (!plan[key]) throw new PlanError(`The plan has no ${key}.`);
  }
  if (plan.role === "worker" && !/^[A-Za-z0-9_-]{24,}$/.test(plan.token)) throw new PlanError("The worker token is too short.");
  if (!["podman", "docker"].includes(plan.engine)) throw new PlanError(`Unknown engine ${plan.engine}.`);
  if (plan.engine === "docker" && (plan.uid == null || plan.gid == null)) throw new PlanError("Docker needs the user's uid and gid.");
  const ids = new Set();
  for (const card of plan.cards || []) {
    if (!/^[a-z0-9]+$/.test(card.id) || ids.has(card.id)) throw new PlanError(`Bad or repeated card id ${card.id}.`);
    ids.add(card.id);
    if (card.vendor === "nvidia" && !Number.isInteger(card.index)) throw new PlanError(`${card.id}: no NVIDIA device index.`);
    if (card.vendor === "amd" && !/^\/dev\/dri\/renderD\d+$/.test(card.render || "")) throw new PlanError(`${card.id}: no render node.`);
    if (!["nvidia", "amd"].includes(card.vendor)) throw new PlanError(`${card.id}: unknown vendor ${card.vendor}.`);
    for (const kind of card.kinds || []) if (!KINDS.includes(kind)) throw new PlanError(`${card.id}: unknown kind ${kind}.`);
  }
  const all = (plan.cards || []).flatMap(c => c.kinds || []);
  // No LLM is allowed: a computer whose cards cannot hold it uses a worker's
  // (#25; the wizard requires one when any card could run it). endpoints.json
  // then lists no LLM, which lib/llm.py reports as "this computer runs none".
  if (!all.includes("breeze") && !all.includes("tts")) throw new PlanError("No card runs a TTS (Breeze or Qwen).");
}

// plan: {engine, uid, gid, gpuGroups, booksDir, controllerDir, images,
//        cards: [{id, vendor, label, vram_mib, index | render, kinds: [...]}]}
function render(plan) {
  validate(plan);
  const services = {};
  const cards = { schema: 1, cards: [], services: [] };
  const endpoints = { llm: { backends: [] }, tts: { backends: [] }, seed_vc: { backends: [] }, breeze: { backends: [] } };
  const files = {};
  const links = {};
  const ports = {};
  let port = FIRST_HOST_PORT;
  for (const card of plan.cards) {
    if (!(card.kinds || []).length) continue;
    cards.cards.push({ id: card.id, label: card.label, vendor: card.vendor, vram_mib: card.vram_mib });
    for (const kind of KINDS.filter(k => card.kinds.includes(k))) {
      const name = serviceName(kind, card);
      services[name] = modelService(plan, card, kind, port);
      ports[name] = port++;
      const url = `http://${name}:${INNER_PORT[kind]}${kind === "llm" ? "/v1" : ""}`;
      const entry = { kind, card: card.id, service: name, url };
      if (kind === "llm") {
        entry.preset = `presets-${card.id}.ini`;
        files[`llm/presets-${card.id}.ini`] = llmPreset(card);
        links[`llm/active-${card.id}.ini`] = `presets-${card.id}.ini`;
      }
      if (kind === "breeze") entry.batch = breezeBatch(card);
      cards.services.push(entry);
      endpoints[kind].backends.push({ base_url: url, enabled: true, label: `${name} on ${card.label}` });
    }
  }
  // The Qwen PRIMARY (the one server that registers and designs voices): the
  // first NVIDIA one, else the first -- lib/cards.py's rule, stated here too.
  // endpoints.json lists it first; narration.tts_pool requires it.
  const qwen = cards.services.filter(e => e.kind === "tts");
  const vendorOf = id => cards.cards.find(c => c.id === id).vendor;
  const primary = qwen.find(e => vendorOf(e.card) === "nvidia") || qwen[0];
  if (primary) {
    primary.primary = true;
    endpoints.tts.backends.sort((a, b) => Number(b.base_url === primary.url) - Number(a.base_url === primary.url));
  }
  const networks = { [NETWORK]: { external: true, name: NETWORK } };
  const modes = {};
  if (plan.role === "worker") {
    services["worker-agent"] = agentService(plan);
    files["compose.yaml"] = header("The model servers and the worker agent") + yaml({ name: PROJECT, services, networks });
    files["state/worker.token"] = `${plan.token}\n`;
    modes["state/worker.token"] = 0o600;
  } else {
    files["compose.yaml"] = header("The model servers") + yaml({ name: PROJECT, services, networks });
    files["compose.studio.yaml"] = header("The web app") + yaml({ name: STUDIO_PROJECT, services: { studio: studioService(plan) }, networks });
  }
  files["state/cards.json"] = JSON.stringify(cards, null, 1) + "\n";
  files["state/endpoints.json"] = JSON.stringify(endpoints, null, 2) + "\n";
  files["state/config.json"] = JSON.stringify({ projects_root: "/projects" }, null, 2) + "\n";
  const dirs = ["state/home", "llm/custom", "models/llm", "models/qwen3-tts", "models/seed-vc/hf", "models/breeze-tts",
    "models/campplus", ...Object.keys(services).map(n => `cache/${n}`)];
  return { project: PROJECT, studioProject: plan.role === "worker" ? null : STUDIO_PROJECT, network: NETWORK, files, links, dirs, ports,
    modes, role: plan.role === "worker" ? "worker" : "studio", agentPort: plan.role === "worker" ? AGENT_PORT : null,
    services: Object.keys(services).filter(s => s !== "worker-agent") };
}

function header(what) {
  return `# ${what} of this AudioHearth install, written by its setup.\n`
    + "# Run setup again to change it: an edit here is overwritten.\n\n";
}

// A YAML writer for what render() builds: maps, lists, strings, numbers,
// booleans. Every string is double-quoted (JSON's quoting is valid YAML), so
// no value can be read as another type.
function yaml(value, indent = 0) {
  const pad = " ".repeat(indent);
  if (Array.isArray(value)) {
    return value.map(v => (isScalar(v) ? `${pad}- ${scalar(v)}\n` : `${pad}-\n${yaml(v, indent + 2)}`)).join("");
  }
  return Object.entries(value).map(([k, v]) => {
    if (isScalar(v)) return `${pad}${k}: ${scalar(v)}\n`;
    if (Array.isArray(v) && !v.length) return `${pad}${k}: []\n`;
    return `${pad}${k}:\n${yaml(v, indent + 2)}`;
  }).join("");
}
function isScalar(v) { return v === null || ["string", "number", "boolean"].includes(typeof v); }
function scalar(v) { return typeof v === "string" ? JSON.stringify(v) : String(v); }

module.exports = { render, yaml, llmWorkers, breezeBatch, PlanError, PROJECT, STUDIO_PROJECT, LEGACY_STUDIO_PROJECT, NETWORK, KINDS, AGENT_PORT };

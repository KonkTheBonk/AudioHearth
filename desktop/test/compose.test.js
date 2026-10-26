"use strict";
// The install's compose files and state (src/install/compose.js), from the
// real images.json the release carries.
const test = require("node:test");
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { render, PlanError, llmWorkers } = require("../src/install/compose");

const IMAGES = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "servers", "images.json"), "utf8"));
const ref = (kind, vendor) => IMAGES.images.find(i => i.kind === kind && (!vendor || i.vendor === vendor)).ref;

// The test laptop: one 16 GB RTX 3080 Ti running everything.
const laptop = (extra = {}) => ({
  engine: "podman", booksDir: "/home/tester/Audiobooks", controllerDir: "/run/user/1000/audiobook-studio", images: IMAGES,
  cards: [{ id: "nvidia0", vendor: "nvidia", label: "RTX 3080 Ti Laptop GPU", vram_mib: 16384, index: 0,
    kinds: ["llm", "tts", "seed_vc", "breeze"] }],
  ...extra,
});
// This workstation's shape: the NVIDIA card second in the list on purpose.
const twoCards = (extra = {}) => laptop({
  cards: [
    { id: "amd0", vendor: "amd", label: "Radeon AI PRO R9700", vram_mib: 32624, render: "/dev/dri/renderD129", kinds: ["llm", "tts", "breeze"] },
    { id: "nvidia0", vendor: "nvidia", label: "RTX 4070 Ti SUPER", vram_mib: 16376, index: 0, kinds: ["llm", "tts", "seed_vc", "breeze"] },
  ],
  ...extra,
});

// Parsed by PyYAML, the parser podman-compose itself uses.
function parse(text) {
  return JSON.parse(execFileSync("python3", ["-c", "import json,sys,yaml; print(json.dumps(yaml.safe_load(sys.stdin)))"], { input: text }));
}

test("a one-card laptop gets one server of each kind, by digest, on its card", () => {
  const out = render(laptop());
  const compose = parse(out.files["compose.yaml"]);
  assert.equal(compose.name, "audiobook-models");
  assert.deepEqual(Object.keys(compose.services), ["llm-nvidia0", "qwen3-tts-nvidia0", "seed-vc-nvidia0", "breeze-tts-nvidia0"]);
  const s = compose.services;
  assert.equal(s["llm-nvidia0"].image, ref("llm", "nvidia"));
  assert.equal(s["breeze-tts-nvidia0"].image, ref("breeze", "nvidia"));
  assert.match(s["breeze-tts-nvidia0"].image, /^docker\.io\/konkthebonk\/audiohearth@sha256:[0-9a-f]{64}$/);
  for (const svc of Object.values(s)) {
    assert.deepEqual(svc.devices, ["nvidia.com/gpu=0"]);
    assert.deepEqual(svc.networks, ["audiobook"]);
    assert.ok(svc.security_opt.includes("label=disable"), "never relabel the user's books folder");
    assert.equal(svc.user, undefined, "rootless Podman: root in the container is the user");
    assert.match(svc.ports[0], /^127\.0\.0\.1:\d+:\d+$/);
  }
  // Every audio server sees the books folder once and serves each request's project.
  for (const name of ["qwen3-tts-nvidia0", "seed-vc-nvidia0", "breeze-tts-nvidia0"]) {
    assert.ok(s[name].volumes.includes("/home/tester/Audiobooks:/projects"), name);
    assert.equal(s[name].environment.PROJECTS_DIR, "/projects");
  }
  assert.ok(!s["llm-nvidia0"].volumes.some(v => v.includes("Audiobooks")), "the LLM needs no books");
  // Models read-only, where models.lock.json's targets put them.
  assert.ok(s["qwen3-tts-nvidia0"].volumes.includes("./models/qwen3-tts:/models:ro"));
  assert.ok(s["seed-vc-nvidia0"].volumes.includes("./models/seed-vc/hf:/models/hf:ro"));
  assert.ok(s["llm-nvidia0"].volumes.includes("./models/llm:/models:ro"));
  // An out-of-memory error exits 75 and must come back.
  assert.equal(s["qwen3-tts-nvidia0"].restart, "on-failure");
  assert.equal(s["breeze-tts-nvidia0"].restart, "on-failure");
  assert.equal(new Set(Object.values(out.ports)).size, 4, "one host port each");
});

test("the web app gets the books, its state and the controller, and nothing more", () => {
  const studio = parse(render(laptop()).files["compose.studio.yaml"]);
  assert.equal(studio.name, "audiohearth");
  const s = studio.services.studio;
  assert.equal(s.container_name, "audiohearth", "the container is named after its project");
  assert.equal(s.image, ref("studio"));
  assert.deepEqual(s.ports, ["127.0.0.1:8000:8000"]);
  assert.equal(s.network_mode, undefined);
  assert.equal(s.pid, undefined);
  assert.deepEqual(s.devices, ["nvidia.com/gpu=all"], "NVIDIA cards to read (NVML): the meters and VRAM bars");
  assert.ok(!s.volumes.some(v => /podman\.sock|docker\.sock/.test(v)), "no engine socket");
  assert.ok(s.volumes.includes("/run/user/1000/audiobook-studio:/run/audiobook"));
  assert.ok(s.volumes.includes("/home/tester/Audiobooks:/projects"));
  assert.equal(s.environment.AUDIOBOOK_CONTROLLER, "unix:///run/audiobook/controller.sock");
  assert.equal(s.environment.AUDIOBOOK_STATE_DIR, "/state");
  assert.ok(s.command.includes("0.0.0.0"), "reachable through the published port");
});

test("the state tells the server which servers exist and where", () => {
  const out = render(laptop());
  const cards = JSON.parse(out.files["state/cards.json"]);
  assert.deepEqual(cards.cards, [{ id: "nvidia0", label: "RTX 3080 Ti Laptop GPU", vendor: "nvidia", vram_mib: 16384 }]);
  const qwen = cards.services.find(e => e.kind === "tts");
  assert.deepEqual(qwen, { kind: "tts", card: "nvidia0", service: "qwen3-tts-nvidia0", url: "http://qwen3-tts-nvidia0:8090", primary: true });
  assert.deepEqual(cards.services.find(e => e.kind === "breeze").batch, [32, 8500]);
  const endpoints = JSON.parse(out.files["state/endpoints.json"]);
  assert.equal(endpoints.llm.backends[0].base_url, "http://llm-nvidia0:8080/v1");
  assert.equal(JSON.parse(out.files["state/config.json"]).projects_root, "/projects");
  assert.match(out.files["llm/presets-nvidia0.ini"], /^\[Gemma 4 12B QAT - Audiobook\]$/m, "one model id on every card");
  assert.match(out.files["llm/presets-nvidia0.ini"], /^parallel = 4$/m, "16 GB, three other servers, a desktop");
  assert.match(out.files["llm/presets-nvidia0.ini"], /^ctx-size = 240000$/m, "60k a worker");
  assert.deepEqual(out.links, { "llm/active-nvidia0.ini": "presets-nvidia0.ini" });
});

test("a machine with only AMD cards gives the web app no device at all", () => {
  const amdOnly = laptop({ cards: [{ id: "amd0", vendor: "amd", label: "R9700", vram_mib: 32624, render: "/dev/dri/renderD128", kinds: ["llm", "breeze"] }] });
  assert.equal(parse(render(amdOnly).files["compose.studio.yaml"]).services.studio.devices, undefined, "sysfs is enough");
});

test("an AMD card gets its own render node, ROCm settings and MIOpen caches", () => {
  const out = render(twoCards());
  const s = parse(out.files["compose.yaml"]).services;
  assert.deepEqual(s["breeze-tts-amd0"].devices, ["/dev/kfd:/dev/kfd", "/dev/dri/renderD129:/dev/dri/renderD129"]);
  assert.equal(s["breeze-tts-amd0"].image, ref("breeze", "amd"));
  assert.equal(s["qwen3-tts-amd0"].environment.MIOPEN_FIND_MODE, "FAST");
  assert.equal(s["qwen3-tts-amd0"].environment.PYTORCH_CUDA_ALLOC_CONF, undefined, "crashes on ROCm");
  assert.ok(s["qwen3-tts-amd0"].volumes.includes("./cache/qwen3-tts-amd0:/cache"));
  assert.ok(out.dirs.includes("cache/qwen3-tts-amd0"));
  assert.match(out.files["llm/presets-amd0.ini"], /^device = ROCm0$/m);
  assert.deepEqual(JSON.parse(out.files["state/cards.json"]).services.find(e => e.service === "breeze-tts-amd0").batch, [48, 11000]);
});

test("the NVIDIA Qwen server is the primary even when the AMD card is listed first", () => {
  const out = render(twoCards());
  const endpoints = JSON.parse(out.files["state/endpoints.json"]);
  assert.deepEqual(endpoints.tts.backends.map(b => b.base_url), ["http://qwen3-tts-nvidia0:8090", "http://qwen3-tts-amd0:8090"]);
  const qwen = JSON.parse(out.files["state/cards.json"]).services.filter(e => e.kind === "tts");
  assert.deepEqual(qwen.map(e => [e.service, !!e.primary]), [["qwen3-tts-amd0", false], ["qwen3-tts-nvidia0", true]]);
});

test("Docker runs every container as the user, AMD ones in the GPU groups", () => {
  const out = render(twoCards({ engine: "docker", uid: 1000, gid: 1000, gpuGroups: [985, 39] }));
  const s = parse(out.files["compose.yaml"]).services;
  assert.equal(s["llm-nvidia0"].user, "1000:1000");
  assert.deepEqual(s["llm-amd0"].group_add, ["985", "39"], "by number: names resolve inside the container");
  assert.equal(s["llm-nvidia0"].group_add, undefined);
  assert.equal(parse(out.files["compose.studio.yaml"]).services.studio.user, "1000:1000");
  assert.throws(() => render(twoCards({ engine: "docker" })), PlanError);
});

test("a plan with no LLM is a computer that uses a worker's (#25)", () => {
  const small = laptop();
  small.cards[0] = { ...small.cards[0], label: "RTX 3060 Ti", vram_mib: 8192, kinds: ["breeze"] };
  const out = render(small);
  assert.deepEqual(JSON.parse(out.files["state/endpoints.json"]).llm, { backends: [] }, "no LLM listed: lib/llm.py says none");
  assert.ok(!Object.keys(parse(out.files["compose.yaml"]).services).some(s => s.startsWith("llm-")));
  assert.ok(!Object.keys(out.files).some(f => f.startsWith("llm/")), "no preset for a card that runs no LLM");
});

test("a plan that cannot make a book is refused", () => {
  const noTts = laptop();
  noTts.cards[0].kinds = ["llm", "seed_vc"];
  assert.throws(() => render(noTts), /TTS/);
  const badNode = twoCards();
  badNode.cards[0].render = "/dev/dri/card0";
  assert.throws(() => render(badNode), /render node/);
});

test("the LLM leaves room for the desktop and the card's other servers", () => {
  // The 4070 failed to load 5 workers with the desktop and three idle servers on it (2026-10-08).
  assert.equal(llmWorkers({ vendor: "nvidia", vram_mib: 16376, kinds: ["llm", "tts", "seed_vc", "breeze"] }), 4);
  assert.equal(llmWorkers({ vendor: "nvidia", vram_mib: 16384, kinds: ["llm"] }), 5);
  assert.equal(llmWorkers({ vendor: "amd", vram_mib: 32624, kinds: ["llm", "tts", "breeze"] }), 5);
  assert.equal(llmWorkers({ vendor: "nvidia", vram_mib: 12288, kinds: ["llm", "breeze"] }), 1, "never none");
});

test("a worker gets its model servers on a mirror and the agent on the LAN, and no web app", () => {
  const token = "k".repeat(32);
  const out = render(laptop({ role: "worker", token, booksDir: "/home/tester/.local/share/audiobook-studio/mirror" }));
  assert.equal(out.role, "worker");
  assert.equal(out.files["compose.studio.yaml"], undefined, "no web app on a worker");
  const s = parse(out.files["compose.yaml"]).services;
  const agent = s["worker-agent"];
  assert.deepEqual(agent.ports, ["8700:8700"], "every interface: the main machine connects here");
  assert.equal(agent.environment.WORKER_TOKEN_FILE, "/state/worker.token");
  // The main machine's setup reaches these cards through the agent: presets and the app's controller.
  assert.ok(agent.volumes.includes("./llm:/llm") && agent.volumes.includes("/run/user/1000/audiobook-studio:/run/audiobook"));
  assert.equal(agent.environment.AUDIOBOOK_CONTROLLER, "unix:///run/audiobook/controller.sock");
  assert.equal(agent.environment.AUDIOBOOK_LLM_PRESETS, "/llm");
  assert.throws(() => render(laptop({ role: "worker", token, controllerDir: null })), /controllerDir/);
  assert.ok(agent.volumes.includes("/home/tester/.local/share/audiobook-studio/mirror:/projects"));
  assert.ok(s["breeze-tts-nvidia0"].volumes.includes("/home/tester/.local/share/audiobook-studio/mirror:/projects"),
    "the servers serve the mirror the agent fills");
  assert.ok(s["breeze-tts-nvidia0"].ports[0].startsWith("127.0.0.1:"), "model servers stay off the LAN");
  assert.equal(out.files["state/worker.token"], `${token}\n`);
  assert.equal(out.modes["state/worker.token"], 0o600, "readable by its owner only");
  assert.ok(!out.services.includes("worker-agent"), "the agent is not a model server to check");
  assert.throws(() => render(laptop({ role: "worker", token: "short" })), /token/);
});

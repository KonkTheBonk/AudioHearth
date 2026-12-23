"use strict";
// Is the container engine the user picked ready for the cards they chose? The
// setup wizard's second step. Every problem comes with the commands that fix it
// on this OS (/etc/os-release) -- shown to the user, never run by the app:
// they need root, and the user should see what is done to their system.
//
// `env` (the command runner, file reads, access checks, the uid) is injectable
// for the tests.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { run } = require("../backend");
const cdi = require("./cdi");

const defaultEnv = {
  run,
  readFile: file => { try { return fs.readFileSync(file, "utf8"); } catch { return null; } },
  canWrite: file => { try { fs.accessSync(file, fs.constants.R_OK | fs.constants.W_OK); return true; } catch { return false; } },
  uid: () => process.getuid(),
  user: () => os.userInfo().username,
  groups: () => process.getgroups(),          // what THIS session has, not what /etc/group says
};

// A group the user was added to after this session began: /etc/group lists
// them, but the running session -- and every program it starts, this app
// included -- still lacks it until they log out and back in. Seen on the test
// laptop 2026-10-08: "usermod -aG docker" was asked for again and again.
function addedButNotActive(name, env) {
  const line = (env.readFile("/etc/group") || "").split("\n").find(l => l.startsWith(`${name}:`));
  if (!line) return false;
  const [, , gid, members] = line.split(":");
  const listed = (members || "").split(",").map(s => s.trim()).includes(env.user());
  return listed && !env.groups().includes(Number(gid));
}

const RELOGIN = "You were added to it, but this session started before that. Log out and back in (if that is not "
  + "enough, restart the computer), then open AudioHearth again.";

// "fedora" | "arch" | "debian" | null, from ID and ID_LIKE.
function osFamily(osRelease) {
  const get = key => ((osRelease || "").match(new RegExp(`^${key}="?([^"\\n]*)"?$`, "m")) || [])[1] || "";
  const ids = [get("ID"), ...get("ID_LIKE").split(/\s+/)].map(s => s.toLowerCase());
  if (ids.some(i => ["fedora", "rhel", "centos"].includes(i))) return "fedora";
  if (ids.some(i => ["arch", "cachyos", "manjaro", "endeavouros"].includes(i))) return "arch";
  if (ids.some(i => ["debian", "ubuntu"].includes(i))) return "debian";
  return null;
}

const NVIDIA_REPO = {
  fedora: ["curl -s -L https://nvidia.github.io/libnvidia-container/stable/rpm/nvidia-container-toolkit.repo | sudo tee /etc/yum.repos.d/nvidia-container-toolkit.repo",
    "sudo dnf install -y nvidia-container-toolkit"],
  arch: ["sudo pacman -Syu --needed nvidia-container-toolkit"],
  debian: ["curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg",
    "curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list",
    "sudo apt-get update && sudo apt-get install -y nvidia-container-toolkit"],
};
// Every install refreshes the package lists first: `pacman -S` on stale lists
// asks the mirrors for versions they no longer have (404s on a friend's
// CachyOS, 2026-10-16), and `apt-get install` on a fresh system finds nothing.
// `-Syu` on Arch, since a partial upgrade is unsupported there.
const INSTALL = {
  podman: { fedora: ["sudo dnf install -y podman podman-compose"], arch: ["sudo pacman -Syu --needed podman podman-compose"],
    debian: ["sudo apt-get update && sudo apt-get install -y podman podman-compose"] },
  "podman-compose": { fedora: ["sudo dnf install -y podman-compose"], arch: ["sudo pacman -Syu --needed podman-compose"],
    debian: ["sudo apt-get update && sudo apt-get install -y podman-compose"] },
  docker: { fedora: ["sudo dnf install -y dnf-plugins-core",
    "sudo dnf config-manager addrepo --from-repofile=https://download.docker.com/linux/fedora/docker-ce.repo",
    "sudo dnf install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin"],
  arch: ["sudo pacman -Syu --needed docker docker-compose"], debian: ["sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2"] },
};
const GENERIC = "See your distribution's documentation for this package.";

function commands(table, family) { return family && table[family] ? table[family] : null; }

function problem(id, title, detail, cmds, extra = {}) {
  return { id, title, detail, commands: cmds || [], help: cmds ? null : GENERIC, ...extra };
}

// The NVIDIA cards the plan uses, by CDI name ("nvidia.com/gpu=0").
function cdiNames(cards) { return cards.filter(c => c.vendor === "nvidia").map(c => `nvidia.com/gpu=${c.index}`); }

// The list of driver files names one that is gone (./cdi.js), or null. Also
// asked again right before servers are replaced: an update can come in between.
function cdiProblem(cards, env = defaultEnv) {
  const stale = cdi.stale(cdiNames(cards).map(n => n.split("=")[1]), env.cdi);
  if (!stale.length) return null;
  const missing = stale.flatMap(s => s.missing);
  return problem("nvidia-cdi-stale", "The NVIDIA driver's file list is out of date",
    `${cdi.WHY} Missing: ${missing.slice(0, 3).join(", ")}${missing.length > 3 ? ` and ${missing.length - 3} more` : ""}.`,
    stale.map(s => cdi.regenerate(s.file)));
}

async function nvidiaChecks(engine, cards, family, env) {
  const wanted = cdiNames(cards);
  if (!wanted.length) return [];
  const out = [];
  const ctk = await env.run("nvidia-ctk", ["--version"], { timeoutMs: 15000 });
  if (ctk.code !== 0) {
    const install = commands(NVIDIA_REPO, family);
    out.push(problem("nvidia-toolkit", "The NVIDIA Container Toolkit is not installed",
      "Containers reach an NVIDIA card through it.", install && [...install, "sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml",
        ...(engine === "docker" ? ["sudo nvidia-ctk runtime configure --runtime=docker --cdi.enabled", "sudo systemctl restart docker"] : [])]));
    return out;
  }
  // The CDI spec names each card; it is generated from the installed driver
  // and goes stale when the driver's libraries change (seen 2026-10-07 and
  // 2026-12-23 after updates): regenerating it is the fix either way.
  const list = await env.run("nvidia-ctk", ["cdi", "list"], { timeoutMs: 15000 });
  const missing = wanted.filter(name => !(list.stdout || "").split(/\s+/).includes(name));
  if (list.code !== 0 || missing.length) {
    out.push(problem("nvidia-cdi", "The NVIDIA cards are not described for containers (CDI)",
      missing.length ? `Not listed: ${missing.join(", ")}.` : "nvidia-ctk could not list the CDI devices.",
      [cdi.command(env.cdi)]));
  } else {
    const stale = cdiProblem(cards, env);
    if (stale) out.push(stale);
  }
  if (engine === "docker") {
    const info = await env.run("docker", ["info", "--format", "{{json .CDISpecDirs}}"], { timeoutMs: 20000 });
    const dirs = (() => { try { return JSON.parse(info.stdout.trim()) || []; } catch { return []; } })();
    if (!dirs.length) {
      out.push(problem("docker-cdi", "Docker does not read CDI device descriptions",
        "Docker needs CDI switched on to give a container one NVIDIA card.",
        ["sudo nvidia-ctk runtime configure --runtime=docker --cdi.enabled", "sudo systemctl restart docker"]));
    }
  }
  return out;
}

function amdChecks(cards, env) {
  const amd = cards.filter(c => c.vendor === "amd");
  if (!amd.length) return [];
  const blocked = ["/dev/kfd", ...amd.map(c => c.render)].filter(dev => !env.canWrite(dev));
  if (!blocked.length) return [];
  if (["render", "video"].some(g => addedButNotActive(g, env))) {
    return [problem("amd-relogin", "Log out and back in to use the AMD card", `No access to ${blocked.join(", ")} yet. ${RELOGIN}`, [])];
  }
  return [problem("amd-groups", "This user cannot use the AMD card",
    `No access to ${blocked.join(", ")}. ROCm needs the render and video groups; log out and back in after adding them.`,
    ["sudo usermod -aG render,video $USER"])];
}

// A worker is reached on its agent's port: a firewall that blocks it makes
// the worker invisible. firewalld (Fedora) can be asked; ufw (Ubuntu) cannot
// without root, so it gets a note, not a blocking problem.
async function firewallChecks(port, env = defaultEnv) {
  const state = await env.run("firewall-cmd", ["--state"], { timeoutMs: 10000 });
  if (state.code === 0 && /running/.test(state.stdout)) {
    const q = await env.run("firewall-cmd", ["--query-port", `${port}/tcp`], { timeoutMs: 10000 });
    const answer = q.stdout.trim();
    if (answer === "yes") return { problems: [], warnings: [] };
    const fix = [`sudo firewall-cmd --permanent --add-port=${port}/tcp`, "sudo firewall-cmd --reload"];
    if (answer === "no") {
      return { problems: [problem("firewall", "The firewall blocks the worker's port",
        `Other computers reach this worker on port ${port}/tcp, which the firewall (firewalld) blocks.`, fix)], warnings: [] };
    }
    return { problems: [], warnings: [problem("firewall-unknown", "Could not ask the firewall about the worker's port",
      `If other computers cannot reach this worker, open port ${port}/tcp.`, fix)] };
  }
  if (/^\s*ENABLED\s*=\s*yes/m.test(env.readFile("/etc/ufw/ufw.conf") || "")) {
    return { problems: [], warnings: [problem("ufw", "The firewall (ufw) may block the worker's port",
      `Other computers reach this worker on port ${port}/tcp.`, [`sudo ufw allow ${port}/tcp`])] };
  }
  return { problems: [], warnings: [] };
}

// {ok, family, version, problems: [{id, title, detail, commands, help}], warnings: [...]}
// options.agentPort: set for a worker -- its firewall is checked too.
async function check(engine, cards, env = defaultEnv, options = {}) {
  const family = osFamily(env.readFile("/etc/os-release"));
  const problems = [];
  let version = null;
  if (engine === "podman") {
    const v = await env.run("podman", ["--version"], { timeoutMs: 15000 });
    if (v.code !== 0) {
      problems.push(problem("podman", "Podman is not installed", "", commands(INSTALL.podman, family)));
      return { ok: false, family, version, problems };
    }
    version = v.stdout.trim();
    if (env.uid() === 0) problems.push(problem("root", "Running as root", "Run AudioHearth as your own user: Podman then runs rootless and files are yours.", []));
    const compose = await env.run("podman-compose", ["--version"], { timeoutMs: 15000 });
    if (compose.code !== 0) problems.push(problem("podman-compose", "podman-compose is not installed", "", commands(INSTALL["podman-compose"], family)));
  } else if (engine === "docker") {
    const v = await env.run("docker", ["--version"], { timeoutMs: 15000 });
    if (v.code !== 0) {
      problems.push(problem("docker", "Docker is not installed", "",
        commands(INSTALL.docker, family) && [...commands(INSTALL.docker, family), "sudo systemctl enable --now docker", "sudo usermod -aG docker $USER"]));
      return { ok: false, family, version, problems };
    }
    version = v.stdout.trim();
    const info = await env.run("docker", ["info", "--format", "{{.ServerVersion}}"], { timeoutMs: 20000 });
    if (info.code !== 0) {
      const denied = /permission denied/i.test(info.out || "");
      if (denied && addedButNotActive("docker", env)) {
        problems.push(problem("docker-relogin", "Log out and back in to use Docker", `You are in the docker group. ${RELOGIN}`, []));
      } else {
        problems.push(denied
          ? problem("docker-group", "This user may not use Docker",
            "Add yourself to the docker group, then log out and back in (or restart the computer): the group only applies to sessions started after it.",
            ["sudo usermod -aG docker $USER"])
          : problem("docker-daemon", "The Docker daemon is not running", "", ["sudo systemctl enable --now docker"]));
      }
      return { ok: false, family, version, problems };
    }
    const compose = await env.run("docker", ["compose", "version"], { timeoutMs: 15000 });
    if (compose.code !== 0) {
      problems.push(problem("docker-compose", "Docker Compose is not installed", "",
        commands({ fedora: ["sudo dnf install -y docker-compose-plugin"], arch: ["sudo pacman -Syu --needed docker-compose"],
          debian: ["sudo apt-get update && sudo apt-get install -y docker-compose-v2"] }, family)));
    }
  } else {
    throw new Error(`Unknown engine ${engine}`);
  }
  problems.push(...await nvidiaChecks(engine, cards, family, env));
  problems.push(...amdChecks(cards, env));
  const warnings = [];
  if (options.agentPort) {
    const fw = await firewallChecks(options.agentPort, env);
    problems.push(...fw.problems);
    warnings.push(...fw.warnings);
  }
  return { ok: !problems.length, family, version, problems, warnings };
}

// Capacity is measured on this host only. A daemon can return plausible host
// paths while running elsewhere (SSH/TCP, Podman remote, Docker Desktop VM).
// Never stat those paths on the client and claim it measured the server disk.
async function storageLocations(engine, { run: command = run, env = process.env,
  readFile = file => fs.readFileSync(file, "utf8") } = {}) {
  const unknown = reason => ({ local: false, images: null, temporary: null, runtime: null, reason });
  if (!["docker", "podman"].includes(engine)) return unknown("No supported engine selected.");
  const json = async (args) => {
    try {
      const r = await command(engine, args, { timeoutMs: 20000 });
      return r.code === 0 ? JSON.parse(r.stdout.trim()) : null;
    } catch { return null; }
  };
  if (engine === "docker") {
    let endpoint = env.DOCKER_HOST;
    if (env.DOCKER_CONTEXT || !endpoint) {
      const args = ["context", "inspect", ...(env.DOCKER_CONTEXT ? [env.DOCKER_CONTEXT] : []), "--format", "{{json .Endpoints.docker.Host}}"];
      endpoint = await json(args);
    }
    if (typeof endpoint !== "string" || !endpoint.startsWith("unix://")) return unknown("Docker's local socket could not be established; remote engine capacity is unknown.");
    const info = await json(["info", "--format", "{{json .}}"]);
    if (!info) return unknown("Docker storage metadata is unavailable.");
    if (/docker desktop/i.test(info.OperatingSystem || "")) return unknown("Docker Desktop stores images inside its VM; host capacity is unknown.");
    const root = typeof info.DockerRootDir === "string" && path.isAbsolute(info.DockerRootDir) ? info.DockerRootDir : null;
    // data-root does not locate containerd's independent image store. Do not
    // guess /var/lib/containerd or read privileged daemon configuration.
    if (JSON.stringify(info.DriverStatus || []).includes("io.containerd.snapshotter")) {
      return { local: true, runtime: root, images: null, temporary: null,
        reason: "Docker uses a separate containerd image store; its location and capacity could not be resolved." };
    }
    if (info.Driver !== "overlay2" && info.Driver !== "vfs") return unknown("Docker's storage driver cannot be measured as a host directory.");
    return { local: true, runtime: root, images: root, temporary: root,
      reason: root ? null : "Docker did not report an absolute storage path." };
  }
  const info = await json(["info", "--format", "json"]);
  if (!info) return unknown("Podman storage metadata is unavailable.");
  if (info.host?.serviceIsRemote !== false || env.CONTAINER_HOST || env.CONTAINER_CONNECTION) return unknown("Podman's engine is remote or its locality is unknown.");
  const store = info.store || {};
  const absolute = value => typeof value === "string" && path.isAbsolute(value) ? value : null;
  const root = absolute(store.graphRoot);
  let images = absolute(store.imageStore); // Older versions report only {number}.
  let reason = null;
  if (!images && store.configFile) {
    try {
      const text = readFile(store.configFile);
      let inStorage = false;
      const lines = [];
      for (const line of text.split("\n")) {
        const header = line.match(/^\s*\[([^\]]+)\]/);
        if (header) inStorage = header[1] === "storage";
        else if (inStorage) lines.push(line);
      }
      const section = lines.join("\n");
      const setting = section.match(/^\s*imagestore\s*=\s*(["'])(.*?)\1\s*(?:#.*)?$/m);
      if (/^\s*imagestore\s*=/m.test(section) && !setting) reason = "Podman's image-store setting could not be resolved.";
      if (setting?.[2]) {
        images = absolute(setting[2]);
        if (!images) reason = "Podman's image-store path is not absolute.";
      }
    } catch (e) {
      if (e.code !== "ENOENT") reason = "Podman's storage configuration is inaccessible; image-store capacity is unknown.";
    }
  }
  return { local: true, runtime: root, images: reason ? null : images || root,
    temporary: absolute(store.imageCopyTmpDir), reason: reason || (!root ? "Podman did not report an absolute storage path." : null) };
}

module.exports = { cdiProblem, check, firewallChecks, osFamily, addedButNotActive, storageLocations };

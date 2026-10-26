"use strict";
// The engine checks (src/install/engine.js) on made-up machines: what is
// installed is a table of fake command answers.
const test = require("node:test");
const assert = require("node:assert/strict");
const { check, osFamily } = require("../src/install/engine");

const FEDORA = 'NAME="Fedora Linux"\nID=fedora\nVERSION_ID=42\n';
const UBUNTU = 'NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n';
const nvidia = [{ id: "nvidia0", vendor: "nvidia", index: 0 }];
const amd = [{ id: "amd0", vendor: "amd", render: "/dev/dri/renderD128" }];

// answers: {"podman --version": [code, stdout, out?]}; anything unlisted is "not found".
function machine(osRelease, answers, { writable = true, uid = 1000, groupFile = "", groups = [1000] } = {}) {
  return {
    run: async (cmd, args) => {
      const a = answers[[cmd, ...args].join(" ")];
      return a ? { code: a[0], stdout: a[1], out: a[2] ?? a[1] } : { code: 127, stdout: "", out: `${cmd}: not found` };
    },
    readFile: file => (file === "/etc/group" ? groupFile : osRelease),
    canWrite: () => writable,
    uid: () => uid,
    user: () => "tester",
    groups: () => groups,
  };
}
const podmanOk = {
  "podman --version": [0, "podman version 5.6.1\n"],
  "podman-compose --version": [0, "podman-compose version 1.5.0\n"],
};

test("the test laptop before setup: Fedora, Podman, no NVIDIA toolkit -> dnf commands", async () => {
  const r = await check("podman", nvidia, machine(FEDORA, podmanOk));
  assert.equal(r.ok, false);
  assert.equal(r.family, "fedora");
  assert.deepEqual(r.problems.map(p => p.id), ["nvidia-toolkit"]);
  const cmds = r.problems[0].commands.join("\n");
  assert.match(cmds, /yum\.repos\.d\/nvidia-container-toolkit\.repo/);
  assert.match(cmds, /sudo dnf install -y nvidia-container-toolkit/);
  assert.match(cmds, /nvidia-ctk cdi generate --output=\/etc\/cdi\/nvidia\.yaml/);
  assert.doesNotMatch(cmds, /docker/, "Podman reads CDI without a runtime change");
});

test("the test laptop ready: toolkit and CDI in place -> nothing to do", async () => {
  const r = await check("podman", nvidia, machine(FEDORA, { ...podmanOk,
    "nvidia-ctk --version": [0, "NVIDIA Container Toolkit CLI version 1.18.0\n"],
    "nvidia-ctk cdi list": [0, "nvidia.com/gpu=0\nnvidia.com/gpu=GPU-abc\nnvidia.com/gpu=all\n"] }));
  assert.deepEqual(r.problems, []);
  assert.equal(r.ok, true);
});

test("a CDI spec without the chosen card asks for it to be regenerated", async () => {
  const r = await check("podman", [{ id: "nvidia1", vendor: "nvidia", index: 1 }], machine(FEDORA, { ...podmanOk,
    "nvidia-ctk --version": [0, "1.18.0"], "nvidia-ctk cdi list": [0, "nvidia.com/gpu=0\nnvidia.com/gpu=all\n"] }));
  assert.deepEqual(r.problems.map(p => [p.id, p.detail]), [["nvidia-cdi", "Not listed: nvidia.com/gpu=1."]]);
  assert.deepEqual(r.problems[0].commands, ["sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml"]);
});

test("no Podman at all: install it first, nothing else is checked", async () => {
  const r = await check("podman", nvidia, machine(UBUNTU, {}));
  assert.deepEqual(r.problems.map(p => p.id), ["podman"]);
  assert.deepEqual(r.problems[0].commands, ["sudo apt-get update && sudo apt-get install -y podman podman-compose"]);
});

test("Arch-family commands refresh the package lists first", async () => {
  // `pacman -S` on stale package lists asks the mirrors for versions they no
  // longer have: a CachyOS install failed with 404s (2026-10-16).
  const r = await check("podman", nvidia, machine('NAME="CachyOS Linux"\nID=cachyos\nID_LIKE=arch\n', {}));
  assert.deepEqual(r.problems[0].commands, ["sudo pacman -Syu --needed podman podman-compose"]);
});

test("Docker: a user outside the docker group is told so, not 'not running'", async () => {
  const r = await check("docker", nvidia, machine(UBUNTU, {
    "docker --version": [0, "Docker version 28.5.1"],
    "docker info --format {{.ServerVersion}}": [1, "", "permission denied while trying to connect to the Docker daemon socket"] }));
  assert.deepEqual(r.problems.map(p => p.id), ["docker-group"]);
  assert.deepEqual(r.problems[0].commands, ["sudo usermod -aG docker $USER"]);
});

test("Docker without CDI switched on gets the runtime command", async () => {
  const r = await check("docker", nvidia, machine(FEDORA, {
    "docker --version": [0, "Docker version 28.5.1"], "docker info --format {{.ServerVersion}}": [0, "28.5.1"],
    "docker compose version": [0, "Docker Compose version v2.40"],
    "nvidia-ctk --version": [0, "1.18.0"], "nvidia-ctk cdi list": [0, "nvidia.com/gpu=0\n"],
    "docker info --format {{json .CDISpecDirs}}": [0, "[]\n"] }));
  assert.deepEqual(r.problems.map(p => p.id), ["docker-cdi"]);
  assert.match(r.problems[0].commands.join(" "), /--cdi\.enabled/);
});

test("an AMD card the user cannot open asks for the render and video groups", async () => {
  const r = await check("podman", amd, machine(FEDORA, podmanOk, { writable: false }));
  assert.deepEqual(r.problems.map(p => p.id), ["amd-groups"]);
  assert.match(r.problems[0].detail, /\/dev\/kfd, \/dev\/dri\/renderD128/);
});

test("an unknown distribution gets no guessed commands", async () => {
  const r = await check("podman", nvidia, machine('ID=gentoo\n', {}));
  assert.deepEqual(r.problems[0].commands, []);
  assert.ok(r.problems[0].help);
});

test("distributions are grouped by their package manager", () => {
  assert.equal(osFamily('ID=cachyos\nID_LIKE=arch\n'), "arch");
  assert.equal(osFamily('ID="rhel"\n'), "fedora");
  assert.equal(osFamily('ID=linuxmint\nID_LIKE="ubuntu debian"\n'), "debian");
  assert.equal(osFamily(null), null);
});

test("added to the docker group but not logged in again: says so, asks for no command", async () => {
  // The test laptop, 2026-10-08: usermod was asked for again and again until a restart.
  const answers = { "docker --version": [0, "Docker version 28.5.1"],
    "docker info --format {{.ServerVersion}}": [1, "", "permission denied while trying to connect to the Docker daemon socket"] };
  const r = await check("docker", nvidia, machine(FEDORA, answers, { groupFile: "wheel:x:10:tester\ndocker:x:975:tester\n", groups: [1000, 10] }));
  assert.deepEqual(r.problems.map(p => p.id), ["docker-relogin"]);
  assert.deepEqual(r.problems[0].commands, []);
  assert.match(r.problems[0].detail, /Log out and back in/);
  const fresh = await check("docker", nvidia, machine(FEDORA, answers, { groupFile: "docker:x:975:someone\n" }));
  assert.deepEqual(fresh.problems.map(p => p.id), ["docker-group"], "not in the group yet: add them");
});

test("an AMD card after usermod, before logging in again, gets the same advice", async () => {
  const r = await check("podman", amd, machine(FEDORA, podmanOk, { writable: false, groupFile: "render:x:105:tester\nvideo:x:39:tester\n", groups: [1000] }));
  assert.deepEqual(r.problems.map(p => p.id), ["amd-relogin"]);
});

test("a worker behind firewalld with its port closed gets the two commands that open it", async () => {
  const answers = { ...podmanOk, "firewall-cmd --state": [0, "running\n"], "firewall-cmd --query-port 8700/tcp": [1, "no\n"],
    "nvidia-ctk --version": [0, "1.18"], "nvidia-ctk cdi list": [0, "nvidia.com/gpu=0\n"] };
  const r = await check("podman", nvidia, machine(FEDORA, answers), { agentPort: 8700 });
  assert.deepEqual(r.problems.map(p => p.id), ["firewall"]);
  assert.deepEqual(r.problems[0].commands, ["sudo firewall-cmd --permanent --add-port=8700/tcp", "sudo firewall-cmd --reload"]);
  const open = await check("podman", nvidia, machine(FEDORA, { ...answers, "firewall-cmd --query-port 8700/tcp": [0, "yes\n"] }), { agentPort: 8700 });
  assert.equal(open.ok, true);
  const studio = await check("podman", nvidia, machine(FEDORA, answers));
  assert.equal(studio.ok, true, "a studio install opens no port: its firewall is not checked");
});

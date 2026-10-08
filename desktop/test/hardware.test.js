"use strict";
// The hardware scan (src/install/hardware.js) against made-up machines: a fake
// nvidia-smi and a sysfs tree in a temp folder.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { scan, capabilities, gfxName } = require("../src/install/hardware");

const IMAGES = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "servers", "images.json"), "utf8"));

function machine({ nvidia = "", amd = [] }) {
  const sys = fs.mkdtempSync(path.join(os.tmpdir(), "hw-"));
  const pciIds = path.join(sys, "pci.ids");
  fs.writeFileSync(pciIds, "1002  Advanced Micro Devices, Inc. [AMD/ATI]\n\t1681  Rembrandt [Radeon 680M]\n\t7551  Navi 48 [Radeon AI PRO R9700]\n10de  NVIDIA Corporation\n");
  amd.forEach(({ minor, device, vram, gfx }, i) => {
    const dev = path.join(sys, "class", "drm", `renderD${minor}`, "device");
    fs.mkdirSync(dev, { recursive: true });
    fs.writeFileSync(path.join(dev, "vendor"), "0x1002\n");
    fs.writeFileSync(path.join(dev, "device"), `0x${device}\n`);
    fs.writeFileSync(path.join(dev, "mem_info_vram_total"), `${vram}\n`);
    const node = path.join(sys, "class", "kfd", "kfd", "topology", "nodes", String(i + 1));
    fs.mkdirSync(node, { recursive: true });
    fs.writeFileSync(path.join(node, "properties"), `cpu_cores_count 0\ngfx_target_version ${gfx}\ndrm_render_minor ${minor}\n`);
  });
  // The CPU's KFD node: no render node, no gfx target.
  const cpu = path.join(sys, "class", "kfd", "kfd", "topology", "nodes", "0");
  fs.mkdirSync(cpu, { recursive: true });
  fs.writeFileSync(path.join(cpu, "properties"), "cpu_cores_count 16\ngfx_target_version 0\ndrm_render_minor 0\n");
  const run = async cmd => (cmd === "nvidia-smi" && nvidia ? { code: 0, stdout: nvidia, out: nvidia } : { code: 127, stdout: "", out: "not found" });
  return { run, sys, pciIds };
}

test("the test laptop: the RTX 3080 Ti runs everything, the integrated Radeon nothing", async () => {
  const env = machine({
    nvidia: "0, NVIDIA GeForce RTX 3080 Ti Laptop GPU, 16384, 8.6, 580.95.05, GPU-abc\n",
    amd: [{ minor: 128, device: "1681", vram: 536870912, gfx: 100305 }],
  });
  const cards = await scan(env);
  assert.deepEqual(cards.map(c => [c.id, c.label, c.vram_mib]), [
    ["nvidia0", "RTX 3080 Ti Laptop GPU", 16384], ["amd0", "Radeon 680M", 512]]);
  assert.equal(cards[1].gfx, "gfx1035");
  assert.equal(cards[1].render, "/dev/dri/renderD128");
  const nv = capabilities(cards[0], IMAGES);
  assert.ok(Object.values(nv).every(c => c.ok), JSON.stringify(nv));
  const igpu = capabilities(cards[1], IMAGES);
  assert.ok(Object.values(igpu).every(c => !c.ok));
  assert.match(igpu.breeze.reason, /built for gfx1201; this card is gfx1035/);
});

test("this workstation: the R9700 is matched to its render node and runs everything", async () => {
  const env = machine({
    nvidia: "0, NVIDIA GeForce RTX 4070 Ti SUPER, 16376, 8.9, 615.71.09, GPU-748\n",
    amd: [{ minor: 129, device: "7551", vram: 34208743424, gfx: 120001 }],
  });
  const [nv, amd] = await scan(env);
  assert.equal(nv.compute_cap, "8.9");
  assert.deepEqual([amd.label, amd.gfx, amd.render, amd.vram_mib], ["Radeon AI PRO R9700", "gfx1201", "/dev/dri/renderD129", 32624]);
  for (const card of [nv, amd]) assert.ok(Object.values(capabilities(card, IMAGES)).every(c => c.ok));
});

test("cards the images or the driver cannot serve are refused with the reason", async () => {
  const [blackwell, old, small] = await scan(machine({
    nvidia: "0, NVIDIA GeForce RTX 5090, 32607, 12.0, 590.10, a\n1, NVIDIA GeForce RTX 3090, 24576, 8.6, 570.1, b\n2, NVIDIA GeForce RTX 3060, 6144, 8.6, 590.1, c\n",
  }));
  const b = capabilities(blackwell, IMAGES);
  assert.ok(b.breeze.ok && b.tts.ok, "torch 2.9's sm_120");
  assert.match(b.seed_vc.reason, /compute capability 12\.0/, "seed-vc's torch 2.4 stops at sm_90");
  assert.match(capabilities(old, IMAGES).llm.reason, /driver 580 or newer/);
  assert.ok(capabilities(old, IMAGES).breeze.ok, "only the LLM's CUDA 13 needs the new driver");
  assert.match(capabilities(small, IMAGES).breeze.reason, /needs about 10 GB/);
});

test("a machine with no GPU tools and no AMD card has no cards", async () => {
  assert.deepEqual(await scan(machine({})), []);
});

test("gfx targets are spelled as ROCm spells them", () => {
  assert.equal(gfxName(120001), "gfx1201");
  assert.equal(gfxName(110000), "gfx1100");
  assert.equal(gfxName(90010), "gfx90a");
  assert.equal(gfxName(0), null);
});

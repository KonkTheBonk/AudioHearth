"use strict";
// What GPUs this machine has, and which model servers each one can run --
// the setup wizard's first step. Nothing here needs ROCm or CUDA on the host:
//   NVIDIA  nvidia-smi (the driver ships it)
//   AMD     sysfs: /sys/class/drm/renderD*/device (vendor 0x1002, VRAM) and the
//           KFD topology (/sys/class/kfd/kfd/topology/nodes/*/properties: the
//           gfx target, matched to its render node by drm_render_minor)
// `env` (the command runner and the sysfs root) is injectable for the tests.
const fs = require("node:fs");
const path = require("node:path");
const { run } = require("../backend");

// What each kind needs, beside an image built for the card. Peaks measured on
// the development machine (lib/cards.py): Breeze ~7.7 GB plus a batch, the LLM
// ~8.1 GB at one 60k worker, Qwen ~4.2 GB plus a batch, seed-vc ~5 GB with F0.
const MIN_VRAM_MIB = { llm: 10000, breeze: 10000, tts: 8000, seed_vc: 8000 };
const IMAGE_KIND = { llm: "llm", tts: "qwen", seed_vc: "seed-vc", breeze: "breeze" };
const LABELS = { llm: "LLM", tts: "Qwen3-TTS", seed_vc: "seed-vc", breeze: "Breeze TTS 2" };
// The upstream llama.cpp CUDA 13 image needs this driver (servers/README.md).
const MIN_NVIDIA_DRIVER = 580;

const defaultEnv = { run, sys: "/sys", pciIds: "/usr/share/hwdata/pci.ids" };

async function nvidiaCards(env) {
  const r = await env.run("nvidia-smi", ["--query-gpu=index,name,memory.total,compute_cap,driver_version,uuid",
    "--format=csv,noheader,nounits"], { timeoutMs: 15000 });
  if (r.code !== 0) return [];
  return r.stdout.split("\n").map(l => l.trim()).filter(Boolean).map(line => {
    const [index, name, mem, cc, driver, uuid] = line.split(",").map(s => s.trim());
    return { id: `nvidia${index}`, vendor: "nvidia", index: Number(index), label: name.replace(/^NVIDIA (GeForce )?/, ""),
      vram_mib: Number(mem), compute_cap: cc, driver, uuid };
  });
}

function read(file) { try { return fs.readFileSync(file, "utf8").trim(); } catch { return null; } }

// gfx_target_version = major*10000 + minor*100 + stepping -> "gfx" + major + minor + stepping (hex):
// 120001 -> gfx1201, 110000 -> gfx1100, 90010 -> gfx90a.
function gfxName(version) {
  const v = Number(version);
  if (!v) return null;
  const major = Math.floor(v / 10000), minor = Math.floor(v / 100) % 100, step = v % 100;
  return `gfx${major}${minor}${step.toString(16)}`;
}

function pciName(pciIds, vendor, device) {
  let text;
  try { text = fs.readFileSync(pciIds, "utf8"); } catch { return null; }
  const v = vendor.replace(/^0x/, ""), d = device.replace(/^0x/, "");
  const start = text.search(new RegExp(`(^|\\n)${v}  `));
  if (start < 0) return null;
  const block = text.slice(start).replace(/^\n/, "");
  const end = block.search(/\n[0-9a-f]{4}  /);         // the next vendor
  const m = (end < 0 ? block : block.slice(0, end)).match(new RegExp(`\\n\\t${d}  ([^\\n]+)`));
  if (!m) return null;
  const bracket = m[1].match(/\[([^\]]+)\]\s*$/);     // "Navi 48 [Radeon AI PRO R9700]" -> the product name
  return bracket ? bracket[1] : m[1];
}

function amdCards(env) {
  const drm = path.join(env.sys, "class", "drm");
  const kfd = path.join(env.sys, "class", "kfd", "kfd", "topology", "nodes");
  const gfxByMinor = {};
  for (const node of (() => { try { return fs.readdirSync(kfd); } catch { return []; } })()) {
    const props = read(path.join(kfd, node, "properties")) || "";
    const get = key => (props.match(new RegExp(`^${key} (\\d+)$`, "m")) || [])[1];
    if (get("drm_render_minor") && Number(get("gfx_target_version"))) gfxByMinor[get("drm_render_minor")] = gfxName(get("gfx_target_version"));
  }
  const cards = [];
  const entries = (() => { try { return fs.readdirSync(drm).filter(n => /^renderD\d+$/.test(n)).sort(); } catch { return []; } })();
  for (const name of entries) {
    const dev = path.join(drm, name, "device");
    if (read(path.join(dev, "vendor")) !== "0x1002") continue;
    const minor = name.slice("renderD".length);
    const vram = Number(read(path.join(dev, "mem_info_vram_total")) || 0);
    const device = read(path.join(dev, "device")) || "";
    cards.push({ id: `amd${cards.length}`, vendor: "amd", render: `/dev/dri/${name}`, gfx: gfxByMinor[minor] || null,
      label: pciName(env.pciIds, "1002", device) || `AMD GPU ${device}`, vram_mib: Math.round(vram / 1048576) });
  }
  return cards;
}

async function scan(env = defaultEnv) {
  return [...await nvidiaCards(env), ...amdCards(env)];
}

// Does the image's build cover this card? NVIDIA: a compiled sm_XY of the same
// major version and no higher minor (sm_86 code runs on an 8.9 card). AMD: the
// exact gfx target -- the ROCm images carry gfx1201's kernels only. An image
// without an arch list (the upstream llama.cpp ones) is taken as covering it.
function covers(image, card) {
  const archs = image.torch && image.torch.archs;
  if (!archs) return true;
  if (card.vendor === "amd") return !!card.gfx && archs.includes(card.gfx);
  const [major, minor] = String(card.compute_cap || "").split(".").map(Number);
  if (!Number.isFinite(major)) return false;
  return archs.some(a => {
    const m = a.match(/^sm_(\d+)(\d)$/);
    return m && Number(m[1]) === major && Number(m[2]) <= minor;
  });
}

// {kind: {ok, reason}} for one card against the release's images.
function capabilities(card, images) {
  const out = {};
  for (const kind of Object.keys(IMAGE_KIND)) {
    const image = (images.images || []).find(i => i.kind === IMAGE_KIND[kind] && i.vendor === card.vendor);
    let reason = null;
    if (!image) reason = `No ${LABELS[kind]} image for ${card.vendor === "nvidia" ? "NVIDIA" : "AMD"} cards in this release.`;
    else if (!covers(image, card)) {
      reason = card.vendor === "amd"
        ? `The ${LABELS[kind]} image is built for ${image.torch.archs.join(", ")}; this card is ${card.gfx || "of an unknown type"}.`
        : `The ${LABELS[kind]} image does not support compute capability ${card.compute_cap}.`;
    } else if (card.vram_mib < MIN_VRAM_MIB[kind]) {
      reason = `${LABELS[kind]} needs about ${Math.round(MIN_VRAM_MIB[kind] / 1024)} GB of video memory; this card has ${(card.vram_mib / 1024).toFixed(1)} GB.`;
    } else if (kind === "llm" && card.vendor === "nvidia" && parseInt(card.driver, 10) < MIN_NVIDIA_DRIVER) {
      reason = `The LLM image needs NVIDIA driver ${MIN_NVIDIA_DRIVER} or newer; this machine has ${card.driver}.`;
    }
    out[kind] = { ok: !reason, reason };
  }
  return out;
}

module.exports = { scan, capabilities, covers, gfxName, MIN_VRAM_MIB, LABELS };

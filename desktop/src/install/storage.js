"use strict";
// Read-only, normal-user capacity estimates. Existing bytes are already
// reflected in bavail: credit reuse against NEW requirements, never add it to
// free space. Coalesce disks by device, including symlinks and missing folders.
const fs = require("node:fs");
const path = require("node:path");
const engineCheck = require("./engine");
const deploy = require("./deploy");

const GB = 1e9;
const INSTALL_RESERVE = 256e6;
const PROJECT_RESERVE = 5 * GB;
const RUNTIME_RESERVE = GB;
const gb = n => `${(n / GB).toFixed(1)} GB`;

// What names the disk under `dir`. A device number does, except on btrfs: each
// subvolume has its own, so /home and /var/tmp of one Fedora disk were counted
// as two disks with the same free space each. There the mounted device does.
function diskOf(dir, dev, io) {
  let mounts;
  try { mounts = String(io.readFileSync("/proc/self/mountinfo", "utf8")); } catch { return String(dev); }
  const plain = s => s.replace(/\\([0-7]{3})/g, (_, o) => String.fromCharCode(parseInt(o, 8)));
  let best = null;
  for (const line of mounts.split("\n")) {
    const [left, right] = line.split(" - ");
    if (!right) continue;
    const at = plain(left.split(" ")[4] || "");
    if (dir !== at && !dir.startsWith(at === "/" ? "/" : `${at}/`)) continue;
    const [type, source] = right.split(" ");
    if (!best || at.length >= best.at.length) best = { at, type, source: plain(source || "") };   // a later mount covers an earlier one
  }
  return best && best.type === "btrfs" && best.source.startsWith("/") ? `btrfs:${best.source}` : String(dev);
}

function capacity(dir, io = fs, { mustExist = false } = {}) {
  if (!dir || !path.isAbsolute(dir)) return { path: dir || null, free: null, device: null, reason: "Storage location is unknown." };
  let current = path.resolve(dir);
  while (true) {
    try {
      const stat = io.statSync(current);
      const disk = io.statfsSync(current);
      const free = Number(disk.bavail) * Number(disk.bsize);
      if (!Number.isSafeInteger(free) || free < 0) throw new Error("Invalid free-space response.");
      const measuredPath = io.realpathSync(current);
      return { path: dir, measuredPath, device: diskOf(measuredPath, stat.dev, io), free, reason: null };
    } catch (e) {
      // Missing user folders will be created on their nearest existing parent.
      // Permission errors and unavailable engine mounts must stay unknown;
      // climbing to / can silently measure the wrong disk.
      if (e.code !== "ENOENT" || mustExist || current === path.dirname(current)) {
        return { path: dir, free: null, device: null, reason: `Cannot measure ${dir}${e.code ? ` (${e.code})` : ""}.` };
      }
      current = path.dirname(current);
    }
  }
}

// Size-matching installed models are reuse candidates, not integrity proof.
// Reserve a full largest-file replacement per model filesystem: downloads are
// serial and replace corrupt files atomically. No partial-download/layer credit
// (the server may refuse Range; shared image-layer accounting is unavailable).
function estimate({ installDir, booksDir, files, images, cached = [], locations, worker = false }, io = fs) {
  const lanes = [];
  const add = (label, dir, required, action, detail, mustExist = false) => {
    const disk = capacity(dir, io, { mustExist });
    const lane = { label, path: dir || null, required, action, detail, capacity: disk };
    lanes.push(lane);
    return lane;
  };
  add("Install settings and caches", installDir, INSTALL_RESERVE,
    "Choose another Install folder.", "256 MB starter reserve for settings and caches; future cache growth varies.");
  add(worker ? "Worker mirror and output" : "Projects and output", booksDir, PROJECT_RESERVE,
    worker ? "Choose another Install folder (the worker mirror lives there)." : "Choose another Books folder.",
    "5 GB starter reserve, not a prediction of book size. Long books, voices and multiple exports can need more.");

  const modelDisks = new Map();
  for (const f of new Map(files.map(f => [f.dest, f])).values()) {
    const disk = capacity(path.dirname(f.dest), io);
    const key = disk.device === null ? `unknown:${path.dirname(f.dest)}` : disk.device;
    let group = modelDisks.get(key);
    if (!group) {
      group = { path: path.dirname(f.dest), total: 0, reusable: 0, replacement: 0, disk };
      modelDisks.set(key, group);
    }
    if (disk.free !== null) group.disk.free = Math.min(group.disk.free, disk.free);
    if (!Number.isSafeInteger(f.size) || f.size < 0) { group.invalid = true; continue; }
    group.total += f.size;
    try {
      const stat = io.lstatSync(f.dest);
      if (stat.isFile() && stat.size === f.size) {
        group.reusable += f.size;
        group.replacement = Math.max(group.replacement, f.size);
      }
    } catch { /* Missing/unreadable files earn no reuse credit. */ }
  }
  for (const g of modelDisks.values()) {
    const additional = g.total - g.reusable;
    const headroom = Math.ceil(additional * 0.1) + g.replacement;
    const lane = add("Models", g.path, g.invalid ? null : additional + headroom,
      "Choose another Install folder (models live in its models subfolder).",
      `${gb(g.total)} selected, ${gb(g.reusable)} size-matching reuse candidates; ${gb(additional)} new downloads + ${gb(headroom)} headroom (10% of downloads and the largest possible serial repair). Installed bytes are verified before use; partial files receive no credit.`);
    lane.capacity = g.disk;
    Object.assign(lane, { total: g.total, reusable: g.reusable, additional, headroom });
  }

  const present = new Set(cached);
  const selected = [...new Map(images.map(i => [i.ref, i])).values()];
  const missing = selected.filter(i => !present.has(i.ref));
  const valid = i => Number.isSafeInteger(i.size) && i.size > 0;
  const additional = missing.every(valid) ? missing.reduce((n, i) => n + i.size, 0) : null;
  const scratch = additional === null ? null : Math.max(0, ...missing.map(i => i.size));
  const reusable = selected.filter(i => present.has(i.ref) && valid(i)).reduce((n, i) => n + i.size, 0);
  add("Engine images", locations.images, additional === null ? null : Math.ceil(additional * 1.1),
    "Changing the Install folder does not move engine images. Choose a different engine, or adjust its storage through its documented settings and check again.",
    `${gb(reusable)} of exact cached image digests reused; ${additional === null ? "download size unknown" : `${gb(additional)} estimated unpacked images + 10% margin`}. Old images remain on disk; no shared-layer credit. ${locations.reason || ""}`, true);
  add("Image download and extraction", locations.temporary, scratch,
    "Check the engine's download temporary-storage settings; the app does not move or clear them.",
    "Extra space equal to the largest missing image (unpacked estimate), for serial download/extraction or an update alongside existing images.", true);
  add("Engine runtime", locations.runtime, RUNTIME_RESERVE,
    "Check the engine's storage settings; the app does not relocate or prune engine data.",
    "1 GB starter reserve for container writable layers and runtime data; usage can grow.", true);

  const groups = new Map();
  const unknown = [];
  for (const lane of lanes) {
    if (lane.required === null || lane.capacity.free === null) { unknown.push(lane); continue; }
    const key = lane.capacity.device;
    let disk = groups.get(key);
    if (!disk) {
      disk = { device: key, measuredPath: lane.capacity.measuredPath, free: lane.capacity.free, required: 0, lanes: [] };
      groups.set(key, disk);
    }
    disk.free = Math.min(disk.free, lane.capacity.free);
    disk.required += lane.required;
    disk.lanes.push(lane);
  }
  const disks = [...groups.values()].map(d => ({ ...d, sufficient: d.free >= d.required }));
  const shortages = disks.filter(d => !d.sufficient);
  const status = shortages.length ? "insufficient" : unknown.length ? "unknown" : "sufficient";
  const messages = shortages.map(d => `${d.lanes.map(l => `${l.label} (${l.path})`).join(", ")} share a disk with ${gb(d.free)} free; estimated additional requirement is ${gb(d.required)}. ${[...new Set(d.lanes.map(l => l.action))].join(" ")}`);
  return { checkedAt: new Date().toISOString(), status, lanes, disks, unknown, messages,
    assumptions: "Estimates include starter reserves and headroom, not a capacity guarantee. Existing data are already reflected in free space. Requirements on the same filesystem are added once; cached models/images are credited once. No relocation, deletion or elevation is performed." };
}

async function preflight(options, { io = fs, engineStorage = engineCheck.storageLocations, imageCache = deploy.cachedImages } = {}) {
  const locations = await engineStorage(options.engine);
  const cached = await imageCache(options.engine, options.images.map(i => i.ref));
  return estimate({ ...options, locations, cached }, io);
}

module.exports = { capacity, estimate, preflight, INSTALL_RESERVE, PROJECT_RESERVE, RUNTIME_RESERVE };

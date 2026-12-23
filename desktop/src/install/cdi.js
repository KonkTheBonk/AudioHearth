"use strict";
// Containers reach an NVIDIA card through a CDI spec: a list of the driver's
// files, written by `nvidia-ctk cdi generate`. A system update that replaces one
// of those files leaves the list pointing at nothing, `nvidia-ctk cdi list`
// still names the card, and the container then fails to start ("crun: cannot
// stat ..."). Seen on the test laptop, 2026-12-23: an EGL package update, after
// setup had already replaced the working containers.
//
// No Electron import; `io` is injectable for the tests.
const fs = require("node:fs");
const path = require("node:path");

// Lowest priority first: a device in both is taken from the later folder, so
// regenerating /etc/cdi does not help while /var/run/cdi holds a stale copy.
const DIRS = ["/etc/cdi", "/var/run/cdi"];
const DEFAULT_FILE = "/etc/cdi/nvidia.yaml";
const NVIDIA = "nvidia.com/gpu";

const defaultIo = {
  readDir: dir => { try { return fs.readdirSync(dir); } catch { return []; } },
  readFile: file => { try { return fs.readFileSync(file, "utf8"); } catch { return null; } },
  // Only a definite "not there" counts; a folder this user cannot read does not.
  missing: file => { try { fs.statSync(file); return false; } catch (e) { return e.code === "ENOENT" || e.code === "ENOTDIR"; } },
};

// {kind, devices, files}: what a spec names and the host files it needs. Device
// nodes (/dev) are left out: they belong to one card, perhaps not a chosen one.
function parse(text, json) {
  const files = new Set(), devices = [];
  const add = file => { if (typeof file === "string" && file.startsWith("/") && !file.startsWith("/dev/")) files.add(file); };
  if (json) {
    let spec;
    try { spec = JSON.parse(text); } catch { return null; }
    const edits = e => { for (const x of [...((e || {}).mounts || []), ...((e || {}).hooks || [])]) add(x.hostPath || x.path); };
    edits(spec.containerEdits);
    for (const d of spec.devices || []) { devices.push(String(d.name)); edits(d.containerEdits); }
    return { kind: spec.kind, devices, files: [...files] };
  }
  // YAML as nvidia-ctk writes it: one key per line.
  let kind = null;
  for (const line of text.split("\n")) {
    const m = line.match(/^\s*(?:- )?(kind|name|hostPath|path):\s*(["']?)(.*?)\2\s*$/);
    if (!m) continue;
    if (m[1] === "kind") kind = m[3];
    else if (m[1] === "name") devices.push(m[3]);
    else add(m[3]);
  }
  return { kind, devices, files: [...files] };
}

// The NVIDIA specs, the ones that win last.
function specs(io = defaultIo) {
  const out = [];
  for (const dir of DIRS) {
    for (const name of [...io.readDir(dir)].sort()) {
      if (!/\.(ya?ml|json)$/.test(name)) continue;
      const file = path.join(dir, name);
      const text = io.readFile(file);
      const spec = text && parse(text, name.endsWith(".json"));
      if (spec && spec.kind === NVIDIA) out.push({ file, ...spec });
    }
  }
  return out;
}

// Where a regenerated spec takes effect, and the command that writes it.
function regenerate(file) {
  return `sudo nvidia-ctk cdi generate --output=${file && /^[\w./-]+$/.test(file) ? file : DEFAULT_FILE}`;
}
function command(io = defaultIo) {
  const last = specs(io).pop();
  return regenerate(last && last.file);
}

// The specs in use for `names` ("0", "all"; default: every device) that list
// files which are gone: [{file, missing: [...]}].
function stale(names = null, io = defaultIo) {
  const used = new Map();
  for (const spec of specs(io)) for (const d of spec.devices) used.set(d, spec);
  const inUse = new Set((names || [...used.keys()]).map(n => used.get(n)).filter(Boolean));
  return [...inUse].map(s => ({ file: s.file, missing: s.files.filter(io.missing) })).filter(s => s.missing.length);
}

const WHY = "Containers reach the NVIDIA card through a list of the driver's files. A system update replaced some of those files and the list was not made again, so the model servers cannot start.";

// The engine's own words, with what to do about it when the cause is a stale list.
function explain(output, io = defaultIo) {
  const said = String(output || "");
  const found = stale(null, io).filter(s => /\bCDI\b/i.test(said) || s.missing.some(f => said.includes(f)));
  if (!found.length) return said;
  return `${WHY}\n\nRun this in a terminal (it asks for your password), then try again:\n${found.map(s => regenerate(s.file)).join("\n")}\n\n${said}`;
}

module.exports = { parse, specs, stale, command, regenerate, explain, WHY };

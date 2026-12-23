"use strict";
// Entirely synthetic disks and engine metadata: no real engine CLI is run.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { capacity, estimate, preflight, INSTALL_RESERVE, PROJECT_RESERVE, RUNTIME_RESERVE } = require("../src/install/storage");
const { storageLocations } = require("../src/install/engine");
const { cachedImages } = require("../src/install/deploy");
const GB = 1e9;
const ref = n => `example.invalid/image@sha256:${String(n).repeat(64)}`;
const locations = { local: true, images: "/images", temporary: "/images", runtime: "/images" };
const files = [{ dest: "/install/models/model.bin", size: 4 * GB }];
const images = [{ ref: ref(1), size: 8 * GB }];
const options = extra => ({ installDir: "/install", booksDir: "/books", files, images, locations, ...extra });

function disks(entries, existing = {}) {
  const find = dir => Object.entries(entries).sort((a, b) => b[0].length - a[0].length)
    .find(([p]) => dir === p || dir.startsWith(`${p}/`))?.[1];
  const error = code => Object.assign(new Error(code), { code });
  return {
    statSync: dir => {
      const d = find(dir);
      if (!d) throw error("ENOENT");
      if (d.error) throw error(d.error);
      return { dev: d.device };
    },
    statfsSync: dir => { const d = find(dir); return { bavail: d.free, bsize: 1 }; },
    realpathSync: dir => dir,
    lstatSync: file => {
      if (!(file in existing)) throw error("ENOENT");
      return { isFile: () => true, size: existing[file] };
    },
  };
}

test("btrfs subvolumes of one disk are one disk; other filesystems go by device", () => {
  // The test laptop (Fedora): /home and / are subvolumes of one partition, with a device number each.
  const mounts = ["24 1 0:33 /root / rw shared:1 - btrfs /dev/nvme0n1p3 rw,subvol=/root",
    "31 24 0:41 /home /home rw shared:2 - btrfs /dev/nvme0n1p3 rw,subvol=/home",
    "32 24 259:4 / /my\\040disk rw - ext4 /dev/sdb1 rw"].join("\n");
  const io = { ...disks({ "/home": { device: 41, free: 30 * GB }, "/var/tmp": { device: 33, free: 30 * GB }, "/my disk": { device: 7, free: 50 * GB } }),
    readFileSync: () => mounts };
  assert.equal(capacity("/home/me", io).device, capacity("/var/tmp", io).device);
  assert.equal(capacity("/my disk/books", io).device, "7");
  const report = estimate(options({ installDir: "/home/me/install", booksDir: "/home/me/books", files: [{ dest: "/home/me/install/m.bin", size: 15 * GB }],
    locations: { local: true, images: "/home/me", temporary: "/var/tmp", runtime: "/home/me" } }), io);
  assert.equal(report.disks.length, 1);
  assert.equal(report.status, "insufficient", "8 GB of unpacking room on /var/tmp counts against the same free space");
});

test("spacious install disk and full image disk fail on the engine disk", () => {
  const report = estimate(options(), disks({ "/install": { device: 1, free: 100 * GB },
    "/books": { device: 1, free: 100 * GB }, "/images": { device: 2, free: 2 * GB } }));
  assert.equal(report.status, "insufficient");
  assert.equal(report.disks.find(d => !d.sufficient).device, "2");
  assert.match(report.messages.join(""), /Engine images \(\/images\)/);
  assert.match(report.messages.join(""), /Changing the Install folder does not move engine images/);
});

test("full model disk and spacious image disk fail on the model disk", () => {
  const report = estimate(options(), disks({ "/install": { device: 1, free: GB },
    "/books": { device: 3, free: 50 * GB }, "/images": { device: 2, free: 100 * GB } }));
  assert.equal(report.status, "insufficient");
  assert.equal(report.disks.find(d => !d.sufficient).device, "1");
  assert.match(report.messages.join(""), /Choose another Install folder/);
});

test("same filesystem adds all needs and counts free space once", () => {
  const io = disks({ "/": { device: 1, free: 22 * GB } });
  // Synthetic / root matcher explicitly covers these paths.
  io.statSync = () => ({ dev: 1 }); io.statfsSync = () => ({ bavail: 22 * GB, bsize: 1 });
  const report = estimate(options(), io);
  assert.equal(report.disks.length, 1);
  const expected = INSTALL_RESERVE + PROJECT_RESERVE + RUNTIME_RESERVE + 4.4 * GB + 8.8 * GB + 8 * GB;
  assert.equal(report.disks[0].required, expected);
  assert.equal(report.disks[0].free, 22 * GB);
  assert.equal(report.status, "insufficient", "separate comparisons would falsely pass");
});

test("cached digests and duplicate model/image entries receive only one reuse credit", () => {
  const io = disks({ "/install": { device: 1, free: 12 * GB }, "/books": { device: 1, free: 12 * GB },
    "/images": { device: 1, free: 12 * GB } }, { [files[0].dest]: files[0].size });
  const report = estimate(options({ files: [...files, ...files], images: [...images, ...images], cached: [ref(1)] }), io);
  const model = report.lanes.find(l => l.label === "Models");
  assert.equal(model.total, 4 * GB);
  assert.equal(model.reusable, 4 * GB);
  assert.equal(model.additional, 0);
  assert.equal(model.headroom, 4 * GB, "reserve atomic repair, not a claim of checksum verification");
  assert.equal(report.lanes.find(l => l.label === "Engine images").required, 0);
  assert.equal(report.lanes.find(l => l.label === "Image download and extraction").required, 0);
  assert.equal(report.status, "sufficient");
  assert.equal(report.disks[0].free, 12 * GB, "reuse is never added to free space");
});

test("model repair headroom is the largest candidate on each disk, not all installed bytes", () => {
  const more = [{ dest: "/install/models/a.bin", size: 3 * GB }, { dest: "/install/models/b.bin", size: 2 * GB },
    { dest: "/other/models/c.bin", size: 6 * GB }];
  const report = estimate(options({ files: more }), disks({ "/install": { device: 1, free: 30 * GB },
    "/other": { device: 3, free: 30 * GB }, "/books": { device: 1, free: 30 * GB }, "/images": { device: 2, free: 30 * GB } },
  Object.fromEntries(more.map(f => [f.dest, f.size]))));
  assert.deepEqual(report.lanes.filter(l => l.label === "Models").map(l => l.headroom), [3 * GB, 6 * GB]);
});

test("short model files and partial files do not earn optimistic reuse credit", () => {
  const report = estimate(options(), disks({ "/install": { device: 1, free: 30 * GB }, "/books": { device: 1, free: 30 * GB },
    "/images": { device: 2, free: 30 * GB } }, { [files[0].dest]: GB, [`${files[0].dest}.part`]: 3 * GB }));
  const model = report.lanes.find(l => l.label === "Models");
  assert.equal(model.reusable, 0);
  assert.equal(model.required, 4.4 * GB);
});

test("inaccessible engine metadata is unknown; no parent-disk substitution", () => {
  const io = disks({ "/install": { device: 1, free: 100 * GB }, "/books": { device: 1, free: 100 * GB },
    "/images": { error: "EACCES" }, "/": { device: 1, free: 100 * GB } });
  const report = estimate(options(), io);
  assert.equal(report.status, "unknown");
  assert.equal(report.unknown.length, 3);
  assert.equal(report.unknown[0].capacity.free, null);
  assert.match(report.unknown[0].capacity.reason, /EACCES/);
});

test("missing engine mount is unknown while a future user subfolder measures its parent", () => {
  const io = disks({ "/install": { device: 1, free: 10 * GB } });
  io.statSync = dir => {
    if (dir === "/install") return { dev: 1 };
    throw Object.assign(new Error("not found"), { code: "ENOENT" });
  };
  assert.equal(capacity("/install/new/models", io).free, 10 * GB);
  assert.equal(capacity("/install/new", io, { mustExist: true }).free, null);
});

test("symlink folder aliases coalesce using the actual filesystem", t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "h4-capacity-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  fs.mkdirSync(path.join(root, "actual"));
  fs.symlinkSync(path.join(root, "actual"), path.join(root, "alias"));
  const a = capacity(path.join(root, "actual"));
  const b = capacity(path.join(root, "alias"));
  assert.equal(a.device, b.device);
  assert.equal(a.measuredPath, b.measuredPath);
});

test("unknown manifest image sizes stay unknown rather than zero", () => {
  const report = estimate(options({ images: [{ ref: ref(1) }] }), disks({ "/install": { device: 1, free: 100 * GB },
    "/books": { device: 1, free: 100 * GB }, "/images": { device: 2, free: 100 * GB } }));
  assert.equal(report.status, "unknown");
  assert.equal(report.lanes.find(l => l.label === "Engine images").required, null);
});

function cli(answers) {
  const calls = [];
  return { calls, run: async (cmd, args) => {
    const key = [cmd, ...args].join(" "); calls.push(key);
    assert.ok(Object.hasOwn(answers, key), `unexpected engine call: ${key}`);
    const value = answers[key];
    return value === null ? { code: 1, stdout: "" } : { code: 0, stdout: JSON.stringify(value) };
  } };
}
const dockerContext = "docker context inspect --format {{json .Endpoints.docker.Host}}";
const dockerInfo = "docker info --format {{json .}}";

test("Docker rootless/local socket resolves legacy image storage", async () => {
  const fixture = cli({ [dockerContext]: "unix:///run/user/1000/docker.sock",
    [dockerInfo]: { Driver: "overlay2", DockerRootDir: "/home/tester/docker" } });
  const r = await storageLocations("docker", { run: fixture.run, env: {} });
  assert.equal(r.local, true);
  assert.equal(r.images, "/home/tester/docker");
  assert.equal(r.temporary, r.images);
});

test("Docker remote context and DOCKER_HOST never measure client-side lookalike paths", async () => {
  const fixture = cli({ [dockerContext]: "ssh://remote" });
  assert.equal((await storageLocations("docker", { run: fixture.run, env: {} })).images, null);
  assert.equal(fixture.calls.length, 1, "no info query needed for a known remote endpoint");
  const none = cli({});
  const r = await storageLocations("docker", { run: none.run, env: { DOCKER_HOST: "tcp://127.0.0.1:2375" } });
  assert.equal(r.local, false); assert.equal(none.calls.length, 0);
});

test("DOCKER_CONTEXT wins over DOCKER_HOST just as it does in the CLI", async () => {
  const fixture = cli({ "docker context inspect remote --format {{json .Endpoints.docker.Host}}": "ssh://remote" });
  const r = await storageLocations("docker", { run: fixture.run,
    env: { DOCKER_HOST: "unix:///var/run/docker.sock", DOCKER_CONTEXT: "remote" } });
  assert.equal(r.local, false);
});

test("Docker containerd store and Desktop VM report unknown image capacity", async () => {
  for (const info of [{ Driver: "overlayfs", DockerRootDir: "/var/lib/docker", DriverStatus: [["driver-type", "io.containerd.snapshotter.v1"]] },
    { Driver: "overlay2", DockerRootDir: "/var/lib/docker", OperatingSystem: "Docker Desktop" }]) {
    const fixture = cli({ [dockerContext]: "unix:///var/run/docker.sock", [dockerInfo]: info });
    const r = await storageLocations("docker", { run: fixture.run, env: {} });
    assert.equal(r.images, null); assert.ok(r.reason);
  }
});

test("Podman rootless metadata distinguishes graph root and download temp", async () => {
  const fixture = cli({ "podman info --format json": { host: { serviceIsRemote: false, security: { rootless: true } },
    store: { graphRoot: "/home/tester/.local/share/containers/storage", imageCopyTmpDir: "/var/tmp", imageStore: { number: 4 } } } });
  const r = await storageLocations("podman", { run: fixture.run, env: {} });
  assert.equal(r.images, "/home/tester/.local/share/containers/storage");
  assert.equal(r.temporary, "/var/tmp");
});

test("Podman custom imagestore is read without elevation; inaccessible configuration remains unknown", async () => {
  const fixture = cli({ "podman info --format json": { host: { serviceIsRemote: false },
    store: { graphRoot: "/graph", imageCopyTmpDir: "/var/tmp", imageStore: { number: 2 }, configFile: "/config/storage.conf" } } });
  const r = await storageLocations("podman", { run: fixture.run, env: {}, readFile: file => {
    assert.equal(file, "/config/storage.conf");
    return '[storage]\n  imagestore = "/image-disk" # user selected\n[storage.options]\nfoo="bar"\n';
  } });
  assert.equal(r.images, "/image-disk"); assert.equal(r.runtime, "/graph");
  const inaccessible = await storageLocations("podman", { run: fixture.run, env: {}, readFile: () => {
    throw Object.assign(new Error("permission denied"), { code: "EACCES" });
  } });
  assert.equal(inaccessible.images, null); assert.match(inaccessible.reason, /inaccessible/);
  assert.ok(fixture.calls.every(c => c === "podman info --format json"));
});

test("Podman remote, missing locality and failed metadata are honest unknowns", async () => {
  for (const value of [null, {}, { host: { serviceIsRemote: true }, store: { graphRoot: "/local-lookalike" } }]) {
    const fixture = cli({ "podman info --format json": value });
    const r = await storageLocations("podman", { run: fixture.run, env: {} });
    assert.equal(r.images, null); assert.equal(r.local, false);
  }
});

test("cache inspection is read-only, deduplicates digests and ignores tags/unavailable images", async () => {
  const calls = [];
  const found = await cachedImages("podman", [ref(1), ref(1), ref(2), "example.invalid/tag:latest"], async (cmd, args) => {
    calls.push([cmd, ...args]);
    assert.deepEqual(args.slice(0, 4), ["image", "inspect", "--format", "{{.Id}}"]);
    return { code: args[4] === ref(1) ? 0 : 1, stdout: args[4] === ref(1) ? "sha256:cached\n" : "" };
  });
  assert.deepEqual(found, [ref(1)]); assert.equal(calls.length, 2);
});

test("preflight combines injectable read-only metadata and cache queries", async () => {
  const r = await preflight({ ...options(), engine: "podman" }, {
    io: disks({ "/install": { device: 1, free: 100 * GB }, "/books": { device: 1, free: 100 * GB },
      "/images": { device: 2, free: 100 * GB } }),
    engineStorage: async engine => { assert.equal(engine, "podman"); return locations; },
    imageCache: async (engine, refs) => { assert.equal(engine, "podman"); assert.deepEqual(refs, [ref(1)]); return [ref(1)]; },
  });
  assert.equal(r.status, "sufficient");
  assert.equal(r.lanes.find(l => l.label === "Engine images").required, 0);
});

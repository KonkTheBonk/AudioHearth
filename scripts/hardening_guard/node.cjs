"use strict";
// Audited desktop fixtures use loopback HTTP servers and temporary Unix sockets.
// This guard is inherited by node --test and its fake-server children.
const fs = require("node:fs");
const net = require("node:net");
const path = require("node:path");
const cp = require("node:child_process");
function blocked(reason) {
  fs.appendFileSync(process.env.HARDENING_VIOLATIONS, `hardening isolation blocked ${reason}\n`);
  throw new Error(`hardening isolation blocked ${reason}`);
}
const connect = net.Socket.prototype.connect;
net.Socket.prototype.connect = function (...args) {
  // Node also calls connect with its internally normalized [options, callback].
  const first = Array.isArray(args[0]) ? args[0][0] : args[0];
  const options = typeof first === "object" ? first :
    typeof first === "string" && !/^\d+$/.test(first) ? { path: first } :
      { port: first, host: typeof args[1] === "string" ? args[1] : "localhost" };
  if (options.path) {
    const target = path.resolve(options.path);
    if (!target.startsWith(process.env.HARDENING_TEMP_ROOT + path.sep)) blocked("non-fixture Unix socket");
  } else if (!["localhost", "127.0.0.1", "::1"].includes(options.host || "localhost")) {
    blocked("non-loopback network");
  }
  return connect.apply(this, args);
};
// Basename calls are resolved through a PATH whose fallback engines fail closed.
// Permit the repository's fake engines, reject absolute real engine paths.
for (const method of ["spawn", "spawnSync", "execFile", "execFileSync"]) {
  const original = cp[method];
  cp[method] = function (file, ...args) {
    if (path.isAbsolute(file) && /^(docker|podman|docker-compose|podman-compose)$/.test(path.basename(file)) &&
        !file.startsWith(process.env.HARDENING_FAKE_ENGINES + path.sep)) blocked("absolute container engine");
    return original.call(this, file, ...args);
  };
}

"use strict";
// A launcher exits after its child binds an ephemeral port. The child ignores
// TERM so cleanup must escalate after the group leader has already gone.
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const [port, ready] = process.argv.slice(2);
if (process.argv[4] === "child") {
  process.on("SIGTERM", () => {});
  const server = require("node:http").createServer((req, res) => {
    res.end(JSON.stringify({ app: "audiobook-studio", pid: process.pid, instance: "orphan-fixture", jobs: [] }));
  });
  server.listen(Number(port), "127.0.0.1", () => fs.writeFileSync(ready, String(process.pid)));
} else {
  const child = spawn(process.execPath, [__filename, port, ready, "child"], { stdio: "ignore" });
  const timer = setInterval(() => {
    if (!fs.existsSync(ready)) return;
    clearInterval(timer);
    child.unref();
    process.exit(0);
  }, 10);
}

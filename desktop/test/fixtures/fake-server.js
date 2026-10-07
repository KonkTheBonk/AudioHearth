"use strict";
// Stands in for ./run.sh in the tests: answers /api/identity on the given
// port with its own pid, and starts a grandchild so a test can check that
// stopping reaches the whole process group.
//   node fake-server.js <port> [mode]
// mode "die": exit with an error before listening.
// mode "slow": wait 1.5 s before listening.
const http = require("node:http");
const { spawn } = require("node:child_process");
const fs = require("node:fs");

const [port, mode] = [Number(process.argv[2]), process.argv[3] || ""];
console.log(`fake server starting on ${port}`);
if (mode === "die") {
  console.error("Traceback: fake import error");
  process.exit(3);
}
const grandchild = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" });
if (process.env.FAKE_GRANDCHILD_PIDFILE) fs.writeFileSync(process.env.FAKE_GRANDCHILD_PIDFILE, String(grandchild.pid));
const listen = () => http.createServer((req, res) => {
  if (req.url === "/api/identity") {
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ app: "audiobook-studio", version: "test", pid: Number(process.env.FAKE_IDENTITY_PID) || process.pid,
      instance: process.env.FAKE_INSTANCE || `i${process.pid}`, container: process.env.FAKE_CONTAINER === "1", jobs: [], busy: null }));
  } else { res.statusCode = 404; res.end("{}"); }
}).listen(port, "127.0.0.1");
setTimeout(listen, mode === "slow" ? 1500 : 0);

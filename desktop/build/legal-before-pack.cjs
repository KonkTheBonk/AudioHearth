"use strict";
const path = require("node:path");
const { execFileSync } = require("node:child_process");
module.exports = async function () {
  execFileSync("python3", [path.resolve(__dirname, "../../servers/tools/legal.py"),
    "bundle", "--kind", "desktop", "--output", path.resolve(__dirname, "../legal-bundle")], { stdio: "inherit" });
};

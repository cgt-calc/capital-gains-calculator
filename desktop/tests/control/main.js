// The untouched app with planted faults: a stray file, and requests. The recorder has to catch them all.
const { spawnSync } = require("node:child_process");
const { lookup } = require("node:dns");
const { get } = require("node:http");

// A child process makes a file outside the app's folders and deletes it at once.
const child = "const fs = require('fs'); fs.writeFileSync(process.env.PLANTED_FILE, 'x'); fs.rmSync(process.env.PLANTED_FILE)";
spawnSync(process.execPath, ["-e", child], { env: { ...process.env, ELECTRON_RUN_AS_NODE: "1" } });

// Node sends requests, which Chromium's own network log would not show. One port answers and the
// other does not, as a system could record only the connections that came about.
for (const port of process.env.PLANTED_PORTS.split(",")) {
  get(`http://127.0.0.1:${port}/planted`, (reply) => reply.resume()).on("error", () => {});
}
// Windows records the names a program asks for apart from its connections. This one cannot exist.
if (process.platform === "win32") lookup("planted.invalid", () => {});

require("../original.asar/dist/shell/main.js");

#!/usr/bin/env node
/**
 * Thin launcher for the museai-acp native binary.
 *
 * Why a launcher instead of shipping the binary as `bin` directly: npm's `bin`
 * works cross-platform only for Javascript files. Pointing it at a .exe works on
 * Windows but not on POSIX, and vice versa, so a JS shim that spawns the right
 * binary is the portable answer.
 *
 * The shim is deliberately dumb: spawn, forward stdio, forward the exit code.
 * ACP is a stdio protocol, so anything that buffers or rewrites here would corrupt
 * the JSON-RPC stream.
 */

"use strict";

const { spawn } = require("node:child_process");
const path = require("node:path");
const fs = require("node:fs");

const pkgRoot = path.join(__dirname, "..");

function binaryPath() {
  const exe = process.platform === "win32" ? "museai-acp.exe" : "museai-acp";
  return path.join(pkgRoot, "lib", "bin", exe);
}

function fail(message) {
  process.stderr.write(`museai-acp: ${message}\n`);
  process.exit(1);
}

const bin = binaryPath();

if (!fs.existsSync(bin)) {
  fail(
    `native binary is missing at ${bin}\n` +
      `The postinstall step did not complete. Try:\n` +
      `  npm rebuild museai-acp\n` +
      `or install without scripts disabled, or download the binary manually from\n` +
      `  https://github.com/ana52070/museai-acp/releases`
  );
}

try {
  fs.accessSync(bin, fs.constants.X_OK);
} catch {
  // npm strips the executable bit more often than you would hope.
  try {
    fs.chmodSync(bin, 0o755);
  } catch (err) {
    fail(`cannot make ${bin} executable: ${err.message}`);
  }
}

const child = spawn(bin, process.argv.slice(2), {
  stdio: "inherit",
  // Windows needs this to avoid flashing a console window when spawned by a GUI
  // client; POSIX ignores it.
  windowsHide: true,
});

child.on("error", (err) => fail(`failed to start ${bin}: ${err.message}`));

child.on("exit", (code, signal) => {
  if (signal) {
    // Mirror the signal convention so a client that kills us sees the same thing.
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code === null ? 1 : code);
});

// Pass termination through, so a client closing the session stops the agent.
for (const sig of ["SIGINT", "SIGTERM", "SIGHUP"]) {
  process.on(sig, () => {
    if (!child.killed) child.kill(sig);
  });
}

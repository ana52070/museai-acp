#!/usr/bin/env node
/**
 * Thin launcher for the museai-acp native binary.
 *
 * Why a launcher instead of shipping the binary as `bin` directly: npm's `bin`
 * works cross-platform only for Javascript files. Pointing it at a .exe works on
 * Windows but not on POSIX, and vice versa, so a JS shim that spawns the right
 * binary is the portable answer.
 *
 * The spawn path is deliberately dumb: spawn, forward stdio, forward the exit
 * code. ACP is a stdio protocol, so anything that buffers or rewrites here would
 * corrupt the JSON-RPC stream.
 *
 * The one non-dumb thing is the missing-binary recovery. npm's postinstall is not
 * a reliable delivery mechanism any more: `strict-allow-scripts` aborts the
 * install with ESTRICTALLOWSCRIPTS, and npm's own docs say "a future release will
 * block unreviewed install scripts". `npx museai-acp` never runs postinstall at
 * all, and neither does `npm install --ignore-scripts`. So when the binary is
 * absent we fetch it here, through the exact same resumable downloader the
 * postinstall uses, and only then give up with instructions.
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

async function resolveBinary() {
  const bin = binaryPath();
  if (fs.existsSync(bin)) return bin;

  // Nothing on disk: this is the npx / --ignore-scripts / blocked-postinstall case.
  // Download it now rather than dying, because dying here is precisely the
  // failure a future npm would otherwise impose on every user.
  process.stderr.write(
    "museai-acp: native binary not present yet, downloading it now " +
      "(one time)...\n"
  );
  const { ensureBinary, reportFailure } = require("../lib/install.js");
  try {
    return await ensureBinary({ quiet: true });
  } catch (err) {
    reportFailure(err);
    fail(
      "cannot start without the native binary. If you set MUSEAI_ACP_SKIP_DOWNLOAD, " +
        "unset it; otherwise download it from the URL above and re-run."
    );
  }
}

function spawnBinary(bin) {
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

  let terminationRequested = false;
  let terminationTimer;
  child.on("exit", (code, signal) => {
    clearTimeout(terminationTimer);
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
      if (terminationRequested || child.exitCode !== null || child.signalCode !== null) return;
      terminationRequested = true;
      if (process.platform === "win32") {
        // Windows 的 kill 是硬终止；先让 stdin EOF 驱动 Python 完成 aclose。
        terminationTimer = setTimeout(() => {
          if (child.exitCode === null && child.signalCode === null) child.kill();
        }, 1500);
      } else if (!child.killed) {
        child.kill(sig);
      }
    });
  }
}

resolveBinary().then(spawnBinary);

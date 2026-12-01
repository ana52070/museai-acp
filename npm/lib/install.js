#!/usr/bin/env node
/**
 * Download the native binary for this platform from GitHub Releases.
 *
 * Design constraints, each from a real failure mode:
 *
 * 1. **Never fail the install.** A network hiccup or a corporate proxy that blocks
 *    GitHub must not break `npm install` for someone who only wanted to read the
 *    package. On failure we print clear instructions and exit 0; the launcher then
 *    reports the missing binary with the same instructions when actually run.
 *
 * 2. **Honour proxies.** npm reads proxy config but `https.get` does not. We reuse
 *    npm's own settings so an install behind a proxy works.
 *
 * 3. **Verify, do not trust.** A truncated download is indistinguishable from a
 *    working one until the client fails to spawn it. We check the byte count against
 *    Content-Length before unpacking.
 *
 * 4. **No postinstall for source installs.** If the binary is already present (a
 *    local build, or a repeated install) we do nothing.
 */

"use strict";

const { createWriteStream } = require("node:fs");
const fs = require("node:fs");
const fsp = require("node:fs/promises");
const path = require("node:path");
const { pipeline } = require("node:stream/promises");

const pkgRoot = path.join(__dirname, "..");
const pkg = require(path.join(pkgRoot, "package.json"));
const VERSION = pkg.version;

const REPO = "ana52070/museai-acp";
const BIN_DIR = path.join(pkgRoot, "lib", "bin");
const EXE = process.platform === "win32" ? "museai-acp.exe" : "museai-acp";

/** The release asset name for this platform, matching the CI build. */
function assetName() {
  const arch = process.arch;
  const map = {
    "win32-x64": "windows-x86_64",
    "win32-arm64": "windows-aarch64",
    "darwin-x64": "darwin-x86_64",
    "darwin-arm64": "darwin-aarch64",
    "linux-x64": "linux-x86_64",
    "linux-arm64": "linux-aarch64",
  };
  const key = `${process.platform}-${arch}`;
  const platform = map[key];
  if (!platform) return null;
  return `museai-acp-${VERSION}-${platform}.tar.gz`;
}

function downloadUrl(asset) {
  // MUSEAI_ACP_RELEASE_BASE lets a mirror, an air-gapped host, or the test harness
  // point at somewhere other than GitHub. It is the difference between "works on my
  // machine" and "works where GitHub is blocked".
  const base =
    process.env.MUSEAI_ACP_RELEASE_BASE ||
    `https://github.com/${REPO}/releases/download/v${VERSION}`;
  return `${base.replace(/\/$/, "")}/${asset}`;
}

/** npm's proxy configuration, so an install behind a proxy still works. */
function proxyAgent() {
  const proxy =
    process.env.npm_config_https_proxy ||
    process.env.npm_config_proxy ||
    process.env.HTTPS_PROXY ||
    process.env.https_proxy ||
    process.env.HTTP_PROXY ||
    process.env.http_proxy;
  if (!proxy) return null;
  try {
    // Optional dependency: only needed when a proxy is configured.
    const { HttpsProxyAgent } = require("https-proxy-agent");
    return new HttpsProxyAgent(proxy);
  } catch {
    return null;
  }
}

function httpsGet(url, agent, redirects = 0) {
  // Both protocols: GitHub is https, but an internal mirror or a proxy endpoint may
  // be plain http, and refusing those made the base-override useless.
  const client = url.startsWith("http:") ? require("node:http") : require("node:https");
  return new Promise((resolve, reject) => {
    if (redirects > 5) {
      reject(new Error("too many redirects"));
      return;
    }
    const req = client.get(
      url,
      {
        agent: agent || undefined,
        headers: { "user-agent": `museai-acp-npm/${VERSION}` },
        timeout: 60000,
      },
      (res) => {
        if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
          res.resume();
          resolve(httpsGet(res.headers.location, agent, redirects + 1));
          return;
        }
        if (res.statusCode !== 200) {
          res.resume();
          reject(new Error(`HTTP ${res.statusCode} for ${url}`));
          return;
        }
        resolve(res);
      }
    );
    req.on("timeout", () => req.destroy(new Error("timed out")));
    req.on("error", reject);
  });
}

async function extract(tarball, dest) {
  await fsp.mkdir(dest, { recursive: true });
  // The archive holds the executable at its root (see scripts/package_binary.py),
  // so nothing is stripped. Stripping one level here silently produced an empty
  // directory and the install then reported a missing binary.
  let tar;
  try {
    tar = require("tar");
  } catch {
    // tar is an optionalDependency: if it did not install, use the platform tar
    // (present on every OS we support) rather than failing.
    const { execFile } = require("node:child_process");
    const { promisify } = require("node:util");
    await promisify(execFile)("tar", ["-xzf", tarball, "-C", dest]);
    return;
  }
  await tar.x({ file: tarball, cwd: dest });
}

async function main() {
  if (process.env.MUSEAI_ACP_SKIP_DOWNLOAD) {
    console.log("museai-acp: skipping binary download (MUSEAI_ACP_SKIP_DOWNLOAD)");
    return;
  }

  const existing = path.join(BIN_DIR, EXE);
  if (fs.existsSync(existing)) {
    console.log(`museai-acp: binary already present at ${existing}`);
    return;
  }

  const asset = assetName();
  if (!asset) {
    console.log(
      `museai-acp: no prebuilt binary for ${process.platform}/${process.arch}.`
    );
    console.log("  Build one with:  python scripts/build_binary.py --onedir");
    return;
  }

  const url = downloadUrl(asset);
  const tmp = path.join(pkgRoot, ".download.tar.gz");
  console.log(`museai-acp: downloading ${asset}`);

  try {
    const res = await httpsGet(url, proxyAgent());
    const expected = Number(res.headers["content-length"] || 0);

    await pipeline(res, createWriteStream(tmp));

    const actual = (await fsp.stat(tmp)).size;
    if (expected && actual !== expected) {
      throw new Error(`truncated download: got ${actual} of ${expected} bytes`);
    }

    await extract(tmp, BIN_DIR);
    await fsp.rm(tmp, { force: true });

    const bin = path.join(BIN_DIR, EXE);
    if (!fs.existsSync(bin)) {
      throw new Error("archive did not contain the expected executable");
    }
    if (process.platform !== "win32") {
      await fsp.chmod(bin, 0o755);
    }
    console.log(`museai-acp: installed ${bin}`);
  } catch (err) {
    // Deliberately not fatal: see constraint 1 in the header.
    await fsp.rm(tmp, { force: true }).catch(() => {});
    console.log("");
    console.log(`museai-acp: could not download the binary automatically.`);
    console.log(`  reason: ${err.message}`);
    if (process.env.MUSEAI_ACP_DEBUG) {
      console.log(`  url   : ${url}`);
      console.log(`  stack : ${(err.stack || "").split("\n").slice(0, 4).join("\n          ")}`);
    }
    console.log("");
    console.log(`  Download it manually and place it at:`);
    console.log(`    ${path.join(BIN_DIR, EXE)}`);
    console.log(`  From: ${url}`);
    console.log("");
    console.log(`  Or build from source:`);
    console.log(`    python scripts/build_binary.py --onedir`);
    console.log("");
  }
}

main().catch((err) => {
  console.log(`museai-acp: postinstall skipped (${err.message})`);
});

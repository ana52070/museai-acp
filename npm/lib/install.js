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
 *
 * 5. **Resume, do not restart.** The payload is ~40 MB and the connection is not
 *    always reliable: on the network this was developed on, a plain
 *    `https.get` + `pipeline` died with `read ECONNRESET` mid-transfer and the
 *    whole install degraded to "download it manually". Retries alone would still
 *    throw away 30 MB of progress each time, so a dropped transfer resumes with a
 *    `Range` request from the byte we already have.
 *
 * 6. **The launcher must be able to do this too.** This file is required by
 *    `bin/museai-acp.js` as well as run as the postinstall, because npm is moving
 *    to block unreviewed install scripts (`strict-allow-scripts` already aborts
 *    the install outright). If the only route to the binary were the postinstall,
 *    the package would stop installing the day that becomes the default.
 */

"use strict";

const { createWriteStream } = require("node:fs");
const fs = require("node:fs");
const fsp = require("node:fs/promises");
const path = require("node:path");
const crypto = require("node:crypto");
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

function httpsGet(url, agent, redirects = 0, extraHeaders = {}, statuses = [200, 206]) {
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
        headers: { "user-agent": `museai-acp-npm/${VERSION}`, ...extraHeaders },
        timeout: 60000,
      },
      (res) => {
        if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
          res.resume();
          // A cross-host redirect (GitHub -> S3) must not carry the Range header
          // blindly; harmless in practice, but re-send it so a resumed transfer
          // stays resumed across the hop.
          resolve(httpsGet(
            new URL(res.headers.location, url).href, agent, redirects + 1,
            extraHeaders, statuses
          ));
          return;
        }
        // 206 is a partial response, which is exactly what a resume asks for.
        if (!statuses.includes(res.statusCode)) {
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

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/**
 * Download `url` to `dest`, resuming across dropped connections.
 *
 * A single attempt is not enough: a 40 MB body over a flaky link routinely loses
 * the socket partway through, and the old code then threw the whole download away.
 * Here each retry asks for the remaining bytes with `Range` and appends, so progress
 * survives. If the host answers a ranged request with 200 (no range support), the
 * file is truncated and the transfer restarts cleanly rather than corrupting.
 */
async function download(url, dest, agent) {
  const attempts = 5;
  let lastError = null;

  for (let attempt = 1; attempt <= attempts; attempt++) {
    let have = 0;
    try {
      have = (await fsp.stat(dest)).size;
    } catch {
      have = 0;
    }

    try {
      if (have > 0) {
        console.log(`museai-acp: resuming at ${have} bytes (attempt ${attempt}/${attempts})`);
      }
      const res = await httpsGet(url, agent, 0, have > 0 ? { range: `bytes=${have}-` } : {});

      const append = have > 0 && res.statusCode === 206;
      if (have > 0 && !append) {
        // Server ignored the range; start over rather than produce a corrupt file.
        console.log("museai-acp: server does not support resuming, restarting the download");
        await fsp.rm(dest, { force: true });
        have = 0;
      }

      const totalHeader = Number(res.headers["content-length"] || 0);
      const total = append ? have + totalHeader : totalHeader;

      await pipeline(res, createWriteStream(dest, { flags: append ? "a" : "w" }));

      const actual = (await fsp.stat(dest)).size;
      // Content-Length is the authority when present. When the host uses chunked
      // encoding there is no length to compare against, so we can only accept it.
      if (total && actual !== total) {
        throw new Error(`truncated download: got ${actual} of ${total} bytes`);
      }
      return;
    } catch (err) {
      lastError = err;
      if (attempt === attempts) break;
      const wait = Math.min(1000 * 2 ** (attempt - 1), 8000);
      console.log(`museai-acp: ${err.message} - retrying in ${wait} ms`);
      await sleep(wait);
    }
  }

  throw lastError || new Error("download failed");
}

async function verifyChecksum(url, tarball, agent) {
  const res = await httpsGet(`${url}.sha256`, agent, 0, {}, [200, 404]);
  if (res.statusCode === 404) {
    res.resume();
    if (process.env.MUSEAI_ACP_REQUIRE_SHA256 === "1") {
      throw new Error(`checksum required but sidecar is missing: ${url}.sha256`);
    }
    if (process.env.MUSEAI_ACP_DEBUG) {
      console.error("museai-acp: checksum sidecar missing (HTTP 404), continuing");
    }
    return;
  }
  let text = "";
  res.setEncoding("utf8");
  for await (const chunk of res) {
    text += chunk;
    if (text.length > 65536) throw new Error("checksum sidecar is too large");
  }
  const match = /^([0-9a-f]{64})(?:\s|$)/i.exec(text.split(/\r?\n/, 1)[0]);
  if (!match) throw new Error("invalid checksum sidecar format");
  const hash = crypto.createHash("sha256");
  for await (const chunk of fs.createReadStream(tarball)) hash.update(chunk);
  const actual = hash.digest("hex");
  if (actual !== match[1].toLowerCase()) {
    await fsp.rm(tarball, { force: true });
    throw new Error(`checksum mismatch: expected ${match[1]}, got ${actual}`);
  }
}

async function acquireInstallLock() {
  const lockPath = path.join(pkgRoot, ".install.lock");
  const deadline = Date.now() + 120000;
  const owner = JSON.stringify({ pid: process.pid, ts: Date.now() });
  while (true) {
    let handle;
    try {
      handle = await fsp.open(lockPath, "wx");
    } catch (err) {
      if (err.code !== "EEXIST") throw err;
      try {
        // 用独立的排他锁串行回收；拿到回收锁后重新读取当前安装锁。
        // 多个启动器不能根据旧 stat 结果删除另一个启动器刚取得的新锁。
        const reclaimPath = `${lockPath}.reclaim`;
        let reclaim;
        try {
          reclaim = await fsp.open(reclaimPath, "wx");
        } catch (reclaimError) {
          if (reclaimError.code !== "EEXIST") throw reclaimError;
        }
        if (reclaim) {
          try {
            const stat = await fsp.stat(lockPath);
            let ts = stat.mtimeMs;
            let ownerAlive = false;
            try {
              const metadata = JSON.parse(await fsp.readFile(lockPath, "utf8"));
              if (Number.isFinite(metadata.ts)) ts = Math.max(ts, metadata.ts);
              if (Number.isInteger(metadata.pid) && metadata.pid > 0) {
                try {
                  process.kill(metadata.pid, 0);
                  ownerAlive = true;
                } catch (pidError) {
                  if (pidError.code !== "ESRCH") ownerAlive = true;
                }
              }
            } catch (readError) {
              if (readError.code === "ENOENT") continue;
              if (!(readError instanceof SyntaxError)) throw readError;
            }
            if (!ownerAlive && Date.now() - ts > 300000) {
              await fsp.rm(lockPath, { force: true });
              continue;
            }
          } finally {
            await reclaim.close();
            await fsp.rm(reclaimPath, { force: true });
          }
        }
      } catch (statError) {
        if (statError.code !== "ENOENT") throw statError;
      }
      if (Date.now() >= deadline) throw new Error("timed out waiting for install lock");
      await sleep(200);
      continue;
    }
    try {
      await handle.writeFile(owner);
    } catch (err) {
      await fsp.rm(lockPath, { force: true }).catch(() => {});
      throw err;
    } finally {
      await handle.close();
    }
    return async () => {
      // 只释放自己持有的锁，避免误删陈旧锁回收后其他进程的新锁。
      try {
        if (await fsp.readFile(lockPath, "utf8") === owner) {
          await fsp.rm(lockPath, { force: true });
        }
      } catch (err) {
        if (err.code !== "ENOENT") throw err;
      }
    };
  }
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

async function ensureBinary({ quiet = false } = {}) {
  // Shared by the postinstall (a convenience: fetch it early) and by the launcher
  // (the load-bearing path). npm is moving towards blocking unreviewed install
  // scripts -- `strict-allow-scripts` already aborts the whole install with
  // ESTRICTALLOWSCRIPTS -- so a package whose binary can *only* arrive via
  // postinstall is one npm update away from being uninstallable. Running the same
  // fetch from the launcher makes the postinstall an optimisation rather than a
  // requirement.
  const log = quiet ? () => {} : (msg) => console.log(msg);

  const existing = path.join(BIN_DIR, EXE);
  if (fs.existsSync(existing)) {
    log(`museai-acp: binary already present at ${existing}`);
    return existing;
  }

  const asset = assetName();
  if (!asset) {
    throw new Error(
      `no prebuilt binary for ${process.platform}/${process.arch}; ` +
        "build one with: python scripts/build_binary.py --onedir"
    );
  }

  const url = downloadUrl(asset);
  // Keyed by asset name: a partial file left over from a failed run of the *same*
  // asset is resumable, but resuming one from a different version would splice two
  // archives together. A fresh version therefore starts from zero.
  const tmp = path.join(pkgRoot, `.download-${asset}`);
  const releaseLock = await acquireInstallLock();
  let stagingDir;

  try {
    if (fs.existsSync(existing)) return existing;
    log(`museai-acp: downloading ${asset}`);
    const agent = proxyAgent();
    await download(url, tmp, agent);
    await verifyChecksum(url, tmp, agent);
    stagingDir = await fsp.mkdtemp(path.join(pkgRoot, "lib", `.bin-staging-${process.pid}-`));
    await extract(tmp, stagingDir);

    const stagedBin = path.join(stagingDir, EXE);
    if (!fs.existsSync(stagedBin)) {
      throw new Error("archive did not contain the expected executable");
    }
    if (process.platform !== "win32") {
      await fsp.chmod(stagedBin, 0o755);
    }
    // 完整验证后才替换目录；Windows 不能直接覆盖已存在的目录。
    await fsp.rm(BIN_DIR, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 });
    await fsp.rename(stagingDir, BIN_DIR);
    log(`museai-acp: installed ${existing}`);
    return existing;
  } catch (err) {
    err.url = url;
    throw err;
  } finally {
    try {
      await fsp.rm(tmp, { force: true });
    } finally {
      try {
        if (stagingDir) await fsp.rm(stagingDir, { recursive: true, force: true });
      } finally {
        await releaseLock();
      }
    }
  }
}

function reportFailure(err, { verbose = true } = {}) {
  const url = err.url || "(unknown)";
  if (verbose) {
    console.error("");
    console.error("museai-acp: could not download the binary automatically.");
    console.error(`  reason: ${err.message}`);
  }
  if (process.env.MUSEAI_ACP_DEBUG) {
    console.error(`  url   : ${url}`);
    console.error(
      `  stack : ${(err.stack || "").split("\n").slice(0, 4).join("\n          ")}`
    );
  }
  console.error("");
  console.error("  Download it manually and place it at:");
  console.error(`    ${path.join(BIN_DIR, EXE)}`);
  console.error(`  From: ${url}`);
  console.error("");
  console.error("  Behind a proxy, set HTTPS_PROXY or npm_config_https_proxy.");
  console.error("  Or build from source:");
  console.error("    python scripts/build_binary.py --onedir");
  console.error("");
}

async function main() {
  if (process.env.MUSEAI_ACP_SKIP_DOWNLOAD) {
    console.log("museai-acp: skipping binary download (MUSEAI_ACP_SKIP_DOWNLOAD)");
    return;
  }

  try {
    await ensureBinary();
  } catch (err) {
    // Deliberately not fatal: a blocked GitHub or an offline install must not
    // break `npm install` for someone who only wanted the package. The launcher
    // retries the same download on first run, and explains itself if it fails.
    reportFailure(err);
  }
}

module.exports = { ensureBinary, reportFailure, assetName, downloadUrl };

if (require.main === module) {
  main().catch((err) => {
    console.log(`museai-acp: postinstall skipped (${err.message})`);
  });
}

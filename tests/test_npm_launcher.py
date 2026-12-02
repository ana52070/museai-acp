"""The npm install must survive postinstall never running.

npm is moving to block unreviewed install scripts: `strict-allow-scripts` already
aborts the install with ESTRICTALLOWSCRIPTS, and npm's docs say "a future release
will block unreviewed install scripts". `npx museai-acp` never runs postinstall at
all, and neither does `npm install --ignore-scripts`.

So the launcher has to be able to fetch the binary itself. This drives the real
bin/museai-acp.js under node in exactly that state -- package installed, binary
absent, postinstall skipped -- against a local server, and asserts it downloads
and then runs the binary.
"""

from __future__ import annotations

import io
import json
import os
import random
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

NPM_DIR = Path(__file__).resolve().parents[1] / "npm"
LAUNCHER = NPM_DIR / "bin" / "museai-acp.js"
INSTALLER = NPM_DIR / "lib" / "install.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None or not LAUNCHER.exists() or not INSTALLER.exists(),
    reason="needs node and the npm package sources",
)

PAYLOAD = random.Random(20241202).randbytes(4096)


def _make_tarball(exe_name: str) -> bytes:
    """A real tar.gz whose 'executable' is a shell/batch script printing a marker.

    Using a genuine script rather than the real binary keeps this test fast and
    platform-neutral while still proving the launcher actually spawned something.
    """
    # On Windows the launcher only needs to be able to chmod and spawn *something*,
    # so a non-PE stub is enough; on POSIX it is a real script that prints a marker.
    script = b"not-a-real-exe" if exe_name.endswith(".exe") else b"#!/bin/sh\necho LAUNCHER_RAN\n"

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(exe_name)
        info.size = len(script)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(script))
        # 将填充放在归档内，保持 Content-Length 可测且 gzip 数据合法。
        padding = tarfile.TarInfo("padding.bin")
        padding.size = len(PAYLOAD)
        tar.addfile(padding, io.BytesIO(PAYLOAD))
    return buf.getvalue()


def _prepare_pkg(tmp_path: Path) -> Path:
    """A package tree with NO binary, mimicking a skipped postinstall."""
    pkg = tmp_path / "museai-acp"
    (pkg / "lib" / "bin").mkdir(parents=True)
    (pkg / "bin").mkdir(parents=True)
    shutil.copy(INSTALLER, pkg / "lib" / "install.js")
    shutil.copy(LAUNCHER, pkg / "bin" / "museai-acp.js")
    (pkg / "package.json").write_text(
        json.dumps({"name": "museai-acp", "version": "0.0.0-test"}), encoding="utf-8"
    )
    return pkg


def test_launcher_downloads_the_binary_when_postinstall_never_ran(tmp_path: Path) -> None:
    exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
    body = _make_tarball(exe_name)
    state = {"requests": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.endswith(".sha256"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            state["requests"] += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    pkg = _prepare_pkg(tmp_path)
    env = dict(os.environ)
    env["MUSEAI_ACP_RELEASE_BASE"] = f"http://127.0.0.1:{port}"
    env["MUSEAI_ACP_DEBUG"] = "1"
    env.pop("MUSEAI_ACP_SKIP_DOWNLOAD", None)

    try:
        proc = subprocess.run(
            [NODE, str(pkg / "bin" / "museai-acp.js"), "--version"],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    output = proc.stdout + proc.stderr
    installed = pkg / "lib" / "bin" / exe_name

    # The whole point: a download happened despite postinstall never running.
    assert state["requests"] >= 1, f"launcher never tried to download:\n{output}"
    assert installed.exists(), f"binary was not installed:\n{output}"
    assert installed.stat().st_size > 0, output
    assert "downloading it now" in output, (
        f"the launcher did not announce the recovery download:\n{output}"
    )


def test_launcher_does_not_download_when_the_binary_is_present(tmp_path: Path) -> None:
    """The normal path must stay free of surprise network access."""
    exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
    state = {"requests": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            state["requests"] += 1
            self.send_response(500)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    pkg = _prepare_pkg(tmp_path)
    (pkg / "lib" / "bin" / exe_name).write_bytes(b"placeholder")

    env = dict(os.environ)
    env["MUSEAI_ACP_RELEASE_BASE"] = f"http://127.0.0.1:{port}"
    env.pop("MUSEAI_ACP_SKIP_DOWNLOAD", None)

    try:
        proc = subprocess.run(
            [NODE, str(pkg / "bin" / "museai-acp.js")],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert state["requests"] == 0, (
        "the launcher hit the network even though the binary was present"
    )
    assert "downloading it now" not in (proc.stdout + proc.stderr)


@pytest.mark.parametrize("scenario", ["graceful", "timeout", "posix"])
def test_launcher_signal_cleanup_window(scenario: str) -> None:
    """受控时钟验证宽限期、只终止一次和退出时取消定时器。"""
    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');
const scenario = process.argv[2];
const child = new EventEmitter();
Object.assign(child, { exitCode: null, signalCode: null, killed: false });
const kills = [];
child.kill = (sig) => { kills.push(sig); child.killed = true; };
const fakeProcess = new EventEmitter();
Object.assign(fakeProcess, {
  platform: scenario === 'posix' ? 'linux' : 'win32',
  argv: ['node', 'launcher'], stderr: { write() {} },
  exit() {}, kill() {}, pid: 123,
});
let timer, cleared = false;
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
  __dirname: require('node:path').dirname(process.argv[1]),
  process: fakeProcess,
  require(name) {
    if (name === 'node:child_process') return { spawn: () => child };
    if (name === 'node:fs') return {
      existsSync: () => true, accessSync() {}, constants: { X_OK: 1 },
    };
    return require(name);
  },
  setTimeout(callback, ms) {
    assert.equal(ms, 1500);
    assert.equal(timer, undefined);
    timer = callback;
    return 1;
  },
  clearTimeout() { cleared = true; },
});
setImmediate(() => {
  fakeProcess.emit('SIGTERM');
  fakeProcess.emit('SIGINT');
  if (scenario === 'posix') {
    assert.deepEqual(kills, ['SIGTERM']);
    return;
  }
  assert.deepEqual(kills, []);
  assert.equal(typeof timer, 'function');
  if (scenario === 'graceful') {
    child.exitCode = 0;
    child.emit('exit', 0, null);
    assert.equal(cleared, true);
    timer();
    assert.deepEqual(kills, []);
  } else {
    timer();
    assert.deepEqual(kills, [undefined]);
    child.exitCode = 1;
    child.emit('exit', 1, null);
    assert.equal(cleared, true);
  }
});
"""
    proc = subprocess.run(
        [NODE, "-e", harness, str(LAUNCHER), scenario],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize("stale_lock", [False, True])
def test_concurrent_launchers_download_only_once(tmp_path: Path, stale_lock: bool) -> None:
    """两个真实冷启进程共享安装结果，压缩包只请求一次。"""
    exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
    script = (
        (Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe").read_bytes()
        if sys.platform == "win32"
        else b"#!/bin/sh\necho LAUNCHER_RAN\n"
    )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(exe_name)
        info.size = len(script)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(script))
    body = buf.getvalue()
    state = {"tarball_gets": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.endswith(".sha256"):
                self.send_response(404)
                self.end_headers()
                return
            state["tarball_gets"] += 1
            time.sleep(0.3)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    pkg = _prepare_pkg(tmp_path)
    if stale_lock:
        lock = pkg / ".install.lock"
        expired = time.time() - 360
        lock.write_text(json.dumps({"pid": 99999999, "ts": int(expired * 1000)}))
        os.utime(lock, (expired, expired))
    env = dict(os.environ)
    env["MUSEAI_ACP_RELEASE_BASE"] = f"http://127.0.0.1:{server.server_address[1]}"
    env["MUSEAI_ACP_REQUIRE_SHA256"] = "0"
    env.pop("MUSEAI_ACP_SKIP_DOWNLOAD", None)
    args = ["/d", "/c", "echo LAUNCHER_RAN"] if sys.platform == "win32" else []
    processes = []
    try:
        for _ in range(2):
            processes.append(subprocess.Popen(
                [NODE, str(pkg / "bin" / "museai-acp.js"), *args],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env=env,
            ))
        for proc in processes:
            stdout, stderr = proc.communicate(timeout=60)
            assert proc.returncode == 0, stdout + stderr
            assert "LAUNCHER_RAN" in stdout, stdout + stderr
        assert state["tarball_gets"] == 1
        assert not (pkg / ".install.lock").exists()
        assert not list(pkg.glob(".download-*"))
        assert not list((pkg / "lib").glob(".bin-staging-*"))
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_old_install_lock_owned_by_live_process_is_preserved(tmp_path: Path) -> None:
    """慢速安装仍在运行时，其他启动器等待锁释放并复用安装结果。"""
    pkg = _prepare_pkg(tmp_path)
    lock = pkg / ".install.lock"
    expired = time.time() - 360
    owner = {"pid": os.getpid(), "ts": int(expired * 1000)}
    lock.write_text(json.dumps(owner), encoding="utf-8")
    os.utime(lock, (expired, expired))
    env = dict(os.environ)
    env["MUSEAI_ACP_RELEASE_BASE"] = "http://127.0.0.1:1"
    harness = "console.log('STARTED'); require(process.argv[1]).ensureBinary().then(() => console.log('READY'))"
    proc = subprocess.Popen(
        [NODE, "-e", harness, str(pkg / "lib" / "install.js")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    try:
        assert proc.stdout.readline().strip() == "STARTED"
        with pytest.raises(subprocess.TimeoutExpired):
            proc.communicate(timeout=0.5)
        assert lock.exists() and json.loads(lock.read_text(encoding="utf-8")) == owner
        exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
        (pkg / "lib" / "bin" / exe_name).write_bytes(b"installed-by-owner")
        lock.unlink()
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0, stdout + stderr
        assert "READY" in stdout
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)

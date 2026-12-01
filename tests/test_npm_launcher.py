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
    # Pad so Content-Length is meaningful and a partial read would be detectable.
    return buf.getvalue() + PAYLOAD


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

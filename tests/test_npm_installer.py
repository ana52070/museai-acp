"""The npm postinstall must survive a connection that drops mid-download.

This is a regression test for a real, shipped bug: v0.1.4 issued one
`https.get` + `pipeline` for a 40 MB tarball, and the very first public
`npm install -g museai-acp` died with `read ECONNRESET` partway through. The
whole download was discarded, the install printed "download it manually", and
the launcher then refused to run. On an unreliable link that is the normal
case, so the one-command install was unusable exactly where it mattered.

The test drives the real `npm/lib/install.js` under node against a local server
that hangs up in the middle of the body, twice, and then serves the rest of a
`Range` request. Success means: more than one request, at least one `Range`
header, and a final file byte-identical to the source.

Skipped when node is not installed -- the installer is JavaScript, so there is
nothing meaningful to assert without it.
"""

from __future__ import annotations

import contextlib
import hashlib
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

INSTALL_JS = Path(__file__).resolve().parents[1] / "npm" / "lib" / "install.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None or not INSTALL_JS.exists(),
    reason="needs node and npm/lib/install.js",
)

# Deterministic but incompressible: a repeating pattern gzips to almost nothing,
# which made an earlier version of this test drop nothing at all.
PAYLOAD = random.Random(20241201).randbytes(600 * 1024)
DROP_AFTER = 200 * 1024
DROPS = 2


def _tarball(exe_name: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(exe_name)
        info.size = len(PAYLOAD)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(PAYLOAD))
    return buf.getvalue()


def _run_installer(
    body: bytes,
    exe_name: str,
    tmp_path: Path,
    *,
    checksum: bytes | None = None,
    require_sha256: bool = False,
    drops: int = DROPS,
) -> tuple[int, str, dict]:
    """Serve `body` with deliberate mid-transfer failures; return the outcome."""
    state = {"requests": 0, "drops": 0, "ranges": []}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep pytest output clean
            pass

        def do_GET(self):
            if self.path.endswith(".sha256"):
                self.send_response(404 if checksum is None else 200)
                self.send_header("Content-Length", str(len(checksum or b"")))
                self.end_headers()
                if checksum is not None:
                    self.wfile.write(checksum)
                return
            state["requests"] += 1
            rng = self.headers.get("range")
            state["ranges"].append(rng)

            start = 0
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=")[1].split("-")[0])

            chunk = body[start:]
            if start:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()

            if state["drops"] < drops:
                state["drops"] += 1
                self.wfile.write(chunk[:DROP_AFTER])
                self.wfile.flush()
                self.close_connection = True
                with contextlib.suppress(OSError):
                    self.connection.close()
                return

            self.wfile.write(chunk)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # A throwaway package tree so the real one is never touched.
    pkg = tmp_path / "museai-acp"
    (pkg / "lib" / "bin").mkdir(parents=True)
    shutil.copy(INSTALL_JS, pkg / "lib" / "install.js")
    (pkg / "package.json").write_text(
        json.dumps({"name": "museai-acp", "version": "0.0.0-test"}), encoding="utf-8"
    )

    env = dict(os.environ)
    env["MUSEAI_ACP_RELEASE_BASE"] = f"http://127.0.0.1:{port}"
    env["MUSEAI_ACP_DEBUG"] = "1"
    env.pop("MUSEAI_ACP_SKIP_DOWNLOAD", None)
    env["MUSEAI_ACP_REQUIRE_SHA256"] = "1" if require_sha256 else "0"

    try:
        proc = subprocess.run(
            [NODE, str(pkg / "lib" / "install.js")],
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

    state["installed"] = pkg / "lib" / "bin" / exe_name
    return proc.returncode, proc.stdout + proc.stderr, state


def test_postinstall_resumes_a_dropped_download(tmp_path: Path) -> None:
    exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
    body = _tarball(exe_name)

    code, output, state = _run_installer(body, exe_name, tmp_path)

    assert code == 0, output
    assert state["drops"] == DROPS, output
    assert state["requests"] > DROPS, (
        "the installer made one request per drop, so it restarted instead of "
        f"resuming:\n{output}"
    )
    assert any(r and r.startswith("bytes=") for r in state["ranges"]), (
        f"no Range request was issued, so the download restarted:\n{output}"
    )

    installed = state["installed"]
    assert installed.exists(), f"no binary installed:\n{output}"
    assert installed.read_bytes() == PAYLOAD, (
        "the installed payload does not match the source: a resumed transfer "
        "was spliced together incorrectly"
    )


def test_postinstall_restarts_cleanly_when_the_server_ignores_range(tmp_path: Path) -> None:
    """A host that answers a ranged request with 200 must not yield a corrupt file.

    GitHub redirects to S3, and a corporate mirror may not support ranges at all.
    Appending a full body onto the partial file would produce a file that unpacks
    into garbage, which is worse than downloading again.
    """
    exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
    body = _tarball(exe_name)
    state = {"requests": 0, "drops": 0}

    class NoRangeHandler(BaseHTTPRequestHandler):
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
            # Always answer the whole body with 200, ignoring any Range header.
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if state["drops"] < 1:
                state["drops"] += 1
                self.wfile.write(body[:DROP_AFTER])
                self.wfile.flush()
                self.close_connection = True
                with contextlib.suppress(OSError):
                    self.connection.close()
                return
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), NoRangeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    pkg = tmp_path / "museai-acp"
    (pkg / "lib" / "bin").mkdir(parents=True)
    shutil.copy(INSTALL_JS, pkg / "lib" / "install.js")
    (pkg / "package.json").write_text(
        json.dumps({"name": "museai-acp", "version": "0.0.0-test"}), encoding="utf-8"
    )

    env = dict(os.environ)
    env["MUSEAI_ACP_RELEASE_BASE"] = f"http://127.0.0.1:{port}"
    env["MUSEAI_ACP_DEBUG"] = "1"
    env.pop("MUSEAI_ACP_SKIP_DOWNLOAD", None)

    try:
        proc = subprocess.run(
            [NODE, str(pkg / "lib" / "install.js")],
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
    assert installed.exists(), output
    assert installed.read_bytes() == PAYLOAD, (
        f"a host that ignores Range produced a corrupt file:\n{output}"
    )


@pytest.mark.parametrize("checksum_kind", ["correct", "tampered", "missing", "invalid"])
def test_postinstall_verifies_sha256(tmp_path: Path, checksum_kind: str) -> None:
    """校验失败必须阻止发布二进制，并清理下载文件、staging 和锁。"""
    exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
    body = _tarball(exe_name)
    checksum = {
        "correct": f"{hashlib.sha256(body).hexdigest().upper()}  binary.tar.gz\n".encode(),
        "tampered": b"0" * 64 + b"  binary.tar.gz\n",
        "missing": None,
        "invalid": b"invalid checksum\n",
    }[checksum_kind]
    code, output, state = _run_installer(
        body, exe_name, tmp_path, checksum=checksum, require_sha256=True, drops=0
    )
    installed = state["installed"]
    if checksum_kind == "correct":
        assert code == 0, output
        assert installed.read_bytes() == PAYLOAD, output
    else:
        assert not installed.exists(), output
        assert "checksum" in output.lower(), output
        if checksum_kind == "tampered":
            assert "checksum mismatch" in output.lower(), output
    pkg = tmp_path / "museai-acp"
    assert not list(pkg.glob(".download-*"))
    assert not list((pkg / "lib").glob(".bin-staging-*"))
    assert not (pkg / ".install.lock").exists()


def test_failed_extraction_does_not_publish_partial_directory(tmp_path: Path) -> None:
    """压缩包缺少可执行文件时，staging 中的支持文件不得进入 lib/bin。"""
    exe_name = "museai-acp.exe" if sys.platform == "win32" else "museai-acp"
    body = _tarball("_internal/support.dat")
    checksum = hashlib.sha256(body).hexdigest().encode()
    _, output, state = _run_installer(
        body, exe_name, tmp_path, checksum=checksum, drops=0
    )
    assert "expected executable" in output, output
    assert not state["installed"].exists()
    pkg = tmp_path / "museai-acp"
    assert list((pkg / "lib" / "bin").iterdir()) == []
    assert not list((pkg / "lib").glob(".bin-staging-*"))
    assert not list(pkg.glob(".download-*"))
    assert not (pkg / ".install.lock").exists()

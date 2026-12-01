"""Build a standalone `museai-acp` binary with PyInstaller.

The goal is that a user needs neither Python nor uv: one executable, one npm shim
on top of it.

Three things need explicit handling, all learned from the failure modes:

1. **muse_cli's submodules.** The transport imports ``muse_cli.gateway`` and
   ``muse_cli.cli`` lazily, inside functions, so PyInstaller's static analysis
   misses them.
2. **curl_cffi's native payload.** It ships ``libcurl`` shared libraries plus a
   CA bundle under ``curl_cffi/``; they must be collected as data, not just as
   Python modules, or TLS fails at runtime with "cacert.pem not found".
3. **console I/O.** The adapter speaks JSON-RPC on stdin/stdout, so it must be a
   console binary and must not buffer.

    python scripts/build_binary.py            # build for this platform
    python scripts/build_binary.py --check    # build then run --selftest
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist-binary"
BUILD = ROOT / "build-binary"
NAME = "museai-acp"

HIDDEN_IMPORTS = [
    # Lazy imports inside MuseCliTransport._modules().
    "muse_cli.cli",
    "muse_cli.gateway",
    "muse_cli.browsers",
    # The Noise handshake and its crypto primitives.
    "noise.connection",
    "noise.functions",
    "noise.backends",
    "noise.backends.default",
    "cryptography",
    "cryptography.hazmat.primitives.asymmetric.x25519",
    "cryptography.hazmat.primitives.ciphers.aead",
    # Protobuf schemas are imported dynamically by name.
    "google.protobuf",
    "google.protobuf.internal",
    "google.protobuf.internal.builder",
    # ACP SDK.
    "acp",
    "acp.schema",
]


def collect_args() -> list[str]:
    """Ask PyInstaller for the data/code it cannot infer."""
    args: list[str] = []
    for module in ("curl_cffi", "muse_cli", "acp", "certifi"):
        args += ["--collect-all", module]
    for name in HIDDEN_IMPORTS:
        args += ["--hidden-import", name]
    return args


def build(*, onefile: bool, console: bool = True) -> Path:
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name", NAME,
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(BUILD),
        "--paths", str(ROOT / "src"),
        *collect_args(),
    ]
    cmd += ["--onefile"] if onefile else ["--onedir"]
    cmd += ["--console"] if console else ["--windowed"]
    # scripts/binary_entry.py, not src/museai_acp/__main__.py: PyInstaller runs the
    # entry as a top-level script, so the package's own `from .cli import main`
    # cannot resolve.
    cmd += [str(ROOT / "scripts" / "binary_entry.py")]

    print("running:", " ".join(cmd[:8]), "...")
    result = subprocess.run(cmd, cwd=ROOT, check=False)
    if result.returncode != 0:
        raise SystemExit(f"PyInstaller failed with {result.returncode}")

    # onefile puts the executable in DIST/ directly; onedir puts it in DIST/<name>/.
    # `is_file()` rather than `exists()` is essential: with --onedir on POSIX the
    # bare `DIST/NAME` *is* the output directory, so an existence check matched it,
    # skipped the nested lookup, and then handed a directory to subprocess.run --
    # which fails with PermissionError and looks nothing like the real problem.
    # Windows only escaped this because its exe is `NAME.exe`, which is never a dir.
    suffix = ".exe" if sys.platform == "win32" else ""
    for candidate in (DIST / f"{NAME}{suffix}", DIST / NAME / f"{NAME}{suffix}"):
        if candidate.is_file():
            return candidate
    raise SystemExit(f"built, but no executable found in {DIST} or {DIST / NAME}")


def smoke(exe: Path) -> bool:
    """The binary must answer --version and survive --selftest."""
    print(f"\nsmoke testing {exe} ({exe.stat().st_size / 1e6:.1f} MB)")

    # PyInstaller does not always set the executable bit on POSIX, and a CI runner
    # is stricter than a local shell; without this the smoke test fails with
    # PermissionError rather than anything to do with the build.
    if os.name == "posix":
        try:
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            print(f"  chmod +x ok (mode now {oct(exe.stat().st_mode)[-3:]})")
        except OSError as exc:
            print(f"  could not chmod +x: {exc}")

    version = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                             timeout=180, check=False)
    print(f"  --version -> {version.returncode}: "
          f"{version.stdout.strip() or version.stderr.strip()[:400]}")
    if version.returncode != 0:
        return False

    selftest = subprocess.run([str(exe), "--selftest"], capture_output=True, text=True,
                              timeout=300, check=False)
    ok = selftest.returncode == 0
    output = (selftest.stdout or "") + (selftest.stderr or "")
    tail = output.strip().splitlines()
    print(f"  --selftest -> {selftest.returncode}: {tail[-1] if tail else '(no output)'}")
    if not ok:
        # Print the whole thing, not just the tail: on a remote runner this log is
        # the only way to see why, and truncating it cost a full round trip.
        print("  --- full selftest output ---")
        for line in tail:
            print(f"    {line}")
        print("  --- end ---")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="run the smoke tests after building")
    parser.add_argument("--onedir", action="store_true", help="onedir instead of onefile (faster start)")
    parser.add_argument("--keep", action="store_true", help="keep the previous build directory")
    args = parser.parse_args()

    if not args.keep:
        for path in (DIST, BUILD):
            shutil.rmtree(path, ignore_errors=True)

    exe = build(onefile=not args.onedir)
    print(f"\nbuilt: {exe}  ({exe.stat().st_size / 1e6:.1f} MB)")

    if args.check:
        if not smoke(exe):
            return 1
        print("\nRESULT: PASS - the binary is usable")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Package a built binary into the tarball shape the npm postinstall expects.

The npm package downloads `museai-acp-<version>-<platform>.tar.gz` from the GitHub
Release. Inside, the archive is flat: the executable and its `_internal/` support
directory sit at the root, and the installer unpacks it as-is into `lib/bin/`.

    python scripts/package_binary.py --platform linux-x86_64
"""

from __future__ import annotations

import argparse
import hashlib
import platform
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "dist-binary"
OUT = ROOT / "dist-release"

PLATFORMS = {
    "windows-x86_64": ("museai-acp.exe", "museai-acp.exe"),
    "windows-aarch64": ("museai-acp.exe", "museai-acp.exe"),
    "darwin-x86_64": ("museai-acp", "museai-acp"),
    "darwin-aarch64": ("museai-acp", "museai-acp"),
    "linux-x86_64": ("museai-acp", "museai-acp"),
    "linux-aarch64": ("museai-acp", "museai-acp"),
}


def current_platform() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "windows":
        return "windows-aarch64" if machine in {"arm64", "aarch64"} else "windows-x86_64"
    if system == "darwin":
        return "darwin-aarch64" if machine in {"arm64", "aarch64"} else "darwin-x86_64"
    return "linux-aarch64" if machine in {"aarch64", "arm64"} else "linux-x86_64"


def find_binary(platform_key: str) -> tuple[Path, Path | None]:
    """Locate the built executable and, for onedir, its sibling support directory.

    A PyInstaller onedir build is not a single file: the executable needs
    ``_internal/`` next to it. Shipping only the .exe produced
    "Failed to load Python DLL ... _internal/python312.dll" at runtime, so the
    whole directory has to travel together.
    """
    src_name = PLATFORMS[platform_key][0]
    for candidate, support in (
        (BUILD / "museai-acp" / src_name, BUILD / "museai-acp" / "_internal"),
        (BUILD / src_name, None),  # onefile: self-contained
    ):
        if candidate.exists():
            return candidate, support if support and support.exists() else None
    raise SystemExit(
        f"no built binary at {BUILD} ({src_name}); "
        "run `python scripts/build_binary.py --onedir` first"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", default=None, help="override the platform key")
    parser.add_argument("--version", default=None, help="override the version")
    args = parser.parse_args()

    if args.version:
        version = args.version.lstrip("v")
    else:
        sys.path.insert(0, str(ROOT / "src"))
        from museai_acp import __version__ as version

    key = args.platform or current_platform()
    if key not in PLATFORMS:
        raise SystemExit(f"unknown platform {key}; expected one of {sorted(PLATFORMS)}")

    binary, support = find_binary(key)
    OUT.mkdir(parents=True, exist_ok=True)
    asset = OUT / f"museai-acp-{version}-{key}.tar.gz"

    with tarfile.open(asset, "w:gz") as tar:
        tar.add(binary, arcname=PLATFORMS[key][1])
        if support is not None:
            # Keep the layout flat next to the executable, which is where the
            # PyInstaller bootloader looks for it.
            tar.add(support, arcname="_internal")

    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    size_mb = asset.stat().st_size / 1e6
    print(f"packaged {asset.name}  ({size_mb:.1f} MB)")
    print(f"  sha256: {digest}")
    print(f"  binary: {binary}")
    print(f"  layout: {'onedir (+_internal)' if support else 'onefile'}")

    # A sidecar the release job can upload and the docs can quote.
    (OUT / f"{asset.name}.sha256").write_text(f"{digest}  {asset.name}\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

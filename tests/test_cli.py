"""Tests for the CLI's non-serving subcommands.

``print-codeg-config`` is the one place where this project tells a user what to
paste into a client, so a wrong shape here is a first-run failure rather than a
cosmetic bug. It once emitted ``{"binary": {<platform>: {"command": ...}}}``,
which Codeg's API rejects with HTTP 422 (``missing field `archive` ``), and then
an ``uvx`` spec naming the bare package, which preflight rejected because the
package is not on PyPI yet. Both are pinned below.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "museai_acp", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def test_print_codeg_config_emits_valid_json_on_stdout() -> None:
    result = run_cli("print-codeg-config")
    assert result.returncode == 0, result.stderr
    spec = json.loads(result.stdout)  # stdout must be parseable on its own
    assert spec["id"] == "museai-acp"
    assert spec["version"], "the spec must carry a version"
    assert "distribution" in spec


def test_print_codeg_config_uses_uvx_not_binary() -> None:
    """``binary`` requires an ``archive`` URL; a bare command is a 422."""
    spec = json.loads(run_cli("print-codeg-config").stdout)
    distribution = spec["distribution"]

    assert "uvx" in distribution, f"expected a uvx distribution, got {sorted(distribution)}"
    assert "binary" not in distribution, "binary distributions need an archive; do not emit one"
    assert set(distribution) == {"uvx"}


def test_print_codeg_config_points_at_a_resolvable_source() -> None:
    """`package` must be a path Codeg can preflight, not an unpublished name."""
    spec = json.loads(run_cli("print-codeg-config").stdout)
    uvx = spec["distribution"]["uvx"]

    package = uvx["package"]
    assert package and package != "museai-acp", (
        "the package is not on PyPI, so a bare name fails preflight; "
        "emit the checkout path instead"
    )
    resolved = Path(package)
    if resolved.is_dir():
        assert (resolved / "pyproject.toml").is_file()

    assert uvx["cmd"] == "museai-acp", "cmd must name the executable uvx should run"
    assert uvx["args"] == []
    assert uvx["env"] == {}


def test_print_codeg_config_mock_adds_the_flag() -> None:
    spec = json.loads(run_cli("print-codeg-config", "--mock").stdout)
    assert spec["name"].endswith("(mock)")
    assert spec["distribution"]["uvx"]["args"] == ["--mock"]


def test_codeg_config_keeps_human_output_off_stdout() -> None:
    result = run_cli("print-codeg-config", "--mock")
    json.loads(result.stdout)  # would raise if the tip text leaked to stdout
    assert "Paste this into Codeg" in result.stderr


@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_meta_flags_exit_zero(flag: str) -> None:
    result = run_cli(flag)
    assert result.returncode == 0, result.stderr


def test_selftest_reports_structured_json() -> None:
    result = run_cli("--selftest")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["summary"]["fail"] == 0
    names = {check["name"] for check in report["checks"]}
    for expected in ("acp_sdk", "stream_parser", "path_sandbox", "mock_tool_loop"):
        assert expected in names

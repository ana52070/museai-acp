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


# --------------------------------------------------------------------------- #
# the npx distribution
# --------------------------------------------------------------------------- #

def test_npx_config_matches_the_schema_codeg_actually_consumes() -> None:
    """Pin the shape against Codeg's ACP registry, which is the real authority.

    Every npm-distributed agent in
    ``cdn.agentclientprotocol.com/registry/v1/latest/registry.json`` is
    ``{"package": "<name>@<version>", "args": [...], "env": {...}}`` and nothing
    else -- there is no ``cmd`` key in an ``npx`` block. Emitting a ``uvx``-shaped
    object under ``npx`` would be accepted as JSON and then fail at spawn time.
    """
    spec = json.loads(run_cli("print-codeg-config", "--npx").stdout)
    distribution = spec["distribution"]

    assert set(distribution) == {"npx"}, sorted(distribution)
    npx = distribution["npx"]

    assert set(npx) <= {"package", "args", "env"}, sorted(npx)
    assert "cmd" not in npx, "npx blocks have no cmd key; npx derives it from bin"

    package = npx["package"]
    assert package.startswith("museai-acp@"), package
    # An explicit version: a future breaking release must not silently change
    # what an existing Codeg config runs.
    version = package.split("@", 1)[1]
    assert version == spec["version"], f"{version} != {spec['version']}"


def test_npx_config_needs_no_local_checkout() -> None:
    """The whole point of the npm form: it must not reference this machine."""
    spec = json.loads(run_cli("print-codeg-config", "--npx").stdout)
    package = spec["distribution"]["npx"]["package"]

    assert str(REPO_ROOT) not in package, (
        "the npx distribution must be installable from npm, not tied to a checkout"
    )
    assert "\\" not in package and "/" not in package, (
        f"{package} looks like a path, not a package spec"
    )


def test_npx_config_mock_adds_the_flag() -> None:
    spec = json.loads(run_cli("print-codeg-config", "--npx", "--mock").stdout)
    assert spec["name"].endswith("(mock)")
    assert spec["distribution"]["npx"]["args"] == ["--mock"]


def test_uvx_remains_the_default() -> None:
    """--npx is opt-in; the default must stay the local-checkout form."""
    spec = json.loads(run_cli("print-codeg-config").stdout)
    assert set(spec["distribution"]) == {"uvx"}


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


def test_cleanup_help_lists_options():
    result = run_cli("cleanup", "--help")
    assert result.returncode == 0
    for option in ("--all", "--dry-run", "--min-age"):
        assert option in result.stdout


@pytest.mark.parametrize("args, expected", [(["--dry-run"], []), (["--all"], ["old", "new"])])
def test_cleanup_filters_and_prints_ascii(monkeypatch, capsys, tmp_path, args, expected):
    from museai_acp import cli, transport
    from museai_acp.config import Config

    deleted = []
    closed = []

    class StubTransport:
        def __init__(self, config):
            self.started = False

        async def start(self):
            self.started = True

        async def list_scratch_threads(self):
            assert self.started
            return [
                {"session_id": "old", "title": "旧线程", "created_at_ms": 1,
                 "updated_at_ms": 1, "status": "idle"},
                {"session_id": "new", "title": "新线程", "created_at_ms": 10**15,
                 "updated_at_ms": 10**15, "status": "idle"},
            ]

        async def close_thread(self, sid):
            deleted.append(sid)
            return True

        async def aclose(self):
            closed.append(True)

    config = Config(tmp_path / "cookies", tmp_path / "tokens", tmp_path / "config")
    monkeypatch.setattr(cli, "load_config", lambda: config)
    monkeypatch.setattr(transport, "MuseCliTransport", StubTransport)
    assert cli.main(["cleanup", *args]) == 0
    output = capsys.readouterr()
    assert (output.out + output.err).isascii()
    assert deleted == expected
    assert closed == [True]
    if "--dry-run" in args:
        assert "old" in output.out and "new" not in output.out


@pytest.mark.parametrize("failure", ["start", "delete"])
def test_cleanup_failures_are_ascii_and_close_transport(monkeypatch, capsys, tmp_path, failure):
    import logging

    from museai_acp import cli, transport
    from museai_acp.config import Config

    closed = []

    class StubTransport:
        def __init__(self, config):
            pass

        async def start(self):
            if failure == "start":
                raise transport.AuthRequired("\u767b\u5f55\u5931\u8d25")

        async def list_scratch_threads(self):
            return [{"session_id": "old", "title": "", "created_at_ms": 1,
                     "updated_at_ms": 1, "status": "idle"}]

        async def close_thread(self, sid):
            logging.getLogger("museai_acp.transport").warning("\u5220\u9664\u5931\u8d25")
            return False

        async def aclose(self):
            closed.append(True)

    config = Config(tmp_path / "cookies", tmp_path / "tokens", tmp_path / "config")
    monkeypatch.setattr(cli, "load_config", lambda: config)
    monkeypatch.setattr(transport, "MuseCliTransport", StubTransport)
    assert cli.main(["cleanup", "--all"]) == 1
    output = capsys.readouterr()
    assert (output.out + output.err).isascii()
    assert closed == [True]

"""所有测试会话状态均隔离到临时目录。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from museai_acp.session_store import SessionStore

_REAL_STATE_DIR = (
    Path(
        os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")
        if os.name == "nt"
        else os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
    ).expanduser()
    / "museai-acp"
    / "sessions"
)


def _is_under_real_state_dir(directory: Path) -> bool:
    real_resolved = Path(os.path.normcase(os.path.realpath(str(_REAL_STATE_DIR))))
    target_resolved = Path(os.path.normcase(os.path.realpath(str(directory))))
    return target_resolved == real_resolved or real_resolved in target_resolved.parents


@pytest.fixture(scope="session", autouse=True)
def _isolate_session_env(tmp_path_factory):
    root = tmp_path_factory.mktemp("museai_test_env")
    original_init = SessionStore.__init__

    def guarded_init(self, directory: Path, *, enabled: bool = True):
        if _is_under_real_state_dir(Path(directory)):
            raise AssertionError(f"Test attempted to use real user session directory: {directory}")
        original_init(self, directory, enabled=enabled)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("MUSEAI_STATE_DIR", str(root / "state"))
        mp.setenv("MUSE_CLI_CONFIG_DIR", str(root / "muse-cli"))
        mp.setenv("XDG_STATE_HOME", str(root / "xdg-state"))
        mp.setenv("XDG_CONFIG_HOME", str(root / "xdg-config"))
        mp.setattr(SessionStore, "__init__", guarded_init)
        yield


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSEAI_STATE_DIR", str(tmp_path / "state"))

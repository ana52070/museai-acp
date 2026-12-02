"""所有测试会话状态均隔离到临时目录。"""
import pytest


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSEAI_STATE_DIR", str(tmp_path / "state"))

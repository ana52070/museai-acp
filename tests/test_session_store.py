"""会话存储的边界测试。"""
import json
import time

import pytest

from museai_acp.session_store import SessionStore


def record(sid="sess-test", **kwargs):
    return {"session_id": sid, "cwd": "/repo", "created_at": time.time(), "updated_at": time.time(), **kwargs}


def test_atomic_corruption_and_bounds(tmp_path):
    store = SessionStore(tmp_path)
    store.save(record(transcript=[{"role": "user", "text": "中" * 9000}] * 65))
    data = store.load("sess-test")
    assert len(data["transcript"]) == 60
    assert len(data["transcript"][0]["text"].encode()) <= 8192
    assert not list(tmp_path.glob("*.tmp"))
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert len(store.list()) == 1
    assert store.load("bad") is None
    assert store.load("../secret") is None
    assert json.loads((tmp_path / "sess-test.json").read_text(encoding="utf-8"))["version"] == 1


def test_retention(tmp_path):
    store = SessionStore(tmp_path)
    store.save(record("old", updated_at=time.time() - 31 * 86400))
    assert store.load("old") is None
    for i in range(205):
        (tmp_path / f"s{i}.json").write_text(json.dumps(record(f"s{i}", updated_at=time.time() + i)), encoding="utf-8")
    store.prune()
    assert len(store.list()) == 200
    assert store.load("s0") is None


def test_disabled_and_failure(tmp_path):
    store = SessionStore(tmp_path / "disabled", enabled=False)
    store.save(record())
    assert store.list() == [] and store.load("sess-test") is None
    assert not (tmp_path / "disabled").exists()
    blocked = tmp_path / "file"
    blocked.write_text("x")
    SessionStore(blocked).save(record())


def test_failed_replace_preserves_existing_record(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    store.save(record(title="original"))

    def fail_replace(*args):
        raise OSError("disk failure")

    monkeypatch.setattr("museai_acp.session_store.os.replace", fail_replace)
    store.save(record(title="new"))
    assert store.load("sess-test")["title"] == "original"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("timestamp", [float("nan"), float("inf"), 10**30])
def test_damaged_timestamp_skipped(tmp_path, timestamp):
    (tmp_path / "sess-test.json").write_text(json.dumps(record(updated_at=timestamp)), encoding="utf-8")
    assert SessionStore(tmp_path).list() == []


def test_config_default_state_dir_respects_isolated_env(tmp_path, monkeypatch):
    import conftest
    from museai_acp.config import Config
    from museai_acp.session_store import default_state_dir

    defaults = Config(tmp_path / "cookies", tmp_path / "tokens", tmp_path / "config")
    assert defaults.state_dir == tmp_path / "state"
    assert not conftest._is_under_real_state_dir(defaults.state_dir)

    with pytest.raises(AssertionError, match="real user session directory"):
        SessionStore(conftest._REAL_STATE_DIR)

    monkeypatch.delenv("MUSEAI_STATE_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    expected_base = tmp_path / ("localappdata" if conftest.os.name == "nt" else "xdg-state")
    assert default_state_dir() == expected_base / "museai-acp/sessions"


def test_acp_subprocess_inherits_isolated_state_dir(tmp_path):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from acp_harness import AcpClient, make_command

    client = AcpClient(
        make_command(mock=True),
        cwd=tmp_path,
        env={"MUSEAI_WARM_POOL_SIZE": "0"},
    )
    try:
        client.initialize()
        response = client.new_session(str(tmp_path))
        sid = response["result"]["sessionId"]
        client.request("session/close", {"sessionId": sid})
    finally:
        assert client.close() == 0

    assert (tmp_path / "state" / f"{sid}.json").is_file()

"""项目指令与附件上下文测试。"""
from types import SimpleNamespace

import acp
import pytest

from museai_acp.acp_server import _flatten_prompt as flatten_prompt
from museai_acp.project_context import collect_instructions


def test_instruction_order_limits_and_decode(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".museai-acp").mkdir()
    (home / ".museai-acp/AGENTS.md").write_text("USER", encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    inner = root / "sub"
    inner.mkdir()
    (tmp_path / "MUSE.md").write_text("OUTSIDE", encoding="utf-8")
    (root / "AGENTS.md").write_text("ROOT", encoding="utf-8")
    (inner / "CLAUDE.md").write_text("INNER", encoding="utf-8")
    (inner / "MUSE.md").write_bytes(b"\xff")
    items = collect_instructions(str(inner), home=home)
    assert [i.text for i in items] == ["USER", "ROOT", "INNER"]
    assert collect_instructions(str(inner), enabled=False, home=home) == []
    (inner / "CLAUDE.md").write_text("中" * 20000, encoding="utf-8")
    items = collect_instructions(str(inner), home=home)
    assert items[-1].size <= 16384
    assert "truncated" in items[-1].text
    assert sum(i.size for i in items) <= 32768


def test_attachments(tmp_path):
    session = SimpleNamespace(cwd=str(tmp_path))
    small = tmp_path / "a b.txt"
    small.write_text("LOCAL", encoding="utf-8")
    large = tmp_path / "large.txt"
    large.write_text("x" * 40000, encoding="utf-8")
    blocks = [
        {"type": "resource", "resource": {"uri": "mem:test", "text": "EMBED"}},
        {"type": "resource", "resource": {"uri": "mem:bin", "blob": "YWJj", "mimeType": "app/bin"}},
        {"type": "resource_link", "uri": small.as_uri(), "name": "small"},
        {"type": "resource_link", "uri": large.as_uri(), "name": "large"},
        {"type": "resource_link", "uri": (tmp_path.parent / "outside.txt").as_uri()},
        {"type": "image", "data": "abc"},
    ]
    text = flatten_prompt(blocks, session)
    assert "EMBED" in text and "LOCAL" in text and "attached_file" in text
    assert "3 bytes" in text and "not shown" in text
    assert "use read_file to inspect" in text and "x" * 1000 not in text
    assert "image attachment not supported" in text
    text = flatten_prompt([{"type": "resource", "resource": {"uri": str(i), "text": "x" * 90000}} for i in range(5)], session)
    assert text.count("<attached_file") == 2
    assert "truncated" in text and "referenced" in text


def test_windows_uri():
    from museai_acp.project_context import file_uri_path
    assert file_uri_path("file:///D:/project/a%20b.py").replace("\\", "/") == "D:/project/a b.py"


def test_total_instruction_budget_and_depth(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").touch()
    for name in ("AGENTS.md", "CLAUDE.md", "MUSE.md"):
        (root / name).write_text("x" * 20000, encoding="utf-8")
    items = collect_instructions(str(root), home=tmp_path)
    assert len(items) == 2 and sum(i.size for i in items) == 32768
    deep = root
    for i in range(9):
        deep /= str(i)
        deep.mkdir()
    assert collect_instructions(str(deep), home=tmp_path) == []


def test_cross_drive_instruction_display(tmp_path, monkeypatch):
    (tmp_path / "AGENTS.md").write_text("RULE", encoding="utf-8")

    def cross_drive(*args):
        raise ValueError("different drives")

    monkeypatch.setattr("museai_acp.project_context.os.path.relpath", cross_drive)
    assert collect_instructions(str(tmp_path), home=tmp_path)[0].path == str(tmp_path / "AGENTS.md")


def test_sdk_blocks_and_external_access(tmp_path):
    external = tmp_path.parent / (tmp_path.name + "-outside.txt")
    external.write_text("EXTERNAL", encoding="utf-8")
    session = SimpleNamespace(cwd=str(tmp_path))
    blocks = [acp.schema.EmbeddedResourceContentBlock(type="resource", resource=
              acp.schema.TextResourceContents(uri="memory:note", text="SDK_TEXT")),
              acp.schema.ResourceContentBlock(type="resource_link", uri=external.as_uri(), name="outside")]
    try:
        assert "SDK_TEXT" in flatten_prompt(blocks, session)
        assert "EXTERNAL" not in flatten_prompt(blocks, session)
        assert "EXTERNAL" in flatten_prompt(blocks, session, allow_outside_cwd=True)
    finally:
        external.unlink()


@pytest.mark.parametrize("value", ["override", "unknown"])
def test_reject_unsupported_system_prompt(value):
    from museai_acp.project_context import client_instructions
    with pytest.raises(ValueError):
        client_instructions({"mode": value, "content": [{"type": "text", "text": "rule"}]})


def test_malformed_link_remains_reference(tmp_path):
    text = flatten_prompt([{"type": "resource_link", "uri": "file://[invalid"}],
                          SimpleNamespace(cwd=str(tmp_path)))
    assert "referenced" in text


def test_home_boundary_and_filename_order(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    child = home / "workspace"
    child.mkdir()
    (tmp_path / "AGENTS.md").write_text("OUTSIDE_HOME", encoding="utf-8")
    for name in ("AGENTS.md", "CLAUDE.md", "MUSE.md"):
        (home / name).write_text(name, encoding="utf-8")
    assert [item.text for item in collect_instructions(str(child), home=home)] == [
        "AGENTS.md", "CLAUDE.md", "MUSE.md"]


def test_config_switches_and_directory(tmp_path, monkeypatch):
    from museai_acp.config import load_config
    monkeypatch.setenv("MUSEAI_PROJECT_INSTRUCTIONS", "0")
    monkeypatch.setenv("MUSEAI_PERSIST_SESSIONS", "0")
    monkeypatch.setenv("MUSEAI_STATE_DIR", str(tmp_path / "custom"))
    config = load_config()
    assert not config.project_instructions and not config.persist_sessions
    assert config.state_dir == tmp_path / "custom"

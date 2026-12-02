"""上下文压缩、线程轮换及取消的离线上游边界测试。"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from museai_acp.acp_server import MuseAIAgent
from museai_acp.compaction import clean_summary
from museai_acp.config import load_config
from museai_acp.mock_gateway import MockUpstream
from museai_acp.parser import TextEvent, parse_all
from museai_acp.thread_pool import WarmThreadPool
from museai_acp.transport import Cancelled, ReplyChunk, SendResult, UpstreamError

SUMMARY = "交接摘要：保留原始目标、明确要求、修改文件与验证结果，继续完成下一步。" * 15


class RecordingUpstream(MockUpstream):
    def __init__(self, config):
        super().__init__(config)
        self.messages = []
        self.replies = []
        self.summary = SUMMARY
        self.summary_started = asyncio.Event()
        self.wait_summary = False
        self.wait_create = False
        self.create_started = asyncio.Event()
        self.create_release = asyncio.Event()

    async def create_thread(self, title):
        if self.wait_create:
            self.create_started.set()
            await self.create_release.wait()
        return await super().create_thread(title)

    async def send(self, thread_id, text, on_chunk=None, cancel=None):
        self.messages.append((thread_id, text))
        if "[HANDOFF SUMMARY REQUEST]" in text:
            self.summary_started.set()
            if self.wait_summary:
                await cancel.wait()
                raise Cancelled()
            if isinstance(self.summary, Exception):
                raise self.summary
            reply = self.summary
        else:
            reply = self.replies.pop(0) if self.replies else "完成，结果已经验证。"
        if on_chunk:
            on_chunk(ReplyChunk(reply))
        return SendResult(reply, thread_id)


@pytest.fixture
async def setup_agent(tmp_path):
    config = load_config()
    config.warm_pool_size = 0
    config.compact_threshold_chars = 240000
    config.default_approval_mode = "auto"
    upstream = RecordingUpstream(config)
    agent = MuseAIAgent(config, upstream)
    updates = []

    async def session_update(**kwargs):
        updates.append(kwargs["update"])

    agent.on_connect(SimpleNamespace(session_update=session_update))
    response = await agent.new_session(str(tmp_path))
    session = agent._sessions[response.session_id]
    yield agent, upstream, session, updates
    await agent.aclose()
    assert upstream.created_count == upstream.deleted_count


def visible(updates):
    return "".join(getattr(getattr(u, "content", None), "text", "") for u in updates)


def tool(name, **args):
    return f'<muse_tool name="{name}">{json.dumps(args)}</muse_tool>'


async def ask(agent, session, text):
    return await agent.prompt(session.session_id, [{"type": "text", "text": text}])


@pytest.mark.parametrize("text, expected", [
    ("说明 `<muse_tool>` 标签\n第2节：决定\n第3节：文件\n第4节：状态\n第5节：下一步",
     "说明 `&lt;muse_tool&gt;` 标签\n第2节：决定\n第3节：文件\n第4节：状态\n第5节：下一步"),
    ("提及 <muse_tool> 后保留正文，再提及 </muse_tool> 后继续。",
     "提及 &lt;muse_tool&gt; 后保留正文，再提及 &lt;/muse_tool&gt; 后继续。"),
    ('前文<muse_tool name="read_file">{"path": "a.py"}</muse_tool>后文', "前文后文"),
    ('字面 <muse_tool> 正文<muse_tool name="read_file">{"path":"a.py"}</muse_tool>'
     "中间<MUSE_TOOL  name = 'list_files' > {} </MUSE_TOOL >结尾 </muse_tool>",
     "字面 &lt;muse_tool&gt; 正文中间结尾 &lt;/muse_tool&gt;"),
    ('前文<muse_tool name="read_file">{"path":"a.py"}\n后文',
     '前文&lt;muse_tool name="read_file"&gt;{"path":"a.py"}\n后文'),
    ('前文<muse_tool name="read_file">正文不是调用</muse_tool>后文',
     '前文&lt;muse_tool name="read_file"&gt;正文不是调用&lt;/muse_tool&gt;后文'),
    ('前文<muse_tool name="outer">{"unfinished":\n保留正文'
     '<muse_tool name="list_files">{}</muse_tool>结尾</muse_tool>',
     '前文&lt;muse_tool name="outer"&gt;{"unfinished":\n保留正文结尾&lt;/muse_tool&gt;'),
])
def test_clean_summary_preserves_prose_and_removes_only_complete_calls(text, expected):
    cleaned = clean_summary(text)
    assert cleaned == expected
    assert all(isinstance(event, TextEvent) for event in parse_all(cleaned))


@pytest.mark.parametrize("original_size, removed_size, warn", [
    (1000, 501, True), (1000, 500, False), (999, 700, False),
])
def test_clean_summary_warns_on_large_tool_removal(caplog, original_size, removed_size, warn):
    prefix = '<muse_tool name="read_file">{"path":"'
    suffix = '"}</muse_tool>'
    block = prefix + "x" * (removed_size - len(prefix) - len(suffix)) + suffix
    prose = "正文" * ((original_size - removed_size) // 2)
    prose += "尾" * (original_size - removed_size - len(prose))
    assert len(block + prose) == original_size
    assert clean_summary(block + prose) == prose
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert bool(warnings) is warn
    if warn:
        assert "501" in warnings[0].getMessage()
        assert "1000" in warnings[0].getMessage()


async def test_compaction_handoff_keeps_sections_after_literal_tool_tag(setup_agent):
    agent, upstream, session, _ = setup_agent
    summary = "第1节：唯一影响本地机器的方式是发出 `<muse_tool>` 文本标签。\n"
    markers = ["第2节：决定保留协议", "第3节：已改文件 compaction.py",
               "第4节：当前状态待验收", "第5节：下一步全量测试"]
    summary += "\n\n".join(marker + "\n" + "交接正文必须完整保留。" * 45 for marker in markers)
    assert 1500 <= len(summary) < 6000
    upstream.summary = summary
    old_thread = session.thread_id
    await ask(agent, session, "/compact")
    new_thread = session.thread_id
    assert new_thread != old_thread
    await ask(agent, session, "继续")
    first_message = next(text for thread, text in upstream.messages if thread == new_thread)
    handoff = first_message.split("[CONTEXT HANDOFF]", 1)[1].split("[/CONTEXT HANDOFF]", 1)[0]
    assert "第1节：唯一影响本地机器" in handoff
    assert "原始用户请求：" not in handoff
    for marker in markers:
        assert marker in handoff
    assert "&lt;muse_tool&gt;" in handoff


async def test_tool_result_truncated_before_upstream(setup_agent, tmp_path):
    agent, upstream, session, _ = setup_agent
    agent._config.max_tool_result_chars = 500
    (tmp_path / "large.txt").write_text("HEAD" + "x" * 5000 + "TAIL", encoding="utf-8")
    upstream.replies = [tool("read_file", path="large.txt"), "结果已读取。"]
    await ask(agent, session, "读取文件")
    sent = upstream.messages[1][1]
    assert "HEAD" in sent and "TAIL" in sent
    assert "truncated" in sent and "read_file" in sent and "search_files" in sent
    assert "x" * 1000 not in sent


async def test_auto_compact_handoff_and_hidden_summary(setup_agent, tmp_path):
    agent, upstream, session, updates = setup_agent
    agent._config.compact_threshold_chars = 1000
    (tmp_path / "input.txt").write_text("ORIGINAL_TOOL_RESULT", encoding="utf-8")
    old = session.thread_id
    upstream.replies = [tool("read_file", path="input.txt"), "任务完成。"]
    await ask(agent, session, "检查输入")
    assert upstream.messages[1][0] == old
    assert "[HANDOFF SUMMARY REQUEST]" in upstream.messages[1][1]
    new_id, sent = upstream.messages[2]
    assert new_id != old
    assert "[CONTEXT HANDOFF]" in sent and SUMMARY in sent
    assert "ORIGINAL_TOOL_RESULT" in sent and "User request:" in sent
    assert "<muse_tool" in sent and "Approval" in sent
    await asyncio.gather(*list(agent._background))
    assert old not in upstream._threads
    assert "Context compacted" in visible(updates)
    assert SUMMARY not in visible(updates)
    assert session.compactions == 1
    assert session.thread_chars == len(sent) + len("任务完成。")


@pytest.mark.parametrize("summary", ["short", UpstreamError("failed"), TimeoutError()])
async def test_summary_fallback_preserves_local_state(setup_agent, summary):
    agent, upstream, session, _ = setup_agent
    upstream.summary = summary
    await ask(agent, session, "原始请求：实现可靠压缩")
    session.plan = [{"text": "执行验证", "status": "pending"}]
    session.touched_files.add("src/changed.py")
    await ask(agent, session, "最近要求：保留协议")
    await ask(agent, session, "/compact")
    await ask(agent, session, "继续")
    sent = upstream.messages[-1][1]
    for value in ("原始请求：实现可靠压缩", "最近要求：保留协议", "执行验证", "src/changed.py"):
        assert value in sent


async def test_turn_compaction_cap_and_disabled_threshold(setup_agent, caplog):
    agent, upstream, session, _ = setup_agent
    agent._config.compact_threshold_chars = 1
    upstream.replies = [tool("list_files") for _ in range(6)] + ["任务已完成。"]
    await ask(agent, session, "开始")
    assert session.compactions == 3
    assert "compaction limit" in caplog.text
    agent._config.compact_threshold_chars = 0
    await ask(agent, session, "继续" * 10000)
    assert session.compactions == 3


async def test_cancel_during_summary_keeps_old_thread(setup_agent):
    agent, upstream, session, _ = setup_agent
    old = session.thread_id
    upstream.wait_summary = True
    task = asyncio.create_task(ask(agent, session, "/compact"))
    await asyncio.wait_for(upstream.summary_started.wait(), timeout=2)
    await agent.cancel(session.session_id)
    result = await task
    assert result.stop_reason == "cancelled"
    assert session.thread_id == old and upstream.created_count == 1


@pytest.mark.parametrize("task_cancel", [False, True])
async def test_cancel_during_acquire_keeps_new_thread(setup_agent, task_cancel):
    agent, upstream, session, _ = setup_agent
    old = session.thread_id
    upstream.wait_create = True
    task = asyncio.create_task(ask(agent, session, "/compact"))
    await asyncio.wait_for(upstream.create_started.wait(), timeout=2)
    if task_cancel:
        task.cancel()
    else:
        await agent.cancel(session.session_id)
    upstream.create_release.set()
    result = await task
    assert result.stop_reason == "cancelled"
    assert session.thread_id != old
    await asyncio.gather(*list(agent._background))
    assert set(upstream._threads) == {session.thread_id}


async def test_slash_clear_status_and_manual_handoff(setup_agent):
    agent, upstream, session, updates = setup_agent
    await ask(agent, session, "首条请求")
    original_chars = session.thread_chars
    await ask(agent, session, "/compact")
    assert session.thread_chars == 0 and session.compactions == 1
    assert str(original_chars) in visible(updates)
    await ask(agent, session, "继续任务")
    assert "[CONTEXT HANDOFF]" in upstream.messages[-1][1]
    await ask(agent, session, "/status")
    status = visible(updates)
    assert "240000" in status and "%" in status and "compactions: 1" in status
    session.plan = [{"text": "遗留计划", "status": "pending"}]
    session.touched_files.add("old.py")
    old = session.thread_id
    await ask(agent, session, "/clear")
    assert session.thread_id != old
    assert not session.history and not session.plan and not session.touched_files
    assert session.thread_chars == 0 and session.applied_mode is None
    await ask(agent, session, "新目标")
    assert "[CONTEXT HANDOFF]" not in upstream.messages[-1][1]
    assert "User request:" in upstream.messages[-1][1]


async def test_cloud_compaction_and_history_bound(setup_agent):
    agent, upstream, session, _ = setup_agent
    session.mode = "cloud_muse"
    await ask(agent, session, "云端原始目标")
    agent._config.compact_threshold_chars = session.thread_chars + 1
    await ask(agent, session, "继续云端工作")
    assert session.compactions == 1
    assert "[CONTEXT HANDOFF]" in upstream.messages[-1][1]
    agent._config.compact_threshold_chars = 0
    for _ in range(30):
        await ask(agent, session, "再次继续")
    assert len(session.history) == 40
    assert session.first_user_request == "云端原始目标"


async def test_successful_edit_and_recent_calls_tracked(setup_agent):
    agent, upstream, session, _ = setup_agent
    upstream.replies = [tool("edit_file", path="new.py", new_text="pass\n",
                             create_if_missing=True), "文件已创建。"]
    await ask(agent, session, "创建文件")
    assert "new.py" in session.touched_files
    upstream.summary = "short"
    await ask(agent, session, "/compact")
    await ask(agent, session, "继续")
    assert "edit_file" in upstream.messages[-1][1]
    assert "new.py" in upstream.messages[-1][1]


async def test_summary_tool_blocks_removed_and_length_bounded(setup_agent):
    agent, upstream, session, _ = setup_agent
    upstream.summary = SUMMARY * 30 + tool("run_shell", command="DO_NOT_RUN")
    await ask(agent, session, "/compact")
    await ask(agent, session, "继续")
    handoff = upstream.messages[-1][1].split("[CONTEXT HANDOFF]", 1)[1]
    assert "DO_NOT_RUN" not in handoff
    assert "<muse_tool" not in handoff
    assert len(handoff) < 8000


async def test_close_session_during_acquire_cleans_both_threads(setup_agent):
    agent, upstream, session, _ = setup_agent
    upstream.wait_create = True
    task = asyncio.create_task(ask(agent, session, "/compact"))
    await asyncio.wait_for(upstream.create_started.wait(), timeout=2)
    await agent.close_session(session.session_id)
    upstream.create_release.set()
    assert (await task).stop_reason == "cancelled"
    await asyncio.gather(*list(agent._background))
    assert not upstream._threads


async def test_busy_rejects_commands_without_rotating(setup_agent):
    agent, upstream, session, _ = setup_agent
    from acp import RequestError

    session.busy = True
    for command in ("/compact", "/clear"):
        with pytest.raises(RequestError):
            await ask(agent, session, command)
    assert upstream.created_count == 1


async def test_pool_rotation_retries_failed_delete_on_shutdown(setup_agent, monkeypatch):
    agent, upstream, session, _ = setup_agent
    pool = WarmThreadPool(upstream, agent._config)
    agent._pool = pool
    pool.register_external(session.thread_id)
    old = session.thread_id
    close_thread = upstream.close_thread
    attempts = []

    async def fail_once(thread_id):
        attempts.append(thread_id)
        if thread_id == old and attempts.count(old) == 1:
            return False
        return await close_thread(thread_id)

    monkeypatch.setattr(upstream, "close_thread", fail_once)
    await ask(agent, session, "/compact")
    await asyncio.gather(*list(agent._background))
    assert old in agent._owned_threads and old in pool.owned_thread_ids()
    await agent.aclose()
    assert attempts.count(old) == 2
    assert not upstream._threads


async def test_compaction_reuses_ready_pool_thread(setup_agent):
    agent, upstream, session, _ = setup_agent
    pool = WarmThreadPool(upstream, agent._config)
    agent._pool = pool
    pool.register_external(session.thread_id)
    await pool._warm_one()
    ready_id = upstream.messages[-1][0]
    await ask(agent, session, "/compact")
    assert session.thread_id == ready_id and session.warm
    assert upstream.created_count == 2
    await ask(agent, session, "继续任务")
    assert "[CONTEXT HANDOFF]" in upstream.messages[-1][1]


async def test_failed_acquisition_keeps_old_thread(setup_agent, monkeypatch):
    agent, upstream, session, _ = setup_agent
    from acp import RequestError

    old = session.thread_id

    async def fail_create(title):
        raise UpstreamError("creation failed")

    monkeypatch.setattr(upstream, "create_thread", fail_create)
    with pytest.raises(RequestError):
        await ask(agent, session, "/compact")
    assert session.thread_id == old and session.compactions == 0
    assert set(upstream._threads) == {old}


async def test_pending_manual_handoff_survives_another_compaction(setup_agent):
    agent, upstream, session, _ = setup_agent
    await ask(agent, session, "原始任务")
    await ask(agent, session, "/compact")
    await ask(agent, session, "/compact")
    assert SUMMARY in upstream.messages[-1][1]


async def test_pending_handoff_preserved_in_fallback(setup_agent):
    agent, upstream, session, _ = setup_agent
    await ask(agent, session, "原始任务")
    await ask(agent, session, "/compact")
    upstream.summary = "short"
    await ask(agent, session, "/compact")
    await ask(agent, session, "继续")
    assert "交接摘要：保留原始目标" in upstream.messages[-1][1]


async def test_summary_timeout_uses_fallback(setup_agent):
    agent, upstream, session, _ = setup_agent
    await ask(agent, session, "需要保留的目标")
    agent._config.reply_poll_timeout_sec = 0.02
    upstream.wait_summary = True
    await ask(agent, session, "/compact")
    upstream.wait_summary = False
    await ask(agent, session, "继续")
    assert "需要保留的目标" in upstream.messages[-1][1]


async def test_new_thread_reinjects_mcp_protocol(setup_agent):
    agent, upstream, session, _ = setup_agent
    from museai_acp.mcp_hub import McpTool

    session.mcp_hub._tools["mcp__fake__echo"] = McpTool(
        "mcp__fake__echo", "fake", "echo", "回显文本", '{"type":"object"}', True, "fake",
    )
    await ask(agent, session, "首次任务")
    await ask(agent, session, "/compact")
    await ask(agent, session, "继续")
    assert "MCP tools from the client" in upstream.messages[-1][1]
    assert "mcp__fake__echo" in upstream.messages[-1][1]


async def test_compaction_does_not_wait_for_old_thread_delete(setup_agent, monkeypatch):
    agent, upstream, session, _ = setup_agent
    old = session.thread_id
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    close_thread = upstream.close_thread

    async def slow_close(thread_id):
        if thread_id == old:
            close_started.set()
            await release_close.wait()
        return await close_thread(thread_id)

    monkeypatch.setattr(upstream, "close_thread", slow_close)
    try:
        result = await asyncio.wait_for(ask(agent, session, "/compact"), timeout=2)
        assert result.stop_reason == "end_turn"
        await asyncio.wait_for(close_started.wait(), timeout=2)
        await ask(agent, session, "新线程继续")
        assert upstream.messages[-1][0] != old
    finally:
        release_close.set()


def test_compaction_commands_over_stdio(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from acp_harness import AcpClient, collect_text

    trace = tmp_path / "trace.jsonl"
    fixture = Path(__file__).parent / "fixtures" / "long_task_agent.py"
    client = AcpClient([sys.executable, str(fixture)], cwd=tmp_path, env={
        "MUSEAI_WARM_POOL_SIZE": "0",
        "MUSEAI_COMPACT_THRESHOLD_CHARS": "1000",
        "LONG_TASK_TRACE": str(trace),
        "LONG_TASK_REPLIES": json.dumps([
            tool("list_files"), SUMMARY, "完成。", "DONE", SUMMARY, "全新对话。", "DONE",
        ]),
    })
    try:
        assert "result" in client.initialize()
        sid = client.new_session(str(tmp_path))["result"]["sessionId"]
        assert client.prompt(sid, "查看目录")["result"]["stopReason"] == "end_turn"
        text = collect_text(client.drain_notifications(timeout=0.2))
        assert "Context compacted" in text and SUMMARY not in text and "DONE" not in text
        assert client.prompt(sid, "/compact")["result"]["stopReason"] == "end_turn"
        assert client.prompt(sid, "/clear")["result"]["stopReason"] == "end_turn"
        assert client.prompt(sid, "新目标")["result"]["stopReason"] == "end_turn"
        assert "DONE" not in collect_text(client.drain_notifications(timeout=0.2))
        messages = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        assert "[CONTEXT HANDOFF]" in messages[2]
        assert "[CONTEXT HANDOFF]" not in messages[-2]
        assert "[CONTEXT HANDOFF]" not in messages[-1]
    finally:
        client.close()


def test_context_config_environment(monkeypatch):
    monkeypatch.setenv("MUSEAI_COMPACT_THRESHOLD_CHARS", "0")
    monkeypatch.setenv("MUSEAI_MAX_TOOL_RESULT_CHARS", "900")
    config = load_config()
    assert config.compact_threshold_chars == 0
    assert config.max_tool_result_chars == 900


def test_fit_results_to_bytes_shares_budget_fairly():
    from museai_acp.compaction import fit_results_to_bytes

    small = "[OK] small"
    big = ["[OK] " + "中" * 20000, "[OK] " + "x" * 50000]
    out = fit_results_to_bytes([small, *big], 30000)
    assert out[0] == small
    assert sum(len(r.encode("utf-8")) for r in out) <= 30000
    assert all("per-message size budget" in r for r in out[1:])


def test_fit_results_to_bytes_keeps_small_batches():
    from museai_acp.compaction import fit_results_to_bytes

    batch = ["[OK] a", "[OK] b"]
    assert fit_results_to_bytes(batch, 1000) == batch


def test_clamp_utf8_respects_byte_limit():
    from museai_acp.compaction import clamp_utf8

    text = "开头" + "汉" * 30000 + "结尾"
    out = clamp_utf8(text, 6000, "\n[cut]")
    assert len(out.encode("utf-8")) <= 6000
    assert out.startswith("开头") and out.endswith("[cut]")


async def test_huge_tool_batch_fits_transport_limit_without_needless_compaction(setup_agent, tmp_path):
    """Real-model regression: 20 reads in one batch overflowed the 64 KiB Noise frame."""
    agent, upstream, session, _ = setup_agent
    agent._config.compact_threshold_chars = 60000
    calls = []
    for i in range(20):
        (tmp_path / f"m{i}.py").write_text(f"# module {i}\n" + "中文注释 code line\n" * 600, encoding="utf-8")
        calls.append(tool("read_file", path=f"m{i}.py"))
    upstream.replies = ["".join(calls), "迁移完成。"]
    await ask(agent, session, "读取全部模块")
    sizes = [len(text.encode("utf-8")) for _, text in upstream.messages]
    assert max(sizes) <= agent._config.max_upstream_message_bytes
    assert "per-message size budget" in upstream.messages[1][1]
    assert session.compactions == 0
    assert all("[HANDOFF SUMMARY REQUEST]" not in text for _, text in upstream.messages)


async def test_identical_calls_in_one_batch_run_once(setup_agent, tmp_path):
    agent, upstream, session, _ = setup_agent
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    edit = tool("edit_file", path="a.py", old_text="x = 1", new_text="x = 2")
    upstream.replies = [edit + "\n\n" + edit, "完成。"]
    await ask(agent, session, "改一下")
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    assert upstream.messages[1][1].count("[OK]") == 1
    assert "[ERROR]" not in upstream.messages[1][1]


async def test_oversized_message_is_clamped_at_send(setup_agent):
    agent, upstream, session, _ = setup_agent
    upstream.replies = ["好的。"]
    await ask(agent, session, "长输入 " + "汉" * 40000)
    assert len(upstream.messages[0][1].encode("utf-8")) <= agent._config.max_upstream_message_bytes
    assert "message size limit" in upstream.messages[0][1]

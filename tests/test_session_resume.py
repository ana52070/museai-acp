"""会话恢复、回放与项目记忆集成测试。"""
import asyncio
from types import SimpleNamespace

import pytest
from acp import RequestError

from museai_acp.acp_server import MuseAIAgent
from museai_acp.config import load_config
from museai_acp.security import ApprovalMode
from museai_acp.transport import Cancelled, ReplyChunk, UpstreamError
from test_compaction import RecordingUpstream, ask, tool
from test_mcp_hub import server


async def make_agent(tmp_path):
    config = load_config()
    config.default_approval_mode = "auto"
    upstream = RecordingUpstream(config)
    agent = MuseAIAgent(config, upstream)
    updates = []

    async def session_update(**kwargs):
        updates.append(kwargs["update"])

    agent.on_connect(SimpleNamespace(session_update=session_update))
    return agent, upstream, updates


async def test_resume_new_instance_replay_and_handoff(tmp_path):
    (tmp_path / "AGENTS.md").write_text("PROJECT_RULE", encoding="utf-8")
    agent, upstream, _ = await make_agent(tmp_path)
    response = await agent.new_session(str(tmp_path), system_prompt={
        "mode": "append", "content": [{"type": "text", "text": "CLIENT_RULE"}]})
    sid = response.session_id
    session = agent._sessions[sid]
    upstream.replies = [tool("update_plan", items=[{"text": "verify", "status": "pending"}])
                        + tool("list_files"), "Which option?"]
    await ask(agent, session, "FIRST_REQUEST")
    await ask(agent, session, "SECOND_REQUEST")
    await agent.close_session(sid)
    await agent.aclose()

    restored, fresh, updates = await make_agent(tmp_path)
    try:
        capabilities = (await restored.initialize(1)).agent_capabilities
        assert capabilities.load_session and capabilities.prompt_capabilities.embedded_context
        assert capabilities.session_capabilities.list is not None
        listing = await restored.list_sessions(str(tmp_path))
        assert listing.sessions[0].session_id == sid
        await restored.load_session(str(tmp_path), sid)
        chunks = [(u.session_update, u.content.text) for u in updates if hasattr(u, "content")]
        assert ("user_message_chunk", "FIRST_REQUEST") in chunks
        assert ("user_message_chunk", "SECOND_REQUEST") in chunks
        assert any(role == "agent_message_chunk" for role, _ in chunks)
        assert any(u.session_update == "plan" for u in updates)
        loaded = restored._sessions[sid]
        await restored.load_session(str(tmp_path), sid)
        assert fresh.created_count == 1
        assert loaded.plan[0]["text"] == "verify"
        await ask(restored, loaded, "CONTINUE")
        sent = fresh.messages[0][1]
        for expected in ("PROJECT_RULE", "CLIENT_RULE", "[CONTEXT HANDOFF]", "FIRST_REQUEST", "SECOND_REQUEST", "verify", "User request:"):
            assert expected in sent
        assert loaded.applied_mode == loaded.mode
        with pytest.raises(RequestError):
            await restored.load_session(str(tmp_path), "missing")
    finally:
        await restored.aclose()


async def test_memory_reload_compaction_and_cloud(tmp_path):
    path = tmp_path / "AGENTS.md"
    path.write_text("OLD_RULE", encoding="utf-8")
    agent, upstream, updates = await make_agent(tmp_path)
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]
        await ask(agent, session, "start")
        await ask(agent, session, "/compact")
        await ask(agent, session, "continue")
        assert "OLD_RULE" in upstream.messages[-1][1]
        await ask(agent, session, "/memory")
        assert "AGENTS.md" in updates[-1].content.text
        path.write_text("NEW_RULE", encoding="utf-8")
        await ask(agent, session, "/memory reload")
        await agent.set_session_mode(sid, "cloud_muse")
        await ask(agent, session, "cloud")
        assert "NEW_RULE" in upstream.messages[-1][1]
        assert "OLD_RULE" not in upstream.messages[-1][1]
        assert "AGENTS.md" in await agent._status_text(session)
    finally:
        await agent.aclose()


async def test_disabled_persistence(tmp_path):
    config = load_config()
    config.persist_sessions = False
    agent = MuseAIAgent(config, RecordingUpstream(config))
    try:
        assert not (await agent.initialize(1)).agent_capabilities.load_session
        sid = (await agent.new_session(str(tmp_path))).session_id
        await agent.close_session(sid)
        assert not config.state_dir.exists()
        with pytest.raises(RequestError):
            await agent.load_session(str(tmp_path), sid)
    finally:
        await agent.aclose()


@pytest.mark.parametrize("failure", ["cancel", "error"])
async def test_save_partial_visible_turn_on_failure(tmp_path, failure):
    agent, upstream, _ = await make_agent(tmp_path)
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id

        async def fail(thread_id, text, on_chunk=None, cancel=None):
            on_chunk(ReplyChunk("PARTIAL_VISIBLE"))
            await asyncio.sleep(0)
            if failure == "cancel":
                raise Cancelled()
            raise UpstreamError("test error")

        upstream.send = fail
        await agent.prompt(sid, [{"type": "text", "text": "REQUEST"}])
        record = agent._store.load(sid)
        assert record["transcript"][0] == {"role": "user", "text": "REQUEST"}
        assert "PARTIAL_VISIBLE" in record["transcript"][1]["text"]
    finally:
        await agent.aclose()


async def test_restore_mcp_mode_approval_summary_and_cwd(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    sid = (await agent.new_session(str(tmp_path))).session_id
    session = agent._sessions[sid]
    await ask(agent, session, "original")
    await ask(agent, session, "/compact")
    await agent.set_session_mode(sid, "cloud_muse")
    await agent.set_config_option("approval_mode", sid, "read_only")
    await agent.aclose()
    record = agent._store.load(sid)
    assert record["summary"]
    assert all("HANDOFF SUMMARY REQUEST" not in e["text"] for e in record["transcript"])
    other = tmp_path / "other"
    other.mkdir()
    (other / "MUSE.md").write_text("NEW_CWD_RULE", encoding="utf-8")
    restored, _, _ = await make_agent(tmp_path)
    try:
        await restored.load_session(str(other), sid, mcp_servers=[server()])
        session = restored._sessions[sid]
        assert session.cwd == str(other.resolve())
        assert session.mode == "cloud_muse" and session.approval == ApprovalMode.READ_ONLY
        assert "mcp__fake__echo" in session.mcp_hub.tools
        assert record["summary"] in session.context_handoff
        assert session.instructions[-1].text == "NEW_CWD_RULE"
        await ask(restored, session, "/sessions")
    finally:
        await restored.aclose()


async def test_list_filter_pagination_and_invalid_prompt(tmp_path):
    agent, upstream, _ = await make_agent(tmp_path)
    try:
        with pytest.raises(RequestError):
            await agent.new_session(str(tmp_path), system_prompt={"mode": "override", "content": []})
        assert upstream.created_count == 0
        from test_session_store import record
        for i in range(52):
            agent._store.save(record(f"sess-{i}", cwd=str(tmp_path), title=str(i)))
        first = await agent.list_sessions(str(tmp_path))
        assert len(first.sessions) == 50 and first.next_cursor == "50"
        second = await agent.list_sessions(str(tmp_path), first.next_cursor)
        assert len(second.sessions) == 2 and second.next_cursor is None
        assert not (await agent.list_sessions(str(tmp_path / "elsewhere"))).sessions
        with pytest.raises(RequestError):
            await agent.list_sessions(cursor="bad")
    finally:
        await agent.aclose()


async def test_repeated_load_uses_requested_cwd_without_new_thread(tmp_path):
    agent, upstream, _ = await make_agent(tmp_path)
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        other = tmp_path / "other"
        other.mkdir()
        (other / "MUSE.md").write_text("NEW_CWD", encoding="utf-8")
        await agent.load_session(str(other), sid)
        assert agent._sessions[sid].cwd == str(other.resolve())
        assert agent._sessions[sid].mcp_hub.cwd == str(other.resolve())
        assert upstream.created_count == 1
    finally:
        await agent.aclose()

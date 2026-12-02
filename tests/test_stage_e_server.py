"""阶段 E：工具审批、恢复策略与网络重试集成验收。"""
import asyncio
import time
from types import SimpleNamespace

import pytest

from museai_acp.acp_server import _describe_call
from museai_acp.parser import ToolCall
from museai_acp.prompts import LOCAL_CODING_PROMPT, build_system_prompt, progress_notice
from museai_acp.security import ApprovalMode
from museai_acp.transport import AuthRequired, Cancelled, SendResult, UpstreamError
from test_session_resume import make_agent
from test_stage_e_tools import _command, _pid_alive, _wait_pid_dead


def call(name, **arguments):
    return ToolCall(name=name, arguments=arguments, raw_body="")


@pytest.mark.parametrize("name,kind", [("glob_files", "search"), ("write_file", "edit"),
                                     ("web_fetch", "fetch"), ("shell_output", "read"),
                                     ("kill_shell", "execute")])
def test_tool_kinds(name, kind):
    assert _describe_call(call(name))[1] == kind


async def test_write_read_guard_and_approval_diff(tmp_path):
    agent, _, updates = await make_agent(tmp_path)
    permissions = []

    async def permission(**kwargs):
        permissions.append(kwargs)
        return SimpleNamespace(outcome=SimpleNamespace(outcome="selected", option_id="allow_once"))

    agent._conn.request_permission = permission
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]
        session.approval = ApprovalMode.ASK
        result = await agent._execute_one(session, call("write_file", path="new.txt", content="old\n"))
        assert result.startswith("[OK]")
        assert permissions[-1]["tool_call"].content[0].new_text == "old\n"
        before = len(permissions)
        result = await agent._execute_one(session, call("write_file", path="new.txt", content="new\n"))
        assert result.startswith("[ERROR]") and "read_file" in result
        assert len(permissions) == before
        assert (await agent._execute_one(session, call("read_file", path="new.txt"))).startswith("[OK]")
        assert (await agent._execute_one(session, call("write_file", path="new.txt", content="new\n"))).startswith("[OK]")
        preview = permissions[-1]["tool_call"].content[0]
        assert preview.old_text == "old\n" and preview.new_text == "new\n"
        assert "new.txt" in session.touched_files
        session.approval = ApprovalMode.READ_ONLY
        assert "[ERROR]" in await agent._execute_one(session, call("write_file", path="blocked", content="x"))
        assert not (tmp_path / "blocked").exists()
        assert any(getattr(u, "status", None) == "completed" for u in updates)
    finally:
        await agent.aclose()


async def test_web_gate_host_trust_and_private_policy(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    permissions = []

    async def permission(**kwargs):
        permissions.append(kwargs)
        return SimpleNamespace(outcome=SimpleNamespace(outcome="selected", option_id="allow_always"))

    agent._conn.request_permission = permission
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]
        fetch = call("web_fetch", url="http://localhost:12345/a")
        session.approval = ApprovalMode.AUTO
        approved, reason = await agent._gate(session, fetch, "id", "fetch")
        assert not approved and "SSRF" in reason
        session.approval = ApprovalMode.READ_ONLY
        assert not (await agent._gate(session, fetch, "id", "fetch"))[0]
        session.approval = ApprovalMode.ASK
        assert (await agent._gate(session, fetch, "id", "fetch"))[0]
        assert "web_fetch:localhost" in session.trusted
        assert "web_fetch" not in session.trusted
        assert (await agent._gate(session, fetch, "id", "fetch"))[0]
        assert len(permissions) == 1
        assert (await agent._gate(session, call("web_fetch", url="http://127.0.0.1:12345/a"), "id", "fetch"))[0]
        assert len(permissions) == 2
        assert not (await agent._gate(session, call("web_fetch", url="file:///etc/passwd"), "id", "fetch"))[0]
    finally:
        await agent.aclose()


async def test_web_gate_fake_ip_proxy_policy(tmp_path, monkeypatch):
    import socket

    agent, _, _ = await make_agent(tmp_path)
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]
        session.approval = ApprovalMode.AUTO
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.1.192", 443)),
        ])
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)

        # TUN/fake-ip without proxy env vars: hostname resolving into 198.18/15 is allowed.
        approved, reason = await agent._gate(session, call("web_fetch", url="https://example.com/a"), "id", "fetch")
        assert approved and reason == ""

        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:11451")
        monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
        approved, reason = await agent._gate(session, call("web_fetch", url="https://example.com/a"), "id", "fetch")
        assert approved and reason == ""

        for bad in ("http://198.18.1.192/a", "http://printer.local/a"):
            approved, _ = await agent._gate(session, call("web_fetch", url=bad), "id", "fetch")
            assert not approved
    finally:
        await agent.aclose()


def test_prompt_new_tools_and_mcp_anchor():
    LOCAL_CODING_PROMPT.encode("ascii")
    tools = ("glob_files", "write_file", "shell_output", "kill_shell", "web_fetch")
    for name in tools:
        assert f'<muse_tool name="{name}">' in LOCAL_CODING_PROMPT
    plain = build_system_prompt("local_coding", "ask", ".")
    metadata = SimpleNamespace(name="mcp__test__tool", description="test", input_schema={})
    augmented = build_system_prompt("local_coding", "ask", ".", mcp_tools={metadata.name: metadata})
    assert "plus the MCP tools listed below" not in plain
    assert "plus the MCP tools listed below" in augmented
    assert "Never install packages globally" in plain
    assert "uv run" in plain
    for name in tools:
        assert name in plain and name in augmented
        assert name in progress_notice([], refresh=True)


async def test_global_env_mutation_prompts_even_in_auto_and_trusted(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    permissions = []

    async def permission(**kwargs):
        permissions.append(kwargs)
        return SimpleNamespace(outcome=SimpleNamespace(outcome="selected", option_id="allow_always"))

    agent._conn.request_permission = permission
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]
        session.approval = ApprovalMode.AUTO
        session.trusted.update({"run_shell:pip", "run_shell:uv", "run_shell:npm", "run_shell:python"})

        for cmd in ("pip install pytest", "uv pip install --system pytest", "npm install -g typescript"):
            approved, _ = await agent._gate(session, call("run_shell", command=cmd), "id", "execute")
            assert approved
            preview = permissions[-1]["tool_call"].content[0].content.text
            assert "Manual approval required (even in auto mode)" in preview
            assert "rolled back" in preview

        assert len(permissions) == 3
        approved, _ = await agent._gate(session, call("run_shell", command="pip install pytest"), "id2", "execute")
        assert approved and len(permissions) == 4

        approved, _ = await agent._gate(session, call("run_shell", command="uv pip install pytest"), "id3", "execute")
        assert approved and len(permissions) == 4
    finally:
        await agent.aclose()


@pytest.mark.parametrize("action", ["close_session", "aclose", "load_session"])
async def test_session_cleanup_process_tree(tmp_path, action):
    agent, _, updates = await make_agent(tmp_path)
    child_pid = None
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]
        child = tmp_path / "lifecycle_child.py"
        child.write_text("import time\ntime.sleep(90)")
        pidfile = tmp_path / "lifecycle.pid"
        command = _command(tmp_path, f"import subprocess,sys,time\nfrom pathlib import Path\np=subprocess.Popen([sys.executable,{str(child)!r}])\nPath({str(pidfile)!r}).write_text(str(p.pid))\ntime.sleep(90)")
        result = await agent._execute_one(session, call("run_shell", command=command, background=True))
        assert result.startswith("[OK]") and "sh-1" in result
        deadline = time.monotonic() + 5
        while not pidfile.exists():
            assert time.monotonic() < deadline
            await asyncio.sleep(.03)
        child_pid = int(pidfile.read_text())
        assert _pid_alive(child_pid)
        assert "sh-1" in await agent._status_text(session)
        await agent._maybe_slash(session, "/shells")
        assert "sh-1" in updates[-1].content.text
        if action == "close_session":
            await agent.close_session(sid)
        elif action == "load_session":
            old_manager = session.background_shells
            await agent.load_session(str(tmp_path), sid)
            assert session.background_shells is not old_manager
        else:
            await agent.aclose()
        assert _wait_pid_dead(child_pid)
    finally:
        await agent.aclose()


async def test_web_dns_error_terminal_card(tmp_path, monkeypatch):
    import acp

    import museai_acp.acp_server as module

    agent, _, updates = await make_agent(tmp_path)
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]

        def fail(url):
            raise OSError("DNS unavailable")

        monkeypatch.setattr(module, "inspect_url", fail)
        result = await agent._execute_one(session, call("web_fetch", url="https://example.invalid"))
        assert result.startswith("[ERROR]") and "DNS unavailable" in result
        starts = [u for u in updates if isinstance(u, acp.schema.ToolCallStart)]
        failed = [
            u for u in updates
            if isinstance(u, acp.schema.ToolCallProgress) and u.status == "failed"
        ]
        assert len(starts) == len(failed) == 1
        assert starts[0].tool_call_id == failed[0].tool_call_id

        monkeypatch.undo()
        bad = await agent._execute_one(session, call("web_fetch", url="http://example.com:999999"))
        assert bad.startswith("[ERROR]")
        starts = [u for u in updates if isinstance(u, acp.schema.ToolCallStart)]
        failed = [
            u for u in updates
            if isinstance(u, acp.schema.ToolCallProgress) and u.status == "failed"
        ]
        assert len(starts) == len(failed) == 2
        assert starts[1].tool_call_id == failed[1].tool_call_id
    finally:
        await agent.aclose()


@pytest.mark.parametrize("stored,default,expected", [("auto", "ask", "ask"),
    ("auto", "read_only", "read_only"), ("auto", "auto", "auto"),
    ("ask", "read_only", "ask"), ("read_only", "ask", "read_only")])
async def test_restore_approval(tmp_path, stored, default, expected):
    agent, _, _ = await make_agent(tmp_path)
    sid = (await agent.new_session(str(tmp_path))).session_id
    agent._sessions[sid].approval = ApprovalMode.parse(stored)
    await agent.aclose()
    restored, _, updates = await make_agent(tmp_path)
    restored._config.default_approval_mode = default
    try:
        await restored.load_session(str(tmp_path), sid)
        assert restored._sessions[sid].approval.value == expected
        texts = "".join(getattr(getattr(u, "content", None), "text", "") for u in updates)
        assert ("已重置" in texts) == (stored == "auto" and default != "auto")
    finally:
        await restored.aclose()


@pytest.mark.parametrize("failure", ["retry", "auth", "cancel", "exhausted"])
async def test_turn_retry(tmp_path, failure):
    agent, upstream, updates = await make_agent(tmp_path)
    attempts = []
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]

        async def send(thread_id, text, on_chunk=None, cancel=None):
            attempts.append(text)
            if failure == "auth":
                raise AuthRequired("expired")
            if failure == "cancel":
                asyncio.get_running_loop().call_later(0.02, cancel.set)
            if len(attempts) == 1 or failure in {"cancel", "exhausted"}:
                raise UpstreamError("temporary network", retryable=True)
            return SendResult("recovered", thread_id)

        upstream.send = send
        if failure == "retry":
            result = await agent._send_upstream(session, "hello", session.cancel)
            assert result[0] == "recovered" and len(attempts) == 2
            assert attempts[0] == attempts[1]
        else:
            error = {"auth": AuthRequired, "cancel": Cancelled, "exhausted": UpstreamError}[failure]
            with pytest.raises(error):
                await asyncio.wait_for(agent._send_upstream(session, "hello", session.cancel),
                                       timeout=0.5 if failure == "cancel" else 18)
            assert len(attempts) == (4 if failure == "exhausted" else 1)
        texts = "".join(getattr(getattr(u, "content", None), "text", "") for u in updates)
        assert ("retrying 1/3" in texts) == (failure != "auth")
    finally:
        await agent.aclose()


async def test_prompt_retry_exhausted_preserves_plan_and_persistence(tmp_path, monkeypatch):
    agent, upstream, updates = await make_agent(tmp_path)
    delays = []
    real_wait_for = asyncio.wait_for

    async def fast_wait_for(awaitable, timeout=None):
        if timeout in (1, 3, 8) and asyncio.iscoroutine(awaitable):
            delays.append(timeout)
            awaitable.close()
            raise TimeoutError
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", fast_wait_for)
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        session = agent._sessions[sid]
        session.plan = [{"text": "keep step", "status": "in_progress"}]

        async def fail_send(thread_id, text, on_chunk=None, cancel=None):
            raise UpstreamError("temporary network", retryable=True)

        upstream.send = fail_send
        response = await agent.prompt(sid, [{"type": "text", "text": "hello"}])
        assert response.stop_reason == "end_turn"
        assert delays == [1, 3, 8]
        texts = "".join(getattr(getattr(u, "content", None), "text", "") for u in updates)
        assert "retrying 1/3" in texts and "retrying 3/3" in texts
        assert "**muse.ai error.**" in texts
        assert session.plan == [{"text": "keep step", "status": "in_progress"}]
        stored = agent._store.load(sid)
        assert stored is not None
        assert stored["plan"] == [{"text": "keep step", "status": "in_progress"}]
        assert stored["transcript"][0]["text"] == "hello"
    finally:
        await agent.aclose()


def test_prompt_client_session_reference():
    with_ref = build_system_prompt("local_coding", "ask", ".", client_session_ref="sessionId=214")
    without_ref = build_system_prompt("local_coding", "ask", ".")
    assert "- Client session reference: sessionId=214\n" in with_ref
    assert "Client session reference" not in without_ref
    assert with_ref.isascii()


async def test_session_metadata_logging_redaction_truncation_and_extraction(tmp_path, caplog):
    import json
    import logging

    from museai_acp.acp_server import _format_meta_for_log

    agent, upstream, _ = await make_agent(tmp_path)
    try:
        caplog.set_level(logging.INFO, logger="museai_acp.mock")
        caplog.set_level(logging.DEBUG, logger="museai_acp.server")
        # 复现随机线程 ID 与短测试密钥相撞，脱敏断言应检查元数据记录。
        logging.getLogger("museai_acp.mock").info("mock: created thread mock-1230cf3cdd3a")
        res1 = await agent.new_session(
            str(tmp_path),
            _meta={
                "sessionId": 214,
                "authToken": "secret-token-value",
                "nested": {"api_key": "k-123", "password": "pw", "clientSecret": "shh"},
            },
        )
        s1 = agent._sessions[res1.session_id]
        assert s1.client_session_ref == "sessionId=214"
        metadata_records = [
            record for record in caplog.records
            if record.name == "museai_acp.server"
            and record.getMessage().startswith("session/new metadata: ")
        ]
        assert len(metadata_records) == 1
        logged_meta = json.loads(metadata_records[0].getMessage().partition(": ")[2])
        assert logged_meta == {"_meta": {
            "sessionId": 214, "authToken": "***",
            "nested": {"api_key": "***", "password": "***", "clientSecret": "***"},
        }}

        res2 = await agent.new_session(
            str(tmp_path),
            conversation_id="99",
            sessionFlag=True,
            sessionTag="not-numeric",
        )
        assert agent._sessions[res2.session_id].client_session_ref == "conversation_id=99"

        res3 = await agent.new_session(
            str(tmp_path),
            _meta={"sessionFlag": True, "sessionTag": "abc", "sessionKey": "123"},
        )
        assert agent._sessions[res3.session_id].client_session_ref == ""

        await agent.prompt(res1.session_id, [{"type": "text", "text": "hi?"}])
        assert "- Client session reference: sessionId=214\n" in upstream.messages[-1][1]

        caplog.clear()
        await agent.load_session(str(tmp_path), res1.session_id, _meta={"conversationId": "777"})
        assert agent._sessions[res1.session_id].client_session_ref == "conversationId=777"
        assert "session/load metadata:" in caplog.text

        long_log = _format_meta_for_log({"blob": "x" * 5000})
        assert len(long_log.encode("utf-8")) <= 2048
        assert long_log.endswith("...(truncated)")
    finally:
        await agent.aclose()

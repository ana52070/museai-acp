"""End-to-end ACP protocol tests against a real subprocess.

These drive ``museai-acp --mock`` over its actual stdio, so they assert on the
bytes a real client (Codeg, Zed) would receive: newline-delimited JSON-RPC 2.0
frames on stdout, camelCase ACP fields, and no stray logging on stdout.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from acp_harness import (
    AcpClient,
    collect_text,
    deny_all,
    make_command,
    session_update_kind,
)


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture
def client_factory(workdir: Path):
    """Spawn clients and guarantee teardown even when a test fails."""
    created: list[AcpClient] = []

    def make(**kwargs) -> AcpClient:
        env = {"MUSEAI_WARM_POOL_SIZE": "0", "MUSEAI_LOG_LEVEL": "WARNING"}
        env.update(kwargs.pop("env", {}))
        client = AcpClient(
            make_command(mock=True), cwd=workdir, env=env, **kwargs
        )
        created.append(client)
        return client

    yield make

    for client in created:
        client.close()


# --------------------------------------------------------------------------- #
# handshake
# --------------------------------------------------------------------------- #


def test_initialize_negotiates_v1(client_factory):
    client = client_factory()
    response = client.initialize()

    assert "error" not in response, response
    result = response["result"]
    assert result["protocolVersion"] == 1
    assert result["agentInfo"]["name"] == "museai-acp"
    assert result["agentInfo"]["version"]
    assert result["agentCapabilities"]["loadSession"] is True
    assert "list" in result["agentCapabilities"]["sessionCapabilities"]
    assert result["agentCapabilities"]["promptCapabilities"]["embeddedContext"] is True
    assert "close" in result["agentCapabilities"]["sessionCapabilities"]


def test_stdout_is_pure_jsonrpc(client_factory, workdir):
    """Every stdout line must parse as JSON; logs belong on stderr."""
    # INFO logging so there is something to find on stderr.
    client = client_factory(env={"MUSEAI_LOG_LEVEL": "INFO"})
    client.initialize()
    session = client.new_session(str(workdir))
    assert "error" not in session

    notifications = client.drain_notifications(timeout=1.0)
    invalid = [n for n in notifications if n.get("__invalid__")]
    assert invalid == [], f"non-JSON lines on stdout: {invalid}"

    # The server is a separate process whose logs must have gone to stderr.
    client.prompt(session["result"]["sessionId"], "hi", timeout=60)
    client.drain_notifications(timeout=1.0)
    assert any("museai_acp" in line for line in client.stderr_lines), (
        f"expected adapter logs on stderr, got: {client.stderr_lines[:5]}"
    )
    assert [n for n in client.drain_notifications(timeout=0.3) if n.get("__invalid__")] == []


def test_new_session_returns_modes_and_config_options(client_factory, workdir):
    client = client_factory()
    client.initialize()
    response = client.new_session(str(workdir))

    assert "error" not in response, response
    result = response["result"]

    assert result["sessionId"].startswith("sess-")

    # Both modes must be offered, with local_coding selected by default.
    modes = result["modes"]
    assert modes["currentModeId"] == "local_coding"
    mode_ids = {m["id"] for m in modes["availableModes"]}
    assert mode_ids == {"local_coding", "cloud_muse"}

    # And the approval selector must be present with all three policies.
    options = result["configOptions"]
    approval = next(o for o in options if o["id"] == "approval_mode")
    assert approval["type"] == "select"
    assert approval["currentValue"] == "ask"
    values = {o["value"] for o in approval["options"]}
    assert values == {"ask", "read_only", "auto"}


def test_new_session_rejects_relative_cwd(client_factory):
    client = client_factory()
    client.initialize()
    response = client.new_session("relative/path")

    assert "error" in response
    assert response["error"]["code"] == -32602


def test_new_session_rejects_missing_directory(client_factory, tmp_path):
    client = client_factory()
    client.initialize()
    response = client.new_session(str(tmp_path / "does-not-exist"))

    assert "error" in response
    assert response["error"]["code"] == -32602


def test_available_commands_are_published(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    message = client.wait_for_update(
        lambda m: session_update_kind(m) == "available_commands_update"
        and m["params"]["sessionId"] == session_id
    )
    commands = {
        c["name"] for c in message["params"]["update"]["availableCommands"]
    }
    assert {"mode", "status", "clear-pool", "help"} <= commands


# --------------------------------------------------------------------------- #
# streaming + tool loop
# --------------------------------------------------------------------------- #


def test_prompt_streams_text_and_runs_tools(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    response = client.prompt(
        session_id,
        "检查当前目录并新建 demo.py 打印 hello museai-acp，然后运行它",
        timeout=120,
    )
    assert "error" not in response, response
    assert response["result"]["stopReason"] == "end_turn"

    notifications = client.drain_notifications(timeout=2.0)
    kinds = [session_update_kind(n) for n in notifications]

    # Streaming text arrived incrementally.
    assert kinds.count("agent_message_chunk") >= 3
    # Three tools: list, edit, run.
    assert kinds.count("tool_call") == 3
    assert kinds.index("agent_message_chunk") < kinds.index("tool_call")
    assert kinds.count("tool_call_update") >= 3

    # The file really landed on disk.
    assert (workdir / "demo.py").exists()
    assert "hello museai-acp" in (workdir / "demo.py").read_text(encoding="utf-8")


def test_tool_tag_markup_never_appears_in_chat_text(client_factory, workdir):
    """The parser must keep <muse_tool> out of everything the user sees."""
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    client.prompt(session_id, "check the directory and create demo.py", timeout=120)
    notifications = client.drain_notifications(timeout=2.0)
    text = collect_text(notifications)

    assert "<muse_tool" not in text
    assert "</muse_tool>" not in text
    # The JSON payload must not leak either.
    assert '"create_if_missing"' not in text


def test_tool_calls_carry_diff_content(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    client.prompt(session_id, "create demo.py", timeout=120)
    notifications = client.drain_notifications(timeout=2.0)

    updates = [
        n["params"]["update"]
        for n in notifications
        if session_update_kind(n) == "tool_call_update"
    ]
    diff_blocks = [
        item
        for update in updates
        for item in (update.get("content") or [])
        if item.get("type") == "diff"
    ]
    assert diff_blocks, "edit_file should report a diff"
    assert diff_blocks[0]["path"] == "demo.py"


# --------------------------------------------------------------------------- #
# permissions
# --------------------------------------------------------------------------- #


def test_write_requires_permission(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    client.prompt(session_id, "create demo.py", timeout=120)

    assert client.permission_requests, "a write must raise request_permission"
    params = client.permission_requests[0]["params"]
    assert params["sessionId"] == session_id
    assert params["toolCall"]["title"]
    option_kinds = {o["kind"] for o in params["options"]}
    assert "allow_once" in option_kinds
    assert "reject_once" in option_kinds


def test_denied_permission_prevents_the_write(workdir):
    client = AcpClient(
        make_command(mock=True),
        cwd=workdir,
        env={"MUSEAI_WARM_POOL_SIZE": "0"},
        permission_handler=deny_all,
    )
    try:
        client.initialize()
        session = client.new_session(str(workdir))
        session_id = session["result"]["sessionId"]

        response = client.prompt(session_id, "create demo.py", timeout=120)
        assert "error" not in response
        assert response["result"]["stopReason"] == "end_turn"

        # The user said no, so nothing may be written.
        assert not (workdir / "demo.py").exists()
    finally:
        client.close()


def test_read_only_approval_refuses_writes(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    response = client.request(
        "session/set_config_option",
        {"sessionId": session_id, "configId": "approval_mode", "value": "read_only"},
    )
    assert "error" not in response, response

    result = client.prompt(session_id, "create demo.py", timeout=120)
    assert "error" not in result
    assert not (workdir / "demo.py").exists()


def test_auto_approval_skips_the_prompt(workdir):
    client = AcpClient(make_command(mock=True), cwd=workdir,
                       env={"MUSEAI_WARM_POOL_SIZE": "0"})
    try:
        client.initialize()
        session = client.new_session(str(workdir))
        session_id = session["result"]["sessionId"]

        client.request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": "approval_mode", "value": "auto"},
        )
        client.prompt(session_id, "create demo.py", timeout=120)

        assert client.permission_requests == [], "auto mode must not prompt"
        assert (workdir / "demo.py").exists()
    finally:
        client.close()


# --------------------------------------------------------------------------- #
# modes and slash commands
# --------------------------------------------------------------------------- #


def test_set_mode_updates_the_session(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    response = client.request(
        "session/set_mode", {"sessionId": session_id, "modeId": "cloud_muse"}
    )
    assert "error" not in response, response

    message = client.wait_for_update(
        lambda m: session_update_kind(m) == "current_mode_update"
        and m["params"]["update"]["currentModeId"] == "cloud_muse"
    )
    assert message["params"]["update"]["currentModeId"] == "cloud_muse"


def test_set_mode_rejects_unknown_mode(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    response = client.request(
        "session/set_mode", {"sessionId": session_id, "modeId": "nonsense"}
    )
    assert "error" in response
    assert response["error"]["code"] == -32602


def test_cloud_mode_runs_without_local_tools(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    client.request(
        "session/set_mode", {"sessionId": session_id, "modeId": "cloud_muse"}
    )
    response = client.prompt(session_id, "hello there", timeout=120)
    assert "error" not in response
    assert response["result"]["stopReason"] == "end_turn"

    notifications = client.drain_notifications(timeout=1.5)
    kinds = {session_update_kind(n) for n in notifications}
    assert "tool_call" not in kinds


def test_slash_status_reports_state(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]
    client.drain_notifications(timeout=1.0)

    client.prompt(session_id, "/status", timeout=60)
    notifications = client.drain_notifications(timeout=1.5)
    text = collect_text(notifications)

    assert "mode" in text.lower()
    assert "approval" in text.lower()
    assert "warm pool" in text.lower()


def test_slash_help_lists_commands(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]
    client.drain_notifications(timeout=1.0)

    client.prompt(session_id, "/help", timeout=60)
    text = collect_text(client.drain_notifications(timeout=1.5))

    for command in ("/mode", "/status", "/clear-pool", "/help"):
        assert command in text


def test_slash_mode_switches(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]
    client.drain_notifications(timeout=1.0)

    client.prompt(session_id, "/mode cloud_muse", timeout=60)
    text = collect_text(client.drain_notifications(timeout=1.5))
    assert "cloud_muse" in text


# --------------------------------------------------------------------------- #
# lifecycle
# --------------------------------------------------------------------------- #


def test_cancel_stops_the_turn(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    # Fire a prompt without waiting, then cancel it immediately.
    client.notify(
        "session/cancel", {"sessionId": session_id}
    )
    response = client.prompt(session_id, "create demo.py", timeout=120)
    assert "error" not in response, response
    assert response["result"]["stopReason"] in {"cancelled", "end_turn"}


def test_close_session_is_accepted(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]

    response = client.request("session/close", {"sessionId": session_id})
    assert "error" not in response, response


def test_unknown_session_is_rejected(client_factory):
    client = client_factory()
    client.initialize()
    response = client.request(
        "session/prompt",
        {"sessionId": "sess-nope", "prompt": [{"type": "text", "text": "hi"}]},
    )
    assert "error" in response
    assert response["error"]["code"] == -32602


def test_clean_shutdown_leaves_no_zombie(client_factory, workdir):
    client = client_factory()
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]
    client.prompt(session_id, "hi", timeout=60)

    exit_code = client.close(timeout=15)
    assert exit_code == 0


def test_multiple_sessions_are_independent(client_factory, workdir):
    client = client_factory()
    client.initialize()

    first = client.new_session(str(workdir))["result"]["sessionId"]
    second = client.new_session(str(workdir))["result"]["sessionId"]

    assert first != second

    response = client.request(
        "session/set_mode", {"sessionId": first, "modeId": "cloud_muse"}
    )
    assert "error" not in response

    # The second session must still be in the default mode.
    response = client.prompt(second, "/status", timeout=60)
    assert "error" not in response
    text = collect_text(client.drain_notifications(timeout=1.5))
    assert "local_coding" in text


def test_invalid_approval_returns_invalid_params(client_factory, workdir):
    client = client_factory()
    client.initialize()
    sid = client.new_session(str(workdir))["result"]["sessionId"]
    response = client.request("session/set_config_option", {
        "sessionId": sid, "configId": "approval_mode", "value": "bogus",
    })
    assert response["error"]["code"] == -32602


@pytest.fixture
def agent_setup(tmp_path):
    from museai_acp.acp_server import MuseAIAgent, Session
    from museai_acp.config import Config
    from museai_acp.transport import ReplyChunk, SendResult

    class Upstream:
        name = "stub"

        def __init__(self):
            self.sent = []
            self.deleted = []
            self.drafts = ["ok"]
            self.final = "ok"
            self.rewritten = False

        async def create_thread(self, title):
            return "thread-1"

        async def close_thread(self, tid):
            self.deleted.append(tid)
            await asyncio.sleep(0)
            return True

        async def send(self, tid, text, *, on_chunk, cancel):
            self.sent.append(text)
            for draft in self.drafts:
                on_chunk(ReplyChunk(draft))
            return SendResult(self.final, tid, rewritten=self.rewritten)

    class Client:
        def __init__(self):
            self.updates = []
            self.permission_requests = []

        async def session_update(self, **kwargs):
            await asyncio.sleep(0)
            self.updates.append(kwargs["update"])

        async def request_permission(self, **kwargs):
            self.permission_requests.append(kwargs)
            return SimpleNamespace(outcome=SimpleNamespace(
                outcome="selected", option_id="allow_always"))

    config = Config(
        tmp_path / "cookies",
        tmp_path / "tokens",
        tmp_path / "config",
        state_dir=tmp_path / "state",
    )
    upstream = Upstream()
    agent = MuseAIAgent(config, upstream)
    client = Client()
    agent.on_connect(client)
    session = Session("session-1", str(tmp_path), "thread-1")
    agent._sessions[session.session_id] = session
    return agent, session, upstream, client


@pytest.mark.asyncio
async def test_aclose_without_pool_deletes_active_thread(agent_setup):
    agent, _, upstream, _ = agent_setup
    await agent.aclose()
    assert upstream.deleted == ["thread-1"]


@pytest.mark.asyncio
async def test_close_then_shutdown_finishes_cleanup(agent_setup):
    agent, session, upstream, _ = agent_setup
    await agent.close_session(session.session_id)
    await agent.aclose()
    assert upstream.deleted == ["thread-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["local_coding", "cloud_muse"])
async def test_modes_and_approval_are_sent_upstream(agent_setup, initial):
    agent, session, upstream, _ = agent_setup
    session.mode = initial
    await agent._send_upstream(session, "first", session.cancel)
    targets = ["cloud_muse", "local_coding"] if initial == "local_coding" else ["local_coding"]
    for target in targets:
        await agent.set_session_mode(session.session_id, target)
        await agent._send_upstream(session, "next", session.cancel)
        sent = upstream.sent[-1]
        assert "[System update]" in sent and target in sent
        if initial == "cloud_muse":
            assert '<muse_tool' in sent and "Working directory" in sent
        elif target == "local_coding":
            assert "## Session context" not in sent
    await agent.set_config_option("approval_mode", session.session_id, "read_only")
    await agent._send_upstream(session, "inspect", session.cancel)
    assert "[System update]" in upstream.sent[-1]
    assert "Current approval policy: READ_ONLY" in upstream.sent[-1]


@pytest.mark.asyncio
async def test_shell_always_permission_is_scoped_to_command_head(agent_setup):
    from museai_acp.parser import ToolCall

    agent, session, _, client = agent_setup
    for command, expected_requests in [("python a.py", 1), ("python b.py", 1), ("rm a.py", 2)]:
        assert (await agent._gate(session, ToolCall("run_shell", {"command": command}, ""),
                                  "call", "execute"))[0]
        assert len(client.permission_requests) == expected_requests


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["cat ../secret.txt", "env"])
async def test_unsafe_reads_require_permission(agent_setup, command):
    from museai_acp.parser import ToolCall

    agent, session, _, client = agent_setup
    await agent._gate(session, ToolCall("run_shell", {"command": command}, ""), "call", "execute")
    assert client.permission_requests


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["read_file", "list_files", "search_files", "edit_file"])
async def test_trusted_tools_cannot_escape_workspace(agent_setup, tool):
    from museai_acp.parser import ToolCall

    agent, session, _, client = agent_setup
    session.trusted.add(tool)
    allowed, _ = await agent._gate(session, ToolCall(tool, {"path": "../secret.txt"}, ""),
                                  "call", "read")
    assert not allowed
    assert not client.permission_requests


@pytest.mark.asyncio
@pytest.mark.parametrize("drafts", [["draft"], []])
async def test_rewritten_reply_recovers_calls_without_repeating_text(agent_setup, drafts):
    agent, session, upstream, client = agent_setup
    upstream.drafts = drafts
    upstream.final = 'Final<muse_tool name="read_file">{"path":"a.py"}</muse_tool>'
    upstream.rewritten = True
    _, calls, visible = await agent._send_upstream(session, "read", session.cancel, parse_tools=True)
    assert len(calls) == 1 and calls[0].name == "read_file"
    expected = "draft" if drafts else "Final"
    assert visible == expected
    assert "".join(u.content.text for u in client.updates) == expected


@pytest.mark.asyncio
async def test_stream_chunks_are_drained_before_return(agent_setup):
    agent, session, upstream, client = agent_setup
    upstream.drafts = ["one", "two", "three"]
    await agent._send_upstream(session, "read", session.cancel, parse_tools=True)
    assert [u.content.text for u in client.updates] == ["one", "two", "three"]



@pytest.mark.asyncio
@pytest.mark.parametrize("drafts, expected", [([], "final"), (["draft"], "draft")])
async def test_cloud_rewrite_only_fills_missing_stream(agent_setup, drafts, expected):
    agent, session, upstream, client = agent_setup
    upstream.drafts = drafts
    upstream.final = "final"
    upstream.rewritten = True
    await agent._send_upstream(session, "hello", session.cancel)
    assert "".join(u.content.text for u in client.updates) == expected


@pytest.mark.asyncio
async def test_pool_shutdown_retries_failed_deletes_without_duplicates(agent_setup):
    from museai_acp.thread_pool import WarmThreadPool

    agent, session, upstream, _ = agent_setup
    pool = WarmThreadPool(upstream, agent._config)
    agent._pool = pool
    pool.register_external(session.thread_id)
    pool.register_external("thread-2")
    agent._owned_threads.update([session.thread_id, "thread-2"])
    original_close = upstream.close_thread

    async def fail_once(tid):
        if tid == "thread-1" and tid not in upstream.deleted:
            upstream.deleted.append(tid)
            return False
        return await original_close(tid)

    upstream.close_thread = fail_once
    await agent.aclose()
    assert upstream.deleted.count("thread-1") == 2
    assert upstream.deleted.count("thread-2") == 1
    assert not agent._owned_threads


@pytest.mark.asyncio
@pytest.mark.parametrize("already_cancelled", [False, True])
async def test_tool_dispatch_receives_live_cancellation(agent_setup, monkeypatch, already_cancelled):
    from museai_acp import acp_server
    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode
    from museai_acp.tools import ToolResult

    agent, session, _, _ = agent_setup
    session.approval = ApprovalMode.AUTO
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def dispatch(cwd, name, arguments, *, config, cancel_event, on_output=None):
        loop.call_soon_threadsafe(started.set)
        assert cancel_event.wait(2), "cancellation never reached the worker"
        return ToolResult(ok=False, output="cancelled")

    monkeypatch.setattr(acp_server, "dispatch_tool", dispatch)
    if already_cancelled:
        session.cancel.set()
    task = asyncio.create_task(agent._execute_one(
        session, ToolCall("run_shell", {"command": "python a.py"}, "")))
    await asyncio.wait_for(started.wait(), 2)
    session.cancel.set()
    assert "cancelled" in await asyncio.wait_for(task, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "bogus", ""])
async def test_invalid_approval_keeps_previous_policy(agent_setup, value):
    from acp import RequestError

    from museai_acp.security import ApprovalMode

    agent, session, _, _ = agent_setup
    with pytest.raises(RequestError):
        await agent.set_config_option("approval_mode", session.session_id, value)
    assert session.approval is ApprovalMode.ASK


@pytest.mark.asyncio
async def test_short_colon_reply_explains_missing_tool_call(agent_setup):
    agent, session, upstream, client = agent_setup
    upstream.drafts = ["I will inspect:"]
    upstream.final = "I will inspect:"
    await agent._run_local_turn(session, "inspect", session.cancel)
    text = "".join(u.content.text for u in client.updates)
    assert "send 'continue' to retry" in text


# --------------------------------------------------------------------------- #
# Wave 2: session counters + auto-nudge + budgets + tools + streaming
# --------------------------------------------------------------------------- #


def _tool_tag(name: str, **arguments) -> str:
    return f'<muse_tool name="{name}">{json.dumps(arguments, ensure_ascii=False)}</muse_tool>'


def _install_scripted_upstream(upstream, replies: list[str], *, on_send=None):
    from museai_acp.transport import ReplyChunk, SendResult

    remaining = list(replies)

    async def send(tid, text, *, on_chunk, cancel):
        assert remaining, f"scripted upstream exhausted after {len(upstream.sent)} calls"
        reply = remaining.pop(0)
        upstream.sent.append(text)
        if on_send is not None:
            on_send(len(upstream.sent), text, reply)
        if reply:
            on_chunk(ReplyChunk(reply))
        return SendResult(reply, tid)

    upstream.send = send


def _agent_text(client) -> str:
    import acp

    return "".join(
        u.content.text
        for u in client.updates
        if isinstance(u, acp.schema.AgentMessageChunk)
    )


def test_session_reset_turn_clears_tool_counters(agent_setup):
    _, session, _, _ = agent_setup
    session.tool_steps = 5
    session.tool_rounds = 3
    session.tool_executions = 4
    session.busy = True
    old_cancel = session.cancel
    old_cancel.set()

    session.reset_turn()

    assert session.tool_steps == 0
    assert session.tool_rounds == 0
    assert session.tool_executions == 0
    assert not session.busy
    assert session.cancel is not old_cancel
    assert not session.cancel.is_set()


@pytest.mark.parametrize(
    "reply, expected",
    [
        ("先查看一下项目结构", True),
        ("先梳理一下依赖", True),
        ("先检查测试", True),
        ("先复现这个问题", True),
        ("接下来修改配置", True),
        ("let me read the file", True),
        ("i will check the config", True),
        ("LET ME inspect", True),
        ("I Will check", True),
        ("准备开始:", True),
        ("准备开始：", True),
        ("正在处理...", True),
        ("正在处理…", True),
        ("先查看" + "x" * 257, True),
        ("先查看\n第二行\n第三行", True),
        ("", False),
        ("   \n\t  ", False),
        ("先查看" + "x" * 258, False),
        ("先查看\n第二行\n第三行\n第四行", False),
        ("要先查看吗?", False),
        ("要先查看吗？", False),
        ("已完成：", False),
        ("全部通过…", False),
        ("Done:", False),
        ("COMPLETED...", False),
        ("All tests passed:", False),
        ("这是一个 Python 项目。", False),
    ],
)
def test_auto_nudge_reply_classifier(reply, expected):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge(reply) is expected


@pytest.mark.asyncio
async def test_auto_nudge_recovers_into_real_tool_execution(agent_setup, tmp_path):
    from museai_acp.prompts import auto_nudge_message

    (tmp_path / "note.txt").write_text("alpha-payload\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(
        upstream,
        [
            "先查看 note.txt：",
            _tool_tag("read_file", path="note.txt"),
            "已完成，内容已确认。",
            "DONE",
        ],
    )

    response = await agent.prompt(
        session.session_id, [{"type": "text", "text": "inspect note.txt"}]
    )

    assert response.stop_reason == "end_turn"
    assert len(upstream.sent) == 4
    assert auto_nudge_message(1) in upstream.sent[1]
    assert "alpha-payload" in upstream.sent[2]
    assert "[HARNESS CHECK]" in upstream.sent[3]
    assert session.tool_steps == 1
    assert session.tool_rounds == 1
    assert session.tool_executions == 1
    assert "已完成" in _agent_text(client)
    assert "DONE" not in _agent_text(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("fragment", ["工作", "", "The current profile is:", "好的："])
async def test_auto_nudge_recovers_fragment_after_tool_result(agent_setup, tmp_path, fragment):
    (tmp_path / "profiles.yaml").write_text("current: fixture-profile\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag("list_files", path="."),
            fragment,
            _tool_tag("read_file", path="profiles.yaml"),
            "当前配置是 fixture-profile。",
            "DONE",
        ],
    )

    await agent.prompt(
        session.session_id, [{"type": "text", "text": "你看看当前配置。"}]
    )

    assert "profiles.yaml" in upstream.sent[1]
    assert "Auto-nudge attempt 1" in upstream.sent[2]
    assert "current: fixture-profile" in upstream.sent[3]
    assert "[HARNESS CHECK]" in upstream.sent[4]
    assert session.tool_executions == 2
    assert "当前配置是 fixture-profile。" in _agent_text(client)
    assert "DONE" not in _agent_text(client)


@pytest.mark.asyncio
async def test_auto_nudge_preserves_complete_short_answer_after_tool_result(agent_setup):
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(upstream, [_tool_tag("list_files", path="."), "正常。", "DONE"])

    await agent.prompt(session.session_id, [{"type": "text", "text": "核对目录。"}])

    assert len(upstream.sent) == 3
    assert "Auto-nudge" not in upstream.sent[2]
    assert "[HARNESS CHECK]" in upstream.sent[2]
    assert "正常。" in _agent_text(client)
    assert "DONE" not in _agent_text(client)


@pytest.mark.asyncio
async def test_auto_nudge_exhaustion_preserves_continue_hint(agent_setup):
    from museai_acp.prompts import auto_nudge_message

    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(
        upstream,
        ["先查看:", "I will check:", "Let me inspect:"],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert len(upstream.sent) == 3
    assert auto_nudge_message(1) in upstream.sent[1]
    assert auto_nudge_message(2) in upstream.sent[2]
    assert "send 'continue' to retry" in _agent_text(client)


@pytest.mark.asyncio
async def test_auto_nudge_disabled(agent_setup):
    agent, session, upstream, client = agent_setup
    agent._config.auto_nudge_limit = 0
    _install_scripted_upstream(upstream, ["先查看:"])

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert len(upstream.sent) == 1
    assert "send 'continue' to retry" in _agent_text(client)


@pytest.mark.asyncio
async def test_auto_nudge_skips_mock(agent_setup):
    agent, session, upstream, client = agent_setup
    upstream.name = "mock"
    _install_scripted_upstream(upstream, ["先查看:"])

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert len(upstream.sent) == 1
    assert "send 'continue' to retry" not in _agent_text(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply, expect_empty",
    [
        ("", True),
        ("这是一个 Python 项目。", False),
        ("你想先看哪个文件？", False),
        ("已完成：全部检查通过。", False),
        ("先查看 " + "x" * 260, False),
        ("先查看\n第二行\n第三行\n第四行", False),
    ],
)
async def test_auto_nudge_ignores_non_intentional_replies(agent_setup, reply, expect_empty):
    agent, session, upstream, client = agent_setup
    expects_probe = bool(reply.strip()) and "？" not in reply
    _install_scripted_upstream(upstream, [reply, "DONE"] if expects_probe else [reply])

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert len(upstream.sent) == (2 if expects_probe else 1)
    assert all("Auto-nudge" not in sent for sent in upstream.sent)
    if expects_probe:
        assert "[HARNESS CHECK]" in upstream.sent[1]
    text = _agent_text(client)
    assert "DONE" not in text
    if expect_empty:
        assert "(muse.ai returned an empty reply)" in text
    assert "send 'continue' to retry" not in text


@pytest.mark.asyncio
async def test_auto_nudge_resets_after_executed_tool(agent_setup, tmp_path):
    from museai_acp.prompts import auto_nudge_message

    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    agent, session, upstream, _ = agent_setup
    agent._config.auto_nudge_limit = 1
    _install_scripted_upstream(
        upstream,
        [
            "先查看:",
            _tool_tag("read_file", path="a.txt"),
            "接下来继续:",
            "All done.",
            "DONE",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert len(upstream.sent) == 5
    assert auto_nudge_message(1) in upstream.sent[1]
    assert auto_nudge_message(1) in upstream.sent[3]
    assert "[HARNESS CHECK]" in upstream.sent[4]
    assert not any(auto_nudge_message(2) in s for s in upstream.sent)


@pytest.mark.asyncio
async def test_auto_nudge_does_not_reset_after_denied_call(agent_setup, tmp_path):
    from museai_acp.prompts import auto_nudge_message
    from museai_acp.security import ApprovalMode

    target = tmp_path / "a.txt"
    target.write_text("before\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.auto_nudge_limit = 1
    session.approval = ApprovalMode.READ_ONLY
    _install_scripted_upstream(
        upstream,
        [
            "先查看:",
            _tool_tag("edit_file", path="a.txt", old_text="before", new_text="after"),
            "接下来继续:",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert len(upstream.sent) == 3
    assert auto_nudge_message(1) in upstream.sent[1]
    assert session.tool_executions == 0
    assert "send 'continue' to retry" in _agent_text(client)
    assert target.read_text(encoding="utf-8") == "before\n"


@pytest.mark.asyncio
async def test_auto_nudge_total_cap_survives_tool_resets(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.auto_nudge_limit = 4
    _install_scripted_upstream(
        upstream,
        ["先查看:", _tool_tag("read_file", path="a.txt")] * 4 + ["接下来继续:"],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    nudge_sends = [s for s in upstream.sent if "[HARNESS NOTICE] Auto-nudge attempt" in s]
    assert len(nudge_sends) == 4
    assert session.tool_executions == 4
    assert session.tool_rounds == 4
    assert session.tool_steps == 4
    assert "send 'continue' to retry" in _agent_text(client)


@pytest.mark.asyncio
async def test_auto_nudge_does_not_retry_without_tool_budget(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.max_tool_rounds = 1
    _install_scripted_upstream(
        upstream,
        [_tool_tag("read_file", path="a.txt"), "接下来继续:"],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert len(upstream.sent) == 2
    assert "send 'continue' to retry" in _agent_text(client)


@pytest.mark.asyncio
async def test_auto_nudge_respects_cancellation(agent_setup):
    from museai_acp.transport import Cancelled

    agent, session, upstream, _ = agent_setup
    _install_scripted_upstream(
        upstream,
        ["先查看:"],
        on_send=lambda *_args: session.cancel.set(),
    )

    with pytest.raises(Cancelled):
        await agent._run_local_turn(session, "go", session.cancel)

    assert len(upstream.sent) == 1


@pytest.mark.parametrize(
    "verb",
    [
        "reproduce", "reproducing",
        "inspect", "inspecting",
        "fix", "fixing",
        "read", "reading",
        "check", "checking",
        "run", "running",
        "start", "starting",
        "verify", "verifying",
        "edit", "editing",
        "look", "looking",
        "examine", "examining",
        "explore", "exploring",
        "search", "searching",
        "analyze", "analyzing",
        "locate", "locating",
        "trace", "tracing",
        "review", "reviewing",
        "investigate", "investigating",
        "debug", "debugging",
        "implement", "implementing",
    ],
)
def test_auto_nudge_english_action_forms(verb):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge(f"{verb.capitalize()} the relevant files.") is True
    assert _should_auto_nudge(f"The word '{verb}' appears in the documentation.") is False


@pytest.mark.parametrize(
    "verb",
    [
        "复现", "查看", "梳理", "检查", "修复", "定位", "阅读",
        "遍历", "排查", "验证", "补上", "新增", "添加", "运行",
        "执行", "分析", "确认", "核对", "审查", "重构",
    ],
)
def test_auto_nudge_chinese_action_forms(verb):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge(f"先{verb}相关内容。") is True
    assert _should_auto_nudge(f"我会{verb}相关内容。") is True
    assert _should_auto_nudge(f"文档中包含 {verb} 这个词。") is False


@pytest.mark.parametrize(
    "reply",
    [
        "Reproducing the failures first, then inspecting the code.",
        (
            "Fixing the two failures and adding the summary command"
            " - inspecting the code first."
        ),
        "Starting with the failing suite - reproducing the errors first.",
        "First reproduce the failures, then inspect the code.",
        "First, inspect the code, then run the tests.",
        "First I will reproduce the failures, then inspect the code.",
        "I will first reproduce the failures, then inspect the code.",
        "Next, inspect the relevant files.",
        "Now run the failing suite.",
        "I'll inspect the files.",
        "I’ll inspect the files.",
        "I'm inspecting the files.",
        "I am going to inspect the files.",
        "I'm going to inspect the files.",
        "Checking whether the failure is reproducible.",
        "I will check why the error is raised.",
        "先复现失败，然后检查代码。",
        "先复现失败，再检查代码。",
        "先 复现失败，然后 检查代码。",
        "我先查看工作区结构，再复现失败用例。",
        "首先检查测试，然后定位问题。",
        "接下来修复配置。",
        "现在运行测试。",
        "准备检查相关文件。",
        "先看看当前配置。",
        "我会看一下本机日志。",
    ],
)
def test_auto_nudge_observed_early_stops_and_sequencing(reply):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge(reply) is True


@pytest.mark.parametrize(
    "reply, expected",
    [
        (
            "The ACP tool tag isn't available in this session, "
            "so I'll work through the local filesystem tools instead.",
            True,
        ),
        (
            "The ACP tool tag is not available in this session, "
            "so I will work through the local filesystem tools instead.",
            True,
        ),
        (
            "The local tools are not available, "
            "so I'll work through the local filesystem tools instead.",
            True,
        ),
        (
            "The ACP tool tag isn't available in this session.",
            False,
        ),
        (
            "The ACP tool tag isn't available; should I inspect the files?",
            False,
        ),
        (
            "Done. The ACP tool tag isn't available, "
            "so I'll work through the local filesystem tools instead.",
            False,
        ),
    ],
)
def test_auto_nudge_tool_availability_recovery_is_bounded(reply, expected):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge(reply) is expected


@pytest.mark.parametrize(
    "reply",
    [
        "",
        " \n\t ",
        "Inspect " + "x" * 260,
        "Inspect files.\nSecond line.\nThird line.\nFourth line.",
        "Should I inspect the files?",
        "Inspect the files? Then run the tests.",
        "先检查吗？然后再决定。",
        "I fixed the bug and all tests pass.",
        "I fixed the bug; next I will inspect the logs.",
        "We have implemented the feature.",
        "The issue has been resolved.",
        "All tests are passing.",
        "All tests passed: inspecting the logs was unnecessary.",
        "Finished inspecting the code.",
        "Done:",
        "COMPLETED...",
        "已修复问题，接下来检查文档。",
        "修复完成，接下来检查文档。",
        "已完成：全部检查通过。",
        "全部通过…",
        "先检查的问题已修复。",
        "先运行的测试全部通过。",
        "This is a Python project.",
        "The answer is:",
        "42...",
        "Running tests is useful.",
        "Reading a file means accessing its contents.",
        "检查用于发现问题。",
        "运行测试可以帮助发现回归。",
        "The first item is parsed, then the second item is returned.",
        "先后顺序取决于配置。",
        "The word 'inspect' names an action.",
    ],
)
def test_auto_nudge_completion_question_and_fact_guards(reply):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge(reply) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        "先看本机 Clash Verge 的配置位置和当前 profile。",
        "Reproducing the failures first, then inspecting the code.",
        (
            "Fixing the two failures and adding the summary command"
            " - inspecting the code first."
        ),
        "Starting with the failing suite - reproducing the errors first.",
        (
            "The ACP tool tag isn't available in this session, "
            "so I'll work through the local filesystem tools instead."
        ),
    ],
)
async def test_auto_nudge_observed_early_stop_executes_real_tool(
    agent_setup, tmp_path, reply,
):
    from museai_acp.prompts import auto_nudge_message

    (tmp_path / "round2.txt").write_text("round-two-proof\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(
        upstream,
        [
            reply,
            _tool_tag("read_file", path="round2.txt"),
            "I checked the file. Done.",
            "DONE",
        ],
    )

    response = await agent.prompt(
        session.session_id,
        [{"type": "text", "text": "Inspect round2.txt."}],
    )

    assert response.stop_reason == "end_turn"
    assert len(upstream.sent) == 4
    assert auto_nudge_message(1) in upstream.sent[1]
    assert "round-two-proof" in upstream.sent[2]
    assert "[HARNESS CHECK]" in upstream.sent[3]
    assert session.tool_steps == 1
    assert session.tool_rounds == 1
    assert session.tool_executions == 1
    assert "I checked the file. Done." in _agent_text(client)
    assert "DONE" not in _agent_text(client)
    assert "send 'continue' to retry" not in _agent_text(client)
    assert "<muse_tool" not in _agent_text(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        "I fixed the bug; next I will inspect the logs.",
        "Inspect the files? Then run the tests.",
        "Running tests is useful.",
        "看来配置已经生效。",
        "我看过本机配置。",
        "先看一下配置吗？",
        "The answer is:",
        "已修复问题，接下来检查文档。",
    ],
)
async def test_auto_nudge_round2_guards_do_not_send_retry(agent_setup, reply):
    agent, session, upstream, client = agent_setup
    expects_probe = not reply.endswith("？")
    _install_scripted_upstream(upstream, [reply, "DONE"] if expects_probe else [reply])

    await agent.prompt(
        session.session_id,
        [{"type": "text", "text": "Continue the task."}],
    )

    assert len(upstream.sent) == (2 if expects_probe else 1)
    assert all("Auto-nudge" not in sent for sent in upstream.sent)
    assert session.tool_steps == 0
    assert session.tool_executions == 0
    assert "DONE" not in _agent_text(client)
    assert "send 'continue' to retry" not in _agent_text(client)


@pytest.mark.parametrize("approval_mode", ["ask", "read_only", "auto"])
def test_local_prompt_asserts_available_tools_and_first_call(approval_mode):
    from museai_acp.prompts import (
        APPROVAL_NOTES,
        CLOUD_MUSE_PROMPT,
        build_system_prompt,
    )

    local = build_system_prompt(
        "local_coding", approval_mode, "D:/workspace", platform_hint="Windows",
    )

    assert "you DO have these local and task-control adapter tools available right now:" in local
    for name in ("list_files", "search_files", "read_file", "edit_file", "run_shell"):
        assert name in local
    assert "not through a native\nfunction-calling menu" in local
    assert "begin local\nwork with a <muse_tool> call in your first response" in local
    assert "Answer ordinary\nquestions directly when no local tool is needed." in local
    assert "Availability does\nnot override the current approval policy" in local
    assert APPROVAL_NOTES[approval_mode] in local
    assert local.isascii()

    cloud = build_system_prompt("cloud_muse", approval_mode, "D:/workspace")
    assert cloud == CLOUD_MUSE_PROMPT
    assert "you DO have these local and task-control adapter tools available right now:" not in cloud


def test_local_prompt_source_remains_ascii():
    import museai_acp.prompts as prompts

    assert Path(prompts.__file__).read_text(encoding="utf-8").isascii()


@pytest.mark.asyncio
async def test_tool_round_budget_stops_before_extra_execution(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.max_tool_rounds = 2
    _install_scripted_upstream(
        upstream,
        [_tool_tag("read_file", path="a.txt")] * 3,
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert session.tool_rounds == 2
    assert session.tool_steps == 2
    assert "tool-round budget of 2" in _agent_text(client)


@pytest.mark.asyncio
async def test_tool_round_budget_allows_final_summary(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.max_tool_rounds = 1
    _install_scripted_upstream(
        upstream,
        [_tool_tag("read_file", path="a.txt"), "All checks complete."],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    text = _agent_text(client)
    assert "All checks complete." in text
    assert "tool-round budget" not in text


@pytest.mark.asyncio
async def test_tool_step_budget_preserves_whole_batch_stop(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.max_tool_steps = 2
    agent._config.max_calls_per_round = 12
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag("read_file", path="a.txt"),
            _tool_tag("read_file", path="a.txt") + _tool_tag("read_file", path="b.txt"),
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert session.tool_steps == 1
    assert session.tool_rounds == 1
    assert "tool-call budget of 2" in _agent_text(client)


@pytest.mark.asyncio
async def test_per_round_call_cap_truncates_and_informs_model(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("alpha-1\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta-2\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("gamma-3\n", encoding="utf-8")
    agent, session, upstream, _ = agent_setup
    agent._config.max_calls_per_round = 2
    _install_scripted_upstream(
        upstream,
        [
            "".join([
                _tool_tag("read_file", path="a.txt"),
                _tool_tag("read_file", path="b.txt"),
                _tool_tag("read_file", path="c.txt"),
            ]),
            "Done.",
            "DONE",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert session.tool_steps == 2
    assert session.tool_rounds == 1
    next_msg = upstream.sent[1]
    assert "alpha-1" in next_msg and "beta-2" in next_msg and "gamma-3" not in next_msg
    assert "[ERROR]" in next_msg
    assert "1 remaining calls were truncated" in next_msg
    assert "Continue" in next_msg


@pytest.mark.asyncio
async def test_call_cap_applies_before_total_step_check(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("c\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.max_calls_per_round = 2
    agent._config.max_tool_steps = 2
    _install_scripted_upstream(
        upstream,
        [
            "".join([
                _tool_tag("read_file", path="a.txt"),
                _tool_tag("read_file", path="b.txt"),
                _tool_tag("read_file", path="c.txt"),
            ]),
            "Done.",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert session.tool_steps == 2
    assert session.tool_rounds == 1
    assert "tool-call budget" not in _agent_text(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_rounds, max_steps, expect_wrapup",
    [
        (3, 11, True),
        (4, 7, True),
        (4, 8, False),
    ],
)
async def test_budget_wrapup_thresholds(agent_setup, tmp_path, max_rounds, max_steps, expect_wrapup):
    from museai_acp.prompts import budget_wrapup_message

    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    agent, session, upstream, _ = agent_setup
    agent._config.max_tool_rounds = max_rounds
    agent._config.max_tool_steps = max_steps
    _install_scripted_upstream(
        upstream,
        [_tool_tag("read_file", path="a.txt"), "Done.", "DONE"],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    expected = budget_wrapup_message(max_rounds - 1, max_steps - 1)
    if expect_wrapup:
        assert expected in upstream.sent[1]
    else:
        assert expected not in upstream.sent[1]
        assert "[HARNESS NOTICE]" not in upstream.sent[1]


@pytest.mark.asyncio
async def test_tool_budgets_reset_between_prompts(agent_setup, tmp_path):
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    agent._config.max_tool_rounds = 1
    agent._config.max_tool_steps = 1
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag("read_file", path="a.txt"),
            "Turn 1 done.",
            _tool_tag("read_file", path="a.txt"),
            "Turn 2 done.",
        ],
    )

    r1 = await agent.prompt(session.session_id, [{"type": "text", "text": "p1"}])
    assert r1.stop_reason == "end_turn"
    assert session.tool_rounds == 1 and session.tool_steps == 1

    r2 = await agent.prompt(session.session_id, [{"type": "text", "text": "p2"}])
    assert r2.stop_reason == "end_turn"
    assert session.tool_rounds == 1 and session.tool_steps == 1

    text = _agent_text(client)
    assert "Turn 1 done." in text and "Turn 2 done." in text
    assert "budget" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_name", ["ask", "read_only"])
async def test_search_files_runs_without_permission(agent_setup, tmp_path, approval_name):
    import acp

    from museai_acp.security import ApprovalMode

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "target.py").write_text("def needle_fn():\n    return 42\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    session.approval = ApprovalMode.parse(approval_name)
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag("search_files", pattern="needle_fn"),
            "Found it.",
            "DONE",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "find needle_fn"}])

    assert client.permission_requests == []
    assert "target.py" in upstream.sent[1]
    assert "needle_fn" in upstream.sent[1]
    starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
    assert len(starts) == 1
    assert starts[0].kind == "search"
    assert starts[0].name == "search_files"


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_name", ["ask", "read_only"])
@pytest.mark.parametrize("trust_search", [False, True])
async def test_search_files_cannot_escape_workspace(
    agent_setup, tmp_path, monkeypatch, approval_name, trust_search
):
    from museai_acp import acp_server
    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode

    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret-token\n", encoding="utf-8")

    agent, session, _, client = agent_setup
    session.cwd = str(workspace)
    session.approval = ApprovalMode.parse(approval_name)
    if trust_search:
        session.trusted.add("search_files")

    dispatched = False

    def fail_dispatch(*args, **kwargs):
        nonlocal dispatched
        dispatched = True
        raise AssertionError("dispatch_tool must not be called")

    monkeypatch.setattr(acp_server, "dispatch_tool", fail_dispatch)
    call = ToolCall("search_files", {"pattern": "secret-token", "path": "../outside.txt"}, "")

    allowed, _ = await agent._gate(session, call, "call-1", "search")
    assert not allowed
    assert not client.permission_requests

    result = await agent._execute_one(session, call)
    assert result.startswith("[ERROR]")
    assert not client.permission_requests
    assert not dispatched


@pytest.mark.asyncio
async def test_unknown_tool_hint_lists_five_tools(agent_setup):
    from museai_acp.parser import ToolCall
    from museai_acp.tools import TOOL_NAMES

    agent, session, _, _ = agent_setup
    allowed, reason = await agent._gate(
        session, ToolCall("unknown_tool", {}, ""), "call-1", "other"
    )
    assert not allowed
    for name in TOOL_NAMES:
        assert name in reason


@pytest.mark.asyncio
async def test_multi_hunk_edit_permission_preview_and_final_diff(agent_setup, tmp_path):
    import acp

    target = tmp_path / "multi.txt"
    target.write_text("alpha\nmiddle\nomega\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag(
                "edit_file",
                path="multi.txt",
                edits=[
                    {"old_text": "alpha", "new_text": "ALPHA"},
                    {"old_text": "omega", "new_text": "OMEGA"},
                ],
            ),
            "Edited.",
            "DONE",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "edit multi.txt"}])

    assert len(client.permission_requests) == 1
    preview = client.permission_requests[0]["tool_call"].content
    assert len(preview) == 2
    assert [item.old_text for item in preview] == ["alpha", "omega"]
    assert [item.new_text for item in preview] == ["ALPHA", "OMEGA"]
    assert all(item.type == "diff" and item.path == "multi.txt" for item in preview)
    assert target.read_text(encoding="utf-8") == "ALPHA\nmiddle\nOMEGA\n"

    completed = next(
        u for u in client.updates
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "completed"
    )
    assert len(completed.content) == 1
    diff_block = completed.content[0]
    assert diff_block.type == "diff"
    assert diff_block.old_text == "alpha\nmiddle\nomega\n"
    assert diff_block.new_text == "ALPHA\nmiddle\nOMEGA\n"


@pytest.mark.asyncio
async def test_multi_hunk_edit_failure_is_atomic_through_acp(agent_setup, tmp_path):
    import acp

    target = tmp_path / "atomic.txt"
    original = b"alpha\nmiddle\nomega\n"
    target.write_bytes(original)
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag(
                "edit_file",
                path="atomic.txt",
                edits=[
                    {"old_text": "alpha", "new_text": "ALPHA"},
                    {"old_text": "missing", "new_text": "X"},
                ],
            ),
            "Failed.",
            "DONE",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "edit atomic.txt"}])

    failed = [
        u for u in client.updates
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "failed"
    ]
    assert failed
    assert target.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_edits", [[], ["bad"], [{"old_text": "a"}]])
async def test_edit_preview_handles_invalid_edits(agent_setup, tmp_path, bad_edits):
    import acp

    from museai_acp.parser import ToolCall

    target = tmp_path / "file.txt"
    target.write_text("a\nb\n", encoding="utf-8")
    agent, session, _, client = agent_setup

    result = await agent._execute_one(
        session, ToolCall("edit_file", {"path": "file.txt", "edits": bad_edits}, "")
    )

    assert result.startswith("[ERROR]")
    assert target.read_text(encoding="utf-8") == "a\nb\n"
    preview = client.permission_requests[0]["tool_call"].content
    assert isinstance(preview[0], acp.schema.ContentToolCallContent)


@pytest.mark.asyncio
async def test_edit_completion_preserves_empty_after_metadata(agent_setup, tmp_path):
    import acp

    from museai_acp.parser import ToolCall

    target = tmp_path / "clear.txt"
    target.write_text("line1\nline2\n", encoding="utf-8")
    agent, session, _, client = agent_setup

    result = await agent._execute_one(
        session,
        ToolCall(
            "edit_file",
            {"path": "clear.txt", "old_text": "", "new_text": "", "overwrite": True},
            "",
        ),
    )

    assert result.startswith("[OK]")
    assert target.read_text(encoding="utf-8") == ""
    completed = next(
        u for u in client.updates
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "completed"
    )
    diff_block = completed.content[0]
    assert diff_block.old_text == "line1\nline2\n"
    assert diff_block.new_text == ""


@pytest.mark.asyncio
async def test_edit_completion_falls_back_without_metadata(agent_setup, monkeypatch):
    import acp

    from museai_acp import acp_server
    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode
    from museai_acp.tools import ToolResult

    agent, session, _, client = agent_setup
    session.approval = ApprovalMode.AUTO

    def fake_dispatch(*args, **kwargs):
        return ToolResult(
            ok=True,
            output="updated f.txt (+1 -1 lines)",
            diff="--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-old\n+new\n",
            meta={},
        )

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)

    result = await agent._execute_one(
        session,
        ToolCall("edit_file", {"path": "f.txt", "old_text": "old", "new_text": "new"}, ""),
    )

    assert result.startswith("[OK]")
    completed = next(
        u for u in client.updates
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "completed"
    )
    diff_block = completed.content[0]
    assert diff_block.old_text == "old"
    assert diff_block.new_text == "new"


@pytest.mark.asyncio
async def test_shell_streaming_progress_arrives_before_dispatch_returns(agent_setup, monkeypatch):
    import acp

    from museai_acp import acp_server
    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode
    from museai_acp.tools import ToolResult

    agent, session, _, client = agent_setup
    session.approval = ApprovalMode.AUTO
    arrived = threading.Event()
    original_update = client.session_update

    async def tracking_update(**kwargs):
        update = kwargs["update"]
        await original_update(**kwargs)
        if (
            isinstance(update, acp.schema.ToolCallProgress)
            and update.status == "in_progress"
            and update.content
            and update.content[0].content.text == "chunk-1"
        ):
            arrived.set()

    client.session_update = tracking_update

    def fake_dispatch(cwd, name, arguments, *, config, cancel_event, on_output=None):
        assert on_output is not None
        on_output("chunk-1")
        assert arrived.wait(2), "streaming progress did not arrive before dispatch returned"
        return ToolResult(ok=True, output="done")

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)
    result = await agent._execute_one(
        session, ToolCall("run_shell", {"command": "echo hi"}, "")
    )
    assert result == "[OK] done"


@pytest.mark.asyncio
@pytest.mark.parametrize("ok", [True, False])
async def test_shell_progress_is_drained_before_terminal_update(agent_setup, monkeypatch, ok):
    import acp

    from museai_acp import acp_server
    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode
    from museai_acp.tools import ToolResult

    agent, session, _, client = agent_setup
    session.approval = ApprovalMode.AUTO
    progress_started = asyncio.Event()
    release_progress = asyncio.Event()

    async def blocking_update(**kwargs):
        update = kwargs["update"]
        if (
            isinstance(update, acp.schema.ToolCallProgress)
            and update.status == "in_progress"
            and update.content
        ):
            progress_started.set()
            await release_progress.wait()
        client.updates.append(update)

    client.session_update = blocking_update

    def fake_dispatch(cwd, name, arguments, *, config, cancel_event, on_output=None):
        assert on_output is not None
        on_output("first-snapshot")
        return ToolResult(ok=ok, output="final")

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)
    task = asyncio.create_task(
        agent._execute_one(session, ToolCall("run_shell", {"command": "echo hi"}, ""))
    )

    await asyncio.wait_for(progress_started.wait(), 2)
    await asyncio.sleep(0.05)
    expected_terminal = "completed" if ok else "failed"
    assert not task.done()
    assert not any(
        isinstance(u, acp.schema.ToolCallProgress) and u.status == expected_terminal
        for u in client.updates
    )

    release_progress.set()
    await asyncio.wait_for(task, 2)

    progress_idx = next(
        i for i, u in enumerate(client.updates)
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "in_progress" and u.content
    )
    terminal_idx = next(
        i for i, u in enumerate(client.updates)
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == expected_terminal
    )
    assert progress_idx < terminal_idx
    assert client.updates[progress_idx].content[0].content.text == "first-snapshot"


@pytest.mark.asyncio
async def test_shell_progress_cancellation_drains_before_failed(agent_setup, monkeypatch):
    import acp

    from museai_acp import acp_server
    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode
    from museai_acp.tools import ToolResult

    agent, session, _, client = agent_setup
    session.approval = ApprovalMode.AUTO
    progress_started = asyncio.Event()
    release_progress = asyncio.Event()

    async def blocking_update(**kwargs):
        update = kwargs["update"]
        if (
            isinstance(update, acp.schema.ToolCallProgress)
            and update.status == "in_progress"
            and update.content
        ):
            progress_started.set()
            await release_progress.wait()
        client.updates.append(update)

    client.session_update = blocking_update

    def fake_dispatch(cwd, name, arguments, *, config, cancel_event, on_output=None):
        assert on_output is not None
        on_output("partial-before-cancel")
        assert cancel_event.wait(2)
        return ToolResult(ok=False, output="command was cancelled")

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)
    task = asyncio.create_task(
        agent._execute_one(session, ToolCall("run_shell", {"command": "sleep 10"}, ""))
    )

    await asyncio.wait_for(progress_started.wait(), 2)
    session.cancel.set()
    await asyncio.sleep(0.05)
    assert not task.done()
    assert not any(
        isinstance(u, acp.schema.ToolCallProgress) and u.status == "failed"
        for u in client.updates
    )

    release_progress.set()
    result = await asyncio.wait_for(task, 2)
    assert "cancelled" in result

    progress_idx = next(
        i for i, u in enumerate(client.updates)
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "in_progress" and u.content
    )
    failed_idx = next(
        i for i, u in enumerate(client.updates)
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "failed"
    )
    assert progress_idx < failed_idx


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, arguments",
    [
        ("read_file", {"path": "a.txt"}),
        ("search_files", {"pattern": "x"}),
    ],
)
async def test_non_shell_dispatch_receives_no_output_callback(
    agent_setup, monkeypatch, name, arguments
):
    from museai_acp import acp_server
    from museai_acp.parser import ToolCall
    from museai_acp.tools import ToolResult

    agent, session, _, _ = agent_setup
    seen = []

    def fake_dispatch(cwd, tool_name, tool_args, *, config, cancel_event, on_output=None):
        seen.append(on_output)
        return ToolResult(ok=True, output="ok")

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)
    result = await agent._execute_one(session, ToolCall(name, arguments, ""))

    assert result == "[OK] ok"
    assert seen == [None]


@pytest.mark.asyncio
async def test_real_shell_streams_progress(agent_setup, tmp_path):
    import acp

    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode

    (tmp_path / "stream_demo.py").write_text(
        "import time\n"
        "print('tick-1', flush=True)\n"
        "time.sleep(0.5)\n"
        "print('tick-2', flush=True)\n",
        encoding="utf-8",
    )
    agent, session, _, client = agent_setup
    session.approval = ApprovalMode.AUTO

    result = await agent._execute_one(
        session,
        ToolCall("run_shell", {"command": f'"{sys.executable}" stream_demo.py'}, ""),
    )

    assert result.startswith("[OK]")
    assert "tick-1" in result and "tick-2" in result
    progress_indices = [
        i for i, u in enumerate(client.updates)
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "in_progress" and u.content
    ]
    assert progress_indices
    assert any("tick-1" in client.updates[i].content[0].content.text for i in progress_indices)
    terminal_idx = next(
        i for i, u in enumerate(client.updates)
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "completed"
    )
    assert max(progress_indices) < terminal_idx


@pytest.mark.asyncio
async def test_loop_breaker_triggers_on_third_identical_failure(agent_setup):
    from museai_acp.parser import ToolCall
    from museai_acp.prompts import loop_breaker_note

    agent, session, _, _ = agent_setup
    call = ToolCall("read_file", {"path": "missing.txt"}, "")

    results = await agent._execute_calls(session, [call] * 4)

    assert len(results) == 4
    assert "[HARNESS NOTICE]" not in results[0]
    assert "[HARNESS NOTICE]" not in results[1]
    assert loop_breaker_note("read_file", 3) in results[2]
    assert loop_breaker_note("read_file", 4) in results[3]


@pytest.mark.asyncio
async def test_loop_breaker_canonicalizes_argument_key_order(agent_setup):
    from museai_acp.parser import ToolCall
    from museai_acp.prompts import loop_breaker_note

    agent, session, _, _ = agent_setup
    calls = [
        ToolCall("read_file", {"path": "missing.txt", "start_line": 1}, ""),
        ToolCall("read_file", {"start_line": 1, "path": "missing.txt"}, ""),
        ToolCall("read_file", {"path": "missing.txt", "start_line": 1}, ""),
    ]

    results = await agent._execute_calls(session, calls)

    assert "[HARNESS NOTICE]" not in results[0]
    assert "[HARNESS NOTICE]" not in results[1]
    assert loop_breaker_note("read_file", 3) in results[2]


@pytest.mark.asyncio
async def test_loop_breaker_resets_after_success(agent_setup, tmp_path):
    from museai_acp.parser import ToolCall

    (tmp_path / "ok.txt").write_text("ok\n", encoding="utf-8")
    agent, session, _, _ = agent_setup
    fail_call = ToolCall("read_file", {"path": "missing.txt"}, "")
    ok_call = ToolCall("read_file", {"path": "ok.txt"}, "")

    results = await agent._execute_calls(
        session, [fail_call, fail_call, ok_call, fail_call, fail_call]
    )

    assert all("[HARNESS NOTICE]" not in res for res in results)


@pytest.mark.asyncio
async def test_loop_breaker_resets_after_different_call(agent_setup):
    from museai_acp.parser import ToolCall

    agent, session, _, _ = agent_setup
    call_a = ToolCall("read_file", {"path": "missing_a.txt"}, "")
    call_b = ToolCall("read_file", {"path": "missing_b.txt"}, "")

    results = await agent._execute_calls(
        session, [call_a, call_a, call_b, call_a, call_a]
    )

    assert all("[HARNESS NOTICE]" not in res for res in results)


@pytest.mark.asyncio
async def test_identical_calls_in_one_batch_collapse_before_loop_breaker(agent_setup):
    """Same call repeated in one batch is deduplicated (muse.ai restates commentary),
    so it runs once; repeated failures across rounds are still caught by the loop
    breaker (see the cross-round test below)."""
    from museai_acp.prompts import loop_breaker_note

    agent, session, upstream, _ = agent_setup
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag("read_file", path="missing.txt") * 3,
            "Stopped retrying.",
            "DONE",
        ],
    )

    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])

    assert upstream.sent[1].count("[ERROR]") == 1
    assert loop_breaker_note("read_file", 3) not in upstream.sent[1]


@pytest.mark.asyncio
async def test_loop_breaker_tracks_failures_across_rounds_and_resets_next_turn(agent_setup):
    agent, session, upstream, _ = agent_setup
    missing = _tool_tag("read_file", path="missing.txt")
    _install_scripted_upstream(
        upstream,
        [missing, missing, missing, "Done.", "DONE", missing, "Done.", "DONE"],
    )

    prompt = [{"type": "text", "text": "Read a file."}]
    await agent.prompt(session.session_id, prompt)
    await agent.prompt(session.session_id, prompt)

    assert "[HARNESS NOTICE]" not in upstream.sent[1]
    assert "[HARNESS NOTICE]" not in upstream.sent[2]
    assert "[HARNESS NOTICE]" in upstream.sent[3]
    assert "[HARNESS NOTICE]" not in upstream.sent[6]


@pytest.mark.asyncio
async def test_status_reports_version_and_configured_limits(agent_setup):
    from museai_acp import __version__

    agent, session, upstream, client = agent_setup

    async def fake_status():
        return SimpleNamespace(authenticated=True, detail="ok", vm_id=None)

    upstream.status = fake_status
    agent._config.max_tool_rounds = 15
    agent._config.max_tool_steps = 45
    agent._config.shell_timeout_sec = 90
    session.tool_rounds = 7
    session.tool_steps = 19
    session.tool_executions = 11

    direct = await agent._status_text(session)
    assert f"- version: `{__version__}`" in direct
    assert "- limits: rounds=15, steps=45, shell_timeout=90s" in direct
    assert "used" not in direct.lower()

    await agent.prompt(session.session_id, [{"type": "text", "text": "/status"}])
    text = _agent_text(client)
    assert f"- version: `{__version__}`" in text
    assert "- limits: rounds=15, steps=45, shell_timeout=90s" in text


def test_status_limits_over_jsonrpc(client_factory, workdir):
    from museai_acp import __version__

    client = client_factory(
        env={
            "MUSEAI_MAX_TOOL_ROUNDS": "17",
            "MUSEAI_MAX_TOOL_STEPS": "53",
            "MUSEAI_SHELL_TIMEOUT_SEC": "75",
        }
    )
    client.initialize()
    session = client.new_session(str(workdir))
    session_id = session["result"]["sessionId"]
    client.drain_notifications(timeout=1.0)

    client.prompt(session_id, "/status", timeout=60)
    text = collect_text(client.drain_notifications(timeout=1.5))

    assert f"- version: `{__version__}`" in text
    assert "- limits: rounds=17, steps=53, shell_timeout=75s" in text


@pytest.mark.asyncio
async def test_help_lists_local_tools(agent_setup):
    from museai_acp.tools import TOOL_NAMES

    agent, session, _, client = agent_setup

    await agent.prompt(session.session_id, [{"type": "text", "text": "/help"}])
    text = _agent_text(client)

    assert "local adapter tools" in text
    assert "five local tools" not in text
    assert "four local tools" not in text
    assert "/shells" in text
    for tool in TOOL_NAMES:
        assert f"- `{tool}`:" in text
    assert "overwrite=true" in text


@pytest.mark.asyncio
async def test_slash_commands_are_consistently_english(agent_setup):
    import re

    from museai_acp.acp_server import SLASH_COMMANDS

    agent, session, upstream, client = agent_setup
    agent._store.enabled = True

    async def fake_status():
        return SimpleNamespace(authenticated=True, detail="ok", vm_id=None)

    upstream.status = fake_status
    for _name, description in SLASH_COMMANDS:
        assert re.search(r"[\u4e00-\u9fff]", description) is None, description

    for cmd in ("/status", "/shells", "/memory", "/memory reload", "/sessions", "/clear", "/help"):
        before = len(client.updates)
        await agent.prompt(session.session_id, [{"type": "text", "text": cmd}])
        chunk_text = "".join(
            u.content.text for u in client.updates[before:]
            if hasattr(u, "content") and hasattr(u.content, "text")
        )
        assert re.search(r"[\u4e00-\u9fff]", chunk_text) is None, (cmd, chunk_text)
        if cmd == "/status":
            assert "- background shells: none" in chunk_text
        elif cmd == "/shells":
            assert "Background shells: none" in chunk_text
        elif cmd == "/memory":
            assert "Loaded project instructions:" in chunk_text
        elif cmd == "/memory reload":
            assert "Project instructions (reloaded; applied on next message):" in chunk_text
        elif cmd == "/sessions":
            assert "Recently saved sessions in this directory:" in chunk_text
        elif cmd == "/clear":
            assert "Context and plan cleared; switched to a fresh thread." in chunk_text

# --------------------------------------------------------------------------- #
# Round 3: cancellation lifecycle hardening
# --------------------------------------------------------------------------- #


def _assert_cancelled_tool_terminal(client, tool_call_id, response, session) -> int:
    updates = [
        u for u in client.updates
        if getattr(u, "tool_call_id", None) == tool_call_id
    ]
    terminal_indices = [
        i for i, u in enumerate(updates)
        if u.status in {"completed", "failed"}
    ]

    assert len(terminal_indices) == 1
    terminal_index = terminal_indices[0]
    terminal = updates[terminal_index]

    assert terminal.status == "failed"
    assert terminal_index == len(updates) - 1
    assert "Cancelled by user." in terminal.content[0].content.text
    assert terminal.raw_output["ok"] is False
    assert response.stop_reason == "cancelled"
    assert session.busy is False
    return terminal_index


def _is_pid_alive(pid: int) -> bool:
    import ctypes
    import os

    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x100000, False, pid)
        if not handle:
            return False
        try:
            return k32.WaitForSingleObject(handle, 0) == 0x102
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_mode", ["session_cancel", "task_cancel"])
async def test_cancel_streaming_shell_emits_one_terminal_and_returns_cancelled(
    agent_setup, tmp_path, monkeypatch, cancel_mode
):
    import acp

    from museai_acp import tools
    from museai_acp.security import ApprovalMode

    pid_file = tmp_path / "child.pid"
    script = tmp_path / "stream_loop.py"
    script.write_text(
        "import os, pathlib, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "for i in range(200):\n"
        "    print(f'tick-{i}', flush=True)\n"
        "    time.sleep(0.1)\n",
        encoding="utf-8",
    )

    spawned_procs = []
    real_popen = tools.subprocess.Popen

    def spy_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned_procs.append(proc)
        return proc

    reader_threads = []
    real_thread = tools.threading.Thread

    def spy_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        target = kwargs.get("target")
        if target is not None and getattr(target, "__name__", "") == "read_stream":
            reader_threads.append(t)
        return t

    monkeypatch.setattr(tools.subprocess, "Popen", spy_popen)
    monkeypatch.setattr(tools.threading, "Thread", spy_thread)

    agent, session, upstream, client = agent_setup
    session.approval = ApprovalMode.AUTO
    _install_scripted_upstream(
        upstream,
        [
            _tool_tag("run_shell", command=f'"{sys.executable}" -u "{script}"'),
            "Should not reach second round.",
        ],
    )

    in_progress_with_content = asyncio.Event()
    original_update = client.session_update

    async def watching_update(**kwargs):
        update = kwargs["update"]
        await original_update(**kwargs)
        if (
            isinstance(update, acp.schema.ToolCallProgress)
            and update.status == "in_progress"
            and update.content
            and update.content[0].content.text
        ):
            in_progress_with_content.set()

    client.session_update = watching_update

    prompt_task = asyncio.create_task(
        agent.prompt(session.session_id, [{"type": "text", "text": "stream"}])
    )
    await asyncio.wait_for(in_progress_with_content.wait(), 10)

    if cancel_mode == "session_cancel":
        await agent.cancel(session.session_id)
    else:
        prompt_task.cancel()

    response = await asyncio.wait_for(prompt_task, 10)

    starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
    assert len(starts) == 1
    tool_call_id = starts[0].tool_call_id

    terminal_index = _assert_cancelled_tool_terminal(client, tool_call_id, response, session)
    tool_updates = [
        u for u in client.updates
        if getattr(u, "tool_call_id", None) == tool_call_id
    ]
    progress_indices = [
        i for i, u in enumerate(tool_updates)
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "in_progress"
    ]
    assert progress_indices and max(progress_indices) < terminal_index

    assert spawned_procs
    assert all(p.poll() is not None for p in spawned_procs)
    recorded_pids = {p.pid for p in spawned_procs}
    assert pid_file.exists()
    recorded_pids.add(int(pid_file.read_text(encoding="utf-8").strip()))
    assert all(not _is_pid_alive(pid) for pid in recorded_pids)

    assert len(reader_threads) == 2
    assert all(not t.is_alive() for t in reader_threads)


@pytest.mark.asyncio
async def test_cancelled_dispatch_drains_progress_before_terminal(agent_setup, monkeypatch):
    import acp

    from museai_acp import acp_server
    from museai_acp.security import ApprovalMode
    from museai_acp.transport import Cancelled

    agent, session, upstream, client = agent_setup
    session.approval = ApprovalMode.AUTO
    _install_scripted_upstream(
        upstream,
        [_tool_tag("run_shell", command="echo hi")],
    )

    progress_started = asyncio.Event()
    release_progress = asyncio.Event()
    worker_finally_ran = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def blocking_update(**kwargs):
        update = kwargs["update"]
        if (
            isinstance(update, acp.schema.ToolCallProgress)
            and update.status == "in_progress"
            and update.content
        ):
            progress_started.set()
            await release_progress.wait()
        client.updates.append(update)

    client.session_update = blocking_update

    def fake_dispatch(cwd, name, arguments, *, config, cancel_event, on_output=None):
        assert on_output is not None
        on_output("partial-snapshot")
        try:
            assert cancel_event.wait(5)
            raise Cancelled()
        finally:
            loop.call_soon_threadsafe(worker_finally_ran.set)

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)

    prompt_task = asyncio.create_task(
        agent.prompt(session.session_id, [{"type": "text", "text": "go"}])
    )
    await asyncio.wait_for(progress_started.wait(), 5)
    await agent.cancel(session.session_id)
    await asyncio.wait_for(worker_finally_ran.wait(), 5)
    await asyncio.sleep(0.02)

    assert not prompt_task.done()
    assert not any(
        getattr(u, "status", None) in {"completed", "failed"}
        for u in client.updates
    )

    release_progress.set()
    response = await asyncio.wait_for(prompt_task, 5)

    starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
    assert len(starts) == 1
    _assert_cancelled_tool_terminal(client, starts[0].tool_call_id, response, session)
    assert worker_finally_ran.is_set()


@pytest.mark.asyncio
async def test_task_cancel_waits_for_worker_and_progress_cleanup(agent_setup, monkeypatch):
    import acp

    from museai_acp import acp_server
    from museai_acp.security import ApprovalMode
    from museai_acp.tools import ToolResult

    agent, session, upstream, client = agent_setup
    session.approval = ApprovalMode.AUTO
    _install_scripted_upstream(
        upstream,
        [_tool_tag("run_shell", command="echo slow")],
    )

    dispatch_started = asyncio.Event()
    cancel_seen = asyncio.Event()
    release_worker = threading.Event()
    loop = asyncio.get_running_loop()

    def fake_dispatch(cwd, name, arguments, *, config, cancel_event, on_output=None):
        assert on_output is not None
        loop.call_soon_threadsafe(dispatch_started.set)
        assert cancel_event.wait(5)
        on_output("worker-cancelling")
        loop.call_soon_threadsafe(cancel_seen.set)
        assert release_worker.wait(5)
        return ToolResult(ok=False, output="worker aborted", meta={"cancelled": True})

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)

    prompt_task = asyncio.create_task(
        agent.prompt(session.session_id, [{"type": "text", "text": "go"}])
    )
    await asyncio.wait_for(dispatch_started.wait(), 5)

    prompt_task.cancel()
    await asyncio.wait_for(cancel_seen.wait(), 5)
    prompt_task.cancel()
    await asyncio.sleep(0.02)

    assert not prompt_task.done()
    tool_task = next(
        (t for t in asyncio.all_tasks() if t.get_name() == f"tool-{session.session_id}"),
        None,
    )
    assert tool_task is not None and not tool_task.done()

    release_worker.set()
    response = await asyncio.wait_for(prompt_task, 5)

    assert tool_task.done()
    starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
    assert len(starts) == 1
    _assert_cancelled_tool_terminal(client, starts[0].tool_call_id, response, session)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_mode", ["session_cancel", "task_cancel", "domain_cancel"])
async def test_cancel_non_shell_tool_emits_one_terminal(agent_setup, monkeypatch, cancel_mode):
    import acp

    from museai_acp import acp_server
    from museai_acp.tools import ToolResult
    from museai_acp.transport import Cancelled

    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(
        upstream,
        [_tool_tag("read_file", path="a.txt")],
    )

    dispatch_started = asyncio.Event()
    cancel_reached = threading.Event()
    worker_exited = threading.Event()
    seen_on_output = []
    loop = asyncio.get_running_loop()

    def fake_dispatch(cwd, name, arguments, *, config, cancel_event, on_output=None):
        seen_on_output.append(on_output)
        loop.call_soon_threadsafe(dispatch_started.set)
        try:
            if cancel_event.wait(5):
                cancel_reached.set()
            if cancel_mode == "domain_cancel":
                raise Cancelled()
            return ToolResult(ok=True, output="file contents")
        finally:
            worker_exited.set()

    monkeypatch.setattr(acp_server, "dispatch_tool", fake_dispatch)

    prompt_task = asyncio.create_task(
        agent.prompt(session.session_id, [{"type": "text", "text": "read"}])
    )
    await asyncio.wait_for(dispatch_started.wait(), 5)

    if cancel_mode == "task_cancel":
        prompt_task.cancel()
    else:
        await agent.cancel(session.session_id)

    response = await asyncio.wait_for(prompt_task, 5)

    assert seen_on_output == [None]
    assert cancel_reached.is_set()
    assert worker_exited.is_set()
    starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
    assert len(starts) == 1
    _assert_cancelled_tool_terminal(client, starts[0].tool_call_id, response, session)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_mode", ["session_cancel", "task_cancel"])
async def test_cancel_between_rounds_returns_cancelled_without_extra_tool(
    agent_setup, tmp_path, cancel_mode
):
    import acp

    from museai_acp.transport import Cancelled, ReplyChunk, SendResult

    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    second_send_started = asyncio.Event()
    call_count = 0

    async def scripted_send(tid, text, *, on_chunk, cancel):
        nonlocal call_count
        call_count += 1
        upstream.sent.append(text)
        if call_count == 1:
            reply = _tool_tag("read_file", path="a.txt")
            on_chunk(ReplyChunk(reply))
            return SendResult(reply, tid)
        second_send_started.set()
        await cancel.wait()
        raise Cancelled()

    upstream.send = scripted_send

    prompt_task = asyncio.create_task(
        agent.prompt(session.session_id, [{"type": "text", "text": "read a.txt"}])
    )
    await asyncio.wait_for(second_send_started.wait(), 5)

    if cancel_mode == "session_cancel":
        await agent.cancel(session.session_id)
    else:
        prompt_task.cancel()

    response = await asyncio.wait_for(prompt_task, 5)

    starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
    assert len(starts) == 1
    first_id = starts[0].tool_call_id
    first_terminals = [
        u for u in client.updates
        if getattr(u, "tool_call_id", None) == first_id
        and u.status in {"completed", "failed"}
    ]
    assert len(first_terminals) == 1
    assert first_terminals[0].status == "completed"
    assert response.stop_reason == "cancelled"
    assert session.busy is False


@pytest.mark.asyncio
async def test_prompt_after_cancel_starts_with_fresh_turn_state(agent_setup, tmp_path):
    from museai_acp.transport import Cancelled, ReplyChunk, SendResult

    (tmp_path / "a.txt").write_text("fresh-payload\n", encoding="utf-8")
    agent, session, upstream, _ = agent_setup
    first_send_started = asyncio.Event()
    seen_cancels = []

    async def send_turn1(tid, text, *, on_chunk, cancel):
        seen_cancels.append((cancel, cancel.is_set()))
        first_send_started.set()
        await cancel.wait()
        raise Cancelled()

    upstream.send = send_turn1
    turn1_task = asyncio.create_task(
        agent.prompt(session.session_id, [{"type": "text", "text": "turn 1"}])
    )
    await asyncio.wait_for(first_send_started.wait(), 5)
    old_cancel = session.cancel
    await agent.cancel(session.session_id)
    r1 = await asyncio.wait_for(turn1_task, 5)
    assert r1.stop_reason == "cancelled"
    assert old_cancel.is_set()
    assert session.busy is False

    async def send_turn2(tid, text, *, on_chunk, cancel):
        seen_cancels.append((cancel, cancel.is_set()))
        reply = "DONE" if "[HARNESS CHECK]" in text else "Fresh turn done."
        on_chunk(ReplyChunk(reply))
        return SendResult(reply, tid)

    upstream.send = send_turn2
    r2 = await agent.prompt(session.session_id, [{"type": "text", "text": "turn 2"}])

    assert r2.stop_reason == "end_turn"
    assert session.busy is False
    assert session.cancel is not old_cancel
    assert not session.cancel.is_set()
    assert seen_cancels[1] == (session.cancel, False)

@pytest.mark.parametrize("policy, tool, expected, asks", [
    ("ask", "echo", "completed", False),
    ("ask", "write", "completed", True),
    ("read_only", "write", "failed", False),
])
def test_mcp_bridge_over_acp_stdio(workdir, policy, tool, expected, asks):
    fixtures = Path(__file__).parent / "fixtures"
    trace = workdir / "upstream.txt"
    client = AcpClient(
        [sys.executable, str(fixtures / "scripted_mcp_agent.py")], cwd=workdir,
        env={"MCP_TRACE": str(trace), "MCP_TEST_TOOL": tool,
             "MUSEAI_APPROVAL_MODE": policy, "MUSEAI_WARM_POOL_SIZE": "0"},
    )
    try:
        capabilities = client.initialize()["result"]["agentCapabilities"]["mcpCapabilities"]
        assert capabilities == {"http": True, "sse": True}
        response = client.request("session/new", {
            "cwd": str(workdir), "mcpServers": [{"name": "fake", "command": sys.executable,
                "args": [str(fixtures / "fake_mcp_server.py")], "env": []}],
        })
        assert "error" not in response, response
        sid = response["result"]["sessionId"]
        result = client.prompt(sid, "Use the client tool")
        assert result["result"]["stopReason"] == "end_turn"
        notices = client.drain_notifications(timeout=0.2)
        updates = [n["params"]["update"] for n in notices if n.get("method") == "session/update"]
        starts = [u for u in updates if u.get("sessionUpdate") == "tool_call"]
        assert len(starts) == 1
        terminals = [u for u in updates if u.get("status") in {"completed", "failed"}]
        assert len(terminals) == 1 and terminals[0]["status"] == expected
        assert bool(client.permission_requests) is asks
        sent = trace.read_text(encoding="utf-8")
        assert "## MCP tools from the client" in sent
        assert "mcp__fake__echo" in sent and "required" in sent
        assert ("[OK]" if expected == "completed" else "[ERROR]") in sent
        if expected == "completed":
            assert "mcp-payload" in terminals[0]["rawOutput"]["output"]
        assert "Finished from MCP results." in collect_text(notices)
        client.prompt(sid, "/status")
        assert "MCP `fake`: connected" in collect_text(client.drain_notifications(timeout=0.2))
        assert "error" not in client.request("session/close", {"sessionId": sid})
    finally:
        assert client.close(timeout=15) == 0, client.stderr_tail()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_mode", ["session_cancel", "task_cancel"])
async def test_mcp_cancel_emits_one_terminal(agent_setup, cancel_mode):
    import acp

    from museai_acp.mcp_hub import McpHub
    from test_mcp_hub import server

    agent, session, upstream, client = agent_setup
    session.mcp_hub = McpHub(cwd=session.cwd)
    await session.mcp_hub.connect([server()])
    _install_scripted_upstream(upstream, [_tool_tag("mcp__fake__slow")])
    prompt = asyncio.create_task(agent.prompt(session.session_id, [{"type": "text", "text": "go"}]))
    try:
        for _ in range(100):
            if any(getattr(u, "status", None) == "in_progress" for u in client.updates):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("MCP call did not start")
        if cancel_mode == "task_cancel":
            prompt.cancel()
        else:
            await agent.cancel(session.session_id)
        response = await asyncio.wait_for(prompt, 5)
        starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
        assert len(starts) == 1
        _assert_cancelled_tool_terminal(client, starts[0].tool_call_id, response, session)
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_mcp_trust_and_policy_precedence(agent_setup):
    from museai_acp.mcp_hub import McpHub
    from museai_acp.parser import ToolCall
    from museai_acp.security import ApprovalMode
    from test_mcp_hub import server

    agent, session, _, client = agent_setup
    session.mcp_hub = McpHub(cwd=session.cwd)
    await session.mcp_hub.connect([server()])
    write = ToolCall("mcp__fake__write", {}, "{}")
    try:
        assert (await agent._gate(session, write, "first", "other"))[0]
        assert write.name in session.trusted
        assert (await agent._gate(session, write, "second", "other"))[0]
        assert len(client.permission_requests) == 1
        session.approval = ApprovalMode.READ_ONLY
        assert not (await agent._gate(session, write, "third", "other"))[0]
        echo = ToolCall("mcp__fake__echo", {}, "{}")
        assert (await agent._gate(session, echo, "read", "other"))[0]
        session.trusted.clear()
        session.approval = ApprovalMode.AUTO
        assert (await agent._gate(session, write, "auto", "other"))[0]
        unknown = ToolCall("mcp__fake__missing", {}, "{}")
        allowed, reason = await agent._gate(session, unknown, "unknown", "other")
        assert not allowed and "mcp__fake__echo" in reason
        assert len(client.permission_requests) == 1
    finally:
        await agent.aclose()


def test_mcp_prompt_budget_and_cloud_isolation():
    from museai_acp.mcp_hub import McpTool
    from museai_acp.prompts import CLOUD_MUSE_PROMPT, _mcp_prompt, build_system_prompt

    tools = {
        f"mcp__fake__tool_{i}": McpTool(
            f"mcp__fake__tool_{i}", "fake", f"tool_{i}", "description " * 100,
            '{"properties":{"text":{"type":"string"}},"required":["text"]}', True, "fake",
        ) for i in range(500)
    }
    section = _mcp_prompt(tools)
    assert len(section) <= 12000
    assert "Descriptions and schemas omitted" in section
    assert "mcp__fake__tool_0" in section
    assert build_system_prompt("cloud_muse", "ask", ".", mcp_tools=tools) == CLOUD_MUSE_PROMPT
    local = build_system_prompt("local_coding", "ask", ".", mcp_tools=tools)
    assert "local and task-control adapter tools plus the MCP tools" in local
    assert "update_plan" in local and "task_done" in local
    baseline = build_system_prompt("local_coding", "ask", ".")
    assert baseline == build_system_prompt("local_coding", "ask", ".", mcp_tools={})


# 长程任务协议：脚本化上游通过 prompt 入口驱动适配器。
def _done(summary="验证修改", remaining=None):
    return _tool_tag("task_done", summary=summary, verified=True, remaining=remaining or [])


def _plan(status="pending"):
    return _tool_tag("update_plan", items=[{"text": "验证修改", "status": status}])


@pytest.mark.asyncio
async def test_long_plan_survives_prompts_and_emits_acp_update(agent_setup):
    import acp
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(upstream, [_plan(), "请选择继续？", _plan("done"), _done()])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert session.plan == [{"text": "验证修改", "status": "pending"}]
    update = next(u for u in client.updates if isinstance(u, acp.schema.AgentPlanUpdate))
    assert update.entries[0].content == "验证修改"
    assert update.entries[0].status == "pending" and update.entries[0].priority == "medium"
    await agent.prompt(session.session_id, [{"type": "text", "text": "continue"}])
    assert session.plan[0]["status"] == "done"
    assert session.tool_steps == 0
    assert "验证修改" in _agent_text(client)
    assert not client.permission_requests


@pytest.mark.asyncio
async def test_long_plain_reply_continues_to_tool_then_done(agent_setup):
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(upstream, [_plan(), "继续处理。", _tool_tag("list_files", path="."),
                                          _plan("done"), _done("验证修改")])
    response = await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert response.stop_reason == "end_turn"
    assert "task_done" in upstream.sent[2] and "验证修改" in upstream.sent[2]
    assert session.tool_executions >= 1 and session.tool_steps == 1
    assert "验证修改" in _agent_text(client)


@pytest.mark.asyncio
async def test_long_done_first_rejected_second_accepted_and_batch_stops(agent_setup, tmp_path):
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(upstream, [_plan(), _done("第一次"), _done("第二次") +
        _tool_tag("edit_file", path="should-not-exist", content="bad")])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert "[ERROR]" in upstream.sent[2] and "验证修改" in upstream.sent[2]
    assert "第一次" not in _agent_text(client) and "第二次" in _agent_text(client)
    assert not (tmp_path / "should-not-exist").exists()
    assert session.tool_steps == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["继续吗？", "Which option?", "请确认所选方案。"])
async def test_long_question_waits_for_user(agent_setup, question):
    agent, session, upstream, _ = agent_setup
    _install_scripted_upstream(upstream, [_plan(), question])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert len(upstream.sent) == 2


@pytest.mark.asyncio
async def test_long_idle_limit(agent_setup):
    agent, session, upstream, client = agent_setup
    agent._config.max_idle_continues = 2
    _install_scripted_upstream(upstream, [_plan(), "验证修改", "验证修改", "验证修改"])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert len(upstream.sent) == 4
    assert "send 'continue' to retry" in _agent_text(client)


@pytest.mark.asyncio
async def test_long_35_rounds_checkpoint_and_refresh_mcp(agent_setup):
    from museai_acp.mcp_hub import McpHub
    from test_mcp_hub import server
    agent, session, upstream, client = agent_setup
    agent._config.checkpoint_rounds = 5
    agent._config.protocol_refresh_rounds = 5
    session.mcp_hub = McpHub(cwd=session.cwd)
    await session.mcp_hub.connect([server()])
    try:
        _install_scripted_upstream(upstream, [_tool_tag("list_files", path=".")] * 35 + [_done()])
        await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
        assert session.tool_rounds == 35 and session.tool_steps == 35
        assert "Checkpoint" not in upstream.sent[4]
        assert "Checkpoint" in upstream.sent[5] and "update_plan" in upstream.sent[5]
        assert "Protocol refresh" in upstream.sent[5] and "mcp__fake__echo" in upstream.sent[5]
        assert upstream.sent[5].count("[HARNESS NOTICE]") == 1
        assert "验证修改" in _agent_text(client)
    finally:
        await session.mcp_hub.aclose()


@pytest.mark.asyncio
async def test_long_cancel_during_continuation_wait(agent_setup):
    import acp

    from museai_acp.transport import Cancelled, ReplyChunk, SendResult
    agent, session, upstream, client = agent_setup
    waiting = asyncio.Event()
    async def send(tid, text, *, on_chunk, cancel):
        upstream.sent.append(text)
        if len(upstream.sent) == 3:
            waiting.set()
            await cancel.wait()
            raise Cancelled()
        reply = _plan() + _tool_tag("list_files", path=".") if len(upstream.sent) == 1 else "继续处理。"
        on_chunk(ReplyChunk(reply))
        return SendResult(reply, tid)
    upstream.send = send
    task = asyncio.create_task(agent.prompt(session.session_id, [{"type": "text", "text": "开始"}]))
    await asyncio.wait_for(waiting.wait(), 5)
    await agent.cancel(session.session_id)
    response = await asyncio.wait_for(task, 5)
    assert response.stop_reason == "cancelled"
    starts = [u for u in client.updates if isinstance(u, acp.schema.ToolCallStart)]
    terminals = [u for u in client.updates if isinstance(u, acp.schema.ToolCallProgress)
                 and u.status in {"completed", "failed"}]
    assert len(starts) == len(terminals) == 1
    assert starts[0].tool_call_id == terminals[0].tool_call_id


@pytest.mark.asyncio
async def test_long_cloud_does_not_execute_internal_tools_or_continue(agent_setup):
    import acp
    agent, session, upstream, client = agent_setup
    session.mode = "cloud_muse"
    _install_scripted_upstream(upstream, [_plan() + _done()])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert len(upstream.sent) == 1 and not session.plan
    assert not any(isinstance(u, acp.schema.AgentPlanUpdate) for u in client.updates)


@pytest.mark.parametrize("policy", ["ask", "read_only", "auto"])
def test_long_protocol_over_acp_stdio(tmp_path, policy):
    trace = tmp_path / "trace.jsonl"
    fixtures = Path(__file__).parent / "fixtures"
    replies = [_plan(), "继续处理。", _tool_tag("list_files", path="."), "继续吗？",
               _plan("done"), _done("全部验证完成")]
    client = AcpClient([sys.executable, str(fixtures / "long_task_agent.py")], cwd=tmp_path,
                       env={"LONG_TASK_TRACE": str(trace), "LONG_TASK_REPLIES": json.dumps(replies),
                            "MUSEAI_APPROVAL_MODE": policy, "MUSEAI_WARM_POOL_SIZE": "0"})
    try:
        client.initialize()
        sid = client.new_session(str(tmp_path))["result"]["sessionId"]
        assert client.prompt(sid, "开始")["result"]["stopReason"] == "end_turn"
        first = client.drain_notifications()
        plans = [n["params"]["update"] for n in first if session_update_kind(n) == "plan"]
        assert plans[0]["entries"] == [{"content": "验证修改", "status": "pending", "priority": "medium"}]
        assert client.prompt(sid, "continue")["result"]["stopReason"] == "end_turn"
        second = client.drain_notifications()
        assert "全部验证完成" in collect_text(second)
        sent = [json.loads(line) for line in trace.read_text("utf-8").splitlines()]
        assert "task_done" in sent[2] and "验证修改" in sent[2]
        assert not client.permission_requests
    finally:
        client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args", [
    ("update_plan", {"items": [{"text": "step", "status": []}]}),
    ("update_plan", {"items": [{"status": "done"}]}),
    ("update_plan", {"items": "bad"}),
    ("task_done", {"summary": "done", "verified": "true", "remaining": []}),
    ("task_done", {"summary": "done", "verified": False, "remaining": [1]}),
])
async def test_long_invalid_internal_arguments_return_error(agent_setup, tool, args):
    from museai_acp.parser import ToolCall
    agent, session, _, client = agent_setup
    result = await agent._execute_one(session, ToolCall(tool, args, "{}"))
    assert result.startswith("[ERROR]")
    assert not session.plan and not session.task_completed and not client.permission_requests


def test_long_protocol_refresh_is_bounded_and_can_be_disabled():
    from museai_acp.prompts import progress_notice
    names = [f"mcp__fake__tool_{i}" for i in range(500)]
    text = progress_notice([{"text": "x" * 5000, "status": "pending"}], names, refresh=True)
    assert len(text) < 1500 and "additional tools omitted" in text
    assert "update_plan" in text and "task_done" in text


def test_long_config_environment(monkeypatch):
    from museai_acp.config import load_config
    for key, value in {"MAX_TOOL_ROUNDS": 240, "MAX_TOOL_STEPS": 800,
                       "MAX_IDLE_CONTINUES": 5, "CHECKPOINT_ROUNDS": 0,
                       "PROTOCOL_REFRESH_ROUNDS": 0}.items():
        monkeypatch.setenv("MUSEAI_" + key, str(value))
    config = load_config()
    assert config.max_tool_rounds == 240 and config.max_tool_steps == 800
    assert config.max_idle_continues == 5
    assert config.checkpoint_rounds == config.protocol_refresh_rounds == 0



def test_long_cancel_over_acp_stdio(tmp_path):
    import time

    trace = tmp_path / "cancel-trace.jsonl"
    fixture = Path(__file__).parent / "fixtures" / "long_task_agent.py"
    replies = [_plan() + _tool_tag("list_files", path="."), "继续处理。", "WAIT_FOR_CANCEL"]
    client = AcpClient([sys.executable, str(fixture)], cwd=tmp_path,
                       env={"LONG_TASK_TRACE": str(trace), "LONG_TASK_REPLIES": json.dumps(replies),
                            "MUSEAI_WARM_POOL_SIZE": "0"})
    response = []
    errors = []
    def prompt():
        try:
            response.append(client.prompt(sid, "开始"))
        except Exception as exc:
            errors.append(exc)
    worker = threading.Thread(target=prompt, daemon=True)
    try:
        client.initialize()
        sid = client.new_session(str(tmp_path))["result"]["sessionId"]
        worker.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if trace.exists() and len(trace.read_text("utf-8").splitlines()) == 3:
                break
            time.sleep(0.02)
        else:
            pytest.fail("未进入续推等待状态")
        client.notify("session/cancel", {"sessionId": sid})
        worker.join(5)
        assert not worker.is_alive() and not errors
        assert response[0]["result"]["stopReason"] == "cancelled"
        updates = [n["params"]["update"] for n in client.drain_notifications()
                   if session_update_kind(n) in {"tool_call", "tool_call_update"}]
        starts = [u["toolCallId"] for u in updates if u["sessionUpdate"] == "tool_call"]
        terminals = [u["toolCallId"] for u in updates if u.get("status") in {"completed", "failed"}]
        assert starts == terminals and len(starts) == 1
    finally:
        client.close()
        if worker.ident:
            worker.join(5)


@pytest.mark.asyncio
async def test_long_progress_resets_idle_and_remaining_is_reported(agent_setup):
    agent, session, upstream, client = agent_setup
    agent._config.max_idle_continues = 2
    _install_scripted_upstream(upstream, [
        _plan(), "继续处理。", "继续处理。", _plan(), "继续处理。", "继续处理。",
        _tool_tag("list_files", path="."), "继续处理。", "继续处理。",
        _done("需要后续验证", remaining=["验证修改"]),
    ])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert sum("Continuation:" in sent for sent in upstream.sent) == 6
    assert "send 'continue' to retry" not in _agent_text(client)
    assert "需要后续验证" in _agent_text(client) and "- 验证修改" in _agent_text(client)
    assert session.tool_steps == 1


@pytest.mark.asyncio
async def test_long_periodic_notices_disabled(agent_setup):
    agent, session, upstream, _ = agent_setup
    agent._config.checkpoint_rounds = agent._config.protocol_refresh_rounds = 0
    _install_scripted_upstream(upstream, [_tool_tag("list_files", path=".")] * 21 + [_done()])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始"}])
    assert not any("Checkpoint:" in sent or "Protocol refresh:" in sent for sent in upstream.sent[1:])


@pytest.mark.asyncio
async def test_no_plan_complete_answer_after_read_ends_turn(agent_setup, tmp_path):
    (tmp_path / "note.txt").write_text("alpha-payload", encoding="utf-8")
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(upstream, [
        _tool_tag("read_file", path="note.txt"), "文件内容是 alpha-payload。", "DONE",
    ])
    response = await agent.prompt(session.session_id, [{"type": "text", "text": "读取文件并回答内容"}])
    assert response.stop_reason == "end_turn"
    assert len(upstream.sent) == 3
    assert "alpha-payload" in upstream.sent[1]
    assert "[HARNESS CHECK]" in upstream.sent[2]
    assert "文件内容是 alpha-payload。" in _agent_text(client)
    assert "DONE" not in _agent_text(client)
    assert "stopped without a complete answer" not in _agent_text(client)
    assert not session.plan and session.tool_executions == 1


@pytest.mark.asyncio
async def test_old_plan_does_not_continue_unrelated_plain_question(agent_setup):
    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(upstream, [_plan(), "请选择继续？", "二加二等于四。", "DONE"])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始任务"}])
    assert len(upstream.sent) == 2
    assert session.plan == [{"text": "验证修改", "status": "pending"}]
    response = await agent.prompt(session.session_id, [{"type": "text", "text": "二加二等于几"}])
    assert response.stop_reason == "end_turn"
    assert len(upstream.sent) == 4 and session.tool_rounds == session.tool_executions == 0
    assert "[HARNESS CHECK]" in upstream.sent[3]
    assert "二加二等于四。" in _agent_text(client)
    assert "DONE" not in _agent_text(client)
    assert "stopped without a complete answer" not in _agent_text(client)


@pytest.mark.asyncio
async def test_empty_update_plan_clears_plan_and_notifies_client(agent_setup):
    import acp

    agent, session, upstream, client = agent_setup
    _install_scripted_upstream(upstream, [
        _plan(), "请选择继续？", _tool_tag("update_plan", items=[]), "已清除旧计划。", "DONE",
    ])
    await agent.prompt(session.session_id, [{"type": "text", "text": "开始任务"}])
    assert session.plan
    response = await agent.prompt(session.session_id, [{"type": "text", "text": "清除旧计划"}])
    updates = [u for u in client.updates if isinstance(u, acp.schema.AgentPlanUpdate)]
    assert response.stop_reason == "end_turn" and len(upstream.sent) == 5
    assert not session.plan
    assert len(updates) == 2 and updates[0].entries and updates[1].entries == []
    assert "Plan updated; 0 item(s) remaining" in upstream.sent[3]
    assert "[HARNESS CHECK]" in upstream.sent[4]
    assert "DONE" not in _agent_text(client)
    assert "stopped without a complete answer" not in _agent_text(client)


def test_session_new_meta_over_stdio_redacts_secrets_and_exposes_ref(tmp_path):
    trace = tmp_path / "meta-trace.jsonl"
    fixture = Path(__file__).parent / "fixtures" / "long_task_agent.py"
    client = AcpClient(
        [sys.executable, str(fixture)],
        cwd=tmp_path,
        env={
            "LONG_TASK_TRACE": str(trace),
            "LONG_TASK_REPLIES": json.dumps(["Ready?"]),
            "MUSEAI_WARM_POOL_SIZE": "0",
            "MUSEAI_LOG_LEVEL": "DEBUG",
        },
    )
    try:
        client.initialize()
        response = client.request(
            "session/new",
            {
                "cwd": str(tmp_path),
                "mcpServers": [],
                "_meta": {"sessionId": 214, "authToken": "top-secret-value"},
            },
        )
        assert "error" not in response, response
        sid = response["result"]["sessionId"]
        assert client.prompt(sid, "hello")["result"]["stopReason"] == "end_turn"
        sent = json.loads(trace.read_text(encoding="utf-8").splitlines()[0])
        assert "- Client session reference: sessionId=214\n" in sent
        assert "top-secret-value" not in sent
    finally:
        assert client.close() == 0

    stderr = "\n".join(client.stderr_lines)
    assert "session/new metadata:" in stderr
    assert "top-secret-value" not in stderr
    assert "***" in stderr


@pytest.mark.parametrize(
    ("verb", "counterexample"),
    [
        ("读", "读这本书很有收获。"),
        ("读取", "读取配置需要 UTF-8 编码。"),
        ("看看", "看看文档可以了解详情。"),
        ("制定", "制定测试计划有助于减少回归。"),
        ("编写", "编写单元测试可以提高可靠性。"),
        ("写", "写配置需要注意格式规范。"),
        ("实现", "实现这个功能并不复杂。"),
        ("开始", "开始阶段耗时相对较长。"),
        ("动手", "动手实践能加深理解。"),
    ],
)
def test_auto_nudge_new_chinese_verbs_and_counterexamples(verb, counterexample):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge("先读规格和测试，制定计划再实现。") is True
    assert _should_auto_nudge(f"先{verb}相关文件。") is True
    assert _should_auto_nudge(f"我会{verb}相关文件。") is True
    assert _should_auto_nudge(counterexample) is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("DONE", True),
        ("done", True),
        ("Done.", True),
        ("DONE。", True),
        ("`DONE`", True),
        ("  `done.` \n", True),
        ("DONE. extra", False),
        ("I am done.", False),
        ("not done", False),
        ("", False),
    ],
)
def test_completion_probe_done_parser_and_message(raw, expected):
    from museai_acp.acp_server import _is_completion_probe_done
    from museai_acp.prompts import completion_probe_message

    assert _is_completion_probe_done(raw) is expected
    prompt = completion_probe_message()
    assert prompt.isascii()
    assert prompt.startswith("[HARNESS CHECK]")
    assert "<muse_tool>" in prompt and "DONE" in prompt


@pytest.mark.asyncio
async def test_send_upstream_buffer_output_mode(agent_setup):
    from museai_acp.transport import Cancelled, ReplyChunk, SendResult

    agent, session, upstream, client = agent_setup
    session.applied_mode = session.mode
    session.applied_approval = session.approval

    async def stream_send(tid, text, *, on_chunk, cancel):
        upstream.sent.append(text)
        on_chunk(ReplyChunk("Buffered "))
        on_chunk(ReplyChunk("DONE"))
        return SendResult("Buffered DONE", tid)

    upstream.send = stream_send
    reply, calls, plain = await agent._send_upstream(
        session, "probe", session.cancel,
        parse_tools=True, buffer_output=True, record_history=False,
    )
    assert reply == "Buffered DONE"
    assert calls == []
    assert plain == "Buffered DONE"
    assert client.updates == []
    assert session.turn_visible == ""
    assert session.history == []
    assert session.thread_chars == len("probe") + len("Buffered DONE")

    session.cancel.set()
    with pytest.raises(Cancelled):
        await agent._send_upstream(
            session, "probe2", session.cancel,
            parse_tools=True, buffer_output=True, record_history=False,
        )


@pytest.mark.asyncio
async def test_completion_probe_boundary_conditions(agent_setup):
    agent, session, upstream, client = agent_setup

    long_reply = "说明内容" * 160
    assert len("".join(long_reply.split())) > 600
    _install_scripted_upstream(upstream, [long_reply])
    await agent.prompt(session.session_id, [{"type": "text", "text": "go"}])
    assert len(upstream.sent) == 1

    upstream.sent.clear()
    agent._config.completion_probe_limit = 0
    _install_scripted_upstream(upstream, ["短答复。"])
    await agent.prompt(session.session_id, [{"type": "text", "text": "go2"}])
    assert len(upstream.sent) == 1

    upstream.sent.clear()
    agent._config.completion_probe_limit = 2
    upstream.name = "mock"
    _install_scripted_upstream(upstream, ["短答复。"])
    await agent.prompt(session.session_id, [{"type": "text", "text": "go3"}])
    assert len(upstream.sent) == 1

    upstream.sent.clear()
    upstream.name = "stub"
    session.history.clear()
    session.transcript.clear()
    before_chars = session.thread_chars
    _install_scripted_upstream(upstream, ["结果是 42。", "DONE"])
    await agent.prompt(session.session_id, [{"type": "text", "text": "问题"}])
    assert len(upstream.sent) == 2
    assert len(session.history) == 2
    assert all("DONE" not in item["content"] for item in session.history)
    assert all("DONE" not in item["text"] for item in session.transcript)
    assert all("HARNESS CHECK" not in item["text"] for item in session.transcript)
    assert "DONE" not in _agent_text(client)
    assert session.thread_chars > before_chars + len(upstream.sent[0]) + len("结果是 42。")


def test_completion_probe_e2e_short_intention_recovers_to_tool(tmp_path):
    from museai_acp.acp_server import _should_auto_nudge

    assert _should_auto_nudge("好的，明白，马上处理。") is False
    (tmp_path / "spec.txt").write_text("spec-payload\n", encoding="utf-8")
    trace = tmp_path / "probe-tool-trace.jsonl"
    fixture = Path(__file__).parent / "fixtures" / "long_task_agent.py"
    replies = [
        "好的，明白，马上处理。",
        "马上读取。" + _tool_tag("read_file", path="spec.txt"),
        "规格已确认。",
        "DONE",
    ]
    client = AcpClient(
        [sys.executable, str(fixture)],
        cwd=tmp_path,
        env={
            "LONG_TASK_TRACE": str(trace),
            "LONG_TASK_REPLIES": json.dumps(replies),
            "MUSEAI_WARM_POOL_SIZE": "0",
            "MUSEAI_APPROVAL_MODE": "auto",
        },
    )
    try:
        client.initialize()
        sid = client.new_session(str(tmp_path))["result"]["sessionId"]
        resp = client.prompt(sid, "请按照 spec.txt 实现")
        assert resp["result"]["stopReason"] == "end_turn"
        notices = client.drain_notifications(timeout=0.3)
        text = collect_text(notices)
        assert "好的，明白，马上处理。" in text
        assert "马上读取。" in text
        assert "规格已确认。" in text
        assert "DONE" not in text
        assert "<muse_tool" not in text
        sent = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        assert len(sent) == 4
        assert "[HARNESS CHECK]" in sent[1]
        assert "spec-payload" in sent[2]
        assert "[HARNESS CHECK]" in sent[3]
    finally:
        assert client.close() == 0

    stored = json.loads((tmp_path / "state" / f"{sid}.json").read_text(encoding="utf-8"))
    assert all("DONE" not in entry["text"] for entry in stored["transcript"])
    assert all("[HARNESS CHECK]" not in entry["text"] for entry in stored["transcript"])


def test_completion_probe_e2e_plain_qa_ends_cleanly_on_done(tmp_path):
    trace = tmp_path / "probe-qa-trace.jsonl"
    fixture = Path(__file__).parent / "fixtures" / "long_task_agent.py"
    client = AcpClient(
        [sys.executable, str(fixture)],
        cwd=tmp_path,
        env={
            "LONG_TASK_TRACE": str(trace),
            "LONG_TASK_REPLIES": json.dumps(["二加二等于四。", "`Done`."]),
            "MUSEAI_WARM_POOL_SIZE": "0",
        },
    )
    try:
        client.initialize()
        sid = client.new_session(str(tmp_path))["result"]["sessionId"]
        resp = client.prompt(sid, "二加二等于几？")
        assert resp["result"]["stopReason"] == "end_turn"
        text = collect_text(client.drain_notifications(timeout=0.3))
        assert "二加二等于四。" in text
        assert "Done" not in text and "DONE" not in text
        sent = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        assert len(sent) == 2
        assert "[HARNESS CHECK]" in sent[1]
    finally:
        assert client.close() == 0

    stored = json.loads((tmp_path / "state" / f"{sid}.json").read_text(encoding="utf-8"))
    assert all("Done" not in entry["text"] and "DONE" not in entry["text"] for entry in stored["transcript"])
    assert all("[HARNESS CHECK]" not in entry["text"] for entry in stored["transcript"])


def test_completion_probe_e2e_enforces_limit(tmp_path):
    trace = tmp_path / "probe-limit-trace.jsonl"
    fixture = Path(__file__).parent / "fixtures" / "long_task_agent.py"
    client = AcpClient(
        [sys.executable, str(fixture)],
        cwd=tmp_path,
        env={
            "LONG_TASK_TRACE": str(trace),
            "LONG_TASK_REPLIES": json.dumps(["第一段说明。", "第二段补充。", "第三段补充。"]),
            "MUSEAI_WARM_POOL_SIZE": "0",
        },
    )
    try:
        client.initialize()
        sid = client.new_session(str(tmp_path))["result"]["sessionId"]
        resp = client.prompt(sid, "说明一下")
        assert resp["result"]["stopReason"] == "end_turn"
        text = collect_text(client.drain_notifications(timeout=0.3))
        assert "第一段说明。" in text and "第二段补充。" in text and "第三段补充。" in text
        assert "stopped without a complete answer" not in text
        sent = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        assert len(sent) == 3
        assert "[HARNESS CHECK]" in sent[1] and "[HARNESS CHECK]" in sent[2]
    finally:
        assert client.close() == 0


def test_completion_probe_e2e_cancel_during_probe(tmp_path):
    import time

    trace = tmp_path / "probe-cancel-trace.jsonl"
    fixture = Path(__file__).parent / "fixtures" / "long_task_agent.py"
    client = AcpClient(
        [sys.executable, str(fixture)],
        cwd=tmp_path,
        env={
            "LONG_TASK_TRACE": str(trace),
            "LONG_TASK_REPLIES": json.dumps(["好的，明白。", "WAIT_FOR_CANCEL"]),
            "MUSEAI_WARM_POOL_SIZE": "0",
        },
    )
    response = []
    errors = []

    def run_prompt():
        try:
            response.append(client.prompt(sid, "开始处理"))
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_prompt, daemon=True)
    try:
        client.initialize()
        sid = client.new_session(str(tmp_path))["result"]["sessionId"]
        worker.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if trace.exists() and len(trace.read_text(encoding="utf-8").splitlines()) == 2:
                break
            time.sleep(0.02)
        else:
            pytest.fail("未进入完成确认探针等待状态")
        client.notify("session/cancel", {"sessionId": sid})
        worker.join(5)
        assert not worker.is_alive() and not errors
        assert response[0]["result"]["stopReason"] == "cancelled"
        text = collect_text(client.drain_notifications(timeout=0.3))
        assert text == "好的，明白。"
    finally:
        client.close()
        if worker.ident:
            worker.join(5)

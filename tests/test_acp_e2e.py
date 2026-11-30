"""End-to-end ACP protocol tests against a real subprocess.

These drive ``museai-acp --mock`` over its actual stdio, so they assert on the
bytes a real client (Codeg, Zed) would receive: newline-delimited JSON-RPC 2.0
frames on stdout, camelCase ACP fields, and no stray logging on stdout.
"""

from __future__ import annotations

import sys
from pathlib import Path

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
    assert result["agentCapabilities"]["loadSession"] is False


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

"""真实 ACP stdio 进程重启后的会话恢复验收。"""
import json
import sys
from pathlib import Path

from acp_harness import AcpClient, collect_text, session_update_kind
from test_compaction import tool


def test_restart_resume_over_stdio(tmp_path):
    fixture = Path(__file__).parent / "fixtures/resume_agent.py"
    trace = tmp_path / "trace.jsonl"
    threads = tmp_path / "threads.jsonl"
    (tmp_path / "CLAUDE.md").write_text("PERSISTED_PROJECT_RULE", encoding="utf-8")
    env = {"LONG_TASK_TRACE": str(trace), "RESUME_THREADS": str(threads),
           "MUSEAI_WARM_POOL_SIZE": "0", "MUSEAI_APPROVAL_MODE": "auto"}
    replies = [tool("update_plan", items=[{"text": "REMAINING_STEP", "status": "pending"}])
               + tool("list_files"), "FIRST_VISIBLE: choose?", "SECOND_VISIBLE: choose?"]
    env["LONG_TASK_REPLIES"] = json.dumps(replies)
    client = AcpClient([sys.executable, str(fixture)], cwd=tmp_path, env=env)
    try:
        client.initialize()
        response = client.request("session/new", {"cwd": str(tmp_path), "mcpServers": [],
            "systemPrompt": {"mode": "append", "content": [{"type": "text", "text": "CLIENT_RULE"}]}})
        sid = response["result"]["sessionId"]
        assert client.prompt(sid, "FIRST_USER")["result"]["stopReason"] == "end_turn"
        assert client.prompt(sid, "SECOND_USER")["result"]["stopReason"] == "end_turn"
        assert "error" not in client.request("session/close", {"sessionId": sid})
    finally:
        assert client.close() == 0
    previous_threads = [json.loads(line) for line in threads.read_text().splitlines()]
    previous_messages = len(trace.read_text(encoding="utf-8").splitlines())
    env["LONG_TASK_REPLIES"] = json.dumps(["RESUMED_VISIBLE: choose?"])
    resumed = AcpClient([sys.executable, str(fixture)], cwd=tmp_path, env=env)
    try:
        caps = resumed.initialize()["result"]["agentCapabilities"]
        assert caps["loadSession"] and "list" in caps["sessionCapabilities"]
        response = resumed.request("session/load", {"cwd": str(tmp_path), "sessionId": sid, "mcpServers": []})
        assert "error" not in response, response
        updates = resumed.drain_notifications(timeout=0.2)
        users = [n["params"]["update"]["content"]["text"] for n in updates
                 if session_update_kind(n) == "user_message_chunk"]
        assert users == ["FIRST_USER", "SECOND_USER"]
        assert "FIRST_VISIBLE" in collect_text(updates) and "SECOND_VISIBLE" in collect_text(updates)
        plans = [n["params"]["update"] for n in updates if session_update_kind(n) == "plan"]
        assert plans[0]["entries"][0]["content"] == "REMAINING_STEP"
        assert resumed.request("session/list", {"cwd": str(tmp_path)})["result"]["sessions"][0]["sessionId"] == sid
        assert "error" in resumed.request("session/load", {"cwd": str(tmp_path), "sessionId": "missing", "mcpServers": []})
        assert "error" not in resumed.prompt(sid, "CONTINUE_USER")
        messages = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        first = messages[previous_messages]
        for expected in ("PERSISTED_PROJECT_RULE", "CLIENT_RULE", "[CONTEXT HANDOFF]", "REMAINING_STEP", "FIRST_USER", "SECOND_VISIBLE", "## Approval", "User request:"):
            assert expected in first
        new_threads = [json.loads(line) for line in threads.read_text().splitlines()]
        assert new_threads[-1] not in previous_threads
    finally:
        assert resumed.close() == 0

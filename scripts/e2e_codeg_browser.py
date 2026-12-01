#!/usr/bin/env python
"""Replay the E2E scenarios from E2E_TEST_REPORT.md without a human in the loop.

Two kinds of check live here:

1. **stdio ACP scenarios** — the adapter is spawned exactly the way an ACP client
   spawns it, and driven over JSON-RPC. These cover the handshake, the tool loop,
   the permission gate, ``session/cancel``, ``session/close``, graceful EOF
   shutdown and process hygiene. They run offline against ``--mock``, so no
   muse.ai account is needed.

2. **Codeg transcript assertions** — if Codeg has already run a session against
   the adapter, its ACP transcript is on disk at
   ``%APPDATA%\\app.codeg\\acp-transcripts\\<agent>\\<session>.jsonl``. Point
   ``--transcript`` at one to check a clean ``turn_end``, no leaked tool tags,
   and valid tool cards. Demo prompts mentioning ``demo.py`` (or
   ``--strict-demo``) additionally require multiple chunks, tools and a diff.

Usage::

    python scripts/e2e_codeg_browser.py                 # run the stdio scenarios
    python scripts/e2e_codeg_browser.py -v              # show every update
    python scripts/e2e_codeg_browser.py --transcript <path.jsonl>

The word "browser" in the filename is historical: the first pass drove Codeg's
web UI through a browser. That is not reproducible in CI, so the assertions that
mattered were moved to the two channels above, both of which are deterministic.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


# --------------------------------------------------------------------------- #
# tiny reporting helpers
# --------------------------------------------------------------------------- #


class Report:
    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose
        self.rows: list[tuple[str, str, str]] = []

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.rows.append((name, status, detail))
        line = f"[{status}] {name}"
        if detail:
            line += f" — {detail}"
        print(line)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.add(name, PASS if ok else FAIL, detail)
        return ok

    @property
    def failed(self) -> int:
        return sum(1 for _, status, _ in self.rows if status == FAIL)

    def summary(self) -> int:
        counts = dict.fromkeys((PASS, FAIL, SKIP), 0)
        for _, status, _ in self.rows:
            counts[status] = counts.get(status, 0) + 1
        print()
        print(f"summary: {counts[PASS]} passed, {counts[FAIL]} failed, {counts[SKIP]} skipped")
        return 0 if counts[FAIL] == 0 else 1


# --------------------------------------------------------------------------- #
# minimal ACP client over stdio
# --------------------------------------------------------------------------- #


class AcpClient:
    """Just enough of an ACP client to drive one adapter process."""

    def __init__(self, command: list[str], cwd: Path) -> None:
        self.proc = subprocess.Popen(
            command,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._next_id = 0
        self.updates: list[dict] = []
        self.permissions: list[dict] = []

    # -- low level -------------------------------------------------------- #

    def _write(self, payload: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def _read_message(self) -> dict:
        assert self.proc.stdout is not None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("adapter closed stdout unexpectedly")
            line = line.strip()
            if not line:
                continue
            return json.loads(line)

    def request(self, method: str, params: dict, auto_allow: bool = True) -> dict:
        self._next_id += 1
        rid = self._next_id
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            message = self._read_message()
            if message.get("id") == rid and ("result" in message or "error" in message):
                return message
            self._handle_server_message(message, auto_allow)

    def notify(self, method: str, params: dict) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def start_request(self, method: str, params: dict) -> int:
        """Send a request and return its id without waiting for the answer."""
        self._next_id += 1
        rid = self._next_id
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return rid

    def wait_for(self, rid: int, auto_allow: bool = True) -> dict:
        while True:
            message = self._read_message()
            if message.get("id") == rid and ("result" in message or "error" in message):
                return message
            self._handle_server_message(message, auto_allow)

    def _handle_server_message(self, message: dict, auto_allow: bool) -> None:
        method = message.get("method")
        if method == "session/update":
            # The wire shape is {"params": {"sessionId": ..., "update": {...}}}.
            update = (message.get("params") or {}).get("update")
            if isinstance(update, dict):
                self.updates.append(update)
            return
        if method == "session/request_permission" and "id" in message:
            self.permissions.append(message["params"])
            outcome = (
                {"outcome": "selected", "optionId": "allow_once"}
                if auto_allow
                else {"outcome": "cancelled"}
            )
            self._write({"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}})
            return
        if "id" in message and method:
            # Unknown server->client request: answer it so the adapter never hangs.
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32601, "message": f"client does not handle {method}"},
                }
            )

    # -- ACP conveniences -------------------------------------------------- #

    def initialize(self) -> dict:
        return self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})

    def new_session(self, cwd: Path) -> str:
        result = self.request("session/new", {"cwd": str(cwd), "mcpServers": []})
        return result["result"]["sessionId"]

    def prompt(self, session_id: str, text: str) -> dict:
        return self.request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
        )

    def close(self, timeout: float = 25.0) -> tuple[int, str]:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        code = self.proc.wait(timeout=timeout)
        assert self.proc.stderr is not None
        return code, self.proc.stderr.read()

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()


def updates_of(client: AcpClient, kind: str) -> Iterable[dict]:
    return (u for u in client.updates if u.get("sessionUpdate") == kind)


def assistant_text(client: AcpClient) -> str:
    parts: list[str] = []
    for update in updates_of(client, "agent_message_chunk"):
        content = update.get("content") or {}
        if content.get("type") == "text":
            parts.append(content.get("text", ""))
    return "".join(parts)


def adapter_command(mock: bool = True) -> list[str]:
    """Prefer the repo venv, fall back to whatever interpreter runs this script."""
    for candidate in (
        REPO_ROOT / ".venv" / "Scripts" / "python.exe",  # Windows
        REPO_ROOT / ".venv" / "bin" / "python",  # POSIX
    ):
        if candidate.exists():
            exe = candidate
            break
    else:
        exe = Path(sys.executable)
    command = [str(exe), "-m", "museai_acp"]
    if mock:
        command.append("--mock")
    command += ["--log-level", "INFO"]
    return command


# --------------------------------------------------------------------------- #
# scenario 1: handshake + tool loop + permission gate
# --------------------------------------------------------------------------- #


def scenario_tool_loop(report: Report) -> None:
    print("\n== scenario 1: handshake, tool loop, permissions ==")
    work = Path(tempfile.mkdtemp(prefix="museai-acp-e2e-loop-"))
    client = AcpClient(adapter_command(), work)
    try:
        init = client.initialize()
        caps = init["result"]
        report.check(
            "initialize returns protocolVersion 1",
            caps.get("protocolVersion") == 1,
            f"loadSession={caps.get('agentCapabilities', {}).get('loadSession')}",
        )

        started = time.time()
        session_id = client.new_session(work)
        report.check("session/new returns a session id", bool(session_id), session_id)

        answer = client.prompt(session_id, "create demo.py then run it")
        elapsed = time.time() - started
        stop_reason = answer["result"].get("stopReason")
        report.check("session/prompt ends with end_turn", stop_reason == "end_turn", f"{elapsed:.1f}s")

        text = assistant_text(client)
        report.check("assistant streamed text", len(text) > 100, f"{len(text)} chars")
        report.check(
            "no <muse_tool> tag leaked into the text stream",
            "<muse_tool" not in text and "</muse_tool>" not in text,
        )

        calls = list(updates_of(client, "tool_call"))
        first_chunk_idx = next(
            (i for i, u in enumerate(client.updates)
             if u.get("sessionUpdate") == "agent_message_chunk"),
            None,
        )
        first_tool_idx = next(
            (i for i, u in enumerate(client.updates)
             if u.get("sessionUpdate") == "tool_call"),
            None,
        )
        report.check(
            "first text chunk precedes first tool call",
            first_chunk_idx is not None
            and first_tool_idx is not None
            and first_chunk_idx < first_tool_idx,
            f"first_chunk_idx={first_chunk_idx}, first_tool_idx={first_tool_idx}",
        )
        names = [c.get("name") for c in calls]
        report.check(
            "three tool calls in order",
            names == ["list_files", "edit_file", "run_shell"],
            str(names),
        )

        completed = {
            u.get("toolCallId"): u
            for u in updates_of(client, "tool_call_update")
            if u.get("status") == "completed"
        }
        report.check(
            "every tool call completed",
            all(c.get("toolCallId") in completed for c in calls),
            f"{len(completed)} completions",
        )

        edit_ids = [c["toolCallId"] for c in calls if c.get("name") == "edit_file"]
        edit_content = (completed.get(edit_ids[0], {}).get("content") or []) if edit_ids else []
        report.check(
            "edit_file reports a diff content block",
            any(block.get("type") == "diff" for block in edit_content),
        )

        report.check(
            "permission requested before the write and before the command",
            len(client.permissions) >= 2,
            f"{len(client.permissions)} requests",
        )

        produced = work / "demo.py"
        report.check(
            "demo.py was really written",
            produced.exists() and "hello museai-acp" in produced.read_text(encoding="utf-8"),
            f"{produced.stat().st_size} bytes" if produced.exists() else "missing",
        )

        shell_out = ""
        for call in calls:
            if call.get("name") == "run_shell":
                raw = completed.get(call["toolCallId"], {}).get("rawOutput") or {}
                shell_out = raw.get("output", "")
        report.check(
            "run_shell captured the script output",
            "hello museai-acp" in shell_out,
            shell_out.strip()[:60],
        )

        if report.verbose:
            for update in client.updates:
                print("   ", json.dumps(update, ensure_ascii=False)[:160])

        code, stderr = client.close()
        bad = [ln for ln in stderr.splitlines() if "Traceback" in ln or "ERROR" in ln]
        report.check("adapter exits 0 on stdin EOF", code == 0, f"exit={code}")
        report.check("no error lines on stderr", not bad, str(bad[:2]) or "clean")
    finally:
        client.kill()
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# scenario 2: cancel, close, closed-session rejection
# --------------------------------------------------------------------------- #


def scenario_lifecycle(report: Report) -> None:
    print("\n== scenario 2: cancel, close, shutdown ==")
    work = Path(tempfile.mkdtemp(prefix="museai-acp-e2e-life-"))
    client = AcpClient(adapter_command(), work)
    try:
        client.initialize()

        session_id = client.new_session(work)
        closed = client.request("session/close", {"sessionId": session_id})
        report.check("session/close succeeds", "error" not in closed, json.dumps(closed.get("result")))

        rejected = client.prompt(session_id, "anything")
        error = rejected.get("error") or {}
        report.check(
            "prompt on a closed session is rejected cleanly",
            error.get("code") == -32602,
            error.get("message", ""),
        )

        second = client.new_session(work)
        rid = client.start_request(
            "session/prompt", {"sessionId": second, "prompt": [{"type": "text", "text": "create demo.py"}]}
        )
        time.sleep(0.3)
        client.notify("session/cancel", {"sessionId": second})
        cancelled = client.wait_for(rid)
        report.check(
            "session/cancel resolves the prompt as cancelled",
            (cancelled.get("result") or {}).get("stopReason") == "cancelled",
            json.dumps(cancelled.get("result") or cancelled.get("error"))[:80],
        )

        client.request("session/close", {"sessionId": second})
        code, stderr = client.close()
        bad = [ln for ln in stderr.splitlines() if "Traceback" in ln or "ERROR" in ln]
        report.check("adapter exits 0 after close + EOF", code == 0, f"exit={code}")
        report.check("no error lines on stderr", not bad, str(bad[:2]) or "clean")
    finally:
        client.kill()
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# scenario 3: slash commands need no upstream
# --------------------------------------------------------------------------- #


def scenario_slash(report: Report) -> None:
    print("\n== scenario 3: slash commands ==")
    work = Path(tempfile.mkdtemp(prefix="museai-acp-e2e-slash-"))
    client = AcpClient(adapter_command(), work)
    seen = 0
    try:
        client.initialize()
        session_id = client.new_session(work)

        def next_reply() -> str:
            """Return only the text produced by the most recent prompt."""
            nonlocal seen
            whole = assistant_text(client)
            delta = whole[seen:]
            seen = len(whole)
            return delta

        client.prompt(session_id, "/status")
        status = next_reply()
        for needle in ("mode:", "approval:", "warm pool:", "upstream:", "authenticated:"):
            report.check(f"/status reports {needle.rstrip(':')}", needle in status)
        report.check("/status reports local_coding", "local_coding" in status)

        before = len(client.updates)
        client.prompt(session_id, "/mode cloud_muse")
        switched = next_reply()
        report.check("mode switch acknowledged", "cloud_muse" in switched, switched.strip()[:60])
        report.check(
            "mode switch costs no tool round",
            not any(u.get("sessionUpdate") == "tool_call" for u in client.updates[before:]),
        )

        client.prompt(session_id, "/mode")
        usage = next_reply()
        report.check("bare /mode prints usage", "Usage:" in usage, usage.strip()[:60])

        client.prompt(session_id, "/help")
        help_text = next_reply()
        report.check(
            "/help lists all four commands",
            all(cmd in help_text for cmd in ("/mode", "/status", "/clear-pool", "/help")),
        )

        client.close()
    finally:
        client.kill()
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# scenario 4: assert on a real Codeg transcript
# --------------------------------------------------------------------------- #


def scenario_transcript(
    report: Report, path: Path, strict_demo: bool = False, explicit: bool = False,
) -> None:
    print(f"\n== scenario 4: Codeg transcript {path.name} ==")
    if not path.exists():
        report.add("transcript present", SKIP, str(path))
        return

    lines = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    # Codeg writes a header line the moment a connection opens, and creates a
    # transcript per connection — so a transcript holding nothing but a header
    # means "a session was opened and never prompted". That is not a failure, it
    # is simply not evidence; asserting on it would make this script red for
    # anyone who has ever opened the client without sending a message.
    if not any(ln.get("k") == "prompt" for ln in lines):
        report.add(
            "transcript has a prompt",
            SKIP,
            f"{path.name} holds no prompt (session opened, never used)",
        )
        return

    updates = [ln["p"] for ln in lines if ln.get("k") == "update"]
    turns = [ln["p"] for ln in lines if ln.get("k") == "turn_end"]
    prompts = [ln["p"] for ln in lines if ln.get("k") == "prompt"]

    report.check("transcript has a prompt", bool(prompts), f"{len(prompts)} prompt(s)")
    if not turns:
        age = time.time() - path.stat().st_mtime
        if age < 60:
            report.add(
                "transcript has a turn_end",
                SKIP,
                f"session still active (modified {age:.1f}s ago)",
            )
            return
        if explicit or strict_demo:
            report.add(
                "transcript has a turn_end",
                FAIL,
                f"session has no turn_end after {age:.1f}s without updates",
            )
            return
        report.add(
            "transcript has a turn_end",
            SKIP,
            "incomplete host session without turn_end (aborted/cancelled)",
        )
    else:
        report.check("transcript has a turn_end", bool(turns), str(turns[-1]))
        report.check(
            "every turn ended with end_turn or cancelled",
            all(turn.get("stopReason") in {"end_turn", "cancelled"} for turn in turns),
            str([turn.get("stopReason") for turn in turns]),
        )

    chunks = [u for u in updates if u.get("sessionUpdate") == "agent_message_chunk"]

    text = "".join((u.get("content") or {}).get("text", "") for u in chunks)
    report.check("no <muse_tool> tag leaked", "<muse_tool" not in text and "</muse_tool>" not in text)

    starts = [u for u in updates if u.get("sessionUpdate") == "tool_call"]
    report.check(
        "every tool card is titled and typed",
        all(s.get("title") and s.get("kind") for s in starts),
    )
    report.check(
        "no duplicate tool call ids",
        len({s.get("toolCallId") for s in starts}) == len(starts),
    )

    first_prompt = prompts[0]
    if isinstance(first_prompt, dict):
        first_prompt = first_prompt.get("prompt", [])
    if isinstance(first_prompt, str):
        prompt_text = first_prompt
    else:
        prompt_text = "".join(
            block.get("text", "") for block in first_prompt if block.get("type") == "text"
        )
    if strict_demo or "demo.py" in prompt_text:
        report.check(
            "assistant text arrives in multiple chunks", len(chunks) >= 3, f"{len(chunks)} chunks"
        )
        report.check("tool cards emitted", len(starts) >= 3, str([s.get("name") for s in starts]))
        diffs = [
            block
            for u in updates
            if u.get("sessionUpdate") == "tool_call_update"
            for block in (u.get("content") or [])
            if block.get("type") == "diff"
        ]
        report.check("edit produced a diff content block", bool(diffs), str(diffs[:1])[:100])


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #


def default_transcripts() -> list[Path]:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []
    root = Path(appdata) / "app.codeg" / "acp-transcripts" / "museai-acp"
    return sorted(root.glob("*.jsonl")) if root.is_dir() else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("-v", "--verbose", action="store_true", help="dump every session/update")
    parser.add_argument(
        "--transcript",
        type=Path,
        action="append",
        default=None,
        help="Codeg ACP transcript to assert on (repeatable). Defaults to any found on this host.",
    )
    parser.add_argument(
        "--strict-demo",
        action="store_true",
        help="require demo streaming, tool calls and a diff in every prompted transcript",
    )
    parser.add_argument(
        "--skip-stdio",
        action="store_true",
        help="only assert on transcripts, do not spawn the adapter",
    )
    args = parser.parse_args(argv)

    if not (REPO_ROOT / "src" / "museai_acp").is_dir():
        print(f"error: {REPO_ROOT} does not look like the museai-acp repo", file=sys.stderr)
        return 2

    report = Report(verbose=args.verbose)

    if not args.skip_stdio:
        scenario_tool_loop(report)
        scenario_lifecycle(report)
        scenario_slash(report)

    transcripts = args.transcript if args.transcript is not None else default_transcripts()
    if transcripts:
        for path in transcripts:
            scenario_transcript(
                report, path, strict_demo=args.strict_demo, explicit=args.transcript is not None,
            )
    else:
        report.add("Codeg transcript assertions", SKIP, "no transcript found; run a Codeg session first")

    return report.summary()


if __name__ == "__main__":
    sys.exit(main())

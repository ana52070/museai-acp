"""Minimal ACP client used by the end-to-end tests and by manual smoke runs.

It speaks raw JSON-RPC over the child's stdio so the test asserts on the actual
wire format a real client (Codeg, Zed) would see -- not on our own Python
objects. That is deliberate: the point of an E2E test here is that the bytes on
stdout are valid, newline-delimited JSON-RPC 2.0.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any


class AcpClient:
    """Drives a museai-acp subprocess over stdio."""

    def __init__(self, command: list[str], *, cwd: str | Path,
                 env: dict[str, str] | None = None,
                 stderr_path: str | Path | None = None,
                 permission_handler=None) -> None:
        self._next_id = 0
        self.stderr_lines: list[str] = []
        self._stderr_path = stderr_path
        # Called with each session/request_permission params dict; returns an
        # outcome dict such as {"outcome": "selected", "optionId": "allow_once"}
        # or {"outcome": "cancelled"}. Default: allow once, so an unattended
        # test never hangs on a dialog.
        self._permission_handler = permission_handler or _allow_once
        self.permission_requests: list[dict] = []

        merged_env = dict(os.environ)
        merged_env.setdefault("PYTHONUNBUFFERED", "1")
        if env:
            merged_env.update(env)

        self.proc = subprocess.Popen(
            command,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=merged_env,
        )

        # Notifications arrive interleaved with responses, so one reader thread
        # fans out into "responses by id" and "notifications in order".
        self._responses: dict[int, dict] = {}
        self._response_cv = threading.Condition()
        self._notifications: queue.Queue[dict] = queue.Queue()
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread.start()
        self._stdout_thread.start()

    # -- io -----------------------------------------------------------------

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip("\n"))
        if self._stderr_path:
            Path(self._stderr_path).write_text(
                "\n".join(self.stderr_lines), encoding="utf-8"
            )

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                # A raw non-JSON line on stdout is a protocol violation; record
                # it loudly rather than silently dropping it.
                self._notifications.put(
                    {"__invalid__": True, "line": line, "error": str(exc)}
                )
                continue
            if "id" in message and ("result" in message or "error" in message):
                with self._response_cv:
                    self._responses[message["id"]] = message
                    self._response_cv.notify_all()
            elif message.get("method") == "session/request_permission":
                # Auto-answer so the prompt turn can make progress; the real
                # client under test is Codeg, this harness just unblocks it.
                self.permission_requests.append(message)
                threading.Thread(
                    target=self._answer_permission, args=(message,), daemon=True
                ).start()
                self._notifications.put(message)
            else:
                self._notifications.put(message)

    def _answer_permission(self, message: dict) -> None:
        try:
            outcome = self._permission_handler(message.get("params") or {})
        except Exception:
            outcome = {"outcome": "cancelled"}
        self.respond(message["id"], {"outcome": outcome})

    def _send(self, payload: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    # -- protocol -----------------------------------------------------------

    def request(self, method: str, params: dict | None = None,
                *, timeout: float = 60.0) -> dict:
        """Send a request and return the whole response envelope."""
        self._next_id += 1
        request_id = self._next_id
        self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method,
             "params": params or {}}
        )

        deadline = time.time() + timeout
        with self._response_cv:
            while request_id not in self._responses:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError(
                        f"no response to {method} within {timeout}s; "
                        f"stderr tail: {self.stderr_tail()}"
                    )
                self._response_cv.wait(min(remaining, 0.25))
            return self._responses.pop(request_id)

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def respond(self, request_id: Any, result: dict) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    # -- convenience --------------------------------------------------------

    def initialize(self, **kwargs) -> dict:
        return self.request(
            "initialize",
            {"protocolVersion": 1, "clientCapabilities": {}},
            **kwargs,
        )

    def new_session(self, cwd: str, **kwargs) -> dict:
        return self.request("session/new", {"cwd": cwd, "mcpServers": []}, **kwargs)

    def prompt(self, session_id: str, text: str, **kwargs) -> dict:
        return self.request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
            **kwargs,
        )

    def next_notification(self, timeout: float = 30.0) -> dict:
        return self._notifications.get(timeout=timeout)

    def drain_notifications(self, timeout: float = 0.6) -> list[dict]:
        """Collect notifications until the stream goes quiet."""
        collected: list[dict] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                collected.append(self._notifications.get(timeout=0.1))
                deadline = time.time() + timeout
            except queue.Empty:
                continue
        return collected

    def wait_for_update(self, predicate, *, timeout: float = 30.0) -> dict:
        """Consume notifications until one matches *predicate*."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                message = self._notifications.get(timeout=0.2)
            except queue.Empty:
                continue
            if predicate(message):
                return message
        raise TimeoutError(f"no matching notification within {timeout}s")

    def stderr_tail(self, count: int = 25) -> str:
        return "\n".join(self.stderr_lines[-count:])

    def close(self, *, timeout: float = 10.0) -> int:
        try:
            if self.proc.stdin is not None and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            return self.proc.wait(timeout=5)


def _allow_once(params: dict) -> dict:
    """Default policy: approve every permission request once."""
    return {"outcome": "selected", "optionId": "allow_once"}


def deny_all(params: dict) -> dict:
    """Policy that rejects every permission request."""
    return {"outcome": "selected", "optionId": "reject_once"}


def make_command(*, mock: bool = True, extra: list[str] | None = None) -> list[str]:
    """Command that starts the adapter through the current interpreter."""
    args = [sys.executable, "-m", "museai_acp"]
    if mock:
        args.append("--mock")
    if extra:
        args.extend(extra)
    return args


def session_update_kind(message: dict) -> str | None:
    """Extract the update discriminator from a session/update notification."""
    if message.get("method") != "session/update":
        return None
    update = (message.get("params") or {}).get("update") or {}
    return update.get("sessionUpdate")


def collect_text(notifications: list[dict]) -> str:
    """Concatenate all agent_message_chunk text in order."""
    parts: list[str] = []
    for message in notifications:
        if session_update_kind(message) != "agent_message_chunk":
            continue
        content = (message.get("params") or {}).get("update", {}).get("content") or {}
        text = content.get("text")
        if text:
            parts.append(text)
    return "".join(parts)

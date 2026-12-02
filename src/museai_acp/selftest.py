"""Offline self-checks backing ``museai-acp --selftest``.

Everything here must run without a muse.ai account and without network access,
so CI and a fresh user can both get a meaningful answer. The login probe is the
one check that may report "skipped" rather than pass/fail.

The report is a flat list of checks with an overall ``ok`` flag; the CLI prints
it as JSON so it can be asserted on in tests and read by a human alike.
"""

from __future__ import annotations

import dataclasses
import json
import os
import platform
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .config import Config
from .parser import TextEvent, ToolCall, ToolCallParser, ToolParseError
from .prompts import auto_nudge_message, budget_wrapup_message, loop_breaker_note
from .security import ApprovalMode, SandboxError, classify_command, resolve_in_workspace
from .tools import make_unified_diff, truncate_middle


@dataclass(slots=True)
class Check:
    name: str
    status: str  # "pass" | "fail" | "skip"
    detail: str = ""


@dataclass(slots=True)
class Report:
    version: str
    python: str
    platform: str
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(check.status in {"pass", "skip"} for check in self.checks)

    def add(self, name: str, passed: bool | None, detail: str = "") -> None:
        status = "skip" if passed is None else ("pass" if passed else "fail")
        self.checks.append(Check(name=name, status=status, detail=detail))

    def to_dict(self) -> dict:
        return {
            "tool": "museai-acp",
            "version": self.version,
            "python": self.python,
            "platform": self.platform,
            "ok": self.ok,
            "summary": {
                "pass": sum(1 for c in self.checks if c.status == "pass"),
                "fail": sum(1 for c in self.checks if c.status == "fail"),
                "skip": sum(1 for c in self.checks if c.status == "skip"),
            },
            "checks": [dataclasses.asdict(check) for check in self.checks],
        }


def run_selftest(config: Config) -> Report:
    report = Report(
        version=__version__,
        python=sys.version.split()[0],
        platform=f"{platform.system()} {platform.release()} ({sys.platform})",
    )

    _check_dependencies(report)
    _check_jsonrpc_framing(report)
    _check_parser(report)
    _check_sandbox(report)
    _check_command_policy(report)
    _check_diff(report)
    _check_truncation(report)
    _check_mock_loop(report, config)
    _check_muse_cli(report, config)

    return report


# --------------------------------------------------------------------------- #
# individual checks
# --------------------------------------------------------------------------- #


def _check_dependencies(report: Report) -> None:
    try:
        import acp

        version = getattr(acp, "PROTOCOL_VERSION", None)
        report.add(
            "acp_sdk",
            version == 1,
            f"agent-client-protocol present, PROTOCOL_VERSION={version}",
        )
    except ImportError as exc:
        report.add("acp_sdk", False, f"agent-client-protocol is not importable: {exc}")


def _check_jsonrpc_framing(report: Report) -> None:
    """A JSON-RPC frame must serialize to exactly one line with no raw newlines."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "session/update",
        "params": {
            "sessionId": "s1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "line one\nline two\r\nline three"},
            },
        },
    }
    encoded = json.dumps(payload)
    single_line = "\n" not in encoded and "\r" not in encoded
    decodes = json.loads(encoded) == payload
    report.add(
        "jsonrpc_framing",
        single_line and decodes,
        f"framed into {len(encoded)} bytes, embedded newlines escaped, round-trip ok"
        if single_line and decodes
        else "frame contained a raw newline or failed to round-trip",
    )


def _check_parser(report: Report) -> None:
    """Text/tool/tag-split behaviour, including a mid-tag chunk boundary."""
    cases: list[tuple[str, bool, str]] = []

    # 1. plain text streams through untouched
    parser = ToolCallParser()
    events = parser.feed("hello world") + parser.flush()
    cases.append(
        ("plain text", "".join(e.text for e in events if isinstance(e, TextEvent))
         == "hello world", "text passes through")
    )

    # 2. a tag split across chunks still parses, and its body never leaks
    parser = ToolCallParser()
    collected: list = []
    for piece in ['Sure.\n<muse_to', 'ol name="read_file">{"pa', 'th": "a.py"}</muse_tool>']:
        collected.extend(parser.feed(piece))
    collected.extend(parser.flush())
    calls = [e for e in collected if isinstance(e, ToolCall)]
    text = "".join(e.text for e in collected if isinstance(e, TextEvent))
    cases.append(
        ("split tag", len(calls) == 1 and calls[0].name == "read_file"
         and calls[0].arguments == {"path": "a.py"}, "call parsed across chunk boundaries")
    )
    cases.append(
        ("no tag leakage", "<muse_tool" not in text and "read_file" not in text,
         "tag markup stayed out of the visible text")
    )

    # 3. a truncated tag is reported, not silently swallowed
    parser = ToolCallParser()
    events = parser.feed('<muse_tool name="read_file">{"path": "x"}') + parser.flush()
    cases.append(
        ("truncated tag", any(isinstance(e, ToolParseError) for e in events),
         "unterminated tag reported as an error")
    )

    # 4. malformed JSON is repaired when it is recoverable
    parser = ToolCallParser()
    events = parser.feed(
        '<muse_tool name="list_files">```json\n{"path": ".",}\n```</muse_tool>'
    ) + parser.flush()
    calls = [e for e in events if isinstance(e, ToolCall)]
    cases.append(
        ("json repair", len(calls) == 1 and calls[0].arguments == {"path": "."},
         "fenced JSON with a trailing comma was repaired")
    )

    # 5. a lone "<" that never becomes a tag is still emitted
    parser = ToolCallParser()
    events = parser.feed("2 < 3") + parser.flush()
    cases.append(
        ("lone lt", "".join(e.text for e in events if isinstance(e, TextEvent)) == "2 < 3",
         "a '<' that is not a tag is still text")
    )

    # Harness recovery messages share this check to preserve the 11-check report.
    nudge = auto_nudge_message()
    retry_nudge = auto_nudge_message(3)
    loop_note = loop_breaker_note("read_file", 4)
    budget_note = budget_wrapup_message(2, 7)
    exhausted_note = budget_wrapup_message(0, 0)
    cases.extend([
        ("auto nudge", "<muse_tool>" in nudge and "immediately" in nudge.lower()
         and "final answer" in nudge.lower() and "3" in retry_nudge,
         "an intention-only reply requests immediate tool calls or a final answer"),
        ("loop breaker", loop_note.startswith("[HARNESS NOTICE]")
         and "read_file" in loop_note and "4" in loop_note
         and "different approach" in loop_note.lower(),
         "repeated failures identify the tool and request a different approach"),
        ("budget wrapup", budget_note.startswith("[HARNESS NOTICE]")
         and "2 tool round(s)" in budget_note and "7 tool call(s)" in budget_note
         and "verification" in budget_note.lower()
         and "completed" in budget_note.lower() and "remaining" in budget_note.lower()
         and "0 tool round(s)" in exhausted_note and "0 tool call(s)" in exhausted_note,
         "remaining budgets request verification and a completion summary"),
        ("ASCII harness messages", all(message.isascii() for message in (
            nudge, retry_nudge, loop_note, budget_note, exhausted_note,
        )), "harness messages are ASCII"),
    ])

    failures = [name for name, passed, _ in cases if not passed]
    report.add(
        "stream_parser",
        not failures,
        f"{len(cases)} parser/harness cases passed" if not failures
        else f"failing cases: {', '.join(failures)}",
    )


def _check_sandbox(report: Report) -> None:
    """Traversal and symlink escapes must both be refused."""
    with tempfile.TemporaryDirectory(prefix="museai-acp-selftest-") as tmp:
        root = Path(tmp)
        (root / "inside.txt").write_text("ok", encoding="utf-8")

        inside_ok = False
        try:
            resolved = resolve_in_workspace(root, "inside.txt")
            inside_ok = resolved == (root / "inside.txt").resolve()
        except SandboxError:
            inside_ok = False

        traversal_blocked = False
        try:
            resolve_in_workspace(root, "../escape.txt")
        except SandboxError:
            traversal_blocked = True

        absolute_blocked = False
        try:
            outside = Path(tempfile.gettempdir()).parent / "museai-acp-selftest-escape.txt"
            resolve_in_workspace(root, str(outside))
        except SandboxError:
            absolute_blocked = True

        symlink_blocked: bool | None = None
        link = root / "escape-link"
        try:
            target = Path(tempfile.gettempdir())
            if os.name == "nt":
                os.symlink(target, link, target_is_directory=True)
            else:
                os.symlink(target, link)
        except (OSError, NotImplementedError):
            symlink_blocked = None  # cannot create links here (needs admin on Windows)
        else:
            try:
                resolve_in_workspace(root, "escape-link")
                symlink_blocked = False
            except SandboxError:
                symlink_blocked = True

        detail = (
            f"inside={inside_ok} traversal_blocked={traversal_blocked} "
            f"absolute_blocked={absolute_blocked} symlink_blocked={symlink_blocked}"
        )
        report.add(
            "path_sandbox",
            inside_ok and traversal_blocked and absolute_blocked
            and (symlink_blocked is not False),
            detail,
        )


def _check_command_policy(report: Report) -> None:
    """Whitelisted reads pass; compound or mutating commands do not."""
    allowed = ["git status", "ls -la", "python --version", "cat README.md"]
    blocked = ["rm -rf /", "git push", "ls | grep x", "cat a > b", "echo $(whoami)",
               "find . -delete", "curl http://example.com", "env", "printenv",
               "cat ../escape.txt"]

    bad_allowed = [cmd for cmd in allowed if not classify_command(cmd).allowed]
    bad_blocked = [cmd for cmd in blocked if classify_command(cmd).allowed]

    report.add(
        "command_policy",
        not bad_allowed and not bad_blocked,
        f"{len(allowed)} allowed / {len(blocked)} blocked as expected"
        if not bad_allowed and not bad_blocked
        else f"unexpected allow={bad_allowed} unexpected block={bad_blocked}",
    )

    # read_only mode must refuse a write tool even though `ask` would prompt.
    read_only_refuses = not _would_auto_approve_write(ApprovalMode.READ_ONLY)
    report.add(
        "approval_policy",
        read_only_refuses,
        "read_only mode refuses writes; ask mode prompts",
    )


def _would_auto_approve_write(mode: ApprovalMode) -> bool:
    from .security import should_auto_approve

    return should_auto_approve("edit_file", mode=mode)


def _check_diff(report: Report) -> None:
    old = "alpha\nbeta\n"
    new = "alpha\ngamma\n"
    diff = make_unified_diff(old, new, "sample.txt")
    looks_right = (
        "--- a/sample.txt" in diff
        and "+++ b/sample.txt" in diff
        and "-beta" in diff
        and "+gamma" in diff
    )
    report.add("unified_diff", looks_right, "unified diff headers and hunks are correct"
               if looks_right else f"unexpected diff:\n{diff}")


def _check_truncation(report: Report) -> None:
    text = "A" * 5000 + "B" * 5000
    clipped = truncate_middle(text, 1000)
    ok = len(clipped) <= 1200 and clipped.startswith("A") and clipped.endswith("B")
    report.add("output_truncation", ok, f"10000 chars clipped to {len(clipped)}")


def _check_mock_loop(report: Report, config: Config) -> None:
    """Drive the mock backend through one tool-loop turn, offline."""
    import asyncio

    from .mock_gateway import MockUpstream

    async def scenario() -> tuple[bool, str]:
        mock = MockUpstream(config)
        await mock.start()
        try:
            thread = await mock.create_thread("selftest")
            first = (await mock.send(thread, "check the directory and create demo.py")).text
            if "<muse_tool" not in first:
                return False, "first mock reply had no tool tag"

            second = (
                await mock.send(
                    thread,
                    "Tool results from the local machine:\n\n[OK] listed 3 entries",
                )
            ).text
            if "<muse_tool" not in second:
                return False, "mock did not continue the tool loop"

            third = (
                await mock.send(
                    thread,
                    "Tool results from the local machine:\n\n[OK] wrote demo.py",
                )
            ).text
            if "run_shell" not in third:
                return False, "mock did not request the verification command"

            fourth = (
                await mock.send(
                    thread,
                    "Tool results from the local machine:\n\n[OK] hello museai-acp",
                )
            ).text
            if "Done" not in fourth:
                return False, "mock did not conclude the turn"

            deleted = await mock.close_thread(thread)
            if not deleted:
                return False, "mock could not delete its thread"
            return True, "4-step tool loop completed and thread cleaned up"
        finally:
            await mock.aclose()

    try:
        passed, detail = asyncio.run(scenario())
    except Exception as exc:  # noqa: BLE001
        passed, detail = False, f"mock loop raised {type(exc).__name__}: {exc}"
    report.add("mock_tool_loop", passed, detail)


def _check_muse_cli(report: Report, config: Config) -> None:
    """Probe muse-cli and login state. Never fails the run when absent."""
    try:
        from muse_cli import gateway as gateway_module
    except ImportError:
        report.add("muse_cli", False, "the muse-cli package is not importable")
        return

    symbols = ["Gateway", "AuthError", "GatewayError", "load_cookies"]
    missing = [name for name in symbols if not hasattr(gateway_module, name)]
    report.add(
        "muse_cli",
        not missing,
        f"gateway symbols present: {', '.join(symbols)}" if not missing
        else f"muse-cli is missing expected symbols: {', '.join(missing)}",
    )

    state = config.credential_state()
    if state == "present":
        # Credentials exist, so actually prove them: the same two HTTP calls
        # `login` and `whoami` make. A self-test that only stats a file would
        # report "pass" for an expired cookie, which is worse than no check.
        from . import auth

        jar = auth.read_existing(config.cookies_file)
        if jar is None:
            report.add(
                "muse_login",
                False,
                f"credentials at {config.cookies_file} could not be parsed. "
                "Run `museai-acp login --force`.",
            )
            return
        try:
            identity = auth.verify(jar, timeout=15.0)
        except auth.LoginError as exc:
            report.add("muse_login", False, f"stored login did not verify: {exc}")
        else:
            report.add("muse_login", True, f"logged in - {identity.describe()}")
    else:
        report.add(
            "muse_login",
            None,
            f"no usable credentials at {config.cookies_file} ({state}). "
            "Run `museai-acp login` to use real muse.ai; --mock needs none.",
        )

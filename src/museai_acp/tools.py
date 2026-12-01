"""The local atomic tools, their result types, and diff generation.

Scope is deliberately narrow: enough to configure an environment and do light
coding, and nothing that can exfiltrate data or reach the network on its own.

Tools:
    list_files(path, max_depth)
    read_file(path, start_line, end_line)
    search_files(pattern, path, glob, regex, case_sensitive, max_results)
    edit_file(path, old_text, new_text, create_if_missing)
    run_shell(command, timeout_sec)
"""

from __future__ import annotations

import codecs
import contextlib
import difflib
import fnmatch
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .security import (
    IGNORED_DIRS,
    SandboxError,
    classify_command,
    resolve_in_workspace,
)

# --------------------------------------------------------------------------- #
# result types
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class ToolResult:
    """What a tool returns to the agent loop."""

    ok: bool
    output: str
    # Unified diff for edit_file, so the client can render a patch.
    diff: str | None = None
    # Structured payload for logging / debugging.
    meta: dict[str, object] = field(default_factory=dict)

    def to_model_text(self) -> str:
        header = "OK" if self.ok else "ERROR"
        return f"[{header}] {self.output}"


class ToolError(Exception):
    """A tool refused or failed in a way the model should see."""


# --------------------------------------------------------------------------- #
# truncation helper
# --------------------------------------------------------------------------- #


def truncate_middle(text: str, limit: int) -> str:
    """Keep the head and tail of *text* so long output cannot blow up context."""
    if limit <= 0 or len(text) <= limit:
        return text
    marker = f"\n\n... [{len(text) - limit} characters elided] ...\n\n"
    keep = max(0, limit - len(marker))
    head = keep // 2
    tail = keep - head
    return text[:head] + marker + text[-tail:] if tail else text[:head] + marker


# --------------------------------------------------------------------------- #
# 1. list_files
# --------------------------------------------------------------------------- #


def list_files(cwd: str, path: str = ".", max_depth: int = 3, *,
               config: Config | None = None) -> ToolResult:
    """List a directory tree under the workspace, skipping noise directories."""
    allow_outside = bool(config and config.allow_outside_cwd)
    cap = config.list_max_depth if config else 3
    depth_limit = max(1, min(int(max_depth or 1), cap))

    try:
        root = resolve_in_workspace(cwd, path, allow_outside=allow_outside)
    except SandboxError as exc:
        return ToolResult(False, str(exc))

    if not root.exists():
        return ToolResult(False, f"path does not exist: {path}")
    if root.is_file():
        return ToolResult(True, f"{path} (file, {root.stat().st_size} bytes)")

    lines: list[str] = []
    budget = 4000
    truncated = False

    def walk(directory: Path, prefix: str, depth: int) -> None:
        nonlocal truncated
        if depth > depth_limit:
            return
        try:
            entries = sorted(
                directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower())
            )
        except OSError as exc:
            lines.append(f"{prefix}[unreadable: {exc}]")
            return
        for entry in entries:
            if truncated:
                return
            if entry.name in IGNORED_DIRS:
                continue
            if len(lines) >= budget:
                truncated = True
                return
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                lines.append(f"{prefix}{entry.name}/")
                walk(entry, prefix + "  ", depth + 1)
            else:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = -1
                lines.append(f"{prefix}{entry.name} ({size} bytes)")

    walk(root, "", 1)

    if not lines:
        return ToolResult(True, f"{path}: empty directory (after ignoring noise dirs)")

    body = "\n".join(lines)
    if truncated:
        body += "\n... (listing truncated; narrow the path or reduce max_depth)"
    return ToolResult(
        True,
        f"{path} (max_depth={depth_limit}):\n{body}",
        meta={"entries": len(lines), "truncated": truncated},
    )


# --------------------------------------------------------------------------- #
# 2. read_file
# --------------------------------------------------------------------------- #


def read_file(cwd: str, path: str, start_line: int = 1, end_line: int = 400, *,
              config: Config | None = None) -> ToolResult:
    """Read a UTF-8 text file with 1-based line numbers."""
    allow_outside = bool(config and config.allow_outside_cwd)
    byte_limit = config.read_limit_bytes if config else 128 * 1024

    try:
        target = resolve_in_workspace(cwd, path, allow_outside=allow_outside)
    except SandboxError as exc:
        return ToolResult(False, str(exc))

    if not target.exists():
        return ToolResult(False, f"file does not exist: {path}")
    if target.is_dir():
        return ToolResult(False, f"{path} is a directory; use list_files instead")

    try:
        size = target.stat().st_size
    except OSError as exc:
        return ToolResult(False, f"cannot stat {path}: {exc}")

    try:
        raw = target.read_bytes()
    except OSError as exc:
        return ToolResult(False, f"cannot read {path}: {exc}")

    clipped = False
    if len(raw) > byte_limit:
        raw = raw[:byte_limit]
        clipped = True

    if b"\x00" in raw[:4096]:
        return ToolResult(False, f"{path} looks like a binary file; refusing to read")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")

    lines = text.splitlines()
    total = len(lines)
    start = max(1, int(start_line or 1))
    end = int(end_line or (start + 399))
    if end < start:
        end = start
    end = min(end, total) if total else 0

    if total == 0:
        return ToolResult(True, f"{path} is empty", meta={"size": size})

    selected = lines[start - 1 : end]
    width = len(str(end))
    numbered = "\n".join(
        f"{str(n).rjust(width)} | {line}" for n, line in enumerate(selected, start=start)
    )

    notes = []
    if clipped:
        notes.append(f"file larger than {byte_limit} bytes; only the first part was read")
    if end < total:
        notes.append(f"showing lines {start}-{end} of {total}; request more with start_line/end_line")
    if notes:
        numbered += "\n\n(" + "; ".join(notes) + ")"

    return ToolResult(
        True,
        numbered,
        meta={"total_lines": total, "shown": [start, end], "truncated": clipped},
    )


def search_files(
    cwd: str,
    pattern: str,
    path: str = ".",
    *,
    glob: str | None = None,
    regex: bool = False,
    case_sensitive: bool = False,
    max_results: int = 50,
    config: Config | None = None,
) -> ToolResult:
    """Search bounded text files inside the workspace without a subprocess."""
    if not pattern:
        return ToolResult(False, "pattern must not be empty")
    allow_outside = bool(config and config.allow_outside_cwd)
    try:
        root = resolve_in_workspace(cwd, path, allow_outside=allow_outside)
    except SandboxError as exc:
        return ToolResult(False, str(exc))
    if not root.exists():
        return ToolResult(False, f"path does not exist: {path}")
    try:
        compiled = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE) if regex else None
    except re.error as exc:
        return ToolResult(False, f"invalid regex: {exc}")
    needle = pattern if case_sensitive else pattern.casefold()
    limit = max(1, min(int(max_results), 200))
    matches: list[str] = []
    files_searched = 0
    truncated = False

    def candidates():
        if root.is_file():
            yield root
            return
        for directory, dirs, filenames in os.walk(root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
            if not allow_outside:
                safe_dirs = []
                for name in dirs:
                    try:
                        resolve_in_workspace(cwd, Path(directory) / name)
                    except SandboxError:
                        continue
                    safe_dirs.append(name)
                dirs[:] = safe_dirs
            for name in sorted(filenames):
                yield Path(directory) / name

    for entry in candidates():
        try:
            if not allow_outside:
                resolve_in_workspace(cwd, entry)
            rel = Path(os.path.relpath(entry, Path(cwd).resolve())).as_posix()
            if glob and not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(entry.name, glob)):
                continue
            if not entry.is_file() or entry.stat().st_size > 1024 * 1024:
                continue
            with entry.open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024 or b"\x00" in raw[:4096]:
                continue
        except (SandboxError, OSError, ValueError):
            continue
        files_searched += 1
        for line_no, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            found = compiled.search(line) if compiled else needle in (line if case_sensitive else line.casefold())
            if not found:
                continue
            clipped = line[:240] + "..." if len(line) > 240 else line
            matches.append(f"{rel}:{line_no}: {clipped}")
            if len(matches) >= limit:
                truncated = True
                break
        if truncated:
            break
    meta = {"matches": len(matches), "files_searched": files_searched, "truncated": truncated}
    if not matches:
        return ToolResult(True, f"no matches for {pattern!r} in {path}", meta=meta)
    output = "\n".join(matches)
    if truncated:
        output += "\n... (search truncated; narrow the pattern or path)"
    return ToolResult(True, output, meta=meta)


# --------------------------------------------------------------------------- #
# 3. edit_file
# --------------------------------------------------------------------------- #


def make_unified_diff(old: str, new: str, path: str, *, context: int = 3) -> str:
    """Standard unified diff for the client's approval dialog."""
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    # difflib emits "--- \n+++ \n" for empty input; use /dev/null style labels.
    from_label = f"a/{path}" if old_lines else "/dev/null"
    to_label = f"b/{path}"
    diff = difflib.unified_diff(
        old_lines, new_lines, fromfile=from_label, tofile=to_label, n=context
    )
    text = "".join(diff)
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def edit_file(cwd: str, path: str, old_text: str = "", new_text: str = "",
              create_if_missing: bool = False, *,
              edits: list[dict[str, str]] | None = None, overwrite: bool = False,
              config: Config | None = None
              ) -> ToolResult:
    """Replace ``old_text`` with ``new_text``, or create the file.

    ``old_text`` must be unique in the file when provided; ambiguity is
    reported instead of guessing, so the model has to disambiguate.
    """
    allow_outside = bool(config and config.allow_outside_cwd)

    try:
        target = resolve_in_workspace(cwd, path, allow_outside=allow_outside)
    except SandboxError as exc:
        return ToolResult(False, str(exc))

    if edits is not None:
        if not isinstance(edits, list):
            return ToolResult(False, "edits must be a list")
        for idx, hunk in enumerate(edits, 1):
            if (not isinstance(hunk, dict) or not isinstance(hunk.get("old_text"), str)
                    or not hunk["old_text"] or not isinstance(hunk.get("new_text"), str)):
                return ToolResult(False, f"invalid edit hunk #{idx}: expected non-empty old_text and string new_text")

    exists = target.exists()
    if edits and not exists:
        return ToolResult(False, f"{path} does not exist; edits require an existing file")
    if exists and target.is_dir():
        return ToolResult(False, f"{path} is a directory")

    if not exists:
        if not create_if_missing:
            return ToolResult(
                False,
                f"{path} does not exist. Pass create_if_missing=true to create it.",
            )
        if old_text:
            return ToolResult(
                False,
                f"{path} does not exist, so old_text cannot match. "
                "Pass an empty old_text to create the file.",
            )
        new_content = new_text
        before = ""
    else:
        try:
            before = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return ToolResult(False, f"cannot read {path}: {exc}")

        if edits:
            working = before
            for idx, hunk in enumerate(edits, 1):
                occurrences = working.count(hunk["old_text"])
                if occurrences != 1:
                    return ToolResult(False, f"edit hunk #{idx}: old_text occurs {occurrences} times in {path}; expected exactly one match")
                working = working.replace(hunk["old_text"], hunk["new_text"], 1)
            new_content = working
        else:
            if not old_text and not overwrite:
                return ToolResult(
                    False,
                    "old_text is empty but the file exists. Refusing to overwrite a whole "
                    "file implicitly; pass the exact text to replace, or delete it first.",
                )

            occurrences = before.count(old_text) if old_text else 1
            if occurrences == 0:
                return ToolResult(
                    False,
                    f"old_text was not found in {path}. Read the file again and copy the "
                    "exact text, including indentation.",
                )
            if occurrences > 1:
                return ToolResult(
                    False,
                    f"old_text appears {occurrences} times in {path}; include more "
                    "surrounding context so the replacement is unique.",
                )
            new_content = before.replace(old_text, new_text, 1) if old_text else new_text
    meta = {"created": not exists, "path": str(target), "before": before, "after": new_content}
    diff = make_unified_diff(before, new_content, path)
    if not diff:
        return ToolResult(True, f"{path} already matches the requested content; no change", meta=meta)

    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".edit-", dir=str(target.parent))
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(new_content)
        os.replace(tmp, target)
    except OSError as exc:
        return ToolResult(False, f"cannot write {path}: {exc}", diff=diff)
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    action = "created" if not exists else "updated"
    return ToolResult(
        True,
        f"{action} {path} (+{_count(diff, '+')} -{_count(diff, '-')} lines)",
        diff=diff,
        meta=meta,
    )


def _count(diff: str, prefix: str) -> int:
    return sum(
        1
        for line in diff.splitlines()
        if line.startswith(prefix) and not line.startswith(prefix * 3)
    )


# --------------------------------------------------------------------------- #
# 4. run_shell
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class ShellOutcome:
    command: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_sec: float


def run_shell(cwd: str, command: str, timeout_sec: int | None = None, *,
              config: Config | None = None,
              cancel_event: threading.Event | None = None,
              on_output: Callable[[str], None] | None = None) -> ToolResult:
    """Run a shell command inside the workspace with a hard timeout.

    stdout and stderr are combined and truncated head+tail so a runaway command
    cannot consume the whole context window.
    """
    if not command or not command.strip():
        return ToolResult(False, "command must not be empty")

    cap = config.shell_timeout_sec if config else 120
    output_limit = config.shell_output_limit if config else 8000
    timeout = max(1, min(int(timeout_sec or cap), cap))

    verdict = classify_command(command)
    is_shell_builtin = command.strip().split()[0].lower() in {"cd"}

    # We do not block non-whitelisted commands here: the approval layer decides.
    # We *do* refuse a command that we could not even parse.
    if not verdict.allowed and "could not parse" in verdict.reason:
        return ToolResult(False, verdict.reason)

    import time

    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            encoding="utf-8",
            **_process_group_kwargs(),
        )
    except OSError as exc:
        return ToolResult(False, f"could not start command: {exc}")

    timed_out = False
    cancelled = False
    outputs: list[list[str]] = [[], []]
    output_lock = threading.Lock()
    output_length = 0

    def read_stream(stream, chunks):
        nonlocal output_length
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while raw := stream.buffer.read1(4096):
                chunk = decoder.decode(raw)
                with output_lock:
                    chunks.append(chunk)
                    output_length += len(raw)
            tail = decoder.decode(b"", final=True)
            with output_lock:
                chunks.append(tail)
        except (OSError, ValueError):
            pass
        finally:
            stream.close()

    readers = [threading.Thread(target=read_stream, args=(stream, chunks), daemon=True)
               for stream, chunks in zip((proc.stdout, proc.stderr), outputs, strict=True)]
    for reader in readers:
        reader.start()
    deadline = started + timeout
    last_callback = started
    reported_length = 0
    try:
        while True:
            now = time.monotonic()
            snapshot = None
            with output_lock:
                elapsed = now - last_callback
                if (on_output is not None and output_length > reported_length
                        and elapsed >= (0.3 if reported_length == 0 else 1.0)):
                    snapshot = "\n".join("".join(chunks) for chunks in outputs)
                    reported_length = output_length
                    last_callback = now
            if snapshot is not None:
                try:  # noqa: SIM105 - keep the requested callback exception guard explicit
                    on_output(truncate_middle(snapshot, 4000))
                except Exception:  # noqa: BLE001 - progress callbacks must not fail a tool
                    pass
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_tree(proc)
                break
            if proc.poll() is not None:
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_tree(proc)
                break
            time.sleep(0.05)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=0.5)
    except (KeyboardInterrupt, OSError):
        _kill_tree(proc)
        return ToolResult(False, "command was interrupted")
    finally:
        for reader in readers:
            reader.join(timeout=0.5)

    with output_lock:
        stdout, stderr = ("".join(chunks) for chunks in outputs)

    duration = time.monotonic() - started
    code = proc.returncode

    parts: list[str] = []
    if stdout.strip():
        parts.append(stdout.rstrip())
    if stderr.strip():
        parts.append(("[stderr]\n" if parts else "") + stderr.rstrip())
    if not parts and not cancelled:
        parts.append("(no output)")

    body = "\n".join(parts)
    body = truncate_middle(body, output_limit)

    if cancelled:
        return ToolResult(
            False,
            f"command was cancelled.\n{body}" if body else "command was cancelled",
            meta={"cancelled": True, "duration": duration,
                  "command": command, "exit_code": code},
        )

    if timed_out:
        return ToolResult(
            False,
            f"command timed out after {timeout}s and was killed.\n{body}",
            meta={"timed_out": True, "duration": duration,
                  "command": command, "exit_code": code},
        )

    ok = code == 0
    prefix = "" if ok else f"(exit code {code})\n"
    return ToolResult(
        ok,
        f"{prefix}{body}",
        meta={
            "exit_code": code,
            "duration": duration,
            "timed_out": False,
            "command": command,
            "shell_builtin": is_shell_builtin,
        },
    )


def _process_group_kwargs() -> dict[str, object]:
    """Start the child in its own group where the platform supports it."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill a child and its descendants; a plain kill leaves grandchildren."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        else:
            import signal

            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    with contextlib.suppress(OSError):
        proc.kill()


# --------------------------------------------------------------------------- #
# registry / dispatch
# --------------------------------------------------------------------------- #

TOOL_NAMES = ("list_files", "read_file", "search_files", "edit_file", "run_shell")

# Tools that mutate the workspace and therefore always need approval (in `ask`).
MUTATING_TOOLS = frozenset({"edit_file", "run_shell"})


def dispatch_tool(cwd: str, name: str, arguments: dict, *,
                  config: Config | None = None,
                  cancel_event: threading.Event | None = None,
                  on_output: Callable[[str], None] | None = None) -> ToolResult:
    """Validate and run one tool call. Never raises."""
    if name not in TOOL_NAMES:
        return ToolResult(
            False,
            f"unknown tool {name!r}. Available tools: {', '.join(TOOL_NAMES)}",
        )
    if not isinstance(arguments, dict):
        return ToolResult(False, "tool arguments must be a JSON object")

    try:
        if name == "list_files":
            return list_files(
                cwd,
                str(arguments.get("path") or "."),
                int(arguments.get("max_depth") or 3),
                config=config,
            )
        if name == "read_file":
            return read_file(
                cwd,
                str(arguments.get("path") or ""),
                int(arguments.get("start_line") or 1),
                int(arguments.get("end_line") or 400),
                config=config,
            )
        if name == "search_files":
            return search_files(
                cwd,
                str(arguments.get("pattern") or ""),
                str(arguments.get("path") or "."),
                glob=arguments.get("glob"),
                regex=bool(arguments.get("regex") or False),
                case_sensitive=bool(arguments.get("case_sensitive") or False),
                max_results=int(arguments.get("max_results", 50)),
                config=config,
            )
        if name == "edit_file":
            return edit_file(
                cwd,
                str(arguments.get("path") or ""),
                str(arguments.get("old_text") or ""),
                str(arguments.get("new_text") or ""),
                bool(arguments.get("create_if_missing") or False),
                edits=arguments.get("edits"),
                overwrite=bool(arguments.get("overwrite") or False),
                config=config,
            )
        return run_shell(
            cwd,
            str(arguments.get("command") or ""),
            arguments.get("timeout_sec"),
            config=config,
            cancel_event=cancel_event,
            on_output=on_output,
        )
    except (TypeError, ValueError) as exc:
        return ToolResult(
            False,
            f"invalid arguments for {name}: {exc}. Check the types and try again.",
        )
    except Exception as exc:  # noqa: BLE001 - a tool must never crash the turn
        return ToolResult(False, f"{name} failed unexpectedly: {exc}")

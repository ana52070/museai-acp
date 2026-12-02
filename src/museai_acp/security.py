"""Path and command sandboxing for museai-acp.

Everything the model can touch goes through this module. Two hard rules:

1. A file path, once resolved with :func:`os.path.realpath`, must stay inside
   the session ``cwd``. This catches ``..`` traversal *and* symlinks pointing
   out of the workspace, because ``realpath`` resolves links before we compare.
2. A shell command may only auto-approve when every simple command in it is on
   the read-only whitelist, and the whole string contains no pipeline,
   redirect, command separator, or substitution syntax.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

# Directories that would drown the model in noise.
IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".tox",
        "dist",
        "build",
        ".next",
        ".turbo",
        "target",
    }
)

# Shell metacharacters that make a command non-whitelistable. Order matters
# only for readability; detection is a plain substring scan.
SHELL_METACHARACTERS = ("|", ";", "&", ">", "<", "$(", "`", "\n", "\r", "${", "||", "&&")

# First-word whitelist: command -> allowed argument shape validator name.
# Read-only binaries only. Anything that can write, delete, or execute
# arbitrary code is deliberately absent.
_READ_ONLY_COMMANDS = frozenset(
    {
        "ls", "dir", "pwd", "cd", "cat", "head", "tail", "wc", "stat", "file",
        "which", "where", "whoami", "hostname", "date", "echo", "tree",
        "grep", "rg", "find", "diff", "sort", "uniq", "cut", "tr", "basename",
        "dirname", "realpath", "du", "df", "uname",
        "type", "id", "groups", "nproc", "free", "uptime", "locale",
    }
)

# Multi-word commands that are read-only in specific shapes, e.g. "git status".
_READ_ONLY_PAIRS = frozenset(
    {
        ("git", "status"),
        ("git", "diff"),
        ("git", "log"),
        ("git", "show"),
        ("git", "branch"),
        ("git", "remote"),
        ("git", "rev-parse"),
        ("git", "describe"),
        ("git", "blame"),
        ("python", "--version"),
        ("python3", "--version"),
        ("node", "-v"),
        ("node", "--version"),
        ("npm", "--version"),
        ("uv", "--version"),
        ("pip", "--version"),
        ("go", "version"),
        ("rustc", "--version"),
        ("cargo", "--version"),
    }
)

# `find` is only read-only while it has no mutating action.
_FIND_FORBIDDEN = frozenset({"-delete", "-exec", "-execdir", "-ok", "-fprint", "-fls"})

_SAFE_ARG_RE = re.compile(r"^[\w@%+=:,./\\~^\-\[\]{}*?!#]+$")

_PATH_COMMANDS = frozenset({
    "ls", "dir", "cat", "type", "head", "tail", "wc", "stat", "file", "tree",
    "grep", "rg", "find", "diff", "sort", "uniq", "cut", "du", "realpath",
})

_VENV_DIRS = frozenset({".venv", "venv", ".virtualenv", "virtualenv"})
_LOCAL_PIP_FLAGS = ("--require-virtualenv", "--target", "-t", "--prefix", "--root")
_LOCAL_PIP_PREFIXES = ("--target=", "--prefix=", "--root=")
_SYSTEM_PACKAGE_MANAGERS = frozenset({"choco", "winget", "scoop"})


class ApprovalMode(StrEnum):
    """How much autonomy the agent has for privileged operations."""

    ASK = "ask"
    READ_ONLY = "read_only"
    AUTO = "auto"

    @classmethod
    def parse(cls, value: str | None, default: ApprovalMode | None = None) -> ApprovalMode:
        if value:
            normalized = str(value).strip().lower().replace("-", "_")
            for member in cls:
                if member.value == normalized:
                    return member
        return default or cls.ASK


class SandboxError(Exception):
    """Raised when a path escapes the workspace or cannot be resolved."""


@dataclass(slots=True)
class CommandVerdict:
    """Outcome of evaluating a shell command against the whitelist."""

    allowed: bool
    reason: str


def resolve_in_workspace(cwd: str | Path, path: str | Path, *,
                         allow_outside: bool = False) -> Path:
    """Resolve *path* and prove it stays inside *cwd*.

    ``realpath`` is applied to both sides so that symlink escapes are caught:
    a link inside the workspace pointing to ``/etc`` resolves outside and is
    rejected.

    Raises:
        SandboxError: if the path is empty, cannot be resolved, or escapes.
    """
    if path is None or str(path).strip() == "":
        raise SandboxError("path must not be empty")

    root = Path(os.path.realpath(str(cwd)))
    raw = str(path)

    # Windows absolute paths and POSIX absolute paths are both handled by
    # Path(); a relative path is joined onto the workspace root first.
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate

    # Resolve symlinks even for not-yet-existing files by resolving the
    # nearest existing ancestor, then re-appending the remainder.
    resolved = _resolve_allow_missing(candidate)

    if allow_outside:
        return resolved

    if resolved != root and root not in resolved.parents:
        raise SandboxError(
            f"path escapes the workspace: {raw!r} resolved to {str(resolved)!r}, "
            f"which is outside {str(root)!r}"
        )
    return resolved


def _resolve_allow_missing(candidate: Path) -> Path:
    """realpath() the deepest existing ancestor, then re-append the tail."""
    candidate = Path(os.path.abspath(str(candidate)))
    missing: list[str] = []
    current = candidate
    # Bounded by path depth; each step strips one component.
    for _ in range(256):
        try:
            if current.exists() or current.is_symlink():
                base = Path(os.path.realpath(str(current)))
                return base.joinpath(*reversed(missing)) if missing else base
        except OSError:
            pass
        parent = current.parent
        if parent == current:
            return Path(os.path.realpath(str(candidate)))
        missing.append(current.name)
        current = parent
    return Path(os.path.realpath(str(candidate)))


def has_shell_metacharacters(command: str) -> bool:
    """True when the command uses pipes, redirects, chaining, or substitution."""
    return (any(token in command for token in SHELL_METACHARACTERS)
            or "^" in command or re.search(r"%[^%\s]+%", command) is not None)


def classify_command(command: str, *, cwd: str | Path | None = None,
                     allow_outside: bool = False) -> CommandVerdict:
    """Decide whether a shell command is safe to run without asking the user."""
    if not command or not command.strip():
        return CommandVerdict(False, "empty command")

    if has_shell_metacharacters(command):
        return CommandVerdict(
            False,
            "contains shell metacharacters (pipe, redirect, separator or substitution)",
        )

    if global_reason := global_env_mutation_reason(command):
        return CommandVerdict(False, global_reason)

    try:
        # posix=False keeps Windows paths with backslashes intact.
        tokens = shlex.split(command, posix=False)
    except ValueError as exc:
        return CommandVerdict(False, f"could not parse command: {exc}")

    if not tokens:
        return CommandVerdict(False, "empty command")

    # Strip surrounding quotes shlex may have left attached in non-posix mode.
    tokens = [tok.strip('"').strip("'") for tok in tokens if tok.strip('"').strip("'")]
    if not tokens:
        return CommandVerdict(False, "empty command")

    head = _basename(tokens[0]).lower()
    second = tokens[1].lower() if len(tokens) > 1 else ""

    if head not in _READ_ONLY_COMMANDS and (head, second) not in _READ_ONLY_PAIRS:
        return CommandVerdict(False, f"'{head}' is not on the read-only whitelist")

    if head == "find":
        for token in tokens[1:]:
            if token.lower() in _FIND_FORBIDDEN:
                return CommandVerdict(False, f"'find' with {token} can modify the filesystem")

    if head == "git" and any(
        token.startswith(("-C", "-c", "--git-dir=", "--work-tree="))
        or token in {"--git-dir", "--work-tree"}
        for token in tokens[1:]
    ):
        return CommandVerdict(False, "git repository or configuration override requires approval")

    if head in _PATH_COMMANDS and not allow_outside:
        for token in tokens[1:]:
            if token.startswith("-"):
                if "=" not in token:
                    continue
                val = token.split("=", 1)[1].strip('\"\'')
            else:
                val = token
            if (val.startswith(("/", "\\", "~"))
                    or ".." in re.split(r"[\\/]", val)
                    or re.match(r"^[A-Za-z]:", val)):
                return CommandVerdict(False, "path argument is outside workspace")
            if cwd is not None and val:
                candidate = Path(cwd) / val
                try:
                    # 已存在的参数也要解析，避免无分隔符符号链接绕过。
                    if (any(char in val for char in ("/", "\\", "..", ":", "~"))
                            or candidate.exists() or candidate.is_symlink()):
                        resolve_in_workspace(cwd, val, allow_outside=False)
                except (SandboxError, OSError, ValueError):
                    return CommandVerdict(False, "path argument is outside workspace")

    for token in tokens[1:]:
        if not _SAFE_ARG_RE.match(token):
            return CommandVerdict(False, f"argument {token!r} contains unsafe characters")

    return CommandVerdict(True, f"'{head}' is a whitelisted read-only command")


def _basename(token: str) -> str:
    return re.split(r"[\\/]", token)[-1] or token


def command_head(command: str) -> str | None:
    """安全解析命令首词，返回小写 basename。"""
    try:
        tokens = shlex.split(command, posix=False)
    except ValueError:
        return None
    if not tokens:
        return None
    head = tokens[0].strip('\"\'')
    return _basename(head).lower() if head else None


def _split_segments(command: str) -> list[list[str]]:
    """Split a shell string on unquoted separators into cleaned token lists."""
    lexer = shlex.shlex(command, posix=False, punctuation_chars="|;&\n\r")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        raw_tokens = list(lexer)
    except ValueError:
        raw_tokens = re.split(r"\s+", command.strip())
    segments: list[list[str]] = []
    current: list[str] = []
    for raw in raw_tokens:
        if raw and all(ch in "|;&\n\r" for ch in raw):
            if current:
                segments.append(current)
                current = []
            continue
        cleaned = raw.strip('"').strip("'")
        if cleaned:
            current.append(cleaned)
    if current:
        segments.append(current)
    return segments


def _is_venv_executable(raw_exe: str) -> bool:
    parts = [part.lower() for part in re.split(r"[\\/]", raw_exe) if part]
    return any(part in _VENV_DIRS for part in parts[:-1])


def _pip_install_is_local(raw_exe: str, args: list[str]) -> bool:
    lower_args = [arg.lower() for arg in args]
    if _is_venv_executable(raw_exe) and "--system" not in lower_args:
        return True
    return any(
        arg in _LOCAL_PIP_FLAGS or arg.startswith(_LOCAL_PIP_PREFIXES)
        for arg in lower_args
    )


def _positional_args(args: list[str]) -> list[str]:
    return [arg.lower() for arg in args if not arg.startswith("-")]


def _segment_global_mutation_reason(tokens: list[str]) -> str | None:
    raw_exe = tokens[0]
    name = re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", _basename(raw_exe).lower())
    args = tokens[1:]
    lower_args = [arg.lower() for arg in args]
    positional = _positional_args(args)

    if re.fullmatch(r"pip(?:\d+(?:\.\d+)*)?", name):
        if positional[:1] == ["install"] and not _pip_install_is_local(raw_exe, args):
            return (
                "global Python package installation (`pip install`) modifies the "
                "environment outside the workspace and cannot be easily rolled back"
            )
        return None

    if re.fullmatch(r"(?:python(?:\d+(?:\.\d+)*)?|py)", name):
        for index, arg in enumerate(args):
            lower_arg = arg.lower()
            if lower_arg == "-m" and index + 1 < len(args):
                module = args[index + 1].lower()
                rest = args[index + 2:]
            elif lower_arg.startswith("-m") and len(lower_arg) > 2:
                module = lower_arg[2:]
                rest = args[index + 1:]
            else:
                continue
            if (
                (module == "pip" or module.startswith("pip."))
                and _positional_args(rest)[:1] == ["install"]
                and not _pip_install_is_local(raw_exe, rest)
            ):
                return (
                    "global Python package installation (`python -m pip install`) modifies "
                    "the environment outside the workspace and cannot be easily rolled back"
                )
            break
        return None

    if name == "uv":
        if positional[:2] == ["pip", "install"] and "--system" in lower_args:
            return (
                "global Python package installation (`uv pip install --system`) modifies "
                "the environment outside the workspace and cannot be easily rolled back"
            )
        return None

    if name == "npm":
        if positional[:1] and positional[0] in {"install", "i", "add"} and (
            "-g" in args
            or "--global" in lower_args
            or "--location=global" in lower_args
            or any(
                lower_args[i] == "--location" and i + 1 < len(lower_args) and lower_args[i + 1] == "global"
                for i in range(len(lower_args))
            )
        ):
            return (
                "global npm package installation (`npm install -g`) modifies the "
                "environment outside the workspace and cannot be easily rolled back"
            )
        return None

    if name == "pnpm":
        if positional[:1] and positional[0] in {"install", "i", "add"} and (
            "-g" in args or "--global" in lower_args
        ):
            return (
                "global pnpm package installation modifies the environment outside "
                "the workspace and cannot be easily rolled back"
            )
        return None

    if name == "yarn":
        if positional[:2] == ["global", "add"]:
            return (
                "global yarn package installation modifies the environment outside "
                "the workspace and cannot be easily rolled back"
            )
        return None

    if name in _SYSTEM_PACKAGE_MANAGERS and positional[:1] == ["install"]:
        return (
            f"system package installation (`{name} install`) modifies the global "
            "environment and cannot be easily rolled back"
        )

    return None


def global_env_mutation_reason(command: str) -> str | None:
    """Return an explanation if *command* modifies the global Python/Node/OS environment."""
    if not command or not command.strip():
        return None
    for segment in _split_segments(command):
        if reason := _segment_global_mutation_reason(segment):
            return reason
    return None


def should_auto_approve(tool: str, *, mode: ApprovalMode, command: str | None = None,
                        cwd: str | Path | None = None, allow_outside: bool = False) -> bool:
    """Return True when *tool* may run without asking the user."""
    if mode is ApprovalMode.AUTO:
        return not (tool == "run_shell" and command and global_env_mutation_reason(command))
    if mode is ApprovalMode.READ_ONLY:
        # Read-only mode permits inspection tools only, never writes or shells.
        return tool in {"list_files", "read_file", "search_files", "glob_files", "shell_output", "kill_shell"}
    # ASK mode: inspection is safe; writes and shells need explicit approval,
    # except whitelisted read-only shell commands.
    if tool in {"list_files", "read_file", "search_files", "glob_files", "shell_output", "kill_shell"}:
        return True
    if tool == "run_shell" and command:
        return classify_command(command, cwd=cwd, allow_outside=allow_outside).allowed
    return False


def describe_denial(tool: str, *, mode: ApprovalMode, command: str | None = None,
                    cwd: str | Path | None = None, allow_outside: bool = False) -> str:
    """Human-readable reason a tool was refused outright."""
    if mode is ApprovalMode.READ_ONLY:
        if tool in {"edit_file", "write_file"}:
            return "approval mode is read_only: file writes are disabled for this session"
        if tool == "run_shell":
            return "approval mode is read_only: shell execution is disabled for this session"
    if tool == "run_shell" and command:
        return global_env_mutation_reason(command) or classify_command(
            command, cwd=cwd, allow_outside=allow_outside
        ).reason
    return f"{tool} is not permitted in {mode.value} mode"

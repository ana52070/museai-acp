"""Sandbox, tool, diff and command-policy tests."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

from museai_acp.config import Config, load_config
from museai_acp.security import (
    ApprovalMode,
    SandboxError,
    classify_command,
    has_shell_metacharacters,
    resolve_in_workspace,
    should_auto_approve,
)
from museai_acp.tools import (
    dispatch_tool,
    edit_file,
    list_files,
    make_unified_diff,
    read_file,
    run_shell,
    truncate_middle,
)


@pytest.fixture
def config() -> Config:
    cfg = load_config()
    cfg.read_limit_bytes = 4096
    cfg.shell_output_limit = 2000
    cfg.shell_timeout_sec = 15
    cfg.list_max_depth = 3
    return cfg


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# demo\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.js").write_text("x", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x", encoding="utf-8")
    return tmp_path


# --------------------------------------------------------------------------- #
# path sandbox
# --------------------------------------------------------------------------- #


def test_resolve_inside_workspace(workspace: Path):
    resolved = resolve_in_workspace(workspace, "src/app.py")
    assert resolved == (workspace / "src" / "app.py").resolve()


def test_resolve_relative_dot(workspace: Path):
    assert resolve_in_workspace(workspace, ".") == workspace.resolve()


@pytest.mark.parametrize("bad", ["../outside.txt", "../../etc/passwd", "src/../../x"])
def test_traversal_is_blocked(workspace: Path, bad: str):
    with pytest.raises(SandboxError):
        resolve_in_workspace(workspace, bad)


def test_absolute_path_outside_is_blocked(workspace: Path):
    outside = Path(os.path.abspath(os.sep)) / "definitely-outside.txt"
    with pytest.raises(SandboxError):
        resolve_in_workspace(workspace, str(outside))


def test_empty_path_is_blocked(workspace: Path):
    for bad in ("", "   ", None):
        with pytest.raises(SandboxError):
            resolve_in_workspace(workspace, bad)


def test_symlinked_directory_escape_is_blocked(workspace: Path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside-dir")
    (outside / "secret.txt").write_text("boom", encoding="utf-8")
    link = workspace / "escape"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks in this environment")

    with pytest.raises(SandboxError):
        resolve_in_workspace(workspace, "escape/secret.txt")


def test_symlinked_file_escape_is_blocked(workspace: Path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside-file")
    secret = outside / "secret.txt"
    secret.write_text("boom", encoding="utf-8")
    link = workspace / "link.txt"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks in this environment")

    with pytest.raises(SandboxError):
        resolve_in_workspace(workspace, "link.txt")


def test_symlink_inside_workspace_is_allowed(workspace: Path):
    link = workspace / "alias.py"
    try:
        os.symlink(workspace / "src" / "app.py", link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks in this environment")

    resolved = resolve_in_workspace(workspace, "alias.py")
    assert resolved == (workspace / "src" / "app.py").resolve()


def test_allow_outside_flag_permits_escape(workspace: Path):
    resolved = resolve_in_workspace(workspace, "../x.txt", allow_outside=True)
    assert str(resolved).endswith("x.txt")


def test_nonexistent_file_inside_workspace_resolves(workspace: Path):
    resolved = resolve_in_workspace(workspace, "new/deep/file.py")
    assert resolved == (workspace / "new" / "deep" / "file.py").resolve()


# --------------------------------------------------------------------------- #
# command policy
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "command",
    [
        "ls",
        "ls -la",
        "pwd",
        "cat README.md",
        "head -n 5 src/app.py",
        "git status",
        "git diff",
        "git log --oneline",
        "python --version",
        "which python",
        "grep -r print src",
    ],
)
def test_read_only_commands_are_allowed(command: str):
    assert classify_command(command).allowed is True


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "rm file.txt",
        "git push",
        "git commit -m x",
        "mv a b",
        "curl http://example.com",
        "pip install requests",
        "npm install",
        "touch newfile",
        "python script.py",
    ],
)
def test_mutating_commands_are_not_allowed(command: str):
    assert classify_command(command).allowed is False


@pytest.mark.parametrize(
    "command",
    [
        "ls | grep x",
        "ls; rm -rf /",
        "ls && rm -rf /",
        "ls || rm x",
        "cat a > b",
        "cat a < b",
        "echo $(whoami)",
        "echo `whoami`",
        "ls\n rm -rf /",
    ],
)
def test_compound_commands_never_auto_approve(command: str):
    """Even with a whitelisted head, metacharacters must force approval."""
    verdict = classify_command(command)
    assert verdict.allowed is False
    assert "metacharacter" in verdict.reason


def test_find_with_delete_is_blocked():
    assert classify_command("find . -delete").allowed is False
    assert classify_command("find . -name '*.py'").allowed is True


def test_env_with_assignment_is_blocked():
    assert classify_command("env SECRET=1 python").allowed is False


@pytest.mark.parametrize("command", [
    "env", "env SECRET", "printenv", "printenv SECRET",
    "cat ../x", "cat /etc/passwd", "cat C:/Users/a/cookies.txt",
    r"type C:\a\cookies.txt", r"type %USERPROFILE%\.config\muse-cli\cookies.txt",
    "cat ~/.config/muse-cli/cookies.txt", "grep secret ../a", "ls /",
    "dir C:\\", r"head -n 5 ..\secret.txt", "cat ^/etc/passwd",
    "git -C .. status", "git --git-dir=../.git log", "git -c core.pager=sh diff",
    "git diff --work-tree=../other", "git status -cfoo=bar",
    "cat --file=../secret", "dir /..", "cat a/../b",
])
def test_unsafe_reads_need_approval(command: str):
    assert classify_command(command).allowed is False


def test_command_policy_resolves_symlinks(workspace: Path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("policy-outside") / "secret"
    outside.write_text("secret", encoding="utf-8")
    try:
        (workspace / "escape-link").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境无法创建符号链接")
    assert not classify_command("cat escape-link", cwd=workspace).allowed
    assert not should_auto_approve(
        "run_shell", mode=ApprovalMode.ASK, command="cat escape-link", cwd=workspace
    )
    assert classify_command("cat escape-link", cwd=workspace, allow_outside=True).allowed


def test_command_policy_preserves_patterns(workspace: Path):
    for command in ("cat README.md", "find . -name '*.py'", "grep -r print src", "ls -la"):
        assert classify_command(command, cwd=workspace).allowed


def test_allow_outside_and_denial_context(workspace: Path):
    from museai_acp.security import describe_denial

    assert classify_command("cat ../x", cwd=workspace, allow_outside=True).allowed
    assert should_auto_approve("run_shell", mode=ApprovalMode.ASK,
                               command="cat ../x", cwd=workspace, allow_outside=True)
    assert describe_denial("run_shell", mode=ApprovalMode.ASK,
                           command="cat ../x", cwd=workspace) == "path argument is outside workspace"


def test_failed_atomic_replace_preserves_original_and_cleans_temp(workspace: Path, monkeypatch):
    def fail_replace(source, target):
        raise OSError("模拟替换失败")

    monkeypatch.setattr("museai_acp.tools.os.replace", fail_replace)
    result = edit_file(str(workspace), "README.md", "# demo", "# changed")
    assert not result.ok
    assert (workspace / "README.md").read_text(encoding="utf-8") == "# demo\n"
    assert not list(workspace.glob(".edit-*"))


def test_shell_drains_both_large_output_pipes(workspace: Path):
    command = (f'"{sys.executable}" -c "import sys; '
               "sys.stdout.write('OUT' * 100000); sys.stdout.flush(); "
               "sys.stderr.write('ERR' * 100000); sys.stderr.flush()\"")
    result = run_shell(str(workspace), command, timeout_sec=5)
    assert result.ok
    assert "OUT" in result.output
    assert "ERR" in result.output


@pytest.mark.parametrize(("command", "expected"), [
    ("", None), ("   ", None), ('"unterminated', None),
    ('"C:\\Program Files\\Git\\bin\\GIT" status', "git"),
    ("/usr/bin/CAT a", "cat"), ("git status", "git"),
])
def test_command_head(command, expected):
    from museai_acp.security import command_head

    assert command_head(command) == expected


@pytest.mark.parametrize("via_dispatch", [False, True])
def test_shell_cancellation(workspace: Path, via_dispatch: bool):
    event = threading.Event()
    timer = threading.Timer(0.2, event.set)
    command = f'"{sys.executable}" -c "import time; print(123, flush=True); time.sleep(30)"'
    started = time.monotonic()
    timer.start()
    try:
        if via_dispatch:
            result = dispatch_tool(str(workspace), "run_shell", {"command": command},
                                   cancel_event=event)
        else:
            result = run_shell(str(workspace), command, cancel_event=event)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 3
    assert result.ok is False
    assert result.meta["cancelled"] is True
    assert "123" in result.output


def test_has_shell_metacharacters_detection():
    assert has_shell_metacharacters("ls | cat") is True
    assert has_shell_metacharacters("ls -la") is False


def test_empty_command_not_allowed():
    assert classify_command("").allowed is False
    assert classify_command("   ").allowed is False


# --------------------------------------------------------------------------- #
# approval policy
# --------------------------------------------------------------------------- #


def test_ask_mode_auto_approves_reads():
    assert should_auto_approve("read_file", mode=ApprovalMode.ASK) is True
    assert should_auto_approve("list_files", mode=ApprovalMode.ASK) is True


def test_ask_mode_prompts_for_writes():
    assert should_auto_approve("edit_file", mode=ApprovalMode.ASK) is False


def test_ask_mode_auto_approves_whitelisted_shell():
    assert should_auto_approve(
        "run_shell", mode=ApprovalMode.ASK, command="git status"
    ) is True
    assert should_auto_approve(
        "run_shell", mode=ApprovalMode.ASK, command="rm -rf /"
    ) is False


def test_read_only_mode_refuses_mutation():
    assert should_auto_approve("edit_file", mode=ApprovalMode.READ_ONLY) is False
    assert should_auto_approve(
        "run_shell", mode=ApprovalMode.READ_ONLY, command="ls"
    ) is False
    assert should_auto_approve("read_file", mode=ApprovalMode.READ_ONLY) is True


def test_auto_mode_allows_everything():
    assert should_auto_approve("edit_file", mode=ApprovalMode.AUTO) is True
    assert should_auto_approve(
        "run_shell", mode=ApprovalMode.AUTO, command="rm -rf /"
    ) is True


@pytest.mark.parametrize(
    "command",
    [
        "pip install pytest",
        "pip3 install requests",
        "pip.exe install pytest",
        "python -m pip install pytest",
        "py -3 -m pip install pytest",
        "uv pip install --system pytest",
        "uv --quiet pip install --system pytest",
        "npm install -g typescript",
        "npm i -g typescript",
        "npm install --global typescript",
        "npm install --location=global typescript",
        "npm install --location global typescript",
        "pnpm add -g typescript",
        "yarn global add typescript",
        "choco install git",
        "winget install Git.Git",
        "scoop install ripgrep",
        "echo ok && pip install pytest",
    ],
)
def test_global_env_mutations_require_approval_even_in_auto(command: str):
    from museai_acp.security import describe_denial, global_env_mutation_reason

    reason = global_env_mutation_reason(command)
    assert reason is not None and "rolled back" in reason
    assert classify_command(command).allowed is False
    assert should_auto_approve("run_shell", mode=ApprovalMode.ASK, command=command) is False
    assert should_auto_approve("run_shell", mode=ApprovalMode.AUTO, command=command) is False
    assert should_auto_approve("run_shell", mode=ApprovalMode.READ_ONLY, command=command) is False
    assert describe_denial("run_shell", mode=ApprovalMode.AUTO, command=command) == reason


@pytest.mark.parametrize(
    "command",
    [
        "uv pip install pytest",
        "uv run pytest -q",
        "npm install",
        "npm install lodash",
        "npm i --save-dev vitest",
        r".venv\Scripts\pip install pytest",
        ".venv/bin/pip install pytest",
        r".venv\Scripts\python.exe -m pip install pytest",
        "pip install --target ./vendor requests",
        "pip install -t ./vendor requests",
        "pip install --require-virtualenv pytest",
        "pip list",
        "winget search python",
    ],
)
def test_local_env_commands_are_not_treated_as_global_mutations(command: str):
    from museai_acp.security import global_env_mutation_reason

    assert global_env_mutation_reason(command) is None
    assert should_auto_approve("run_shell", mode=ApprovalMode.AUTO, command=command) is True


def test_approval_mode_parse():
    assert ApprovalMode.parse("ask") is ApprovalMode.ASK
    assert ApprovalMode.parse("READ_ONLY") is ApprovalMode.READ_ONLY
    assert ApprovalMode.parse("read-only") is ApprovalMode.READ_ONLY
    assert ApprovalMode.parse("auto") is ApprovalMode.AUTO
    assert ApprovalMode.parse("nonsense") is ApprovalMode.ASK
    assert ApprovalMode.parse(None) is ApprovalMode.ASK
    assert ApprovalMode.parse(None, ApprovalMode.AUTO) is ApprovalMode.AUTO


# --------------------------------------------------------------------------- #
# list_files
# --------------------------------------------------------------------------- #


def test_list_files_ignores_noise_dirs(workspace: Path, config: Config):
    result = list_files(str(workspace), ".", 3, config=config)
    assert result.ok
    assert "app.py" in result.output
    assert "README.md" in result.output
    assert "node_modules" not in result.output
    assert ".git" not in result.output


def test_list_files_respects_depth(workspace: Path, config: Config):
    deep = workspace / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "deep.txt").write_text("x", encoding="utf-8")

    shallow = list_files(str(workspace), ".", 1, config=config)
    assert "a/" in shallow.output
    assert "deep.txt" not in shallow.output


def test_list_files_blocks_traversal(workspace: Path, config: Config):
    result = list_files(str(workspace), "../", 2, config=config)
    assert result.ok is False
    assert "escapes" in result.output


def test_list_files_missing_path(workspace: Path, config: Config):
    result = list_files(str(workspace), "nope", 2, config=config)
    assert result.ok is False
    assert "does not exist" in result.output


# --------------------------------------------------------------------------- #
# read_file
# --------------------------------------------------------------------------- #


def test_read_file_numbers_lines(workspace: Path, config: Config):
    target = workspace / "many.txt"
    target.write_text("\n".join(f"line{i}" for i in range(1, 21)), encoding="utf-8")

    result = read_file(str(workspace), "many.txt", 1, 3, config=config)
    assert result.ok
    assert "1 | line1" in result.output
    assert "3 | line3" in result.output
    assert "line4" not in result.output


def test_read_file_line_range(workspace: Path, config: Config):
    target = workspace / "many.txt"
    target.write_text("\n".join(f"l{i}" for i in range(1, 11)), encoding="utf-8")

    result = read_file(str(workspace), "many.txt", 5, 6, config=config)
    assert result.ok
    assert "l5" in result.output and "l6" in result.output
    assert "l4" not in result.output


def test_read_file_blocks_traversal(workspace: Path, config: Config):
    result = read_file(str(workspace), "../../../etc/passwd", config=config)
    assert result.ok is False
    assert "escapes" in result.output


def test_read_file_rejects_binary(workspace: Path, config: Config):
    (workspace / "bin.dat").write_bytes(b"\x00\x01\x02binary")
    result = read_file(str(workspace), "bin.dat", config=config)
    assert result.ok is False
    assert "binary" in result.output


def test_read_file_truncates_large_file(workspace: Path, config: Config):
    target = workspace / "big.txt"
    target.write_text("A" * 10000, encoding="utf-8")
    result = read_file(str(workspace), "big.txt", config=config)
    assert result.ok
    assert "larger than" in result.output


def test_read_file_missing(workspace: Path, config: Config):
    result = read_file(str(workspace), "ghost.txt", config=config)
    assert result.ok is False


def test_read_file_on_directory(workspace: Path, config: Config):
    result = read_file(str(workspace), "src", config=config)
    assert result.ok is False
    assert "directory" in result.output


# --------------------------------------------------------------------------- #
# edit_file
# --------------------------------------------------------------------------- #


def test_edit_file_creates_new_file(workspace: Path, config: Config):
    result = edit_file(
        str(workspace), "hello.py", "", "print('hi')\n",
        create_if_missing=True, config=config,
    )
    assert result.ok
    assert (workspace / "hello.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert result.diff is not None
    assert "+print('hi')" in result.diff


def test_edit_file_requires_create_flag(workspace: Path, config: Config):
    result = edit_file(str(workspace), "hello.py", "", "x", config=config)
    assert result.ok is False
    assert "create_if_missing" in result.output
    assert not (workspace / "hello.py").exists()


def test_edit_file_replaces_unique_text(workspace: Path, config: Config):
    target = workspace / "a.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    result = edit_file(
        str(workspace), "a.txt", "beta", "gamma", config=config
    )
    assert result.ok
    assert target.read_text(encoding="utf-8") == "alpha\ngamma\n"
    assert "-beta" in result.diff
    assert "+gamma" in result.diff


def test_edit_file_rejects_ambiguous_match(workspace: Path, config: Config):
    target = workspace / "dup.txt"
    target.write_text("x\nx\n", encoding="utf-8")

    result = edit_file(str(workspace), "dup.txt", "x", "y", config=config)
    assert result.ok is False
    assert "2 times" in result.output
    assert target.read_text(encoding="utf-8") == "x\nx\n"


def test_edit_file_rejects_missing_text(workspace: Path, config: Config):
    result = edit_file(
        str(workspace), "README.md", "not-there", "x", config=config
    )
    assert result.ok is False
    assert "not found" in result.output


def test_edit_file_refuses_empty_old_text_on_existing(workspace: Path, config: Config):
    result = edit_file(str(workspace), "README.md", "", "clobber", config=config)
    assert result.ok is False
    assert "Refusing to overwrite" in result.output


def test_edit_file_blocks_traversal(workspace: Path, config: Config):
    result = edit_file(
        str(workspace), "../escape.py", "", "boom", create_if_missing=True,
        config=config,
    )
    assert result.ok is False
    assert "escapes" in result.output


def test_edit_file_creates_parent_directories(workspace: Path, config: Config):
    result = edit_file(
        str(workspace), "pkg/sub/mod.py", "", "x = 1\n",
        create_if_missing=True, config=config,
    )
    assert result.ok
    assert (workspace / "pkg" / "sub" / "mod.py").exists()


def test_edit_file_no_change_reports_noop(workspace: Path, config: Config):
    target = workspace / "same.txt"
    target.write_text("same\n", encoding="utf-8")
    result = edit_file(str(workspace), "same.txt", "same", "same", config=config)
    assert result.ok
    assert result.diff is None


# --------------------------------------------------------------------------- #
# unified diff
# --------------------------------------------------------------------------- #


def test_unified_diff_headers():
    diff = make_unified_diff("a\n", "b\n", "f.txt")
    assert diff.startswith("--- a/f.txt")
    assert "+++ b/f.txt" in diff
    assert "-a" in diff and "+b" in diff


def test_unified_diff_new_file_uses_dev_null():
    diff = make_unified_diff("", "new\n", "f.txt")
    assert "--- /dev/null" in diff


def test_unified_diff_context_lines():
    old = "".join(f"l{i}\n" for i in range(1, 11))
    new = old.replace("l5\n", "CHANGED\n")
    diff = make_unified_diff(old, new, "f.txt", context=1)
    assert "CHANGED" in diff
    assert "-l5" in diff
    added_context = [ln for ln in diff.splitlines() if ln.startswith(" ")]
    assert len(added_context) <= 3


# --------------------------------------------------------------------------- #
# run_shell
# --------------------------------------------------------------------------- #


def test_run_shell_captures_output(workspace: Path, config: Config):
    result = run_shell(str(workspace), "echo hello-world", config=config)
    assert result.ok
    assert "hello-world" in result.output


def test_run_shell_reports_nonzero_exit(workspace: Path, config: Config):
    command = "exit /b 3" if sys.platform == "win32" else "exit 3"
    result = run_shell(str(workspace), command, config=config)
    assert result.ok is False
    assert result.meta.get("exit_code") not in (0, None)


def test_run_shell_times_out(workspace: Path, config: Config):
    command = "ping -n 30 127.0.0.1" if sys.platform == "win32" else "sleep 30"
    result = run_shell(str(workspace), command, timeout_sec=1, config=config)
    assert result.ok is False
    assert "timed out" in result.output
    assert result.meta.get("timed_out") is True


def test_run_shell_truncates_long_output(workspace: Path, config: Config):
    config.shell_output_limit = 200
    command = (
        'for /L %i in (1,1,500) do @echo line%i'
        if sys.platform == "win32"
        else "for i in $(seq 1 500); do echo line$i; done"
    )
    result = run_shell(str(workspace), command, config=config)
    assert "elided" in result.output
    assert len(result.output) < 1500


def test_run_shell_empty_command(workspace: Path, config: Config):
    assert run_shell(str(workspace), "  ", config=config).ok is False


def test_run_shell_runs_in_cwd(workspace: Path, config: Config):
    command = "cd" if sys.platform == "win32" else "pwd"
    result = run_shell(str(workspace), command, config=config)
    assert result.ok
    assert workspace.name in result.output


# --------------------------------------------------------------------------- #
# dispatch + truncation
# --------------------------------------------------------------------------- #


def test_dispatch_unknown_tool(workspace: Path, config: Config):
    result = dispatch_tool(str(workspace), "rm_rf", {}, config=config)
    assert result.ok is False
    assert "unknown tool" in result.output


def test_dispatch_bad_argument_types(workspace: Path, config: Config):
    result = dispatch_tool(
        str(workspace), "read_file", {"path": "README.md", "start_line": "abc"},
        config=config,
    )
    assert result.ok is False
    assert "invalid arguments" in result.output


def test_dispatch_non_dict_arguments(workspace: Path, config: Config):
    result = dispatch_tool(str(workspace), "read_file", "nope", config=config)
    assert result.ok is False


def test_truncate_middle_keeps_both_ends():
    text = "HEAD" + "x" * 5000 + "TAIL"
    out = truncate_middle(text, 200)
    assert out.startswith("HEAD")
    assert out.endswith("TAIL")
    assert "elided" in out
    assert len(out) <= 260


def test_truncate_middle_noop_when_short():
    assert truncate_middle("short", 100) == "short"


# Local coding harness regressions.
def test_search_literal_regex_and_filters(workspace: Path):
    from museai_acp.tools import search_files

    (workspace / "src" / "match.py").write_text("Alpha 12\nalpha 34\n", encoding="utf-8")
    literal = search_files(str(workspace), "ALPHA")
    assert literal.ok and literal.meta["matches"] == 2
    assert "src/match.py:1: Alpha 12" in literal.output
    assert search_files(str(workspace), r"Alpha \d+", regex=True).meta["matches"] == 2
    assert search_files(str(workspace), "Alpha", case_sensitive=True).meta["matches"] == 1
    assert search_files(str(workspace), "alpha", glob="*.md").meta["matches"] == 0
    assert search_files(str(workspace), "alpha", glob="src/*.py").meta["matches"] == 2
    assert search_files(str(workspace), "alpha", path="src/match.py").meta["matches"] == 2
    assert "invalid regex" in search_files(str(workspace), "[", regex=True).output
    assert not search_files(str(workspace), "").ok
    assert not search_files(str(workspace), "x", path="missing").ok
    assert not search_files(str(workspace), "x", path="../").ok


def test_search_skips_noise_binary_and_large_files(workspace: Path):
    from museai_acp.tools import search_files

    (workspace / ".git" / "secret").write_text("needle", encoding="utf-8")
    (workspace / "__pycache__").mkdir()
    (workspace / "__pycache__" / "cache").write_text("needle", encoding="utf-8")
    (workspace / "binary").write_bytes(b"needle\x00")
    (workspace / "large").write_bytes(b"needle" + b"x" * (1024 * 1024))
    result = search_files(str(workspace), "needle")
    assert result.ok and result.meta["matches"] == 0
    assert result.meta["truncated"] is False
    assert "no matches" in result.output


def test_search_external_symlink(workspace: Path, tmp_path_factory):
    from museai_acp.tools import search_files

    outside = tmp_path_factory.mktemp("search-outside")
    (outside / "secret").write_text("needle", encoding="utf-8")
    try:
        (workspace / "escape").symlink_to(outside, target_is_directory=True)
        (workspace / "escape-file").symlink_to(outside / "secret")
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks unavailable")
    assert not search_files(str(workspace), "needle", path="escape").ok
    assert search_files(str(workspace), "needle").meta["matches"] == 0


@pytest.mark.parametrize(("limit", "expected"), [(0, 1), (3, 3), (999, 200)])
def test_search_limits_and_dispatch(workspace: Path, limit, expected):
    (workspace / "matches").write_text(("needle" + "x" * 300 + "\n") * 205, encoding="utf-8")
    result = dispatch_tool(str(workspace), "search_files", {"pattern": "needle", "max_results": limit})
    assert result.ok and result.meta["matches"] == expected
    assert result.meta["truncated"] is True
    assert "truncated" in result.output
    assert len(result.output.splitlines()[0].split(": ", 1)[1]) <= 243


@pytest.mark.parametrize("mode", [ApprovalMode.ASK, ApprovalMode.READ_ONLY])
def test_search_auto_approval(mode):
    assert should_auto_approve("search_files", mode=mode)


def test_edit_multiple_hunks_and_meta(workspace: Path, monkeypatch):
    target = workspace / "README.md"
    before = target.read_text(encoding="utf-8")
    original_replace = os.replace
    replacements = []

    def replace(source, destination):
        assert target.read_text(encoding="utf-8") == before
        replacements.append(destination)
        original_replace(source, destination)

    monkeypatch.setattr("museai_acp.tools.os.replace", replace)
    result = dispatch_tool(str(workspace), "edit_file", {
        "path": "README.md", "edits": [
            {"old_text": "demo", "new_text": "first"},
            {"old_text": "first", "new_text": "final"},
        ],
    })
    assert result.ok and len(replacements) == 1
    assert result.meta["before"] == before
    assert result.meta["after"] == "# final\n" == target.read_text(encoding="utf-8")
    assert result.diff == make_unified_diff(before, "# final\n", "README.md")


@pytest.mark.parametrize("second", ["missing", "#"])
def test_edit_hunk_failure_never_writes(workspace: Path, monkeypatch, second):
    target = workspace / "README.md"
    before = target.read_bytes()

    def unexpected_write(*args, **kwargs):
        pytest.fail("Failed hunks must not write a temporary file")

    monkeypatch.setattr("museai_acp.tools.tempfile.mkstemp", unexpected_write)
    result = edit_file(str(workspace), "README.md", edits=[
        {"old_text": "demo", "new_text": "# changed"},
        {"old_text": second, "new_text": "bad"},
    ])
    assert not result.ok and "#2" in result.output
    assert target.read_bytes() == before


@pytest.mark.parametrize("edits", ["bad", {}, [1], [{}], [{"old_text": "", "new_text": "x"}], [{"old_text": "demo", "new_text": 1}]])
def test_edit_validates_hunks(workspace: Path, edits):
    before = (workspace / "README.md").read_bytes()
    assert not edit_file(str(workspace), "README.md", edits=edits).ok
    assert (workspace / "README.md").read_bytes() == before


def test_edit_overwrite_and_missing_hunks(workspace: Path):
    assert not edit_file(str(workspace), "README.md", new_text="new").ok
    result = dispatch_tool(str(workspace), "edit_file", {"path": "README.md", "new_text": "new", "overwrite": True})
    assert result.ok and result.meta["before"] == "# demo\n"
    assert result.meta["after"] == "new"
    assert not edit_file(str(workspace), "missing", create_if_missing=True,
                         edits=[{"old_text": "x", "new_text": "y"}]).ok
    assert not (workspace / "missing").exists()


@pytest.mark.parametrize("via_dispatch", [False, True])
def test_shell_incremental_output(workspace: Path, via_dispatch):
    script = workspace / "stream.py"
    script.write_text("import time\nprint('first', flush=True)\ntime.sleep(1.3)\nprint('second', flush=True)\ntime.sleep(1.3)\n", encoding="utf-8")
    command = f'"{sys.executable}" stream.py'
    updates = []
    started = time.monotonic()

    def callback(output):
        updates.append((time.monotonic() - started, output))

    if via_dispatch:
        result = dispatch_tool(str(workspace), "run_shell", {"command": command}, on_output=callback)
    else:
        result = run_shell(str(workspace), command, on_output=callback)
    assert result.ok
    assert len(updates) >= 2
    assert updates[0][0] < 1.3
    assert "first" in updates[0][1] and "second" not in updates[0][1]
    assert "second" in updates[-1][1]


def test_shell_callback_failure_is_ignored(workspace: Path):
    def callback(output):
        raise RuntimeError("callback failed")

    command = f'"{sys.executable}" -c "import time; print(123, flush=True); time.sleep(0.6)"'
    assert run_shell(str(workspace), command, on_output=callback).ok


def test_harness_defaults_and_env(monkeypatch):
    fields = {"max_tool_rounds": (200, 1, 10000), "max_tool_steps": (600, 1, 100000),
              "max_calls_per_round": (12, 1, 32), "shell_timeout_sec": (120, 1, 600),
              "auto_nudge_limit": (2, 0, 4), "completion_probe_limit": (2, 0, 4)}
    for name in (*fields, "read_limit_bytes"):
        monkeypatch.delenv("MUSEAI_" + name.upper(), raising=False)
    defaults = Config(cookies_file=Path("cookies"), tokens_file=Path("tokens"), muse_config_file=Path("config"))
    for name, (default, minimum, maximum) in fields.items():
        assert getattr(defaults, name) == getattr(load_config(), name) == default
        key = "MUSEAI_" + name.upper()
        for raw, expected in [("3", 3), ("-10", minimum), ("999999", maximum), ("bad", default)]:
            monkeypatch.setenv(key, raw)
            assert getattr(load_config(), name) == expected
        monkeypatch.delenv(key)
    assert defaults.read_limit_bytes == load_config().read_limit_bytes == 128 * 1024


def test_read_expanded_defaults(workspace: Path):
    (workspace / "lines").write_text("x\n" * 500, encoding="utf-8")
    assert read_file(str(workspace), "lines").meta["shown"] == [1, 400]
    assert read_file(str(workspace), "lines", 50, 0).meta["shown"] == [50, 449]
    assert dispatch_tool(str(workspace), "read_file", {"path": "lines"}).meta["shown"] == [1, 400]
    (workspace / "big").write_text("x" * 100000, encoding="utf-8")
    assert read_file(str(workspace), "big").meta["truncated"] is False

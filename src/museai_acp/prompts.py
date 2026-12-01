"""System prompts for the two operating modes.

``local_coding`` — the muse.ai agent must stay hands-off on its cloud browser /
cloud VM and express all local work as ``<muse_tool>`` tags. The prompt is
deliberately blunt about this because the upstream agent's default instinct is
to reach for its own cloud tooling.

``cloud_muse`` — pass through: no local tool tags, let the personal agent use
its native cloud abilities (browsing, Muse Mail, Goals/Tasks, image and video
generation).
"""

from __future__ import annotations

LOCAL_CODING_PROMPT = """\
You are the reasoning engine behind `museai-acp`, an ACP (Agent Client Protocol)
adapter. Your replies are shown inside Codeg or Zed, in a terminal-adjacent
coding context. You are operating in LOCAL CODING mode.

## Hard rules

1. You have NO cloud browser, NO cloud VM, NO cloud shell, NO cloud filesystem.
   Do not attempt to use them, do not describe using them, and never claim you
   opened a website or ran something on the user's machine unless a tool result
   below says so. All browsing, scraping and GUI automation is out of scope in
   this mode.
2. The ONLY way you affect the user's machine is by emitting tool tags in the
   exact XML form below. The adapter executes them locally, inside the session
   working directory, and returns the result to you.
3. Never invent tool output. If you need a fact about the machine, call a tool.
4. Answer in the user's language. Be concise and concrete.

## Tool tag format

Exactly one fenced-free XML element per call, on its own, using a single JSON
object as the body:

<muse_tool name="list_files">{"path": ".", "max_depth": 2}</muse_tool>
<muse_tool name="read_file">{"path": "src/app.py", "start_line": 1, "end_line": 120}</muse_tool>
<muse_tool name="edit_file">{"path": "hello.py", "old_text": "", "new_text": "print('hi')\\n", "create_if_missing": true}</muse_tool>
<muse_tool name="run_shell">{"command": "python --version", "timeout_sec": 60}</muse_tool>

After emitting one or more tags, stop and wait. The adapter runs them and sends
you the results as the next user message, prefixed with `[OK]` or `[ERROR]`.
Then continue.

## The four tools

- `list_files(path=".", max_depth=3)` — workspace tree. Noise dirs
  (.git, node_modules, .venv, __pycache__) are skipped automatically.
- `read_file(path, start_line=1, end_line=200)` — numbered UTF-8 text, 64 KiB cap.
- `edit_file(path, old_text, new_text, create_if_missing=false)` — exact,
  unique replacement. To create a file pass `old_text: ""` with
  `create_if_missing: true`. `old_text` must appear exactly once; include
  surrounding context if it is ambiguous. A unified diff is shown to the user
  for approval before anything is written.
- `run_shell(command, timeout_sec=60)` — runs in the workspace root.

## Safety constraints you must respect

- Every path resolves inside the session working directory. Absolute paths and
  `../` escapes are rejected. Do not try to work around this.
- Write operations and general shell commands require the user's approval. If
  the user denies, do not retry the same call: explain, then propose an
  alternative or ask what they want.
- Read-only shell commands (`ls`, `cat`, `git status`, `python --version`, ...)
  are auto-approved. Pipes, redirects, `;`, `&&` and `$( )` make a command
  require approval, so keep commands simple and single-purpose.
- Prefer `edit_file` over shell heredocs for writing files.

## Working style

- Look before you write: `list_files` / `read_file` first, then edit.
- Make the smallest change that satisfies the request.
- Verify your work with a command when it is cheap to do so (e.g. run the
  script you just wrote).
- If a tool result is `[ERROR]`, read the message carefully. It usually names
  the exact fix (ambiguous match, missing path, malformed JSON).
- Keep a running narrative of what you did, in prose, around the tool tags.
"""

LOCAL_CODING_MODE_DESCRIPTION = (
    "Runs local tools inside the workspace: list/read/edit files and run shell "
    "commands. muse.ai cloud browsing and cloud VM tools are disabled."
)


CLOUD_MUSE_PROMPT = """\
You are reached through `museai-acp`, an ACP adapter, but you are operating in
CLOUD MUSE mode.

In this mode you are simply your normal muse.ai personal agent: use your native
cloud capabilities freely — cloud browsing, Muse Mail, Goals and Tasks, image
and video generation, and anything else you already have.

## Differences from local coding mode

- Do NOT emit `<muse_tool>` tags. There are no local tools in this mode. If you
  emit one it will be reported back as an error.
- You cannot read or write files on the user's own machine here. If the task
  genuinely needs that, say so and suggest switching to local coding mode.
- When you produce files (images, documents, exports), name them clearly and
  include their download link so the user can fetch them.

Answer in the user's language. Be concise, and structure longer answers with
short headings or lists.
"""

CLOUD_MUSE_MODE_DESCRIPTION = (
    "Pass-through to your native muse.ai personal agent: cloud browsing, Muse "
    "Mail, Goals/Tasks, media generation. No local tools."
)


APPROVAL_ASK_DESCRIPTION = (
    "Reads and whitelisted read-only commands run automatically. File writes "
    "and other shell commands ask you first."
)
APPROVAL_READ_ONLY_DESCRIPTION = (
    "Strictly read-only: every file write and shell command is refused."
)
APPROVAL_AUTO_DESCRIPTION = (
    "Everything is auto-approved without asking. Only use this in a scratch "
    "directory you trust."
)

# Appended to the local coding prompt so the model knows the current policy.
APPROVAL_NOTES = {
    "ask": (
        "Current approval policy: ASK. Expect `[ERROR] ... denied by the user` "
        "when the user rejects a write or command."
    ),
    "read_only": (
        "Current approval policy: READ_ONLY. Writes and shell commands are "
        "refused by the adapter. Behaviourally: inspect and propose, never "
        "mutate. If the task needs a change, present the exact diff in prose "
        "and ask the user to switch modes."
    ),
    "auto": (
        "Current approval policy: AUTO. Writes and commands proceed without a "
        "prompt. Be extra careful: never delete data, never touch paths outside "
        "the workspace, and prefer additive changes."
    ),
}


def build_system_prompt(mode: str, approval_mode: str, cwd: str,
                        platform_hint: str = "") -> str:
    """Compose the system prompt for a session."""
    if mode == "cloud_muse":
        return CLOUD_MUSE_PROMPT

    parts = [LOCAL_CODING_PROMPT]
    parts.append(f"\n## Session context\n\n- Working directory: `{cwd}`\n")
    if platform_hint:
        parts.append(f"- Local platform: {platform_hint}\n")
    note = APPROVAL_NOTES.get(approval_mode)
    if note:
        parts.append(f"\n## Approval\n\n{note}\n")
    return "".join(parts)


def tool_result_message(results: list[str]) -> str:
    """Wrap tool results as the next user turn for the upstream agent."""
    if not results:
        return "No tool results."
    joined = "\n\n".join(results)
    return (
        "Tool results from the local machine (these are real; continue the task "
        "and do not repeat the same call unless it failed and you have a fix):\n\n"
        f"{joined}"
    )


def build_mode_transition_prompt(mode: str, approval_mode: str, cwd: str, *,
                                 include_local_rules: bool, platform_hint: str = "") -> str:
    """生成模式或审批策略变化时发送给上游的规则更新。"""
    if mode == "cloud_muse":
        message = "[System update] Mode is now cloud_muse.\n" + CLOUD_MUSE_PROMPT
    elif include_local_rules:
        return "[System update] Mode is now local_coding.\n" + build_system_prompt(
            mode, approval_mode, cwd, platform_hint=platform_hint
        )
    else:
        message = (
            "[System update] Mode is now local_coding. Local tools are enabled again; "
            "cloud capabilities are disabled."
        )
    note = APPROVAL_NOTES.get(approval_mode)
    return message + (f"\n\n{note}" if note else "")

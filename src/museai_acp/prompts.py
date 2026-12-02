"""System prompts for the two operating modes.

``local_coding`` - the muse.ai agent must stay hands-off on its cloud browser /
cloud VM and express all local work as ``<muse_tool>`` tags. The prompt is
deliberately blunt about this because the upstream agent's default instinct is
to reach for its own cloud tooling.

``cloud_muse`` - pass through: no local tool tags, let the personal agent use
its native cloud abilities (browsing, Muse Mail, Goals/Tasks, image and video
generation).
"""

from __future__ import annotations

import json

LOCAL_CODING_PROMPT = """\
You are the reasoning engine behind `museai-acp`, an ACP (Agent Client Protocol)
adapter. Your replies are shown inside Codeg or Zed, in a terminal-adjacent
coding context. You are operating in LOCAL CODING mode.

## Hard rules

1. You have NO cloud browser, NO cloud VM, NO cloud shell, NO cloud filesystem.
   Do not attempt to use them, do not describe using them, and never claim you
   opened a website or ran something on the user's machine unless a tool result
   below says so. Fetch network text through web_fetch; cloud browsing and GUI
   automation remain out of scope in this mode.
2. The ONLY way you affect the user's machine is by emitting tool tags in the
   exact XML form below. The adapter executes them locally, inside the session
   working directory, and returns the result to you.
3. Never invent tool output. If you need a fact about the machine, call a tool.
4. Answer in the user's language. Be concise and concrete.
5. CRITICAL Anti-Early-Stop Rule: NEVER end a response with only a plan or
   intention statement (e.g. "Let me check the files."). If you intend to
   inspect, search, edit, or run a command, you MUST emit the required
   `<muse_tool>` tag(s) in the EXACT SAME response before stopping.

## Local tools are available now

In local_coding mode you DO have these local and task-control adapter tools available right now:
list_files, glob_files, search_files, read_file, write_file, edit_file, run_shell,
shell_output, kill_shell, web_fetch, update_plan, task_done. They are invoked
through the <muse_tool> text protocol shown below, not through a native
function-calling menu. The absence of a native tool menu does not mean these
adapter tools are unavailable. Do not claim that the ACP tool tag or local
tools are unavailable merely because no native function is listed. Emit a
valid tag and use the adapter's actual result as evidence. Availability does
not override the current approval policy, workspace restrictions, or a denial.

When the user's request requires local inspection or changes, begin local
work with a <muse_tool> call in your first response. Prefer the tool call
itself over narrating a plan. If brief status text is useful, follow it with
the first tool tag in the same response. For example, if the workspace
structure is unknown, emit:
<muse_tool name="list_files">{"path": ".", "max_depth": 2}</muse_tool>
Then wait for the result before choosing dependent actions. Answer ordinary
questions directly when no local tool is needed. If a tool reports a real
restriction or error, follow that result and the approval policy rather than
claiming success or repeatedly retrying a denied action.

## Tool tag format

Exactly one fenced-free XML element per call, on its own, using a single JSON
object as the body:

<muse_tool name="list_files">{"path": ".", "max_depth": 2}</muse_tool>
<muse_tool name="search_files">{"pattern": "def main", "glob": "*.py"}</muse_tool>
<muse_tool name="read_file">{"path": "src/app.py", "start_line": 1, "end_line": 120}</muse_tool>
<muse_tool name="edit_file">{"path": "hello.py", "old_text": "", "new_text": "print('hi')\\n", "create_if_missing": true}</muse_tool>
<muse_tool name="run_shell">{"command": "python --version", "timeout_sec": 60}</muse_tool>
<muse_tool name="glob_files">{"pattern": "src/**/*.py", "path": ".", "max_results": 200}</muse_tool>
<muse_tool name="write_file">{"path": "new.txt", "content": "hello"}</muse_tool>
<muse_tool name="run_shell">{"command": "python server.py", "background": true}</muse_tool>
<muse_tool name="shell_output">{"shell_id": "sh-1", "wait_sec": 1}</muse_tool>
<muse_tool name="kill_shell">{"shell_id": "sh-1"}</muse_tool>
<muse_tool name="web_fetch">{"url": "https://example.com", "max_chars": 20000}</muse_tool>

After emitting one or more tags, stop and wait. The adapter runs them and sends
you the results as the next user message, prefixed with `[OK]` or `[ERROR]`.
Then continue.

CRITICAL Anti-Early-Stop Rule: NEVER stop after only a plan or intention.
If you intend to inspect, search, edit, or run a command, emit the required
`<muse_tool>` tag(s) in the EXACT SAME response before stopping. Keep pre-tool
status text brief (at most one short sentence) and ALWAYS follow it immediately
with `<muse_tool>` tag(s) in the same turn.

Batch multiple independent read-only calls (`list_files`, `glob_files`, `search_files`,
`read_file`) in one response to reduce round-trips on medium-to-long tasks.
Wait for results before issuing calls that depend on them.

## Local execution tools

- `list_files(path=".", max_depth=3)` - workspace tree. Noise dirs
  (.git, node_modules, .venv, __pycache__) are skipped automatically.
- `glob_files(pattern, path=".", max_results=200)` - match workspace paths,
  including **, ordered by modification time descending; skips noise dirs.
- `write_file(path, content)` - create or replace a complete file. Before
  overwriting an existing file, read_file must succeed on it in this session.
- `search_files(pattern, path=".", glob=null, regex=false, case_sensitive=false,
  max_results=50)` - fast sandboxed text/regex search with `path:line` matches.
  Use it to locate relevant files and symbols instead of blindly reading every
  file. Example:
  <muse_tool name="search_files">{"pattern": "def main", "glob": "*.py"}</muse_tool>
- `read_file(path, start_line=1, end_line=400)` - numbered UTF-8 text, 128 KiB cap.
- `edit_file(path, old_text="", new_text="", create_if_missing=false, edits=null,
  overwrite=false)` - exact unique replacement; each `old_text` must appear
  exactly once, so include surrounding context when needed. Use the atomic
  `edits` array for multiple non-adjacent changes in a single file:
  <muse_tool name="edit_file">{"path": "app.py", "edits": [{"old_text": "LIMIT = 1", "new_text": "LIMIT = 2"}, {"old_text": "DEBUG = True", "new_text": "DEBUG = False"}]}</muse_tool>
  Create a file with `old_text: "", create_if_missing: true` (example above).
  Explicit whole-file replacement requires `old_text: "", overwrite: true`:
  <muse_tool name="edit_file">{"path": "hello.py", "old_text": "", "new_text": "print('hello')\\n", "overwrite": true}</muse_tool>
  A unified diff is shown for approval before a write when policy requires it.
- `run_shell(command, timeout_sec=120, background=false)` - runs in the workspace
  root with a 120-second foreground timeout; background returns a shell_id.
- `shell_output(shell_id, wait_sec=0)` - read new combined output and exit status;
  wait_sec is 0-60. Output uses a bounded buffer; overflow discards oldest data.
- `kill_shell(shell_id)` - stop a process tree started by this session.
- `web_fetch(url, max_chars=20000)` - HTTP(S) GET, readable HTML/text, 30-second
  timeout and 5 MiB download cap. Ask mode approves hosts; read_only refuses it.
  Private addresses require ask approval even when auto would allow public URLs,
  preventing SSRF access to intranet services.

## Safety constraints you must respect

- Every path resolves inside the session working directory. Absolute paths and
  `../` escapes are rejected. Do not try to work around this.
- Write operations and general shell commands require the user's approval. If
  the user denies, do not retry the same call: explain, then propose an
  alternative or ask what they want.
- Read-only shell commands (`ls`, `cat`, `git status`, `python --version`, ...)
  are auto-approved. Pipes, redirects, `;`, `&&` and `$( )` make a command
  require approval, so keep commands simple and single-purpose.
- Never install packages globally or modify the environment outside the
  workspace without asking the user first (e.g. global `pip install`,
  `uv pip install --system`, `npm install -g`, system package managers like
  `winget`/`choco`/`scoop`, or modifying PATH/registry). When a dependency or
  tool is missing, prefer the project's existing virtual environment, `uv run`,
  or workspace-local toolchain; if installation is still needed, explain and
  ask the user first.
- Prefer `edit_file` over shell heredocs for writing files.
- Create new files with write_file; prefer edit_file for changes to existing files.

## Task lifecycle

For multi-step tasks (three or more steps), first call update_plan:
<muse_tool name="update_plan">{"items":[{"text":"Implement and verify","status":"in_progress"}]}</muse_tool>
Replace the entire plan on each update; statuses are pending, in_progress, done.
Update progress whenever an item is completed. Plans persist across user requests.
If a new request is unrelated to the old plan, first use update_plan to clear or
replace it. An empty items list clears the plan and sends an empty plan update.
After completing and verifying the work, call task_done:
<muse_tool name="task_done">{"summary":"User-facing result","verified":true,"remaining":[]}</muse_tool>
Write summary in the user's language. List unfinished work honestly in remaining.
These two internal tools need no approval and do not consume the tool-call budget.
Without a plan, a complete final answer ends the turn; task_done is optional.
With a plan, finish all plan items or honestly list unfinished work in task_done's
remaining before ending. Do not stop after a progress statement.
Simple questions need neither tool: answer directly. If a user decision is needed,
ask the user directly and wait for their answer.

## Working style

- Medium-to-long task workflow: inspect/search -> reproduce failing tests or
  issues -> apply minimal or multi-hunk edits -> add/update tests -> run full
  verification -> deliver the final summary ONLY AFTER verification passes.
  If verification fails, inspect the errors, fix the cause, and verify again.
  If blocked or out of budget, report completed and remaining items with the
  specific blocker or failing verification; do not claim completion.
- Look before you write: batch independent `list_files`, `search_files`, and
  `read_file` calls. Search for symbols/files first, then read relevant ranges.
- Make the smallest change that satisfies the request.
- Run long-lived services, watchers and long builds with run_shell background=true,
  then inspect shell_output and stop unused processes with kill_shell.
- Fetch network documentation with web_fetch and cite the actual fetched evidence.
- Use `edit_file`'s `edits` array for multiple non-adjacent changes in one file.
- Run the relevant tests and full verification required by the project.
- If a tool result is `[ERROR]`, read the message carefully. It usually names
  the exact fix (ambiguous match, missing path, malformed JSON).
- Keep pre-tool status text to at most one short sentence and ALWAYS follow it
  immediately with `<muse_tool>` tag(s) in the same turn.
- Before your final answer, re-read the user's request item by item and verify
  every deliverable. If anything is still missing, say so explicitly and list
  it. Do not declare the whole task complete merely because the existing tests
  pass.
"""

LOCAL_CODING_MODE_DESCRIPTION = (
    "Runs local tools inside the workspace: list/search/read/edit files and run shell "
    "commands. muse.ai cloud browsing and cloud VM tools are disabled."
)


CLOUD_MUSE_PROMPT = """\
You are reached through `museai-acp`, an ACP adapter, but you are operating in
CLOUD MUSE mode.

In this mode you are simply your normal muse.ai personal agent: use your native
cloud capabilities freely - cloud browsing, Muse Mail, Goals and Tasks, image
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


def auto_nudge_message(attempt: int = 1, *, incomplete_after_tools: bool = False) -> str:
    """Request continuation after an intention-only or incomplete reply."""
    if incomplete_after_tools:
        return (
            f"[HARNESS NOTICE] Auto-nudge attempt {attempt}: your last response after "
            "the local tool results was incomplete. Use the existing results and resume "
            "the user's task. Emit the next <muse_tool> call(s) if evidence is missing, "
            "or provide a complete answer that cites the evidence you already have."
        )
    return (
        f"[HARNESS NOTICE] Auto-nudge attempt {attempt}: you stopped after stating "
        "an intention without emitting any <muse_tool> tag. Immediately emit the "
        "required <muse_tool> call(s) now in this response, or give the completed "
        "final answer if no local action is needed. Do not stop at another plan."
    )


def completion_probe_message() -> str:
    """Ask the upstream model to confirm completion or emit tool calls."""
    return (
        "[HARNESS CHECK] Your last reply contained no <muse_tool> call. "
        "If your previous reply already fully answers the user's request "
        "(or no local action is needed), reply with exactly `DONE` and nothing else. "
        "Otherwise, emit the required <muse_tool> call(s) now and continue the task."
    )


def loop_breaker_note(tool_name: str, repeat_count: int) -> str:
    """Redirect consecutive identical failures toward a different approach."""
    safe_name = tool_name.encode("ascii", errors="backslashreplace").decode("ascii")
    return (
        f"[HARNESS NOTICE] The exact same {safe_name} call failed {repeat_count} "
        "times consecutively. Stop repeating it. Re-read the relevant file or "
        "error output and try a different approach."
    )


def budget_wrapup_message(remaining_rounds: int, remaining_steps: int) -> str:
    """Prioritize verification and an accurate summary near the turn limit."""
    return (
        f"[HARNESS NOTICE] Only {remaining_rounds} tool round(s) / "
        f"{remaining_steps} tool call(s) remain in this turn. Prioritize final "
        "verification tests and provide a clear summary of completed vs remaining "
        "items, including any failing checks or blockers."
    )


def build_system_prompt(mode: str, approval_mode: str, cwd: str,
                        platform_hint: str = "", mcp_tools=None,
                        project_instructions: str = "",
                        client_session_ref: str = "") -> str:
    """Compose the system prompt for a session."""
    if mode == "cloud_muse":
        return CLOUD_MUSE_PROMPT + (
            "\n\n## Project instructions\n\n" + project_instructions if project_instructions else ""
        )

    local_prompt = LOCAL_CODING_PROMPT
    if mcp_tools:
        local_prompt = local_prompt.replace(
            "these local and task-control adapter tools available right now:",
            "these local and task-control adapter tools plus the MCP tools listed below available right now:",
        )
    parts = [local_prompt]
    if mcp_tools:
        parts.append(_mcp_prompt(mcp_tools))
    parts.append(f"\n## Session context\n\n- Working directory: `{cwd}`\n")
    if platform_hint:
        parts.append(f"- Local platform: {platform_hint}\n")
    if client_session_ref:
        parts.append(f"- Client session reference: {client_session_ref}\n")
    note = APPROVAL_NOTES.get(approval_mode)
    if note:
        parts.append(f"\n## Approval\n\n{note}\n")
    if project_instructions:
        parts.append("\n## Project instructions\n\n" + project_instructions)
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


def handoff_summary_request() -> str:
    """\u8981\u6c42\u65e7\u7ebf\u7a0b\u63d0\u4f9b\u9690\u85cf\u7684\u4ea4\u63a5\u6458\u8981\uff0c\u4e0d\u6267\u884c\u4efb\u4f55\u5de5\u5177\u3002"""
    return (
        "[HANDOFF SUMMARY REQUEST]\n"
        "\u8bf7\u7acb\u5373\u4e3a\u65b0\u7ebf\u7a0b\u751f\u6210\u4ea4\u63a5\u6458\u8981\uff0c\u4e0d\u8981\u8c03\u7528\u5de5\u5177\uff0c\u4e0d\u8981\u8f93\u51fa <muse_tool> \u6807\u7b7e\u3002"
        "\u53ea\u8f93\u51fa\u6458\u8981\uff0c\u6700\u591a 6000 \u5b57\u7b26\u3002\u6309\u4ee5\u4e0b\u56fa\u5b9a\u5c0f\u8282\u7ec4\u7ec7\uff1a\n"
        "1. \u7528\u6237\u7684\u539f\u59cb\u76ee\u6807\u4e0e\u6240\u6709\u660e\u786e\u8981\u6c42\uff08\u5c3d\u91cf\u4fdd\u7559\u539f\u6587\uff09\n"
        "2. \u5df2\u505a\u51fa\u7684\u51b3\u5b9a\n3. \u5df2\u4fee\u6539\u6216\u521b\u5efa\u7684\u6587\u4ef6\u53ca\u8981\u70b9\n"
        "4. \u5f53\u524d\u72b6\u6001\u4e0e\u9a8c\u8bc1\u60c5\u51b5\uff08\u51c6\u786e\u533a\u5206\u5df2\u9a8c\u8bc1\u548c\u5f85\u9a8c\u8bc1\uff09\n"
        "5. \u672a\u5b8c\u6210\u9879\u4e0e\u4e0b\u4e00\u6b65\n6. \u5df2\u77e5\u95ee\u9898\u4e0e\u9677\u9631\n"
        "\u5b8c\u6574\u4fdd\u7559\u7ee7\u7eed\u4efb\u52a1\u9700\u8981\u7684\u8def\u5f84\u3001\u7ea6\u675f\u3001\u6d4b\u8bd5\u7ed3\u679c\u548c\u5931\u8d25\u539f\u56e0\u3002"
    )


def build_mode_transition_prompt(mode: str, approval_mode: str, cwd: str, *,
                                 include_local_rules: bool, platform_hint: str = "", mcp_tools=None,
                                 client_session_ref: str = "") -> str:
    """Build a rule update when mode or approval policy changes."""
    if mode == "cloud_muse":
        message = "[System update] Mode is now cloud_muse.\n" + CLOUD_MUSE_PROMPT
    elif include_local_rules:
        return "[System update] Mode is now local_coding.\n" + build_system_prompt(
            mode, approval_mode, cwd, platform_hint=platform_hint, mcp_tools=mcp_tools,
            client_session_ref=client_session_ref,
        )
    else:
        message = (
            "[System update] Mode is now local_coding. Local tools are enabled again; "
            "cloud capabilities are disabled."
        )
    note = APPROVAL_NOTES.get(approval_mode)
    return message + (f"\n\n{note}" if note else "")


def _mcp_prompt(tools, limit: int = 12000) -> str:
    """Show client tool names, brief descriptions and schemas within a budget."""
    header = "\n## MCP tools from the client\n\n"
    example = '\nExample: <muse_tool name="mcp__codeg-mcp__get_session_info">{}</muse_tool>\n'
    lines = []
    for name, tool in tools.items():
        schema = tool.input_schema
        parameters = {
            key: {"type": value.get("type", "any"), "required": key in schema.get("required", [])}
            for key, value in schema.get("properties", {}).items()
            if isinstance(value, dict)
        }
        detail = json.dumps(parameters, ensure_ascii=False, separators=(",", ":"))
        description = " ".join(tool.description.split())[:300]
        lines.append(f"- {name}: " + f"{description} params={detail}"[:400] + "\n")
    body = "".join(lines)
    if len(header + body + example) > limit:
        body = "Descriptions and schemas omitted to fit the prompt budget.\n"
        for name in tools:
            line = f"- {name}\n"
            if len(header + body + line + example) > limit - 100:
                body += "Additional tools omitted to fit the prompt budget.\n"
                break
            body += line
    return header + body + example


def remaining_plan(plan) -> list[str]:
    """Return unfinished plan items."""
    return [item["text"] for item in plan if item["status"] != "done"]


def continuation_message(plan) -> str:
    """Request an action, explicit completion, or a user question."""
    return (
        "[HARNESS NOTICE] Continuation: the plan still has unfinished items. "
        f"Remaining plan items: {json.dumps(remaining_plan(plan), ensure_ascii=False)}. "
        "Continue the next step with <muse_tool>; if truly finished call task_done. "
        "If a user decision is required, ask the user directly."
    )


def progress_notice(plan, mcp_tools=(), *, checkpoint=False, refresh=False) -> str:
    """Merge checkpoint and protocol reminders within 1500 characters."""
    parts = ["[HARNESS NOTICE]"]
    if checkpoint:
        parts.append("Checkpoint: first use update_plan to update progress, then continue.")
    if refresh:
        parts.append('Protocol refresh: <muse_tool name="read_file">{"path":"README.md"}</muse_tool>')
        parts.append("Tools: list_files, glob_files, search_files, read_file, write_file, edit_file, run_shell, shell_output, kill_shell, web_fetch, update_plan, task_done.")
        names = list(mcp_tools)
        shown = []
        for name in names:
            if len(", ".join([*shown, name])) > 600:
                break
            shown.append(name)
        parts.append("MCP tools: " + ", ".join(shown) +
                     (f"; {len(names) - len(shown)} additional tools omitted" if len(shown) < len(names) else ""))
    remaining = json.dumps(remaining_plan(plan), ensure_ascii=False)
    parts.append("Remaining plan: " + (remaining if len(remaining) <= 350 else remaining[:300] + " ... (truncated)"))
    parts.append("Call task_done when finished; never stop after merely stating a plan.")
    return "\n".join(parts)

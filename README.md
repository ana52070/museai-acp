<div align="center">

# museai-acp

**Bring your own [muse.ai](https://muse.ai) personal agent into [Codeg](https://github.com/spacering-net/codeg), [Zed](https://zed.dev/acp), and any other ACP client.**

One local process · no public tunnel · no headless browser · your account, your quota

[![CI](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml/badge.svg)](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ana52070/museai-acp?sort=semver)](https://github.com/ana52070/museai-acp/releases)
[![npm](https://img.shields.io/npm/v/museai-acp.svg)](https://www.npmjs.com/package/museai-acp)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![LINUX DO](https://img.shields.io/badge/community-LINUX%20DO-f5a623.svg)](https://linux.do)

English · [简体中文](README.zh-CN.md)

</div>

---

`museai-acp` is an adapter that speaks the [Agent Client Protocol](https://agentclientprotocol.com)
(ACP v1, JSON-RPC over stdio) on one side and the muse.ai gateway on the other. Your editor gets a
coding agent with tool cards, permission dialogs and plans; muse.ai does the thinking; every file read,
edit and shell command runs **on your machine**, inside a sandbox you control.

> [!NOTE]
> Not to be confused with [`BrokkAi/muse-acp`](https://github.com/BrokkAi/muse-acp), which adapts
> **Meta Muse Code**, a terminal coding tool. This project adapts **Meta `muse.ai`**, the personal
> agent platform. Different upstream, different auth, different features.

## Contents

- [Highlights](#highlights)
- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Features in depth](#features-in-depth)
- [Client setup](#client-setup)
- [Configuration](#configuration)
- [Commands](#commands)
- [Security model](#security-model)
- [Risks and scope](#risks-and-scope)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Acknowledgements](#acknowledgements)
- [License](#license)

## Highlights

- **A real coding agent inside your editor.** Ten local tools — list, read, search, glob, write, edit,
  shell (foreground and background), shell output, kill, web fetch — rendered as native ACP tool cards
  with diff previews and approval prompts.
- **Built for long tasks.** Explicit plans (`update_plan`) synced to the client, explicit completion
  (`task_done`), automatic continuation while the plan still has open items, and generous per-request
  budgets (200 tool batches / 600 tool calls).
- **Automatic context compaction.** When a muse.ai thread grows past a threshold, the adapter asks for
  a structured handoff summary and continues on a fresh thread — like Claude Code's auto-compact.
  `/compact` and `/clear` are there when you want them.
- **Sessions survive restarts.** Conversations, plans and task state are persisted locally; ACP
  `session/load` replays the transcript and picks the task up where it stopped.
- **Your client's MCP servers, available to muse.ai.** stdio, Streamable HTTP and SSE servers passed in
  by Codeg or Zed are exposed as `mcp__<server>__<tool>` tools, gated by the same approval policy.
- **Project memory.** `AGENTS.md`, `CLAUDE.md` and `MUSE.md` are loaded from your workspace (up to the
  git root); `@file` references from the client are inlined into the prompt.
- **Two modes.** `local_coding` for work on your machine; `cloud_muse` as a pure pass-through to muse.ai's
  native cloud abilities (browsing, Muse Mail, Goals/Tasks, image generation).
- **Safe by default.** Realpath sandbox, read-only command whitelist, three approval policies, SSRF guard
  for `web_fetch`, and global package installs always require confirmation — even in `auto`.

The long-task harness was validated end-to-end against a real muse.ai account: multi-module refactors that
crossed the compaction threshold several times, a hard process kill mid-task followed by `session/load`
and a one-word "continue", and the client MCP bridge inside Codeg.

## Quick start

**1. Install** — no Python required; the npm package fetches a self-contained binary for your platform:

```bash
npm install -g museai-acp
museai-acp --version
```

**2. Log in** — paste your muse.ai session cookie (`hatch_sess`); it is verified before it is saved:

```bash
museai-acp login
```

**3. Connect your editor** — print a ready-to-paste Codeg configuration:

```bash
museai-acp print-codeg-config --npx
```

Open a folder in Codeg, start a session with the `museai-acp` agent, and send `/status` to confirm
the version, login state and connected MCP servers.

> [!TIP]
> No account yet? `museai-acp --mock` runs the full protocol — streaming, tool cards, permission
> prompts — against an offline mock upstream, so you can wire up a client first.

## How it works

```mermaid
flowchart LR
  subgraph client["ACP client · Codeg / Zed"]
    UI["chat · tool cards · plans<br/>permission dialogs"]
    MCPS["client MCP servers"]
  end

  subgraph proc["museai-acp · single process"]
    direction TB
    ACP["acp_server<br/>ACP v1 · sessions · approval · tool loop"]
    PARSE["parser<br/>streaming &lt;muse_tool&gt; parser"]
    TOOLS["tools · background · web<br/>sandboxed local tools"]
    HUB["mcp_hub<br/>MCP client bridge"]
    CTX["compaction · session_store<br/>handoff · persistence"]
    TX["transport · thread_pool<br/>muse-cli gateway · warm threads"]
  end

  subgraph up["upstream"]
    MUSE["muse.ai personal agent<br/>your account · your quota"]
  end

  UI <-->|"stdio · JSON-RPC 2.0"| ACP
  ACP --> PARSE
  ACP --> TOOLS
  ACP --> HUB <--> MCPS
  ACP --> CTX
  ACP --> TX -->|"Noise-XX over WSS"| MUSE
```

muse.ai has no native function calling for third-party tools, so in `local_coding` mode the agent is
instructed to express local work as text tags:

```xml
<muse_tool name="edit_file">{"path": "app.py", "edits": [{"old_text": "LIMIT = 1", "new_text": "LIMIT = 2"}]}</muse_tool>
```

The parser is a streaming state machine rather than a regex: it holds back any suffix that could still
become a tag, so half-written calls never flash into the chat, and turns each complete call into a real
ACP `tool_call` with a diff preview and an approval gate. Results go back to muse.ai as the next message,
prefixed `[OK]` or `[ERROR]`.

**Warm threads.** A fresh muse.ai thread is slower to produce its first token. On startup the adapter
pre-warms a small pool of scratch threads (default 1, max 2), so a new session starts on a warm one.
Measured on a real account: 1.8–3.8 s to first token warm versus 3.3–3.5 s cold. Every thread the
adapter creates is deleted on `session/close` or exit; `museai-acp cleanup` removes any left behind by
a crash.

## Features in depth

### Modes and approval policies

| Mode | What runs | Local tools | muse.ai cloud abilities |
| :--- | :--- | :---: | :---: |
| **`local_coding`** (default) | You talk to muse.ai; every file and shell action runs on your machine | ✅ | ❌ disabled by prompt |
| **`cloud_muse`** | Pure pass-through to the native cloud agent | ❌ | ✅ browsing, Muse Mail, Goals/Tasks, image generation |

| `approval_mode` | Reads | Whitelisted read-only shell | File writes | Other shell | Global installs |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`ask`** (default) | auto | auto | prompt | prompt | prompt |
| `read_only` | auto | auto | refused | refused | refused |
| `auto` | auto | auto | auto | auto | **prompt** |

Both are switchable mid-session from the client's selectors or with `/mode`.

### Local tools

| Tool | What it does |
| :--- | :--- |
| `list_files` | Workspace tree (default depth 3); skips `.git`, `node_modules`, `.venv`, `__pycache__`. |
| `read_file` | Numbered lines, default 1–400, 128 KiB cap. |
| `search_files` | Text or regex search with `path`, `glob` and case options; 50 matches by default. |
| `glob_files` | `**` patterns, newest first, up to 200 results. |
| `write_file` | Create or replace a file; replacing requires reading it first in the same session. |
| `edit_file` | Exact replacements, including atomic multi-hunk `edits`; diff preview before approval. |
| `run_shell` | Run a command in the workspace (default timeout 120 s, live output); `background: true` returns a `shell_id`. |
| `shell_output` | Incremental output, status and exit code of a background shell; can wait up to 60 s. |
| `kill_shell` | Terminate a background shell's whole process tree. |
| `web_fetch` | Fetch an HTTP(S) page as readable text (30 s timeout, 5 MiB download cap). |

Background shells: up to 8 per session, 1 MiB ring buffer each, all terminated when the session closes.
`/shells` lists them.

### Long-running tasks

- **Plans.** For multi-step work the agent calls `update_plan`; the plan appears in the client's plan
  view and persists across requests in the same session.
- **Explicit completion.** While a plan has unfinished items and the request has made progress, a
  tool-less reply does not end the turn — the adapter asks the agent to continue (up to 3 idle nudges).
  `task_done` ends the turn with a summary and an honest list of anything left.
- **Short-reply check.** A short reply with no tool call and no question gets a hidden confirmation probe:
  the agent either answers `DONE` (silently ends the turn) or emits the tool call it meant to make.
- **Budgets.** 200 tool batches and 600 tool calls per request, 12 calls per batch, with a progress
  checkpoint every 20 batches and a compact protocol refresh every 8.
- **Resilience.** Transient upstream errors retry with 1 s / 3 s / 8 s backoff, without ever re-sending
  a message the gateway already accepted. muse.ai interim *commentary* messages are merged into the reply
  instead of being mistaken for it, and every outgoing message is kept under the gateway's 64 KiB frame.

### Context compaction

The adapter tracks how much text each muse.ai thread carries. Past `MUSEAI_COMPACT_THRESHOLD_CHARS`
(default 240,000), at the next safe point between tool batches it:

1. asks the current thread for a structured handoff summary (goal and requirements, decisions, files
   changed, current state, next steps, pitfalls) — hidden from the chat;
2. falls back to a summary built from local state if that request fails;
3. continues on a fresh thread with the full rules, project instructions, MCP tool list, summary,
   remaining plan and the pending tool results, and deletes the old thread in the background.

The chat shows a one-line notice. `/compact` does this on demand; `/clear` starts over without a summary;
`/status` shows the current usage.

### Session persistence and recovery

Sessions are written atomically as JSON (the last 60 messages, plan, files touched, recent calls,
latest handoff summary) to `%LOCALAPPDATA%\museai-acp\sessions` on Windows or
`${XDG_STATE_HOME:-~/.local/state}/museai-acp/sessions` elsewhere. The adapter implements ACP
`session/list` and `session/load`: the client gets the transcript and plan replayed, and the next message
continues on a fresh thread seeded with a handoff. A persisted `auto` approval is reset to your configured
default on load. `/sessions` lists recent sessions for the current folder. Files older than 30 days or
beyond 200 are pruned; `MUSEAI_PERSIST_SESSIONS=0` turns the feature off.

### Client MCP servers

MCP servers that the client passes in `session/new` (stdio, Streamable HTTP, SSE) are connected per
session and exposed as `mcp__<server>__<tool>`, for example
`<muse_tool name="mcp__codeg-mcp__get_session_info">{}</muse_tool>`. Tools annotated `readOnlyHint` run
without a prompt under `ask`; others ask first; `read_only` allows only read-only tools. `/status` shows
each server's state, tool count and any connection error. Loopback endpoints bypass the system proxy.

### Project instructions and `@file` context

On session start the adapter loads `~/.museai-acp/AGENTS.md`, then `AGENTS.md`, `CLAUDE.md` and
`MUSE.md` from the workspace up to the git root (16 KiB per file, 32 KiB total), and re-injects them
after every compaction. `/memory` lists what was loaded; `/memory reload` refreshes it.

`@file` references from the client arrive as ACP resources: embedded text is inlined, links to small text
files inside the workspace are read and inlined, and anything larger is referenced so the agent can
`read_file` it.

### What `cloud_muse` can do

Verified on a real account, one prompt per capability: web browsing (fetched a page and returned its
heading), Goals/Tasks, Muse Mail, and image generation (~21 s). Video generation is not claimed.
Image turns are slow, so give your client a generous timeout.

## Client setup

### Codeg

```bash
museai-acp print-codeg-config --npx     # npm distribution (recommended), no Python
museai-acp print-codeg-config           # uvx, pointing at a local checkout
museai-acp print-codeg-config --mock    # offline, no account
```

Paste the output into **Codeg → Settings → Agents → Add custom agent → JSON** (or the **分发信息 (JSON)**
box when editing an existing agent). The npm form:

```json
{
  "id": "museai-acp",
  "name": "museai-acp (muse.ai)",
  "version": "0.2.0",
  "distribution": {
    "npx": { "package": "museai-acp@0.2.0", "args": [], "env": {} }
  }
}
```

The version is pinned on purpose, so a later release cannot silently change what an existing config
runs. Click **安装** once after adding it; Codeg installs the package and the version badge clears.

<details>
<summary>Notes learned the hard way</summary>

- `npx` distributions take `package` plus optional `args`/`env` — no `cmd` key.
- `uvx` needs a local path, not the bare name: the Python package is not on PyPI.
- A `binary` distribution requires an `archive` URL; a bare local command is rejected with HTTP 422.
- If the version check still shows "未安装" after installing, restart Codeg (it caches its npm prefix).

</details>

### Zed

In `~/.config/zed/settings.json`:

```json
{
  "agent_servers": {
    "museai-acp": { "command": "museai-acp", "args": [], "env": {} }
  }
}
```

### Any other ACP client

Point it at `museai-acp` as the agent command. It speaks ACP v1 over stdio: one JSON-RPC 2.0 message per
line on stdout, all logging on stderr.

## Configuration

Every setting is an environment variable, so it can be set in the client's `env` block.

<details open>
<summary><b>General</b></summary>

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `MUSEAI_MODE` | `local_coding` | Initial mode: `local_coding` or `cloud_muse`. |
| `MUSEAI_APPROVAL_MODE` | `ask` | Initial approval policy: `ask`, `read_only`, `auto`. |
| `MUSEAI_ALLOW_OUTSIDE_CWD` | `false` | Escape hatch for the path sandbox. Leave it off. |
| `MUSEAI_PROJECT_INSTRUCTIONS` | `true` | Load `AGENTS.md` / `CLAUDE.md` / `MUSE.md`. |
| `MUSEAI_PERSIST_SESSIONS` | `true` | Persist sessions and advertise `session/load` and `session/list`. |
| `MUSEAI_STATE_DIR` | platform default | Where sessions are stored. |
| `MUSEAI_MOCK` | `false` | Same as `--mock`. |
| `MUSEAI_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |

</details>

<details>
<summary><b>Long tasks and context</b></summary>

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `MUSEAI_MAX_TOOL_ROUNDS` | `200` | Tool batches per request (1–10000). |
| `MUSEAI_MAX_TOOL_STEPS` | `600` | Tool calls per request (1–100000); plan/completion tools excluded. |
| `MUSEAI_MAX_CALLS_PER_ROUND` | `12` | Calls executed per batch (1–32); the rest are deferred. |
| `MUSEAI_MAX_IDLE_CONTINUES` | `3` | Consecutive no-progress continuations while a plan is open. |
| `MUSEAI_AUTO_NUDGE_LIMIT` | `2` | Nudges for "said it, didn't do it" replies outside a plan (0–4). |
| `MUSEAI_COMPLETION_PROBE_LIMIT` | `2` | Hidden `DONE` confirmation probes per turn (0–4, 0 disables). |
| `MUSEAI_CHECKPOINT_ROUNDS` | `20` | Progress checkpoint interval in batches (0 disables). |
| `MUSEAI_PROTOCOL_REFRESH_ROUNDS` | `8` | Compact protocol reminder interval in batches (0 disables). |
| `MUSEAI_COMPACT_THRESHOLD_CHARS` | `240000` | Auto-compaction threshold (0 disables; `/compact` still works). |
| `MUSEAI_MAX_TOOL_RESULT_CHARS` | `20000` | Per-result cap before it is sent upstream. |
| `MUSEAI_MAX_TOOL_BATCH_BYTES` | `32000` | Byte budget shared by one batch of tool results. |
| `MUSEAI_MAX_UPSTREAM_MESSAGE_BYTES` | `60000` | Hard cap for any single upstream message (gateway frame limit). |

</details>

<details>
<summary><b>Tools</b></summary>

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `MUSEAI_READ_LIMIT_BYTES` | `131072` | Byte cap for `read_file`. |
| `MUSEAI_SHELL_TIMEOUT_SEC` | `120` | Default and maximum timeout for `run_shell` (1–600); also the MCP call timeout. |
| `MUSEAI_SHELL_OUTPUT_LIMIT` | `8000` | Characters of shell (and MCP) output kept. |
| `MUSEAI_LIST_MAX_DEPTH` | `3` | Ceiling for `list_files` depth. |
| `MUSEAI_MCP_CONNECT_TIMEOUT_SEC` | `15` | Connection timeout per client MCP server. |

</details>

<details>
<summary><b>Upstream and network</b></summary>

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `MUSEAI_WARM_POOL_SIZE` | `1` | Warm threads to keep (0 disables, max 2). |
| `MUSEAI_WARM_POOL_IDLE_TTL_SEC` | `600` | Idle time before a warm thread is retired. |
| `MUSEAI_WARM_POOL_READY_TIMEOUT_SEC` | `90` | How long a warm-up may take. |
| `MUSEAI_MIN_INTERVAL_MS` | `800` | Minimum gap between upstream requests. |
| `MUSEAI_REPLY_TIMEOUT_SEC` | `240` | Longest wait for a completed reply. |
| `MUSEAI_FIRST_TOKEN_TIMEOUT_SEC` | `120` | Longest wait for any reply. |
| `MUSEAI_REPLY_POLL_SEC` | `1.0` | Poll interval while a reply streams. |
| `MUSEAI_COMMENTARY_GRACE_SEC` | `30` | Accept a commentary-only reply after this much silence. |
| `MUSEAI_PROXY` | auto | Upstream proxy; defaults to `HTTPS_PROXY`, then the Windows system proxy. |
| `MUSEAI_NO_PROXY` | — | Set to `*` to force a direct connection. |
| `MUSE_COOKIES_FILE` | muse-cli default | Override the cookie file location. |
| `MUSE_CLI_CONFIG_DIR` | `~/.config/muse-cli` | Override muse-cli's config directory. |

</details>

## Commands

### CLI

| Command | Effect |
| :--- | :--- |
| `museai-acp` | Run the ACP agent over stdio (what clients launch). |
| `museai-acp login` / `whoami` / `logout` | Save and verify, check, or remove the muse.ai login. |
| `museai-acp print-codeg-config [--npx\|--mock]` | Print a Codeg agent configuration. |
| `museai-acp cleanup [--dry-run\|--all]` | Delete leftover scratch threads (by default only those older than 10 minutes). |
| `museai-acp --selftest` | Offline checks plus a live login check; JSON output, non-zero exit on failure. |
| `museai-acp --mock` | Run against the offline mock upstream. |

### Slash commands (in the chat)

| Command | Effect |
| :--- | :--- |
| `/status` | Version, mode, approval, limits, context usage, MCP servers, instructions, background shells, login. |
| `/mode local_coding` \| `/mode cloud_muse` | Switch mode. |
| `/compact` | Compact the context now and continue on a fresh thread. |
| `/clear` | Drop the context and plan and start a fresh thread. |
| `/memory` \| `/memory reload` | Show or reload project instructions. |
| `/sessions` | Recent saved sessions for this folder. |
| `/shells` | Background shells with command, status and runtime. |
| `/clear-pool` | Delete warm threads and rebuild the pool. |
| `/help` | Slash commands and local tools. |

## Security model

- **Path sandbox.** Every path is resolved with `realpath` and must stay inside the session folder;
  `../` traversal and symlinks pointing outside are rejected after link resolution.
- **Read-only whitelist.** `ls`, `cat`, `grep`, `git status`, `python --version` and similar run without a
  prompt in `ask` only after path validation. Anything containing `|`, `;`, `&&`, `>`, `$()` or backticks
  is never auto-approved.
- **Writes are previewed.** Edits show their hunks before approval and are applied atomically.
- **Global environment changes always ask.** `pip install` outside a virtualenv, `uv pip install --system`,
  `npm install -g`, `choco`/`winget`/`scoop install` require confirmation even in `auto`.
- **SSRF guard.** `web_fetch` refuses private, loopback and link-local targets in `auto` and asks in `ask`;
  redirects are checked hop by hop. Names that resolve only into `198.18.0.0/15` (TUN/fake-ip proxies) are
  treated as public.
- **No credential exposure.** Cookies and tokens never enter a prompt, a log line or a client message;
  sensitive keys in client metadata are redacted.
- **Bounded blast radius.** Per-request budgets, truncated output, and process trees killed on timeout,
  cancellation or session close.

## Risks and scope

> [!WARNING]
> `museai-acp` reaches muse.ai through an **unofficial, reverse-engineered gateway** (via `muse-cli`).
> It is not endorsed by Meta or muse.ai and may stop working at any time.

- **Personal, interactive use only.** One person, one account. Not for batch jobs, multiple users or a
  production backend.
- **Be gentle with the API.** Defaults are conservative: one request at a time, an 800 ms minimum gap,
  bounded retries, no retry on authentication errors.
- **Your quota, your responsibility.** Every prompt spends your own allowance.
- **The sandbox protects your files, not your account.** It limits what the model can do locally; it does
  not make the upstream service trustworthy.
- **`auto` means auto.** Use it only in a folder you are happy to have modified.

## Troubleshooting

<details>
<summary><b>Login succeeds but chats time out</b></summary>

You are probably behind a proxy. `curl_cffi` (used by `muse-cli`) ignores the Windows system proxy on its
own; the adapter sets it at the libcurl level from `MUSEAI_PROXY`, `HTTPS_PROXY`/`ALL_PROXY`, or the
Windows registry. Check `/status` and `museai-acp --selftest`.

</details>

<details>
<summary><b>Codeg still runs an old version after updating a local checkout</b></summary>

With a `uvx` distribution pointing at a folder, uv reuses the built wheel while the version number is
unchanged. Delete the `archive-v0` entries containing `museai_acp` under `uv cache dir`, then run
`uv cache clean museai-acp`, and start a new session.

</details>

<details>
<summary><b><code>npm install</code> warns that install scripts were skipped</b></summary>

That is fine. If npm blocks the postinstall (`--ignore-scripts`, `allow-scripts`, or `npx`), the launcher
downloads the binary on first run. Behind a proxy the installer honours `HTTPS_PROXY`;
`MUSEAI_ACP_RELEASE_BASE` points it at a mirror. Downloads resume after dropped connections and are
verified against the published SHA-256.

</details>

<details>
<summary><b>Scratch threads left in my muse.ai account</b></summary>

A crash or a killed process cannot clean up after itself. Run `museai-acp cleanup --dry-run` to see them
and `museai-acp cleanup` to delete them.

</details>

## Development

```bash
git clone https://github.com/ana52070/museai-acp
cd museai-acp
uv sync --all-extras
uv run ruff check .
uv run pytest -q
uv run museai-acp --selftest
uv run python scripts/e2e_codeg_browser.py   # offline E2E replay, no account needed
```

Alternative installs: `uv tool install git+https://github.com/ana52070/museai-acp@v0.2.0` (Python 3.11+).
Prebuilt binaries are published for Windows x64, macOS Intel, macOS Apple Silicon and Linux x64.

<details>
<summary>Source layout</summary>

```
src/museai_acp/
  acp_server.py      ACP lifecycle, modes, approval, tool loop, slash commands
  transport.py       thin adapter over muse-cli's Noise gateway, retries, reply assembly
  thread_pool.py     warm thread pool and guaranteed cleanup
  parser.py          streaming <muse_tool> parser
  tools.py           local tools and unified diffs
  background.py      background shells with bounded output
  web.py             web_fetch with SSRF guard
  mcp_hub.py         client MCP bridge
  compaction.py      handoff summaries, size budgets
  session_store.py   session persistence
  project_context.py project instructions and @file expansion
  security.py        path sandbox, command policy
  prompts.py         system prompts and harness notices
  config.py          environment configuration
  cli.py, selftest.py, mock_gateway.py, proxy.py, auth.py
```

</details>

## Acknowledgements

- [**LINUX DO**](https://linux.do) — thanks to the LINUX DO community for the discussion, feedback and
  encouragement that shaped this project. 感谢 L 站的佬友们！
- [nikships/muse-cli](https://github.com/nikships/muse-cli) — the Noise-XX WebSocket transport this
  adapter is built on.
- [www222fff/muse2api](https://github.com/www222fff/muse2api) — the warm-thread idea.
- [Agent Client Protocol](https://agentclientprotocol.com) and its Python SDK, and the
  [Model Context Protocol](https://modelcontextprotocol.io) Python SDK.
- [Codeg](https://github.com/spacering-net/codeg) and [Zed](https://zed.dev) for being great ACP clients.

## License

[MIT](LICENSE). muse.ai, Meta and other names are trademarks of their respective owners; this project is
an independent, unofficial client.

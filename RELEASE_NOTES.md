# museai-acp v0.2.0

**A feature release for long-running tasks.** Connect muse.ai personal agents to ACP clients such as Codeg and Zed, with client MCP bridging, explicit task plans, context compaction, session recovery, and local tools.

This release includes all changes since v0.1.6, including reliability, security, and installer improvements previously marked as 0.1.7 in the code. **v0.1.7 was not formally released; those changes ship together in v0.2.0.**

---

## Highlights

- **Codeg / client MCP bridge.** Connect to stdio, Streamable HTTP, and SSE servers supplied by the ACP client, exposing tools as `mcp__<server>__<tool>`. Calls follow `readOnlyHint` and the current approval policy; closing a session cleans up connections and subprocesses. `/status` shows connection status.
- **Explicit plans and long-task continuation.** `update_plan` synchronizes plans with the client; `task_done` reports completion and remaining work. Execution continues automatically when a plan has unfinished items and the turn made execution progress. Defaults per user request are **200 rounds / 600 execution tool calls**, with at most 12 calls per round. Planning and completion tools do not consume the cumulative call budget. Progress is checked every 20 rounds, and the tool protocol is refreshed every 8 rounds.
- **Context compaction and thread rotation.** At the default threshold of **240000 characters**, a safe-point handoff summarizes context, switches upstream threads, and reinjects rules, MCP tools, plans, and pending content. Failed summarization falls back to a local summary. `/compact` compacts immediately, `/clear` clears context and plans, and `/status` shows usage.
- **Project instructions and file context.** Load global `~/.museai-acp/AGENTS.md` and project `AGENTS.md`, `CLAUDE.md`, and `MUSE.md` files. Use `/memory` to inspect instructions and `/memory reload` to reload them. ACP embedded resources and workspace `@file` references embed readable text into context.
- **Session persistence and recovery.** Support `session/load`, `session/list`, and `/sessions`. Recovery replays conversation and plans, then continues through a handoff in a new upstream thread. JSON writes are atomic. Retention is capped at 200 sessions within 30 days, with the latest 60 messages per session and up to 8 KiB per message.
- **New local tools.** `glob_files` matches files; `write_file` creates or overwrites files, requiring a prior read and a diff before overwriting. `run_shell` supports background tasks managed through `shell_output`, `kill_shell`, and `/shells`. `web_fetch` extracts webpage text with size limits and SSRF checks. Existing `search_files`, atomic editing, and streaming shell support are also included.
- **Completion probes.** Outside mock mode, a short response without tool calls can trigger a hidden probe. `DONE` ends silently; other results continue execution or display follow-up content, reducing premature stops.

## Install

```bash
npm install -g museai-acp@0.2.0

# Python users
uv tool install --force git+https://github.com/ana52070/museai-acp@v0.2.0
museai-acp --version
museai-acp --selftest
```

On first run, the npm package downloads the matching GitHub Release binary. The postinstall script can download it in advance; when install scripts are disabled, the launcher handles the download. The installer supports proxies, resumable downloads, concurrent installation locks, atomic replacement, and SHA-256 verification.

## Quick start

```bash
museai-acp login
museai-acp whoami
museai-acp print-codeg-config

# Offline tool loop without an account
museai-acp --mock
```

## Logging in

After signing in to muse.ai, copy the `hatch_sess` cookie, run `museai-acp login`, and paste it. Login validates the cookie before saving it. `whoami` checks it again; `logout` removes local credentials.

## Configuration

The following environment variables are new or changed in this release. See the [README](README.md#configuration) for other settings.

| Environment variable | Default | Meaning |
| :--- | :--- | :--- |
| `MUSEAI_MAX_TOOL_ROUNDS` | `200` | Tool-round limit per user request; range 1–10000. |
| `MUSEAI_MAX_TOOL_STEPS` | `600` | Cumulative execution-call budget; range 1–100000. Denials, failures, and parse errors count; planning and completion tools do not. |
| `MUSEAI_MAX_CALLS_PER_ROUND` | `12` | Call limit per round; range 1–32. |
| `MUSEAI_AUTO_NUDGE_LIMIT` | `2` | Continuations for intent and post-tool fragments; range 0–4; 0 disables them. |
| `MUSEAI_COMPLETION_PROBE_LIMIT` | `2` | Hidden completion probes; range 0–4; 0 disables them. |
| `MUSEAI_MAX_IDLE_CONTINUES` | `3` | Limit on consecutive plan-driven continuations without progress. |
| `MUSEAI_CHECKPOINT_ROUNDS` | `20` | Progress checkpoint interval; 0 disables it. |
| `MUSEAI_PROTOCOL_REFRESH_ROUNDS` | `8` | Tool-protocol refresh interval; 0 disables it. |
| `MUSEAI_COMPACT_THRESHOLD_CHARS` | `240000` | Automatic compaction threshold in characters; 0 disables automatic compaction while keeping `/compact` available. |
| `MUSEAI_MAX_TOOL_RESULT_CHARS` | `20000` | Upstream character budget per tool result; minimum 256. |
| `MUSEAI_MAX_TOOL_BATCH_BYTES` | `32000` | Shared UTF-8 byte budget for a batch of tool results; range 4096–60000. |
| `MUSEAI_MAX_UPSTREAM_MESSAGE_BYTES` | `60000` | UTF-8 byte limit per upstream message; range 8192–65000. |
| `MUSEAI_COMMENTARY_GRACE_SEC` | `30` | Wait time when commentary is not followed by a final message. |
| `MUSEAI_MCP_CONNECT_TIMEOUT_SEC` | `15` | MCP connection timeout in seconds; range 1–120. |
| `MUSEAI_PROJECT_INSTRUCTIONS` | `true` | Load project instructions; set to `0` to disable. |
| `MUSEAI_PERSIST_SESSIONS` | `true` | Persist sessions; set to `0` to disable storage and load/list capability declarations. |
| `MUSEAI_STATE_DIR` | See below | Custom session-storage directory. |

The default session directory is `%LOCALAPPDATA%\museai-acp\sessions` on Windows and `${XDG_STATE_HOME:-~/.local/state}/museai-acp/sessions` on other platforms. Files contain visible conversation and task state. Use `MUSEAI_STATE_DIR` to select a controlled location.

## Verification for this release

Local environment: Windows 11, Python 3.12.13. The following results were recorded during release preparation.

| Check | Result |
| :--- | :--- |
| `.venv/Scripts/python -m ruff check .` | Passed, with no lint errors. |
| `.venv/Scripts/python -m pytest -q` | **890 passed, 1 skipped in 201.45 seconds**. The skipped assertion applies to proxies on non-Windows platforms; the local proxy-related npm test failure did not recur in this run. |
| `.venv/Scripts/python -m museai_acp --selftest` | **11 passed, 0 failed, 0 skipped**, `ok: true`, including the login check. |
| `uv lock --check` | Passed; Python metadata, module version, npm package, and lockfile all use `0.2.0`. |
| Repeated MCP timeout cleanup and concurrent installation checks | 5 consecutive rounds with 3 cases each: **15 passes**. |
| Repeated MCP startup timeout and log-collision checks | 5 consecutive rounds with 3 cases each: **15 passes**. A controlled startup delay reproduced a subprocess leak in the old implementation; cleanup passed after the fix. |

PR CI covers Python 3.11, 3.12, and 3.13 on Windows, macOS, and Linux, plus wheel/sdist build and installation checks.

## Fixed

- **Upstream disconnects and duplicate execution.** Retryable errors use 1 / 3 / 8 second backoff. Accepted messages resume polling from the original baseline instead of being dispatched again. WebSocket reconnection, streaming rewrite deduplication, and recovery of incomplete replies after tool results are improved.
- **Commentary handling.** Intermediate commentary is no longer mistaken for a final response. Its useful text and tool calls are merged into the final response, with duplicate tool calls in the same batch deduplicated.
- **Upstream 64 KiB frame limit.** Tool results share a batch byte budget. A unified send entry point limits messages to 60000 UTF-8 bytes by default, avoiding the 65535-byte transport-frame limit. Large tool-result batches in short threads no longer cause unnecessary compaction by themselves.
- **Handoff summary cleanup.** Only complete tool-call blocks are removed. Literal mentions of `<muse_tool>` in summaries are preserved as escaped text so subsequent handoff content is retained.
- **Fake-IP proxy compatibility.** `web_fetch` supports HTTP proxies and TUN environments where domains resolve only to `198.18.0.0/15`, while still blocking private IP literals and mixed private-address resolution. Loopback MCP endpoints bypass proxies.
- **Global installation approval.** Detected global package installations require approval even in `auto` mode. Restoring a session resets persisted `auto` mode to the current configured default policy.
- **Cancellation, streaming order, and cleanup.** All cancellation paths emit terminal tool notifications, and shell cancellation propagates downstream. FIFO text updates precede tool notifications. Shutdown thread cleanup, orphan cleanup, and hot-pool replenishment after authentication failures are fixed.
- **Security and installer.** Shell path and environment-variable checks, command-head-scoped persistent approvals, atomic editing, and streaming tool-tag parsing are hardened. npm downloads gain concurrency locks, atomic staging, and SHA-256 sidecars, with matching checksums uploaded to Releases. Set `MUSEAI_ACP_REQUIRE_SHA256=1` to require verification.
- **Cross-platform cleanup and installation races.** Windows now waits for subprocess exit after MCP connection timeouts. Stale installation locks are reclaimed serially while locks held by live installers are preserved, preventing duplicate installs by concurrent launchers. Test archive padding is placed inside the archive for compatibility with GNU tar's strict gzip checks.
- **MCP startup handoff and intermittent tests.** After the SDK takes ownership of processes and streams, the connection timeout includes startup time, avoiding subprocess leaks caused by cancellation during startup handoff. An outer timeout also bounds connection initialization. Redaction tests check metadata fields directly, avoiding false positives from short test keys colliding with random thread IDs.

## Upgrade notes

- **npm users should reinstall.** After the v0.2.0 GitHub Release assets and npm package are available, run `npm install -g museai-acp@0.2.0`, confirm that `museai-acp --version` reports `0.2.0`, and restart the ACP client session.
- **Existing budget settings remain active.** Review and adjust client environment variables such as `MUSEAI_MAX_TOOL_STEPS`. New defaults apply only when no explicit value is configured.
- **Troubleshooting stale local-path wheels with uvx.** If `uvx --from <local-path> museai-acp` still runs old code, run `uv cache dir` to locate the cache root. Under `archive-v0`, find the cache directory containing `museai_acp` and delete that specific directory. Then run `uv cache clean museai-acp`, rerun the command, and verify the version.

## Known limitations

- The upstream relies on the unofficial muse.ai gateway in `muse-cli`; protocol changes require adaptation.
- `cloud_muse` passes requests through upstream. Local tools and the client MCP bridge are used in `local_coding`; ACP-transport MCP servers are not yet supported.
- Session recovery uses bounded local records and summaries to continue in a new upstream thread. History beyond the retention limits cannot be replayed in full. Compaction is capped at 3 times per round.
- Image and audio prompt content is not yet supported; binary attachments are shown as resource metadata.

## Thanks

- [nikships/muse-cli](https://github.com/nikships/muse-cli): Noise-XX WebSocket transport.
- [www222fff/muse2api](https://github.com/www222fff/muse2api): hot-session-pool inspiration.
- [agentclientprotocol/python-sdk](https://github.com/agentclientprotocol/python-sdk): ACP v1 SDK.

## License

MIT.

## 中文摘要

- v0.2.0 汇总 v0.1.6 之后的改动，包含未正式发布的 v0.1.7 改进。
- 新增客户端 MCP 桥接、显式计划与长任务续推、上下文压缩、项目指令和会话恢复。
- 新增文件、后台 shell 与网页工具，并改进连接超时、取消清理、安全审批和 npm 安装可靠性。
- 默认每次请求最多 200 轮、600 次执行调用；已有环境变量配置继续生效。
- npm 用户安装 `museai-acp@0.2.0` 后核对版本并重启客户端；uvx 旧缓存排障见 Upgrade notes。
- 本地工具与 MCP 桥接使用 `local_coding`；图片、音频提示和 ACP transport MCP 暂不支持。

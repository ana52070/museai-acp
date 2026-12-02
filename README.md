# museai-acp

[![CI](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml/badge.svg)](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml)
[![Release](https://github.com/ana52070/museai-acp/actions/workflows/release.yml/badge.svg)](https://github.com/ana52070/museai-acp/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

**An ACP (Agent Client Protocol) adapter that puts your own [muse.ai](https://muse.ai) personal agent inside [Codeg](https://github.com/spacering-net/codeg) and [Zed](https://zed.dev/acp) — no public tunnel, no headless browser, one process.**

`museai-acp` reuses [nikships/muse-cli](https://github.com/nikships/muse-cli)'s Noise-XX WebSocket transport, borrows the warm-thread idea from [www222fff/muse2api](https://github.com/www222fff/muse2api), and speaks ACP v1 over stdio, while spending *your own* muse.ai quota from *your own* account.

Measured on a real account (Windows 11, proxied, 3 samples each): a cold thread answers its first
token in **3.3–3.5 s**, a pre-warmed one in **1.8–3.8 s** — a median improvement of **1.17×**. The warm
pool is worth keeping, but the widely-repeated "20–40 s cold" figure did not hold on this gateway and
is not claimed here.

> **Not to be confused with [`BrokkAi/muse-acp`](https://github.com/BrokkAi/muse-acp).** That project adapts **Meta Muse Code**, a terminal coding tool. This one adapts **Meta `muse.ai`**, the personal AI agent platform. Different upstream, different auth, different features — the two are unrelated beyond both emitting ACP.

---

## What it does

Two modes, switched at any time from the client:

| Mode | What runs | Local tools | muse.ai cloud abilities |
| :--- | :--- | :--- | :--- |
| **`local_coding`** (default) | You talk to the muse.ai agent, but all file and shell work happens **on your machine** 通过 10 个本地适配工具 | ✅ `list_files`, `read_file`, `search_files`, `glob_files`, `write_file`, `edit_file`, `run_shell`, `shell_output`, `kill_shell`, `web_fetch` | ❌ explicitly forbidden by prompt |
| **`cloud_muse`** | Pure pass-through: the native container-free cloud agent does the work | ❌ | ✅ browsing, Muse Mail, Goals/Tasks, image generation — all four verified live, see below |

Three approval policies:

| `approval_mode` | Reads | Whitelisted read-only shell | File writes | Other shell |
| :--- | :--- | :--- | :--- | :--- |
| **`ask`** (default) | auto | auto | **prompt** | **prompt** |
| `read_only` | auto | auto | refused | refused |
| `auto` | auto | auto | auto | auto |

### Local tools and long-task behavior

| Tool | Capability |
| :--- | :--- |
| `list_files` | Lists the workspace directory tree (default depth 3). |
| `read_file` | Reads numbered text lines; defaults to lines 1–400 with a 128 KiB byte cap. |
| `search_files` | Searches text or regex inside the workspace, with `path`, `glob`, and case-sensitivity options; returns up to 50 matches by default. |
| `edit_file` | Applies exact text replacements and supports an `edits` array for atomic multi-hunk edits in one file; whole-file replacement requires an explicit `overwrite=true`. |
| `run_shell` | 在工作区运行命令；前台默认超时 120 秒并推送快照，`background=true` 立即返回 `shell_id`。 |
| `glob_files` | `pattern` 支持 `**`，跳过噪声目录，按修改时间倒序返回；默认最多 200 条，超限显示总数。 |
| `write_file` | 创建或整体覆盖文件；覆盖前必须在本会话通过 `read_file` 读取，审批与 `edit_file` 一致并展示 diff。 |
| `shell_output` | 按 `shell_id` 增量读取合并输出、状态及退出码，`wait_sec` 可等待 0–60 秒。 |
| `kill_shell` | 结束当前会话启动的指定后台进程树，自动放行。 |
| `web_fetch` | 抓取 HTTP(S) 网页并提取可读文本；30 秒超时、5 MiB 下载上限，默认返回 20000 字符。 |

后台 shell 每会话最多同时运行 8 个，每个输出缓冲最多 1 MiB，超限丢弃最旧内容并提示；关闭、替换或退出会话时结束全部进程树。`/status` 显示运行中的 shell，`/shells` 显示全部 shell 的命令、状态、运行时长和退出码。长服务、监听和长构建使用 `background=true`，再用 `shell_output` 检查。

`web_fetch` 在 `ask` 模式逐次询问，可按主机选择“始终允许”（仅本会话）；`read_only` 拒绝，`auto` 自动允许公网地址。私有、回环及链路本地地址必须在 `ask` 中批准，`auto` 拒绝，防止 SSRF 访问内网。重定向逐跳校验，不继承其他私有主机的授权。环境代理保持生效，兼容 `NO_PROXY` 中的 `[::1]`；当请求实际经 HTTP(S) 代理发出（匹配代理环境变量且未被 `NO_PROXY` 绕过）时跳过对本地 fake-ip DNS 结果的私网拦截，但仍拒绝或询问私有 IP 字面量及 `localhost` / `*.localhost` / `*.local` 主机名。

网络暂时故障最多重试 3 次，退避 1、3、8 秒并显示提示，取消可立即打断退避。消息已发送后发生轮询断线时，重连继续读取原回复，避免重复发送。认证失败直接报告。恢复持久化会话时，若原审批为 `auto` 而配置默认不是 `auto`，重置为默认策略并提示，可在客户端审批设置重新启用。

一次用户请求默认最多执行 200 批工具调用、累计处理 600 个执行工具调用；每批最多处理前 12 个调用。`update_plan` 和 `task_done` 不占累计调用预算，也不需要审批。超出单批上限的调用留待后续批次；接近硬上限时提醒模型完成验证并整理结果。每 20 批发送检查点，要求先更新计划再继续；每 8 批重新注入精简工具协议，提醒中包含本会话 MCP 工具名。

`local_coding` 的多步骤任务先用 `update_plan` 建立计划，每完成一项更新进度。计划跨同一会话的用户请求保留；新请求与旧计划无关时，先用 `update_plan` 清空（`items: []`）或替换计划，清空时客户端收到空计划更新。创建计划后，应完成全部计划项，或用 `task_done` 如实列出 `remaining` 并输出最终摘要。仅当计划仍有未完成项且本次请求已执行工具或有效更新计划时，适配器才要求继续执行；遇到向用户提问则等待回答。默认连续无进展续推最多 3 次，真实执行工具或有效更新计划后清零，耗尽后显示手动发送 `continue` 的提示。其余情况保留原来的意图与工具后片段识别：默认连续 nudge 最多 2 次、每次用户请求合计最多 4 次。若非 mock 上游返回长度不超过 600 字符（去空白）的无工具调用非提问回复且未命中 nudge，适配器会发送隐藏的完成确认探针（默认每轮最多 `MUSEAI_COMPLETION_PROBE_LIMIT=2` 次）：回复 `DONE` 即静默结束本轮且不写入客户端消息与本地历史，若输出工具调用或后续内容则继续执行或展示。没有未完成计划时，工具后的完整最终答案直接结束，`task_done` 可选；本次请求未用工具的完整回答也不会被旧计划触发续推。内置离线 mock 跳过意图与片段重试及完成确认探针；`cloud_muse` 继续透传。

Like file reads, `search_files` is auto-approved inside the path sandbox under both `ask` and `read_only` policies. For multi-hunk edits, the approval dialog previews each requested hunk in order, and the completed result reports the full before-and-after file contents.

### What `cloud_muse` can actually do

Verified on a real account, one prompt per capability:

| Capability | Result | What it demonstrated |
| :--- | :--- | :--- |
| Web browsing | ✅ works | Fetched `https://example.com` and returned its `<h1>` text ("Example Domain") |
| Goals / Tasks | ✅ works | Listed them correctly (the account's lists happened to be empty) |
| Muse Mail | ✅ works | Named its real interface: `muse-mail` with `mailbox`, `messages`, `attachments`, `threads`, `owners` |
| Image generation | ✅ works | Completed in ~21 s and offered a follow-up |

Video generation is **not** claimed: it was not tested, and the account used could not confirm it.

Two caveats that matter in practice: image generation turns are slow (20 s+), so a client with a short
timeout may give up before the answer lands; and a scratch thread's cleanup can arrive while the
gateway is still finishing such a turn, which is why `session/close` retries a busy delete instead of
leaking the thread.

---

## Architecture

```mermaid
flowchart LR
  subgraph client["ACP client (Codeg / Zed)"]
    UI[chat UI<br/>tool cards · permission dialog]
  end

  subgraph proc["museai-acp  (single process)"]
    direction TB
    ACP["acp_server.py<br/>ACP v1 over stdio<br/>JSON-RPC 2.0"]
    PIPE["parser.py<br/>streaming &lt;muse_tool&gt; parser"]
    POOL["thread_pool.py<br/>warm thread pool (0-2)"]
    SAFE["security.py<br/>realpath sandbox<br/>command whitelist"]
    TOOLS["tools.py<br/>5 atomic tools<br/>unified diff"]
    TX["transport.py<br/>min interval · error classes"]
  end

  subgraph up["upstream"]
    GATE["muse-cli gateway<br/>Noise-XX over WSS"]
    MUSE["muse.ai personal agent<br/>(your account, your quota)"]
  end

  UI <-->|stdout: JSON-RPC<br/>stderr: logs| ACP
  ACP --> PIPE
  ACP --> POOL
  ACP --> SAFE --> TOOLS
  POOL --> TX
  ACP --> TX
  TX -->|protobuf frames| GATE --> MUSE
```

### The warm-thread trick

A fresh muse.ai thread has to spin up its context before it can answer; a thread that has already been
touched skips that. The measured difference on a real account is modest (1.8–3.8 s warm vs 3.3–3.5 s
cold for the first token), but it is consistent, and it removes the worst-case tail rather than just
the average. So on startup `museai-acp` asynchronously creates `MUSEAI_WARM_POOL_SIZE` (default 1, max 2)
scratch side chats and sends each one throwaway message. When a client opens a session, it gets a warm
thread immediately and the pool refills in the background. Every thread the adapter creates is deleted
on `session/close` or process exit — including retrying the delete when the gateway reports the session
is still mid-message — so your real muse.ai conversation list stays clean.

### Why tool tags instead of the cloud sandbox

In `local_coding` mode the muse.ai agent is told, in the system prompt, to express local work as XML tags:

```xml
<muse_tool name="edit_file">{"path": "hello.py", "old_text": "", "new_text": "print('hi')\n", "create_if_missing": true}</muse_tool>
```

`parser.py` is a streaming state machine, not a regex: it holds back any suffix that could still become `<muse_tool`, so half-written tags never flash into the chat body, then emits each call as a real `tool_call` update with edit diff previews for approval.

Additional `<muse_tool>` examples for workspace search and atomic multi-hunk edits:

```xml
<muse_tool name="search_files">{"pattern":"def main","path":".","glob":"*.py"}</muse_tool>
<muse_tool name="edit_file">{"path":"app.py","edits":[{"old_text":"LIMIT = 1","new_text":"LIMIT = 2"},{"old_text":"DEBUG = True","new_text":"DEBUG = False"}]}</muse_tool>
```

---

## Install

**No Python needed.** The npm package downloads a self-contained binary for your platform:

```bash
npx museai-acp --version                    # try it without installing
npm install -g museai-acp                   # or install it
```

CI provides four prebuilt platforms:

| Platform | Release identifier |
| :--- | :--- |
| Windows x64 | `windows-x86_64` |
| macOS Intel | `darwin-x86_64` |
| macOS Apple Silicon | `darwin-aarch64` |
| Linux x64 | `linux-x86_64` |

Windows ARM64 (`windows-aarch64`) and Linux ARM64 (`linux-aarch64`) currently have no CI
prebuilt artifacts. Build from source or use the Python/`uv` installation below.
The installer downloads a ~23 MB tarball, checks its byte count and verifies the `.sha256`
sidecar when the Release includes one. A process lock serializes concurrent downloads and
installation to prevent races.

If you would rather use Python (or want to run from source), that path still works:

```bash
uv tool install git+https://github.com/ana52070/museai-acp@v0.2.0
```

Requires **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/). Either way,
[`muse-cli`](https://github.com/nikships/muse-cli) ships as a library dependency for the Noise-XX
transport; you do **not** need its command-line tool.

### Which install to pick

Measured cold start, median of 5 runs on Windows 11 (`--version`, i.e. process start + import):

| Method | Cold start | Notes |
| :--- | :--- | :--- |
| `node` + bundled binary (onedir) | **~270 ms** | what the npm package installs |
| `python -m museai_acp` (venv) | ~218 ms | fastest, but needs Python installed |
| `uvx --from …` (warm cache) | ~330 ms | what a `uvx`-configured client runs |
| PyInstaller onefile | ~1157 ms | rejected: it unpacks 23 MB on every start |

So the npm path costs a few tens of milliseconds over a hand-made Python environment and saves the
user from installing one. That is the trade it is meant to make — it is not faster than Python, and the
docs should not pretend otherwise.

### Behind a proxy, or offline

The npm installer honours `npm_config_https_proxy` / `HTTPS_PROXY`, and
`MUSEAI_ACP_RELEASE_BASE` lets you point it at a mirror instead of GitHub:

```bash
MUSEAI_ACP_RELEASE_BASE=https://my-mirror.example/museai-acp/v0.2.0 npm install -g museai-acp
```

The download resumes across dropped connections: a 40 MB body over an unreliable link is fetched in
retries with a `Range` header rather than restarted from zero, and a truncated file is rejected before
it is unpacked.

If the download fails — blocked host, no network — the install still succeeds and prints the URL and
the exact path to drop the binary into. Nothing about a failed download breaks `npm install`.

The binary is **not** delivered only by the postinstall. If npm blocks install scripts — `--ignore-scripts`,
`--strict-allow-scripts`, or `npx museai-acp`, none of which run it — the launcher downloads the binary
itself on first run and says so once. That matters because npm's own docs state that a future release
will block unreviewed install scripts by default.

### Log in

```bash
museai-acp login           # paste a session cookie; verified before it is saved
museai-acp whoami          # check the stored login against muse.ai
museai-acp logout          # delete it
```

`login` asks for **one cookie** — `hatch_sess` — and proves it works before writing anything:

1. It calls `POST https://muse.ai/api/auth/check`, exactly like the gateway does.
2. Then `GET https://muse.ai/api/session` to resolve your personal VM.
3. Only if both succeed does it write `~/.config/muse-cli/cookies.txt`
   (`%USERPROFILE%\.config\muse-cli\` on Windows), mode `0600`, keeping one `.bak`.

So a `login` that reports success means the login **actually works** — it is not just a file write.
A failed attempt never touches an existing login, so you cannot lock yourself out by pasting a stale
value.

**Where to get the cookie.** Open <https://muse.ai> in a browser and log in, then:

| Browser | Where |
| :--- | :--- |
| Chrome / Edge / Brave | F12 → Application → Cookies → `https://muse.ai` |
| Firefox | F12 → Storage → Cookies → `https://muse.ai` |
| Safari | Develop → Show Web Inspector → Storage → Cookies |

Copy the `hatch_sess` **value**, or select the whole cookie list and copy it as one
`a=b; c=d` string. Either works, and so does a Netscape jar or a `{"cookies": {...}}` JSON export —
`login` accepts all four and strips the `Cookie:` prefix, quotes, and stray BOM/zero-width
characters that copy-paste tends to pick up.

Non-interactive use works too, for a script or a fresh machine:

```bash
pbpaste | museai-acp login          # macOS
Get-Clipboard | museai-acp login    # Windows PowerShell
museai-acp login < cookies.txt      # from a file
```

Input echo is off, and the cookie is never logged, printed, or put in an error message.

> **Why not `muse-cli auth export`?** That command reads cookies *out of a browser profile*, which on
> Windows and Linux requires Chrome remote debugging plus the Node package `agent-browser`, and on any
> platform requires you to already be logged in inside a local browser. For an adapter spawned by a
> chat client that is the wrong shape. Pasting one cookie needs no browser automation and is verified
> against the same endpoints, so it is both simpler and stronger.

### CLI commands

| Command | Effect |
| :--- | :--- |
| `museai-acp login` | Verify and save a session cookie. |
| `museai-acp whoami` / `museai-acp logout` | Check or remove the stored login. |
| `museai-acp cleanup` | Clean up orphaned `museai-acp` temporary conversations in your account; by default, only those older than 600 seconds. |
| `museai-acp cleanup --dry-run` | Preview the conversations that would be removed. |
| `museai-acp cleanup --all` | Remove all matching temporary conversations, regardless of age. |
| `museai-acp print-codeg-config --npx` | Generate Codeg configuration for npm. |
| `museai-acp --selftest` / `museai-acp --mock` | Run checks or start the offline mock adapter. |

### Verify

```bash
museai-acp --selftest     # offline checks, plus a real login check if one is stored
```

`--selftest` prints JSON and exits non-zero on failure. The 10 local checks need no account; the
`muse_login` check reports **skip** when no login is stored, **fail** if a stored login no longer
verifies, and **pass** with your VM id when it does. So an expired cookie shows up as a red check
rather than a silent surprise mid-session.

### Try it without an account

```bash
museai-acp --mock
```

The mock upstream drives the full protocol — streaming text, tool cards, permission prompts — with no network at all. Ideal for wiring up a client before you log in. The recorded end-to-end run against Codeg's real client code path is in [`E2E_TEST_REPORT.md`](E2E_TEST_REPORT.md), and `scripts/e2e_codeg_browser.py` replays it as assertions.

---

## Client setup

### Codeg

Generate a config with the absolute path already filled in:

```bash
museai-acp print-codeg-config --npx     # npm distribution (recommended) - no Python
museai-acp print-codeg-config           # uvx, pointing at this checkout
museai-acp print-codeg-config --mock    # no-account version (either form)
```

Paste the output into **Codeg → Settings → Agents → Add custom agent → JSON**, or into the
**分发信息 (JSON)** box of the **编辑智能体** dialog if the agent already exists.

The `--npx` form, now that the package is on npm:

```json
{
  "id": "museai-acp",
  "name": "museai-acp (muse.ai)",
  "version": "0.2.0",
  "distribution": {
    "npx": {
      "package": "museai-acp@0.2.0",
      "args": [],
      "env": {}
    }
  }
}
```

It needs no Python and no checkout: Codeg runs `npm install -g museai-acp@0.2.0` itself, then uses
the resulting launcher. The version is pinned inside `package` on purpose — a later breaking release
cannot silently change what an existing config runs; bump it yourself to upgrade.

If you would rather use the local-form distribution, the default `uvx` output looks like this:

```json
{
  "id": "museai-acp",
  "name": "museai-acp (muse.ai)",
  "description": "ACP adapter for Meta muse.ai personal agents. …",
  "version": "0.2.0",
  "distribution": {
    "uvx": {
      "package": "/path/to/your/museai-acp",
      "cmd": "museai-acp",
      "args": [],
      "env": {}
    }
  }
}
```

Details worth knowing, all learned from failures:

* **`npx` blocks have no `cmd` key.** The shape is `package` + optional `args`/`env`, matching the
  ACP registry (`cdn.agentclientprotocol.com/registry/v1/latest/registry.json`). Codeg derives the
  executable from the package's `bin`. An extra `cmd` in an `npx` block does no harm but means nothing.
* **`uvx` needs a path, not `museai-acp`.** The Python package is not on PyPI, so `uvx` given the bare
  name fails preflight with *"museai-acp was not found in the package registry"*. `cmd` names the
  executable uvx should run.
* **`binary` needs an `archive` URL.** A bare local `command` is rejected with HTTP 422
  (`missing field 'archive'`), so that form is not offered.
* **Click 安装 once after switching to `npx`.** Until the package is installed globally Codeg reports
  the version check as FAIL ("本地：未安装"). It runs `npm install -g museai-acp@<version>` for you;
  after that the badge clears — if it does not, restart Codeg, which caches its npm prefix.

Then open a folder, start a session with that agent, and you should see **Mode** and **Approval** selectors.

### Zed

In `~/.config/zed/settings.json`:

```json
{
  "agent_servers": {
    "museai-acp": {
      "command": "museai-acp",
      "args": [],
      "env": {
        "MUSEAI_WARM_POOL_SIZE": "1"
      }
    }
  }
}
```

### Any other ACP client

Point it at `museai-acp` as the agent command. It speaks ACP v1 over stdio: JSON-RPC 2.0, one message per line on stdout, all logging on stderr.

---

## Configuration

Every setting is an environment variable, so it can be passed through a client's `env` block.

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `MUSEAI_MODE` | `local_coding` | Initial mode: `local_coding` or `cloud_muse`. |
| `MUSEAI_APPROVAL_MODE` | `ask` | Initial approval policy: `ask`, `read_only`, `auto`. |
| `MUSEAI_WARM_POOL_SIZE` | `1` | Warm threads to keep. `0` disables the pool, `2` is the max. |
| `MUSEAI_WARM_POOL_IDLE_TTL_SEC` | `600` | Idle time before a warm thread is retired. |
| `MUSEAI_WARM_POOL_READY_TIMEOUT_SEC` | `90` | How long a warm-up may take before it is abandoned. |
| `MUSEAI_MIN_INTERVAL_MS` | `800` | Minimum gap between upstream requests (anti-throttle). |
| `MUSEAI_MAX_TOOL_ROUNDS` | `200` | 每次用户请求的工具批次硬上限，取值限制为 1–10000。 |
| `MUSEAI_MAX_CALLS_PER_ROUND` | `12` | Max tool calls executed per tool batch (clamped to 1–32); overflow calls are deferred to subsequent batches. |
| `MUSEAI_AUTO_NUDGE_LIMIT` | `2` | 非计划驱动分支的意图与工具后片段续推上限，取值 0–4，0 关闭；每次用户请求合计最多 4 次。 |
| `MUSEAI_COMPLETION_PROBE_LIMIT` | `2` | 非 mock 上游短纯文本回复的隐藏完成确认探针上限，取值 0–4，0 关闭。 |
| `MUSEAI_MAX_TOOL_STEPS` | `600` | 每次用户请求累计执行工具调用硬上限，取值限制为 1–100000；包括拒绝、失败和解析错误调用，内部计划及完成工具不计入。 |
| `MUSEAI_MAX_IDLE_CONTINUES` | `3` | 连续无进展续推上限，最小为 0；工具执行或有效更新计划后清零。 |
| `MUSEAI_CHECKPOINT_ROUNDS` | `20` | 检查点间隔，0 关闭。 |
| `MUSEAI_PROTOCOL_REFRESH_ROUNDS` | `8` | 精简协议重新注入间隔，0 关闭；与检查点同轮触发时合并通知。 |
| `MUSEAI_READ_LIMIT_BYTES` | `131072` | Byte limit for `read_file` (default 128 KiB, minimum 1024). |
| `MUSEAI_SHELL_OUTPUT_LIMIT` | `8000` | Max characters of final merged `run_shell` output. |
| `MUSEAI_SHELL_TIMEOUT_SEC` | `120` | Default timeout and per-call ceiling for `run_shell` (clamped to 1–600 seconds). |
| `MUSEAI_LIST_MAX_DEPTH` | `3` | Ceiling for `list_files` depth. |
| `MUSEAI_REPLY_TIMEOUT_SEC` | `240` | Longest wait for a completed muse.ai reply. |
| `MUSEAI_FIRST_TOKEN_TIMEOUT_SEC` | `120` | Longest wait for *any* reply before giving up. |
| `MUSEAI_REPLY_POLL_SEC` | `1.0` | History poll interval while a reply streams. |
| `MUSEAI_ALLOW_OUTSIDE_CWD` | `false` | Escape hatch for the path sandbox. Leave off. |
| `MUSEAI_PROXY` | auto | Proxy for the upstream. Defaults to `HTTPS_PROXY`, then the Windows system proxy. |
| `MUSEAI_MOCK` | `false` | Same as `--mock`. |
| `MUSEAI_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `MUSE_COOKIES_FILE` | muse-cli default | Override the cookie file location. |
| `MUSE_CLI_CONFIG_DIR` | `~/.config/muse-cli` | Override muse-cli's config dir. |

### Behind a proxy

If your machine needs a proxy to reach meta.com infrastructure (a corporate proxy, or a local
VPN client), the adapter picks it up automatically:

1. `MUSEAI_PROXY`, then `HTTPS_PROXY` / `ALL_PROXY` (upper or lower case);
2. otherwise the Windows system proxy from the registry.

Set `MUSEAI_NO_PROXY=*` to force a direct connection. A bare `host:port` is accepted and gets an
`http://` prefix.

This matters more than it sounds. `curl_cffi` — the HTTP client `muse-cli` uses — does **not** read the
Windows system proxy on its own, and its `WebSocket.connect()` accepts a `proxies=` argument but
silently ignores it. Without the handling above the symptom is misleading: `museai-acp login` succeeds
(because browsers and `Invoke-WebRequest` do honour the system proxy) while the chat connection times
out, which looks like a server fault. The adapter now sets the proxy at the libcurl level, which is the
only thing that actually reaches the WebSocket.

### 上下文管理

长任务默认在当前 thread 的累计发送与接收文本，加上下一条待发送消息超过 **240000 字符**时自动压缩。字符数包含系统提示词，是上下文用量的近似指标。`local_coding` 在工具执行结束、发送工具结果或续推消息前检查；`cloud_muse` 在新一轮对话发送前检查。

压缩会向旧 thread 请求最多 6000 字符的交接摘要，再切换到新 thread，重新注入完整系统提示词、MCP 工具说明、`[CONTEXT HANDOFF]` 摘要、剩余计划及待发送消息。摘要回复不显示在聊天中，客户端只显示简短压缩提示。摘要请求失败或内容过短时，使用原始与最近请求、计划、成功编辑的文件路径和最近工具调用构建本地摘要。旧 thread 在后台删除；每轮最多压缩 3 次，达到上限后继续执行。

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| `MUSEAI_COMPACT_THRESHOLD_CHARS` | `240000` | 自动压缩阈值；`0` 关闭自动压缩，仍可手动 `/compact`。 |
| `MUSEAI_MAX_TOOL_RESULT_CHARS` | `20000` | 单条工具结果发送上游前的字符上限，最小 `256`；保留首尾和截断提示，可用 `read_file` 行范围或 `search_files` 获取更多内容。 |

本地 `history` 只保留最近 40 条记录。会话空闲时可执行 `/compact` 保留交接摘要并立即轮换，或执行 `/clear` 放弃上下文并清空计划、编辑路径与本地记录。`/status` 显示当前 thread 字符数、阈值、使用百分比和会话累计压缩次数。

### 斜杠命令

| Command | Effect |
| :--- | :--- |
| `/mode local_coding` \| `/mode cloud_muse` | Switch mode mid-session. |
| `/status` | Shows version, mode, approval policy, tool-batch and tool-call limits, shell timeout, warm-pool state, login state, and cwd. |
| `/clear-pool` | Delete warm threads and rebuild the pool. |
| `/compact` | 立即压缩并轮换线程，显示压缩前字符数与摘要长度。 |
| `/clear` | 清空上下文、计划及本地记录，切换新线程。 |
| `/shells` | 列出本会话所有后台 shell 的命令、状态和运行时长。 |
| `/help` | Lists slash commands and all local tools. |

---

## Security model

* **Path sandbox.** Every path is `os.path.realpath`-resolved and must stay inside the session `cwd`. Both `../` traversal and symlinks pointing outside are rejected — the check happens *after* link resolution, so a link cannot be used to escape.
* **Read-only command whitelist.** `cat`, `ls`, `dir`, `grep`, `find`, `git status`, `python --version` and friends are auto-approved in `ask` mode only after workspace path validation. Path arguments reject `../`, absolute paths, `~`, and symlinks resolving outside the workspace. `env` and `printenv` require manual approval in `ask` mode and are no longer auto-approved. Any command containing `|`, `;`, `&&`, `>`, `$()` or backticks is *never* auto-approved, so a whitelisted first word cannot be smuggled into a compound command.
* **Approval before writes.** When approval is required, `edit_file` first previews the requested replacement hunks (shown hunk by hunk in order for multi-hunk edits). Once allowed, the tool validates all edits and writes atomically, then reports the full before-and-after file contents in the completed result.
* **No credential exposure.** No cookie or token is ever read into a prompt, logged, or sent to a client. `--selftest` reports credential *presence*, never contents.
* **Bounded blast radius.** Tool batches and cumulative tool calls per user request are capped, shell output is truncated head-and-tail, and child processes are killed as a tree on timeout or cancellation.

---

## Risks and scope — please read

`museai-acp` talks to muse.ai through an **unofficial, reverse-engineered gateway** (via `muse-cli`). Understand what that means:

* **Personal, low-frequency use only.** It is built for one person driving one account interactively. Do not use it to batch jobs, to serve multiple users, or as a production backend.
* **Do not hammer the API.** Defaults are deliberately conservative: one request at a time, an 800 ms minimum gap, no retry loops on auth failure. Raising these risks rate-limits or account action.
* **It can break at any time.** muse.ai may change its protocol or invalidate the approach. Nothing here is endorsed by Meta or muse.ai.
* **Your quota, your responsibility.** Every prompt spends your own account's allowance.
* **The sandbox protects your filesystem, not your account.** Path and command guards limit what the *model* can do locally. They do not make the upstream service trustworthy.
* **`auto` approval means auto — with a global-install guardrail.** In that mode the model can write files and run commands without asking, except global environment mutations outside the workspace (such as global `pip install`, `uv pip install --system`, `npm install -g`, or `choco`/`winget`/`scoop install`), which still prompt for explicit confirmation. Use `auto` only in a scratch directory.

If those constraints do not fit, use a supported provider instead.

---

## Development

```bash
git clone https://github.com/ana52070/museai-acp
cd museai-acp
uv sync --all-extras
uv run ruff check .
uv run pytest -v
uv run museai-acp --selftest
uv run python scripts/e2e_codeg_browser.py   # offline E2E replay, no account needed
```

Run the full pytest suite, `--selftest`, and `scripts/e2e_codeg_browser.py` with the commands
above to check the current tree. The E2E script runs offline mock stdio scenarios and checks any
local Codeg transcripts; `--skip-stdio` checks transcripts only. Demo requirements (three chunks,
three tools and a diff) apply only when the first prompt mentions `demo.py` or `--strict-demo`
is supplied. Sessions without a prompt are skipped; sessions without a `turn_end` are skipped
while modified less than 60 seconds ago, and fail at or beyond that threshold.
Historical results are in [`E2E_TEST_REPORT.md`](E2E_TEST_REPORT.md).

Layout:

```
src/museai_acp/
  cli.py           entry point, subcommands
  acp_server.py    ACP v1 lifecycle, modes, approval, tool loop
  transport.py     thin adapter over muse-cli's Noise gateway
  thread_pool.py   warm thread pool + guaranteed cleanup
  parser.py        streaming <muse_tool> parser
  tools.py         10 local tools + unified diff
  security.py      path sandbox, command whitelist, policy decisions
  prompts.py       local_coding / cloud_muse system prompts
  mock_gateway.py  offline upstream for tests and UI work
  config.py        environment configuration
  selftest.py      --selftest checks
scripts/
  e2e_codeg_browser.py  executable form of the E2E report
```

## 客户端 MCP 工具桥接

`local_coding` 模式支持 ACP 客户端在 `session/new` 的 `mcpServers` 中传入的
stdio、Streamable HTTP 和 SSE 服务。工具以 `mcp__<服务名>__<工具名>` 暴露给模型，
例如 `<muse_tool name="mcp__codeg-mcp__get_session_info">{}</muse_tool>`。
服务名中的特殊字符替换为 `_`，名称冲突按客户端顺序添加数字后缀。

`ask` 自动放行声明 `readOnlyHint=true` 的工具，其余工具请求审批；
`read_only` 只允许明确声明只读的工具，`auto` 自动放行全部工具。
`/status` 显示连接状态、工具数和失败原因，关闭会话时清理连接与 stdio 子进程。
`MUSEAI_MCP_CONNECT_TIMEOUT_SEC` 控制连接超时（默认 15 秒），调用超时与输出上限
分别沿用 `MUSEAI_SHELL_TIMEOUT_SEC` 和 `MUSEAI_SHELL_OUTPUT_LIMIT`。
`cloud_muse` 模式不注入 MCP 工具；ACP transport 类型暂不支持并记录警告。若客户端在 `session/new` 或 `session/load` 的 `_meta` 中传入数字形式的会话/对话 ID（如 `sessionId`），适配器会脱敏记录调试日志并在系统提示词的 `Session context` 中提供 `- Client session reference: <key>=<value>`。

## 项目指令

创建和恢复会话时读取 `~/.museai-acp/AGENTS.md`，随后按外层到内层的顺序加载各目录的
`AGENTS.md`、`CLAUDE.md`、`MUSE.md`。向上最多 8 层，遇到 Git 根目录、用户主目录或文件系统根即停止。
仅接受 UTF-8，单文件最多 16 KiB、文件内容合计最多 32 KiB，截断会标记，解码失败记录警告并跳过。
两种模式均注入项目指令，线程轮换后重新注入；ACP `systemPrompt` 支持 `append` 文本指令，拒绝 `override`。
`/memory` 查看文件路径和字节数，`/memory reload` 在下一条消息应用重新读取的指令，`/status` 显示文件列表。
使用 `MUSEAI_PROJECT_INSTRUCTIONS=0` 关闭文件加载。

## @文件上下文

ACP `resource` 文本资源以 `<attached_file>` 内联，单项最多 64 KiB；`resource_link` 指向
工作区内不超过 32 KiB 的 UTF-8 文本文件时也会内联，支持 Windows `file:///D:/...` 路径。
路径边界沿用 `MUSEAI_ALLOW_OUTSIDE_CWD`。每次附件文本预算为 160 KiB，超出预算、过大或无法读取的文件
保留引用并提示使用 `read_file`。二进制资源显示类型和字节数，图片与音频显示占位说明。

## 会话恢复

默认声明并实现 ACP `session/load` 与 `session/list`。客户端恢复会话时先收到用户、助手可见消息和计划回放，
然后用新上游线程继续；首条消息包含完整系统提示词、重新加载的项目指令、交接摘要和最近对话。
`/sessions` 显示当前目录最近 10 个已存会话；协议列表按更新时间倒序，每页 50 个，可按 cwd 筛选。

会话以原子 JSON 写入；关闭会话保留记录，最近 60 条消息每条最多 8 KiB，旧文件超过 30 天或总数超过 200 时清理。
Windows 默认目录为 `%LOCALAPPDATA%\museai-acp\sessions`，其他平台为
`${XDG_STATE_HOME:-~/.local/state}/museai-acp/sessions`，可用 `MUSEAI_STATE_DIR` 覆盖。
记录包含用户可见对话与任务状态，请按项目数据管理。
设置 `MUSEAI_PERSIST_SESSIONS=0` 关闭持久化及 load/list 能力声明，使客户端准确识别可用功能。

## License

MIT. See [LICENSE](LICENSE).

中文文档：[README.zh-CN.md](README.zh-CN.md)

<div align="center">

# museai-acp

**把你自己的 [muse.ai](https://muse.ai) 个人智能体，接进 [Codeg](https://github.com/spacering-net/codeg)、[Zed](https://zed.dev/acp) 和任何 ACP 客户端。**

单进程本地运行 · 无需公网隧道 · 无需无头浏览器 · 用你自己的账号和额度

[![CI](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml/badge.svg)](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ana52070/museai-acp?sort=semver)](https://github.com/ana52070/museai-acp/releases)
[![npm](https://img.shields.io/npm/v/museai-acp.svg)](https://www.npmjs.com/package/museai-acp)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![LINUX DO](https://img.shields.io/badge/社区-LINUX%20DO-f5a623.svg)](https://linux.do)

简体中文 · [English](README.en.md)

</div>

---

`museai-acp` 是一个协议适配器：一端说 [Agent Client Protocol](https://agentclientprotocol.com)
（ACP v1，基于 stdio 的 JSON-RPC），另一端连 muse.ai 网关。编辑器里得到的是一个完整的编程智能体——
工具卡片、审批弹窗、任务计划一应俱全；思考交给 muse.ai，而每一次读文件、改代码、跑命令都**在你自己的机器上**、
在你可控的沙箱里执行。

> [!NOTE]
> 请勿与 [`BrokkAi/muse-acp`](https://github.com/BrokkAi/muse-acp) 混淆。那个项目适配的是终端编程工具
> **Meta Muse Code**；本项目适配的是个人智能体平台 **Meta `muse.ai`**。上游、认证方式和功能都不同。

## 目录

- [亮点](#亮点)
- [快速开始](#快速开始)
- [工作原理](#工作原理)
- [功能详解](#功能详解)
- [客户端配置](#客户端配置)
- [配置项](#配置项)
- [命令](#命令)
- [安全模型](#安全模型)
- [风险与适用范围](#风险与适用范围)
- [常见问题](#常见问题)
- [开发](#开发)
- [致谢](#致谢)
- [许可证](#许可证)

## 亮点

- **编辑器里的真·编程智能体。** 十个本地工具：列目录、读、搜索、glob、写、改、shell（前台与后台）、
  读取后台输出、结束进程、抓取网页。全部以原生 ACP 工具卡片呈现，带 diff 预览和审批。
- **为长任务而生。** 显式计划（`update_plan`）同步到客户端计划面板，显式完成（`task_done`）；
  计划没做完就自动续推；每次请求的预算放宽到 200 批 / 600 次工具调用。
- **自动压缩上下文。** muse.ai 线程过长时，适配器让模型写一份结构化交接摘要，再换新线程继续——
  效果类似 Claude Code 的 auto-compact。随时可用 `/compact`、`/clear` 手动处理。
- **重启不丢会话。** 对话、计划和任务状态持久化到本地；通过 ACP `session/load` 回放记录，
  从中断处接着干。
- **客户端的 MCP 工具，muse.ai 也能用。** Codeg、Zed 传入的 stdio / Streamable HTTP / SSE 服务，
  以 `mcp__<服务名>__<工具名>` 的形式暴露给模型，受同一套审批策略约束。
- **项目记忆。** 从工作区（向上直到 git 根目录）加载 `AGENTS.md`、`CLAUDE.md`、`MUSE.md`；
  客户端里 `@` 的文件会直接内联进提示词。
- **两种模式。** `local_coding` 在本机干活；`cloud_muse` 直通 muse.ai 原生云端能力
  （浏览网页、Muse Mail、Goals/Tasks、图像生成）。
- **默认就安全。** realpath 路径沙箱、只读命令白名单、三档审批策略、`web_fetch` 的 SSRF 防护；
  全局安装软件包永远需要确认——哪怕是 `auto` 模式。

长任务能力已在真实 muse.ai 账号上做过端到端压测：多模块重构任务中途多次触发自动压缩；
任务做到一半强杀进程，`session/load` 恢复后只说一句"继续"就能补完剩余部分；Codeg 内的 MCP 桥接也已实测可用。

## 快速开始

**1. 安装**——无需 Python，npm 包会为你的平台下载独立二进制：

```bash
npm install -g museai-acp
museai-acp --version
```

**2. 登录**——粘贴 muse.ai 的会话 Cookie（`hatch_sess`），保存前会先实际校验：

```bash
museai-acp login
```

**3. 接入编辑器**——生成可直接粘贴的 Codeg 配置：

```bash
museai-acp print-codeg-config --npx
```

在 Codeg 中打开一个文件夹，用 `museai-acp` 智能体开启会话，发送 `/status`，
确认版本号、登录状态以及已连接的 MCP 服务。

> [!TIP]
> 还没有账号？`museai-acp --mock` 会用离线模拟上游跑完整协议——流式输出、工具卡片、审批弹窗都有，
> 可以先把客户端接通。

<details>
<summary>Cookie 从哪里拿？</summary>

浏览器登录 <https://muse.ai> 后：

| 浏览器 | 位置 |
| :--- | :--- |
| Chrome / Edge / Brave | F12 → Application → Cookies → `https://muse.ai` |
| Firefox | F12 → 存储 → Cookie → `https://muse.ai` |
| Safari | 开发 → 显示网页检查器 → 存储 → Cookie |

复制 `hatch_sess` 的**值**，或者把整段 Cookie 复制成 `a=b; c=d` 形式也可以；Netscape cookie 文件、
`{"cookies": {...}}` JSON 同样支持。输入不回显，Cookie 不会被打印、记录或写进错误信息。
登录会先调用 muse.ai 的鉴权接口确认有效再落盘；失败的尝试不会覆盖已有登录。

</details>

## 工作原理

```mermaid
flowchart LR
  subgraph client["ACP 客户端 · Codeg / Zed"]
    UI["对话 · 工具卡片 · 计划<br/>审批弹窗"]
    MCPS["客户端 MCP 服务"]
  end

  subgraph proc["museai-acp · 单进程"]
    direction TB
    ACP["acp_server<br/>ACP v1 · 会话 · 审批 · 工具循环"]
    PARSE["parser<br/>流式 &lt;muse_tool&gt; 解析"]
    TOOLS["tools · background · web<br/>沙箱化本地工具"]
    HUB["mcp_hub<br/>MCP 客户端桥接"]
    CTX["compaction · session_store<br/>交接摘要 · 持久化"]
    TX["transport · thread_pool<br/>muse-cli 网关 · 预热线程"]
  end

  subgraph up["上游"]
    MUSE["muse.ai 个人智能体<br/>你的账号 · 你的额度"]
  end

  UI <-->|"stdio · JSON-RPC 2.0"| ACP
  ACP --> PARSE
  ACP --> TOOLS
  ACP --> HUB <--> MCPS
  ACP --> CTX
  ACP --> TX -->|"Noise-XX over WSS"| MUSE
```

muse.ai 不支持第三方工具的原生函数调用，所以在 `local_coding` 模式下，模型被要求用文本标签表达本地操作：

```xml
<muse_tool name="edit_file">{"path": "app.py", "edits": [{"old_text": "LIMIT = 1", "new_text": "LIMIT = 2"}]}</muse_tool>
```

解析器是流式状态机而不是正则：任何可能变成标签的后缀都会先压住不显示，半截标签不会闪进聊天区；
每个完整调用都会变成真正的 ACP `tool_call`，带 diff 预览和审批。执行结果以 `[OK]` / `[ERROR]` 开头，
作为下一条消息回传给 muse.ai。

**预热线程。** 新建的 muse.ai 线程出首字更慢。适配器启动时会预热一个小线程池（默认 1 个，最多 2 个），
新会话直接用热线程。真实账号实测首字延迟：热线程 1.8–3.8 秒，冷线程 3.3–3.5 秒。
适配器创建的线程都会在 `session/close` 或退出时删除；进程崩溃遗留的线程可用 `museai-acp cleanup` 清理。

## 功能详解

### 模式与审批策略

| 模式 | 运行方式 | 本地工具 | muse.ai 云端能力 |
| :--- | :--- | :---: | :---: |
| **`local_coding`**（默认） | 与 muse.ai 对话，所有文件和 shell 操作在本机执行 | ✅ | ❌ 由提示词禁用 |
| **`cloud_muse`** | 直通原生云端智能体 | ❌ | ✅ 浏览、Muse Mail、Goals/Tasks、图像生成 |

| `approval_mode` | 读取 | 白名单只读命令 | 写文件 | 其他命令 | 全局安装 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`ask`**（默认） | 自动 | 自动 | 询问 | 询问 | 询问 |
| `read_only` | 自动 | 自动 | 拒绝 | 拒绝 | 拒绝 |
| `auto` | 自动 | 自动 | 自动 | 自动 | **询问** |

两者都可在会话中途通过客户端选择器或 `/mode` 切换。

### 本地工具

| 工具 | 作用 |
| :--- | :--- |
| `list_files` | 目录树（默认 3 层），自动跳过 `.git`、`node_modules`、`.venv`、`__pycache__`。 |
| `read_file` | 带行号读取，默认 1–400 行，上限 128 KiB。 |
| `search_files` | 文本或正则搜索，支持 `path`、`glob`、大小写选项，默认返回 50 条。 |
| `glob_files` | 支持 `**`，按修改时间倒序，最多 200 条。 |
| `write_file` | 新建或整体覆盖文件；覆盖前必须在本会话中读过该文件。 |
| `edit_file` | 精确替换，支持原子化的多处修改 `edits`；审批前展示 diff。 |
| `run_shell` | 在工作区执行命令（默认超时 120 秒，实时输出）；`background: true` 返回 `shell_id`。 |
| `shell_output` | 增量读取后台 shell 的输出、状态和退出码，最多可等待 60 秒。 |
| `kill_shell` | 结束后台 shell 的整个进程树。 |
| `web_fetch` | 抓取 HTTP(S) 网页并提取可读文本（30 秒超时，下载上限 5 MiB）。 |

后台 shell：每个会话最多 8 个，每个输出缓冲 1 MiB（环形），会话关闭时全部结束。`/shells` 可查看列表。

### 长任务

- **计划。** 多步骤任务先调用 `update_plan`，计划显示在客户端计划面板，并在同一会话的多次请求间保留。
- **显式完成。** 计划还有未完成项、且本次请求已有进展时，模型只回文字不会结束本轮——适配器会让它继续
  （连续无进展最多 3 次）。`task_done` 会带着总结和如实列出的剩余项结束本轮。
- **短回复确认。** 没调工具、也不是提问的短回复，会触发一个隐藏的确认探针：模型要么回 `DONE`（静默结束），
  要么补上它本该发出的工具调用。
- **预算。** 每次请求 200 批 / 600 次工具调用，每批最多 12 个；每 20 批做一次进度检查点，每 8 批刷新一次精简协议。
- **容错。** 上游临时故障按 1 / 3 / 8 秒退避重试，网关已接收的消息绝不重发。muse.ai 的中间 *commentary*
  消息会合并进回复，不会被误当作最终回复；每条发往上游的消息都控制在网关 64 KiB 帧上限以内。

### 上下文压缩

适配器会统计每个 muse.ai 线程承载的文本量。超过 `MUSEAI_COMPACT_THRESHOLD_CHARS`（默认 240,000 字符）后，
在两批工具调用之间的安全点：

1. 让当前线程写一份结构化交接摘要（目标与要求、已做决定、改过的文件、当前状态、下一步、注意事项），
   这条请求不在聊天中显示；
2. 摘要请求失败时，用本地状态构建兜底摘要；
3. 换到新线程，重新注入完整规则、项目指令、MCP 工具列表、摘要、剩余计划和待发送的工具结果，旧线程在后台删除。

聊天区只显示一行提示。`/compact` 立即压缩，`/clear` 不留摘要直接重来，`/status` 显示当前用量。

### 会话持久化与恢复

会话以原子方式写成 JSON（最近 60 条消息、计划、改过的文件、最近的工具调用、最新交接摘要），
Windows 下保存在 `%LOCALAPPDATA%\museai-acp\sessions`，其他平台在
`${XDG_STATE_HOME:-~/.local/state}/museai-acp/sessions`。适配器实现了 ACP `session/list` 和 `session/load`：
客户端会收到对话与计划的回放，下一条消息在新线程上带着交接内容继续。恢复时，持久化的 `auto` 审批会重置为你配置的默认值。
`/sessions` 列出当前文件夹最近的会话。超过 30 天或总数超过 200 的记录会被清理；
设置 `MUSEAI_PERSIST_SESSIONS=0` 可关闭此功能。

### 客户端 MCP 服务

客户端在 `session/new` 中传入的 MCP 服务（stdio、Streamable HTTP、SSE）会按会话连接，并以
`mcp__<服务名>__<工具名>` 暴露，例如 `<muse_tool name="mcp__codeg-mcp__get_session_info">{}</muse_tool>`。
声明了 `readOnlyHint` 的工具在 `ask` 下直接执行，其余先询问；`read_only` 只允许只读工具。
`/status` 显示每个服务的连接状态、工具数和错误原因。本机回环地址的服务不走系统代理。

### 项目指令与 `@文件`

会话启动时加载 `~/.museai-acp/AGENTS.md`，再从工作区向上直到 git 根目录加载 `AGENTS.md`、`CLAUDE.md`、`MUSE.md`
（单文件 16 KiB，合计 32 KiB），并在每次压缩后重新注入。`/memory` 查看已加载的文件，`/memory reload` 重新读取。

客户端 `@` 的文件以 ACP 资源形式传入：内嵌文本直接内联；指向工作区内小文本文件的链接会读取后内联；
更大的文件只给出引用，由模型按需 `read_file`。

### `cloud_muse` 实测能力

在真实账号上逐项验证过：网页浏览（抓取页面并返回标题）、Goals/Tasks、Muse Mail、图像生成（约 21 秒）。
视频生成未经验证，不作承诺。图像类回合较慢，请给客户端留足超时时间。

## 客户端配置

### Codeg

```bash
museai-acp print-codeg-config --npx     # npm 分发（推荐），无需 Python
museai-acp print-codeg-config           # uvx，指向本地仓库
museai-acp print-codeg-config --mock    # 离线模拟，无需账号
```

把输出粘贴到 **Codeg → 设置 → 智能体 → 添加自定义智能体 → JSON**（已有智能体则粘贴到**编辑智能体**的
**分发信息 (JSON)** 框）。npm 形式如下：

```json
{
  "id": "museai-acp",
  "name": "museai-acp (muse.ai)",
  "version": "0.2.1",
  "distribution": {
    "npx": { "package": "museai-acp@0.2.1", "args": [], "env": {} }
  }
}
```

版本号是有意锁定的，以免新版本悄悄改变已有配置的行为。添加后点一次**安装**，Codeg 会安装该包，版本提示随即消失。

<details>
<summary>踩坑记录</summary>

- `npx` 分发只有 `package` 和可选的 `args`/`env`，没有 `cmd` 字段。
- `uvx` 需要填本地路径而不是包名：Python 包没有发布到 PyPI。
- `binary` 分发必须提供 `archive` 下载地址，只填本地命令会被拒绝（HTTP 422）。
- 安装后版本检查仍显示"未安装"时，重启 Codeg（它缓存了 npm 前缀）。

</details>

### Zed

在 `~/.config/zed/settings.json` 中：

```json
{
  "agent_servers": {
    "museai-acp": { "command": "museai-acp", "args": [], "env": {} }
  }
}
```

### 其他 ACP 客户端

把智能体命令设为 `museai-acp` 即可。它通过 stdio 说 ACP v1：stdout 每行一条 JSON-RPC 2.0 消息，所有日志都走 stderr。

## 配置项

所有设置都是环境变量，可以写在客户端的 `env` 配置里。

<details open>
<summary><b>通用</b></summary>

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `MUSEAI_MODE` | `local_coding` | 初始模式：`local_coding` 或 `cloud_muse`。 |
| `MUSEAI_APPROVAL_MODE` | `ask` | 初始审批策略：`ask`、`read_only`、`auto`。 |
| `MUSEAI_ALLOW_OUTSIDE_CWD` | `false` | 路径沙箱的逃生口，建议保持关闭。 |
| `MUSEAI_PROJECT_INSTRUCTIONS` | `true` | 是否加载 `AGENTS.md` / `CLAUDE.md` / `MUSE.md`。 |
| `MUSEAI_PERSIST_SESSIONS` | `true` | 是否持久化会话并声明 `session/load`、`session/list`。 |
| `MUSEAI_STATE_DIR` | 平台默认 | 会话存储目录。 |
| `MUSEAI_MOCK` | `false` | 等同 `--mock`。 |
| `MUSEAI_LOG_LEVEL` | `INFO` | `DEBUG`、`INFO`、`WARNING`、`ERROR`。 |

</details>

<details>
<summary><b>长任务与上下文</b></summary>

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `MUSEAI_MAX_TOOL_ROUNDS` | `200` | 每次请求的工具批次上限（1–10000）。 |
| `MUSEAI_MAX_TOOL_STEPS` | `600` | 每次请求的工具调用上限（1–100000），计划与完成工具不计入。 |
| `MUSEAI_MAX_CALLS_PER_ROUND` | `12` | 每批执行的调用数（1–32），超出部分顺延到下一批。 |
| `MUSEAI_MAX_IDLE_CONTINUES` | `3` | 计划未完成时，连续无进展续推次数上限。 |
| `MUSEAI_AUTO_NUDGE_LIMIT` | `2` | 无计划时对"只说不做"回复的催促次数（0–4）。 |
| `MUSEAI_COMPLETION_PROBE_LIMIT` | `2` | 每轮隐藏 `DONE` 确认探针次数（0–4，0 关闭）。 |
| `MUSEAI_CHECKPOINT_ROUNDS` | `20` | 进度检查点间隔（批，0 关闭）。 |
| `MUSEAI_PROTOCOL_REFRESH_ROUNDS` | `8` | 精简协议提醒间隔（批，0 关闭）。 |
| `MUSEAI_COMPACT_THRESHOLD_CHARS` | `240000` | 自动压缩阈值（0 关闭，`/compact` 仍可用）。 |
| `MUSEAI_MAX_TOOL_RESULT_CHARS` | `20000` | 单条工具结果发往上游前的字符上限。 |
| `MUSEAI_MAX_TOOL_BATCH_BYTES` | `32000` | 一批工具结果共享的字节预算。 |
| `MUSEAI_MAX_UPSTREAM_MESSAGE_BYTES` | `60000` | 单条上游消息的硬上限（网关帧限制）。 |

</details>

<details>
<summary><b>工具</b></summary>

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `MUSEAI_READ_LIMIT_BYTES` | `131072` | `read_file` 的字节上限。 |
| `MUSEAI_SHELL_TIMEOUT_SEC` | `120` | `run_shell` 默认及最大超时（1–600），也用作 MCP 调用超时。 |
| `MUSEAI_SHELL_OUTPUT_LIMIT` | `8000` | 保留的 shell（及 MCP）输出字符数。 |
| `MUSEAI_LIST_MAX_DEPTH` | `3` | `list_files` 深度上限。 |
| `MUSEAI_MCP_CONNECT_TIMEOUT_SEC` | `15` | 每个客户端 MCP 服务的连接超时。 |

</details>

<details>
<summary><b>上游与网络</b></summary>

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `MUSEAI_WARM_POOL_SIZE` | `1` | 预热线程数（0 关闭，最多 2）。 |
| `MUSEAI_WARM_POOL_IDLE_TTL_SEC` | `600` | 预热线程空闲回收时间。 |
| `MUSEAI_WARM_POOL_READY_TIMEOUT_SEC` | `90` | 单次预热最长耗时。 |
| `MUSEAI_MIN_INTERVAL_MS` | `800` | 两次上游请求的最小间隔。 |
| `MUSEAI_REPLY_TIMEOUT_SEC` | `240` | 等待完整回复的最长时间。 |
| `MUSEAI_FIRST_TOKEN_TIMEOUT_SEC` | `120` | 等待任何回复的最长时间。 |
| `MUSEAI_REPLY_POLL_SEC` | `1.0` | 回复流式期间的轮询间隔。 |
| `MUSEAI_COMMENTARY_GRACE_SEC` | `30` | 只有 commentary 消息、沉默这么久后将其作为回复。 |
| `MUSEAI_PROXY` | 自动 | 上游代理；默认取 `HTTPS_PROXY`，其次 Windows 系统代理。 |
| `MUSEAI_NO_PROXY` | — | 设为 `*` 强制直连。 |
| `MUSE_COOKIES_FILE` | muse-cli 默认 | 覆盖 Cookie 文件位置。 |
| `MUSE_CLI_CONFIG_DIR` | `~/.config/muse-cli` | 覆盖 muse-cli 配置目录。 |

</details>

## 命令

### 命令行

| 命令 | 作用 |
| :--- | :--- |
| `museai-acp` | 以 stdio 运行 ACP 智能体（客户端启动的就是它）。 |
| `museai-acp login` / `whoami` / `logout` | 保存并校验 / 检查 / 删除 muse.ai 登录。 |
| `museai-acp print-codeg-config [--npx\|--mock]` | 输出 Codeg 智能体配置。 |
| `museai-acp cleanup [--dry-run\|--all]` | 删除遗留的临时线程（默认只删 10 分钟以前的）。 |
| `museai-acp --selftest` | 离线自检加真实登录检查，输出 JSON，失败时非零退出。 |
| `museai-acp --mock` | 使用离线模拟上游运行。 |

### 斜杠命令（在对话中使用）

| 命令 | 作用 |
| :--- | :--- |
| `/status` | 版本、模式、审批、预算、上下文用量、MCP 服务、项目指令、后台 shell、登录状态。 |
| `/mode local_coding` \| `/mode cloud_muse` | 切换模式。 |
| `/compact` | 立即压缩上下文，在新线程上继续。 |
| `/clear` | 丢弃上下文和计划，换新线程重来。 |
| `/memory` \| `/memory reload` | 查看或重新加载项目指令。 |
| `/sessions` | 当前文件夹最近保存的会话。 |
| `/shells` | 后台 shell 列表：命令、状态、运行时长。 |
| `/clear-pool` | 删除预热线程并重建线程池。 |
| `/help` | 斜杠命令和本地工具说明。 |

## 安全模型

- **路径沙箱。** 所有路径先经 `realpath` 解析，必须位于会话文件夹内；`../` 穿越和指向外部的符号链接
  都在解析链接之后被拒绝。
- **只读白名单。** `ls`、`cat`、`grep`、`git status`、`python --version` 等命令通过路径校验后，在 `ask` 下无需确认；
  含 `|`、`;`、`&&`、`>`、`$()` 或反引号的命令一律不自动放行。
- **写入先预览。** 修改在审批前逐块展示，批准后原子写入。
- **全局环境变更必须确认。** 虚拟环境之外的 `pip install`、`uv pip install --system`、`npm install -g`、
  `choco`/`winget`/`scoop install`，即使在 `auto` 下也会询问。
- **SSRF 防护。** `web_fetch` 在 `auto` 下拒绝私有、回环、链路本地地址，在 `ask` 下询问；重定向逐跳校验。
  只解析到 `198.18.0.0/15` 的域名（TUN / fake-ip 代理）视为公网地址。
- **不暴露凭据。** Cookie 和令牌永远不会进入提示词、日志或客户端消息；客户端元数据中的敏感字段会被脱敏。
- **影响范围有界。** 每次请求有预算，输出会截断，超时、取消或会话关闭时整棵进程树都会被结束。

## 风险与适用范围

> [!WARNING]
> `museai-acp` 通过**非官方、逆向得来的网关**（经由 `muse-cli`）访问 muse.ai，
> 与 Meta 或 muse.ai 没有任何关联，随时可能失效。

- **仅限个人交互式使用。** 一个人、一个账号。不要用于批量任务、多人共享或生产后端。
- **对 API 温柔一点。** 默认配置很保守：同一时间只发一个请求，最小间隔 800 毫秒，重试有上限，认证错误不重试。
- **额度自负。** 每条消息消耗的都是你自己账号的额度。
- **沙箱保护的是文件，不是账号。** 它限制模型在本地能做什么，但不能让上游服务变得可信。
- **`auto` 就是全自动。** 只在你不介意被修改的文件夹里使用。

## 常见问题

<details>
<summary><b>登录成功，但对话一直超时</b></summary>

多半是需要代理。`muse-cli` 使用的 `curl_cffi` 自身不读取 Windows 系统代理；适配器会按 `MUSEAI_PROXY`、
`HTTPS_PROXY`/`ALL_PROXY`、Windows 注册表的顺序找到代理并在 libcurl 层设置。可用 `/status` 和
`museai-acp --selftest` 排查。

</details>

<details>
<summary><b>更新了本地仓库，Codeg 却还在跑旧版本</b></summary>

使用指向本地文件夹的 `uvx` 分发时，只要版本号不变，uv 会复用已构建的 wheel。删除 `uv cache dir` 下
`archive-v0` 中包含 `museai_acp` 的目录，再执行 `uv cache clean museai-acp`，然后新开会话。

</details>

<details>
<summary><b><code>npm install</code> 提示安装脚本被跳过</b></summary>

不影响使用。如果 npm 拦截了 postinstall（`--ignore-scripts`、`allow-scripts` 或 `npx`），启动器会在首次运行时
自行下载二进制。需要代理时安装器读取 `HTTPS_PROXY`；`MUSEAI_ACP_RELEASE_BASE` 可指向镜像。
下载支持断点续传，并按发布的 SHA-256 校验。

</details>

<details>
<summary><b>muse.ai 账号里残留了临时线程</b></summary>

进程崩溃或被强杀时来不及清理。运行 `museai-acp cleanup --dry-run` 查看，`museai-acp cleanup` 删除。

</details>

## 开发

```bash
git clone https://github.com/ana52070/museai-acp
cd museai-acp
uv sync --all-extras
uv run ruff check .
uv run pytest -q
uv run museai-acp --selftest
uv run python scripts/e2e_codeg_browser.py   # 离线 E2E 回放，无需账号
```

其他安装方式：`uv tool install git+https://github.com/ana52070/museai-acp@v0.2.1`（需要 Python 3.11+）。
预编译二进制覆盖 Windows x64、macOS Intel、macOS Apple Silicon 和 Linux x64。

<details>
<summary>源码结构</summary>

```
src/museai_acp/
  acp_server.py      ACP 生命周期、模式、审批、工具循环、斜杠命令
  transport.py       muse-cli Noise 网关薄封装、重试、回复组装
  thread_pool.py     预热线程池与可靠清理
  parser.py          流式 <muse_tool> 解析器
  tools.py           本地工具与统一 diff
  background.py      输出有界的后台 shell
  web.py             带 SSRF 防护的 web_fetch
  mcp_hub.py         客户端 MCP 桥接
  compaction.py      交接摘要与大小预算
  session_store.py   会话持久化
  project_context.py 项目指令与 @文件展开
  security.py        路径沙箱与命令策略
  prompts.py         系统提示词与调度提示
  config.py          环境变量配置
  cli.py, selftest.py, mock_gateway.py, proxy.py, auth.py
```

</details>

## 致谢

- [**LINUX DO**](https://linux.do)——感谢 L 站佬友们的讨论、反馈和鼓励，这个项目在社区里成长起来。
  真诚、友善、团结、专业，共建你我引以为荣之社区。
- [nikships/muse-cli](https://github.com/nikships/muse-cli)——本项目所依赖的 Noise-XX WebSocket 传输层。
- [www222fff/muse2api](https://github.com/www222fff/muse2api)——预热线程的思路来源。
- [Agent Client Protocol](https://agentclientprotocol.com) 及其 Python SDK，以及
  [Model Context Protocol](https://modelcontextprotocol.io) Python SDK。
- [Codeg](https://github.com/spacering-net/codeg) 和 [Zed](https://zed.dev)——优秀的 ACP 客户端。

## 许可证

[MIT](LICENSE)。muse.ai、Meta 等名称归各自所有者所有；本项目是独立的非官方客户端。

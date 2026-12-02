# museai-acp v0.2.0

**面向长任务的功能版本。** 将 muse.ai 个人智能体接入 Codeg、Zed 等 ACP 客户端，新增客户端 MCP 桥接、显式任务计划、上下文压缩、会话恢复和本地工具。

本版包含 v0.1.6 之后的全部改动，包括曾在代码中标记为 0.1.7 的可靠性、安全与安装器改进。**v0.1.7 未正式发布，这些改动统一随 v0.2.0 发布。**

---

## Highlights

- **Codeg / 客户端 MCP 桥接。** 连接 ACP 客户端提供的 stdio、Streamable HTTP、SSE 服务，以 `mcp__<服务名>__<工具名>` 暴露工具；按 `readOnlyHint` 和当前审批策略处理调用，关闭会话时清理连接与子进程。`/status` 显示连接状态。
- **显式计划与长任务续推。** `update_plan` 向客户端同步计划，`task_done` 声明完成情况及剩余事项；计划有未完成项且本轮产生执行进展时自动继续。默认每次用户请求最多 **200 轮 / 600 次执行工具调用**，每轮最多 12 次；计划与完成工具不占累计调用预算。每 20 轮检查进度，每 8 轮刷新工具协议。
- **上下文压缩与线程轮换。** 默认阈值 **240000 字符**，在安全点生成交接摘要、切换上游线程并重新注入规则、MCP 工具、计划及待发送内容；摘要失败时回退到本地摘要。`/compact` 立即压缩，`/clear` 清空上下文和计划，`/status` 展示用量。
- **项目指令与文件上下文。** 加载全局 `~/.museai-acp/AGENTS.md` 及项目目录中的 `AGENTS.md`、`CLAUDE.md`、`MUSE.md`；`/memory` 查看、`/memory reload` 重载。支持 ACP 嵌入资源和工作区内的 `@文件` 引用，将可读取的文本嵌入上下文。
- **会话持久化与恢复。** 支持 `session/load`、`session/list` 和 `/sessions`；恢复时回放对话与计划，在新上游线程中通过交接继续任务。JSON 原子写入，最多保留 200 个、30 天内的会话；每个会话保留最近 60 条消息、每条最多 8 KiB。
- **新增本地工具。** `glob_files` 匹配文件，`write_file` 创建或覆写文件（覆写前要求读取并提供差异）；`run_shell` 支持后台任务，通过 `shell_output`、`kill_shell` 和 `/shells` 查看及管理；`web_fetch` 提取网页文本，带大小限制和 SSRF 检查。原有 `search_files`、原子编辑与流式 shell 同步纳入本版。
- **完成确认探针。** 非 mock 模式下，简短的无工具回复可触发隐藏探针；`DONE` 静默结束，否则继续执行或展示后续内容，减少提前停工。

## Install

```bash
npm install -g museai-acp@0.2.0

# Python 用户
uv tool install --force git+https://github.com/ana52070/museai-acp@v0.2.0
museai-acp --version
museai-acp --selftest
```

npm 包首次运行会下载匹配版本的 GitHub Release 二进制；postinstall 可提前下载，禁用安装脚本时由启动器完成下载。支持代理、断点续传、并发安装锁、原子替换和 SHA-256 校验。

## Quick start

```bash
museai-acp login
museai-acp whoami
museai-acp print-codeg-config

# 无需账号的离线工具循环
museai-acp --mock
```

## Logging in

在 muse.ai 登录后复制 `hatch_sess` Cookie，执行 `museai-acp login` 粘贴。登录会验证 Cookie 再保存；`whoami` 复查、`logout` 删除本地凭据。

## Configuration

以下列出本版新增或变更的环境变量；其他配置见 [中文 README](README.zh-CN.md#配置)。

| 环境变量 | 默认值 | 含义 |
| :--- | :--- | :--- |
| `MUSEAI_MAX_TOOL_ROUNDS` | `200` | 每次用户请求的工具轮数上限，范围 1–10000。 |
| `MUSEAI_MAX_TOOL_STEPS` | `600` | 累计执行调用预算，范围 1–100000；拒绝、失败、解析错误计入，计划与完成工具不计入。 |
| `MUSEAI_MAX_CALLS_PER_ROUND` | `12` | 单轮调用上限，范围 1–32。 |
| `MUSEAI_AUTO_NUDGE_LIMIT` | `2` | 意图与工具后片段续推次数，范围 0–4；0 关闭。 |
| `MUSEAI_COMPLETION_PROBE_LIMIT` | `2` | 隐藏完成确认探针次数，范围 0–4；0 关闭。 |
| `MUSEAI_MAX_IDLE_CONTINUES` | `3` | 计划驱动的连续无进展续推上限。 |
| `MUSEAI_CHECKPOINT_ROUNDS` | `20` | 进度检查点间隔，0 关闭。 |
| `MUSEAI_PROTOCOL_REFRESH_ROUNDS` | `8` | 工具协议刷新间隔，0 关闭。 |
| `MUSEAI_COMPACT_THRESHOLD_CHARS` | `240000` | 自动压缩字符阈值，0 关闭自动压缩，仍可执行 `/compact`。 |
| `MUSEAI_MAX_TOOL_RESULT_CHARS` | `20000` | 单条工具结果上游字符预算，最小 256。 |
| `MUSEAI_MAX_TOOL_BATCH_BYTES` | `32000` | 一批工具结果共享的 UTF-8 字节预算，范围 4096–60000。 |
| `MUSEAI_MAX_UPSTREAM_MESSAGE_BYTES` | `60000` | 上游单条消息 UTF-8 字节上限，范围 8192–65000。 |
| `MUSEAI_COMMENTARY_GRACE_SEC` | `30` | commentary 后无最终消息时的等待时间。 |
| `MUSEAI_MCP_CONNECT_TIMEOUT_SEC` | `15` | MCP 连接超时秒数，范围 1–120。 |
| `MUSEAI_PROJECT_INSTRUCTIONS` | `true` | 加载项目指令，设为 `0` 关闭。 |
| `MUSEAI_PERSIST_SESSIONS` | `true` | 持久化会话，设为 `0` 关闭存储及 load/list 能力声明。 |
| `MUSEAI_STATE_DIR` | 见下文 | 自定义会话存储目录。 |

默认会话目录：Windows 为 `%LOCALAPPDATA%\museai-acp\sessions`，其他平台为 `${XDG_STATE_HOME:-~/.local/state}/museai-acp/sessions`。文件含可见对话和任务状态，可使用 `MUSEAI_STATE_DIR` 指定受控位置。

## Verification for this release

本地环境：Windows 11、Python 3.12.13。以下为本轮实际执行结果。

| 检查 | 结果 |
| :--- | :--- |
| `.venv/Scripts/python -m ruff check .` | 通过，无 lint 错误。 |
| `.venv/Scripts/python -m pytest -q` | **890 通过、1 跳过，201.45 秒**；跳过项为非 Windows 专用代理断言，本轮未复现 npm 测试的本机代理相关失败。 |
| `.venv/Scripts/python -m museai_acp --selftest` | **11 通过、0 失败、0 跳过**，`ok: true`，登录检查通过。 |
| `uv lock --check` | 通过；Python 元数据、模块版本、npm 和锁文件均为 `0.2.0`。 |
| MCP 超时清理与并发安装重复验证 | 连续 5 轮，每轮 3 个用例，共 **15 次通过**。 |
| MCP 启动超时与日志碰撞重复验证 | 连续 5 轮，每轮 3 个用例，共 **15 次通过**；受控启动延迟复现旧实现的子进程泄漏，修复后清理通过。 |

PR CI 覆盖 Windows、macOS、Linux 的 Python 3.11、3.12、3.13，以及 wheel/sdist 构建与安装验证。

## Fixed

- **上游断线与重复执行。** 可重试错误按 1 / 3 / 8 秒退避；已接受的消息从原基线继续轮询，避免重新派发。改进 WebSocket 重连、流式改写去重和工具结果后的不完整回复恢复。
- **commentary 消息处理。** 中间 commentary 不再被误认成最终回复；将其有效文本与工具调用并入最终响应，并对同批重复工具调用去重。
- **上游 64 KiB 帧限制。** 工具结果共享批次字节预算，所有发送在统一入口限制为默认 60000 UTF-8 字节，避免超过 65535 字节传输帧。短线程的大批工具结果也不会单独触发无谓压缩。
- **交接摘要清理。** 仅移除格式完整的工具调用；摘要中按字面提到的 `<muse_tool>` 标签保留为转义文本，避免吞掉后续交接内容。
- **fake-ip 代理兼容。** `web_fetch` 兼容 HTTP 代理和域名仅解析到 `198.18.0.0/15` 的 TUN 环境，仍拦截私网 IP 字面量及混合私网解析。回环 MCP 端点绕过代理。
- **全局安装审批。** 检测到的全局包安装即使在 `auto` 模式下也必须审批；恢复会话时将持久化的 `auto` 重置为当前配置默认策略。
- **取消、流式顺序与清理。** 所有取消路径发送终态工具通知，shell 取消向下传播；文本更新按 FIFO 先于工具通知发出；修复关闭时线程清理、孤儿清理及热池鉴权失败后的回填。
- **安全与安装器。** 强化 shell 路径和环境变量检查、按命令头限定永久审批、原子编辑、流式工具标签解析；npm 下载增加并发锁、原子 staging 和 SHA-256 sidecar，Release 上传对应校验文件。可设 `MUSEAI_ACP_REQUIRE_SHA256=1` 强制校验。
- **跨平台清理与安装竞争。** 修复 Windows MCP 连接超时后的子进程退出等待；串行回收陈旧安装锁，并保留存活安装进程的锁，避免并发启动器重复安装。测试归档的填充移入压缩包内部，兼容 GNU tar 的严格 gzip 检查。
- **MCP 启动交接与偶发测试。** 在 SDK 接管进程和流后应用包含启动耗时的连接超时，避免启动交接中取消导致子进程泄漏；脱敏测试直接校验元数据字段，避免短测试密钥与随机线程 ID 碰撞造成误报。

## Upgrade notes

- **npm 用户需重装。** 在 v0.2.0 的 GitHub Release 产物和 npm 包发布后运行 `npm install -g museai-acp@0.2.0`，再检查 `museai-acp --version` 为 `0.2.0`，重启 ACP 客户端会话。
- **旧预算配置仍会生效。** 若客户端设置了 `MUSEAI_MAX_TOOL_STEPS` 等变量，请检查并调整；新默认值仅在没有显式配置时使用。
- **uvx 本地路径旧 wheel 缓存排障。** 当 `uvx --from <本地路径> museai-acp` 仍运行旧代码时，先执行 `uv cache dir` 获取缓存根目录，找到其 `archive-v0` 下包含 `museai_acp` 的缓存目录，删除对应目录，再执行 `uv cache clean museai-acp`，然后重新运行并核对版本。

## Known limitations

- 上游依赖 `muse-cli` 的非官方 muse.ai 网关，协议变更需要适配。
- `cloud_muse` 为上游透传模式，本地工具及客户端 MCP 桥接在 `local_coding` 中使用；ACP transport 类型的 MCP 服务暂不支持。
- 恢复会话使用有界本地记录和摘要，在新上游线程中继续；超出保存上限的历史无法完整回放。每轮最多压缩 3 次。
- 图片和音频提示内容尚不支持；二进制附件以资源信息展示。

## Thanks

- [nikships/muse-cli](https://github.com/nikships/muse-cli)：Noise-XX WebSocket 传输。
- [www222fff/muse2api](https://github.com/www222fff/muse2api)：热会话池思路。
- [agentclientprotocol/python-sdk](https://github.com/agentclientprotocol/python-sdk)：ACP v1 SDK。

## License

MIT。

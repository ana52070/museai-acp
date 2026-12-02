# museai-acp

[![CI](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml/badge.svg)](https://github.com/ana52070/museai-acp/actions/workflows/ci.yml)
[![Release](https://github.com/ana52070/museai-acp/actions/workflows/release.yml/badge.svg)](https://github.com/ana52070/museai-acp/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

**把你的 `muse.ai` 个人 Agent 接进 [Codeg](https://github.com/spacering-net/codeg) 和 [Zed](https://zed.dev/acp) 的 ACP（Agent Client Protocol）适配器 —— 单进程、零公网隧道、零无头浏览器。**

`museai-acp` 复用 [nikships/muse-cli](https://github.com/nikships/muse-cli) 的 Noise-XX WebSocket 传输层，借鉴 [www222fff/muse2api](https://github.com/www222fff/muse2api) 的热会话池思路，通过 stdio 讲 ACP v1，花的是**你自己账号**的**你自己额度**。

真账号实测（Windows 11、走代理、各 3 次采样）：冷启 thread 首 token **3.3–3.5 秒**，预热 thread
**1.8–3.8 秒**，中位数提升 **1.17 倍**。热池值得保留，但流传的「冷启 20–40 秒」在这个网关上不成立，
我不会拿它当卖点。

> ⚠️ **不要和 [`BrokkAi/muse-acp`](https://github.com/BrokkAi/muse-acp) 混淆。** 那个项目适配的是 **Meta Muse Code**（终端编程工具）；本项目适配的是 **Meta `muse.ai`**（个人 AI Agent 平台）。上游不同、认证不同、能力不同 —— 两者除了都输出 ACP 之外没有关系。

---

## 两种模式

| 模式 | 谁在干活 | 本地工具 | muse.ai 云端能力 |
| :--- | :--- | :--- | :--- |
| **`local_coding`**（默认） | 你和 muse.ai Agent 对话，但所有文件与 shell 操作都通过 10 个本地适配工具**在你本机**执行 | ✅ `list_files`、`read_file`、`search_files`、`glob_files`、`write_file`、`edit_file`、`run_shell`、`shell_output`、`kill_shell`、`web_fetch` | ❌ 提示词中明确禁止 |
| **`cloud_muse`** | 纯透传：由原生云端 Agent 自己完成 | ❌ | ✅ 云端浏览、Muse Mail、Goals/Tasks、生图 —— 四项均已实测，见下 |

三种审批策略：

| `approval_mode` | 读取 | 白名单只读命令 | 写文件 | 其他 shell |
| :--- | :--- | :--- | :--- | :--- |
| **`ask`**（默认） | 自动 | 自动 | **弹窗询问** | **弹窗询问** |
| `read_only` | 自动 | 自动 | 直接拒绝 | 直接拒绝 |
| `auto` | 自动 | 自动 | 自动 | 自动 |

### 本地工具与长任务行为

| 工具 | 功能 |
| :--- | :--- |
| `list_files` | 列出工作区目录树，默认深度 3。 |
| `read_file` | 按行号读取文本；默认读取第 1-400 行，默认读取字节上限 128 KiB。 |
| `search_files` | 在工作区内搜索文本或正则，支持 `path`、`glob`、大小写选项；默认最多返回 50 条匹配。 |
| `edit_file` | 精确替换文本，支持 `edits` 数组进行同文件多段原子修改；整文件覆盖须显式设置 `overwrite=true`。 |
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

`search_files` 与文件读取一样，在路径沙箱内按 `ask` 和 `read_only` 策略自动放行。多段编辑在审批窗口按顺序展示各段修改，执行完成后展示完整文件的修改前后内容。

### `cloud_muse` 到底能做什么

真账号实测，每项一条提示：

| 能力 | 结果 | 它证明了什么 |
| :--- | :--- | :--- |
| 云端浏览 | ✅ 可用 | 抓取 `https://example.com` 并返回其 `<h1>` 文本（"Example Domain"） |
| Goals / Tasks | ✅ 可用 | 正确列举（该账号的列表恰好为空） |
| Muse Mail | ✅ 可用 | 报出真实接口：`muse-mail` 的 `mailbox` / `messages` / `attachments` / `threads` / `owners` |
| 生图 | ✅ 可用 | 约 21 秒完成，并主动给出后续引导 |

生**视频**不做宣称：没有测过，该账号也无法确认。

两个实践中要注意的点：生图这类 turn 很慢（20 秒以上），客户端超时设得短可能在答案到达前就放弃；
另外临时 thread 的清理可能撞上网关还在跑这类 turn，所以 `session/close` 遇到「会话忙」会重试删除，
而不是把 thread 漏在你的会话列表里。

---

## 架构

```mermaid
flowchart LR
  subgraph client["ACP 客户端（Codeg / Zed）"]
    UI["聊天界面<br/>工具卡片 · 权限弹窗"]
  end

  subgraph proc["museai-acp（单进程）"]
    direction TB
    ACP["acp_server.py<br/>ACP v1 over stdio<br/>JSON-RPC 2.0"]
    PIPE["parser.py<br/>流式 &lt;muse_tool&gt; 解析"]
    POOL["thread_pool.py<br/>热会话池（0-2）"]
    SAFE["security.py<br/>realpath 沙箱<br/>命令白名单"]
    TOOLS["tools.py<br/>5 个原子工具<br/>Unified Diff"]
    TX["transport.py<br/>最小间隔 · 错误分级"]
  end

  subgraph up["上游"]
    GATE["muse-cli 网关<br/>Noise-XX over WSS"]
    MUSE["muse.ai 个人 Agent<br/>（你的账号、你的额度）"]
  end

  UI <-->|stdout: JSON-RPC<br/>stderr: 日志| ACP
  ACP --> PIPE
  ACP --> POOL
  ACP --> SAFE --> TOOLS
  POOL --> TX
  ACP --> TX
  TX -->|protobuf 帧| GATE --> MUSE
```

### 热会话池原理

全新的 muse.ai thread 要先把自己的上下文拉起来才能回答，已经「热」过的则跳过这一步。真账号实测的差距
并不夸张（首 token 热 1.8–3.8 秒 vs 冷 3.3–3.5 秒），但方向稳定，而且消掉的是最坏情况的尾巴，不只是
平均值。因此 `museai-acp` 启动后异步创建 `MUSEAI_WARM_POOL_SIZE`（默认 1，上限 2）个临时 side chat，
各发一条极短的初始化消息并丢弃回复。客户端 `session/new` 时立刻分配一个热 thread，同时后台补齐。
**所有由本适配器创建的 thread 都会在 `session/close` 或进程退出时删除** —— 如果网关回复「会话还在
回消息中」导致删除失败，会自动重试 —— 不会污染你真实的 muse.ai 对话列表。

### 为什么用工具标签而不是云端沙箱

`local_coding` 模式下，系统提示词要求 muse.ai Agent 把本地操作表达为 XML 标签：

```xml
<muse_tool name="edit_file">{"path": "hello.py", "old_text": "", "new_text": "print('hi')\n", "create_if_missing": true}</muse_tool>
```

`parser.py` 是流式状态机而非正则：它会**扣留**任何还可能长成 `<muse_tool` 的尾巴，因此半截标签永远不会闪现到聊天正文里；解析完成后作为真正的 `tool_call` 推送，写文件前附带修改片段预览供审批。

搜索工作区与同文件多段原子修改的标签示例：

```xml
<muse_tool name="search_files">{"pattern":"def main","path":".","glob":"*.py"}</muse_tool>
<muse_tool name="edit_file">{"path":"app.py","edits":[{"old_text":"LIMIT = 1","new_text":"LIMIT = 2"},{"old_text":"DEBUG = True","new_text":"DEBUG = False"}]}</muse_tool>
```

---

## 安装

**不需要 Python。** npm 包会按平台下载自带运行时的二进制：

```bash
npx museai-acp --version                    # 不安装直接试
npm install -g museai-acp                   # 或装上
```

CI 当前提供以下四个平台的预构建产物：

| 平台 | Release 标识 |
| :--- | :--- |
| Windows x64 | `windows-x86_64` |
| macOS Intel | `darwin-x86_64` |
| macOS Apple Silicon | `darwin-aarch64` |
| Linux x64 | `linux-x86_64` |

Windows ARM64（`windows-aarch64`）与 Linux ARM64（`linux-aarch64`）目前没有 CI 预编译产物，
可自行从源码构建，或使用下方 Python/`uv` 安装方式。
安装脚本下载约 23 MB 的 tarball，校验字节数；当 Release 附带 `.sha256` sidecar 文件时，
还会校验 SHA-256。进程锁将并发下载与安装串行化，避免竞争。

想用 Python 那套（或从源码跑）也仍然可以：

```bash
uv tool install git+https://github.com/ana52070/museai-acp@v0.1.7
```

需要 **Python 3.11+** 与 [`uv`](https://docs.astral.sh/uv/)。两种方式下
[`muse-cli`](https://github.com/nikships/muse-cli) 都只作为库依赖提供 Noise-XX 传输层，
你**不需要**它的命令行工具。

### 该选哪种安装

冷启动实测，Windows 11 上 5 次取中位数（`--version`，即进程启动 + 导入）：

| 方式 | 冷启动 | 说明 |
| :--- | :--- | :--- |
| `node` + 内置二进制（onedir） | **约 270 ms** | npm 包装的就是这个 |
| `python -m museai_acp`（venv） | 约 218 ms | 最快，但要求装了 Python |
| `uvx --from …`（缓存已热） | 约 330 ms | 用 `uvx` 配置的客户端走这条 |
| PyInstaller onefile | 约 1157 ms | 已弃用：每次启动都要解压 23 MB |

所以 npm 这条路比手工装好的 Python 环境慢几十毫秒，换来的是用户不用装 Python。这就是它要做的
取舍 —— **它并不比 Python 快**，文档不该说反。

### 走代理或离线

npm 安装脚本遵守 `npm_config_https_proxy` / `HTTPS_PROXY`；`MUSEAI_ACP_RELEASE_BASE` 可以把它指向
镜像而不是 GitHub：

```bash
MUSEAI_ACP_RELEASE_BASE=https://my-mirror.example/museai-acp/v0.1.7 npm install -g museai-acp
```

下载支持断点续传：40 MB 的包在不稳定网络上会用 `Range` 请求重试接着下，而不是每次从零开始；解包前
还会校验字节数，截断的包会被拒绝而不是装上去。

下载失败（域名被墙、断网）时 `npm install` 本身仍然成功，并打印 URL 和应该把二进制放到的确切路径。
下载失败不会破坏安装。

二进制**不是只靠 postinstall 送达**。如果 npm 拦了安装脚本 —— `--ignore-scripts`、
`--strict-allow-scripts`、以及 `npx museai-acp`，这三种都不会跑 postinstall —— 启动器会在首次运行时
自己把二进制下下来，并说明一次。这一点很重要：npm 官方文档写明未来版本将默认拦截未经审核的安装脚本。

### 登录

```bash
museai-acp login           # 粘贴一个 cookie，校验通过才会保存
museai-acp whoami          # 用 muse.ai 校验已保存的登录
museai-acp logout          # 删除登录
```

`login` 只问你要**一个 cookie** —— `hatch_sess` —— 并且在写任何文件之前**先证明它能用**：

1. 调 `POST https://muse.ai/api/auth/check`，与网关自己做的事完全一样。
2. 再调 `GET https://muse.ai/api/session` 拿到你的个人 VM。
3. 两步都成功，才写入 `~/.config/muse-cli/cookies.txt`（Windows 为
   `%USERPROFILE%\.config\muse-cli\`），权限 `0600`，并保留一份 `.bak`。

所以 `login` 报成功就意味着这个登录**真的能用**，不是「文件写进去了」而已。校验失败绝不会覆盖
已有的登录，你手滑粘了个过期值也不会把自己锁在外面。

**cookie 从哪来。** 浏览器打开 <https://muse.ai> 并登录，然后：

| 浏览器 | 位置 |
| :--- | :--- |
| Chrome / Edge / Brave | F12 → Application → Cookies → `https://muse.ai` |
| Firefox | F12 → Storage → Cookies → `https://muse.ai` |
| Safari | Develop → Show Web Inspector → Storage → Cookies |

复制 `hatch_sess` 那一行的**值**，或者把整张 cookie 列表选中复制成一条 `a=b; c=d` 字符串。两种都行；
Netscape 格式的 jar 文件、`{"cookies": {...}}` 的 JSON 导出也都认。`login` 会顺手剥掉 `Cookie:`
前缀、包裹的引号，以及复制粘贴常带进来的 BOM / 零宽字符。

非交互场景（脚本、新机器）也能用：

```powershell
Get-Clipboard | museai-acp login    # Windows PowerShell
museai-acp login < cookies.txt      # 从文件
```

```bash
pbpaste | museai-acp login          # macOS
```

输入回显是关闭的，cookie 不会被记录、打印，也不会出现在任何报错信息里。

> **为什么不用 `muse-cli auth export`？** 那个命令是去**浏览器配置目录里读** cookie：Windows 和 Linux
> 上需要 Chrome 远程调试端口加上 Node 包 `agent-browser`，任何平台都要求你已经在本地浏览器里登录过。
> 对一个被聊天客户端拉起来的适配器来说，这不是对的形状。粘贴一个 cookie 不需要任何浏览器自动化，
> 而且校验用的是同一批接口 —— 既更简单，也更可靠。

### CLI 命令

| 命令 | 作用 |
| :--- | :--- |
| `museai-acp login` | 校验并保存会话 cookie。 |
| `museai-acp whoami` / `museai-acp logout` | 检查或删除已保存的登录。 |
| `museai-acp cleanup` | 清理账号中残留的 `museai-acp` 临时对话，默认只清理超过 600 秒的孤儿会话。 |
| `museai-acp cleanup --dry-run` | 预览将被清理的临时对话。 |
| `museai-acp cleanup --all` | 清理全部匹配的临时对话，不受存活时间限制。 |
| `museai-acp print-codeg-config --npx` | 生成 npm 形式的 Codeg 配置。 |
| `museai-acp --selftest` / `museai-acp --mock` | 执行自检或启动离线 mock 适配器。 |

### 自检

```bash
museai-acp --selftest     # 离线校验；若已保存登录，会额外做一次真实校验
```

输出 JSON，失败时退出码非零。10 项本地检查不需要账号；`muse_login` 那一项在没有登录时报 **skip**，
已保存的登录失效时报 **fail**，正常时报 **pass** 并带上你的 VM id。所以过期 cookie 会变成一条红色检查项，
而不是用到一半才发现。

### 无账号试用

```bash
museai-acp --mock
```

Mock 上游能在完全离线下驱动整套协议 —— 流式文本、工具卡片、权限弹窗 —— 特别适合在登录前先把客户端配好。在 Codeg 真实客户端里跑过的端到端记录见 [`E2E_TEST_REPORT.md`](E2E_TEST_REPORT.md)，而 `scripts/e2e_codeg_browser.py` 把这套流程变成可执行的断言。

---

## 客户端接入

### Codeg

```bash
museai-acp print-codeg-config --npx     # npm 分发（推荐）—— 不需要 Python
museai-acp print-codeg-config           # uvx，指向本仓库
museai-acp print-codeg-config --mock    # 无账号版本（两种形式都可用）
```

把输出粘贴到 **Codeg → Settings → Agents → Add custom agent → JSON**；若智能体已存在，则粘贴到
**编辑智能体** 对话框里的 **分发信息（JSON）** 输入框。

包上了 npm 之后推荐用 `--npx`，输出长这样：

```json
{
  "id": "museai-acp",
  "name": "museai-acp (muse.ai)",
  "version": "0.1.7",
  "distribution": {
    "npx": {
      "package": "museai-acp@0.1.7",
      "args": [],
      "env": {}
    }
  }
}
```

这种形式不需要 Python，也不需要仓库：Codeg 会自己执行 `npm install -g museai-acp@0.1.7`，然后用装好的
启动器。版本号是刻意钉在 `package` 里的 —— 以后若发了不兼容版本，不会悄悄改变已有配置实际运行的东西；
要升级请自己改这个版本号。

如果你想继续用本地形式，默认的 `uvx` 输出是这样：

```json
{
  "id": "museai-acp",
  "name": "museai-acp (muse.ai)",
  "description": "ACP adapter for Meta muse.ai personal agents. …",
  "version": "0.1.7",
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

几个都是从踩坑里得来的点：

- **`npx` 块里没有 `cmd` 字段。** 形状就是 `package` 加可选 `args`/`env`，和 ACP 注册表
  （`cdn.agentclientprotocol.com/registry/v1/latest/registry.json`）一致。可执行文件由 Codeg 从包的
  `bin` 推导。在 `npx` 块里多写个 `cmd` 不报错，但没有任何作用。
- **`uvx` 要给路径，不能给包名。** Python 包没上 PyPI，`uvx` 用裸名字会在 preflight 报
  *"museai-acp was not found in the package registry"*。`cmd` 指明 uvx 解析出环境后要跑哪个可执行文件。
- **`binary` 必须有 `archive` 链接。** 只给本地 `command` 会被 HTTP 422 拒掉
  （`missing field 'archive'`），所以不提供这种形式。
- **切成 `npx` 后要点一次「安装」。** 在包被全局安装之前，Codeg 会把版本检查标为 FAIL（"本地：未安装"）。
  它会替你执行 `npm install -g museai-acp@<version>`，装完标记就消失 —— 如果没消失，重启 Codeg，
  它缓存了 npm prefix。

然后打开一个文件夹、用该 Agent 新建会话，界面上应出现 **Mode** 与 **Approval** 下拉框。

### Zed

在 `~/.config/zed/settings.json` 中：

```json
{
  "agent_servers": {
    "museai-acp": {
      "command": "museai-acp",
      "args": [],
      "env": { "MUSEAI_WARM_POOL_SIZE": "1" }
    }
  }
}
```

### 其他 ACP 客户端

把 `museai-acp` 设为 agent 命令即可。它讲 ACP v1 over stdio：stdout 上是每行一条 JSON-RPC 2.0，所有日志走 stderr。

---

## 配置项

全部通过环境变量配置，可直接放进客户端的 `env` 块。

| 变量 | 默认值 | 含义 |
| :--- | :--- | :--- |
| `MUSEAI_MODE` | `local_coding` | 初始模式：`local_coding` 或 `cloud_muse`。 |
| `MUSEAI_APPROVAL_MODE` | `ask` | 初始审批策略：`ask`、`read_only`、`auto`。 |
| `MUSEAI_WARM_POOL_SIZE` | `1` | 预热线程数。`0` 关闭，最大 `2`。 |
| `MUSEAI_WARM_POOL_IDLE_TTL_SEC` | `600` | 热线程空闲回收时间。 |
| `MUSEAI_WARM_POOL_READY_TIMEOUT_SEC` | `90` | 单次预热的超时。 |
| `MUSEAI_MIN_INTERVAL_MS` | `800` | 上游请求最小间隔（防风控）。 |
| `MUSEAI_MAX_TOOL_ROUNDS` | `200` | 每次用户请求的工具批次硬上限，取值限制为 1–10000。 |
| `MUSEAI_MAX_CALLS_PER_ROUND` | `12` | 单批工具调用上限，取值限制为 1-32；超出的调用留待模型后续请求。 |
| `MUSEAI_AUTO_NUDGE_LIMIT` | `2` | 非计划驱动分支的意图与工具后片段续推上限，取值 0–4，0 关闭；每次用户请求合计最多 4 次。 |
| `MUSEAI_COMPLETION_PROBE_LIMIT` | `2` | 非 mock 上游短纯文本回复的隐藏完成确认探针上限，取值 0–4，0 关闭。 |
| `MUSEAI_MAX_TOOL_STEPS` | `600` | 每次用户请求累计执行工具调用硬上限，取值限制为 1–100000；包括拒绝、失败和解析错误调用，内部计划及完成工具不计入。 |
| `MUSEAI_MAX_IDLE_CONTINUES` | `3` | 连续无进展续推上限，最小为 0；工具执行或有效更新计划后清零。 |
| `MUSEAI_CHECKPOINT_ROUNDS` | `20` | 检查点间隔，0 关闭。 |
| `MUSEAI_PROTOCOL_REFRESH_ROUNDS` | `8` | 精简协议重新注入间隔，0 关闭；与检查点同轮触发时合并通知。 |
| `MUSEAI_READ_LIMIT_BYTES` | `131072` | 文件读取字节上限，默认 128 KiB，最小 1024。 |
| `MUSEAI_SHELL_OUTPUT_LIMIT` | `8000` | shell 最终合并输出的字符上限。 |
| `MUSEAI_SHELL_TIMEOUT_SEC` | `120` | `run_shell` 的默认超时及单次超时上限，配置取值限制为 1-600 秒。 |
| `MUSEAI_LIST_MAX_DEPTH` | `3` | `list_files` 深度上限。 |
| `MUSEAI_REPLY_TIMEOUT_SEC` | `240` | 等待完整回复的最长时间。 |
| `MUSEAI_FIRST_TOKEN_TIMEOUT_SEC` | `120` | 等待**首个**响应的最长时间。 |
| `MUSEAI_REPLY_POLL_SEC` | `1.0` | 流式期间的历史轮询间隔。 |
| `MUSEAI_ALLOW_OUTSIDE_CWD` | `false` | 沙箱逃生舱。请保持关闭。 |
| `MUSEAI_PROXY` | 自动 | 上游代理。默认取 `HTTPS_PROXY`，再退回 Windows 系统代理。 |
| `MUSEAI_MOCK` | `false` | 等同 `--mock`。 |
| `MUSEAI_LOG_LEVEL` | `INFO` | `DEBUG`、`INFO`、`WARNING`、`ERROR`。 |
| `MUSE_COOKIES_FILE` | muse-cli 默认 | 覆盖 cookie 文件路径。 |
| `MUSE_CLI_CONFIG_DIR` | `~/.config/muse-cli` | 覆盖 muse-cli 配置目录。 |

### 走代理

如果你的网络需要代理才能访问 meta.com 的基础设施（公司代理，或本地的 VPN / Clash 客户端），适配器会
自动识别：

1. `MUSEAI_PROXY`，其次 `HTTPS_PROXY` / `ALL_PROXY`（大小写均可）；
2. 都没有时，读 Windows 注册表里的系统代理。

设 `MUSEAI_NO_PROXY=*` 可强制直连。只写 `host:port` 也行，会自动补 `http://`。

这一点比听起来重要。`muse-cli` 用的 HTTP 客户端 `curl_cffi` **不会**自己读 Windows 系统代理；更要命的
是它的 `WebSocket.connect()` **接受 `proxies=` 参数但完全忽略它**。没有上面这层处理后，症状很有误导性：
`museai-acp login` 会成功（因为浏览器和 `Invoke-WebRequest` 都遵守系统代理），但聊天连接超时，看起来像
服务器故障。现在适配器把代理设到 libcurl 层，那是唯一能真正作用到 WebSocket 的地方。

### 上下文管理

长任务默认在当前 thread 的累计发送与接收文本，加上下一条待发送消息超过 **240000 字符**时自动压缩。字符数包含系统提示词，是上下文用量的近似指标。`local_coding` 在工具执行结束、发送工具结果或续推消息前检查；`cloud_muse` 在新一轮对话发送前检查。

压缩会向旧 thread 请求最多 6000 字符的交接摘要，再切换到新 thread，重新注入完整系统提示词、MCP 工具说明、`[CONTEXT HANDOFF]` 摘要、剩余计划及待发送消息。摘要回复不显示在聊天中，客户端只显示简短压缩提示。摘要请求失败或内容过短时，使用原始与最近请求、计划、成功编辑的文件路径和最近工具调用构建本地摘要。旧 thread 在后台删除；每轮最多压缩 3 次，达到上限后继续执行。

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| `MUSEAI_COMPACT_THRESHOLD_CHARS` | `240000` | 自动压缩阈值；`0` 关闭自动压缩，仍可手动 `/compact`。 |
| `MUSEAI_MAX_TOOL_RESULT_CHARS` | `20000` | 单条工具结果发送上游前的字符上限，最小 `256`；保留首尾和截断提示，可用 `read_file` 行范围或 `search_files` 获取更多内容。 |

本地 `history` 只保留最近 40 条记录。会话空闲时可执行 `/compact` 保留交接摘要并立即轮换，或执行 `/clear` 放弃上下文并清空计划、编辑路径与本地记录。`/status` 显示当前 thread 字符数、阈值、使用百分比和会话累计压缩次数。

### 斜杠命令

| 命令 | 作用 |
| :--- | :--- |
| `/mode local_coding` \| `/mode cloud_muse` | 会话内切换模式。 |
| `/status` | 显示版本、模式、审批策略、工具批次与调用上限、shell 超时、热池状态、登录态和 cwd。 |
| `/clear-pool` | 删除热线程并重建池。 |
| `/compact` | 立即压缩并轮换线程，显示压缩前字符数与摘要长度。 |
| `/clear` | 清空上下文、计划及本地记录，切换新线程。 |
| `/shells` | 列出本会话所有后台 shell 的命令、状态和运行时长。 |
| `/help` | 列出斜杠命令与全部本地工具。 |

---

## 安全模型

* **路径沙箱**：每个路径先 `os.path.realpath` 解析，必须位于会话 `cwd` 之内。`../` 穿越与指向外部的符号链接都会被拒绝 —— 校验发生在链接解析**之后**，所以链接无法用来逃逸。
* **只读命令白名单**：`cat`、`ls`、`dir`、`grep`、`find`、`git status`、`python --version` 等在 `ask` 模式下也必须先通过工作区路径校验，路径参数中的 `../`、绝对路径、`~` 和指向工作区外部的符号链接会被拒绝。`env` / `printenv` 在 `ask` 模式下需要人工审批，不再自动放行。任何含 `|`、`;`、`&&`、`>`、`$()` 或反引号的命令**永不**自动放行，因此白名单首词无法被塞进复合命令里偷跑。
* **写前审批**：需要审批时，`edit_file` 先展示请求中的替换片段；多段编辑逐段展示。用户允许后，工具验证全部修改并原子写入，执行结果展示完整文件的修改前后内容。
* **凭证零暴露**：任何 cookie / token 都不会被读进提示词、写进日志或发给客户端。`--selftest` 只报告凭证**是否存在**，绝不输出内容。
* **破坏半径可控**：每次用户请求的工具批次与累计调用数均有上限，shell 输出首尾截断，超时或取消时按进程树杀子进程。

---

## 风险与使用边界 —— 请务必阅读

`museai-acp` 通过**非官方、逆向得到的网关**（经 `muse-cli`）访问 muse.ai。这意味着：

* **仅限个人低频交互使用。** 它面向一个人驱动一个账号的交互场景。不要用于批处理、多用户服务或生产自动化后端。
* **不要高频刷量。** 默认值刻意保守：单并发、800 ms 最小间隔、鉴权失败不死循环重试。调高这些值可能导致限流或账号风险。
* **随时可能失效。** muse.ai 可能更改协议或封堵该方式。本项目与 Meta、muse.ai 均无关联、无背书。
* **额度由你承担。** 每次提问消耗你自己账号的配额。
* **沙箱保护的是你的文件系统，不是你的账号。** 路径与命令护栏限制**模型**在本地能做什么，并不能让上游服务变得可信。
* **`auto` 就是全自动（但保留全局环境变更护栏）。** 该模式下模型可以不经询问写文件、跑普通命令，但对工作区外的全局安装包操作（如全局 `pip install`、`uv pip install --system`、`npm install -g`、`choco`/`winget`/`scoop install`）仍会弹窗请求确认。仍请只在可信的临时目录里使用。

如果这些限制不符合你的场景，请使用官方支持的 Provider。

---

## 开发

```bash
git clone https://github.com/ana52070/museai-acp
cd museai-acp
uv sync --all-extras
uv run ruff check .
uv run pytest -v
uv run museai-acp --selftest
uv run python scripts/e2e_codeg_browser.py   # 离线 E2E 回放，不需要账号
```

使用上方命令运行完整 pytest 套件、`--selftest` 和 `scripts/e2e_codeg_browser.py`，以实际输出检查当前代码。
E2E 脚本执行离线 mock stdio 场景，并检查本机已有的 Codeg transcript；`--skip-stdio` 仅检查 transcript。
只有首个 prompt 包含 `demo.py` 或显式传入 `--strict-demo` 时，才要求至少 3 个 chunk、3 次工具调用和 diff。
无 prompt 的会话跳过；无 `turn_end` 且最后更新时间距今不足 60 秒的会话跳过，达到该阈值仍无结束记录则失败。
历史记录见 [`E2E_TEST_REPORT.md`](E2E_TEST_REPORT.md)。

目录结构：

```
src/museai_acp/
  cli.py           入口与子命令
  acp_server.py    ACP v1 生命周期、模式、审批、工具循环
  transport.py     muse-cli Noise 网关的薄适配层
  thread_pool.py   热会话池与清理保证
  parser.py        流式 <muse_tool> 解析器
  tools.py         10 个工具 + Unified Diff
  security.py      路径沙箱、命令白名单、策略判定
  prompts.py       local_coding / cloud_muse 系统提示词
  mock_gateway.py  离线上游（测试与 UI 联调）
  config.py        环境变量配置
  selftest.py      --selftest 检查
scripts/
  e2e_codeg_browser.py  E2E 报告的可执行版本
```

## 许可证

MIT，见 [LICENSE](LICENSE)。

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

创建或恢复会话时，适配器先读取 `~/.museai-acp/AGENTS.md`，再从外层目录到当前目录依次加载
`AGENTS.md`、`CLAUDE.md`、`MUSE.md`。向上查找最多 8 层，遇到 Git 根目录、用户主目录或文件系统根即停止。
指令使用 UTF-8，单文件最多 16 KiB、合计最多 32 KiB，超出时标记截断；解码失败会记录警告并跳过。
两种模式都会注入这些指令，压缩换线程后会重新注入。

`/memory` 显示路径和加载字节数；`/memory reload` 重新读取，下一条消息应用新指令。
`/status` 也显示文件列表。设置 `MUSEAI_PROJECT_INSTRUCTIONS=0` 可关闭文件加载。
ACP 客户端可通过 `systemPrompt` 的 `append` 模式追加文本指令；适配器保留自身工具协议，拒绝 `override`。

## @文件上下文

支持 ACP `resource` 嵌入文本及 `resource_link` 文件引用。嵌入文本以 `<attached_file>` 包裹，
单项最多 64 KiB；工作区内不超过 32 KiB 的 UTF-8 文本文件引用直接内联，包括 Windows `file:///D:/...` 路径。
工作区边界沿用 `MUSEAI_ALLOW_OUTSIDE_CWD` 配置。附件文本每次合计最多 160 KiB，超过预算的附件保留引用，
可通过 `read_file` 继续查看。二进制资源显示 URI、类型和字节数，图片与音频显示不支持的占位说明。

## 会话恢复

默认启用 ACP `session/load` 与 `session/list`，客户端可用其恢复入口重新打开会话。
`/sessions` 列出当前目录最近 10 个会话；协议列表按更新时间倒序、每页 50 个，可按工作目录筛选。
关闭会话后仍保留本地记录。恢复时先向客户端回放用户消息、助手可见文本和计划，再在新上游线程上继续；
下一条消息包含完整系统提示词、重新加载的项目指令、摘要和最近对话。

默认目录为 Windows `%LOCALAPPDATA%\museai-acp\sessions`；其他平台为
`${XDG_STATE_HOME:-~/.local/state}/museai-acp/sessions`。使用 `MUSEAI_STATE_DIR` 自定义目录。
每个会话以 JSON 原子写入，保留最近 60 条消息、每条最多 8 KiB，并清理超过 30 天或超出 200 个的旧会话。
文件包含用户可见对话和任务状态，请按项目数据管理该目录。
`MUSEAI_PERSIST_SESSIONS=0` 关闭写入及 load/list 能力声明，使客户端准确识别当前可用功能。

English docs: [README.md](README.md)

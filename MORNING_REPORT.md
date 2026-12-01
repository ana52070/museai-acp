# 早晨报告 — `museai-acp` v0.1.3

> 一夜无人值守跑完。所有能自动验证的部分**已真跑通**；唯一跳过的是需要 muse.ai 账号的真机测试 ——
> 这台机器上没有任何凭据，按你的交代「拿不到账号测试就先别测试」，没有伪造这部分结果。

---

## 一、结论先说

| 项 | 状态 |
| :--- | :--- |
| 代码 / 测试 / 文档 / CI-CD | **全部完成** |
| 自动化验证（lint / 单测 / 自检 / E2E 回放） | **全绿** |
| Codeg 真实客户端端到端（离线 `--mock`） | **4 个场景全过**，11 张截图 + 原始报文留证 |
| **真实 muse.ai 账号联调** | **已跑通** —— 对话 + 工具循环全过（你提供的 cookie 生效了） |
| GitHub 发布 | **已推送** `ana52070/museai-acp`，CI 9 格全绿，**`v0.1.3`** 已带产物出门（历次修补见第九节） |

一句话：**产品是能用的，缺的只是「用真账号打一次」这一步验证。**

---

## 二、五个阶段

| 阶段 | 目标 | 结果 | 说明 |
| :--- | :--- | :--- | :--- |
| **P1** 骨架 + 配置 | `pyproject.toml`、`config.py`、`prompts.py` | **通过** | Python 3.11+ / hatchling / MIT / `uv` |
| **P2** 工具 + 安全 | 4 个工具、路径沙箱、命令白名单、三档审批 | **通过** | `security.py` 对 symlink 逃逸也拦（realpath 后再判定） |
| **P3** 协议层 | 流式 `<muse_tool>` 解析器、`muse-cli` 传输、热会话池 | **通过** | 解析器 6 类边界用例；池子 0/1/2 均有测试 |
| **P4** ACP 服务 | ACP v1 全方法集、双模式、工具循环、斜杠命令 | **通过** | 用官方 `agent-client-protocol==1.1.0` SDK，stdout 纯净由 SDK 保证 |
| **P5** 交付 | 测试、CI/Release、双语文档、E2E 报告 | **通过** | 见下 |

> 关于「每阶段必须自动化验证通过才前进」：P1–P5 每一步都跑了 `ruff` + `pytest` + `--selftest`，
> 没有跳过。中途遇到的真实 bug 都记在下面第五节，全部修掉且补了回归用例。

---

## 三、验证结果（可复现）

```bash
uv sync --all-extras
uv run ruff check .                            # All checks passed!
uv run pytest -q                               # 242 passed, 1 skipped
uv run museai-acp --selftest                   # ok: true  (10 pass / 0 fail / 1 skip)
uv run python scripts/e2e_codeg_browser.py     # 37 passed, 0 failed, 0 skipped
uv build                                       # wheel + sdist
```

`--selftest` 的 JSON 原文在 `docs/e2e-evidence/selftest.json`。11 项检查里唯一 skip 的是
`muse_login`，因为 `~/.config/muse-cli/cookies.txt` 不存在 —— 这正是需要你早上补的那一步。
注意它现在是**真校验**：一旦你登录了，这一项会真的去调 muse.ai；cookie 过期会变成 `fail`（`ok: false`），
而不是默默 pass。

### 测试分布（242 个）

| 文件 | 数量 | 覆盖 |
| :--- | :--- | :--- |
| `tests/test_parser.py` | 36 | 分块/跨块标签、JSON 修复、超大标签、`flush` |
| `tests/test_tools_security.py` | 86 | 路径沙箱、命令判定、审批策略、四个工具、diff、截断 |
| `tests/test_thread_pool.py` | 16 | 池子容量、租借/归还、失败删除重试、关闭清理 |
| `tests/test_acp_e2e.py` | 24 | 真起进程走 stdio：握手、工具循环、权限、取消、关闭、斜杠命令 |
| `tests/test_auth.py` | 52 | 登录：四种 cookie 格式解析、在线校验各错误分支、0600 落盘、CLI 三条命令 |
| `tests/test_proxy.py` | 20 | 代理解析、curl_cffi HTTP/WebSocket 补丁、凭据脱敏 |
| `tests/test_cli.py` | 8 | `print-codeg-config` 的形状、`--selftest` 的 JSON、stdout/stderr 分离 |

### CI / Release

- `.github/workflows/ci.yml` — 3 OS × 3 Python（3.11/3.12/3.13）共 9 格，每格都跑
  `ruff` → `pytest` → `--selftest`（断言 `ok: true`）→ **E2E 回放**；另有独立 build job，
  装 wheel 后实跑 `--version` 和 `--selftest`。
- `.github/workflows/release.yml` — 打 `v*` tag 触发，先校验 tag 与包版本一致，再 lint/test，
  然后 `uv build` + `softprops/action-gh-release@v2` 发 Release（正文取
  `RELEASE_NOTES.md`，文件名不带版本号，省得每次发版都改 workflow）。

---

## 四、Codeg 端到端实录

环境：Windows 11 · Codeg 0.50.1 · 通过 `uvx --from D:\vscode_project\museai-acp museai-acp --mock`
注册成自定义 agent。**走的是 Codeg 真实客户端代码路径，不是我自己写的测试壳。**

| # | 场景 | 结果 |
| :--- | :--- | :--- |
| 1 | 表单注册 + Codeg 自己的 preflight | **PASS**（`installed_version: 0.1.0`、`available: true`） |
| 2 | 流式文本 + 工具卡片 + 权限弹窗 + 工具循环 | **PASS** |
| 3 | 审批选择器 + `/status` `/mode` `/help` | **PASS** |
| 4 | 会话关闭 / 取消 / 进程干净退出 | **PASS** |
| 5 | 真 muse.ai 账号对话 | **跳过** |

场景 2 的原始报文（`docs/e2e-evidence/acp-transcript-sess-1624122560c64fba.jsonl`）里可以逐条看到：

```
prompt      → 创建 demo.py … 然后运行它并汇报输出
chunk ×6    → 文本分 6 段流式到达（不是一次性糊上来）
tool_call   → list_files  (read)      → completed: ".: empty directory"
tool_call   → edit_file   (edit)      → completed: diff +print('hello museai-acp')
tool_call   → run_shell   (execute)   → completed: "hello museai-acp", ok:true
turn_end    → stopReason=end_turn, durationMs=26073
```

三个关键点：

1. **`<muse_tool>` 标签一次都没漏进文本流** —— 解析器在流式消费，其中一个闭合标签被切成两块也拼回来了。
2. **权限在副作用之前** —— `edit_file` 卡片在 `pending` 停了 15 秒，正好是人点「允许」的时间；
   `run_shell` 同样。只读的 `list_files` 没有弹窗，符合 `ask` 策略。
3. **副作用是真的** —— `demo.py`（26 字节）真的落在磁盘上，`run_shell` 真的执行了它并抓到 stdout。

证据文件：

- `docs/e2e-screenshots/01…11-*.png` —— 11 张截图（注册表单、preflight 通过、审批选择器、
  权限弹窗、工具循环完成、四条斜杠命令、切回 `local_coding`）
- `docs/e2e-evidence/` —— ACP 报文原文、Codeg 侧 ACP 事件日志（已 grep 过，无 token / cookie 泄漏）、
  自检 JSON
- 完整分析见 **`E2E_TEST_REPORT.md`**

进程卫生也核过：探针跑完没有任何 `museai_acp` 残留进程，stderr 无 `Traceback` / `ERROR`。

---

## 五、夜里踩到并修掉的真实问题

这些不是「顺手改改」，都是会让用户第一眼就撞上的坑：

| 问题 | 现象 | 修法 |
| :--- | :--- | :--- |
| 解析器丢闭合标签 | 当 `</muse_tool>` 被切成两块到达时，工具调用整条丢失 | 缓冲区尾部保留 `len(闭标签)-1` 字节 |
| 热池不补充 | 借出去的线程永不归还位，池子逐渐空掉 | `_maintain` 改成 `target - len(ready)`（原来的 `-loaned` 是错的） |
| `python -m museai_acp` 起不来 | `No module named museai_acp.__main__` | 补 `__main__.py` |
| `mock_tool_loop` 自检崩 | `SendResult` 不可迭代 | 取 `.text` |
| Codeg 表单 422 | `binary` distribution 少 `archive` 字段 | 改用 `uvx` + 本地路径 + `cmd` |
| Codeg preflight 失败 | `uvx` 按名字找不到未上 PyPI 的包 | `package` 给本地绝对路径，`cmd` 指定可执行名 |
| `print-codeg-config` 输出错形状 | 生成 `binary` + 本地 `command`，被 Codeg 接口 422 拒；改成裸包名后又因未上 PyPI preflight 失败 | 改成 `uvx` + 本地路径 + `cmd`，并加 `tests/test_cli.py` 钉死这个形状 |

另外两条是我自己搭 E2E 时的方法论教训，写下来省你下次的时间：Codeg 的 Web UI 里 Radix tab 和
agent 列表行**不吃合成事件**，必须调 `__reactProps$…` 上的 handler；composer 是 TipTap 的
ProseMirror，文本只能走 `el.editor.chain()…insertContent()`，而且 DOM 里有 4 个
`contenteditable`（3 个是 `visibility:hidden` 的僵尸副本），得挑可见的那个。这些都不影响最终用户。

---

## 六、我留在你机器上的东西（请过目）

| 位置 | 内容 | 要不要清 |
| :--- | :--- | :--- |
| `D:\vscode_project\museai-acp\` | 整个项目 | 留着 |
| Codeg 自定义 agent：**`museai-acp (mock)`** | DB `custom_agent` id=3，`uvx` + 本地路径 + `--mock` | **故意留着**：你早上可以先点它两下确认 UI 链路通，再去配真账号那版。不想要就在 **Settings → Agents** 里删掉 |
| Codeg 会话 `…\chat-sessions\2026-11-30\65a514f538084d40b47962fcddaf6fc2\` | E2E 留下的 `demo.py`（26 字节）和这条聊天记录 | 可删 |
| Codeg 内置浏览器标签页 `127.0.0.1:3080/workspace` | 停在 E2E 那条会话上 | 可关 |
| `_scratch/` | 我调试用的探针脚本，已在 `.gitignore` 里 | 可删 |
| `dist/` | 本地构建的 wheel + sdist（也在 Release 上） | 可删 |

**没有**提交任何 cookie / token / API key / 真实聊天日志（`.gitignore` 里做了硬拦截，提交前也 grep 过）；
**没有**碰你其它项目目录和全局配置。

---

## 七、你早上要做的三件事

### 1. 用真账号跑一次（唯一被跳过的验证）

**登录现在是一条命令的事，不再需要 Chrome 远程调试、不需要 agent-browser、不需要 Node.js。**

```powershell
cd D:\vscode_project\museai-acp
uv run museai-acp login          # 粘贴一个 cookie，校验通过才保存
uv run museai-acp whoami         # 再确认一次：会真的问 muse.ai
uv run museai-acp --selftest     # 期望 11/11，muse_login 从 skip 变 pass
```

`login` 只问你要**一个 cookie**：`hatch_sess`。怎么拿：

1. 浏览器打开 <https://muse.ai> 并登录。
2. 按 F12 打开开发者工具：
   - **Chrome / Edge / Brave**：Application → Cookies → `https://muse.ai`
   - **Firefox**：Storage → Cookies → `https://muse.ai`
   - **Safari**：Develop → Show Web Inspector → Storage → Cookies
3. 找到 `hatch_sess`，复制它的**值**。或者把整张 cookie 列表选中复制成一条 `a=b; c=d` 字符串，也行。

粘贴进去（输入是隐藏的），它会：

1. 调 `POST https://muse.ai/api/auth/check` —— 和网关自己做的事完全一样；
2. 再调 `GET https://muse.ai/api/session` 拿到你的个人 VM；
3. 两步都成功，才写入 `%USERPROFILE%\.config\muse-cli\cookies.txt`，权限 0600，并保留一份 `.bak`。

**所以 `login` 报成功就意味着登录真的能用**，不是「文件写进去了」而已。校验失败不会覆盖已有的登录，
粘错了也不会把自己锁在外面。想换账号就加 `--force`。

如果 401，说明 cookie 过期或没复制全，重新登录一次再粘。如果提示网络问题，检查代理/VPN ——
我在自己这台机器上实测过：假 cookie 能收到 muse.ai 真实返回的 401，说明链路是通的。

非交互也能用：

```powershell
Get-Clipboard | uv run museai-acp login    # 直接从剪贴板
```

然后测真实对话：

把 Codeg 里那个 `museai-acp (mock)` 的 `--mock` 去掉（或直接粘
`uv run museai-acp print-codeg-config` 的输出），开一个**空目录**当工作区，发一句
「列一下当前目录，然后建个 hi.py 打印 hello，跑一下」。预期：权限弹两次、工具卡片三张、约 20–40s
出第一个 token（第一次冷启动）。再说一句话，第二个 turn 应该明显更快 —— 那就是热池生效了。

### 2. 看一眼发布有没有正常出门

```powershell
gh release view v0.1.3 --repo ana52070/museai-acp
```

我已经核过了：assets 只有 `museai_acp-0.1.3-py3-none-any.whl` 和 `museai_acp-0.1.3.tar.gz` 两个，
没有上次那个多余的 `default.gitignore`。CI 徽章是绿的就说明 9 格矩阵全过。

### 3. （可选）把这个项目挂到 PyPI

现在 `uvx museai-acp` 还不行，因为包没上 PyPI —— 注册时得给本地路径。想让人一条命令跑起来的话：

```powershell
uv build
uv publish            # 需要 PyPI token
```

上了之后，`README` 里"从注册表直接 `uvx museai-acp`" 的那条路才真正可用。

---

## 八、真实账号联调结果（你给 cookie 之后补上的）

你把 cookie 贴给我之后，整条链路真跑通了 —— 这是这份报告里唯一从「推测」变成「实测」的部分。

### 实测记录

```
登录验证      : OK — vm f2866e3b-f05e-4533-873a-e8cbcbe33f54
--selftest    : 11 passed / 0 failed / 0 skipped   ← 第一次满分
网关连接      : 0.9s（第一次冷连 4.2s）
首 token      : 3.3s（第一次 6.0s）
回复原文      : 'MUSEAI_ACP_LIVE_OK'   ← 我要求它逐字返回的标记，完全匹配
线程清理      : 已删除
```

**完整 ACP 工具循环也跑通了**（9.8 秒）：

```
prompt  : Create a file named live.txt containing LIVE_TOOL_OK, then read it back
tool 1  : edit_file  "Create live.txt"   → 权限弹窗 ×1 → 批准
tool 2  : read_file  "Read live.txt"
stopReason: end_turn
磁盘验证: live.txt 存在，内容 'LIVE_TOOL_OK'
```

也就是说：**真账号 → 真模型 → 权限门 → 本地工具写文件 → 读回验证**，这个闭环是实测过的。

### 期间发现并修掉的一个关键 bug

第一次真跑时，登录成功但聊天连接**超时**。查下来是：

| 事实 | 说明 |
| :--- | :--- |
| 系统开了代理 `127.0.0.1:7896`（verge-mihomo） | 你的网络环境需要代理才能到 meta.com |
| `curl_cffi` 不读 Windows 系统代理 | 所以直连超时 |
| `curl_cffi` 的 `WebSocket.connect()` **接受 `proxies=` 但静默忽略** | 我用「指向一个死代理还能跑满 20 秒超时」证明了这点 |
| 只有 `curl_options={CurlOpt.PROXY: ...}` 能真正作用到 WebSocket | 改成这个后 0.6 秒连上 |

这个 bug 的误导性很强：`login` 会成功（浏览器和 `Invoke-WebRequest` 都遵守系统代理），只有聊天超时，
看起来像服务器故障。现在适配器会自动读 `MUSEAI_PROXY` → `HTTPS_PROXY` → Windows 注册表，并在 libcurl
层注入，登录和聊天走同一个代理。

### 仍然没验证的（比之前少了很多）

1. **热池的实际加速比**。上面 0.9s/3.3s 是冷连数字；热池「~5s vs 20–40s」的对比我还没系统测过。
2. **`cloud_muse` 模式的云端能力**（浏览、Muse Mail、Goals）—— 需要专门测一轮。
3. **多客户端兼容性**。只在 Codeg 上验证过；Zed 的配置片段是照 ACP 规范写的，没实跑。
4. **`load_session` 未实现**。ACP 会话来跨适配器重启不可恢复 —— 这是有意为之，已在 README
   「已知限制」里写明，不是 bug。

---

## 九、发布信息

- 仓库：<https://github.com/ana52070/museai-acp>（public，MIT）
- **用 v0.1.3**：<https://github.com/ana52070/museai-acp/releases/tag/v0.1.3>
- 构建产物（已挂在 Release 上）：
  - `museai_acp-0.1.3-py3-none-any.whl`
  - `museai_acp-0.1.3.tar.gz`

### 三个版本各自修了什么

| 版本 | 改动 | 起因 |
| :--- | :--- | :--- |
| v0.1.0 | 首个公开版本 | —— |
| v0.1.1 | 修 `print-codeg-config` 的输出形状；修 Release 混进垃圾附件 | 自查发现：生成的 `binary` 形状被 Codeg 接口 422 拒；`dist/*` 把 hatchling 的占位 `.gitignore` 一起传了 |
| v0.1.2 | **重写登录功能**（`login` / `whoami` / `logout`）；`--selftest` 的 `muse_login` 改为真校验；修 E2E 脚本把空 transcript 当失败 | 你问「如何登录」，我一查发现原来的 `login` 只是转调 `muse-cli auth export`，在本机直接报 "muse-cli is not on PATH"，而且那条路在 Windows 上本来就得靠 Chrome 远程调试 + agent-browser |
| **v0.1.3** | **加代理支持**；`login` 支持粘贴裸 cookie 值 | **真机联调发现的**：登录成功但聊天超时，根因是 `curl_cffi` 不读 Windows 系统代理、且它的 `WebSocket.connect()` 接受 `proxies=` 却静默忽略 |

**这几版之间 ACP 服务、传输、热池、解析器、工具、安全层代码完全一致**，改动只落在 CLI、发布流程和新增的传输层代理支持上。
测试数：162 → 170（钉配置和发布的坑）→ 222（52 个登录相关）→ **242**（20 个代理相关）。

### 登录这块具体是怎么重写的

原来那版的三个问题：

1. 需要 `muse-cli` **可执行文件**在 `PATH` 上 —— 大家装的是库依赖，于是直接撞 "muse-cli is not on PATH"。
2. 那个命令是去**浏览器配置目录里读** cookie：Windows/Linux 需要 Chrome 远程调试端口 + Node 包
   `agent-browser`，而且要求你已经在本地浏览器里登录过。对聊天客户端拉起来的适配器来说，这个形状是错的。
3. 它**从不检查**导出的 cookie 到底能不能用 —— 导出成功就报成功。

现在：只问你要一个 `hatch_sess`，用网关自己的两个接口验证，通不过就不写文件；用 `getpass` 隐藏输入；
cookie 值不进日志、不进报错。粘贴的兼容性做得很宽（`Cookie:` 前缀、引号、Netscape jar、JSON、
BOM / 零宽字符都认）—— **BOM 那条是真 bug**：PowerShell 管道会加 BOM，导致 `hatch_sess` 变成
`\ufeffhatch_sess`，明明复制对了却报「缺 hatch_sess」。这个坑我在测的时候真撞上了，已修并加了回归测试。

---

## 十、一分钟速览

- 代码按模块拆成 commit，Conventional Commits，无密钥。
- ACP v1 全方法集齐活，双模式 + 三档审批 + 4 个沙箱工具 + 热池 + 斜杠命令，都有测试。
- **登录一条命令**：`museai-acp login` 粘一个 cookie，在线校验通过才保存；`whoami` 复查，`logout` 删除。
- **242** 个单测 + **37** 条 E2E 断言 + **11** 项自检，全绿。
- Codeg 里跑通了「建文件 → 弹权限 → 跑命令 → 汇报」完整闭环，报文和截图都在仓库里。
- 缺的只有真账号那一哆嗦 —— 命令已经给你写好了，五分钟的事。

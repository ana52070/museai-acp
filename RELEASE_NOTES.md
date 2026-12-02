# museai-acp v0.2.1

**A patch release.** Connect muse.ai personal agents to ACP clients such as Codeg and Zed — no new features, just one reliability fix that stops a routine network blip from ending a turn.

This is a drop-in upgrade from [v0.2.0](https://github.com/ana52070/museai-acp/releases/tag/v0.2.0); see that release for the full feature set.

---

## Fixed

- **A dropped WebSocket no longer ends the turn.** `curl_cffi` raises a plain `CurlError` — not an `OSError` — when the transport fails, for example `Failed to WS_SEND, curl: (43) Send failure: Connection was aborted`. That exception matched none of the disconnect checks, so a routine network blip was reported as a hard error and the turn stopped with "will not retry automatically", even though the connection was simply gone.

  It is now recognised as a disconnect. The adapter matches curl's network error codes (6, 7, 28, 35, 52, 55, 56) and the usual send / recv / abort wording, drops the stale connection, and lets the turn layer reconnect and retry with the existing 1 / 3 / 8 second backoff. While it retries you see `muse.ai connection hiccup, retrying 1/3…` in the session, and only three consecutive failures stop the turn.

  Resending is safe: a message whose send failed never reached the gateway, so the retry cannot duplicate it.

## Documentation

- **README rewritten for a public audience.** The README now opens with what the adapter is and who it is for, then install, configuration, and troubleshooting, instead of assuming you already know the project. Thanks to [LINUX DO](https://linux.do/) for the discussion that prompted the rewrite.
- **Chinese is the default landing page.** The GitHub repository now shows `README.md` in Chinese first; the English original is `README.en.md`, and `README.zh-CN.md` remains as a redirect for existing links.

## Upgrade

- **npm users.** Run `npm install -g museai-acp@0.2.1`, then check that `museai-acp --version` reports `0.2.1` and restart the ACP client session.
- **Codeg `npx` configuration.** The version is pinned inside `package` on purpose, so edit your agent's JSON and change `museai-acp@0.2.0` to `museai-acp@0.2.1` (and the `version` field to `0.2.1`). Generate the block again with `npx museai-acp print-codeg-config --npx` if you prefer.
- **Running from a local path with uvx / `uv tool install`.** Pull the latest code; the version bump makes uv rebuild the environment, so `museai-acp --version` should report `0.2.1` afterwards. If it still shows `0.2.0`, see the uv cache troubleshooting steps in the README.

Everything else — environment variables, defaults, budget settings — is unchanged from v0.2.0.

**Full v0.2.0 release notes:** https://github.com/ana52070/museai-acp/releases/tag/v0.2.0

## 中文摘要

- 这是一个补丁版本，没有新功能，只修复一个影响稳定性的问题。
- 修复：curl_cffi 在 WebSocket 断线时抛出普通 `CurlError`，此前不被识别为断线，一次网络抖动就会直接结束本轮并提示不会自动重试；现在按 curl 网络错误码和 send/recv/abort 等措辞识别为断线，丢弃旧连接并按 1/3/8 秒退避自动重连重试，界面显示 `muse.ai connection hiccup, retrying 1/3…`，连续失败 3 次才会停止。
- 重发是安全的：发送失败的消息并未到达网关，不会重复执行。
- 文档：README 重写为面向公开发布的结构并致谢 LINUX DO；GitHub 首页默认为中文 `README.md`，英文版为 `README.en.md`。
- 升级：npm 用户执行 `npm install -g museai-acp@0.2.1`；Codeg 的 `npx` 配置把版本号改为 `0.2.1`；本地路径运行的 uvx 用户拉取最新代码后版本号变化会触发重新构建。
- v0.2.0 的完整说明见 https://github.com/ana52070/museai-acp/releases/tag/v0.2.0

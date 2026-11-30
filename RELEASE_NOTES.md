# museai-acp v0.1.1

**First public release, second cut.** An ACP (Agent Client Protocol) adapter that puts your own
[muse.ai](https://muse.ai) personal agent inside Codeg and Zed — single process, no public
tunnel, no headless browser.

> **Use this release, not v0.1.0.** v0.1.0's `print-codeg-config` emitted a Codeg distribution the API
> rejects, so its generated config would not register. See *Fixed since v0.1.0* below.

> Not to be confused with [`BrokkAi/muse-acp`](https://github.com/BrokkAi/muse-acp), which adapts
> **Meta Muse Code** (a terminal coding tool). This project adapts **Meta `muse.ai`**, the personal
> AI agent platform. Different upstream, different auth, different features.

---

## Highlights

- **Real ACP v1 over stdio.** `initialize`, `session/new`, `session/prompt`, `session/update`,
  `session/request_permission`, `session/set_mode`, `session/set_config_option`, `session/cancel`,
  `session/close`. JSON-RPC 2.0 framing and stdout purity are owned by the official
  `agent-client-protocol` SDK, so stderr is the only place logs go.
- **Two modes.** `local_coding` (default) does all file and shell work on your machine through four
  sandboxed tools; `cloud_muse` is a pure pass-through to the native cloud agent.
- **Three approval policies.** `ask` (default), `read_only`, `auto` — exposed to the client as a
  `configOptions` selector, switchable mid-session.
- **Four sandboxed tools.** `list_files`, `read_file`, `edit_file`, `run_shell`, each rendered as a
  proper ACP tool card with unified diffs for edits.
- **Warm thread pool.** A pre-warmed muse.ai thread answers in ~5 s instead of 20–40 s.
  `MUSEAI_WARM_POOL_SIZE` defaults to `1`, `0` disables it, hard cap `2`.
- **Streaming `<muse_tool>` parser.** Tool tags are consumed incrementally and never leak into the
  text stream the client sees, even when a closing tag is split across chunks.
- **Offline mock upstream.** `--mock` gives you a scripted four-step tool loop with a real file
  created and a real command run — no account, no network, no quota. That is what the whole CI
  matrix and the recorded E2E run below use.
- **Slash commands.** `/mode`, `/status`, `/clear-pool`, `/help`.

## Install

```bash
# run straight from a client (Codeg custom agent, Zed agent_servers)
uvx --from museai-acp museai-acp

# or install it
uv tool install museai-acp
museai-acp --selftest
```

## Quick start

```bash
museai-acp login               # one-time: paste muse.ai cookies, stored under ~/.config/muse-cli
museai-acp --selftest          # 11 checks; muse_login is the only one needing credentials
museai-acp print-codeg-config  # JSON snippet to paste into Codeg's custom-agent form
```

Offline:

```bash
museai-acp --mock
```

## Configuration

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `MUSEAI_MODE` | `local_coding` | `local_coding` or `cloud_muse` |
| `MUSEAI_APPROVAL_MODE` | `ask` | `ask`, `read_only`, `auto` |
| `MUSEAI_WARM_POOL_SIZE` | `1` | Warm threads; `0` disables, max `2` |
| `MUSEAI_MIN_INTERVAL_MS` | `800` | Minimum gap between upstream requests |
| `MUSEAI_MAX_TOOL_STEPS` | `12` | Tool calls per turn before the loop stops |
| `MUSEAI_ALLOW_OUTSIDE_CWD` | `false` | Escape hatch for the path sandbox — leave off |
| `MUSEAI_LOG_LEVEL` | `INFO` | `DEBUG` … `ERROR` |

The full table, plus the security model and the risks section, is in the
[README](https://github.com/ana52070/museai-acp#configuration).

## Verification for this release

| Gate | Result |
| :--- | :--- |
| `ruff check .` | clean |
| `pytest` | **170 passed** |
| `museai-acp --selftest` | `ok: true` — 10 pass, 0 fail, 1 skip (`muse_login`, no credentials on the build host) |
| `scripts/e2e_codeg_browser.py` | 37 passed, 0 failed (CI: 28 passed / 1 skipped — no Codeg transcript there) |
| `uv build` | `museai_acp-0.1.1-py3-none-any.whl` + `sdist` |
| Live Codeg UI E2E (`--mock`) | 4 scenarios pass — see [`E2E_TEST_REPORT.md`](E2E_TEST_REPORT.md) |
| Live muse.ai E2E | **skipped** — no account credentials on the build host |

### Fixed since v0.1.0

- **`print-codeg-config` emitted a distribution Codeg rejects.** It produced
  `{"binary": {"<platform>": {"command": …}}}`, which the API answers with HTTP 422
  (`missing field 'archive'`); and the alternative of naming the bare package fails preflight with
  *"museai-acp was not found in the package registry"* because the package is not on PyPI. It now emits
  `{"uvx": {"package": "<checkout path>", "cmd": "museai-acp", …}}`, the shape the recorded E2E
  registration actually used. `tests/test_cli.py` pins both traps.
- **The release shipped a stray `default.gitignore` asset.** hatchling writes a placeholder `.gitignore`
  into `dist/`, and the `dist/*` glob uploaded it alongside the wheel. Narrowed to `*.whl` and `*.tar.gz`,
  with `fail_on_unmatched_files: true` so a future rename fails loudly instead of shipping nothing.
- Release notes now live at `RELEASE_NOTES.md` rather than a version-stamped filename, so the workflow
  does not need editing for every release.

If you already installed v0.1.0 and ran `print-codeg-config`, that config would not have registered —
use v0.1.1. Nothing else changed: the ACP server, transport, pool, parser, tools and security layers are
byte-identical between the two releases.

## Known limitations

- The upstream is an **unofficial, reverse-engineered gateway** (via `muse-cli`). Personal,
  low-frequency use only. It can break whenever muse.ai changes its protocol.
- `load_session` is not implemented: ACP session history is not resumable across adapter restarts.
- `cloud_muse` mode is a pass-through — local tools are deliberately unavailable there.
- No image or audio prompt content (`promptCapabilities` are `false`).

## Thanks

- [nikships/muse-cli](https://github.com/nikships/muse-cli) — the Noise-XX WebSocket transport this
  project depends on as a normal library, not a vendored copy.
- [www222fff/muse2api](https://github.com/www222fff/muse2api) — the warm-session-pool idea.
- [agentclientprotocol/python-sdk](https://github.com/agentclientprotocol/python-sdk) — ACP v1.

## License

MIT.

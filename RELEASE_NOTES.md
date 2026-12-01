# museai-acp v0.1.7

**Eighth cut of the first public release.** An ACP (Agent Client Protocol) adapter that puts your own
[muse.ai](https://muse.ai) personal agent inside Codeg and Zed — single process, no public
tunnel, no headless browser.

> **Use this release.** v0.1.0's `print-codeg-config` emitted a Codeg distribution the API rejects, so
> its generated config would not register. See *Fixed since v0.1.0* below.

> **On npm:** `npm install -g museai-acp`. v0.1.4 was the first npm release; v0.1.5 made the download
> resumable; v0.1.6 removed the dependency on npm's postinstall; v0.1.7 adds SHA-256 verification,
> concurrent install locking, atomic staging, and full runtime reliability/security hardening.

> Not to be confused with [`BrokkAi/muse-acp`](https://github.com/BrokkAi/muse-acp), which adapts
> **Meta Muse Code** (a terminal coding tool). This project adapts **Meta `muse.ai`**, the personal
> AI agent platform. Different upstream, different auth, different features.

---

## Highlights

- **Real ACP v1 over stdio.** `initialize`, `session/new`, `session/prompt`, `session/update`,
  `session/request_permission`, `session/set_mode`, `session/set_config_option`, `session/cancel`,
  `session/close` (advertised via `sessionCapabilities.close`). JSON-RPC 2.0 framing and stdout
  purity are owned by the official `agent-client-protocol` SDK, so stderr is the only place logs go.
- **One-command login.** `museai-acp login` takes a single pasted cookie and verifies it against
  muse.ai before saving. No browser automation, no `agent-browser`, no Node.js.
- **Two modes.** `local_coding` (default) does all file and shell work on your machine through four
  sandboxed tools; `cloud_muse` is a pure pass-through to the native cloud agent.
- **Three approval policies.** `ask` (default), `read_only`, `auto` — exposed to the client as a
  `configOptions` selector, switchable mid-session.
- **Four sandboxed tools.** `list_files`, `read_file`, `edit_file`, `run_shell`, each rendered as a
  proper ACP tool card with unified diffs for edits.
- **Warm thread pool.** A pre-warmed muse.ai thread cuts the first-token tail; measured 1.8–3.8 s warm
  against 3.3–3.5 s cold, a **1.17×** median improvement — not the 4–8× the docs used to claim.
  `MUSEAI_WARM_POOL_SIZE` defaults to `1`, `0` disables it, hard cap `2`.
- **Streaming `<muse_tool>` parser.** Tool tags are consumed incrementally and never leak into the
  text stream the client sees, even when a closing tag is split across chunks.
- **Offline mock upstream.** `--mock` gives you a scripted four-step tool loop with a real file
  created and a real command run — no account, no network, no quota. That is what the whole CI
  matrix and the recorded E2E run below use.
- **Slash commands & cleanup.** `/mode`, `/status`, `/clear-pool`, `/help`, plus the
  `museai-acp cleanup` CLI command (`--all`, `--dry-run`, `--min-age`) and startup orphan sweep.

## Install

```bash
# run straight from a client (Codeg custom agent, Zed agent_servers)
uvx --from museai-acp museai-acp

# or install it
uv tool install museai-acp
museai-acp --selftest
```

[`muse-cli`](https://github.com/nikships/muse-cli) comes in automatically as a library dependency — it
provides the Noise-XX transport. You do **not** need its command-line tool.

## Quick start

```bash
museai-acp login               # paste a muse.ai cookie; verified before it is saved
museai-acp whoami              # check the stored login against muse.ai
museai-acp print-codeg-config  # JSON snippet to paste into Codeg's custom-agent form
museai-acp --selftest          # 11 checks; muse_login needs credentials, the rest do not
```

Offline:

```bash
museai-acp --mock
```

## Logging in

```bash
museai-acp login           # paste the hatch_sess cookie; verified before saving
museai-acp whoami          # re-check the stored login against muse.ai
museai-acp logout          # delete it
```

`login` requires no browser automation: you paste one cookie and it proves the cookie works by calling
`api/auth/check` and `api/session` — the same two endpoints the gateway itself uses — before writing
anything, so a reported success means the login genuinely works. A failed attempt never overwrites an
existing login. Input echo is off, and the value never appears in logs or error messages.

**Where to get the cookie.** Log in at <https://muse.ai>, then open DevTools (F12):

| Browser | Where |
| :--- | :--- |
| Chrome / Edge / Brave | Application → Cookies → `https://muse.ai` |
| Firefox | Storage → Cookies → `https://muse.ai` |
| Safari | Develop → Show Web Inspector → Storage → Cookies |

Copy the `hatch_sess` value, or the whole cookie list as one `a=b; c=d` string. `login` also accepts a
Netscape jar and a `{"cookies": {...}}` JSON export, and strips a `Cookie:` prefix, wrapping quotes,
and the stray BOM/zero-width characters that copy-paste picks up.

Non-interactive use, for a script or a fresh machine:

```bash
pbpaste | museai-acp login          # macOS
Get-Clipboard | museai-acp login    # Windows PowerShell
museai-acp login < cookies.txt      # from a file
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
| `MUSEAI_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

The full table, plus the security model and the risks section, is in the
[README](https://github.com/ana52070/museai-acp#configuration).

## Verification for this release

| Gate | Result |
| :--- | :--- |
| `ruff check .` | clean |
| `pytest` | **356 passed, 1 skipped** (the skip is a POSIX-only assertion) |
| `museai-acp --selftest` | **`ok: true` — 11 pass, 0 fail, 0 skip**, with a real account |
| `scripts/e2e_codeg_browser.py` | **120 passed, 0 failed, 8 skipped** (includes FIFO `first_chunk_idx < first_tool_idx` check) |
| **Live v0.1.7 regression** | **PASS** — `/status` in 0.84 s (down from 17.4 s under warm-pool concurrency), strict FIFO `agent_message_chunk` before `tool_call`, 0 leaked scratch threads on close/exit |
| Login flow E2E against a local muse.ai stand-in | 19 checks pass — paste, verify, save, whoami, reject bad cookie, logout |
| **Live muse.ai conversation** | **PASS** — gateway connected in 0.9 s, first token in 3.3 s, exact reply received |
| **Live muse.ai tool loop** | **PASS** — 1 permission prompt, `edit_file` + `read_file`, real file written and read back, `end_turn` in 9.8 s |
| **`cloud_muse` capabilities** | **PASS** — browsing (fetched a real page), Goals/Tasks, Muse Mail (named its real subcommands), image generation (~21 s) |
| **Warm-pool benchmark** | 3 cold + 3 warm turns: 1.8–3.8 s vs 3.3–3.5 s first token, **1.17×** median |
| **npm package** | `npm install -g` end to end in a throwaway prefix: downloads, verifies checksum/size, unpacks, `--version` and `--selftest` both pass |
| `uv build` | `museai_acp-0.1.7-py3-none-any.whl` + `sdist` |
| Live Codeg UI E2E (`--mock`) | 4 scenarios pass — see [`E2E_TEST_REPORT.md`](E2E_TEST_REPORT.md) |

### Fixed in v0.1.7 — reliability, security, session lifecycle, and installer hardening

- **Transport & concurrency**: narrowed `_request_lock` to individual RPC sends (`_rpc`) instead of holding across the 240 s poll loop; added 1-time WebSocket auto-reconnect on disconnect; prevented duplicate text/tool emission when upstream rewrites a draft (`SendResult.rewritten`).
- **Session lifecycle & orphan cleanup**: advertised `sessionCapabilities.close`; fixed `aclose()` thread cleanup even when `warm_pool` is disabled and awaited pending cleanup tasks; added startup orphan sweep (`sweep_orphans`) and `museai-acp cleanup` (`--all`, `--dry-run`, `--min-age`); added 1500 ms Windows graceful exit window in `npm/bin/museai-acp.js`.
- **Warm pool stability**: halt refill immediately on `AuthRequired`; added exponential backoff and 5-failure circuit breaker; delete failed warmup threads; wired `warm_pool_idle_ttl_sec` and `warm_pool_ready_timeout_sec`.
- **ACP streaming & prompt alignment**: FIFO `asyncio.Queue` ensures `agent_message_chunk` notifications drain strictly before `ToolCallStart`/`PromptResponse`; added mid-session mode/approval transition system prompt; strict `set_config_option` validation (`-32602`); cancellation propagation to `run_shell`; gentle hint for short colon-ending zero-tool replies.
- **Security & parser**: removed `env`/`printenv` from auto-approve whitelist; blocked `%VAR%`, `^`, absolute/`~`/`..`/external-symlink path escapes in read-only shell commands and `git -C/-c/--git-dir/--work-tree`; scoped `run_shell` `allow_always` by command head; atomic `edit_file()`; case-insensitive `<muse_tool>` parsing, JSON-string-aware `</muse_tool>` matching, and oversized-tag discard guard.
- **npm installer & release CI**: added `.install.lock` serialization, atomic staging directory replacement, and `.sha256` sidecar download/verification (`MUSEAI_ACP_REQUIRE_SHA256=1`), with CI now uploading `.tar.gz.sha256` alongside every platform tarball.

### Fixed in v0.1.6 — the npm install no longer depends on postinstall

Installing v0.1.5 printed this, and it is not cosmetic:

```
npm warn allow-scripts 1 package has install scripts not yet covered by allowScripts:
npm warn allow-scripts   museai-acp@0.1.5 (postinstall: node lib/install.js)
```

npm's own documentation for `npm approve-scripts` says the field is currently **advisory** — install
scripts still run — but that **"a future release will block unreviewed install scripts."** For a
package whose binary only arrives via postinstall, that future is fatal, and it is already reachable
today: `--strict-allow-scripts` aborts the whole install.

Measured, not assumed:

```
$ npm install -g museai-acp@0.1.5 --strict-allow-scripts
npm error code ESTRICTALLOWSCRIPTS
npm error --strict-allow-scripts: 1 package(s) have install scripts not covered by allowScripts:
npm error   museai-acp@0.1.5 (postinstall: node lib/install.js)
→ exit 1, binary absent
```

The same gap already existed for two supported paths that never run postinstall at all: `npx museai-acp`
and `npm install --ignore-scripts`.

So the launcher now fetches the binary itself. `bin/museai-acp.js` and the postinstall share one
`ensureBinary()`: if the binary is present the launcher does nothing and touches no network; if it is
missing the launcher downloads it (announcing that once), then spawns it. The postinstall is now an
optimisation — it fetches the binary early so the first run is instant — rather than the only route.

Verified two ways:

- **Real install with postinstall blocked.** `npm pack` the working tree, `npm install -g <tgz>
  --ignore-scripts`, confirm the binary is absent, then run the launcher: it printed
  *"native binary not present yet, downloading it now (one time)"*, fetched the asset, unpacked it and
  answered `--version`. Before this change that path was the *"native binary is missing"* error.
- **Regression tests** (`tests/test_npm_launcher.py`): a local server serves the tarball; the launcher
  must request it and install when the binary is absent, and must make **zero** requests when it is
  present — so the normal path never acquires a surprise network dependency.

### Fixed in v0.1.5 — the npm install survived only a perfect network

Found by installing v0.1.4 from the public registry the way a user would, which is the one thing the
earlier local test had not done. The postinstall issued a single `https.get` + `pipeline` for the 40 MB
platform tarball. When the socket dropped mid-transfer — the very first public attempt died with
`read ECONNRESET` — the whole download was discarded, the install printed "download it manually", and
`museai-acp --version` answered *"native binary is missing"*. On an unreliable link that is not an edge
case; it is the common case, and it made the npm channel unusable for exactly the people a
one-command install is meant to serve.

The downloader now retries with backoff **and resumes**: each retry asks for the remaining bytes with a
`Range` header and appends, so 30 MB of progress is not thrown away because the last 10 MB failed. If a
host answers a ranged request with `200` instead of `206` the file is truncated and restarted rather
than spliced into a corrupt archive. The partial file is named per-asset, so a resume can never stitch
two different versions together.

Verified by serving a fake tarball from a local server that drops the connection after 3 MB **twice**,
then honours the range: three requests, two `Range` headers (`bytes=3122940-`, `bytes=6229820-`), and a
final file byte-identical to the source. Then the real thing: `npm install -g museai-acp` from
registry.npmjs.org, postinstall downloading from the GitHub Release, `--version` reporting `0.1.5`, and
`--selftest` exiting 0.

### Added in v0.1.4 — npm distribution, no Python required

```bash
npx museai-acp --version
npm install -g museai-acp
```

The npm package is a small JS shim plus a binary that is downloaded from the GitHub Release
(Windows/macOS/Linux, x64 and arm64). `bin` points at a JS shim, not at the executable, because npm's
`bin` is only portable for JS files. The shim fetches the binary on first run if it is not there yet,
so the package works even where install scripts are blocked (see v0.1.6 above).

Four decisions worth knowing about, each from a failure this ran into:

- **onedir, not onefile.** PyInstaller's onefile unpacks 23 MB on *every* start: measured 1157 ms cold
  vs 270 ms for onedir. The tarball ships the executable plus its `_internal/` directory.
- **A failed download does not fail the install.** A blocked GitHub is common; `npm install` still
  succeeds and prints the URL and the exact path to drop the binary into. The launcher retries the
  download on first run and repeats that guidance only if it also fails.
- **Proxies are honoured**, via `npm_config_https_proxy` / `HTTPS_PROXY`, and
  `MUSEAI_ACP_RELEASE_BASE` points the downloader at a mirror.
- **The byte count is verified before unpacking**, because a truncated download is otherwise
  indistinguishable from a working one until the client fails to spawn it.

### Corrected in v0.1.4 — the performance claims were wrong

The README said a cold thread needs 20–40 s and a warm one ~5 s. Measured on a real account, that is
not true on this gateway:

| | Was claimed | Measured |
| :--- | :--- | :--- |
| Cold first token | 20–40 s | **3.3–3.5 s** |
| Warm first token | ~5 s | **1.8–3.8 s** |
| Speedup | 4–8× | **1.17×** |

The warm pool is still worth keeping — it removes the worst-case tail and its counters are visible in
`/status` — but the inflated numbers are gone from both READMEs. The claim is now the measurement.

Also corrected: the docs promised "image & video generation". Image generation is verified; **video is
not**, so it is no longer claimed.

### Added in v0.1.3 — proxy support (this one really mattered)

`curl_cffi` does not read the Windows system proxy, and its `WebSocket.connect()` accepts a
`proxies=` argument but **silently ignores it** — verified by pointing it at a dead proxy and still
watching it burn the full 20 s timeout. The failure mode was nasty: `museai-acp login` succeeded
(browsers and `Invoke-WebRequest` do honour the system proxy) while the chat connection timed out,
which reads like a server fault rather than a routing one.

The adapter now resolves a proxy from `MUSEAI_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`, then the Windows
registry, and injects it at the libcurl level via `curl_options`, which is the only channel that
actually reaches the WebSocket. `MUSEAI_NO_PROXY=*` forces a direct connection. On the machine where
this was found, that turned a hard timeout into a 0.9 s connect.

Also in this release: `login` accepts a **bare cookie value** (no `name=` prefix). The docs told people
to copy the value, and DevTools' Value column gives you exactly that — but the parser insisted on
`name=value` and rejected it. Both forms work now.

### Added in v0.1.2 — a real login command

Before this release, `museai-acp login` just shelled out to `muse-cli auth export`. That was the wrong
shape for an adapter launched by a chat client, for three reasons:

1. It needed the `muse-cli` **executable** on `PATH` — people installed the library and got
   *"muse-cli is not on PATH"*.
2. That command reads cookies **out of a browser profile**, which on Windows/Linux needs Chrome remote
   debugging plus the Node package `agent-browser`, and requires you to already be logged in to muse.ai
   inside a local browser.
3. It never checked whether the exported cookies actually worked.

Now `login` asks for the one cookie the gateway needs (`hatch_sess`), verifies it against
`api/auth/check` + `api/session` — the same two calls the gateway makes — and only then writes the file
`0600` with a `.bak`. `whoami` re-checks an existing login; `logout` removes it.

`--selftest`'s `muse_login` check now really verifies too: it reports **fail** for an expired cookie
instead of quietly passing on the mere existence of a file.

Accepting input is deliberately forgiving, because copy-paste is where this usually goes wrong: a
`Cookie:` header value, a Netscape jar, a `{"cookies": {...}}` JSON export, quoted strings, and stray
BOM/zero-width characters all parse correctly. The BOM case was a real bug found while testing - a
PowerShell pipe prepended one, so `hatch_sess` arrived as `\ufeffhatch_sess` and a perfectly good paste
looked like a missing cookie.

**CLI output is now pure ASCII.** Windows consoles default to a legacy code page where an em dash
encodes as byte `0x97`, which then fails to decode as UTF-8 in anything reading the output - a pipe, a
CI log, a test harness. Four tests passed on Linux and macOS and failed on the Windows CI runners for
exactly this reason. User-facing messages now use `-`, `->` and `OK` instead of typography, and a
regression test runs the real CLI under `cp1252`, `cp936` and `ascii` and asserts every byte it writes
is ASCII.

### Fixed since v0.1.0

- **`print-codeg-config` emitted a distribution Codeg rejects.** It produced
  `{"binary": {"<platform>": {"command": "..."}}}`, which the API answers with HTTP 422
  (`missing field 'archive'`); and the alternative of naming the bare package fails preflight with
  *"museai-acp was not found in the package registry"* because the package is not on PyPI. It now emits
  `{"uvx": {"package": "<checkout path>", "cmd": "museai-acp"}}`, the shape the recorded E2E
  registration actually used. `tests/test_cli.py` pins both traps.
- **The release shipped a stray `default.gitignore` asset.** hatchling writes a placeholder `.gitignore`
  into `dist/`, and the `dist/*` glob uploaded it alongside the wheel. Narrowed to `*.whl` and `*.tar.gz`,
  with `fail_on_unmatched_files: true` so a future rename fails loudly instead of shipping nothing.
- Release notes now live at `RELEASE_NOTES.md` rather than a version-stamped filename, so the workflow
  does not need editing for every release.

If you already installed v0.1.0 and ran `print-codeg-config`, that config would not have registered —
use v0.1.7. Prior cuts focused on the CLI and packaging — the config generator (v0.1.1), login
(v0.1.2), proxy support (v0.1.3), the npm distribution (v0.1.4), and resumable/postinstall-independent
downloads (v0.1.5–v0.1.6) — while **v0.1.7** is the major reliability, security, session-lifecycle,
and installer hardening release across all core layers.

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

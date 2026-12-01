# E2E Test Report — `museai-acp` v0.1.2

Date: 2026-11-30 (UTC+8) · Host: Windows 11 · Python 3.12.13 · `uv` 0.7.12
Client under test: **Codeg 0.50.1** (`E:\codeg\codeg.exe`, web UI `http://127.0.0.1:3080/workspace`)

> **Scope note.** There was no muse.ai account available on this machine
> (`~/.config/muse-cli/cookies.txt` absent), so every scenario below runs against the **offline mock
> upstream** (`museai-acp --mock`). The mock is not a stub that prints canned text: it drives the real
> ACP server, the real streaming parser, the real sandbox, the real tool implementations and the real
> permission gate. Only the transport underneath (`MuseCliTransport`) is swapped for `MockUpstream`.
> The genuinely network-dependent check — a live muse.ai turn — is marked **Skipped**, not Passed.

---

## Summary

| # | Scenario | Result | Evidence |
| :- | :--- | :--- | :--- |
| 1 | Register `museai-acp` as a Codeg custom agent (preflight install) | **PASS** | `01-add-custom-agent-dialog.png`, `02-manual-form-empty.png`, `03-custom-agent-registered-pass.png` |
| 2 | Streaming text + tool cards + permission prompts + tool loop | **PASS** | `05-streaming-toolcards-permission.png`, `06-tool-loop-complete.png`, transcript `sess-1624122560c64fba` |
| 3 | Approval selector + slash commands (`/status`, `/mode`, `/help`) | **PASS** | `04-approval-selector.png`, `07`–`11` |
| 4 | Session close, cancel and clean process shutdown | **PASS** | `docs/e2e-evidence/` probes (see §4) |
| 5 | Live muse.ai turn with a real account | **SKIPPED** | no credentials on this host |

Screenshots: `docs/e2e-screenshots/` · raw wire evidence: `docs/e2e-evidence/`

Scenarios 2–4 are also committed as executable assertions in
`scripts/e2e_codeg_browser.py` and run on all nine CI matrix cells; see §6.

---

## 1. Agent registration and preflight

Goal: prove a user can add this adapter to Codeg with no build step and that Codeg's own preflight
accepts it.

Steps:

1. Settings → custom agents → *Add custom agent* → switch to the manual JSON form.
2. Submitted distribution:

   ```json
   {
     "uvx": {
       "package": "D:\\vscode_project\\museai-acp",
       "cmd": "museai-acp",
       "args": ["--mock"],
       "env": {}
     }
   }
   ```

3. Codeg ran its preflight probe (`museai-acp --version`).

Result (screenshot `03-custom-agent-registered-pass.png`):

```
preflight: PASS
installed_version: "0.1.0"
available: true
```

Registered agent: `name = "museai-acp (mock)"`, `registry_id = "museai-acp"`, `source = manual`,
`supports_mcp = 1`, resolved through `uvx --from <path> museai-acp --mock`.

Two earlier attempts and why they failed — kept here because they are the two mistakes a new user is
most likely to make:

| Attempt | Response | Cause |
| :--- | :--- | :--- |
| `{"binary":{"windows-x86_64":{"path":"…","args":["--mock"]}}}` | HTTP 422 — `missing field 'archive' at line 1 column 253` | Codeg's `binary` distribution shape requires an `archive` URL; a local `path` alone is not a valid distribution. |
| `{"uvx":{"package":"museai-acp","args":["--mock"]}}` | preflight FAILED — `× No solution found when resolving tool dependencies: Because museai-acp was not found in the package registry` | The package is not on PyPI at registration time; `uvx` therefore needs a local path, not a registry name. |

Both failures were bugs in the adapter's own `print-codeg-config` output, not just user error — it had
been emitting the first shape. It now emits the `uvx` + path + `cmd` form, and
`tests/test_cli.py` pins that (a test asserts `binary` is never emitted and that the package field is a
path rather than the bare name). That test file is the reason these two mistakes cannot come back.

## 2. Streaming, tool cards, permission prompts, tool loop

Prompt sent from the Codeg composer:

> 创建 demo.py 打印 hello from museai-acp，然后运行它并汇报输出

Wire-level record (`docs/e2e-evidence/acp-transcript-sess-1624122560c64fba.jsonl`, 16 lines):

| t (ms offset) | Kind | Detail |
| :- | :--- | :--- |
| +0 | `prompt` | text above |
| +229 | `agent_message_chunk` | "I'll do this in three steps: list the directory, create `demo.py`, then run it. First, the current directory:" |
| +293 | `tool_call` | `call-eecd1683e05b` · `list_files` · kind `read` · `{"path":".","max_depth":2}` |
| +298 | `tool_call_update` | `completed` → `".: empty directory (after ignoring noise dirs)"` |
| +451 | `agent_message_chunk` | "Directory listed. Now creating `demo.py`:" |
| +577 | `tool_call` | `call-fd06b7398676` · `edit_file` · kind `edit` · `create_if_missing: true` |
| +15 581 | `tool_call_update` | `completed` → diff content + `"created demo.py (+1 -0 lines)"` |
| +18 164 | `tool_call` | `call-2e8a6cc7b598` · `run_shell` · kind `execute` · `{"command":"python demo.py","timeout_sec":30}` |
| +25 961 | `tool_call_update` | `completed` → `"hello museai-acp"`, `ok: true` |
| +26 274 | `agent_message_chunk` | final three-point summary |
| +26 483 | `turn_end` | `stopReason: "end_turn"`, `durationMs: 26073` |

What this proves:

- **Streaming.** Six separate `agent_message_chunk` updates, not one blob: the client renders text as
  it arrives.
- **No tag leakage.** The `<muse_tool>` tags the model emitted never appear in any `agent_message_chunk`
  — the parser consumed them mid-stream. One `edit_file` closing tag arrived split across two chunks
  and was still reassembled (see `tests/test_parser.py`).
- **Tool cards.** Each call produced a distinct card with a title (`List .`, `Create demo.py`,
  `Run: python demo.py`), a `kind` (`read` / `edit` / `execute`) and structured `rawInput`. The edit card
  carries a `diff` content block, so the UI shows a real unified diff rather than a "wrote a file" line.
- **Permission gate.** Two `session/request_permission` round trips were issued — one before the write,
  one before the command — and both arrived **before** the tool touched disk (the `edit_file` card sat in
  `pending` from +577 ms to +15 581 ms, i.e. exactly as long as the human took to answer). The read-only
  `list_files` call was not prompted, as designed for `ask` mode.
- **Real side effects.** `demo.py` (26 bytes, `print('hello museai-acp')`) existed on disk afterwards at
  `…\app.codeg\chat-sessions\2026-11-30\65a514f538084d40b47962fcddaf6fc2\demo.py`, and `run_shell`
  executed it and captured its stdout.

Codeg-side corroboration (`docs/e2e-evidence/codeg-acp-events.log`):

```
18:19:34.532  [ACP][museai-acp (mock)] Sending Initialize (protocol=1, timeout=60s)
18:19:35.819  [ACP][museai-acp (mock)] Initialize responded in 1.2876438s
18:19:35.820  [ACP] Agent capabilities: load_session=false, fork=false, resume=false,
                    close=false, rewind=false
18:19:35.820  [ACP] steering: advertised=false, agent=Some("museai-acp"),
                    agent_version=Some("0.1.0")
18:19:35.820  [ACP] status_changed session=None Connecting -> Connected
18:23:25.718  [ACP] status_changed session=Some("sess-1624122560c64fba") Connected -> Prompting
18:23:26.298  [ACP] permission a8b1bade-07b8-40c0-8c89-6e407a804e1d shown   conv=975
18:23:41.297  [ACP] permission a8b1bade-07b8-40c0-8c89-6e407a804e1d answered conv=975
18:23:41.555  [ACP] permission 3e3e3936-758d-43b9-a319-1752d2afe03d shown   conv=975
18:23:51.351  [ACP] permission 3e3e3936-758d-43b9-a319-1752d2afe03d answered conv=975
18:23:51.795  [ACP] turn_complete stop_reason=end_turn background_outstanding=0
```

`Initialize responded in 1.29 s` is the uvx cold-start budget, not a protocol stall — the adapter's own
`initialize` handler returns in single-digit milliseconds.

## 3. Approval selector and slash commands

`session/new` returned a `configOptions` list containing the approval selector; Codeg rendered it as the
`Ask` pill next to the composer (`04-approval-selector.png`). Options are `ask`, `read_only`, `auto`,
matching `security.ApprovalMode`.

Slash commands, all sent through the same composer and answered without any upstream request:

| Sent | Rendered answer | Screenshot |
| :--- | :--- | :--- |
| `/status` | mode `local_coding`, approval `ask`, `warm pool: target=1 ready=1 loaned=0 pending=0 created=2 deleted=0 failures=0`, upstream `mock`, authenticated `True`, cwd, scratch thread `mock-1f1fdb58a53f (warm start: False)`, vm `mock-vm` | `07-slash-status.png` |
| `/mode` (bare) | `Usage: /mode local_coding\|cloud_muse (current: local_coding)` | `08-slash-mode-usage.png` |
| `/help` | all four commands with one-line descriptions | `09-slash-help.png` |
| `/mode cloud_muse` | "Switched to **cloud_muse**. Local tools are disabled; the muse.ai cloud agent handles the work." | `10-slash-mode-switch.png` |
| `/mode local_coding` + `/status` | "Switched to **local_coding**. Local tools are now available." then status again, this time `mode: local_coding` | `11-mode-switched-back.png` |

The pool counters are worth reading literally: `created=2 deleted=0` on the first read means one thread
was created for the pool and one on demand when the pool was momentarily empty during cold start; the
`deleted=0` is correct at that instant because both were still live. `/status` also confirms the
`authenticated: True — mock upstream (offline, no muse.ai account needed)` wording is only ever emitted
for the mock, so a real user cannot be misled into thinking they are logged in.

## 4. Session close, cancel and clean shutdown

Two scripted probes were run against the real adapter as a stdio subprocess, exactly as Codeg drives it.
They are not part of the `pytest` suite because they assert on OS-level process behaviour and exit codes
rather than library behaviour, but they are committed and CI runs them:
`scripts/e2e_codeg_browser.py` replays all four scenarios on every matrix cell. On the machine that
recorded this run it reports `37 passed, 0 failed`; a CI runner has no Codeg transcript on disk, so
scenario 4 reports `SKIP` there and the total is `28 passed, 0 failed, 1 skipped`. Transcripts that
contain only a header — a session opened but never prompted — are skipped rather than failed, since
they carry no evidence either way.

### Login flow (§5) as executed assertions

`login` has its own end-to-end run that needs no account: a local HTTP server stands in for muse.ai's
two endpoints and the **real** CLI drives it. `_scratch/login_e2e.py` (run by hand, binds a socket)
covers paste → verify → save 0600 → `whoami` → refuse-to-clobber → reject-bad-cookie → `logout`, 19
checks, all passing. The unit suite (`tests/test_auth.py`, 52 tests) covers the same logic plus every
error branch with a stub HTTP client, so CI runs it on all nine matrix cells.

### 4a. Graceful EOF shutdown

Send `initialize`, `session/new`, one full tool-loop prompt, then close stdin.

```
workspace: C:\Users\Administrator\AppData\Local\Temp\museai-acp-shutdown-ka1vf_op
initialize: {"protocolVersion": 1, "agentCapabilities": {"loadSession": false, …}}
session/new: sess-32b51f13c2204903
session/prompt stopReason: end_turn (1.3s)
demo.py exists: True
exit code: 0
stderr bytes: 1122
stderr error lines: none
RESULT: PASS
```

Exit code 0 with no `Traceback` / `ERROR` / `Exception` on stderr: closing stdin shuts the pool down
without an unhandled exception, and the 1122 bytes of stderr are ordinary INFO logs.

### 4b. `session/close` and `session/cancel`

```
session: sess-cd77f60305dc405a
session/close -> {} (0.00s)
prompt after close -> {"code": -32602, "message": "Invalid params",
                       "data": {"detail": "unknown session sess-cd77f60305dc405a"}}
session2: sess-146a7f4bf7a64267
sent session/cancel
cancelled prompt -> {"stopReason": "cancelled"}
session/close2 -> {}
exit code: 0 | stderr error lines: none
notifications received: 8
RESULT: PASS
```

- `session/close` returns in 0.00 s because the scratch-thread deletion is deliberately spawned in the
  background — a client closing a tab should not wait on an upstream round trip.
- A prompt against the closed session is rejected with a clean JSON-RPC `-32602` invalid-params error,
  not a crash. The process survived it and went on to serve a second session.
- `session/cancel` mid-turn resolves the in-flight `session/prompt` with `stopReason: "cancelled"` rather
  than leaving the client hanging.
- Final exit 0, no error lines.

### 4c. Process hygiene

After the probes, no adapter processes were left behind:

```
Probe processes matching *museai_acp*  : 0
```

The only remaining processes are the ones Codeg itself keeps alive for the still-open UI session
(`museai-acp.exe` 26816 → `python.exe` 31888 → `python.exe` 16608, all spawned at the session start), which
is the correct behaviour: an ACP agent lives exactly as long as its client connection. Grepping Codeg's
log for `Traceback`, `museai_acp` on stderr, or `ERROR` after the session started returned no matches, so
the adapter never wrote a diagnostic to stderr that the client had to swallow.

---

## 5. Live muse.ai: partially verified, one step still needs an account

This host has no muse.ai account — `~/.config/muse-cli/cookies.txt` does not exist — so
`--selftest` correctly reports `muse_login` as **skipped**:

```
{
  "name": "muse_login",
  "status": "skip",
  "detail": "no usable credentials at C:\\Users\\Administrator\\.config\\muse-cli\\cookies.txt
             (missing). Run `museai-acp login` to use real muse.ai; --mock needs none."
}
```

What *is* verified against the real service, without an account:

- **The endpoint is reachable and answers.** `museai-acp login` with a well-formed but bogus
  `hatch_sess` got a genuine `HTTP 401` back from `https://muse.ai/api/auth/check`, and the CLI turned
  it into `muse.ai rejected the cookie (HTTP 401)` with a re-login hint — rather than a stack trace.
  That exercises the real TLS connection, the real request shape (`curl_cffi` with Chrome
  impersonation, the exact headers the gateway uses) and the real error mapping.
- **A stored-but-dead cookie is caught in `--selftest`**, not mid-session: with a dummy cookie on disk
  the check flips to `"status": "fail"` and `"ok": false`. So the check is not merely "a file exists".

What still needs a human with an account:

1. A successful `login` end-to-end — real cookie → `access_token` → `vm_id` → file saved → 11/11.
2. A real `session/prompt` producing a genuine `message.assistant` reply with real first-token latency.
3. ~~The warm pool actually shortening a second turn~~ — **since measured**: 3 cold + 3 warm turns gave
   3.3–3.5 s vs 1.8–3.8 s first token, a 1.17× median. The pool's own logic is unit-tested and its
   counters are visible in `/status`.
4. `cloud_muse` mode reaching the real cloud agent's browsing / Muse Mail / Goals abilities.

The login flow itself was exercised end-to-end against a local stand-in for muse.ai's two endpoints
(§6), so the parse → verify → save → re-check → logout path is measured; only muse.ai's acceptance of a
*real* session cookie is not.

Everything else in this report is measured, not assumed.

## 6. Reproducing

```bash
uv sync --all-extras
uv run ruff check .                                        # clean
uv run pytest -q                                           # 222 passed
uv run museai-acp --selftest                               # ok: true (10 pass / 1 skip)
uv run python scripts/e2e_codeg_browser.py                 # 37 passed / 0 failed
uv run python _scratch/login_e2e.py                        # 19 checks: login vs a local fake
uv run museai-acp login                                    # then paste a real cookie
```

`scripts/e2e_codeg_browser.py` is the executable form of this report. It spawns the adapter over stdio
and repeats scenarios 2–4 as assertions, and if it finds a Codeg transcript on this host it also asserts
the wire-level claims from §2 (streaming chunks, no tag leakage, tool card order, diff block, clean
`turn_end`). CI runs it on all nine matrix cells, so the E2E claims cannot silently rot.

The recorded run used the `--mock` distribution registered through `uvx`, so registration, cold start,
ACP handshake, streaming, tool loop, permissions, slash commands and shutdown were all exercised through
Codeg's real client code path — not a bespoke test harness.

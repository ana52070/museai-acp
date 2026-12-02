"""传输层并发、重连、流式重写与临时线程过滤测试。"""

import asyncio
from types import SimpleNamespace

import pytest

from museai_acp.config import Config, load_config
from museai_acp.mock_gateway import MockUpstream
from museai_acp.transport import AuthRequired, MuseCliTransport, UpstreamError


@pytest.fixture
def transport(monkeypatch):
    config = load_config()
    config.min_interval_ms = 0
    config.reply_poll_interval_sec = 0.01
    monkeypatch.setattr(Config, "credential_state", lambda self: "present")
    instance = MuseCliTransport(config)
    instance._gateway = SimpleNamespace(close=lambda: None)
    instance._muse_cli = (SimpleNamespace(
        start_session=lambda gateway, title: {"session_id": title},
        load_config=dict,
        session_op=lambda *args: None,
    ), SimpleNamespace())
    return instance


def event(text, *, final=False):
    return [{"seq": 1, "event_name": "message.assistant", "payload": {
        "display_text": text, "status": "done" if final else None,
    }}]


async def test_poll_sleep_does_not_block_other_rpcs(transport, monkeypatch):
    polled = asyncio.Event()
    transport._config.reply_poll_interval_sec = 1
    monkeypatch.setattr(transport, "_baseline_blocking", lambda *args: 0)
    monkeypatch.setattr(transport, "_dispatch_blocking", lambda *args: None)
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: [])
    monkeypatch.setattr(transport, "_status_blocking", lambda gateway: {})
    original = transport._run_blocking

    async def blocking(fn):
        result = await original(fn)
        if result == []:
            polled.set()
        return result

    monkeypatch.setattr(transport, "_run_blocking", blocking)
    task = asyncio.create_task(transport.send("first", "hello"))
    try:
        await polled.wait()
        assert await asyncio.wait_for(transport.create_thread("second"), 0.2) == "second"
        assert (await asyncio.wait_for(transport.status(), 0.2)).authenticated
        assert await asyncio.wait_for(transport.close_thread("second"), 0.2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await transport.aclose()


@pytest.mark.parametrize("error", [ConnectionError("closed"), EOFError("closed"),
                                  OSError("socket closed")])
async def test_rpc_reconnects_once(transport, monkeypatch, error):
    closed = []
    old = SimpleNamespace(close=lambda: closed.append(True))
    new = SimpleNamespace(close=lambda: None)
    transport._gateway = old
    connects = []

    async def connect():
        connects.append(True)
        assert transport._gateway is None
        transport._gateway = new
        return new

    monkeypatch.setattr(transport, "_connect", connect)

    def operation(gateway):
        if gateway is old:
            raise error
        return "ok"

    # 使用真实 _connect 的复用语义，重连时才建立新网关。
    async def cached_connect():
        if transport._gateway is not None:
            return transport._gateway
        return await connect()

    monkeypatch.setattr(transport, "_connect", cached_connect)
    assert await transport._rpc(operation) == "ok"
    assert closed == [True]
    assert connects == [True]


@pytest.mark.parametrize("error", [AuthRequired("expired"), TimeoutError("slow"),
                                  ValueError("bad payload")])
async def test_rpc_does_not_retry_auth_timeout_or_application_errors(transport, error):
    calls = []

    def operation(gateway):
        calls.append(gateway)
        raise error

    with pytest.raises(UpstreamError):
        await transport._rpc(operation)
    assert len(calls) == 1


async def test_rpc_stops_after_second_disconnect(transport, monkeypatch):
    calls = []

    async def connect():
        transport._gateway = SimpleNamespace(close=lambda: None)
        return transport._gateway

    monkeypatch.setattr(transport, "_connect", connect)

    def operation(gateway):
        calls.append(gateway)
        raise ConnectionError("disconnected")

    with pytest.raises(UpstreamError):
        await transport._rpc(operation)
    assert len(calls) == 2
    assert transport._gateway is None


@pytest.mark.parametrize(("texts", "expected", "rewritten"), [
    ([event("old <muse_tool>"), event("new <muse_tool>"),
      event("new <muse_tool>done", final=True)], ["old <muse_tool>"], True),
    ([event("hello"), event("hel"), event("hello world", final=True)],
     ["hello", " world"], False),
    ([event("hello", final=True)], ["hello"], False),
])
async def test_rewritten_draft_never_replays_full_text(
    transport, monkeypatch, texts, expected, rewritten,
):
    responses = iter(texts)
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: next(responses))
    chunks = []
    result = await transport._poll_reply(
        transport._gateway, "thread", 0, on_chunk=chunks.append, cancel=None,
    )
    assert [chunk.text for chunk in chunks] == expected
    assert result.rewritten is rewritten
    assert result.text == texts[-1][0]["payload"]["display_text"]


async def test_scratch_list_strict_filter_and_normalization(transport):
    items = [
        {"session_id": "ok", "title": "museai-acp scratch old", "is_thread": True,
         "created_at_ms": "123", "updated_at_ms": "bad", "status": "idle"},
        {"id": 42, "title": "museai-acp 2026-12-01", "is_thread": True},
        {"id": "primary", "title": "museai-acp x", "is_thread": True, "is_primary": True},
        {"id": "not-thread", "title": "museai-acp x", "is_thread": 1},
        {"id": "personal", "title": "personal", "is_thread": True},
        {"title": "museai-acp missing", "is_thread": True},
    ]
    transport._gateway.call_json = lambda route: {"sessions": items}
    assert await transport.list_scratch_threads() == [
        {"session_id": "ok", "title": "museai-acp scratch old", "created_at_ms": 123,
         "updated_at_ms": None, "status": "idle"},
        {"session_id": "42", "title": "museai-acp 2026-12-01", "created_at_ms": None,
         "updated_at_ms": None, "status": None},
    ]


async def test_mock_scratch_list():
    upstream = MockUpstream(load_config())
    scratch = await upstream.create_thread("museai-acp scratch test")
    await upstream.create_thread("personal")
    items = await upstream.list_scratch_threads()
    assert len(items) == 1
    assert items[0]["session_id"] == scratch
    assert items[0]["title"] == "museai-acp scratch test"
    assert items[0]["created_at_ms"] > 0
    assert items[0]["updated_at_ms"] >= items[0]["created_at_ms"]
    assert items[0]["status"] == "idle"


async def test_cancelling_rpc_waits_for_frame_before_unlocking(transport):
    import threading

    entered = threading.Event()
    release = threading.Event()

    def operation(gateway):
        entered.set()
        release.wait(2)

    task = asyncio.create_task(transport._rpc(operation))
    while not entered.is_set():
        await asyncio.sleep(0.001)
    task.cancel()
    other = asyncio.create_task(transport.create_thread("next"))
    try:
        await asyncio.sleep(0.02)
        assert not other.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await other == "next"


async def test_translated_disconnect_reconnects(transport, monkeypatch):
    from museai_acp.transport import _translate_exception

    old = transport._gateway
    new = SimpleNamespace(close=lambda: None)

    async def connect():
        if transport._gateway is None:
            transport._gateway = new
        return transport._gateway

    monkeypatch.setattr(transport, "_connect", connect)

    def operation(gateway):
        if gateway is old:
            try:
                raise ConnectionError("closed")
            except ConnectionError as exc:
                raise _translate_exception(exc) from exc
        return "ok"

    assert await transport._rpc(operation) == "ok"


@pytest.mark.parametrize("status", [401, 403, 409])
async def test_gateway_client_errors_never_reconnect(transport, status):
    from muse_cli.gateway import GatewayError

    calls = []

    def operation(gateway):
        calls.append(gateway)
        raise GatewayError(status, "connection closed")

    expected = AuthRequired if status in (401, 403) else UpstreamError
    with pytest.raises(expected):
        await transport._rpc(operation)
    assert len(calls) == 1


async def test_reconnect_can_be_disabled(transport):
    calls = []

    def operation(gateway):
        calls.append(gateway)
        raise ConnectionError("closed")

    with pytest.raises(UpstreamError):
        await transport._rpc(operation, allow_reconnect=False)
    assert len(calls) == 1
    assert transport._gateway is None

async def test_send_dispatch_failure_can_be_retried(transport, monkeypatch):
    dispatched = []
    monkeypatch.setattr(transport, "_baseline_blocking", lambda *args: 0)

    def dispatch(*args):
        dispatched.append(True)
        if len(dispatched) == 1:
            raise UpstreamError("not sent", retryable=True)

    monkeypatch.setattr(transport, "_dispatch_blocking", dispatch)
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: event("done", final=True))
    with pytest.raises(UpstreamError):
        await transport.send("thread", "hello")
    assert (await transport.send("thread", "hello")).text == "done"
    assert len(dispatched) == 2


@pytest.mark.parametrize("message, code", [
    # Exact error reported by a user: WebSocket send aborted mid-turn.
    ("Failed to WS_SEND, curl: (43) Send failure: Connection was aborted. "
     "See https://curl.se/libcurl/c/libcurl-errors.html first for more details.", 43),
    ("Failed to WS_RECV, curl: (56) Failure when receiving data from the peer", 56),
    ("curl: (7) Failed to connect to gateway port 443", 7),
    ("curl: (35) OpenSSL SSL_connect: SSL_ERROR_SYSCALL", 35),
])
def test_curl_transport_errors_are_retryable_disconnects(message, code):
    from curl_cffi import CurlError

    from museai_acp.transport import _is_disconnected, _translate_exception

    exc = CurlError(message, code=code)
    assert _is_disconnected(exc)
    translated = _translate_exception(exc)
    assert translated.retryable and "connection interrupted" in str(translated)


def test_unrelated_curl_errors_are_not_disconnects():
    from curl_cffi import CurlError

    from museai_acp.transport import _is_disconnected

    assert not _is_disconnected(CurlError("curl: (3) URL using bad/illegal format", code=3))


async def test_ws_send_abort_drops_gateway_and_resend_succeeds(transport, monkeypatch):
    """A WS_SEND failure means the message never left: reconnect and send it again."""
    from curl_cffi import CurlError

    dispatched = []
    connects = []
    monkeypatch.setattr(transport, "_baseline_blocking", lambda *args: 0)

    async def cached_connect():
        if transport._gateway is None:
            connects.append(True)
            transport._gateway = SimpleNamespace(close=lambda: None)
        return transport._gateway

    monkeypatch.setattr(transport, "_connect", cached_connect)

    def dispatch(*args):
        dispatched.append(True)
        if len(dispatched) == 1:
            raise CurlError("Failed to WS_SEND, curl: (43) Send failure: Connection was aborted.",
                            code=43)

    monkeypatch.setattr(transport, "_dispatch_blocking", dispatch)
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: event("done", final=True))
    with pytest.raises(UpstreamError) as info:
        await transport.send("thread", "hello")
    assert info.value.retryable
    assert transport._gateway is None  # the dead connection is dropped
    assert (await transport.send("thread", "hello")).text == "done"
    assert len(dispatched) == 2
    assert connects == [True]  # exactly one fresh connection for the retry


async def test_send_resumes_poll_without_redispatch_or_duplicate_chunks(transport, monkeypatch):
    dispatched = []
    baselines = []
    responses = iter([event("hello"), UpstreamError("offline", retryable=True),
                      event("hello world", final=True)])

    def baseline(*args):
        baselines.append(True)
        return 0

    def history(*args):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(transport, "_baseline_blocking", baseline)
    monkeypatch.setattr(transport, "_dispatch_blocking", lambda *args: dispatched.append(True))
    monkeypatch.setattr(transport, "_history_blocking", history)
    chunks = []
    with pytest.raises(UpstreamError):
        await transport.send("thread", "hello", on_chunk=chunks.append)
    assert (await transport.send("thread", "hello", on_chunk=chunks.append)).text == "hello world"
    assert len(dispatched) == len(baselines) == 1
    assert [chunk.text for chunk in chunks] == ["hello", " world"]


async def test_send_poll_connection_error_is_retryable(transport, monkeypatch):
    monkeypatch.setattr(transport, "_baseline_blocking", lambda *args: 0)
    monkeypatch.setattr(transport, "_dispatch_blocking", lambda *args: None)
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: (_ for _ in ()).throw(
        ConnectionError("closed")))
    with pytest.raises(UpstreamError) as caught:
        await transport.send("thread", "hello")
    assert caught.value.retryable


async def test_cancelled_send_drops_pending_poll(transport, monkeypatch):
    from museai_acp.transport import Cancelled

    dispatched = []
    monkeypatch.setattr(transport, "_baseline_blocking", lambda *args: 0)
    monkeypatch.setattr(transport, "_dispatch_blocking", lambda *args: dispatched.append(True))
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: [])
    cancel = asyncio.Event()
    transport._config.reply_poll_interval_sec = 10
    task = asyncio.create_task(transport.send("thread", "hello", cancel=cancel))
    while not dispatched:
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.02)
    cancel.set()
    with pytest.raises(Cancelled):
        await asyncio.wait_for(task, 0.2)
    assert "thread" not in transport._pending_sends


async def test_send_auth_does_not_dispatch_again(transport, monkeypatch):
    dispatched = []
    monkeypatch.setattr(transport, "_baseline_blocking", lambda *args: 0)
    monkeypatch.setattr(transport, "_dispatch_blocking", lambda *args: dispatched.append(True))
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: (_ for _ in ()).throw(
        AuthRequired("expired")))
    with pytest.raises(AuthRequired):
        await transport.send("thread", "hello")
    assert len(dispatched) == 1


async def test_real_disconnect_reconnects_and_retains_original_baseline(transport, monkeypatch):
    dispatched = []
    baseline_calls = []
    connections = []
    old = transport._gateway
    new = SimpleNamespace(close=lambda: None)

    async def connect():
        if transport._gateway is None:
            connections.append(True)
            transport._gateway = new
        return transport._gateway

    def baseline(*args):
        baseline_calls.append(True)
        return 10

    def history(gateway, thread_id):
        if gateway is old:
            raise ConnectionError("socket closed")
        return [
            {"seq": 10, "event_name": "message.assistant", "payload": {
                "display_text": "stale reply", "status": "done"}},
            {"seq": 11, "event_name": "message.assistant", "payload": {
                "display_text": "new reply", "status": "done"}},
        ]

    monkeypatch.setattr(transport, "_connect", connect)
    monkeypatch.setattr(transport, "_baseline_blocking", baseline)
    monkeypatch.setattr(transport, "_dispatch_blocking", lambda *args: dispatched.append(True))
    monkeypatch.setattr(transport, "_history_blocking", history)
    with pytest.raises(UpstreamError) as caught:
        await transport.send("thread", "hello")
    assert caught.value.retryable
    assert (await transport.send("thread", "hello")).text == "new reply"
    assert len(dispatched) == len(baseline_calls) == len(connections) == 1
    assert not transport._pending_sends


async def test_deleted_thread_releases_pending_reply(transport, monkeypatch):
    monkeypatch.setattr(transport, "_baseline_blocking", lambda *args: 0)
    monkeypatch.setattr(transport, "_dispatch_blocking", lambda *args: None)
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: (_ for _ in ()).throw(
        UpstreamError("offline", retryable=True)))
    with pytest.raises(UpstreamError):
        await transport.send("thread", "hello")
    assert "thread" in transport._pending_sends
    assert await transport.close_thread("thread")
    assert "thread" not in transport._pending_sends


def commentary(seq, text):
    return {"seq": seq, "event_name": "message.assistant", "payload": {
        "content": text, "status": "completed",
        "metadata": {"message_kind": "commentary", "recipient": "commentary"},
    }}


def reply(seq, text):
    return {"seq": seq, "event_name": "message.assistant", "payload": {
        "content": text, "status": "completed", "metadata": {"message_kind": "message"},
    }}


async def test_commentary_is_not_the_final_reply(transport, monkeypatch):
    """muse.ai interim commentary must not end the turn before the real reply."""
    tool = '<muse_tool name="read_file">{"path": "a.py"}</muse_tool>'
    history = iter([
        [commentary(2, "Reading batch four.")],
        [commentary(2, "Reading batch four."), commentary(3, "Still reading.")],
        [commentary(2, "Reading batch four."), commentary(3, "Still reading."),
         reply(4, "Reading batch four.\n" + tool)],
    ])
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: next(history))
    result = await transport._poll_reply(transport._gateway, "thread", 0, on_chunk=None, cancel=None)
    assert result.text.endswith(tool)


async def test_commentary_alone_is_accepted_after_grace(transport, monkeypatch):
    transport._config.commentary_grace_sec = 0.05
    monkeypatch.setattr(transport, "_history_blocking",
                        lambda *args: [commentary(2, "All done, nothing else to do.")])
    result = await transport._poll_reply(transport._gateway, "thread", 0, on_chunk=None, cancel=None)
    assert result.text == "All done, nothing else to do."


async def test_commentary_keeps_first_token_deadline_alive(transport, monkeypatch):
    transport._config.first_token_timeout_sec = 0.0
    transport._config.commentary_grace_sec = 60
    history = iter([[commentary(2, "thinking")]] * 3 + [[commentary(2, "thinking"), reply(3, "ok")]])
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: next(history))
    result = await transport._poll_reply(transport._gateway, "thread", 0, on_chunk=None, cancel=None)
    assert result.text == "thinking\n\nok"


async def test_tool_tags_in_commentary_are_kept(transport, monkeypatch):
    """Real-model regression: tags arrived in commentary, final message said only 'sent'."""
    edit = '<muse_tool name="edit_file">{"path": "a.py", "edits": []}</muse_tool>'
    history = iter([
        [commentary(2, "Batch two.\n\n" + edit)],
        [commentary(2, "Batch two.\n\n" + edit), reply(3, "Edits sent, waiting for results.")],
    ])
    monkeypatch.setattr(transport, "_history_blocking", lambda *args: next(history))
    result = await transport._poll_reply(transport._gateway, "thread", 0, on_chunk=None, cancel=None)
    assert edit in result.text and result.text.count("<muse_tool") == 1
    assert result.text.endswith("Edits sent, waiting for results.")


def test_merge_reply_drops_repeats_and_restatements():
    from museai_acp.transport import _merge_reply

    tag = '<muse_tool name="list_files">{}</muse_tool>'
    merged = _merge_reply(["Look.\n\n" + tag, "Look.\n\n" + tag, "Reading"], "Reading batch.\n" + tag)
    assert merged.count(tag) == 2  # the duplicate commentary collapses; final keeps its own
    assert "Reading\n\n" not in merged and merged.endswith("Reading batch.\n" + tag)



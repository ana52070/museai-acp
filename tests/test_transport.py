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

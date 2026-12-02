"""使用真实子进程验证 MCP 连接、调用与清理。"""
import asyncio
import base64
import ctypes
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from acp.schema import AcpMcpServer, HttpMcpServer, McpServerStdio, SseMcpServer
from mcp.types import (
    AudioContent,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
)

from museai_acp.mcp_hub import McpHub, _result_text

SERVER = str(Path(__file__).parent / "fixtures" / "fake_mcp_server.py")


def server(name="fake"):
    return McpServerStdio(name=name, command=sys.executable, args=[SERVER], env=[])


def process_alive(pid):
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.asyncio
async def test_connect_call_errors_timeout_cancel_and_close():
    hub = McpHub(cwd=str(Path.cwd()))
    pid = None
    try:
        await hub.connect([server()])
        assert "mcp__fake__echo" in hub.tools
        assert hub.tools["mcp__fake__echo"].read_only is True
        assert hub.tools["mcp__fake__write"].read_only is False
        pid = int((await hub.call_tool("mcp__fake__pid", {}, 5)).output)
        assert process_alive(pid)
        result = await hub.call_tool("mcp__fake__echo", {"text": "payload"}, 5)
        assert result.ok and "payload" in result.output
        result = await hub.call_tool("mcp__fake__fail", {}, 5)
        assert not result.ok and "deliberate error" in result.output
        result = await hub.call_tool("mcp__fake__slow", {}, 0.05)
        assert not result.ok and "timed out" in result.output
        cancel = asyncio.Event()
        task = asyncio.create_task(hub.call_tool("mcp__fake__slow", {}, 5, cancel=cancel))
        await asyncio.sleep(0.05)
        cancel.set()
        result = await asyncio.wait_for(task, 2)
        assert not result.ok and result.meta["cancelled"]
        result = await hub.call_tool("mcp__fake__echo", {}, 5)
        assert result.ok
    finally:
        await hub.aclose()
    assert all(state.task.done() for state in hub.servers)
    assert pid is not None and not process_alive(pid)
    result = await hub.call_tool("mcp__fake__echo", {}, 5)
    assert not result.ok


@pytest.mark.asyncio
async def test_clean_names_collision_and_partial_failure():
    hub = McpHub(cwd=str(Path.cwd()))
    bad = McpServerStdio(name="bad", command="missing-mcp-executable-123", args=[], env=[])
    try:
        await hub.connect([server("a.b"), server("a_b"), bad])
        assert "mcp__a_b__echo" in hub.tools
        assert "mcp__a_b_2__echo" in hub.tools
        assert hub.servers[2].error
        assert (await hub.call_tool("mcp__a_b__echo", {}, 5)).ok
    finally:
        await hub.aclose()


@pytest.mark.asyncio
async def test_connect_timeout_and_unsupported_transport(tmp_path):
    pid_file = tmp_path / "pid"
    script = (
        "import os,time; from pathlib import Path; "
        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(300)"
    )
    hung = McpServerStdio(name="hung", command=sys.executable, args=["-c", script], env=[])
    hub = McpHub(cwd=str(tmp_path), connect_timeout=0.5)
    try:
        await asyncio.wait_for(hub.connect([hung, AcpMcpServer(name="unsupported", server_id="unused")]), 8)
        assert "timed out" in hub.servers[0].error
        assert "Unsupported" in hub.servers[1].error
        assert not hub.tools
        assert not process_alive(int(pid_file.read_text()))
    finally:
        await hub.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport, schema", [("streamable-http", HttpMcpServer), ("sse", SseMcpServer)])
async def test_http_and_sse_real_transports(transport, schema, tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,[::1]")
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, SERVER, transport, str(port)], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    hub = McpHub(cwd=str(tmp_path))
    try:
        for _ in range(150):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                break
            except OSError:
                await asyncio.sleep(0.02)
        else:
            pytest.fail("HTTP MCP server did not start")
        path = "mcp" if transport == "streamable-http" else "sse"
        await hub.connect([schema(name="web", url=f"http://127.0.0.1:{port}/{path}", headers=[])])
        result = await hub.call_tool("mcp__web__echo", {"text": "network-payload"}, 5)
        assert result.ok and "network-payload" in result.output
    finally:
        await hub.aclose()
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.asyncio
async def test_slow_stdio_startup_does_not_orphan_process(tmp_path, monkeypatch):
    """子进程已创建但 SDK 尚未取得句柄时，超时仍等待资源进入可清理状态。"""
    import mcp.client.stdio as stdio

    original_create = stdio._create_platform_compatible_process
    started = asyncio.Event()
    release = asyncio.Event()
    processes = []

    async def delayed_create(*args, **kwargs):
        process = await original_create(*args, **kwargs)
        processes.append(process)
        started.set()
        await release.wait()
        return process

    monkeypatch.setattr(stdio, "_create_platform_compatible_process", delayed_create)
    hung = McpServerStdio(
        name="slow-start", command=sys.executable,
        args=["-c", "import time; time.sleep(300)"], env=[],
    )
    hub = McpHub(cwd=str(tmp_path), connect_timeout=0.2)
    connecting = asyncio.create_task(hub.connect([hung]))
    try:
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.sleep(0.3)
        release.set()
        await asyncio.wait_for(connecting, 8)
        assert "timed out" in hub.servers[0].error
        assert not process_alive(processes[0].pid)
    finally:
        release.set()
        await hub.aclose()
        await asyncio.gather(connecting, return_exceptions=True)
        for process in processes:
            if process_alive(process.pid):
                process.kill()
                await process.wait()


def test_content_conversion_and_structured_fallback():
    data = base64.b64encode(b"abc").decode()
    result = CallToolResult(content=[
        TextContent(type="text", text="plain"),
        ImageContent(type="image", mimeType="image/png", data=data),
        AudioContent(type="audio", mimeType="audio/wav", data=data),
        EmbeddedResource(type="resource", resource=TextResourceContents(
            uri="file:///example", mimeType="text/plain", text="resource text")),
        ResourceLink(type="resource_link", uri="https://example.com/resource", name="link", description="linked text"),
    ], structuredContent={"ignored": True})
    output = _result_text(result)
    assert "plain" in output
    assert "[image: image/png, 3 bytes]" in output
    assert "[audio: audio/wav, 3 bytes]" in output
    assert "file:///example\nresource text" in output
    assert "https://example.com/resource\nlinked text" in output
    assert "ignored" not in output
    assert _result_text(CallToolResult(content=[], structuredContent={"answer": 42})) == '{"answer": 42}'


@pytest.mark.asyncio
async def test_truncation_and_metadata_are_read_only():
    hub = McpHub(cwd=str(Path.cwd()), output_limit=512)
    try:
        await hub.connect([server()])
        result = await hub.call_tool("mcp__fake__echo", {"text": "x" * 2000}, 5)
        assert result.ok and len(result.output) <= 512 and "elided" in result.output
        schema = hub.tools["mcp__fake__echo"].input_schema
        schema.clear()
        assert "properties" in hub.tools["mcp__fake__echo"].input_schema
        with pytest.raises(TypeError):
            hub.tools["oops"] = None
        result = await hub.call_tool("mcp__fake__missing", {}, 5)
        assert not result.ok and "mcp__fake__echo" in result.output
    finally:
        await hub.aclose()


@pytest.mark.asyncio
async def test_cross_server_name_collision_preserves_original_routing():
    hub = McpHub(cwd=str(Path.cwd()))
    try:
        await hub.connect([server("one"), server("one__nested")])
        assert hub.tools["mcp__one__nested__echo"].server_name == "one"
        assert hub.tools["mcp__one__nested__echo_2"].server_name == "one__nested"
        result = await hub.call_tool("mcp__one__nested__echo", {}, 5)
        assert result.ok and result.output == "nested-payload"
        result = await hub.call_tool("mcp__one__nested__echo_2", {"text": "second"}, 5)
        assert result.ok and result.output == "second"
    finally:
        await hub.aclose()


@pytest.mark.asyncio
async def test_disconnected_server_returns_failure_without_raising():
    hub = McpHub(cwd=str(Path.cwd()))
    try:
        await hub.connect([server()])
        pid = int((await hub.call_tool("mcp__fake__pid", {}, 5)).output)
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            if not process_alive(pid):
                break
            await asyncio.sleep(0.01)
        result = await hub.call_tool("mcp__fake__echo", {}, 1)
        assert not result.ok
    finally:
        await hub.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["localhost", "LOCALHOST", "127.0.0.1", "127.255.12.3", "[::1]"])
async def test_loopback_client_preserves_sdk_defaults(host):
    import httpx

    from museai_acp.mcp_hub import _http_client_factory
    auth = httpx.BasicAuth("user", "secret")
    factory = _http_client_factory(f"http://{host}:1234/mcp")
    async with factory(headers={"X-Test": "value"}, auth=auth) as client:
        assert client.trust_env is False
        assert client.timeout.connect == 30 and client.timeout.read == 300
        assert client.headers["X-Test"] == "value" and client.auth is auth
        assert client.follow_redirects is False
    timeout = httpx.Timeout(12)
    async with factory(timeout=timeout) as client:
        assert client.timeout == timeout


@pytest.mark.asyncio
async def test_remote_client_keeps_default_factory_and_recovers_invalid_proxy(monkeypatch, caplog):
    import httpx

    import museai_acp.mcp_hub as module
    captured = []
    def sdk_factory(**kwargs):
        captured.append(kwargs)
        return httpx.AsyncClient(trust_env=False, **kwargs)
    monkeypatch.setattr(module, "create_mcp_http_client", sdk_factory)
    factory = module._http_client_factory("https://example.com/mcp")
    async with factory(headers={"X-Test": "remote"}) as client:
        assert client.headers["X-Test"] == "remote"
    assert captured == [{"headers": {"X-Test": "remote"}, "timeout": None, "auth": None}]
    def invalid_factory(**kwargs):
        raise httpx.InvalidURL("Invalid port: ':1]'")
    monkeypatch.setattr(module, "create_mcp_http_client", invalid_factory)
    async with factory() as client:
        assert client.trust_env is False and client.timeout.read == 300
    assert "trust_env=False" in caplog.text


async def test_transport_hanging_on_open_is_bounded(tmp_path, monkeypatch):
    """The in-SDK deadline starts after the transport opens; the outer backstop
    must still bound session/new when opening itself never completes."""
    import contextlib

    import museai_acp.mcp_hub as module

    @contextlib.asynccontextmanager
    async def hanging_transport(_spec):
        await asyncio.Event().wait()
        yield None

    hub = McpHub(cwd=str(tmp_path), connect_timeout=0.1)
    monkeypatch.setattr(module, "_READY_GRACE_SEC", 0.2)
    monkeypatch.setattr(hub, "_transport", hanging_transport)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await asyncio.wait_for(hub.connect([server("stuck")]), 5)
    assert loop.time() - started < 2
    assert not hub.tools
    assert "timed out" in hub.servers[0].error
    await hub.aclose()

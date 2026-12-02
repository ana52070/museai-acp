"""会话级 MCP 桥接，连接上下文始终由同一个长寿命任务持有。"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from urllib.parse import urlsplit

import httpx
from acp.schema import HttpMcpServer, McpServerStdio, SseMcpServer
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared._httpx_utils import (
    MCP_DEFAULT_SSE_READ_TIMEOUT,
    MCP_DEFAULT_TIMEOUT,
    create_mcp_http_client,
)

from .tools import ToolResult, truncate_middle

log = logging.getLogger(__name__)
_READY_GRACE_SEC = 10.0


@dataclass(frozen=True)
class McpTool:
    """公开工具元数据，实际调用保留服务端原始名称。"""

    name: str
    server_name: str
    original_name: str
    description: str
    _schema_json: str
    read_only: bool
    server_key: str

    @property
    def input_schema(self) -> dict:
        return json.loads(self._schema_json)


@dataclass
class _Server:
    name: str
    key: str
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    session: ClientSession | None = None
    task: asyncio.Task | None = None
    error: str = ""
    tool_count: int = 0
    discovered: list = field(default_factory=list)

    @property
    def connected(self) -> bool:
        return self.session is not None


class McpHub:
    """管理客户端 MCP 服务，隔离连接失败并返回普通工具结果。"""

    def __init__(self, *, cwd: str, connect_timeout: float = 15, output_limit: int = 8000):
        self.cwd = cwd
        self.connect_timeout = connect_timeout
        self.output_limit = output_limit
        self.servers: list[_Server] = []
        self._tools: dict[str, McpTool] = {}
        self._closed = False

    @property
    def tools(self) -> Mapping[str, McpTool]:
        return MappingProxyType(self._tools)

    async def connect(self, servers) -> None:
        used: set[str] = set()
        pending = []
        for spec in servers:
            base = re.sub(r"[^A-Za-z0-9_-]", "_", spec.name) or "server"
            key = base
            suffix = 2
            while key in used:
                key = f"{base}_{suffix}"
                suffix += 1
            used.add(key)
            state = _Server(spec.name, key)
            self.servers.append(state)
            state.task = asyncio.create_task(self._serve(state, spec), name=f"mcp-{key}")
            pending.append(self._wait_ready(state))
        try:
            await asyncio.gather(*pending)
            # 按客户端传入顺序分配名称，避免并发连接完成顺序影响冲突结果。
            for state in self.servers:
                for tool in state.discovered:
                    base = f"mcp__{state.key}__{tool.name}"
                    name = base
                    suffix = 2
                    while name in self._tools:
                        name = f"{base}_{suffix}"
                        suffix += 1
                    self._tools[name] = McpTool(
                        name, state.name, tool.name, tool.description or "",
                        json.dumps(tool.inputSchema),
                        bool(tool.annotations and tool.annotations.readOnlyHint is True),
                        state.key,
                    )
        except asyncio.CancelledError:
            await self.aclose()
            raise

    async def _wait_ready(self, state: _Server) -> None:
        # The in-SDK deadline (see _serve) only starts once the transport context is
        # entered. Keep an outer backstop so a transport that hangs while opening
        # (e.g. an SSE endpoint that never sends its endpoint event) cannot stall
        # session/new for minutes.
        try:
            await asyncio.wait_for(state.ready.wait(), self.connect_timeout + _READY_GRACE_SEC)
        except TimeoutError:
            state.error = state.error or f"Connection timed out after {self.connect_timeout}s"
            log.warning("MCP %s: %s", state.name, state.error)
            if state.task is not None:
                state.task.cancel()
                await asyncio.gather(state.task, return_exceptions=True)

    def _transport(self, spec):
        if isinstance(spec, McpServerStdio):
            return stdio_client(StdioServerParameters(
                command=spec.command, args=spec.args,
                env={item.name: item.value for item in spec.env}, cwd=self.cwd,
            ))
        headers = {item.name: item.value for item in spec.headers}
        factory = _http_client_factory(spec.url)
        if isinstance(spec, HttpMcpServer):
            return streamablehttp_client(spec.url, headers=headers, httpx_client_factory=factory)
        return sse_client(spec.url, headers=headers, httpx_client_factory=factory)

    async def _serve(self, state: _Server, spec) -> None:
        try:
            if not isinstance(spec, (McpServerStdio, HttpMcpServer, SseMcpServer)):
                raise ValueError(f"Unsupported MCP transport: {type(spec).__name__}")
            cancelled = False
            deadline = asyncio.get_running_loop().time() + self.connect_timeout
            async with self._transport(spec) as streams, ClientSession(*streams[:2]) as session:
                try:
                    # SDK 取得进程/流的所有权后才触发超时，避免在启动句柄交接中取消。
                    # deadline 包含启动耗时；超时异常在 SDK 上下文内部转化后正常清理。
                    async with asyncio.timeout_at(deadline):
                        await session.initialize()
                        tools = []
                        cursor = None
                        while True:
                            page = await session.list_tools(cursor=cursor)
                            tools.extend(page.tools)
                            cursor = page.nextCursor
                            if not cursor:
                                break
                    state.discovered = tools
                    state.tool_count = len(tools)
                    state.session = session
                    state.ready.set()
                    await state.stop.wait()
                except TimeoutError:
                    # SDK 的任务组会包装异常，提前保留用户可读的超时原因。
                    state.error = f"Connection timed out after {self.connect_timeout}s"
                    raise
                except asyncio.CancelledError:
                    # 先正常退出 SDK 上下文，完成子进程终止与等待，再传播取消。
                    # 直接携带取消退出会令 AnyIO 的清理等待也被取消。
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            state.error = f"Connection timed out after {self.connect_timeout}s"
            log.warning("MCP %s: %s", state.name, state.error)
        except Exception as exc:  # noqa: BLE001 - 单个服务故障不影响会话
            state.error = state.error or _error_text(exc)
            log.warning("MCP %s connection failed: %s", state.name, state.error)
        finally:
            state.session = None
            state.ready.set()

    async def call_tool(self, name: str, arguments: dict, timeout: float,
                        *, cancel: asyncio.Event | None = None) -> ToolResult:
        tool = self._tools.get(name)
        state = next((s for s in self.servers if tool and s.key == tool.server_key), None)
        if self._closed or state is None or state.session is None:
            return ToolResult(False, f"MCP tool {name!r} is unavailable. Available: {', '.join(self.tools)}")
        if cancel is not None and cancel.is_set():
            return ToolResult(False, "Cancelled by user.", meta={"cancelled": True})
        request = asyncio.create_task(state.session.call_tool(tool.original_name, arguments))
        cancelled = asyncio.create_task(cancel.wait()) if cancel is not None else None
        try:
            waiting = {request, cancelled} if cancelled else {request}
            done, _ = await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if cancelled is not None and cancelled in done:
                return ToolResult(False, "Cancelled by user.", meta={"cancelled": True})
            if request not in done:
                return ToolResult(False, f"MCP {name} timed out after {timeout}s")
            result = request.result()
            return ToolResult(not result.isError, truncate_middle(_result_text(result), self.output_limit))
        except asyncio.CancelledError:
            return ToolResult(False, "Cancelled by user.", meta={"cancelled": True})
        except Exception as exc:  # noqa: BLE001 - MCP 错误作为工具结果回送模型
            return ToolResult(False, truncate_middle(f"MCP {name} failed: {_error_text(exc)}", self.output_limit))
        finally:
            for task in (request, cancelled):
                if task is not None:
                    task.cancel()
            await asyncio.gather(*(t for t in (request, cancelled) if t is not None), return_exceptions=True)

    async def aclose(self) -> None:
        self._closed = True
        for state in self.servers:
            state.stop.set()
        tasks = [s.task for s in self.servers if s.task is not None]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=5)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _error_text(exc: BaseException) -> str:
    """展开异常组，使状态页保留底层连接错误。"""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_error_text(child) for child in exc.exceptions)
    return str(exc) or type(exc).__name__


def _result_text(result) -> str:
    parts = []
    has_text = False
    for item in result.content:
        kind = item.type
        if kind == "text":
            parts.append(item.text)
            has_text |= bool(item.text)
        elif kind in {"image", "audio"}:
            size = len(base64.b64decode(item.data))
            parts.append(f"[{kind}: {item.mimeType}, {size} bytes]")
        elif kind == "resource":
            resource = item.resource
            text = getattr(resource, "text", "")
            parts.append(f"{resource.uri}" + (f"\n{text}" if text else ""))
            has_text |= bool(text)
        elif kind == "resource_link":
            text = item.description or ""
            parts.append(str(item.uri) + (f"\n{text}" if text else ""))
            has_text |= bool(text)
    if result.structuredContent is not None and not has_text:
        parts.append(json.dumps(result.structuredContent, ensure_ascii=False))
    return "\n".join(parts)


def _http_client_factory(url: str):
    """回环连接绕过代理；远端保留 SDK 默认环境行为。"""
    host = urlsplit(url).hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"

    def factory(headers=None, timeout=None, auth=None):
        if not loopback:
            try:
                return create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
            except (ValueError, httpx.InvalidURL, ImportError) as exc:
                log.warning("MCP HTTP proxy environment is invalid (%s); using trust_env=False",
                            type(exc).__name__)
        if timeout is None:
            timeout = httpx.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT)
        return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, trust_env=False)

    return factory

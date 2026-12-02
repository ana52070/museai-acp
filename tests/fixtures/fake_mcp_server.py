"""供桥接集成测试使用的真实 stdio MCP 服务。"""
import asyncio
import os
import sys

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

mcp = FastMCP("fake")

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def echo(text: str = "hello") -> str:
    return text

@mcp.tool(name="nested__echo", annotations=ToolAnnotations(readOnlyHint=True))
def nested_echo() -> str:
    return "nested-payload"

@mcp.tool()
def write(text: str = "written") -> str:
    return text

@mcp.tool()
def fail() -> CallToolResult:
    return CallToolResult(isError=True, content=[TextContent(type="text", text="deliberate error")])

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def slow() -> str:
    await asyncio.sleep(300)
    return "late"

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def pid() -> str:
    return str(os.getpid())

if __name__ == "__main__":
    if len(sys.argv) > 1:
        mcp.settings.host = "127.0.0.1"
        mcp.settings.port = int(sys.argv[2])
        mcp.run(transport=sys.argv[1])
    else:
        mcp.run(transport="stdio")

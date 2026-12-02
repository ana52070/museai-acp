"""通过真实 ACP stdio 运行脚本化上游，记录提示词与工具结果。"""
import asyncio
import os
from pathlib import Path

import acp

from museai_acp.acp_server import MuseAIAgent
from museai_acp.config import load_config
from museai_acp.mock_gateway import MockUpstream
from museai_acp.transport import ReplyChunk, SendResult


class ScriptedUpstream(MockUpstream):
    async def send(self, thread_id, text, on_chunk=None, cancel=None):
        with Path(os.environ["MCP_TRACE"]).open("a", encoding="utf-8") as trace:
            trace.write(text + "\n")
        if "Tool results from the local machine" in text:
            reply = "Finished from MCP results."
        else:
            tool = os.environ.get("MCP_TEST_TOOL", "echo")
            reply = f'<muse_tool name="mcp__fake__{tool}">{{"text":"mcp-payload"}}</muse_tool>'
        if on_chunk:
            on_chunk(ReplyChunk(reply))
        return SendResult(reply, thread_id)


async def main():
    config = load_config()
    upstream = ScriptedUpstream(config)
    await upstream.start()
    agent = MuseAIAgent(config, upstream)
    try:
        await acp.run_agent(agent)
    finally:
        await agent.aclose()
        await upstream.aclose()


if __name__ == "__main__":
    asyncio.run(main())

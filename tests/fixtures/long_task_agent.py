"""通过 ACP stdio 驱动长程任务脚本并记录上游输入。"""
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import acp

from museai_acp.acp_server import MuseAIAgent
from museai_acp.config import load_config
from museai_acp.mock_gateway import MockUpstream
from museai_acp.transport import Cancelled, ReplyChunk, SendResult


class ScriptedUpstream(MockUpstream):
    name = "scripted"

    def __init__(self, config):
        super().__init__(config)
        self.replies = iter(json.loads(os.environ["LONG_TASK_REPLIES"]))

    async def send(self, thread_id, text, on_chunk=None, cancel=None):
        with Path(os.environ["LONG_TASK_TRACE"]).open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(text, ensure_ascii=False) + "\n")
        reply = next(self.replies)
        if reply == "WAIT_FOR_CANCEL":
            await cancel.wait()
            raise Cancelled()
        if on_chunk:
            on_chunk(ReplyChunk(reply))
        return SendResult(reply, thread_id)


async def main():
    config = load_config()
    if os.environ.get("MUSEAI_LOG_LEVEL"):
        logging.basicConfig(
            stream=sys.stderr,
            level=getattr(logging, config.log_level, logging.INFO),
        )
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

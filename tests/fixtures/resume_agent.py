"""复用脚本化上游，额外记录线程标识以验证恢复隔离。"""
import asyncio
import json
import os
from pathlib import Path

import acp
from long_task_agent import ScriptedUpstream

from museai_acp.acp_server import MuseAIAgent
from museai_acp.config import load_config


class ResumeUpstream(ScriptedUpstream):
    async def send(self, thread_id, text, on_chunk=None, cancel=None):
        with Path(os.environ["RESUME_THREADS"]).open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(thread_id) + "\n")
        return await super().send(thread_id, text, on_chunk=on_chunk, cancel=cancel)


async def main():
    config = load_config()
    upstream = ResumeUpstream(config)
    agent = MuseAIAgent(config, upstream)
    await upstream.start()
    try:
        await acp.run_agent(agent)
    finally:
        await agent.aclose()
        await upstream.aclose()


if __name__ == "__main__":
    asyncio.run(main())

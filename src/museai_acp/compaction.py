"""上下文管理的纯逻辑：有界摘要、回退状态及工具结果裁剪。"""

from __future__ import annotations

import json
import re

from .prompts import remaining_plan
from .tools import truncate_middle

HISTORY_LIMIT = 40
SUMMARY_LIMIT = 6000
MIN_SUMMARY_CHARS = 200
MAX_COMPACTIONS_PER_TURN = 3


def clean_summary(text: str) -> str:
    """丢弃摘要中意外生成的工具块，保证交接时不会重放调用。"""
    text = re.sub(r"<muse_tool\b[^>]*>.*?(?:</muse_tool\s*>|$)", "", text,
                  flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"</?muse_tool\b[^>]*>", "", text, flags=re.IGNORECASE)
    return truncate_middle(text.strip(), SUMMARY_LIMIT)


def fallback_summary(first_request: str, latest_request: str, plan: list,
                     touched_files: set[str], recent_calls: list[str],
                     previous_handoff: str = "") -> str:
    """按字段分配预算，避免长请求挤掉计划和修改路径。"""
    sections = [
        "原始用户请求：\n" + truncate_middle(first_request, 1400),
        "最近用户请求：\n" + truncate_middle(latest_request, 1000),
        "当前计划：\n" + truncate_middle(json.dumps(plan, ensure_ascii=False), 1200),
        "成功修改的文件：\n" + truncate_middle("\n".join(sorted(touched_files)), 1000),
        "最近工具调用：\n" + truncate_middle("\n".join(recent_calls), 1000),
        "当前状态与验证：以上为本地记录；请结合紧随其后的工具结果继续验证。",
    ]
    if previous_handoff:
        sections.append("此前交接记录：\n" + truncate_middle(previous_handoff, 800))
    return clean_summary("\n\n".join(sections))


def handoff_message(summary: str, plan: list) -> str:
    """构造新线程的交接前缀，计划保留未完成项。"""
    remaining = truncate_middle(json.dumps(remaining_plan(plan), ensure_ascii=False), 1600)
    return (
        "[CONTEXT HANDOFF]\n这是先前对话压缩后的延续，请保留用户目标与明确要求。\n"
        f"{summary}\n\n当前计划剩余项：{remaining}\n[/CONTEXT HANDOFF]\n\n"
    )


def restored_summary(summary: str, transcript: list, first_request: str,
                     latest_request: str, plan: list, touched_files: set[str],
                     recent_calls: list[str]) -> str:
    """恢复时共用压缩回退逻辑，并补充最近可见对话。"""
    base = summary or fallback_summary(first_request, latest_request, plan,
                                       touched_files, recent_calls)
    tail = "\n".join(f"{entry['role']}: {entry['text']}" for entry in transcript)
    return truncate_middle(base, 6000) + "\n\nRecent conversation:\n" + truncate_middle(tail, 6000)


def truncate_tool_result(text: str, limit: int) -> str:
    """在发送上游前裁剪单条工具结果，保留获取更多内容的说明。"""
    if len(text) <= limit:
        return text
    note = (
        "\n[truncated: tool result exceeded the character limit; "
        "use read_file with start_line/end_line or search_files to retrieve more.]"
    )
    return truncate_middle(text, max(64, limit - len(note))) + note

"""有界项目指令收集与 ACP 附件文本化。"""

from __future__ import annotations

import base64
import codecs
import logging
import os
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .security import SandboxError, resolve_in_workspace

log = logging.getLogger(__name__)


def bounded_text(text: str, limit: int) -> str:
    """按 UTF-8 字节裁剪，保留明确标记。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    note = "\n[truncated]"
    return raw[:max(0, limit - len(note))].decode("utf-8", errors="ignore") + note


@dataclass(frozen=True)
class Instruction:
    path: str
    text: str
    size: int


def collect_instructions(cwd: str, *, enabled: bool = True,
                         home: Path | None = None) -> list[Instruction]:
    if not enabled:
        return []
    home = (home or Path.home()).resolve()
    current = Path(cwd).resolve()
    directories = []
    for _ in range(8):
        directories.append(current)
        if (current / ".git").exists() or current == home or current.parent == current:
            break
        current = current.parent
    paths = [home / ".museai-acp" / "AGENTS.md"]
    paths.extend(directory / name for directory in reversed(directories)
                 for name in ("AGENTS.md", "CLAUDE.md", "MUSE.md"))
    result = []
    remaining = 32 * 1024
    seen = set()
    for path in paths:
        if path in seen or remaining < 32:
            continue
        seen.add(path)
        try:
            if not path.is_file():
                continue
            with path.open("rb") as source:
                raw = source.read(16 * 1024 + 1)
            # 增量解码允许截断落在多字节字符中间，真实解码错误仍须跳过。
            text = codecs.getincrementaldecoder("utf-8")().decode(raw, final=len(raw) <= 16384)
            if len(raw) > 16384:
                text += "\n[truncated]"
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as exc:
            log.warning("cannot read project instructions %s: %s", path, exc)
            continue
        text = bounded_text(text, min(16384, remaining))
        size = len(text.encode("utf-8"))
        try:
            display_path = os.path.relpath(path, cwd)
        except ValueError:  # Windows 用户目录与工作区可能位于不同磁盘。
            display_path = str(path)
        result.append(Instruction(display_path, text, size))
        remaining -= size
    return result


def render_instructions(items: list[Instruction], client_text: str = "") -> str:
    sections = [f"### {item.path}\n\n{item.text}" for item in items]
    if client_text:
        sections.append("### Client-provided instructions\n\n" + client_text)
    return "\n\n".join(sections)


def _get(value, name: str, default=None):
    if isinstance(value, dict):
        return value.get(name, value.get({"mime_type": "mimeType"}.get(name, name), default))
    return getattr(value, name, default)


def client_instructions(system_prompt) -> str:
    if system_prompt is None:
        return ""
    if _get(system_prompt, "mode") != "append":
        raise ValueError("only system_prompt mode 'append' is supported")
    blocks = _get(system_prompt, "content", [])
    if not blocks or any(_get(block, "type") != "text" for block in blocks):
        raise ValueError("system_prompt requires nonempty text content")
    return bounded_text("\n\n".join(_get(b, "text", "") for b in blocks), 32768)


def file_uri_path(uri: str) -> str:
    parsed = urlsplit(uri)
    path = unquote(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return "//" + parsed.netloc + path
    if len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return path


def flatten_prompt(prompt: list, session=None, *, allow_outside_cwd: bool = False) -> str:
    if isinstance(prompt, str):
        return prompt
    chunks = []
    remaining = 160 * 1024
    for block in prompt or []:
        kind = _get(block, "type")
        if kind == "text":
            chunks.append(str(_get(block, "text", "")))
            continue
        if kind not in {"resource", "resource_link"}:
            chunks.append(f"[{kind} attachment not supported by this adapter]")
            continue
        resource = _get(block, "resource", {}) if kind == "resource" else block
        uri = str(_get(resource, "uri", ""))
        reference = (f"[referenced: {uri} ({_get(resource, 'name', '')}, "
                     f"{_get(resource, 'size', 'unknown')} bytes) – use read_file to inspect]")
        text = _get(resource, "text")
        if kind == "resource" and text is None:
            blob = _get(resource, "blob", "")
            try:
                size = len(base64.b64decode(blob, validate=True))
            except (ValueError, TypeError):
                size = len(str(blob)) * 3 // 4
            chunks.append(f"[attached binary: {uri}, {_get(resource, 'mime_type', 'unknown')}, "
                          f"{size} bytes – not shown]")
            continue
        if kind == "resource_link":
            text = None
            if uri.lower().startswith("file:") and session is not None:
                try:
                    path = resolve_in_workspace(session.cwd, file_uri_path(uri),
                                                allow_outside=allow_outside_cwd)
                    if not path.is_file() or path.stat().st_size > 32768:
                        chunks.append(reference)
                        continue
                    with path.open("rb") as source:
                        raw = source.read(32769)
                    if len(raw) <= 32768 and b"\0" not in raw:
                        text = raw.decode("utf-8")
                except (OSError, UnicodeError, SandboxError, ValueError):
                    pass
        if text is None or remaining < min(len(text.encode("utf-8")), 65536):
            chunks.append(reference)
            continue
        text = bounded_text(text, 65536)
        remaining -= len(text.encode("utf-8"))
        chunks.append(f'<attached_file uri="{escape(uri, quote=True)}">\n{text}\n</attached_file>')
    return "\n\n".join(chunks)

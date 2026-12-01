"""Streaming parser for ``<muse_tool>`` tags.

The upstream muse.ai agent replies as a token stream. We ask it (via the system
prompt) to express local tool intent as::

    <muse_tool name="edit_file">{"path": "hello.py", "new_text": "x"}</muse_tool>

Naively forwarding that stream to the client would flash half-written tags into
the chat body. This parser is therefore a small state machine that:

* emits ordinary text immediately, as soon as it is certain it is not a tag;
* holds back any suffix that could still become ``<muse_tool`` (a *prefix hold*);
* buffers the whole tag body and emits a single :class:`ToolCall` when the
  closing tag arrives;
* repairs mildly malformed JSON (code fences, trailing commas, stray
  backticks) and reports a recoverable error when repair fails.

The parser never raises on bad input: it returns events so the caller can feed
the error back to the model for self-correction.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

OPEN_TAG = "<muse_tool"
_CLOSE_TAG = "</muse_tool>"
_NAME_RE = re.compile(r"""name\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
CLOSE_RE = re.compile(r"</muse_tool\s*>", re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*|\s*```\s*$")
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")

MAX_TAG_BYTES = 1 << 20  # 1 MiB hard cap on a single buffered tool tag


class ParseError(Exception):
    """Raised internally when a tag body cannot be understood."""


@dataclass(slots=True)
class TextEvent:
    """Ordinary assistant text, safe to stream to the client."""

    text: str


@dataclass(slots=True)
class ToolCall:
    """A fully parsed tool invocation."""

    name: str
    arguments: dict[str, Any]
    raw_body: str
    repaired: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ToolParseError:
    """A tool tag arrived but its payload was unusable."""

    message: str
    name: str = ""
    raw_body: str = ""


Event = TextEvent | ToolCall | ToolParseError


def repair_json_body(body: str) -> tuple[dict[str, Any], bool, list[str]]:
    """Best-effort parse of a tool body.

    Returns ``(payload, repaired, notes)``. Raises :class:`ParseError` when the
    body is beyond saving, so the caller can ask the model to try again.
    """
    notes: list[str] = []
    raw = body.strip()
    if not raw:
        return {}, False, ["empty body treated as {}"]

    # Strip markdown code fences the model likes to add around JSON.
    stripped = _FENCE_RE.sub("", raw).strip()
    if stripped != raw:
        notes.append("stripped markdown code fence")
        raw = stripped

    # Strip a stray leading/trailing backtick that is not part of a fence.
    if raw.startswith("`") and raw.endswith("`") and len(raw) > 1:
        raw = raw[1:-1].strip()
        notes.append("stripped stray backticks")

    for attempt, candidate in enumerate(_json_candidates(raw)):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if attempt > 0:
                notes.append("recovered JSON from an embedded object")
            return parsed, bool(notes), notes
        raise ParseError(f"tool body must be a JSON object, got {type(parsed).__name__}")

    raise ParseError(
        "tool body is not valid JSON. Send a single JSON object, e.g. "
        '{"path": "file.py"} with double-quoted keys and no comments.'
    )


def _json_candidates(raw: str) -> list[str]:
    """Progressively aggressive repairs, cheapest first."""
    candidates = [raw]

    # Trailing commas: {"a": 1,} -> {"a": 1}
    no_trailing = _TRAILING_COMMA_RE.sub(r"\1", raw)
    if no_trailing != raw:
        candidates.append(no_trailing)

    # Outermost {...} slice, for bodies wrapped in prose or extra braces.
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        slice_ = raw[start : end + 1]
        if slice_ != raw:
            candidates.append(slice_)
        repaired_slice = _TRAILING_COMMA_RE.sub(r"\1", slice_)
        if repaired_slice not in candidates:
            candidates.append(repaired_slice)

    return candidates


def _scan_json_state(text: str, state: tuple[bool | None, bool, bool]
                     ) -> tuple[bool | None, bool, bool]:
    """记录对象前缀、字符串和转义状态；非 JSON 文本不启用字符串判断。"""
    started, quoted, escaped = state
    for char in text:
        if started is None:
            if char.isspace():
                continue
            started = char == "{"
        elif started:
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
    return started, quoted, escaped


def _find_closing_tag(buf: str, body_prefix: str = "", *,
                      state: tuple[bool | None, bool, bool] = (None, False, False)
                      ) -> re.Match[str] | None:
    """跳过 JSON 字符串内的闭合标签，支持已消费前缀的状态。"""
    state = _scan_json_state(body_prefix, state)
    offset = 0
    for match in CLOSE_RE.finditer(buf):
        state = _scan_json_state(buf[offset:match.start()], state)
        if not state[1]:
            return match
        offset = match.start()
    return None


class ToolCallParser:
    """Incremental ``<muse_tool>`` parser.

    Feed it decoded text chunks from the upstream stream; call :meth:`flush`
    once the stream ends. Every returned event is safe to act on immediately.
    """

    __slots__ = ("_body_len", "_body_parts", "_buf", "_discarding_tag", "_in_tag",
                 "_json_state", "_name")

    def __init__(self) -> None:
        self._buf = ""
        self._in_tag = False
        self._name = ""
        self._body_parts: list[str] = []
        self._body_len = 0
        self._discarding_tag = False
        self._json_state: tuple[bool | None, bool, bool] = (None, False, False)

    # -- public API ---------------------------------------------------------

    @property
    def pending(self) -> bool:
        """True when text is currently held back waiting for more input."""
        return bool(self._buf) or self._in_tag

    @property
    def inside_tool_tag(self) -> bool:
        """True when we have seen ``<muse_tool ...>`` but not its closing tag."""
        return self._in_tag

    def feed(self, chunk: str) -> list[Event]:
        if chunk:
            self._buf += chunk
        return self._drain(final=False)

    def flush(self) -> list[Event]:
        """End of stream: release held text and report a truncated tag."""
        return self._drain(final=True)

    # -- internals ----------------------------------------------------------

    def _drain(self, *, final: bool) -> list[Event]:
        events: list[Event] = []

        while True:
            if not self._in_tag:
                if not self._step_text(events, final=final):
                    break
            elif not self._step_body(events, final=final):
                break

        return events

    def _step_text(self, events: list[Event], *, final: bool) -> bool:
        """Advance the text state. Returns True when progress was made."""
        buf = self._buf

        idx = buf.find("<")
        if idx == -1:
            if buf:
                events.append(TextEvent(buf))
                self._buf = ""
            return False

        if idx > 0:
            events.append(TextEvent(buf[:idx]))
            self._buf = buf[idx:]
            return True

        # buf starts with "<" -- could it still become the open tag?
        candidate = buf[: len(OPEN_TAG)].lower()
        if len(buf) < len(OPEN_TAG) and OPEN_TAG.startswith(candidate):
            if final:
                # Stream ended mid-prefix: it was literal text all along.
                events.append(TextEvent(buf))
                self._buf = ""
                return False
            return False  # hold, wait for more input

        if not buf.lower().startswith(OPEN_TAG):
            # Definitely not a tool tag; release the "<" and continue.
            events.append(TextEvent("<"))
            self._buf = buf[1:]
            return True

        # We have "<muse_tool"; need the end of the open tag.
        gt = buf.find(">")
        if gt == -1:
            if final:
                events.append(
                    ToolParseError("tool tag was never closed with '>'", raw_body=buf)
                )
                self._buf = ""
            return False  # hold

        open_tag = buf[: gt + 1]
        self._name = _extract_name(open_tag)
        self._in_tag = True
        self._body_parts = []
        self._body_len = 0
        self._buf = buf[gt + 1 :]
        return True

    def _step_body(self, events: list[Event], *, final: bool) -> bool:
        """Advance the inside-a-tool-tag state."""
        buf = self._buf

        match = _find_closing_tag(buf, state=self._json_state)
        if match is None:
            # No closing tag yet. Keep a short tail in the buffer, because the
            # closing tag may be split across chunks ("</muse" + "_tool>").
            # Only the tail can be a partial close tag, so everything before it
            # is definitely body content.
            keep = len(_CLOSE_TAG) - 1
            # 保留可变空白闭合标签的完整后缀。
            last_lt = buf.rfind("<")
            if last_lt >= 0 and re.fullmatch(r"</muse_tool\s*", buf[last_lt:], re.IGNORECASE):
                keep = max(keep, len(buf) - last_lt)
            if len(buf) > keep:
                emit = buf[:-keep]
                self._consume_body(emit)
                self._buf = buf[-keep:]
            else:
                self._buf = buf

            if (not self._discarding_tag
                    and self._body_len + len(self._buf.encode("utf-8")) > MAX_TAG_BYTES):
                events.append(
                    ToolParseError(
                        "tool tag exceeded the 1 MiB limit and was discarded",
                        name=self._name,
                    )
                )
                self._discarding_tag = True
                self._body_parts = []

            if final:
                if self._discarding_tag:
                    self._buf = ""
                    self._reset_tag()
                    return False
                # Nothing more is coming: the tail is body, and the tag is cut.
                self._body_parts.append(self._buf)
                self._body_len += len(self._buf)
                self._buf = ""
                body = "".join(self._body_parts)
                events.append(
                    ToolParseError(
                        "tool tag was truncated: no closing </muse_tool> before end of reply",
                        name=self._name,
                        raw_body=body,
                    )
                )
                self._reset_tag()
            return False

        body_tail = buf[:match.start()]
        oversized = self._body_len + len(body_tail.encode("utf-8")) > MAX_TAG_BYTES
        discarded = self._discarding_tag
        body = "" if discarded or oversized else "".join(self._body_parts) + body_tail
        self._buf = buf[match.end() :]
        name = self._name
        self._reset_tag()

        if oversized and not discarded:
            events.append(ToolParseError(
                "tool tag exceeded the 1 MiB limit and was discarded", name=name))
        elif not discarded:
            events.append(_build_call(name, body))
        return True

    def _consume_body(self, text: str) -> None:
        self._json_state = _scan_json_state(text, self._json_state)
        if not self._discarding_tag:
            self._body_parts.append(text)
            self._body_len += len(text.encode("utf-8"))

    def _reset_tag(self) -> None:
        self._in_tag = False
        self._name = ""
        self._body_parts = []
        self._body_len = 0
        self._discarding_tag = False
        self._json_state = (None, False, False)


def _extract_name(open_tag: str) -> str:
    match = _NAME_RE.search(open_tag)
    if not match:
        return ""
    return next((group for group in match.groups() if group), "").strip()


def _build_call(name: str, body: str) -> Event:
    if not name:
        return ToolParseError(
            "tool tag is missing a name attribute", raw_body=body[:2000]
        )
    try:
        payload, repaired, notes = repair_json_body(body)
    except ParseError as exc:
        return ToolParseError(str(exc), name=name, raw_body=body[:2000])
    return ToolCall(name=name, arguments=payload, raw_body=body, repaired=repaired,
                    notes=notes)


def parse_all(text: str) -> list[Event]:
    """Convenience helper: parse a complete (non-streamed) reply."""
    parser = ToolCallParser()
    return parser.feed(text) + parser.flush()

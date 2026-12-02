"""Upstream transport: the thin adapter over ``muse-cli``'s Noise gateway.

Why a thin adapter rather than a fork: ``muse-cli`` already owns the hard parts
(Noise-XX handshake, protobuf framing, cookie/token lifecycle, the HTTP-ish
route table). We import it as a normal dependency and only wrap the handful of
calls we need, so an upstream bugfix reaches users through a version bump
instead of a patch we have to carry.

Everything upstream is blocking (curl_cffi websockets + polling), so each call
runs in a worker thread and the async surface stays non-blocking for the ACP
event loop.

Error discipline (a single personal account is at stake):
  * expired cookie / rejected token -> :class:`AuthRequired`, stop immediately;
  * transient network hiccup -> turn layer retries at most three times (1/3/8s);
  * failed dispatch -> safe to resend; accepted dispatch -> resume history polling
    with the original baseline and streamed prefix, never dispatch it again;
  * everything else -> :class:`UpstreamError` with the upstream message.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from . import proxy
from .config import Config

log = logging.getLogger("museai_acp.transport")

# How long to wait between polls of chat history while a reply is in flight.
# muse-cli itself polls every second; we match that but honour the config knob.
_POLL_SECONDS = 1.0


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #


class UpstreamError(Exception):
    """Generic upstream failure the model or user should be told about."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class AuthRequired(UpstreamError):
    """No usable login state. The client must surface this as -32000."""

    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint or (
            "Run `museai-acp login` and retry."
        )


class Cancelled(UpstreamError):
    """The turn was cancelled by the client."""

    def __init__(self, message: str = "cancelled") -> None:
        super().__init__(message)


# --------------------------------------------------------------------------- #
# data
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class ReplyChunk:
    """One increment of assistant text."""

    text: str
    final: bool = False


@dataclass(slots=True)
class SendResult:
    """Outcome of one prompt turn."""

    text: str
    thread_id: str
    partial: bool = False
    resources: list[str] | None = None
    rewritten: bool = False


@dataclass(slots=True)
class _PendingSend:
    """跨重试保存同一条已发送消息的轮询位置与流式前缀。"""

    text: str
    baseline: int
    emitted_text: str = ""
    last_text: str = ""
    saw_any: bool = False
    commentaries: dict = field(default_factory=dict)


@dataclass(slots=True)
class TransportStatus:
    """Snapshot for `/status` and `--selftest`."""

    authenticated: bool
    detail: str
    vm_id: str | None = None
    sessions: int | None = None
    identity: str | None = None


# --------------------------------------------------------------------------- #
# interface
# --------------------------------------------------------------------------- #


@runtime_checkable
class Upstream(Protocol):
    """What the ACP server needs from a backend.

    Implemented by :class:`MuseCliTransport` (real muse.ai) and by
    :class:`museai_acp.mock_gateway.MockUpstream` (offline).
    """

    name: str

    async def start(self) -> None:
        """Open the connection and warm whatever the backend needs."""

    async def create_thread(self, title: str) -> str:
        """Create a fresh conversation and return its id."""

    async def send(self, thread_id: str, text: str,
                   on_chunk: Callable[[ReplyChunk], None] | None = None,
                   cancel: asyncio.Event | None = None) -> SendResult:
        """Send a message and drive the reply, streaming chunks as they appear."""

    async def close_thread(self, thread_id: str) -> bool:
        """Archive/delete a thread this adapter created. Returns success."""

    async def list_scratch_threads(self) -> list[dict[str, Any]]:
        """列出本适配器创建的临时会话。"""

    async def status(self) -> TransportStatus:
        """Report auth state without leaking credentials."""

    async def aclose(self) -> None:
        """Release the connection."""


# --------------------------------------------------------------------------- #
# real transport
# --------------------------------------------------------------------------- #


class MuseCliTransport:
    """Adapter over ``muse_cli.gateway.Gateway``."""

    name = "muse-cli"

    def __init__(self, config: Config) -> None:
        self._config = config
        self._gateway: Any = None
        # 仅串行化网关交互；回复轮询的等待不占用连接锁。
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0
        self._closed = False
        self._muse_cli: Any = None
        self._pending_sends: dict[str, _PendingSend] = {}

    # -- imports ------------------------------------------------------------

    @staticmethod
    def _modules() -> tuple[Any, Any]:
        """Import muse-cli lazily so `--mock` works without it installed."""
        try:
            from muse_cli import cli as muse_cli_cli
            from muse_cli import gateway as muse_cli_gateway
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise UpstreamError(
                "the `muse-cli` package is required for real mode "
                "(`pip install muse-cli`, or use `museai-acp --mock`). "
                f"Import error: {exc}"
            ) from exc
        return muse_cli_cli, muse_cli_gateway

    def _ensure_imported(self) -> tuple[Any, Any]:
        if self._muse_cli is None:
            self._muse_cli = self._modules()
        return self._muse_cli

    # -- connection ---------------------------------------------------------

    async def start(self) -> None:
        await self._rpc(lambda _gateway: None, throttle=False)

    async def _connect(self) -> Any:
        if self._gateway is not None:
            return self._gateway

        state = self._config.credential_state()
        if state == "missing":
            raise AuthRequired(
                f"no muse.ai credentials at {self._config.cookies_file}. "
                "Run `museai-acp login`.",
            )
        if state == "empty":
            raise AuthRequired(
                f"{self._config.cookies_file} is empty. Re-run `museai-acp login`.",
            )

        gateway = await self._run_blocking(self._connect_blocking)
        self._gateway = gateway
        return gateway

    def _connect_blocking(self) -> Any:
        muse_cli_cli, _ = self._ensure_imported()
        # muse-cli builds its own Gateway and WebSocket, so the only place a proxy
        # can be injected is curl_cffi itself. Without this, hosts that need a
        # proxy to reach meta.com infrastructure see login succeed (browsers and
        # Invoke-WebRequest honour the system proxy) while the gateway times out.
        proxy.install()
        try:
            cfg = muse_cli_cli.load_config()
            # Honour our own cookies path if the user pointed us elsewhere.
            cfg = dict(cfg)
            cfg["cookies_file"] = str(self._config.cookies_file)
            return muse_cli_cli.connect(cfg)
        except Exception as exc:
            raise _translate_exception(exc) from exc

    async def _run_blocking(self, fn: Callable[[], Any]) -> Any:
        """Run a blocking upstream call off the event loop."""
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, fn)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # 线程中的网关操作无法取消，必须等它结束才能释放请求锁。
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
                except Exception:  # noqa: BLE001
                    break
            with contextlib.suppress(Exception):
                future.result()
            raise

    async def _rpc(self, fn: Callable[[Any], Any], *, throttle: bool = True,
                   allow_reconnect: bool = True) -> Any:
        """串行执行一次网关交互，断线时最多重新连接并重试一次。"""
        async with self._request_lock:
            if self._closed:
                raise UpstreamError("transport is closed")
            for attempt in range(2):
                try:
                    if throttle:
                        await self._throttle()
                    gateway = await self._connect()
                    return await self._run_blocking(lambda current=gateway: fn(current))
                except Exception as exc:
                    translated = _translate_exception(exc)
                    if isinstance(translated, AuthRequired):
                        if translated is exc:
                            raise
                        raise translated from exc
                    disconnected = _is_disconnected(exc, self._gateway)
                    if disconnected:
                        await self._drop_gateway()
                    if not disconnected or not allow_reconnect or attempt:
                        if translated is exc:
                            raise
                        raise translated from exc
                    log.debug("gateway disconnected; reconnecting and retrying once: %s", exc)
        raise AssertionError("unreachable")

    async def _drop_gateway(self) -> None:
        """调用方持有请求锁时清空并关闭网关。"""
        gateway, self._gateway = self._gateway, None
        if gateway is not None:
            try:
                await self._run_blocking(gateway.close)
            except Exception as exc:  # noqa: BLE001
                log.debug("failed to close gateway: %s", exc)

    # -- throttling ---------------------------------------------------------

    async def _throttle(self) -> None:
        """Keep a minimum gap between upstream requests."""
        gap = max(0, self._config.min_interval_ms) / 1000.0
        if gap:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < gap:
                await asyncio.sleep(gap - elapsed)
        self._last_request_at = time.monotonic()

    # -- threads ------------------------------------------------------------

    async def create_thread(self, title: str) -> str:
        return await self._rpc(lambda gateway: self._create_thread_blocking(gateway, title))

    def _create_thread_blocking(self, gateway: Any, title: str) -> str:
        muse_cli_cli, _ = self._ensure_imported()
        try:
            result = muse_cli_cli.start_session(gateway, title=title)
        except Exception as exc:
            raise _translate_exception(exc) from exc
        session_id = result.get("session_id") or result.get("id")
        if not session_id:
            raise UpstreamError("muse.ai did not return a session id for the new thread")
        return str(session_id)

    async def close_thread(self, thread_id: str) -> bool:
        """Delete the temporary side chat this adapter created.

        Retries on the gateway's 409 "session has an active message": a scratch
        thread can still be finishing a reply when cleanup runs (image generation
        is slow), and the gateway refuses to delete a session mid-message. Without
        the retry the thread leaks into the user's conversation list, which is
        exactly what this pool exists to avoid.
        """
        if not thread_id:
            return False

        delays = (0.0, 1.5, 4.0)
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                await asyncio.sleep(delay)
            try:
                await self._rpc(lambda gateway: self._close_thread_blocking(gateway, thread_id))
                self._pending_sends.pop(thread_id, None)
                return True
            except Exception as exc:  # noqa: BLE001 - cleanup must never raise
                if _is_busy(exc) and attempt < len(delays):
                    log.info(
                        "side chat %s still busy (attempt %d/%d); retrying",
                        thread_id, attempt, len(delays),
                    )
                    continue
                log.warning("could not delete side chat %s: %s", thread_id, exc)
                return False
        return False

    def _close_thread_blocking(self, gateway: Any, thread_id: str) -> None:
        muse_cli_cli, _ = self._ensure_imported()
        # `session.delete` removes the thread; `archive` keeps it but hides it.
        # We created it purely as scratch, so deletion is the honest choice.
        muse_cli_cli.session_op(gateway, "delete", thread_id)

    # -- send / stream ------------------------------------------------------

    async def send(self, thread_id: str, text: str,
                   on_chunk: Callable[[ReplyChunk], None] | None = None,
                   cancel: asyncio.Event | None = None) -> SendResult:
        if cancel is not None and cancel.is_set():
            self._pending_sends.pop(thread_id, None)
            raise Cancelled()
        pending = self._pending_sends.get(thread_id)
        if pending is not None and pending.text != text:
            # 新用户消息不继承上一次已经耗尽重试的回复流。
            self._pending_sends.pop(thread_id, None)
            pending = None
        try:
            if pending is None:
                baseline = await self._rpc(
                    lambda gateway: self._baseline_blocking(gateway, thread_id),
                    throttle=False, allow_reconnect=False,
                )
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                await self._rpc(
                    lambda gateway: self._dispatch_blocking(gateway, thread_id, text),
                    allow_reconnect=False,
                )
                pending = _PendingSend(text=text, baseline=baseline)
                self._pending_sends[thread_id] = pending
            result = await self._poll_reply(
                self._gateway, thread_id, pending.baseline, on_chunk=on_chunk,
                cancel=cancel, pending=pending,
            )
        except (Cancelled, asyncio.CancelledError, AuthRequired):
            self._pending_sends.pop(thread_id, None)
            raise
        else:
            self._pending_sends.pop(thread_id, None)
            return result

    def _baseline_blocking(self, gateway: Any, thread_id: str) -> int:
        """Highest seq before we send, so we only look at the new reply."""
        try:
            history = gateway.call_json(
                "chat.history", body={"limit": 1, "session_id": thread_id}
            )
        except Exception as exc:
            raise _translate_exception(exc) from exc
        events = history.get("chat_events") or []
        return max((event.get("seq") or 0 for event in events), default=0)

    def _dispatch_blocking(self, gateway: Any, thread_id: str, text: str) -> None:
        """Kick off the turn.

        We mirror `muse-cli send`: open the chat.stream subscription (that is
        what actually makes the agent run), then read the reply from history.
        Threaded replies are not delivered as live events, and history is the
        only shape that carries the `reply_to_message_id` discriminator we need
        to tell a real reply from a proactive push.
        """
        muse_cli_cli, _ = self._ensure_imported()
        try:
            cfg = muse_cli_cli.load_config()
            params = {
                "items": [{"type": "text", "text": text}],
                "node_id": cfg.get("node_id") or "museai-acp",
                "capabilities": {},
                "session_id": thread_id,
            }
            gateway._open("chat.stream", body=params)
        except Exception as exc:
            raise _translate_exception(exc) from exc

    async def _poll_reply(self, gateway: Any, thread_id: str, baseline: int, *,
                          on_chunk: Callable[[ReplyChunk], None] | None,
                          cancel: asyncio.Event | None,
                          pending: _PendingSend | None = None) -> SendResult:
        del gateway  # 每次 RPC 使用当前网关，允许轮询中重连。
        deadline = time.monotonic() + self._config.reply_poll_timeout_sec
        first_deadline = time.monotonic() + self._config.first_token_timeout_sec
        pending = pending or _PendingSend(text="", baseline=baseline)
        emitted_text = pending.emitted_text
        last_text = pending.last_text
        saw_any = pending.saw_any
        commentaries: dict[int, str] = dict(pending.commentaries)
        commentary_changed_at = time.monotonic()

        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise Cancelled("prompt cancelled while waiting for the muse.ai reply")

            events = await self._rpc(
                lambda current: self._history_blocking(current, thread_id), throttle=False,
                allow_reconnect=False,
            )
            final_text, draft_text, new_commentary = _pick_reply(events, baseline)
            changed = False
            for seq, text in new_commentary:
                if commentaries.get(seq) != text:
                    commentaries[seq] = text
                    changed = True
            if changed:
                # The execution is alive and still working; keep waiting for the reply.
                commentary_changed_at = time.monotonic()
                pending.commentaries = dict(commentaries)
                saw_any = True
                pending.saw_any = True
            if (final_text is None and not draft_text and commentaries
                    and time.monotonic() - commentary_changed_at
                    >= self._config.commentary_grace_sec):
                # Only commentary and then silence: accept it rather than hang.
                log.info("session %s: no reply after commentary; using it as the reply", thread_id)
                final_text = ""
            if final_text is not None and commentaries:
                # Commentary can carry the <muse_tool> tags while the final message
                # only says "sent"; the reply is all of them together.
                final_text = _merge_reply(
                    [commentaries[seq] for seq in sorted(commentaries)], final_text,
                )

            if draft_text and final_text is None:
                saw_any = True
                last_text = draft_text
                pending.saw_any = True
                pending.last_text = draft_text
                if draft_text.startswith(emitted_text):
                    delta = draft_text[len(emitted_text):]
                    if delta and on_chunk is not None:
                        on_chunk(ReplyChunk(delta, final=False))
                        emitted_text = draft_text
                        pending.emitted_text = draft_text
                else:
                    log.debug("session %s draft prefix rewritten; skipping delta chunk", thread_id)

            if final_text is not None:
                rewritten = not final_text.startswith(emitted_text)
                if rewritten:
                    log.warning(
                        "session %s final reply diverged from streamed draft; "
                        "suppressing duplicate append", thread_id,
                    )
                elif on_chunk is not None:
                    remainder = final_text[len(emitted_text):]
                    if remainder:
                        on_chunk(ReplyChunk(remainder, final=True))
                return SendResult(text=final_text, thread_id=thread_id, rewritten=rewritten)

            if not saw_any and time.monotonic() > first_deadline:
                raise UpstreamError(
                    "muse.ai accepted the message but produced no reply within "
                    f"{int(self._config.first_token_timeout_sec)}s. The thread may be "
                    "cold or the upstream agent may be busy; try again.",
                    retryable=True,
                )

            interval = self._config.reply_poll_interval_sec or _POLL_SECONDS
            if cancel is None:
                await asyncio.sleep(interval)
            else:
                try:
                    await asyncio.wait_for(cancel.wait(), timeout=interval)
                except TimeoutError:
                    pass
                else:
                    raise Cancelled("prompt cancelled while waiting for the muse.ai reply")

        if last_text:
            return SendResult(text=last_text, thread_id=thread_id, partial=True)
        raise UpstreamError(
            f"no assistant reply from muse.ai within "
            f"{int(self._config.reply_poll_timeout_sec)}s",
            retryable=True,
        )

    def _history_blocking(self, gateway: Any, thread_id: str) -> list[dict]:
        try:
            payload = gateway.call_json(
                "chat.history", body={"limit": 20, "session_id": thread_id}
            )
        except Exception as exc:
            raise _translate_exception(exc) from exc
        events = payload.get("chat_events") or []
        return sorted(events, key=lambda event: event.get("seq") or 0)

    # -- status -------------------------------------------------------------

    async def status(self) -> TransportStatus:
        state = self._config.credential_state()
        if state != "present":
            return TransportStatus(authenticated=False, detail=f"credentials {state}")
        try:
            info = await self._rpc(self._status_blocking)
            return TransportStatus(
                authenticated=True,
                detail="muse.ai gateway reachable",
                vm_id=info.get("vm_id"),
                sessions=info.get("sessions"),
                identity=info.get("identity"),
            )
        except AuthRequired as exc:
            return TransportStatus(authenticated=False, detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            return TransportStatus(authenticated=False, detail=f"{type(exc).__name__}: {exc}")

    def _status_blocking(self, gateway: Any) -> dict[str, Any]:
        sessions = gateway.call_json("sessions.list")
        identity = gateway.call_json("identity")
        return {
            "vm_id": getattr(gateway, "vm_id", None),
            "sessions": len(sessions.get("sessions", [])),
            "identity": _short_identity(identity),
        }

    async def list_scratch_threads(self) -> list[dict[str, Any]]:
        """严格过滤临时侧会话，并统一标识和时间戳类型。"""
        payload = await self._rpc(lambda gateway: gateway.call_json("sessions.list"))
        result = []
        for item in payload.get("sessions", []):
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "")
            sid = item.get("session_id")
            if sid is None or sid == "":
                sid = item.get("id")
            if (item.get("is_thread") is not True or item.get("is_primary") is True
                    or not title.startswith("museai-acp ") or sid is None or sid == ""):
                continue
            result.append({
                "session_id": str(sid), "title": title,
                "created_at_ms": _int_or_none(item.get("created_at_ms")),
                "updated_at_ms": _int_or_none(item.get("updated_at_ms")),
                "status": str(item["status"]) if item.get("status") is not None else None,
            })
        return result

    # -- teardown -----------------------------------------------------------

    async def aclose(self) -> None:
        async with self._request_lock:
            if self._closed:
                return
            self._closed = True
            self._pending_sends.clear()
            await self._drop_gateway()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_disconnected(exc: BaseException, gateway: Any = None) -> bool:
    """沿转换异常链识别断线，排除超时、认证错误与 4xx 拒绝。"""
    chain = []
    seen = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    for error in chain:
        status = getattr(error, "status", None)
        if isinstance(error, AuthRequired) or (
            isinstance(status, int) and 400 <= status < 500
        ):
            return False
    if gateway is not None and (
        getattr(gateway, "closed", None) is True
        or getattr(gateway, "_closed", None) is True
        or getattr(getattr(gateway, "ws", None), "closed", None) is True
    ):
        return True
    # curl_cffi raises a plain CurlError (not an OSError) for transport failures,
    # e.g. "Failed to WS_SEND, curl: (43) Send failure: Connection was aborted".
    # Its WebSocket path does not always report a meaningful code, so match the
    # code when it is a known network failure and fall back to the message.
    if any(_is_curl_network_error(error) for error in chain):
        return True
    if any(isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower()
           for error in chain):
        return False
    return any(
        isinstance(error, (OSError, EOFError, ConnectionError))
        or "websocket" in type(error).__name__.lower()
        or any(word in str(error).lower() for word in _DISCONNECT_WORDS)
        for error in chain
    )


# curl error codes that mean the connection itself failed and a fresh connection
# may succeed: resolve/connect failures, TLS handshake, empty reply, send/recv
# failures and transfer timeouts.
_CURL_NETWORK_CODES = frozenset({6, 7, 28, 35, 52, 55, 56})
_DISCONNECT_WORDS = (
    "websocket", "socket closed", "connection closed", "connection reset",
    "connection lost", "disconnected", "gateway is closed", "gateway closed", "stream reset",
    "connection was aborted", "connection aborted", "connection refused", "broken pipe",
    "send failure", "recv failure", "failure when receiving data",
    "failed to ws_send", "failed to ws_recv", "empty reply from server",
    "network is unreachable", "ssl_read", "ssl_write",
)


def _is_curl_network_error(error: BaseException) -> bool:
    if "curl" not in type(error).__name__.lower():
        return False
    code = getattr(error, "code", None)
    try:
        if code is not None and int(code) in _CURL_NETWORK_CODES:
            return True
    except (TypeError, ValueError):
        pass
    message = str(error).lower()
    return any(word in message for word in _DISCONNECT_WORDS)


def _pick_reply(events: list[dict], baseline: int
                ) -> tuple[str | None, str, list[tuple[int, str]]]:
    """Return (final_text_or_None, latest_draft_text, [(seq, commentary_text), ...]).

    Mirrors ``muse_cli.cli.is_reply``: a genuine reply is a ``message.assistant``
    event newer than the baseline, with no ``reply_to_message_id`` (proactive
    pushes are self-referential), and carrying a ``status`` once finished.

    muse.ai may also publish interim *commentary* messages (``metadata.message_kind``
    or ``metadata.recipient`` == ``"commentary"``) while the same execution keeps
    working; they arrive with ``status: completed`` but are not the end of the
    reply. Treating them as final made the adapter stop early and inject
    continuation prompts into a still-running execution, so they never end the
    turn; but they may carry the ``<muse_tool>`` tags themselves, so they are
    returned to be merged into the reply.
    """
    final_text: str | None = None
    draft = ""
    commentary: list[tuple[int, str]] = []

    for event in events:
        if (event.get("seq") or 0) <= baseline:
            continue
        if event.get("event_name") != "message.assistant":
            continue
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if event.get("reply_to_message_id") or payload.get("reply_to_message_id"):
            continue
        text = payload.get("display_text") or payload.get("content") or ""
        if not text:
            continue
        if _is_commentary(payload):
            commentary.append((event.get("seq") or 0, text))
            continue
        if payload.get("status"):
            final_text = text
        else:
            draft = text

    return final_text, draft, commentary


def _merge_reply(commentaries: list[str], final_text: str) -> str:
    """Join commentary and the final message, dropping repeats and restatements."""
    parts = [text.strip() for text in [*commentaries, final_text] if text.strip()]
    kept: list[str] = []
    for index, text in enumerate(parts):
        later = parts[index + 1:]
        if any(other.startswith(text) for other in later):
            continue  # restated (usually extended) by a later message
        if text in kept:
            continue
        kept.append(text)
    return "\n\n".join(kept)


def _is_commentary(payload: dict) -> bool:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    return "commentary" in (metadata.get("message_kind"), metadata.get("recipient"))


def _short_identity(identity: Any) -> str | None:
    """Reduce the identity payload to something safe to print."""
    if not isinstance(identity, dict):
        return None
    for key in ("username", "handle", "name", "display_name", "email"):
        value = identity.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _is_busy(exc: BaseException) -> bool:
    """True when the gateway refused because the session is mid-message.

    The gateway answers 409 with ``{"code":"conflict","message":"session has an
    active message and cannot be deleted"}``. That is transient: the reply finishes
    and the delete then succeeds, so the caller should retry rather than give up
    and leak the thread.
    """
    status = getattr(exc, "status", None)
    if status == 409:
        return True
    text = str(exc).lower()
    return "409" in text or "active message" in text or "conflict" in text


def _translate_exception(exc: BaseException) -> UpstreamError:
    """Map a muse-cli exception onto our error taxonomy."""
    if isinstance(exc, UpstreamError):
        return exc

    muse_cli = _try_import_muse_cli()
    if muse_cli is not None:
        _, gateway_module = muse_cli
        auth_error = getattr(gateway_module, "AuthError", None)
        gateway_error = getattr(gateway_module, "GatewayError", None)

        if auth_error is not None and isinstance(exc, auth_error):
            return AuthRequired(f"muse.ai rejected the session: {exc}")

        if gateway_error is not None and isinstance(exc, gateway_error):
            status = getattr(exc, "status", None)
            if status in (401, 403):
                return AuthRequired(
                    f"muse.ai returned {status} for the stored session; the cookie has expired"
                )
            retryable = isinstance(status, int) and status >= 500
            return UpstreamError(f"muse.ai gateway error {status}: {exc}",
                                 retryable=retryable)

    if isinstance(exc, TimeoutError):
        return UpstreamError(f"muse.ai request timed out: {exc}", retryable=True)

    if _is_disconnected(exc):
        return UpstreamError(f"muse.ai connection interrupted: {exc}", retryable=True)

    return UpstreamError(f"{type(exc).__name__}: {exc}")


def _try_import_muse_cli() -> tuple[Any, Any] | None:
    try:
        from muse_cli import cli as cli_module
        from muse_cli import gateway as gateway_module
    except ImportError:
        return None
    return cli_module, gateway_module


def build_transport(config: Config) -> Upstream:
    """Factory honouring ``--mock`` / ``MUSEAI_MOCK``."""
    if config.mock:
        from .mock_gateway import MockUpstream

        return MockUpstream(config)
    return MuseCliTransport(config)

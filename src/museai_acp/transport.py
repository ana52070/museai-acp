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
  * transient network hiccup -> exactly one backoff retry, never a loop;
  * everything else -> :class:`UpstreamError` with the upstream message.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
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
            "Run `museai-acp login` (which wraps `muse-cli auth export`) and retry."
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
        # One logical upstream request at a time: a personal account must never
        # look like a scraper, and the Noise transport misroutes concurrent
        # logical users.
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0
        self._closed = False
        self._muse_cli: Any = None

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
        await self._connect()

    async def _connect(self) -> Any:
        if self._gateway is not None:
            return self._gateway

        state = self._config.credential_state()
        if state == "missing":
            raise AuthRequired(
                f"no muse.ai credentials at {self._config.cookies_file}. "
                "Log in at https://muse.ai/, then run `muse-cli auth export` "
                "(or `museai-acp login`).",
            )
        if state == "empty":
            raise AuthRequired(
                f"{self._config.cookies_file} is empty. Re-run `muse-cli auth export`.",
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
        return await loop.run_in_executor(None, fn)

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
        async with self._request_lock:
            await self._throttle()
            gateway = await self._connect()
            return await self._run_blocking(lambda: self._create_thread_blocking(gateway, title))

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
                async with self._request_lock:
                    await self._throttle()
                    gateway = self._gateway
                    if gateway is None:
                        return False
                    await self._run_blocking(
                        lambda gw=gateway: self._close_thread_blocking(gw, thread_id)
                    )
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
        async with self._request_lock:
            await self._throttle()
            gateway = await self._connect()
            baseline = await self._run_blocking(
                lambda: self._baseline_blocking(gateway, thread_id)
            )
            await self._run_blocking(
                lambda: self._dispatch_blocking(gateway, thread_id, text)
            )
            return await self._poll_reply(
                gateway, thread_id, baseline, on_chunk=on_chunk, cancel=cancel
            )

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
                          cancel: asyncio.Event | None) -> SendResult:
        deadline = time.monotonic() + self._config.reply_poll_timeout_sec
        first_deadline = time.monotonic() + self._config.first_token_timeout_sec
        last_text = ""
        saw_any = False
        transient_failures = 0

        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise Cancelled("prompt cancelled while waiting for the muse.ai reply")

            try:
                events = await self._run_blocking(
                    lambda: self._history_blocking(gateway, thread_id)
                )
            except AuthRequired:
                raise
            except UpstreamError as exc:
                # One retry for a hiccup; more than that is not worth quota risk.
                transient_failures += 1
                if transient_failures > 1:
                    raise
                log.debug("transient history poll failure (%s); retrying once", exc)
                await asyncio.sleep(min(2.0, self._config.reply_poll_interval_sec * 2))
                continue
            transient_failures = 0

            final_text, draft_text = _pick_reply(events, baseline)

            if draft_text and draft_text != last_text and final_text is None:
                saw_any = True
                delta = draft_text[len(last_text) :] if draft_text.startswith(last_text) else ""
                last_text = draft_text
                if on_chunk is not None:
                    if delta:
                        on_chunk(ReplyChunk(delta, final=False))
                    else:
                        # The model rewrote earlier text; let the client resync.
                        on_chunk(ReplyChunk(draft_text, final=False))

            if final_text is not None:
                saw_any = True
                if on_chunk is not None:
                    # Emit any text not already streamed as one final chunk.
                    remainder = final_text[len(last_text) :] if final_text.startswith(last_text) else final_text
                    if remainder:
                        on_chunk(ReplyChunk(remainder, final=True))
                return SendResult(text=final_text, thread_id=thread_id)

            if not saw_any and time.monotonic() > first_deadline:
                raise UpstreamError(
                    "muse.ai accepted the message but produced no reply within "
                    f"{int(self._config.first_token_timeout_sec)}s. The thread may be "
                    "cold or the upstream agent may be busy; try again.",
                    retryable=True,
                )

            await asyncio.sleep(self._config.reply_poll_interval_sec or _POLL_SECONDS)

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
            async with self._request_lock:
                gateway = await self._connect()
                info = await self._run_blocking(
                    lambda: self._status_blocking(gateway)
                )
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

    # -- teardown -----------------------------------------------------------

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        gateway, self._gateway = self._gateway, None
        if gateway is None:
            return
        try:
            await self._run_blocking(gateway.close)
        except Exception as exc:  # noqa: BLE001
            log.debug("gateway close raised: %s", exc)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _pick_reply(events: list[dict], baseline: int) -> tuple[str | None, str]:
    """Return (final_text_or_None, latest_draft_text).

    Mirrors ``muse_cli.cli.is_reply``: a genuine reply is a ``message.assistant``
    event newer than the baseline, with no ``reply_to_message_id`` (proactive
    pushes are self-referential), and carrying a ``status`` once finished.
    """
    final_text: str | None = None
    draft = ""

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
        if payload.get("status"):
            final_text = text
        else:
            draft = text

    return final_text, draft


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

"""ACP v1 server for museai-acp.

Implements the agent side of the Agent Client Protocol over stdio, using the
official ``agent-client-protocol`` SDK for transport and framing, and adding:

  * session lifecycle mapped onto warm-pooled muse.ai threads;
  * two modes (``local_coding`` / ``cloud_muse``) and three approval policies;
  * the upstream-stream <-> local-tool loop, with per-turn tool budget;
  * cancellation that unwinds both the upstream poll and any child process;
  * slash commands surfaced as ``available_commands_update``.

stdout purity is the SDK's job: it owns the JSON-RPC writer. Every log line in
this package goes to stderr, so the client's stdout stays parseable.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import platform
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

import acp
from acp import RequestError
from acp.interfaces import Agent, Client

from . import __version__
from .background import BackgroundManager
from .compaction import (
    HISTORY_LIMIT,
    MAX_COMPACTIONS_PER_TURN,
    MIN_SUMMARY_CHARS,
    clamp_utf8,
    clean_summary,
    fallback_summary,
    fit_results_to_bytes,
    handoff_message,
    restored_summary,
    truncate_tool_result,
)
from .config import Config
from .mcp_hub import McpHub
from .parser import TextEvent, ToolCall, ToolCallParser, ToolParseError, parse_all
from .project_context import (
    Instruction,
    bounded_text,
    client_instructions,
    collect_instructions,
    flatten_prompt,
    render_instructions,
)
from .prompts import (
    APPROVAL_ASK_DESCRIPTION,
    APPROVAL_AUTO_DESCRIPTION,
    APPROVAL_READ_ONLY_DESCRIPTION,
    CLOUD_MUSE_MODE_DESCRIPTION,
    LOCAL_CODING_MODE_DESCRIPTION,
    auto_nudge_message,
    budget_wrapup_message,
    build_mode_transition_prompt,
    build_system_prompt,
    completion_probe_message,
    continuation_message,
    handoff_summary_request,
    loop_breaker_note,
    progress_notice,
    remaining_plan,
    tool_result_message,
)
from .security import (
    ApprovalMode,
    SandboxError,
    command_head,
    describe_denial,
    global_env_mutation_reason,
    resolve_in_workspace,
    should_auto_approve,
)
from .session_store import SessionStore, trim_transcript
from .thread_pool import WarmThreadPool
from .tools import TOOL_NAMES, ToolResult, dispatch_tool
from .transport import AuthRequired, Cancelled, ReplyChunk, Upstream, UpstreamError
from .web import inspect_url, normalize_host, private_address_reason, web_fetch

log = logging.getLogger("museai_acp.server")

MODE_LOCAL = "local_coding"
MODE_CLOUD = "cloud_muse"
MODES = (MODE_LOCAL, MODE_CLOUD)

CONFIG_APPROVAL = "approval_mode"

SLASH_COMMANDS = [
    ("shells", "List background shells with command, status, and duration"),
    ("memory", "List loaded project instructions; /memory reload to refresh"),
    ("sessions", "List recently saved sessions for this directory"),
    ("mode", "Switch mode: /mode local_coding | cloud_muse"),
    ("status", "Show mode, approval policy, warm pool and login state"),
    ("compact", "Compact context now, keeping a handoff summary on a fresh thread"),
    ("clear", "Clear context and plan and switch to a fresh thread"),
    ("clear-pool", "Delete warm threads and rebuild the pool"),
    ("help", "List available slash commands"),
]

# --------------------------------------------------------------------------- #
# session state
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Session:
    """One ACP session, backed by one muse.ai thread."""

    session_id: str
    cwd: str
    thread_id: str
    mode: str = MODE_LOCAL
    approval: ApprovalMode = ApprovalMode.ASK
    created_at: float = 0.0
    warm: bool = False
    applied_mode: str | None = None
    applied_approval: ApprovalMode | None = None
    sent_local_prompt: bool = False
    mcp_hub: McpHub | None = None

    # upstream conversation history: roles are "user" / "assistant"
    history: list[dict] = field(default_factory=list)
    thread_chars: int = 0
    compactions: int = 0
    turn_compactions: int = 0
    context_handoff: str = ""
    first_user_request: str = ""
    latest_user_request: str = ""
    touched_files: set[str] = field(default_factory=set)
    read_files: set[str] = field(default_factory=set)
    background_shells: BackgroundManager = field(init=False)
    recent_calls: list[str] = field(default_factory=list)
    instructions: list[Instruction] = field(default_factory=list)
    client_instructions: str = ""
    client_session_ref: str = ""
    transcript: list[dict] = field(default_factory=list)
    turn_visible: str = ""
    summary: str = ""
    updated_at: float = 0.0
    title: str = ""

    plan: list[dict[str, str]] = field(default_factory=list)
    task_done_attempts: int = 0
    task_completed: bool = False

    # per-turn state
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    busy: bool = False
    tool_steps: int = 0
    tool_rounds: int = 0
    tool_executions: int = 0
    last_failed_tool_key: tuple[str, str] | None = None
    repeated_tool_failures: int = 0

    # tools the user chose "allow always" for, within this session
    trusted: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.background_shells = BackgroundManager(self.cwd)

    def reset_turn(self) -> None:
        self.cancel = asyncio.Event()
        self.busy = False
        self.task_done_attempts = 0
        self.task_completed = False
        self.tool_steps = 0
        self.tool_rounds = 0
        self.tool_executions = 0
        self.turn_compactions = 0
        self.last_failed_tool_key = None
        self.repeated_tool_failures = 0
        self.turn_visible = ""


def _now() -> float:
    import time

    return time.time()


# --------------------------------------------------------------------------- #
# the agent
# --------------------------------------------------------------------------- #


class MuseAIAgent(Agent):
    """ACP agent implementation."""

    def __init__(self, config: Config, upstream: Upstream,
                 pool: WarmThreadPool | None = None) -> None:
        self._config = config
        self._upstream = upstream
        self._pool = pool
        self._conn: Client | None = None
        self._sessions: dict[str, Session] = {}
        self._owned_threads: set[str] = set()
        self._closed = False
        self._background: set[asyncio.Task] = set()
        self._store = SessionStore(config.state_dir, enabled=config.persist_sessions)
        self._store.prune()

    # -- plumbing -----------------------------------------------------------

    def on_connect(self, conn: Client) -> None:
        self._conn = conn
        log.info("client connected")

    def _require_conn(self) -> Client:
        if self._conn is None:
            raise RequestError.internal_error({"detail": "no client connection"})
        return self._conn

    def _spawn(self, coro, *, name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _update(self, session_id: str, update) -> None:
        """Push a session/update notification, swallowing teardown races."""
        try:
            await self._require_conn().session_update(session_id=session_id, update=update)
        except Exception as exc:  # noqa: BLE001 - the client may be gone
            log.debug("session_update failed for %s: %s", session_id, exc)

    async def _chunk(self, session_id: str, text: str) -> None:
        if not text:
            return
        session = self._sessions.get(session_id)
        if session is not None and session.busy:
            session.turn_visible = bounded_text(session.turn_visible + text, 8192)
        await self._update(
            session_id,
            acp.schema.AgentMessageChunk(
                content=acp.schema.TextContentBlock(type="text", text=text)
            ),
        )

    # -- capabilities -------------------------------------------------------

    def _config_options(self, approval: ApprovalMode) -> list:
        return [
            acp.schema.SessionConfigOptionSelect(
                id=CONFIG_APPROVAL,
                name="Approval",
                type="select",
                description="How privileged operations are approved.",
                current_value=approval.value,
                options=[
                    acp.schema.SessionConfigSelectOption(
                        value=ApprovalMode.ASK.value,
                        name="Ask",
                        description=APPROVAL_ASK_DESCRIPTION,
                    ),
                    acp.schema.SessionConfigSelectOption(
                        value=ApprovalMode.READ_ONLY.value,
                        name="Read only",
                        description=APPROVAL_READ_ONLY_DESCRIPTION,
                    ),
                    acp.schema.SessionConfigSelectOption(
                        value=ApprovalMode.AUTO.value,
                        name="Auto",
                        description=APPROVAL_AUTO_DESCRIPTION,
                    ),
                ],
            )
        ]

    def _mode_state(self, mode: str) -> acp.schema.SessionModeState:
        return acp.schema.SessionModeState(
            current_mode_id=mode,
            available_modes=[
                acp.schema.SessionMode(
                    id=MODE_LOCAL,
                    name="Local coding",
                    description=LOCAL_CODING_MODE_DESCRIPTION,
                ),
                acp.schema.SessionMode(
                    id=MODE_CLOUD,
                    name="Cloud Muse",
                    description=CLOUD_MUSE_MODE_DESCRIPTION,
                ),
            ],
        )

    # -- initialize ---------------------------------------------------------

    async def initialize(self, protocol_version: int,
                         client_capabilities=None, client_info=None,
                         **kwargs) -> acp.InitializeResponse:
        log.info(
            "initialize: client protocol=%s client=%s",
            protocol_version,
            getattr(client_info, "name", None) if client_info else None,
        )
        return acp.InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_capabilities=acp.schema.AgentCapabilities(
                load_session=self._store.enabled,
                mcp_capabilities=acp.schema.McpCapabilities(http=True, sse=True),
                session_capabilities=acp.schema.SessionCapabilities(
                    close=acp.schema.SessionCloseCapabilities(),
                    list=acp.schema.SessionListCapabilities() if self._store.enabled else None,
                    system_prompt=acp.schema.SessionSystemPromptCapabilities(),
                ),
                prompt_capabilities=acp.schema.PromptCapabilities(
                    image=False, audio=False, embedded_context=True
                ),
            ),
            agent_info=acp.schema.Implementation(
                name="museai-acp",
                title="museai-acp (muse.ai ACP adapter)",
                version=__version__,
            ),
            auth_methods=[
                acp.schema.AuthMethodAgent(
                    id="muse-cli",
                    name="muse-cli login",
                    description=(
                        "Reuse the login state from `muse-cli`. Run "
                        "`museai-acp login` in a terminal first."
                    ),
                )
            ],
        )

    async def authenticate(self, method_id: str, **kwargs):
        status = await self._upstream.status()
        if status.authenticated:
            return acp.AuthenticateResponse()
        raise RequestError.auth_required(
            {"detail": status.detail, "hint": "run `museai-acp login`"}
        )

    async def auth_status(self, **kwargs):
        status = await self._upstream.status()
        return acp.schema.AuthStatusResponse(
            state="authenticated" if status.authenticated else "unauthenticated"
        )

    # -- session lifecycle --------------------------------------------------

    def _validate_cwd(self, cwd: str) -> str:
        if not cwd:
            raise RequestError.invalid_params({"detail": "cwd is required"})

        resolved_cwd = os.path.realpath(cwd)
        if not os.path.isabs(cwd):
            raise RequestError.invalid_params(
                {"detail": f"cwd must be an absolute path, got {cwd!r}"}
            )
        if not os.path.isdir(resolved_cwd):
            raise RequestError.invalid_params(
                {"detail": f"cwd is not a directory: {resolved_cwd}"}
            )
        return resolved_cwd

    def _client_instructions(self, prompt) -> str:
        try:
            return client_instructions(prompt)
        except ValueError as exc:
            raise RequestError.invalid_params({"detail": str(exc)}) from exc

    async def new_session(self, cwd: str, mcp_servers=None,
                          system_prompt=None, **kwargs) -> acp.NewSessionResponse:
        resolved_cwd = self._validate_cwd(cwd)
        client_text = self._client_instructions(system_prompt)
        raw_meta = _extract_request_meta(kwargs)
        if raw_meta:
            log.debug("session/new metadata: %s", _format_meta_for_log(raw_meta))
        client_ref = _find_client_session_ref(raw_meta)

        mode = self._config.default_mode if self._config.default_mode in MODES else MODE_LOCAL
        approval = ApprovalMode.parse(self._config.default_approval_mode)

        thread_id, warm = await self._acquire_thread()

        session_id = f"sess-{uuid.uuid4().hex[:16]}"
        session = Session(
            session_id=session_id,
            cwd=resolved_cwd,
            thread_id=thread_id,
            mode=mode,
            approval=approval,
            created_at=_now(),
            warm=warm,
            client_instructions=client_text,
            client_session_ref=client_ref,
        )
        await self._open_session(session, mcp_servers)
        self._save_session(session)
        return acp.NewSessionResponse(
            session_id=session_id,
            modes=self._mode_state(mode),
            config_options=self._config_options(approval),
        )

    async def _open_session(self, session: Session, mcp_servers) -> None:
        session_id = session.session_id
        session.instructions = collect_instructions(
            session.cwd, enabled=self._config.project_instructions)
        session.mcp_hub = McpHub(
            cwd=session.cwd,
            connect_timeout=self._config.mcp_connect_timeout_sec,
            output_limit=self._config.shell_output_limit,
        )
        self._owned_threads.add(session.thread_id)
        try:
            await session.mcp_hub.connect(mcp_servers or [])
        except BaseException:
            await session.mcp_hub.aclose()
            await self._cleanup_thread(session)
            raise
        self._sessions[session_id] = session
        log.info(
            "session/new id=%s mode=%s approval=%s cwd=%s thread=%s warm=%s",
            session_id, session.mode, session.approval.value, session.cwd,
            session.thread_id, session.warm,
        )

        # Push slash commands so the client can show them.
        self._spawn(
            self._update(
                session_id,
                acp.schema.AvailableCommandsUpdate(
                    available_commands=[
                        acp.schema.AvailableCommand(name=name, description=description)
                        for name, description in SLASH_COMMANDS
                    ]
                ),
            ),
            name="commands-update",
        )

    def _save_session(self, session: Session) -> None:
        session.updated_at = _now()
        self._store.save({
            "session_id": session.session_id, "cwd": session.cwd,
            "title": session.title, "created_at": session.created_at,
            "updated_at": session.updated_at, "mode": session.mode,
            "approval": session.approval.value, "plan": session.plan,
            "touched_files": sorted(session.touched_files),
            "first_user_request": session.first_user_request,
            "latest_user_request": session.latest_user_request,
            "recent_calls": session.recent_calls, "summary": session.summary,
            "client_instructions": session.client_instructions,
            "client_session_ref": session.client_session_ref,
            "transcript": session.transcript,
        })

    async def list_sessions(self, cwd: str | None = None, cursor: str | None = None,
                            **kwargs):
        if not self._store.enabled:
            raise RequestError.invalid_params({"detail": "session persistence is disabled"})
        try:
            offset = int(cursor) if cursor is not None else 0
            if offset < 0:
                raise ValueError()
        except (ValueError, TypeError) as exc:
            raise RequestError.invalid_params({"detail": "invalid session cursor"}) from exc
        records = self._store.list(cwd)
        return acp.schema.ListSessionsResponse(
            sessions=[acp.schema.SessionInfo(
                session_id=r["session_id"], cwd=r["cwd"], title=r.get("title") or None,
                updated_at=datetime.fromtimestamp(r["updated_at"], UTC).isoformat(),
            ) for r in records[offset:offset + 50]],
            next_cursor=str(offset + 50) if offset + 50 < len(records) else None,
        )

    async def load_session(self, cwd: str, session_id: str, mcp_servers=None,
                           system_prompt=None, **kwargs):
        if not self._store.enabled:
            raise RequestError.invalid_params({"detail": "session persistence is disabled"})
        resolved_cwd = self._validate_cwd(cwd)
        client_text = self._client_instructions(system_prompt)
        raw_meta = _extract_request_meta(kwargs)
        if raw_meta:
            log.debug("session/load metadata: %s", _format_meta_for_log(raw_meta))
        client_ref = _find_client_session_ref(raw_meta)
        session = self._sessions.get(session_id)
        approval_reset = False
        if session is not None and session.busy:
            raise RequestError.invalid_params({"detail": "session is busy"})
        if session is None:
            record = self._store.load(session_id)
            if record is None:
                raise RequestError.invalid_params({"detail": f"unknown session {session_id}"})
            if os.path.normcase(record["cwd"]) != os.path.normcase(resolved_cwd):
                log.warning("session %s cwd changed: %s -> %s", session_id,
                            record["cwd"], resolved_cwd)
            thread_id, warm = await self._acquire_thread()
            stored_ref = record.get("client_session_ref", "")
            session = Session(
                session_id=session_id, cwd=resolved_cwd, thread_id=thread_id, warm=warm,
                mode=record.get("mode") if record.get("mode") in MODES else MODE_LOCAL,
                approval=ApprovalMode.parse(record.get("approval", "ask")),
                created_at=record["created_at"], updated_at=record["updated_at"],
                title=record.get("title", ""), plan=record.get("plan", []),
                touched_files=set(record.get("touched_files", [])),
                first_user_request=record.get("first_user_request", ""),
                latest_user_request=record.get("latest_user_request", ""),
                recent_calls=record.get("recent_calls", []), summary=record.get("summary", ""),
                transcript=record.get("transcript", []),
                client_instructions=client_text if system_prompt is not None
                else record.get("client_instructions", ""),
                client_session_ref=client_ref or (stored_ref if isinstance(stored_ref, str) else ""),
            )
            default_approval = ApprovalMode.parse(self._config.default_approval_mode)
            if session.approval is ApprovalMode.AUTO and default_approval is not ApprovalMode.AUTO:
                session.approval = default_approval
                approval_reset = True
            session.context_handoff = handoff_message(restored_summary(
                session.summary, session.transcript, session.first_user_request,
                session.latest_user_request, session.plan, session.touched_files,
                session.recent_calls), session.plan)
            await self._open_session(session, mcp_servers)
        else:
            await asyncio.to_thread(session.background_shells.close)
            session.background_shells = BackgroundManager(resolved_cwd)
            session.read_files.clear()
            session.trusted.clear()
            if os.path.normcase(session.cwd) != os.path.normcase(resolved_cwd):
                log.warning("session %s cwd changed: %s -> %s", session_id,
                            session.cwd, resolved_cwd)
                if session.mcp_hub is not None:
                    await session.mcp_hub.aclose()
                session.cwd = resolved_cwd
                await self._open_session(session, mcp_servers)
            if system_prompt is not None:
                session.client_instructions = client_text
            if client_ref:
                session.client_session_ref = client_ref
            session.instructions = collect_instructions(
                session.cwd, enabled=self._config.project_instructions)
            session.applied_mode = None
        # 回放直接使用 update，避免重复加入 transcript。
        for entry in session.transcript:
            chunk = (acp.schema.UserMessageChunk if entry["role"] == "user"
                     else acp.schema.AgentMessageChunk)
            await self._update(session_id, chunk(content=acp.schema.TextContentBlock(
                type="text", text=entry["text"])))
        if session.plan:
            await self._update(session_id, self._plan_update(session))
        if approval_reset:
            await self._chunk(session_id, "恢复会话时，审批模式已重置为配置默认值 "
                              f"`{session.approval.value}`。可在客户端审批设置中重新选择 `auto`。")
        self._save_session(session)
        return acp.schema.LoadSessionResponse(
            modes=self._mode_state(session.mode), config_options=self._config_options(session.approval))

    def _plan_update(self, session: Session):
        return acp.schema.AgentPlanUpdate(entries=[
            acp.schema.PlanEntry(content=item["text"], priority="medium",
                                 status="completed" if item["status"] == "done" else item["status"])
            for item in session.plan
        ])

    async def _acquire_thread(self) -> tuple[str, bool]:
        """Take a warm thread when available, else create one now."""
        if self._pool is not None:
            pooled = await self._pool.acquire()
            if pooled is not None:
                return pooled.thread_id, True

        try:
            thread_id = await self._upstream.create_thread(
                f"museai-acp {_short_time()}"
            )
        except AuthRequired as exc:
            raise RequestError.auth_required(
                {"detail": str(exc), "hint": exc.hint}
            ) from exc
        except UpstreamError as exc:
            raise RequestError.internal_error({"detail": str(exc)}) from exc

        if self._pool is not None:
            self._pool.register_external(thread_id)
        return thread_id, False

    async def close_session(self, session_id: str, **kwargs):
        session = self._sessions.pop(session_id, None)
        if session is None:
            return

        session.cancel.set()
        await asyncio.to_thread(session.background_shells.close)
        self._save_session(session)
        if session.mcp_hub is not None:
            await session.mcp_hub.aclose()
        log.info("session/close id=%s thread=%s", session_id, session.thread_id)

        # Delete the scratch thread in the background: the client should not
        # wait on an upstream round trip just to close a session.
        self._spawn(self._cleanup_thread(session.thread_id), name=f"cleanup-{session_id}")
        return

    async def _cleanup_thread(self, session: Session | str) -> None:
        thread_id = session.thread_id if isinstance(session, Session) else session
        try:
            if self._pool is not None:
                deleted = await self._pool.release(thread_id, delete=True)
            else:
                deleted = await self._upstream.close_thread(thread_id)
            if deleted:
                self._owned_threads.discard(thread_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("thread cleanup failed for %s: %s", thread_id, exc)

    async def cancel(self, session_id: str, **kwargs) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            return
        log.info("session/cancel id=%s", session_id)
        session.cancel.set()

    # -- mode / config ------------------------------------------------------

    async def set_session_mode(self, session_id: str, mode_id: str, **kwargs):
        session = self._sessions.get(session_id)
        if session is None:
            raise RequestError.invalid_params({"detail": f"unknown session {session_id}"})
        if mode_id not in MODES:
            raise RequestError.invalid_params(
                {"detail": f"unknown mode {mode_id!r}; expected one of {list(MODES)}"}
            )
        session.mode = mode_id
        self._save_session(session)
        log.info("session/set_mode id=%s mode=%s", session_id, mode_id)
        await self._update(
            session_id, acp.schema.CurrentModeUpdate(current_mode_id=mode_id)
        )
        return acp.SetSessionModeResponse()

    async def set_config_option(self, config_id: str, session_id: str,
                                value, **kwargs):
        session = self._sessions.get(session_id)
        if session is None:
            raise RequestError.invalid_params({"detail": f"unknown session {session_id}"})
        if config_id != CONFIG_APPROVAL:
            raise RequestError.invalid_params(
                {"detail": f"unknown config option {config_id!r}"}
            )
        normalized = str(value).strip().lower().replace("-", "_")
        if normalized not in {"ask", "read_only", "auto"}:
            raise RequestError.invalid_params({"detail": f"invalid approval_mode: {value!r}"})
        session.approval = ApprovalMode.parse(normalized)
        self._save_session(session)
        log.info(
            "session/set_config_option id=%s approval=%s", session_id, session.approval.value
        )
        options = self._config_options(session.approval)
        await self._update(
            session_id, acp.schema.ConfigOptionUpdate(config_options=options)
        )
        return acp.SetSessionConfigOptionResponse(config_options=options)

    # -- prompt -------------------------------------------------------------

    async def prompt(self, session_id: str, prompt: list, **kwargs) -> acp.PromptResponse:
        session = self._sessions.get(session_id)
        if session is None:
            raise RequestError.invalid_params({"detail": f"unknown session {session_id}"})

        text = _flatten_prompt(prompt, session, allow_outside_cwd=self._config.allow_outside_cwd)
        if not text.strip():
            return acp.PromptResponse(stop_reason="end_turn")

        if session.busy:
            raise RequestError.invalid_params(
                {"detail": "a prompt is already running for this session"}
            )

        session.reset_turn()
        session.busy = True
        cancel = session.cancel
        session.transcript.append({"role": "user", "text": bounded_text(text, 8192)})

        try:
            slash = await self._maybe_slash(session, text)
            if slash is not None:
                return acp.PromptResponse(stop_reason="end_turn")

            if not session.first_user_request:
                session.first_user_request = text
                session.title = text[:80]
            session.latest_user_request = text
            if session.mode == MODE_CLOUD:
                await self._run_cloud_turn(session, text, cancel)
            else:
                await self._run_local_turn(session, text, cancel)
            return acp.PromptResponse(stop_reason="end_turn")

        except (Cancelled, asyncio.CancelledError):
            session.cancel.set()
            log.info("prompt cancelled id=%s", session_id)
            return acp.PromptResponse(stop_reason="cancelled")

        except AuthRequired as exc:
            await self._chunk(
                session_id,
                f"\n\n**Authentication required.** {exc}\n\n{exc.hint}\n",
            )
            raise RequestError.auth_required(
                {"detail": str(exc), "hint": exc.hint}
            ) from exc

        except UpstreamError as exc:
            log.warning("upstream error id=%s: %s", session_id, exc)
            await self._chunk(
                session_id,
                f"\n\n**muse.ai error.** {exc}\n\n"
                "This adapter will not retry automatically: a personal account is "
                "at stake, so a repeated failure stops here instead of burning quota.\n",
            )
            return acp.PromptResponse(stop_reason="end_turn")

        finally:
            if session.turn_visible:
                session.transcript.append({"role": "assistant", "text": session.turn_visible})
            session.transcript = trim_transcript(session.transcript)
            session.busy = False
            self._save_session(session)

    # -- turn implementations ----------------------------------------------

    async def _replace_thread(self, session: Session) -> None:
        """轮换具有明确所有权的线程；获取期间取消时仍接收并保留新线程。"""
        if session.cancel.is_set():
            raise Cancelled()
        acquisition = asyncio.create_task(self._acquire_thread())
        while True:
            try:
                thread_id, warm = await asyncio.shield(acquisition)
                break
            except asyncio.CancelledError:
                session.cancel.set()
                if acquisition.cancelled():
                    raise Cancelled() from None
        old_thread = session.thread_id
        self._owned_threads.add(thread_id)
        session.thread_id = thread_id
        session.warm = warm
        session.thread_chars = 0
        session.applied_mode = None
        session.applied_approval = None
        session.sent_local_prompt = False
        self._spawn(self._cleanup_thread(old_thread), name=f"cleanup-{old_thread}")
        # close_session 或 aclose 可能在获取新线程期间已移除会话。
        if self._closed or session.session_id not in self._sessions:
            self._spawn(self._cleanup_thread(thread_id), name=f"cleanup-{thread_id}")

    async def _compact(self, session: Session, reason: str) -> None:
        """隐藏摘要请求，轮换线程，并将交接暂存到下一条真实消息。"""
        if session.cancel.is_set():
            raise Cancelled()
        before = session.thread_chars
        request = session.context_handoff + handoff_summary_request()
        received = 0

        def on_summary_chunk(chunk: ReplyChunk) -> None:
            nonlocal received
            received += len(chunk.text)
            session.thread_chars += len(chunk.text)

        session.thread_chars += len(request)
        try:
            result = await asyncio.wait_for(
                self._upstream.send(session.thread_id, request,
                                    on_chunk=on_summary_chunk, cancel=session.cancel),
                timeout=self._config.reply_poll_timeout_sec,
            )
            session.thread_chars += max(0, len(result.text) - received)
            summary = clean_summary(result.text)
        except (Cancelled, asyncio.CancelledError):
            raise
        except Exception as exc:
            if session.cancel.is_set():
                raise Cancelled() from exc
            log.warning("handoff summary failed (%s): %s", reason, exc)
            summary = ""
        if session.cancel.is_set():
            raise Cancelled()
        if len(summary) < MIN_SUMMARY_CHARS:
            summary = fallback_summary(
                session.first_user_request, session.latest_user_request,
                session.plan, session.touched_files, session.recent_calls,
                session.context_handoff,
            )
        await self._replace_thread(session)
        session.context_handoff = handoff_message(summary, session.plan)
        session.summary = summary
        self._save_session(session)
        session.compactions += 1
        session.turn_compactions += 1
        if session.cancel.is_set():
            raise Cancelled()
        await self._chunk(
            session.session_id,
            f"\n\n_(Context compacted: ~{before} chars → {len(summary)}-char summary; "
            "continuing on a fresh thread.)_\n",
        )

    async def _maybe_compact(self, session: Session, pending: str) -> None:
        threshold = self._config.compact_threshold_chars
        if not threshold or session.thread_chars + len(pending) <= threshold:
            return
        if session.thread_chars < threshold // 2:
            # The thread is still short; a big pending message alone is handled by the
            # per-message size limits, and rotating now would only discard context.
            return
        if session.turn_compactions >= MAX_COMPACTIONS_PER_TURN:
            log.warning("per-turn compaction limit reached for %s; continuing", session.session_id)
            return
        # 每个安全点只检查一次，新线程上的大消息不重复触发轮换。
        await self._compact(session, "automatic")

    async def _run_cloud_turn(self, session: Session, text: str,
                              cancel: asyncio.Event) -> None:
        """Pass the turn straight through to the muse.ai cloud agent.

        No parser here: in cloud mode local tool tags are not part of the
        contract, and the upstream text should reach the user verbatim,
        including any ``<muse_tool>`` it might emit (reported below as an error
        rather than silently executed).
        """
        await self._maybe_compact(session, text)
        reply, _calls, _plain = await self._send_upstream(
            session, text, cancel, parse_tools=False
        )
        if not reply.strip():
            await self._chunk(session.session_id, "(muse.ai returned an empty reply)")
            return
        if "<muse_tool" in reply:
            await self._chunk(
                session.session_id,
                "\n\n_Note: local tool tags are not executed in `cloud_muse` mode. "
                "Switch to `/mode local_coding` if you want them run on this machine._\n",
            )
            return
        tail = self._cloud_file_hint(reply)
        if tail:
            await self._chunk(session.session_id, tail)

    @staticmethod
    def _cloud_file_hint(reply: str) -> str:
        """Point out files the cloud agent produced, if it referenced any."""
        if "sandbox://" not in reply and "/media/raw/" not in reply:
            return ""
        return (
            "\n\n---\n_Files produced in the muse.ai cloud sandbox are linked "
            "above. Download them in the browser, or switch to `local_coding` mode "
            "if you need work done on this machine._\n"
        )

    async def _run_local_turn(self, session: Session, text: str,
                              cancel: asyncio.Event) -> None:
        """Drive the upstream stream <-> local tool loop for one turn."""
        pending = text
        session.tool_steps = 0
        session.tool_rounds = 0
        session.tool_executions = 0
        consecutive_nudges = 0
        total_nudges = 0
        idle_continues = 0
        completion_probes = 0
        is_probe = False
        session.task_done_attempts = 0
        session.task_completed = False

        while True:
            if cancel.is_set():
                raise Cancelled()

            if not is_probe:
                await self._maybe_compact(session, pending)
            probe_prompt = pending
            reply, calls, plain_text = await self._send_upstream(
                session, pending, cancel, parse_tools=True,
                buffer_output=is_probe, record_history=not is_probe,
            )

            if cancel.is_set():
                raise Cancelled()

            if is_probe:
                is_probe = False
                if not calls and _is_completion_probe_done(reply):
                    return
                session.history.append({"role": "user", "content": probe_prompt})
                session.history.append({"role": "assistant", "content": reply})
                del session.history[:-HISTORY_LIMIT]
                if plain_text:
                    await self._chunk(session.session_id, plain_text)

            if not calls:
                stripped_reply = reply.strip()
                if _is_user_question(stripped_reply):
                    return
                needs_completion = bool(remaining_plan(session.plan)) and session.tool_executions > 0
                has_budget = (
                    session.tool_rounds < self._config.max_tool_rounds
                    and session.tool_steps < self._config.max_tool_steps
                )
                if needs_completion:
                    if idle_continues < self._config.max_idle_continues and has_budget:
                        idle_continues += 1
                        pending = continuation_message(session.plan)
                        continue
                    should_retry = True
                else:
                    intentional_reply = _should_auto_nudge(reply)
                    incomplete_after_tools = not intentional_reply and session.tool_rounds > 0 and (
                        not stripped_reply
                        or re.fullmatch(r"[\u4e00-\u9fff]{1,2}", stripped_reply) is not None
                        or ("\n" not in stripped_reply and stripped_reply.endswith((":", "：")))
                    )
                    should_retry = (
                        self._upstream.name != "mock"
                        and (incomplete_after_tools or intentional_reply)
                    )
                    if (should_retry and consecutive_nudges < self._config.auto_nudge_limit
                            and total_nudges < 4 and has_budget):
                        consecutive_nudges += 1
                        total_nudges += 1
                        pending = auto_nudge_message(
                            consecutive_nudges, incomplete_after_tools=incomplete_after_tools
                        )
                        continue
                    if not should_retry:
                        compact_reply_len = len(re.sub(r"\s+", "", reply))
                        if (
                            self._upstream.name != "mock"
                            and 0 < compact_reply_len <= 600
                            and completion_probes < self._config.completion_probe_limit
                            and has_budget
                        ):
                            completion_probes += 1
                            pending = completion_probe_message()
                            is_probe = True
                            continue
                if should_retry:
                    log.warning("upstream stopped without a complete answer or another tool call")
                    await self._chunk(
                        session.session_id,
                        "\n\n_(muse.ai stopped without a complete answer or another tool call; "
                        "send 'continue' to retry.)_",
                    )

                if not session.turn_visible and not plain_text.strip() and not reply.strip():
                    await self._chunk(
                        session.session_id, "(muse.ai returned an empty reply)"
                    )
                return

            # muse.ai can publish the same tool call twice (a commentary message and
            # its restatement); running an identical call twice in one batch is never
            # intended and would double-apply edits.
            unique_calls: list[ToolCall] = []
            seen_keys: set[tuple[str, str]] = set()
            for call in calls:
                key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=True))
                if key in seen_keys and not call.notes:
                    log.info("dropping duplicate %s call in one batch", call.name)
                    continue
                seen_keys.add(key)
                unique_calls.append(call)
            calls = unique_calls

            for index, call in enumerate(calls):
                if call.name == "task_done":
                    if index + 1 < len(calls):
                        log.debug("Ignoring %s calls after task_done", len(calls) - index - 1)
                    calls = calls[:index + 1]
                    break
            # task_done remains available for the final summary at the hard limit.
            completion_only = all(call.name == "task_done" for call in calls)
            if (session.tool_rounds >= self._config.max_tool_rounds
                    and (not completion_only
                         or session.tool_rounds > self._config.max_tool_rounds)):
                await self._chunk(
                    session.session_id,
                    "\n\n_Stopped: this turn reached the tool-round budget of "
                    f"{self._config.max_tool_rounds}. Send a follow-up message to "
                    "continue._\n",
                )
                return

            requested_count = len(calls)
            calls = calls[:self._config.max_calls_per_round]
            truncated_count = requested_count - len(calls)

            budget_calls = sum(call.name not in {"update_plan", "task_done"} for call in calls)
            if session.tool_steps + budget_calls > self._config.max_tool_steps:
                await self._chunk(
                    session.session_id,
                    "\n\n_Stopped: this turn reached the tool-call budget of "
                    f"{self._config.max_tool_steps}. Send a follow-up message to "
                    "continue._\n",
                )
                return

            executions_before = session.tool_executions
            if not completion_only:
                session.tool_rounds += 1
            results = await self._execute_calls(session, calls)

            if cancel.is_set():
                raise Cancelled()

            session.tool_steps += budget_calls
            if session.task_completed:
                return
            if completion_only:
                session.tool_rounds += 1
            if session.tool_executions > executions_before:
                consecutive_nudges = 0
                idle_continues = 0

            if truncated_count:
                results.append(
                    f"[ERROR] Per-round call limit "
                    f"{self._config.max_calls_per_round}: "
                    f"executed only the first {len(calls)} calls; "
                    f"{truncated_count} remaining calls were truncated and were "
                    "not executed. Continue with those calls next round."
                )

            remaining_rounds = (
                self._config.max_tool_rounds - session.tool_rounds
            )
            remaining_steps = (
                self._config.max_tool_steps - session.tool_steps
            )
            if remaining_rounds <= 2 or remaining_steps <= 6:
                results.append(
                    budget_wrapup_message(remaining_rounds, remaining_steps)
                )

            pending = tool_result_message(fit_results_to_bytes([
                truncate_tool_result(result, self._config.max_tool_result_chars)
                for result in results
            ], self._config.max_tool_batch_bytes))
            checkpoint = bool(self._config.checkpoint_rounds and
                              session.tool_rounds % self._config.checkpoint_rounds == 0)
            refresh = bool(self._config.protocol_refresh_rounds and
                           session.tool_rounds % self._config.protocol_refresh_rounds == 0)
            if session.tool_rounds and not completion_only and (checkpoint or refresh):
                pending += "\n\n" + progress_notice(
                    session.plan, session.mcp_hub.tools if session.mcp_hub else (),
                    checkpoint=checkpoint, refresh=refresh,
                )

    async def _send_upstream(self, session: Session, text: str,
                             cancel: asyncio.Event, *,
                             parse_tools: bool = False,
                             buffer_output: bool = False,
                             record_history: bool = True,
                             ) -> tuple[str, list[ToolCall], str]:
        """Send one message and stream the reply into the client.

        When ``parse_tools`` is set, the upstream text is pushed through
        :class:`ToolCallParser` *before* anything reaches the client. That is
        what keeps a half-written ``<muse_tool`` out of the chat body: the
        parser holds back any suffix that could still become a tag, and only
        releases text it is sure about. When ``buffer_output`` is set, text is
        accumulated locally instead of streamed so the caller can inspect it
        first.

        Returns ``(full_reply, tool_calls, visible_text)``.
        """
        parser = ToolCallParser() if parse_tools else None
        calls: list[ToolCall] = []
        plain: list[str] = []
        streamed_any = False
        received_chars = 0
        chunk_queue: asyncio.Queue[str | None] | None = None
        drain_task: asyncio.Task[None] | None = None
        if not buffer_output:
            chunk_queue = asyncio.Queue()

            async def _drain_chunks() -> None:
                assert chunk_queue is not None
                while (piece := await chunk_queue.get()) is not None:
                    await self._chunk(session.session_id, piece)

            drain_task = asyncio.create_task(_drain_chunks())

        def emit_text(piece: str) -> None:
            plain.append(piece)
            if chunk_queue is not None:
                chunk_queue.put_nowait(piece)

        def emit_events(events) -> None:
            for event in events:
                if isinstance(event, TextEvent):
                    if event.text:
                        emit_text(event.text)
                elif isinstance(event, ToolCall):
                    calls.append(event)
                elif isinstance(event, ToolParseError):
                    calls.append(ToolCall(
                        name=event.name or "unknown", arguments={},
                        raw_body=event.raw_body, repaired=False,
                        notes=[f"PARSE_ERROR: {event.message}"],
                    ))

        def on_chunk(chunk: ReplyChunk) -> None:
            nonlocal streamed_any, received_chars
            if not chunk.text:
                return
            streamed_any = True
            received_chars += len(chunk.text)
            session.thread_chars += len(chunk.text)
            if parser is None:
                emit_text(chunk.text)
            else:
                emit_events(parser.feed(chunk.text))

        try:
            if cancel.is_set():
                raise Cancelled()
            text = session.context_handoff + text
            prompt_text = self._with_system_context(session, text)
            limit = self._config.max_upstream_message_bytes
            if len(prompt_text.encode("utf-8")) > limit:
                # Hard transport limit (Noise frames are <= 65535 bytes): shrink the
                # variable part rather than fail the whole turn.
                prefix = prompt_text[: len(prompt_text) - len(text)]
                log.warning("upstream message exceeds %d bytes; truncating", limit)
                prompt_text = prefix + clamp_utf8(
                    text, max(1024, limit - len(prefix.encode("utf-8"))),
                    "\n[truncated by the adapter to fit the muse.ai message size limit]",
                )
            session.context_handoff = ""
            session.thread_chars += len(prompt_text)
            for attempt in range(4):
                try:
                    if cancel.is_set():
                        raise Cancelled()
                    result = await self._upstream.send(
                        session.thread_id, prompt_text, on_chunk=on_chunk, cancel=cancel
                    )
                    break
                except UpstreamError as exc:
                    if cancel.is_set():
                        raise Cancelled() from exc
                    if isinstance(exc, (AuthRequired, Cancelled)) or not exc.retryable or attempt == 3:
                        raise
                    if buffer_output:
                        log.debug(
                            "upstream hiccup during buffered request, retrying %d/3",
                            attempt + 1,
                        )
                    else:
                        await self._chunk(
                            session.session_id,
                            f"_(muse.ai connection hiccup, retrying {attempt + 1}/3…)_\n",
                        )
                    try:
                        await asyncio.wait_for(cancel.wait(), timeout=(1, 3, 8)[attempt])
                    except TimeoutError:
                        continue
                    raise Cancelled() from exc
            session.thread_chars += max(0, len(result.text) - received_chars)
            if parser is not None:
                emit_events(parser.flush())
                if getattr(result, "rewritten", False):
                    final_events = parse_all(result.text)
                    recover_calls = not calls
                    recover_text = not plain
                    emit_events([
                        event for event in final_events
                        if (isinstance(event, TextEvent) and recover_text)
                        or (isinstance(event, (ToolCall, ToolParseError)) and recover_calls)
                    ])
            elif getattr(result, "rewritten", False) and not streamed_any:
                emit_text(result.text)
        finally:
            if chunk_queue is not None and drain_task is not None:
                chunk_queue.put_nowait(None)
                await drain_task

        if record_history:
            session.history.append({"role": "user", "content": text})
            session.history.append({"role": "assistant", "content": result.text})
            del session.history[:-HISTORY_LIMIT]
        return result.text, calls, "".join(plain)

    def _with_system_context(self, session: Session, text: str) -> str:
        """首次注入完整规则，并在模式或审批策略变更后同步上游。"""
        platform_hint = f"{platform.system()} {platform.release()}"
        if session.applied_mode is None:
            prompt = build_system_prompt(
                session.mode, session.approval.value, session.cwd,
                platform_hint=platform_hint,
                mcp_tools=session.mcp_hub.tools if session.mcp_hub else None,
                project_instructions=render_instructions(session.instructions,
                                                         session.client_instructions),
                client_session_ref=session.client_session_ref,
            )
        elif (session.mode != session.applied_mode
              or session.approval != session.applied_approval):
            prompt = build_mode_transition_prompt(
                session.mode, session.approval.value, session.cwd,
                include_local_rules=(session.mode == MODE_LOCAL and not session.sent_local_prompt),
                platform_hint=platform_hint,
                mcp_tools=session.mcp_hub.tools if session.mcp_hub else None,
                client_session_ref=session.client_session_ref,
            )
        else:
            return text
        session.applied_mode = session.mode
        session.applied_approval = session.approval
        session.sent_local_prompt |= session.mode == MODE_LOCAL
        return f"{prompt}\n\n---\n\nUser request:\n{text}"

    async def _execute_calls(self, session: Session,
                             calls: list[ToolCall]) -> list[str]:
        """Run the parsed calls in order, each behind its own approval gate."""
        results: list[str] = []
        for call in calls:
            session.recent_calls.append(
                f"{call.name}: " + json.dumps(call.arguments, ensure_ascii=False)[:400]
            )
            del session.recent_calls[:-8]
            result_text = await self._execute_one(session, call)
            key = (
                call.name,
                json.dumps(
                    call.arguments,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ),
            )

            if result_text.startswith("[ERROR]"):
                if key == session.last_failed_tool_key:
                    session.repeated_tool_failures += 1
                else:
                    session.repeated_tool_failures = 1
                session.last_failed_tool_key = key
                if session.repeated_tool_failures >= 3:
                    result_text += (
                        "\n\n" + loop_breaker_note(call.name, session.repeated_tool_failures)
                    )
            else:
                session.last_failed_tool_key = None
                session.repeated_tool_failures = 0

            results.append(result_text)
            if session.cancel.is_set() or session.task_completed:
                break

        return results

    async def _execute_one(self, session: Session, call: ToolCall) -> str:
        execution = asyncio.create_task(
            self._execute_one_inner(session, call),
            name=f"tool-{session.session_id}",
        )
        task_cancelled = False

        while True:
            try:
                result = await asyncio.shield(execution)
                break
            except asyncio.CancelledError:
                session.cancel.set()
                task_cancelled = True
                if execution.cancelled():
                    raise Cancelled() from None

        if task_cancelled:
            raise Cancelled()

        return result

    async def _execute_one_inner(self, session: Session, call: ToolCall) -> str:
        # A parser-level failure: tell the model how to fix it, run nothing.
        if any(note.startswith("PARSE_ERROR:") for note in call.notes):
            message = "; ".join(note.split("PARSE_ERROR: ", 1)[-1] for note in call.notes)
            await self._chunk(
                session.session_id,
                f"\n\n_Could not read the tool call: {message}_\n",
            )
            return f"[ERROR] {message}"

        if call.name in {"update_plan", "task_done"}:
            if session.cancel.is_set():
                return "[ERROR] Cancelled by user."
            return await self._execute_internal(session, call)

        tool_call_id = f"call-{uuid.uuid4().hex[:12]}"
        label, kind = _describe_call(call)

        # 1. announce the call
        await self._update(
            session.session_id,
            acp.schema.ToolCallStart(
                tool_call_id=tool_call_id,
                title=label,
                name=call.name,
                kind=kind,
                status="pending",
                raw_input=call.arguments,
            ),
        )

        # 2. gate it
        try:
            approved, denial_reason = await self._gate(
                session, call, tool_call_id, kind
            )
        except Cancelled:
            session.cancel.set()
            approved = False
            denial_reason = "Cancelled by user."
        if not approved:
            await self._update(
                session.session_id,
                acp.schema.ToolCallProgress(
                    tool_call_id=tool_call_id,
                    status="failed",
                    content=[
                        acp.schema.ContentToolCallContent(
                            type="content",
                            content=acp.schema.TextContentBlock(
                                type="text", text=f"Not run: {denial_reason}"
                            ),
                        )
                    ],
                ),
            )
            await self._chunk(
                session.session_id, f"\n\n_Skipped `{call.name}`: {denial_reason}_\n"
            )
            return f"[ERROR] {call.name} was not run: {denial_reason}"

        # 3. run it
        await self._update(
            session.session_id,
            acp.schema.ToolCallProgress(tool_call_id=tool_call_id, status="in_progress"),
        )

        cancel_flag = threading.Event()
        cancel = session.cancel
        if cancel.is_set():
            cancel_flag.set()

        async def watch_cancel() -> None:
            await cancel.wait()
            cancel_flag.set()

        loop = asyncio.get_running_loop()
        progress_queue: asyncio.Queue[str | None] = asyncio.Queue()
        progress_closed = False

        def enqueue_output(snapshot: str) -> None:
            if not progress_closed:
                progress_queue.put_nowait(snapshot)

        def on_output(snapshot: str) -> None:
            loop.call_soon_threadsafe(enqueue_output, snapshot)

        async def drain_progress() -> None:
            while True:
                snapshot = await progress_queue.get()
                if snapshot is None:
                    return
                await self._update(
                    session.session_id,
                    acp.schema.ToolCallProgress(
                        tool_call_id=tool_call_id,
                        status="in_progress",
                        content=[
                            acp.schema.ContentToolCallContent(
                                type="content",
                                content=acp.schema.TextContentBlock(
                                    type="text", text=snapshot
                                ),
                            )
                        ],
                    ),
                )

        progress_task = asyncio.create_task(drain_progress())
        watcher = asyncio.create_task(watch_cancel())
        try:
            if call.name.startswith("mcp__") and session.mcp_hub is not None:
                result = await session.mcp_hub.call_tool(
                    call.name, call.arguments, self._config.shell_timeout_sec,
                    cancel=cancel,
                )
            elif call.name == "web_fetch":
                result = await asyncio.to_thread(
                    web_fetch, str(call.arguments.get("url") or ""),
                    call.arguments.get("max_chars", 20000),
                    allow_private=session.approval is ApprovalMode.ASK,
                )
            else:
                dispatch_kwargs: dict[str, object] = {
                    "config": self._config,
                    "cancel_event": cancel_flag,
                    "on_output": (
                        on_output
                        if call.name == "run_shell" and not call.arguments.get("background")
                        else None
                    ),
                }
                if call.name == "write_file":
                    dispatch_kwargs["read_files"] = session.read_files
                if call.name in {"shell_output", "kill_shell"} or (
                    call.name == "run_shell" and call.arguments.get("background")
                ):
                    dispatch_kwargs["background_manager"] = session.background_shells
                result = await loop.run_in_executor(
                    None,
                    lambda: dispatch_tool(
                        session.cwd,
                        call.name,
                        call.arguments,
                        **dispatch_kwargs,
                    ),
                )
            session.tool_executions += 1
            if call.name == "read_file" and result.ok and not cancel.is_set():
                try:
                    target = resolve_in_workspace(
                        session.cwd,
                        str(call.arguments.get("path") or ""),
                        allow_outside=self._config.allow_outside_cwd,
                    )
                    session.read_files.add(os.path.normcase(str(target)))
                except SandboxError:
                    pass
            if call.name in {"edit_file", "write_file"} and result.ok:
                session.touched_files.add(str(call.arguments.get("path", "?")))
        except Cancelled:
            cancel.set()
            result = ToolResult(
                False,
                "Cancelled by user.",
                meta={"cancelled": True},
            )
        finally:
            try:
                cancel_flag.set()
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher
            finally:
                barrier = loop.create_future()

                def finish_progress() -> None:
                    nonlocal progress_closed
                    progress_closed = True
                    progress_queue.put_nowait(None)
                    barrier.set_result(None)

                loop.call_soon_threadsafe(finish_progress)
                await barrier
                await progress_task

        if cancel.is_set():
            output = "Cancelled by user."
            if result.output and result.output != output:
                output += "\n" + result.output
            result = ToolResult(
                False,
                output,
                meta={**result.meta, "cancelled": True},
            )

        # 4. report
        await self._update(
            session.session_id,
            acp.schema.ToolCallProgress(
                tool_call_id=tool_call_id,
                status="completed" if result.ok else "failed",
                content=_content_for(call, result),
                raw_output={"output": result.output, "ok": result.ok},
            ),
        )

        if result.diff:
            await self._chunk(session.session_id, _fenced_diff(result.diff))

        return result.to_model_text()

    async def _execute_internal(self, session: Session, call: ToolCall) -> str:
        """内部生命周期工具无需审批或工具卡，计划直接通知客户端。"""
        args = call.arguments
        if call.name == "update_plan":
            items = args.get("items")
            if not isinstance(items, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("text"), str)
                or not item["text"].strip() or not isinstance(item.get("status"), str)
                or item["status"] not in {"pending", "in_progress", "done"}
                for item in items
            ):
                return '[ERROR] Expected {"items":[{"text":"step","status":"pending|in_progress|done"}]}'
            session.plan = [{"text": item["text"], "status": item["status"]} for item in items]
            session.tool_executions += 1
            self._save_session(session)
            await self._update(session.session_id, self._plan_update(session))
            return f"[OK] Plan updated; {len(remaining_plan(session.plan))} item(s) remaining."
        if (not isinstance(args.get("summary"), str) or type(args.get("verified")) is not bool
                or not isinstance(args.get("remaining"), list)
                or any(not isinstance(item, str) for item in args["remaining"])):
            return '[ERROR] Expected {"summary":"result","verified":true,"remaining":["unfinished step"]}'
        session.task_done_attempts += 1
        unfinished = remaining_plan(session.plan)
        if unfinished and not args["remaining"] and session.task_done_attempts == 1:
            return "[ERROR] Unfinished plan items: " + json.dumps(unfinished, ensure_ascii=False) + (
                ". Continue working or honestly list them in remaining when calling task_done."
            )
        session.task_completed = True
        final = args["summary"]
        if args["remaining"]:
            final += "\n\n" + "\n".join(f"- {item}" for item in args["remaining"])
        await self._chunk(session.session_id, final)
        return "[OK] Task finished."

    async def _gate(self, session: Session, call: ToolCall, tool_call_id: str,
                    kind: str) -> tuple[bool, str]:
        """Decide whether the call may run, asking the user when required."""
        command = str(call.arguments.get("command") or "")
        tool = call.name

        if tool.startswith("mcp__"):
            available = session.mcp_hub.tools if session.mcp_hub else {}
            metadata = available.get(tool)
            if metadata is None:
                return False, f"unknown MCP tool {tool!r}. Available: {', '.join(available)}"
            if session.approval is ApprovalMode.READ_ONLY:
                return (True, "") if metadata.read_only else (False, "read_only requires readOnlyHint=True")
            if (session.approval is ApprovalMode.AUTO or metadata.read_only
                    or tool in session.trusted):
                return True, ""
            return await self._ask_permission(session, call, tool_call_id, kind)

        if tool not in TOOL_NAMES:
            return False, (
                f"unknown tool {tool!r}. Available: {', '.join(TOOL_NAMES)}"
            )

        if tool in {"read_file", "edit_file", "write_file", "list_files", "search_files", "glob_files"}:
            path = str(call.arguments.get("path") or ".")
            try:
                resolve_in_workspace(
                    session.cwd, path, allow_outside=self._config.allow_outside_cwd
                )
            except SandboxError as exc:
                return False, str(exc)

        if tool == "write_file":
            if session.approval is ApprovalMode.READ_ONLY:
                return False, describe_denial(
                    tool, mode=session.approval, command=command, cwd=session.cwd,
                    allow_outside=self._config.allow_outside_cwd,
                )
            raw_path = call.arguments.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return False, "path must not be empty"
            try:
                target = resolve_in_workspace(
                    session.cwd, raw_path, allow_outside=self._config.allow_outside_cwd,
                )
            except SandboxError as exc:
                return False, str(exc)
            if target.exists() and target.is_dir():
                return False, f"{raw_path} is a directory"
            if target.exists() and os.path.normcase(str(target)) not in session.read_files:
                return False, "Use read_file on this file in the current session before overwriting it."

        if tool == "web_fetch":
            if session.approval is ApprovalMode.READ_ONLY:
                return False, "read_only disables web_fetch"
            try:
                info = await asyncio.to_thread(inspect_url, str(call.arguments.get("url") or ""))
            except (ValueError, OSError) as exc:
                return False, str(exc)
            if session.approval is ApprovalMode.AUTO:
                if info.private:
                    return False, private_address_reason(info)
                return True, ""
            if f"web_fetch:{info.host}" in session.trusted:
                return True, ""
            return await self._ask_permission(session, call, tool_call_id, kind)

        policy = {"mode": session.approval, "command": command, "cwd": session.cwd,
                  "allow_outside": self._config.allow_outside_cwd}
        if session.approval is ApprovalMode.READ_ONLY and tool in {"edit_file", "write_file", "run_shell"}:
            return False, describe_denial(tool, **policy)
        if should_auto_approve(tool, **policy):
            return True, ""
        global_reason = global_env_mutation_reason(command) if tool == "run_shell" and command else None
        head = command_head(command) if tool == "run_shell" else None
        trust_key = f"run_shell:{head}" if head else tool
        if tool == "run_shell" and not head:
            trust_key = ""
        if not global_reason and trust_key in session.trusted:
            return True, ""

        return await self._ask_permission(session, call, tool_call_id, kind, notice=global_reason)

    async def _ask_permission(self, session: Session, call: ToolCall,
                              tool_call_id: str, kind: str, *,
                              notice: str | None = None) -> tuple[bool, str]:
        """Raise ``session/request_permission`` and interpret the answer."""
        label, _ = _describe_call(call)
        options = [
            acp.schema.PermissionOption(
                option_id="allow_once", name="Allow", kind="allow_once"
            ),
            acp.schema.PermissionOption(
                option_id="allow_always",
                name="Allow for this session",
                kind="allow_always",
            ),
            acp.schema.PermissionOption(
                option_id="reject_once", name="Deny", kind="reject_once"
            ),
        ]

        content = _preview_content(
            call, cwd=session.cwd, allow_outside=self._config.allow_outside_cwd,
        )
        if notice:
            notice_block = acp.schema.ContentToolCallContent(
                type="content",
                content=acp.schema.TextContentBlock(
                    type="text",
                    text=f"Manual approval required (even in auto mode): {notice}",
                ),
            )
            content = [notice_block, *(content or [])]
        try:
            response = await self._require_conn().request_permission(
                session_id=session.session_id,
                tool_call=acp.schema.ToolCallUpdate(
                    tool_call_id=tool_call_id,
                    title=label,
                    kind=kind,
                    status="pending",
                    raw_input=call.arguments,
                    content=content,
                ),
                options=options,
            )
        except Cancelled:
            return False, "the request was cancelled"
        except Exception as exc:  # noqa: BLE001
            log.warning("request_permission failed: %s", exc)
            return False, f"could not obtain approval ({exc})"

        outcome = getattr(response, "outcome", None)
        if outcome is None:
            return False, "no approval outcome was returned"

        if getattr(outcome, "outcome", None) == "selected":
            option_id = getattr(outcome, "option_id", "")
            if option_id in {"allow_once", "allow_always"}:
                if option_id == "allow_always" and not notice:
                    if call.name == "run_shell":
                        head = command_head(str(call.arguments.get("command") or ""))
                        if head:
                            session.trusted.add(f"run_shell:{head}")
                    elif call.name == "web_fetch":
                        host = normalize_host(str(call.arguments.get("url") or ""))
                        if host:
                            session.trusted.add(f"web_fetch:{host}")
                    else:
                        session.trusted.add(call.name)
                    log.info("session %s trusts tool %s for this session",
                             session.session_id, call.name)
                return True, ""
            return False, "the user denied this call"

        return False, "the user denied this call"

    async def _maybe_slash(self, session: Session, text: str) -> bool | None:
        """Handle a slash command. Returns True when it was handled."""
        stripped = text.strip()
        if not stripped.startswith("/"):
            return None

        parts = stripped.split(None, 1)
        command = parts[0].lower().lstrip("/")
        argument = parts[1].strip() if len(parts) > 1 else ""

        if command == "help":
            await self._chunk(session.session_id, _help_text())
            return True

        if command == "status":
            await self._chunk(session.session_id, await self._status_text(session))
            return True

        if command == "shells":
            await self._chunk(session.session_id, self._shells_text(session))
            return True

        if command == "memory":
            if argument == "reload":
                session.instructions = collect_instructions(
                    session.cwd, enabled=self._config.project_instructions)
                session.applied_mode = None
            lines = ["Project instructions (reloaded; applied on next message):" if argument == "reload"
                     else "Loaded project instructions:"]
            lines.extend(f"- {item.path}: {item.size} bytes" for item in session.instructions)
            if session.client_instructions:
                lines.append(f"- Client-provided instructions: "
                             f"{len(session.client_instructions.encode('utf-8'))} bytes")
            if len(lines) == 1:
                lines.append("- none")
            await self._chunk(session.session_id, "\n".join(lines))
            return True

        if command == "sessions":
            records = self._store.list(session.cwd)[:10]
            lines = ["Recently saved sessions in this directory:"]
            lines.extend(f"- {r['session_id']} | {r.get('title', '')} | "
                         f"{datetime.fromtimestamp(r['updated_at'], UTC).isoformat()}"
                         for r in records)
            if not records:
                lines.append("- none")
            await self._chunk(session.session_id, "\n".join(lines))
            return True

        if command == "compact":
            await self._compact(session, "manual")
            return True

        if command == "clear":
            await self._replace_thread(session)
            session.context_handoff = ""
            session.history.clear()
            session.plan.clear()
            session.touched_files.clear()
            session.recent_calls.clear()
            session.first_user_request = ""
            session.latest_user_request = ""
            session.summary = ""
            if session.cancel.is_set():
                raise Cancelled()
            await self._update(session.session_id, acp.schema.AgentPlanUpdate(entries=[]))
            await self._chunk(session.session_id, "Context and plan cleared; switched to a fresh thread.")
            return True

        if command == "mode":
            target = argument.strip().lower()
            if target not in MODES:
                await self._chunk(
                    session.session_id,
                    f"Usage: `/mode {'|'.join(MODES)}` (current: `{session.mode}`)",
                )
                return True
            session.mode = target
            await self._update(
                session.session_id,
                acp.schema.CurrentModeUpdate(current_mode_id=target),
            )
            await self._chunk(
                session.session_id,
                f"Switched to **{target}**. "
                + ("Local tools are now available." if target == MODE_LOCAL
                   else "Local tools are disabled; the muse.ai cloud agent handles the work."),
            )
            return True

        if command == "clear-pool":
            if self._pool is None:
                await self._chunk(session.session_id, "Warm pool is disabled.")
                return True
            removed = await self._pool.clear()
            await self._chunk(
                session.session_id,
                f"Cleared {removed} warm thread(s). Pool: {self._pool.stats().describe()}",
            )
            return True

        await self._chunk(
            session.session_id,
            f"Unknown command `/{command}`. Try `/help`.",
        )
        return True

    async def _status_text(self, session: Session) -> str:
        status = await self._upstream.status()
        pool = self._pool.stats().describe() if self._pool else "disabled"
        threshold = self._config.compact_threshold_chars
        context_usage = (
            f"{session.thread_chars} / {threshold} chars "
            f"({session.thread_chars / threshold:.1%})" if threshold
            else f"{session.thread_chars} chars (auto-compact disabled)"
        )
        lines = [
            "**museai-acp status**",
            "",
            f"- version: `{__version__}`",
            f"- mode: `{session.mode}`",
            f"- approval: `{session.approval.value}`",
            f"- thread context: {context_usage}",
            f"- compactions: {session.compactions}",
            "- project instructions: " + (", ".join(i.path for i in session.instructions) or "none"),
            f"- limits: rounds={self._config.max_tool_rounds}, "
            f"steps={self._config.max_tool_steps}, "
            f"shell_timeout={self._config.shell_timeout_sec}s",
            f"- warm pool: {pool}",
            f"- upstream: `{self._upstream.name}`",
            f"- authenticated: `{status.authenticated}` — {status.detail}",
            f"- cwd: `{session.cwd}`",
            f"- scratch thread: `{session.thread_id}` (warm start: {session.warm})",
        ]
        if session.mcp_hub is not None:
            for server in session.mcp_hub.servers:
                if server.connected:
                    lines.append(f"- MCP `{server.name}`: connected, {server.tool_count} tools")
                else:
                    lines.append(f"- MCP `{server.name}`: failed - {server.error or 'disconnected'}")
            lines.append(f"- MCP tools: {len(session.mcp_hub.tools)}")
        if status.vm_id:
            lines.append(f"- vm: `{status.vm_id}`")
        lines.append(self._shells_text(session, running_only=True))
        return "\n".join(lines)

    def _shells_text(self, session: Session, *, running_only: bool = False) -> str:
        shells = session.background_shells.list()
        if running_only:
            shells = [item for item in shells if item["status"] == "running"]
            if not shells:
                return "- background shells: none"
            lines = ["- background shells:"]
            lines.extend(
                f"  - {item['shell_id']} | {item['command']} | {item['status']} | "
                f"{item['duration_sec']:.1f}s | exit={item['exit_code']}"
                for item in shells
            )
            return "\n".join(lines)
        if not shells:
            return "Background shells: none"
        lines = ["Background shells:"]
        lines.extend(
            f"- {item['shell_id']} | {item['command']} | {item['status']} | "
            f"{item['duration_sec']:.1f}s | exit={item['exit_code']}"
            for item in shells
        )
        return "\n".join(lines)

    # -- shutdown -----------------------------------------------------------

    async def aclose(self) -> None:
        """Cancel work and delete every thread we own."""
        if self._closed:
            return
        self._closed = True

        for session in list(self._sessions.values()):
            session.cancel.set()
            self._save_session(session)
            self._owned_threads.add(session.thread_id)
        await asyncio.gather(*(asyncio.to_thread(session.background_shells.close)
                               for session in self._sessions.values()))
        await asyncio.gather(*(
            session.mcp_hub.aclose() for session in self._sessions.values()
            if session.mcp_hub is not None
        ))
        self._sessions.clear()

        tasks = list(self._background)
        cleanup_tasks = [task for task in tasks if task.get_name().startswith("cleanup-")]
        ordinary_tasks = [task for task in tasks if task not in cleanup_tasks]
        for task in ordinary_tasks:
            task.cancel()
        await asyncio.gather(*ordinary_tasks, return_exceptions=True)
        if cleanup_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*cleanup_tasks, return_exceptions=True), timeout=15.0
                )
            except TimeoutError:
                log.warning("thread cleanup timed out; retrying remaining threads")
        self._background.clear()

        if self._pool is not None:
            pool_owned = set(self._pool.owned_thread_ids())
            await self._pool.aclose()
            self._owned_threads.difference_update(
                pool_owned - set(self._pool.owned_thread_ids())
            )
        for tid in list(self._owned_threads):
            try:
                if await self._upstream.close_thread(tid):
                    self._owned_threads.discard(tid)
            except Exception as exc:  # noqa: BLE001
                log.warning("thread cleanup failed for %s: %s", tid, exc)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


_STANDARD_SESSION_KWARGS = frozenset({"additional_directories", "config_options"})
_SECRET_META_KEY_RE = re.compile(r"(?:token|secret|key|password|auth)", re.IGNORECASE)
_SESSION_REF_KEY_RE = re.compile(r"(?:session|conversation)", re.IGNORECASE)
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")


def _extract_request_meta(kwargs: dict) -> dict:
    return {
        key: value
        for key, value in kwargs.items()
        if not (key in _STANDARD_SESSION_KWARGS and value is None)
    }


def _sanitize_meta(value, *, depth: int = 0):
    if depth >= 6:
        return repr(value)
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            key_str = str(key)
            cleaned[key_str] = (
                "***" if _SECRET_META_KEY_RE.search(key_str)
                else _sanitize_meta(item, depth=depth + 1)
            )
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_meta(item, depth=depth + 1) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _format_meta_for_log(meta: dict, limit_bytes: int = 2048) -> str:
    text = json.dumps(_sanitize_meta(meta), ensure_ascii=False, sort_keys=True, default=str)
    raw = text.encode("utf-8")
    if len(raw) <= limit_bytes:
        return text
    suffix = "...(truncated)"
    budget = max(0, limit_bytes - len(suffix.encode("utf-8")))
    return raw[:budget].decode("utf-8", errors="ignore") + suffix


def _find_client_session_ref(meta: dict) -> str:
    matches: list[tuple[str, str]] = []

    def visit(mapping: dict, *, depth: int, skip_keys: frozenset[str] = frozenset()) -> None:
        if depth > 4:
            return
        nested: list[dict] = []
        for raw_key, value in mapping.items():
            key = str(raw_key)
            if key in skip_keys or _SECRET_META_KEY_RE.search(key):
                continue
            if isinstance(value, dict):
                nested.append(value)
                continue
            if not _SESSION_REF_KEY_RE.search(key):
                continue
            if type(value) is int and value >= 0:
                numeric = str(value)
            elif isinstance(value, str) and _ASCII_DIGITS_RE.fullmatch(value.strip()):
                numeric = value.strip()
            else:
                continue
            clean_key = re.sub(r"[\r\n]+", " ", key).strip()
            if clean_key:
                matches.append((clean_key, numeric))
        for child in nested:
            visit(child, depth=depth + 1)

    for container_key in ("_meta", "field_meta"):
        container = meta.get(container_key)
        if isinstance(container, dict):
            visit(container, depth=0)
    visit(meta, depth=0, skip_keys=frozenset({"_meta", "field_meta", *_STANDARD_SESSION_KWARGS}))
    if not matches:
        return ""
    for key, value in matches:
        if "id" in key.lower():
            return f"{key}={value}"
    key, value = matches[0]
    return f"{key}={value}"


def _short_time() -> str:
    import time

    return time.strftime("%Y-%m-%d %H:%M:%S")


def _should_auto_nudge(reply: str) -> bool:
    text = reply.strip()
    if not text or len(text) > 260 or len(text.splitlines()) > 3:
        return False

    # Questions take precedence over every intention pattern.
    if "?" in text or "？" in text:
        return False

    folded = text.casefold().replace("’", "'")

    # Completion claims take precedence over prospective action words.
    if any(signal in folded for signal in (
        "已完成", "全部通过", "已经完成", "任务完成", "完成了",
        "已修复", "已经修复", "修复了", "已验证", "已实现", "实现了",
        "已添加", "已新增", "已补上", "测试通过", "测试均通过", "验证通过",
        "修复完成", "验证完成", "实现完成", "重构完成",
    )):
        return False

    if re.search(
        r"\b(?:done|completed|finished)\b"
        r"|\ball\s+tests\s+(?:pass|passed|are\s+passing)\b"
        r"|\b(?:i|we)\s+(?:(?:have|has)\s+)?"
        r"(?:fixed|implemented|verified|added|resolved|updated|checked|ran|read)\b"
        r"|\b(?:the\s+)?(?:bug|issue|fix|feature|task|changes?)\s+"
        r"(?:is|are|has\s+been|have\s+been)\s+"
        r"(?:fixed|implemented|verified|resolved|complete|ready)\b",
        folded,
    ):
        return False

    # Recover the observed tool-denial hallucination only when accompanied
    # by an explicit promise to work through the local filesystem.
    if (
        re.search(
            r"\b(?:acp tool tag|local tools?)\s+"
            r"(?:is|are)(?:n't| not)\s+available\b",
            folded,
        )
        and re.search(
            r"\bso\s+i(?: will|'ll)\s+work\s+through\b",
            folded,
        )
    ):
        return True

    verbs = (
        r"(?:reproduce|reproducing|inspect|inspecting|fix|fixing|read|reading"
        r"|check|checking|run|running|start|starting|verify|verifying|edit|editing"
        r"|look|looking|examine|examining|explore|exploring|search|searching"
        r"|analyze|analyzing|locate|locating|trace|tracing|review|reviewing"
        r"|investigate|investigating|debug|debugging|implement|implementing)"
    )
    chinese_verbs = (
        r"(?:复现|查看|梳理|检查|修复|定位|阅读|遍历|排查|验证|补上"
        r"|新增|添加|运行|执行|分析|确认|核对|审查|重构)"
    )

    # A gerund can be the subject of an ordinary factual explanation.
    if re.match(
        verbs
        + r"\s+(?:(?:the|a|an)\s+)?"
        r"(?:tests?|code|files?|commands?|checks?|bugs?|errors?)\s+"
        r"(?:is|are|means|refers\s+to)\b",
        folded,
    ):
        return False

    if re.match(
        chinese_verbs + r"[^。！？\n]*(?:是指|意味着|用于|用来|可以帮助)",
        text,
    ):
        return False

    if re.match(
        r"^(?:(?:first|next|now)[,:]?\s+)?"
        r"(?:(?:let me|i will|i'll|i am going to|i'm going to|i am|i'm)\s+)?"
        r"(?:(?:first|now)\s+)?"
        + verbs
        + r"\b",
        folded,
    ):
        return True

    if re.match(
        r"^(?:我(?:会|将|要)?\s*)?"
        r"(?:(?:首先|接下来|然后|现在|正在|准备|先)\s*)?"
        + chinese_verbs,
        text,
    ):
        return True

    prefixed_chinese_verbs = (
        r"(?:看看?(?!来|似|起|过|到|法)"
        r"|读取?(?!过|了|完|到)"
        r"|制定(?!过|了|完|好)"
        r"|编写(?!过|了|完|好)"
        r"|写(?!过|了|完|好|着)"
        r"|实现(?!过|了|完)"
        r"|开始(?!过|了|于)"
        r"|动手(?!过|了))"
    )
    if re.match(
        r"^(?:(?:我\s*)?(?:首先|接下来|然后|现在|正在|准备|先)"
        r"|我(?:会|将|要))\s*"
        + prefixed_chinese_verbs,
        text,
    ):
        return True

    # Preserve the existing continuation and punctuation test cases without
    # treating every colon or ellipsis as an intention.
    return (
        text.startswith("接下来")
        or (
            text.startswith(("准备开始", "正在处理"))
            and text.endswith((":", "：", "...", "…"))
        )
    )


def _is_completion_probe_done(text: str) -> bool:
    cleaned = re.sub(r"\s+", "", text).strip("`.\u3002")
    return cleaned.upper() == "DONE"


def _flatten_prompt(prompt: list, session: Session | None = None, *,
                    allow_outside_cwd: bool = False) -> str:
    return flatten_prompt(prompt, session, allow_outside_cwd=allow_outside_cwd)


def _describe_call(call: ToolCall) -> tuple[str, str]:
    """(human title, ACP kind) for a tool call."""
    args = call.arguments
    if call.name.startswith("mcp__"):
        return f"MCP: {call.name}", "other"
    if call.name == "list_files":
        return f"List {args.get('path', '.')}", "read"
    if call.name == "read_file":
        return f"Read {args.get('path', '?')}", "read"
    if call.name == "search_files":
        return f"Search {args.get('path') or '.'}", "search"
    if call.name == "glob_files":
        return f"Glob {args.get('pattern', '*')}", "search"
    if call.name == "write_file":
        return f"Write {args.get('path', '?')}", "edit"
    if call.name == "web_fetch":
        return f"Fetch {args.get('url', '?')}", "fetch"
    if call.name == "shell_output":
        return f"Read shell {args.get('shell_id', '?')}", "read"
    if call.name == "kill_shell":
        return f"Kill shell {args.get('shell_id', '?')}", "execute"
    if call.name == "edit_file":
        path = args.get("path", "?")
        verb = "Create" if args.get("create_if_missing") and not args.get("old_text") else "Edit"
        return f"{verb} {path}", "edit"
    if call.name == "run_shell":
        command = str(args.get("command", "")).strip()
        preview = command if len(command) <= 60 else command[:57] + "..."
        return f"Run: {preview}", "execute"
    return f"{call.name}", "other"


def _preview_content(call: ToolCall, *, cwd: str | None = None,
                     allow_outside: bool = False) -> list | None:
    """Rich content for the approval dialog: a diff for edits, else the args."""
    if call.name == "write_file":
        path = str(call.arguments.get("path", "?"))
        before = ""
        if cwd:
            try:
                target = resolve_in_workspace(cwd, path, allow_outside=allow_outside)
                if target.is_file():
                    before = target.read_text(encoding="utf-8", errors="replace")
            except (SandboxError, OSError):
                before = ""
        return [acp.schema.FileEditToolCallContent(
            type="diff", path=path, old_text=before or None,
            new_text=str(call.arguments.get("content") or ""))]
    if call.name == "edit_file":
        path = str(call.arguments.get("path", "?"))
        edits = call.arguments.get("edits")
        if isinstance(edits, list):
            if edits and all(
                isinstance(edit, dict)
                and isinstance(edit.get("old_text"), str)
                and isinstance(edit.get("new_text"), str)
                for edit in edits
            ):
                return [
                    acp.schema.FileEditToolCallContent(
                        type="diff",
                        path=path,
                        old_text=edit["old_text"] or None,
                        new_text=edit["new_text"],
                    )
                    for edit in edits
                ]
            return [
                acp.schema.ContentToolCallContent(
                    type="content",
                    content=acp.schema.TextContentBlock(
                        type="text",
                        text=json.dumps(call.arguments, ensure_ascii=False),
                    ),
                )
            ]
        old_text = str(call.arguments.get("old_text") or "")
        new_text = str(call.arguments.get("new_text") or "")
        return [
            acp.schema.FileEditToolCallContent(
                type="diff",
                path=path,
                old_text=old_text or None,
                new_text=new_text,
            )
        ]
    pretty = ", ".join(f"{key}={value!r}" for key, value in call.arguments.items())
    return [
        acp.schema.ContentToolCallContent(
            type="content",
            content=acp.schema.TextContentBlock(type="text", text=pretty or "(no arguments)"),
        )
    ]


def _content_for(call: ToolCall, result) -> list | None:
    """Completion content: a diff for edits, else the (truncated) output."""
    if call.name in {"edit_file", "write_file"} and result.diff:
        before = result.meta.get(
            "before", str(call.arguments.get("old_text") or "")
        )
        after = result.meta.get(
            "after",
            str(call.arguments.get("new_text") or call.arguments.get("content") or ""),
        )
        return [
            acp.schema.FileEditToolCallContent(
                type="diff",
                path=str(call.arguments.get("path", "?")),
                old_text=str(before) or None,
                new_text=str(after),
            )
        ]
    text = result.output
    if len(text) > 8000:
        text = text[:4000] + "\n\n... [truncated] ...\n\n" + text[-4000:]
    return [
        acp.schema.ContentToolCallContent(
            type="content",
            content=acp.schema.TextContentBlock(type="text", text=text),
        )
    ]


def _fenced_diff(diff: str) -> str:
    return f"\n\n```diff\n{diff.rstrip()}\n```\n"


def _help_text() -> str:
    lines = ["**museai-acp commands**", ""]
    for name, description in SLASH_COMMANDS:
        lines.append(f"- `/{name}` — {description}")
    lines.extend(
        [
            "",
            "Modes: `local_coding` uses local adapter tools in your workspace; "
            "`cloud_muse` passes everything to the muse.ai cloud agent.",
            "- `list_files`: list the workspace directory tree.",
            "- `read_file`: read numbered file lines.",
            "- `search_files`: search workspace text or regular expressions.",
            "- `edit_file`: apply exact replacements or atomic multi-hunk edits; "
            "whole-file replacement requires overwrite=true.",
            "- `run_shell`: run workspace commands with streaming progress.",
            "- `glob_files`: find paths by glob, newest first.",
            "- `write_file`: create or replace a file after reading existing content.",
            "- `shell_output`: read incremental output and status of a background shell.",
            "- `kill_shell`: stop a background shell process tree.",
            "- `web_fetch`: fetch HTTP(S) text with host approval in ask mode.",
            "Approval: `ask` prompts for writes and general shell commands, "
            "`read_only` refuses them, `auto` allows everything.",
        ]
    )
    return "\n".join(lines)


def _is_user_question(reply: str) -> bool:
    """保守识别等待用户回答的文本。"""
    return reply.endswith(("?", "？")) or bool(re.search(
        r"(?:请(?:您)?(?:确认|选择|决定)|需要你(?:确认|选择)|please (?:confirm|choose)|which option)",
        reply, re.IGNORECASE,
    ))

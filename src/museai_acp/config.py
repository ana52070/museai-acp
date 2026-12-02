"""Configuration loading for museai-acp.

All settings come from environment variables so an ACP client can pass them
through its own agent registration (``env`` block) without extra files.

Design note: this module must never raise at import time and must never read
a credential file eagerly. Credentials live in ``muse-cli``'s own config dir
and are only touched by :mod:`museai_acp.transport`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .session_store import default_state_dir

# --- defaults ---------------------------------------------------------------

DEFAULT_WARM_POOL_SIZE = 1
MAX_WARM_POOL_SIZE = 2
DEFAULT_MIN_INTERVAL_MS = 800
DEFAULT_MAX_TOOL_ROUNDS = 200
DEFAULT_MAX_CALLS_PER_ROUND = 12
DEFAULT_AUTO_NUDGE_LIMIT = 2
DEFAULT_COMPLETION_PROBE_LIMIT = 2
DEFAULT_MAX_TOOL_STEPS = 600
DEFAULT_READ_LIMIT_BYTES = 128 * 1024
DEFAULT_SHELL_OUTPUT_LIMIT = 8000
DEFAULT_SHELL_TIMEOUT_SEC = 120
DEFAULT_LIST_MAX_DEPTH = 3

TRUE_VALUES = {"1", "true", "yes", "y", "on"}


def _env_str(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value or default


def _env_int(name: str, default: int, *, minimum: int | None = None,
             maximum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in TRUE_VALUES


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


@dataclass(slots=True)
class Config:
    """Resolved runtime configuration."""

    # --- upstream credentials (owned by muse-cli) ---
    cookies_file: Path
    tokens_file: Path
    muse_config_file: Path

    # --- warm pool ---
    warm_pool_size: int = DEFAULT_WARM_POOL_SIZE
    warm_pool_idle_ttl_sec: float = 600.0
    warm_pool_ready_timeout_sec: float = 90.0

    # --- throttling / limits ---
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    max_calls_per_round: int = DEFAULT_MAX_CALLS_PER_ROUND
    auto_nudge_limit: int = DEFAULT_AUTO_NUDGE_LIMIT
    completion_probe_limit: int = DEFAULT_COMPLETION_PROBE_LIMIT
    max_tool_steps: int = DEFAULT_MAX_TOOL_STEPS
    max_idle_continues: int = 3
    checkpoint_rounds: int = 20
    protocol_refresh_rounds: int = 8
    max_tool_result_chars: int = 20000
    max_tool_batch_bytes: int = 32000
    max_upstream_message_bytes: int = 60000
    compact_threshold_chars: int = 240000
    read_limit_bytes: int = DEFAULT_READ_LIMIT_BYTES
    shell_output_limit: int = DEFAULT_SHELL_OUTPUT_LIMIT
    shell_timeout_sec: int = DEFAULT_SHELL_TIMEOUT_SEC
    mcp_connect_timeout_sec: int = 15
    list_max_depth: int = DEFAULT_LIST_MAX_DEPTH

    # --- reply handling ---
    reply_poll_timeout_sec: float = 240.0
    reply_poll_interval_sec: float = 1.0
    first_token_timeout_sec: float = 120.0
    commentary_grace_sec: float = 30.0

    # --- behaviour ---
    default_mode: str = "local_coding"
    default_approval_mode: str = "ask"
    mock: bool = False
    log_level: str = "INFO"
    allow_outside_cwd: bool = False
    project_instructions: bool = True
    persist_sessions: bool = True
    state_dir: Path = field(default_factory=default_state_dir)
    extra: dict[str, str] = field(default_factory=dict)

    def credential_state(self) -> str:
        """Describe credential availability without ever reading values."""
        if not self.cookies_file.exists():
            return "missing"
        try:
            if self.cookies_file.stat().st_size == 0:
                return "empty"
        except OSError:
            return "unreadable"
        return "present"


def _muse_config_dir() -> Path:
    """Mirror muse-cli's own config-dir resolution order."""
    override = _env_str("MUSE_CLI_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = _env_str("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "muse-cli"
    return Path.home() / ".config" / "muse-cli"


def load_config() -> Config:
    """Build a :class:`Config` from the current environment."""
    config_dir = _muse_config_dir()

    cookies_env = _env_str("MUSE_COOKIES_FILE")
    cookies_file = Path(cookies_env).expanduser() if cookies_env else config_dir / "cookies.txt"

    warm_pool = _env_int(
        "MUSEAI_WARM_POOL_SIZE", DEFAULT_WARM_POOL_SIZE, minimum=0, maximum=MAX_WARM_POOL_SIZE
    )

    return Config(
        cookies_file=cookies_file,
        tokens_file=config_dir / "tokens.json",
        muse_config_file=config_dir / "config.json",
        warm_pool_size=warm_pool,
        warm_pool_idle_ttl_sec=_env_float("MUSEAI_WARM_POOL_IDLE_TTL_SEC", 600.0),
        warm_pool_ready_timeout_sec=_env_float("MUSEAI_WARM_POOL_READY_TIMEOUT_SEC", 90.0),
        min_interval_ms=_env_int("MUSEAI_MIN_INTERVAL_MS", DEFAULT_MIN_INTERVAL_MS, minimum=0),
        max_tool_rounds=_env_int(
            "MUSEAI_MAX_TOOL_ROUNDS", DEFAULT_MAX_TOOL_ROUNDS, minimum=1, maximum=10000
        ),
        max_calls_per_round=_env_int(
            "MUSEAI_MAX_CALLS_PER_ROUND", DEFAULT_MAX_CALLS_PER_ROUND, minimum=1, maximum=32
        ),
        auto_nudge_limit=_env_int(
            "MUSEAI_AUTO_NUDGE_LIMIT", DEFAULT_AUTO_NUDGE_LIMIT, minimum=0, maximum=4
        ),
        completion_probe_limit=_env_int(
            "MUSEAI_COMPLETION_PROBE_LIMIT", DEFAULT_COMPLETION_PROBE_LIMIT, minimum=0, maximum=4
        ),
        max_tool_steps=_env_int(
            "MUSEAI_MAX_TOOL_STEPS", DEFAULT_MAX_TOOL_STEPS, minimum=1, maximum=100000
        ),
        max_idle_continues=_env_int("MUSEAI_MAX_IDLE_CONTINUES", 3, minimum=0),
        checkpoint_rounds=_env_int("MUSEAI_CHECKPOINT_ROUNDS", 20, minimum=0),
        protocol_refresh_rounds=_env_int("MUSEAI_PROTOCOL_REFRESH_ROUNDS", 8, minimum=0),
        max_tool_result_chars=_env_int("MUSEAI_MAX_TOOL_RESULT_CHARS", 20000, minimum=256),
        max_tool_batch_bytes=_env_int("MUSEAI_MAX_TOOL_BATCH_BYTES", 32000, minimum=4096, maximum=60000),
        max_upstream_message_bytes=_env_int("MUSEAI_MAX_UPSTREAM_MESSAGE_BYTES", 60000, minimum=8192, maximum=65000),
        compact_threshold_chars=_env_int("MUSEAI_COMPACT_THRESHOLD_CHARS", 240000, minimum=0),
        read_limit_bytes=_env_int(
            "MUSEAI_READ_LIMIT_BYTES", DEFAULT_READ_LIMIT_BYTES, minimum=1024
        ),
        shell_output_limit=_env_int(
            "MUSEAI_SHELL_OUTPUT_LIMIT", DEFAULT_SHELL_OUTPUT_LIMIT, minimum=512
        ),
        shell_timeout_sec=_env_int(
            "MUSEAI_SHELL_TIMEOUT_SEC", DEFAULT_SHELL_TIMEOUT_SEC, minimum=1, maximum=600
        ),
        mcp_connect_timeout_sec=_env_int(
            "MUSEAI_MCP_CONNECT_TIMEOUT_SEC", 15, minimum=1, maximum=120
        ),
        list_max_depth=_env_int(
            "MUSEAI_LIST_MAX_DEPTH", DEFAULT_LIST_MAX_DEPTH, minimum=1, maximum=10
        ),
        reply_poll_timeout_sec=_env_float("MUSEAI_REPLY_TIMEOUT_SEC", 240.0),
        reply_poll_interval_sec=_env_float("MUSEAI_REPLY_POLL_SEC", 1.0),
        first_token_timeout_sec=_env_float("MUSEAI_FIRST_TOKEN_TIMEOUT_SEC", 120.0),
        commentary_grace_sec=_env_float("MUSEAI_COMMENTARY_GRACE_SEC", 30.0),
        default_mode=_env_str("MUSEAI_MODE", "local_coding") or "local_coding",
        default_approval_mode=_env_str("MUSEAI_APPROVAL_MODE", "ask") or "ask",
        mock=_env_bool("MUSEAI_MOCK", False),
        log_level=(_env_str("MUSEAI_LOG_LEVEL", "INFO") or "INFO").upper(),
        allow_outside_cwd=_env_bool("MUSEAI_ALLOW_OUTSIDE_CWD", False),
        project_instructions=_env_bool("MUSEAI_PROJECT_INSTRUCTIONS", True),
        persist_sessions=_env_bool("MUSEAI_PERSIST_SESSIONS", True),
        state_dir=Path(_env_str("MUSEAI_STATE_DIR") or default_state_dir()).expanduser(),
    )

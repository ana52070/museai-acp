"""可恢复会话的原子 JSON 存储。"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from .project_context import bounded_text

log = logging.getLogger(__name__)


def default_state_dir() -> Path:
    override = (os.environ.get("MUSEAI_STATE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "museai-acp/sessions"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "museai-acp/sessions"


def trim_transcript(entries: list) -> list[dict]:
    return [{"role": entry["role"], "text": bounded_text(entry["text"], 8192)}
            for entry in entries if isinstance(entry, dict)
            and entry.get("role") in {"user", "assistant"}
            and isinstance(entry.get("text"), str)][-60:]


class SessionStore:
    def __init__(self, directory: Path, *, enabled: bool = True):
        self.directory = Path(directory)
        self.enabled = enabled

    def _path(self, session_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
            raise ValueError("invalid session id")
        return self.directory / (session_id + ".json")

    def load(self, session_id: str) -> dict | None:
        if not self.enabled:
            return None
        try:
            path = self._path(session_id)
            if path.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("session record too large")
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("session_id") != session_id
                    or data.get("version", 1) != 1 or not isinstance(data.get("cwd"), str)):
                raise ValueError("invalid session record")
            for key in ("created_at", "updated_at"):
                if type(data.get(key)) not in (int, float):
                    raise ValueError("invalid timestamp")
                datetime.fromtimestamp(data[key], UTC)
            for key in ("plan", "touched_files", "recent_calls", "transcript"):
                if not isinstance(data.get(key, []), list):
                    raise ValueError(f"invalid {key}")
            if any(not isinstance(i, dict) or not isinstance(i.get("text"), str)
                   or i.get("status") not in {"pending", "in_progress", "done"}
                   for i in data.get("plan", [])):
                raise ValueError("invalid plan")
            for key in ("first_user_request", "latest_user_request", "summary", "client_instructions"):
                if not isinstance(data.get(key, ""), str):
                    raise ValueError(f"invalid {key}")
            if any(not isinstance(data.get(key, ""), str) for key in ("mode", "approval", "title")):
                raise ValueError("invalid session metadata")
            if any(not isinstance(i, str) for key in ("touched_files", "recent_calls")
                   for i in data.get(key, [])):
                raise ValueError("invalid state entries")
            data["transcript"] = trim_transcript(data.get("transcript", []))
            return data
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            log.warning("cannot load session %s: %s", session_id, exc)
            return None

    def list(self, cwd: str | None = None) -> list[dict]:
        if not self.enabled:
            return []
        try:
            paths = list(self.directory.glob("*.json"))
        except OSError as exc:
            log.warning("cannot list sessions: %s", exc)
            return []
        records = [record for path in paths if (record := self.load(path.stem)) is not None]
        if cwd is not None:
            records = [r for r in records if os.path.normcase(os.path.realpath(r["cwd"]))
                       == os.path.normcase(os.path.realpath(cwd))]
        return sorted(records, key=lambda r: r["updated_at"], reverse=True)

    def save(self, record: dict) -> None:
        if not self.enabled:
            return
        temporary = None
        try:
            path = self._path(record["session_id"])
            data = {**record, "version": 1,
                    "transcript": trim_transcript(record.get("transcript", []))}
            self.directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp",
                                             dir=self.directory, delete=False) as output:
                temporary = Path(output.name)
                json.dump(data, output, ensure_ascii=False, allow_nan=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            self.prune()
        except (OSError, ValueError, TypeError) as exc:
            log.warning("cannot save session: %s", exc)
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def prune(self) -> None:
        for index, record in enumerate(self.list()):
            if index >= 200 or record["updated_at"] < time.time() - 30 * 86400:
                try:
                    self._path(record["session_id"]).unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("cannot prune session: %s", exc)

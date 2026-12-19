"""Atomic JSON persistence for ACP coding agent sessions."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from gemini_web.config import _atomic_write_text
from gemini_web.control_bridge import ApprovalPolicy, RunMode

logger = logging.getLogger(__name__)

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{4,64}")

SessionEngine = Literal["connector", "local_fallback"]


def valid_session_id(sid: Any) -> bool:
    """Return True iff sid is a string matching ^[A-Za-z0-9_-]{4,64}$."""
    if not isinstance(sid, str):
        return False
    return _SESSION_ID_RE.fullmatch(sid) is not None


def generate_session_id() -> str:
    """Generate a new valid ACP session identifier."""
    return f"gwm-{uuid.uuid4().hex[:12]}"


def _normalize_cwd(cwd: str) -> str:
    return str(Path(cwd).expanduser().resolve(strict=False))


class ACPSession(BaseModel):
    """Persistent state for a single ACP coding agent session."""

    session_id: str
    cwd: str
    model: str = "neon-medium"
    mode: RunMode = "agent"
    approval_policy: ApprovalPolicy = "ask-writes"
    pool_session_id: str | None = None
    chat_url: str | None = None
    account_name: str | None = None
    engine: SessionEngine = "connector"
    connector_attached: bool = False
    turns: int = Field(default=0, ge=0)
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value: str) -> str:
        if not valid_session_id(value):
            raise ValueError(
                f"Invalid session_id {value!r}: must match ^[A-Za-z0-9_-]{{4,64}}$"
            )
        return value

    def to_dict(self) -> dict[str, Any]:
        """Serialize this session to a plain JSON-compatible dictionary."""
        return self.model_dump()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ACPSession:
        """Validate and construct an ACPSession from a plain dictionary."""
        return cls.model_validate(data)


class SessionStore:
    """Thread-safe, crash-safe atomic JSON store for ACPSession records."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load_all_unlocked(self) -> dict[str, ACPSession]:
        if not self.path.is_file():
            return {}

        raw_text = self.path.read_text(encoding="utf-8")
        try:
            loaded = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid session store JSON in {self.path}: {exc}") from exc

        if not isinstance(loaded, dict):
            raise ValueError(f"Session store file {self.path} must contain a JSON object")

        sessions: dict[str, ACPSession] = {}
        for key, value in loaded.items():
            if not valid_session_id(key) or not isinstance(value, dict):
                logger.warning("Skipping invalid session entry %r in %s", key, self.path)
                continue
            try:
                session = ACPSession.from_dict(value)
            except ValidationError as exc:
                logger.warning(
                    "Skipping invalid session payload for %r in %s: %s",
                    key,
                    self.path,
                    exc,
                )
                continue
            if session.session_id != key:
                logger.warning(
                    "Skipping mismatched session entry key=%r payload.session_id=%r in %s",
                    key,
                    session.session_id,
                    self.path,
                )
                continue
            sessions[key] = session
        return sessions

    def _write_all_unlocked(self, sessions: dict[str, ACPSession]) -> None:
        payload = json.dumps(
            {sid: session.to_dict() for sid, session in sessions.items()},
            indent=2,
        ) + "\n"
        _atomic_write_text(self.path, payload, mode=0o600)

    def load_all(self) -> dict[str, ACPSession]:
        """Load and validate all persisted sessions keyed by session_id."""
        with self._lock:
            return self._load_all_unlocked()

    def get(self, session_id: str) -> ACPSession | None:
        """Return the persisted session for session_id, or None if missing/invalid."""
        if not valid_session_id(session_id):
            return None
        return self.load_all().get(session_id)

    def save(self, session: ACPSession) -> None:
        """Update updated_at and atomically persist session to disk."""
        if not valid_session_id(session.session_id):
            raise ValueError(
                f"Invalid session_id {session.session_id!r}: must match ^[A-Za-z0-9_-]{{4,64}}$"
            )
        with self._lock:
            sessions = self._load_all_unlocked()
            session.updated_at = time.time()
            sessions[session.session_id] = session
            self._write_all_unlocked(sessions)

    def delete(self, session_id: str) -> bool:
        """Delete session_id from disk; return True if a record was removed."""
        if not valid_session_id(session_id):
            return False
        with self._lock:
            sessions = self._load_all_unlocked()
            if session_id not in sessions:
                return False
            del sessions[session_id]
            self._write_all_unlocked(sessions)
            return True

    def exists(self, session_id: str) -> bool:
        """Return True if a valid session with session_id exists in the store."""
        return self.get(session_id) is not None

    def latest_for_cwd(self, cwd: str) -> ACPSession | None:
        """Return the most recently updated session matching cwd, or None."""
        target_cwd = _normalize_cwd(cwd)
        matching = [
            session
            for session in self.load_all().values()
            if _normalize_cwd(session.cwd) == target_cwd
        ]
        if not matching:
            return None
        return max(matching, key=lambda s: (s.updated_at, s.created_at))

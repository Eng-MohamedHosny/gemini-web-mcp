"""Transport-agnostic backend contracts and typed error hierarchy for gemini-web-mcp."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable


@dataclass
class Reply:
    """Structured response returned by a chat turn."""

    text: str
    thoughts: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


class BackendError(RuntimeError):
    """Base error for all transport backends."""


class AuthBackendError(BackendError):
    """Account session expired, signed out, or gated by Google login/bot check."""


class QuotaBackendError(BackendError):
    """Account rate-limited, quota exhausted, or returned HTTP 429."""


class TransientBackendError(BackendError):
    """Retryable transport/UI/network error.

    `submitted=True` means the user prompt was already submitted to Gemini Web,
    so callers MUST NOT resubmit the same prompt on the same chat.
    """

    def __init__(self, message: str, *, submitted: bool = False) -> None:
        super().__init__(message)
        self.submitted = submitted


class ProfileLockedError(BackendError):
    """Another process currently owns this account's persistent Chrome profile."""


class ChatGoneError(BackendError):
    """Saved chat URL no longer exists or redirected back to /app."""


@runtime_checkable
class ChatHandle(Protocol):
    """An active conversation handle bound to a single account & transport."""

    model: str

    async def send(
        self,
        prompt: str,
        *,
        files: list[Path] | None = None,
        thinking_level: str | None = None,
        timeout: float = 300.0,
    ) -> Reply: ...

    def persist(self) -> dict[str, Any]: ...


@runtime_checkable
class AccountBackend(Protocol):
    """Per-account transport backend (BrowserBackend or ApiBackend)."""

    transport: Literal["browser", "api"]
    supports_native_uploads: bool

    async def ensure_ready(self) -> None: ...

    async def new_chat(self, model: str) -> ChatHandle: ...

    async def restore_chat(self, model: str, persisted: dict[str, Any]) -> ChatHandle: ...

    def available_models(self) -> list[str]: ...

    async def aclose(self) -> None: ...

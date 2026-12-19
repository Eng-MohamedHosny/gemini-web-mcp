"""Multi-account Gemini Web pool and session manager supporting Browser (primary) & API (opt-in) backends."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from gemini_web.browser.backend_base import (
    AccountBackend,
    AuthBackendError,
    ChatGoneError,
    ChatHandle,
    ProfileLockedError,
    QuotaBackendError,
    Reply,
    TransientBackendError,
)
from gemini_web.browser.gemini_dom import is_valid_chat_url
from gemini_web.browser.ingest import (
    AttachmentSpec,
    IngestLimits,
    IngestStage,
    IngestWorkspace,
    plan_ingest,
    split_part_in_half,
    strip_receipts_header,
    verify_receipts,
)

from gemini_web.config import get_config_dir

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_default_accounts_path() -> Path:
    repo_accounts = _PROJECT_ROOT / "accounts.json"
    if repo_accounts.is_file():
        return repo_accounts
    return get_config_dir() / "accounts.json"


def _resolve_default_sessions_path() -> Path:
    if (_PROJECT_ROOT / "accounts.json").is_file() or (_PROJECT_ROOT / "sessions.json").is_file():
        return _PROJECT_ROOT / "sessions.json"
    return get_config_dir() / "sessions.json"


DEFAULT_ACCOUNTS_PATH = _resolve_default_accounts_path()
DEFAULT_SESSIONS_PATH = _resolve_default_sessions_path()

_QUOTA_ERROR_KEYWORDS = (
    "usage limit",
    "rate limit",
    "429",
    "quota",
    "temporarily blocked",
    "too many requests",
)
_AUTH_ERROR_KEYWORDS = (
    "auth",
    "cookie",
    "login",
    "sign in",
    "unauthorized",
    "401",
    "403",
    "expired",
    "snlm0e",
)


def _classify_error(exc: Exception) -> tuple[str, int, bool]:
    """Return (category, cooldown_seconds, reset_backend) for a backend error."""
    if isinstance(exc, QuotaBackendError):
        return ("quota", 600, False)
    if isinstance(exc, AuthBackendError):
        return ("auth", 1800, True)
    if isinstance(exc, ProfileLockedError):
        return ("locked", 30, False)
    if isinstance(exc, TransientBackendError):
        return ("transient", 60, False)

    msg = str(exc).lower()
    if any(k in msg for k in _QUOTA_ERROR_KEYWORDS):
        return ("quota", 600, False)
    if any(k in msg for k in _AUTH_ERROR_KEYWORDS):
        return ("auth", 1800, True)
    return ("error", 180, False)


def _parse_cookie_input(
    cookie_header: str | None = None,
    cookie_json_file: str | None = None,
    legacy_item: dict[str, Any] | None = None,
) -> dict[str, str] | str | None:
    """Accept full Cookie header string, Cookie-Editor JSON string/file, or cookie dict."""
    if cookie_json_file:
        p = Path(cookie_json_file)
        if not p.is_absolute():
            p = DEFAULT_ACCOUNTS_PATH.parent / p
        if p.is_file():
            raw_json = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw_json, list):
                return {
                    str(c["name"]): str(c["value"])
                    for c in raw_json
                    if isinstance(c, dict) and c.get("name") and c.get("value") is not None
                }
            if isinstance(raw_json, dict):
                return {str(k): str(v) for k, v in raw_json.items() if v is not None}

    if cookie_header:
        s = cookie_header.strip()
        if s and not s.startswith("PASTE_"):
            if s.startswith("[") or s.startswith("{"):
                try:
                    parsed = json.loads(s)
                    if isinstance(parsed, list):
                        return {
                            str(c["name"]): str(c["value"])
                            for c in parsed
                            if isinstance(c, dict) and c.get("name") and c.get("value") is not None
                        }
                    if isinstance(parsed, dict):
                        return {str(k): str(v) for k, v in parsed.items() if v is not None}
                except json.JSONDecodeError:
                    pass
            if s.lower().startswith("cookie:"):
                s = s[7:].strip()
            return s

    if legacy_item:
        cookies: dict[str, str] = {}
        mapping = {
            "secure_1psid": "__Secure-1PSID",
            "secure_1psidts": "__Secure-1PSIDTS",
            "secure_1psidcc": "__Secure-1PSIDCC",
        }
        for k, ck in mapping.items():
            val = (legacy_item.get(k) or "").strip()
            if val and not val.startswith("PASTE_"):
                cookies[ck] = val
        for ek, ev in (legacy_item.get("extra_cookies") or {}).items():
            if ek and ev:
                cookies[str(ek)] = str(ev)
        if cookies:
            return cookies

    return None


@dataclass
class AccountSlot:
    name: str
    cookies: dict[str, str] | str | None = None
    transport: Literal["browser", "api"] = "browser"
    profile_dir: Path | None = None
    browser_opts: dict[str, Any] = field(default_factory=dict)
    authuser: int = 0
    default_model: str = "neon"
    proxy: str | None = None
    enabled: bool = True
    backend: AccountBackend | None = None
    initialized: bool = False
    available_models: list[str] = field(default_factory=list)
    cooldown_until: float = 0.0
    last_error: str | None = None
    success_count: int = 0
    error_count: int = 0
    last_used_at: float | None = None


@dataclass
class NeonSession:
    session_id: str
    account_name: str
    workspace_dir: str
    model: str
    chat: ChatHandle
    transport: str = "browser"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    turns: int = 0
    ingest_ledger: dict[str, dict[str, Any]] = field(default_factory=dict)


class AccountPool:
    def __init__(
        self,
        accounts_path: Path | None = None,
        sessions_path: Path | None = None,
    ) -> None:
        env_accounts = os.environ.get("GEMINI_WEB_ACCOUNTS_PATH") or os.environ.get("GEMINI_WEB_ACCOUNTS_FILE")
        self.accounts_path = accounts_path or (
            Path(env_accounts) if env_accounts else DEFAULT_ACCOUNTS_PATH
        )
        env_sessions = os.environ.get("GEMINI_WEB_SESSIONS_PATH") or os.environ.get("GEMINI_WEB_SESSIONS_FILE")
        if sessions_path is not None:
            self.sessions_path = sessions_path
        elif env_sessions:
            self.sessions_path = Path(env_sessions)
        elif accounts_path is not None:
            self.sessions_path = self.accounts_path.parent / "sessions.json"
        else:
            self.sessions_path = DEFAULT_SESSIONS_PATH

        self.slots: list[AccountSlot] = []
        self.sessions: dict[str, NeonSession] = {}
        self._persisted_sessions: dict[str, dict[str, Any]] = {}
        self._rr_index = 0
        self._lock = asyncio.Lock()
        self.reload_accounts()
        self._load_persisted_sessions()

    def _load_persisted_sessions(self) -> None:
        self._persisted_sessions = {}
        if not self.sessions_path.is_file():
            return
        try:
            raw = json.loads(self.sessions_path.read_text(encoding="utf-8"))
        except Exception:
            return
        entries = raw.get("sessions") if isinstance(raw, dict) and isinstance(raw.get("sessions"), dict) else raw
        if not isinstance(entries, dict):
            return
        allowed_keys = {
            "session_id",
            "account_name",
            "workspace_dir",
            "model",
            "transport",
            "turns",
            "created_at",
            "updated_at",
            "chat_url",
            "chat_id",
            "chat_metadata",
            "ingest_ledger",
        }
        for sid, rec in entries.items():
            if not isinstance(sid, str) or not isinstance(rec, dict):
                continue
            sanitized = {k: v for k, v in rec.items() if k in allowed_keys}
            # Validate chat_url from untrusted sessions.json
            if sanitized.get("chat_url") and not is_valid_chat_url(sanitized["chat_url"]):
                sanitized["chat_url"] = None
                sanitized["chat_id"] = None
            sanitized.setdefault("session_id", sid)
            self._persisted_sessions[sid] = sanitized

    def _write_persisted_sessions(self) -> None:
        payload = {"sessions": self._persisted_sessions}
        self.sessions_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.sessions_path.with_name(f"{self.sessions_path.name}.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.sessions_path)

    def save_session(self, session_id: str) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            return
        now = time.time()
        session.updated_at = now
        rec: dict[str, Any] = {
            "session_id": session.session_id,
            "account_name": session.account_name,
            "workspace_dir": session.workspace_dir,
            "model": session.model,
            "transport": session.transport,
            "turns": session.turns,
            "created_at": session.created_at,
            "updated_at": session.updated_at,
        }
        persisted = session.chat.persist() if hasattr(session.chat, "persist") else {}
        if isinstance(persisted, dict):
            for k in ("transport", "chat_url", "chat_id", "chat_metadata"):
                if k in persisted:
                    rec[k] = persisted[k]
        if session.ingest_ledger:
            rec["ingest_ledger"] = session.ingest_ledger
        self._persisted_sessions[session_id] = rec
        self._write_persisted_sessions()

    def _get_slot(self, account_name: str) -> AccountSlot | None:
        for slot in self.slots:
            if slot.name == account_name:
                return slot
        return None

    def _resolve_profile_dir(self, name: str, item: dict[str, Any]) -> Path:
        raw = item.get("profile_dir")
        if raw:
            p = Path(str(raw))
            return p if p.is_absolute() else (self.accounts_path.parent / p)
        # Prefer profiles/<name> next to accounts_path, fallback to project profiles/<name>
        local = self.accounts_path.parent / "profiles" / name
        if local.is_dir():
            return local
        proj = DEFAULT_ACCOUNTS_PATH.parent / "profiles" / name
        if proj.is_dir():
            return proj
        repo_proj = _PROJECT_ROOT / "profiles" / name
        if repo_proj.is_dir():
            return repo_proj
        return local

    def _build_slots_from_disk(self) -> tuple[list[AccountSlot], list[AccountBackend]]:
        env_override = (os.environ.get("GEMINI_WEB_TRANSPORT") or "").strip().lower()
        existing_by_name = {s.name: s for s in self.slots}
        slots: list[AccountSlot] = []

        if self.accounts_path.is_file():
            raw = json.loads(self.accounts_path.read_text(encoding="utf-8"))
            for item in raw.get("accounts", []):
                name = str(item.get("name") or f"account-{len(slots) + 1}")
                cookies = _parse_cookie_input(
                    cookie_header=item.get("cookie_header"),
                    cookie_json_file=item.get("cookie_json_file"),
                    legacy_item=item,
                )
                profile_dir = self._resolve_profile_dir(name, item)
                if env_override in ("browser", "api"):
                    transport: Literal["browser", "api"] = env_override  # type: ignore[assignment]
                elif item.get("transport") in ("browser", "api"):
                    transport = item["transport"]
                else:
                    transport = "browser" if profile_dir.is_dir() else "api"

                if transport == "api" and not cookies:
                    continue

                browser_opts = {
                    "headless": item.get("headless", "new"),
                    "channel": item.get("channel", "chrome"),
                    "force_english_ui": item.get("force_english_ui", True),
                }
                prev = existing_by_name.get(name)
                reuse_backend = (
                    prev is not None
                    and prev.backend is not None
                    and prev.transport == transport
                )
                slots.append(
                    AccountSlot(
                        name=name,
                        cookies=cookies,
                        transport=transport,
                        profile_dir=profile_dir,
                        browser_opts=browser_opts,
                        authuser=int(item.get("authuser", 0) or 0),
                        default_model=str(item.get("default_model") or "neon"),
                        proxy=item.get("proxy") or None,
                        enabled=bool(item.get("enabled", True)),
                        backend=prev.backend if reuse_backend else None,
                        initialized=prev.initialized if reuse_backend else False,
                        available_models=list(prev.available_models) if reuse_backend else [],
                        success_count=prev.success_count if prev else 0,
                        error_count=prev.error_count if prev else 0,
                        last_used_at=prev.last_used_at if prev else None,
                    )
                )

        if not slots:
            env_cookie = (os.environ.get("GEMINI_WEB_COOKIE") or "").strip()
            if env_cookie:
                parsed = _parse_cookie_input(cookie_header=env_cookie)
                if parsed:
                    slots.append(
                        AccountSlot(
                            name="env-account",
                            cookies=parsed,
                            transport="api",
                            authuser=int(os.environ.get("GEMINI_WEB_AUTHUSER", "0") or 0),
                        )
                    )

        kept_ids = {id(s.backend) for s in slots if s.backend is not None}
        removed_backends = [
            s.backend for s in self.slots if s.backend is not None and id(s.backend) not in kept_ids
        ]
        return slots, removed_backends

    def reload_accounts(self) -> int:
        slots, _removed = self._build_slots_from_disk()
        self.slots = slots
        return len(slots)

    async def areload_accounts(self) -> int:
        async with self._lock:
            slots, removed_backends = self._build_slots_from_disk()
            self.slots = slots
        if removed_backends:
            await asyncio.gather(*(b.aclose() for b in removed_backends), return_exceptions=True)
        return len(self.slots)

    async def _reset_backend(self, slot: AccountSlot) -> None:
        backend = slot.backend
        slot.backend = None
        slot.initialized = False
        if backend is not None:
            try:
                await asyncio.wait_for(backend.aclose(), timeout=8.0)
            except Exception:
                pass

    async def _ensure_backend(self, slot: AccountSlot) -> AccountBackend:
        if slot.backend is not None and slot.initialized:
            return slot.backend

        if slot.backend is None:
            if slot.transport == "browser":
                from gemini_web.browser.browser_backend import BrowserBackend

                profile_dir = slot.profile_dir or (self.accounts_path.parent / "profiles" / slot.name)
                slot.backend = BrowserBackend(
                    name=slot.name,
                    profile_dir=profile_dir,
                    authuser=slot.authuser,
                    default_model=slot.default_model,
                    browser_opts=slot.browser_opts,
                )
            else:
                from gemini_web.browser.api_backend import ApiBackend

                slot.backend = ApiBackend(
                    name=slot.name,
                    cookies=slot.cookies,
                    authuser=slot.authuser,
                    default_model=slot.default_model,
                    proxy=slot.proxy,
                    accounts_path=self.accounts_path,
                    profile_dir=slot.profile_dir,
                )

        await slot.backend.ensure_ready()
        slot.initialized = True
        slot.last_error = None
        slot.available_models = slot.backend.available_models()
        return slot.backend

    def supports_native_uploads(self, session_id: str) -> bool:
        sess = self.sessions.get(session_id)
        if sess is None:
            return False
        slot = self._get_slot(sess.account_name)
        if slot is not None and slot.backend is not None:
            return bool(slot.backend.supports_native_uploads)
        return sess.transport == "browser"

    def _ordered_candidates(self) -> list[AccountSlot]:
        now = time.time()
        enabled = [s for s in self.slots if s.enabled]
        if not enabled:
            return []
        rotated = enabled[self._rr_index % len(enabled) :] + enabled[: self._rr_index % len(enabled)]
        self._rr_index = (self._rr_index + 1) % len(enabled)
        ready = [s for s in rotated if s.cooldown_until <= now]
        cooling = [s for s in rotated if s.cooldown_until > now]
        return ready + cooling

    async def create_session(
        self,
        workspace_dir: str,
        model: str | None = None,
        account_name: str | None = None,
    ) -> NeonSession:
        async with self._lock:
            if not self.slots:
                self.reload_accounts()
            if not self.slots:
                raise RuntimeError(
                    f"No configured Gemini Web accounts found in {self.accounts_path}. "
                    "Run `grab_cookies.py --name web-account-1` to set up a browser profile."
                )

            if account_name:
                candidates = [s for s in self.slots if s.name == account_name and s.enabled]
                if not candidates:
                    raise RuntimeError(f"Requested account {account_name!r} not found or disabled.")
            else:
                candidates = self._ordered_candidates()

            errors: list[str] = []
            for slot in candidates:
                try:
                    backend = await self._ensure_backend(slot)
                    chat = await backend.new_chat(model or slot.default_model)
                    sid = f"neon-{uuid.uuid4().hex[:10]}"
                    session = NeonSession(
                        session_id=sid,
                        account_name=slot.name,
                        workspace_dir=str(Path(workspace_dir).resolve()),
                        model=chat.model,
                        chat=chat,
                        transport=backend.transport,
                    )
                    self.sessions[sid] = session
                    self.save_session(sid)
                    return session
                except Exception as exc:
                    cat, cd, reset = _classify_error(exc)
                    if reset:
                        await self._reset_backend(slot)
                    slot.error_count += 1
                    slot.last_error = f"{cat}: {exc}"
                    slot.cooldown_until = time.time() + cd
                    errors.append(f"{slot.name}: {exc}")

            raise RuntimeError("All Gemini Web accounts failed to initialize: " + " | ".join(errors))

    def get_session(self, session_id: str) -> NeonSession:
        session = self.sessions.get(session_id)
        if not session:
            raise KeyError(f"Unknown session_id: {session_id}")
        return session

    async def get_or_restore_session(self, session_id: str) -> NeonSession:
        existing = self.sessions.get(session_id)
        if existing is not None:
            return existing

        async with self._lock:
            existing = self.sessions.get(session_id)
            if existing is not None:
                return existing

            rec = self._persisted_sessions.get(session_id)
            if rec is None:
                raise KeyError(f"Unknown session_id: {session_id}")

            if not self.slots:
                self.reload_accounts()

            account_name = str(rec.get("account_name") or "")
            slot = next((s for s in self.slots if s.name == account_name and s.enabled), None)
            if slot is None:
                raise RuntimeError(
                    f"Persisted session {session_id!r} references unavailable or disabled account {account_name!r}."
                )

            backend = await self._ensure_backend(slot)
            saved_model = str(rec.get("model") or slot.default_model)
            chat = await backend.restore_chat(saved_model, rec)

            raw_ledger = rec.get("ingest_ledger")
            ledger = dict(raw_ledger) if isinstance(raw_ledger, dict) else {}
            session = NeonSession(
                session_id=session_id,
                account_name=slot.name,
                workspace_dir=str(rec.get("workspace_dir") or ""),
                model=chat.model,
                chat=chat,
                transport=backend.transport,
                created_at=float(rec.get("created_at") or time.time()),
                updated_at=float(rec.get("updated_at") or time.time()),
                turns=int(rec.get("turns") or 0),
                ingest_ledger=ledger,
            )
            self.sessions[session_id] = session
            return session

    async def send_with_failover(
        self,
        session_id: str,
        prompt: str,
        *,
        files: list[Path] | None = None,
        thinking_level: str | None = None,
        timeout: float = 300.0,
    ) -> tuple[Reply, NeonSession, bool]:
        session = await self.get_or_restore_session(session_id)
        primary_slot = self._get_slot(session.account_name)

        async def _attempt_primary(send_prompt: str) -> Reply:
            try:
                return await session.chat.send(
                    send_prompt,
                    files=files,
                    thinking_level=thinking_level,
                    timeout=timeout,
                )
            except TransientBackendError as exc:
                if not exc.submitted:
                    await asyncio.sleep(1.5)
                    return await session.chat.send(
                        send_prompt,
                        files=files,
                        thinking_level=thinking_level,
                        timeout=timeout,
                    )
                raise

        try:
            try:
                resp = await _attempt_primary(prompt)
            except ChatGoneError:
                # Chat deleted or Apps Activity off: open fresh chat on SAME account with system note
                if primary_slot is None:
                    raise
                async with self._lock:
                    backend = await self._ensure_backend(primary_slot)
                    session.chat = await backend.new_chat(session.model)
                    session.ingest_ledger.clear()
                note_prompt = (
                    f"[System note: Prior chat URL for session {session.session_id} was unavailable; "
                    f"started a fresh chat on the same account.]\n\n{prompt}"
                )
                resp = await _attempt_primary(note_prompt)

            if primary_slot is not None:
                primary_slot.success_count += 1
                primary_slot.last_used_at = time.time()
                primary_slot.last_error = None
            session.turns += 1
            self.save_session(session.session_id)
            return (resp, session, False)

        except Exception as primary_exc:
            category, cooldown_sec, reset_backend = _classify_error(primary_exc)
            failed_account = session.account_name
            if primary_slot is not None:
                primary_slot.error_count += 1
                primary_slot.last_error = f"{category}: {primary_exc}"
                primary_slot.cooldown_until = time.time() + cooldown_sec
                if reset_backend:
                    await self._reset_backend(primary_slot)

            # Never double-submit a prompt that was already submitted to the primary account
            if isinstance(primary_exc, TransientBackendError) and primary_exc.submitted:
                raise RuntimeError(
                    f"Gemini Web turn on account {failed_account!r} failed after submit ({primary_exc}); "
                    "not resubmitting to avoid duplicate prompts."
                ) from primary_exc

            now = time.time()
            backups = [
                s
                for s in self.slots
                if s.enabled and s.name != failed_account and s.cooldown_until <= now
            ]
            if not backups:
                raise RuntimeError(
                    f"Gemini Web send failed on account {failed_account!r} ({category}: {primary_exc}) "
                    "and no healthy backup account is available."
                ) from primary_exc

            backup_slot = backups[0]
            try:
                async with self._lock:
                    backend = await self._ensure_backend(backup_slot)
                    new_chat = await backend.new_chat(session.model)
                    session.account_name = backup_slot.name
                    session.chat = new_chat
                    session.model = new_chat.model
                    session.transport = backend.transport
                    session.ingest_ledger.clear()

                retry_prompt = prompt
                if session.turns > 0:
                    retry_prompt = (
                        f"[System note: Session {session.session_id} (workspace: {session.workspace_dir}) "
                        f"failed over to a fresh chat on backup account after {session.turns} prior turn(s). "
                        f"Continue seamlessly with the request below.]\n\n{prompt}"
                    )

                resp = await session.chat.send(
                    retry_prompt,
                    files=files,
                    thinking_level=thinking_level,
                    timeout=timeout,
                )
                backup_slot.success_count += 1
                backup_slot.last_used_at = time.time()
                backup_slot.last_error = None
                session.turns += 1
                self.save_session(session.session_id)
                return (resp, session, True)
            except Exception as backup_exc:
                b_cat, b_cd, b_reset = _classify_error(backup_exc)
                backup_slot.error_count += 1
                backup_slot.last_error = f"{b_cat}: {backup_exc}"
                backup_slot.cooldown_until = time.time() + b_cd
                if b_reset:
                    await self._reset_backend(backup_slot)
                raise RuntimeError(
                    f"Gemini Web send failed on primary account {failed_account!r} ({category}: {primary_exc}) "
                    f"and failover account {backup_slot.name!r} ({b_cat}: {backup_exc})."
                ) from backup_exc

    async def send_staged(
        self,
        session_id: str,
        prompt: str,
        *,
        attachments: list[AttachmentSpec] | None = None,
        thinking_level: str | None = None,
        timeout: float = 300.0,
        ingest_mode: str = "auto",
        max_ingest_mb: float = 2.5,
    ) -> tuple[Reply, NeonSession, bool]:
        """Plan and execute single-stage or multi-stage receipt-verified ingestion with all-or-nothing failover."""
        session = await self.get_or_restore_session(session_id)
        if not self.supports_native_uploads(session.session_id):
            raw_files = [spec.path for spec in (attachments or [])] or None
            return await self.send_with_failover(
                session.session_id,
                prompt,
                files=raw_files,
                thinking_level=thinking_level,
                timeout=timeout,
            )

        limits = IngestLimits(
            max_total_ingest_bytes=max(500_000, int(max_ingest_mb * 1_000_000)),
        )
        mode_norm = ingest_mode if ingest_mode in ("auto", "full", "compact", "outline") else "auto"

        async def _execute_plan_on_current_chat(
            workspace: IngestWorkspace,
            cur_prompt: str,
            cur_ledger: dict[str, dict[str, Any]],
        ) -> tuple[Reply, dict[str, Any], dict[str, dict[str, Any]]]:
            plan = plan_ingest(
                prompt=cur_prompt,
                attachments=attachments,
                workspace=workspace,
                limits=limits,
                ledger=cur_ledger,
                ingest_mode=mode_norm,  # type: ignore[arg-type]
            )
            all_expected: list[str] = []
            all_missing: list[str] = []
            adaptive_retries = 0
            final_reply: Reply | None = None

            async def _send_one_stage(stage: IngestStage) -> Reply:
                stage_thinking = "low" if not stage.is_final else thinking_level
                send_kwargs: dict[str, Any] = {
                    "files": stage.files or None,
                    "thinking_level": stage_thinking,
                    "timeout": timeout,
                }
                if stage.preferred_model is not None and session.transport == "browser":
                    send_kwargs["model_override"] = stage.preferred_model
                try:
                    return await session.chat.send(stage.prompt, **send_kwargs)
                except TransientBackendError as exc:
                    if not exc.submitted:
                        await asyncio.sleep(1.5)
                        return await session.chat.send(stage.prompt, **send_kwargs)
                    raise

            for stage in plan.stages:
                reply = await _send_one_stage(stage)
                session.turns += 1
                self.save_session(session.session_id)

                if stage.expected_receipts:
                    all_expected.extend(stage.expected_receipts)
                    ok, _, missing = verify_receipts(reply.text, stage.expected_receipts)
                    if not ok:
                        if not stage.is_final:
                            # Adaptive recovery: split truncated part(s) in half and re-send once
                            missing_set = set(missing)
                            to_split = [p for p in stage.parts if p.receipt.upper() in missing_set]
                            recovery_parts = []
                            for mp in to_split:
                                recovery_parts.extend(split_part_in_half(mp, workspace.root))
                            if recovery_parts and len(recovery_parts) <= limits.max_files_per_turn:
                                adaptive_retries += 1
                                rec_codes = [rp.receipt for rp in recovery_parts]
                                rec_stage = IngestStage(
                                    stage_index=stage.stage_index,
                                    total_stages=stage.total_stages,
                                    prompt=(
                                        "Some parts from the previous batch appeared truncated. "
                                        "Ingest these smaller replacement parts into context. "
                                        f"Reply ONLY with: ACK_RECOVERY {' '.join(rec_codes)}"
                                    ),
                                    files=[rp.path for rp in recovery_parts],
                                    parts=recovery_parts,
                                    is_final=False,
                                    preferred_model=stage.preferred_model,
                                    expected_receipts=rec_codes,
                                )
                                rec_reply = await _send_one_stage(rec_stage)
                                session.turns += 1
                                self.save_session(session.session_id)
                                rec_ok, _, rec_missing = verify_receipts(rec_reply.text, rec_codes)
                                if not rec_ok:
                                    all_missing.extend(rec_missing)
                                    plan.warnings.append(
                                        f"Stage {stage.stage_index}: adaptive split still missing receipts {rec_missing}"
                                    )
                            else:
                                all_missing.extend(missing)
                                plan.warnings.append(
                                    f"Stage {stage.stage_index}: missing receipts {missing} (possible truncation)"
                                )
                        else:
                            all_missing.extend(missing)
                            plan.warnings.append(
                                f"Final stage: missing receipts {missing} (possible truncation or omitted RECEIPTS line)"
                            )

                if stage.is_final:
                    reply.text = strip_receipts_header(reply.text)
                    final_reply = reply

            assert final_reply is not None
            ingest_report = plan.summary_dict()
            ingest_report["receipts_expected"] = len(all_expected)
            ingest_report["receipts_verified"] = (len(all_missing) == 0) if all_expected else None
            if all_missing:
                ingest_report["missing_receipts"] = all_missing
            if adaptive_retries:
                ingest_report["adaptive_retries"] = adaptive_retries
            final_reply.meta = dict(final_reply.meta or {})
            final_reply.meta["ingest"] = ingest_report
            return (final_reply, ingest_report, plan.new_ledger_entries)

        primary_slot = self._get_slot(session.account_name)
        with IngestWorkspace() as ws:
            try:
                try:
                    resp, _, new_entries = await _execute_plan_on_current_chat(
                        ws, prompt, dict(session.ingest_ledger)
                    )
                except ChatGoneError:
                    if primary_slot is None:
                        raise
                    async with self._lock:
                        backend = await self._ensure_backend(primary_slot)
                        session.chat = await backend.new_chat(session.model)
                        session.ingest_ledger.clear()
                    note_prompt = (
                        f"[System note: Prior chat URL for session {session.session_id} was unavailable; "
                        f"started a fresh chat on the same account.]\n\n{prompt}"
                    )
                    resp, _, new_entries = await _execute_plan_on_current_chat(ws, note_prompt, {})

                if primary_slot is not None:
                    primary_slot.success_count += 1
                    primary_slot.last_used_at = time.time()
                    primary_slot.last_error = None
                session.ingest_ledger.update(new_entries)
                self.save_session(session.session_id)
                return (resp, session, False)

            except Exception as primary_exc:
                category, cooldown_sec, reset_backend = _classify_error(primary_exc)
                failed_account = session.account_name
                if primary_slot is not None:
                    primary_slot.error_count += 1
                    primary_slot.last_error = f"{category}: {primary_exc}"
                    primary_slot.cooldown_until = time.time() + cooldown_sec
                    if reset_backend:
                        await self._reset_backend(primary_slot)

                if isinstance(primary_exc, TransientBackendError) and primary_exc.submitted:
                    raise RuntimeError(
                        f"Gemini Web turn on account {failed_account!r} failed after submit ({primary_exc}); "
                        "not resubmitting to avoid duplicate prompts."
                    ) from primary_exc

                now = time.time()
                backups = [
                    s
                    for s in self.slots
                    if s.enabled and s.name != failed_account and s.cooldown_until <= now
                ]
                if not backups:
                    raise RuntimeError(
                        f"Gemini Web staged send failed on account {failed_account!r} ({category}: {primary_exc}) "
                        "and no healthy backup account is available."
                    ) from primary_exc

                backup_slot = backups[0]
                try:
                    async with self._lock:
                        backend = await self._ensure_backend(backup_slot)
                        new_chat = await backend.new_chat(session.model)
                        session.account_name = backup_slot.name
                        session.chat = new_chat
                        session.model = new_chat.model
                        session.transport = backend.transport
                        session.ingest_ledger.clear()

                    retry_prompt = prompt
                    if session.turns > 0:
                        retry_prompt = (
                            f"[System note: Session {session.session_id} (workspace: {session.workspace_dir}) "
                            f"failed over to a fresh chat on backup account; all attachments are re-uploaded cleanly.]\n\n{prompt}"
                        )
                    resp, _, new_entries = await _execute_plan_on_current_chat(ws, retry_prompt, {})
                    backup_slot.success_count += 1
                    backup_slot.last_used_at = time.time()
                    backup_slot.last_error = None
                    session.ingest_ledger.update(new_entries)
                    self.save_session(session.session_id)
                    return (resp, session, True)
                except Exception as backup_exc:
                    b_cat, b_cd, b_reset = _classify_error(backup_exc)
                    backup_slot.error_count += 1
                    backup_slot.last_error = f"{b_cat}: {backup_exc}"
                    backup_slot.cooldown_until = time.time() + b_cd
                    if b_reset:
                        await self._reset_backend(backup_slot)
                    raise RuntimeError(
                        f"Gemini Web staged send failed on primary account {failed_account!r} ({category}: {primary_exc}) "
                        f"and failover account {backup_slot.name!r} ({b_cat}: {backup_exc})."
                    ) from backup_exc

    def close_session(self, session_id: str) -> bool:
        removed_active = self.sessions.pop(session_id, None) is not None
        removed_persisted = self._persisted_sessions.pop(session_id, None) is not None
        if removed_persisted:
            self._write_persisted_sessions()
        return removed_active or removed_persisted

    def mark_account_cooldown(self, account_name: str, reason: str, seconds: int = 300) -> None:
        for slot in self.slots:
            if slot.name == account_name:
                slot.cooldown_until = time.time() + seconds
                slot.last_error = reason
                break

    async def aclose(self) -> None:
        backends = [s.backend for s in self.slots if s.backend is not None]
        for s in self.slots:
            s.backend = None
            s.initialized = False
        if backends:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(b.aclose() for b in backends), return_exceptions=True),
                    timeout=10.0,
                )
            except Exception:
                pass

    def status_summary(self) -> dict[str, Any]:
        now = time.time()
        return {
            "accounts_file": str(self.accounts_path),
            "sessions_file": str(self.sessions_path),
            "accounts": [
                {
                    "name": s.name,
                    "transport": s.transport,
                    "authuser": s.authuser,
                    "default_model": s.default_model,
                    "enabled": s.enabled,
                    "initialized": s.initialized,
                    "available_models": s.available_models,
                    "cooling_down_seconds": max(0, int(s.cooldown_until - now)),
                    "last_error": s.last_error,
                    "success_count": s.success_count,
                    "error_count": s.error_count,
                    "last_used_at": s.last_used_at,
                }
                for s in self.slots
            ],
            "active_sessions": [
                {
                    "session_id": sess.session_id,
                    "account": sess.account_name,
                    "transport": sess.transport,
                    "model": sess.model,
                    "workspace_dir": sess.workspace_dir,
                    "turns": sess.turns,
                }
                for sess in self.sessions.values()
            ],
            "persisted_sessions": [
                {
                    "session_id": rec.get("session_id", sid),
                    "account": rec.get("account_name"),
                    "transport": rec.get("transport", "browser"),
                    "model": rec.get("model"),
                    "workspace_dir": rec.get("workspace_dir"),
                    "turns": rec.get("turns", 0),
                    "chat_url": rec.get("chat_url"),
                    "created_at": rec.get("created_at"),
                    "updated_at": rec.get("updated_at"),
                }
                for sid, rec in self._persisted_sessions.items()
                if sid not in self.sessions
            ],
        }

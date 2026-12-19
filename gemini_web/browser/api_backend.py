"""Opt-in API transport backend wrapping gemini-webapi (PR #387) with lazy imports."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal

from gemini_web.browser.backend_base import (
    AuthBackendError,
    BackendError,
    QuotaBackendError,
    Reply,
    TransientBackendError,
)
from gemini_web.browser.profile_lock import ProfileLock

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


def _classify_api_error(exc: Exception, *, submitted: bool = False) -> BackendError:
    if isinstance(exc, BackendError):
        return exc
    msg = str(exc)
    low = msg.lower()
    if any(k in low for k in _QUOTA_ERROR_KEYWORDS):
        return QuotaBackendError(msg)
    if any(k in low for k in _AUTH_ERROR_KEYWORDS):
        return AuthBackendError(msg)
    return TransientBackendError(msg, submitted=submitted)


def _extract_serializable_metadata(chat: Any) -> list[Any] | dict[str, Any] | None:
    meta = getattr(chat, "metadata", None)
    if not isinstance(meta, (list, dict)):
        return None
    try:
        return json.loads(json.dumps(meta))
    except (TypeError, ValueError):
        return None


def _pick_api_model_name(client: Any, requested: str | None, fallback_default: str) -> str | None:
    target = (requested or fallback_default or "").strip()
    if not target or target.lower() in ("auto", "default", "unspecified"):
        return None
    try:
        models = client.list_models()
    except Exception:
        return target

    avail = [m for m in models if getattr(m, "is_available", True)]
    t_low = target.lower()
    for m in avail:
        names = [
            (m.model_name or "").lower(),
            (m.slug or "").lower(),
            (m.display_name or "").lower(),
            *[a.lower() for a in (m.aliases or [])],
        ]
        if t_low in names:
            return m.model_name
    for m in avail:
        hay = " ".join(
            [
                (m.model_name or "").lower(),
                (m.slug or "").lower(),
                (m.display_name or "").lower(),
                *[a.lower() for a in (m.aliases or [])],
            ]
        )
        if t_low in hay:
            return m.model_name
    return target


class ApiChat:
    """ChatHandle wrapping gemini_webapi ChatSession."""

    def __init__(self, chat: Any, model: str) -> None:
        self._chat = chat
        self.model = model

    async def send(
        self,
        prompt: str,
        *,
        files: list[Path] | None = None,
        thinking_level: str | None = None,
        timeout: float = 300.0,
    ) -> Reply:
        try:
            try:
                resp = await asyncio.wait_for(
                    self._chat.send_message(prompt, files=files, thinking_level=thinking_level),
                    timeout=timeout,
                )
            except Exception as first_exc:
                err_low = str(first_exc).lower()
                if any(k in err_low for k in ("botguard", "ssl", "wrong_version_number", "self signed")):
                    await asyncio.sleep(2)
                    resp = await asyncio.wait_for(
                        self._chat.send_message(prompt, files=files, thinking_level=thinking_level),
                        timeout=timeout,
                    )
                else:
                    raise
        except Exception as exc:
            raise _classify_api_error(exc, submitted=True) from exc

        text = getattr(resp, "text", "") or ""
        thoughts = getattr(resp, "thoughts", None)
        return Reply(text=text, thoughts=thoughts, meta={"transport": "api"})

    def persist(self) -> dict[str, Any]:
        return {
            "transport": "api",
            "chat_metadata": _extract_serializable_metadata(self._chat),
        }


class ApiBackend:
    """Opt-in cookie/HTTP transport backend using gemini-webapi (lazy imported)."""

    transport: Literal["browser", "api"] = "api"
    supports_native_uploads: bool = False

    def __init__(
        self,
        *,
        name: str,
        cookies: dict[str, str] | str | None,
        authuser: int = 0,
        default_model: str = "neon",
        proxy: str | None = None,
        accounts_path: Path | None = None,
        profile_dir: Path | None = None,
    ) -> None:
        self.name = name
        self.cookies = cookies
        self.authuser = authuser
        self.default_model = default_model
        self.proxy = proxy
        self.accounts_path = accounts_path
        self.profile_dir = profile_dir
        self._client: Any = None
        self._available_models: list[str] = []

    def available_models(self) -> list[str]:
        return list(self._available_models)

    async def _refresh_cookies_from_profile(self) -> bool:
        if self.profile_dir is None or not self.profile_dir.is_dir():
            return False
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return False

        lock = ProfileLock(self.profile_dir)
        try:
            lock.acquire()
        except Exception:
            return False

        cookie_header = ""
        authuser = self.authuser
        try:
            async with async_playwright() as p:
                ctx = None
                for channel in ("chrome", "msedge"):
                    try:
                        ctx = await p.chromium.launch_persistent_context(
                            user_data_dir=str(self.profile_dir),
                            channel=channel,
                            headless=True,
                            args=["--disable-blink-features=AutomationControlled"],
                            ignore_default_args=["--enable-automation"],
                        )
                        break
                    except Exception:
                        continue
                if ctx is None:
                    return False
                try:
                    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    target_url = (
                        f"https://gemini.google.com/u/{self.authuser}/app"
                        if self.authuser
                        else "https://gemini.google.com/app"
                    )
                    await page.goto(target_url, wait_until="commit", timeout=45000)
                    await asyncio.sleep(4)
                    url = page.url or ""
                    if "accounts.google.com" in url:
                        return False
                    cookies = await ctx.cookies(["https://gemini.google.com", "https://www.google.com"])
                    by_name = {c["name"]: c["value"] for c in cookies if c.get("name") and c.get("value")}
                    if "__Secure-1PSID" not in by_name or "__Secure-1PSIDTS" not in by_name:
                        return False
                    cookie_header = "; ".join(f"{k}={v}" for k, v in by_name.items())
                    m = re.search(r"/u/(\d+)/", url)
                    if m:
                        authuser = int(m.group(1))
                finally:
                    await ctx.close()
        finally:
            lock.release()

        if not cookie_header:
            return False

        self.cookies = cookie_header
        self.authuser = authuser

        cache_dir = Path(tempfile.gettempdir()) / "gemini_webapi"
        if cache_dir.is_dir():
            for f in cache_dir.glob("*"):
                try:
                    f.unlink()
                except OSError:
                    pass

        if self.accounts_path and self.accounts_path.is_file():
            try:
                data = json.loads(self.accounts_path.read_text(encoding="utf-8"))
                for acc in data.get("accounts", []):
                    if acc.get("name") == self.name:
                        acc["cookie_header"] = cookie_header
                        acc["authuser"] = authuser
                        break
                tmp_path = self.accounts_path.with_name(f"{self.accounts_path.name}.tmp")
                tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                os.replace(tmp_path, self.accounts_path)
            except Exception:
                pass
        return True

    def _is_unauthenticated(self, client: Any) -> bool:
        try:
            from gemini_webapi.constants import AccountStatus
        except ImportError:
            AccountStatus = None
        status = getattr(client, "account_status", None)
        if AccountStatus is not None and status == AccountStatus.UNAUTHENTICATED:
            return True
        if str(status).upper().endswith("UNAUTHENTICATED"):
            return True
        try:
            models = [m.model_name for m in client.list_models() if getattr(m, "is_available", True)]
            if models == ["gemini-auto"]:
                return True
        except Exception:
            pass
        return False

    async def ensure_ready(self) -> None:
        if self._client is not None:
            return
        if not self.cookies:
            raise AuthBackendError(f"API backend for account {self.name!r} has no cookies configured.")

        try:
            import sys
            from loguru import logger
            logger.remove()
            logger.add(sys.stderr, level="WARNING")
        except Exception:
            pass

        from gemini_webapi import GeminiClient

        for attempt in range(2):
            client = GeminiClient(
                cookies=self.cookies,
                proxy=self.proxy,
                authuser=self.authuser,
                timezone="Africa/Cairo",
            )
            try:
                await asyncio.wait_for(
                    client.init(
                        timeout=55,
                        auto_close=False,
                        auto_refresh=True,
                        verbose=False,
                        authuser=self.authuser,
                    ),
                    timeout=60,
                )
            except asyncio.TimeoutError as exc:
                try:
                    await client.close()
                except Exception:
                    pass
                raise AuthBackendError("Gemini Web API init timed out (cookies expired or rejected).") from exc
            except Exception as exc:
                err_low = str(exc).lower()
                try:
                    await client.close()
                except Exception:
                    pass
                if attempt == 0 and any(
                    k in err_low for k in ("ssl", "self signed", "wrong_version_number", "curl: (35)", "curl: (60)")
                ):
                    await asyncio.sleep(2)
                    continue
                raise _classify_api_error(exc, submitted=False) from exc

            if not self._is_unauthenticated(client):
                self._client = client
                try:
                    self._available_models = [
                        f"{m.model_name} ({m.display_name})"
                        for m in client.list_models()
                        if getattr(m, "is_available", True)
                    ]
                except Exception:
                    self._available_models = []
                return

            try:
                await client.close()
            except Exception:
                pass
            if attempt == 0 and await self._refresh_cookies_from_profile():
                continue
            raise AuthBackendError(
                f"Cookies expired or unauthenticated for account {self.name!r}. "
                f"Run `grab_cookies.py --name {self.name}` to sign in again."
            )

        raise AuthBackendError(f"Failed to authenticate API account {self.name!r}.")

    async def new_chat(self, model: str) -> ApiChat:
        await self.ensure_ready()
        resolved = _pick_api_model_name(self._client, model, self.default_model)
        chat = self._client.start_chat(model=resolved) if resolved else self._client.start_chat()
        return ApiChat(chat=chat, model=resolved or "default")

    async def restore_chat(self, model: str, persisted: dict[str, Any]) -> ApiChat:
        await self.ensure_ready()
        resolved = _pick_api_model_name(self._client, model, self.default_model)
        saved_metadata = persisted.get("chat_metadata")
        start_kwargs: dict[str, Any] = {}
        if resolved:
            start_kwargs["model"] = resolved
        if saved_metadata is not None:
            start_kwargs["metadata"] = saved_metadata
        try:
            chat = self._client.start_chat(**start_kwargs)
        except TypeError:
            start_kwargs.pop("metadata", None)
            chat = self._client.start_chat(**start_kwargs)
        return ApiChat(chat=chat, model=resolved or "default")

    async def aclose(self) -> None:
        if self._client is not None:
            client = self._client
            self._client = None
            try:
                await client.close()
            except Exception:
                pass

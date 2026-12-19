"""Persistent Playwright Chrome transport backend for Gemini Web (Neon / Hydrogen / Auto)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

ProgressCallback = Callable[[str], Awaitable[None]]

from gemini_web.browser.backend_base import (
    AuthBackendError,
    BackendError,
    ChatGoneError,
    ProfileLockedError,
    QuotaBackendError,
    Reply,
    TransientBackendError,
)
from gemini_web.browser.gemini_dom import (
    INIT_SCRIPT,
    SELECTORS,
    extract_chat_id,
    is_valid_chat_url,
    match_model_tokens,
    match_thinking_tokens,
    normalize_ui_text,
    strip_url_query,
)
from gemini_web.browser.profile_lock import ProfileLock, cleanup_orphan_chrome

MAX_INLINE_PROMPT_CHARS = 12_000
MAX_FILES_PER_TURN = 10
_UPLOAD_ERROR_KEYWORDS = (
    "could not be uploaded",
    "only upload 10",
    "too large",
    "upload failed",
    "unsupported file",
    "file type not supported",
)
_CONSUMED_FAULTS: set[str] = set()


def _check_fault_injection(account_name: str, phase: str) -> None:
    """Test-only fault injection via GEMINI_WEB_FAULT=<account>:<kind>[:once]."""
    raw = (os.environ.get("GEMINI_WEB_FAULT") or "").strip()
    if not raw:
        return
    parts = raw.split(":")
    if len(parts) < 2:
        return
    target_acc, kind = parts[0].strip(), parts[1].strip().lower()
    once = len(parts) >= 3 and parts[2].strip().lower() == "once"
    if target_acc not in (account_name, "*"):
        return
    key = f"{target_acc}:{kind}:{phase}"
    if once and key in _CONSUMED_FAULTS:
        return

    if phase == "pre":
        if kind == "quota":
            if once:
                _CONSUMED_FAULTS.add(key)
            raise QuotaBackendError(f"[injected] Quota exceeded on {account_name}")
        if kind == "auth":
            if once:
                _CONSUMED_FAULTS.add(key)
            raise AuthBackendError(f"[injected] Auth expired on {account_name}")
        if kind == "transient_pre":
            if once:
                _CONSUMED_FAULTS.add(key)
            raise TransientBackendError(f"[injected] Pre-submit error on {account_name}", submitted=False)
        if kind == "gone":
            if once:
                _CONSUMED_FAULTS.add(key)
            raise ChatGoneError(f"[injected] Chat URL gone on {account_name}")
    elif phase == "post" and kind == "transient_post":
        if once:
            _CONSUMED_FAULTS.add(key)
        raise TransientBackendError(f"[injected] Post-submit interruption on {account_name}", submitted=True)


async def _resolve_locator(root: Any, key: str, selector_hits: dict[str, int]) -> Any:
    """Return the first matching Playwright locator for SELECTORS[key], recording hit index."""
    cands = SELECTORS[key]
    for idx, css in enumerate(cands):
        loc = root.locator(css).first
        try:
            if await loc.count() > 0:
                selector_hits[key] = idx
                return loc
        except Exception:
            continue
    return root.locator(cands[0]).first


async def _sleep_or_cancel(delay: float, cancel_event: asyncio.Event | None) -> bool:
    """Sleep up to delay seconds; return True immediately if cancel_event is set."""
    if cancel_event is None:
        await asyncio.sleep(delay)
        return False
    if cancel_event.is_set():
        return True
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=delay)
        return True
    except asyncio.TimeoutError:
        return False


async def _emit_progress(progress_cb: ProgressCallback | None, message: str) -> None:
    if progress_cb is None:
        return
    try:
        await progress_cb(message)
    except Exception:
        pass


class BrowserRuntime:
    """Long-lived persistent Chrome runtime owned by one AccountSlot."""

    def __init__(
        self,
        *,
        account_name: str,
        profile_dir: Path,
        authuser: int = 0,
        headless_mode: str = "new",
        channel: str = "chrome",
        force_english_ui: bool = True,
        logs_dir: Path | None = None,
    ) -> None:
        self.account_name = account_name
        self.profile_dir = Path(profile_dir).resolve()
        self.authuser = authuser
        self.headless_mode = headless_mode  # "new" | "offscreen" | "headed"
        self.channel = channel
        self.force_english_ui = force_english_ui
        self.logs_dir = logs_dir or (self.profile_dir.parent.parent / "logs" / "failures")

        self.lock = ProfileLock(self.profile_dir)
        self.send_lock = asyncio.Lock()
        self._pw: Any = None
        self._ctx: Any = None
        self._page: Any = None
        self.launch_count: int = 0
        self.discovered_models: list[str] = []

    def base_app_url(self) -> str:
        base = (
            f"https://gemini.google.com/u/{self.authuser}/app"
            if self.authuser
            else "https://gemini.google.com/app"
        )
        return f"{base}?hl=en" if self.force_english_ui else base

    def with_lang_param(self, url: str) -> str:
        clean = strip_url_query(url)
        return f"{clean}?hl=en" if self.force_english_ui else clean

    def is_alive(self) -> bool:
        if self._ctx is None or self._page is None:
            return False
        try:
            if self._page.is_closed():
                return False
            # Accessing pages list throws if browser process died
            _ = self._ctx.pages
            return True
        except Exception:
            return False

    async def start(self) -> None:
        if self.is_alive():
            return
        await self._close_browser_only()

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        if not self.lock.is_held:
            self.lock.acquire()

        await asyncio.to_thread(cleanup_orphan_chrome, self.profile_dir)

        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()

        modes_to_try = [self.headless_mode]
        if self.headless_mode == "new":
            modes_to_try.append("offscreen")

        channels_to_try = list(dict.fromkeys((self.channel, "chrome", "msedge")))
        last_exc: Exception | None = None
        last_auth_exc: AuthBackendError | None = None

        try:
            for mode in modes_to_try:
                for ch in channels_to_try:
                    args = [
                        "--disable-blink-features=AutomationControlled",
                        "--disable-features=Translate,CalculateNativeWinOcclusion",
                        "--disable-background-timer-throttling",
                        "--disable-backgrounding-occluded-windows",
                        "--disable-renderer-backgrounding",
                        "--window-size=1440,1000",
                    ]
                    if self.force_english_ui:
                        args.append("--lang=en-US")
                    if mode == "new":
                        args.append("--headless=new")
                    elif mode == "offscreen":
                        args.append("--window-position=-32000,-32000")

                    try:
                        self._ctx = await self._pw.chromium.launch_persistent_context(
                            user_data_dir=str(self.profile_dir),
                            channel=ch,
                            headless=False,
                            viewport={"width": 1440, "height": 1000},
                            args=args,
                            ignore_default_args=["--enable-automation"],
                            locale="en-US" if self.force_english_ui else None,
                        )
                        self.launch_count += 1
                        await self._ctx.add_init_script(INIT_SCRIPT)
                        self._page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
                        await self._verify_home_ready()
                        return
                    except AuthBackendError as auth_exc:
                        last_auth_exc = auth_exc
                        await self._close_context_only()
                        if mode == "new" and "offscreen" in modes_to_try:
                            # Retry once in offscreen headed mode in case headless triggered auth gate
                            break
                        raise
                    except Exception as exc:
                        last_exc = exc
                        await self._close_context_only()
                        continue
        except AuthBackendError:
            await self._close_browser_only()
            self.lock.release()
            raise

        await self._close_browser_only()
        self.lock.release()
        if last_auth_exc is not None:
            raise last_auth_exc
        raise TransientBackendError(
            f"Failed to launch Chrome for account {self.account_name!r}: {last_exc}",
            submitted=False,
        )

    async def _verify_home_ready(self) -> None:
        assert self._page is not None
        await self._page.goto(self.base_app_url(), wait_until="commit", timeout=60_000)
        try:
            await self._page.wait_for_selector(SELECTORS["editor"][0], timeout=45_000)
        except Exception as exc:
            url = self._page.url or ""
            if "accounts.google.com" in url or "ServiceLogin" in url:
                raise AuthBackendError(
                    f"Account {self.account_name!r} is signed out ({url}). "
                    f"Run `grab_cookies.py --name {self.account_name}` to sign in."
                ) from exc
            await self.save_forensics(self._page, "startup", exc)
            raise TransientBackendError(
                f"Gemini Web editor did not load for {self.account_name!r} (url={url}): {exc}",
                submitted=False,
            ) from exc

        url = self._page.url or ""
        if "accounts.google.com" in url:
            raise AuthBackendError(
                f"Account {self.account_name!r} redirected to Google login. "
                f"Run `grab_cookies.py --name {self.account_name}`."
            )
        has_signin = await self._page.evaluate(
            '() => !!document.querySelector(\'a[href*="accounts.google.com/ServiceLogin"]\')'
        )
        if has_signin:
            raise AuthBackendError(
                f"Account {self.account_name!r} appears signed out (Sign-in link visible). "
                f"Run `grab_cookies.py --name {self.account_name}`."
            )

        # Best-effort discover current models from picker menu
        try:
            await self._page.wait_for_selector(SELECTORS["mode_picker_btn"][0], timeout=6_000)
            picker = self._page.locator(SELECTORS["mode_picker_btn"][0]).first
            await picker.click(timeout=5_000)
            await asyncio.sleep(0.6)
            items = await self._page.evaluate(
                """() => Array.from(document.querySelectorAll('gem-menu-item[role="menuitemradio"]'))
                .map(el => (el.innerText || '').trim().replace(/\\s+/g, ' '))
                .filter(Boolean)"""
            )
            self.discovered_models = items
            await self._page.keyboard.press("Escape")
            await asyncio.sleep(0.2)
        except Exception:
            pass

    async def get_page(self) -> Any:
        if not self.is_alive():
            await self.start()
        return self._page

    async def save_forensics(self, page: Any, phase: str, exc: Exception) -> None:
        try:
            ts = time.strftime("%Y%m%d-%H%M%S")
            d = self.logs_dir / f"{ts}-{self.account_name}-{phase}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "error.txt").write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
            if page is not None and not page.is_closed():
                try:
                    await page.screenshot(path=str(d / "screenshot.png"), timeout=5_000)
                except Exception:
                    pass
                try:
                    st = await page.evaluate("() => window.__gwm ? window.__gwm.state() : { url: location.href }")
                    (d / "state.json").write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
        except Exception:
            pass

    async def _close_context_only(self) -> None:
        if self._ctx is not None:
            ctx = self._ctx
            self._ctx = None
            self._page = None
            try:
                await asyncio.wait_for(ctx.close(), timeout=8.0)
            except Exception:
                pass

    async def _close_browser_only(self) -> None:
        await self._close_context_only()
        if self._pw is not None:
            pw = self._pw
            self._pw = None
            try:
                await asyncio.wait_for(pw.stop(), timeout=5.0)
            except Exception:
                pass

    async def _try_click_stop(self, page: Any, selector_hits: dict[str, int] | None = None) -> bool:
        """Best-effort click on Gemini's Stop button to halt in-flight generation."""
        hits = selector_hits if selector_hits is not None else {}
        for idx, css in enumerate(SELECTORS["stop_btn"]):
            loc = page.locator(css).first
            try:
                if await loc.count() == 0:
                    continue
                if hasattr(loc, "is_visible") and not await loc.is_visible():
                    continue
                hits["stop_btn"] = idx
                await loc.click(timeout=3_000)
                return True
            except Exception:
                continue
        return False

    async def _insert_connector_mention(
        self,
        page: Any,
        connector_name: str,
        selector_hits: dict[str, int] | None = None,
    ) -> bool:
        """Type @<connector_name> via real keystrokes and select matching autocomplete option if shown."""
        clean_name = (connector_name or "").lstrip("@").strip()
        if not clean_name:
            return False

        hits = selector_hits if selector_hits is not None else {}
        editor = await _resolve_locator(page, "editor", hits)
        await editor.click(timeout=8_000)
        await editor.evaluate(
            """(el) => {
                el.focus();
                if ((el.innerText || '').trim().length > 0) {
                    document.execCommand('selectAll', false, null);
                    document.execCommand('delete', false, null);
                }
            }"""
        )

        # Real keystrokes so Gemini Web's @ mention autocomplete triggers
        await page.keyboard.type(f"@{clean_name}", delay=25)

        target_low = clean_name.lower()
        selected = False
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            for idx, css in enumerate(SELECTORS["connector_menu_items"]):
                items = page.locator(css)
                try:
                    count = await items.count()
                except Exception:
                    continue
                for i in range(count):
                    el = items.nth(i)
                    try:
                        if not await el.is_visible():
                            continue
                        text = (await el.inner_text() or "").strip()
                    except Exception:
                        continue
                    if target_low in text.lower():
                        hits["connector_menu_items"] = idx
                        try:
                            await el.click(timeout=3_000)
                            selected = True
                        except Exception:
                            try:
                                await page.keyboard.press("Enter")
                                selected = True
                            except Exception:
                                pass
                        break
                if selected:
                    break
            if selected:
                break
            await asyncio.sleep(0.15)

        if not selected:
            await page.keyboard.type(" ", delay=10)
        else:
            await asyncio.sleep(0.15)
        return selected

    async def _wait_for_response(
        self,
        page: Any,
        *,
        before: dict[str, Any],
        net_error: list[tuple[int, str]],
        timeout: float,
        thinking_level: str | None = None,
        connector_name: str | None = None,
        cancel_event: asyncio.Event | None = None,
        progress_cb: ProgressCallback | None = None,
        selector_hits: dict[str, int] | None = None,
    ) -> int:
        """Poll Gemini Web until response finishes, auto-approving connector prompts and honoring cancel_event."""
        hits = selector_hits if selector_hits is not None else {}
        effective_timeout = max(timeout, 600.0) if (thinking_level == "high") else timeout
        deadline = time.monotonic() + effective_timeout
        prev_len = -1
        stable_polls = 0
        connector_allows_clicked = 0
        last_allow_probe = time.monotonic()
        emitted_thinking = False

        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                await self._try_click_stop(page, hits)
                raise asyncio.CancelledError("Cancelled by caller")

            # Check network errors first
            for status, url in net_error:
                if status == 429:
                    raise QuotaBackendError(f"Gemini Web returned HTTP 429 on {url}")
                if status in (401, 403):
                    raise AuthBackendError(f"Gemini Web returned HTTP {status} on {url}")

            st = await page.evaluate("() => window.__gwm.state()")

            if connector_name:
                now = time.monotonic()
                allow_visible = bool(st.get("allowPromptVisible"))
                if allow_visible or (now - last_allow_probe >= 1.2):
                    last_allow_probe = now
                    try:
                        click_res = await page.evaluate("() => window.__gwm.clickAllowPrompt()")
                    except Exception:
                        click_res = None
                    if isinstance(click_res, dict) and click_res.get("clicked"):
                        connector_allows_clicked += 1
                        deadline = time.monotonic() + effective_timeout
                        stable_polls = 0
                        prev_len = -1
                        lbl = click_res.get("label") or "Allow"
                        await _emit_progress(progress_cb, f"Approved connector tool call ({lbl})...")
                        if await _sleep_or_cancel(0.4, cancel_event):
                            await self._try_click_stop(page, hits)
                            raise asyncio.CancelledError("Cancelled by caller")
                        continue

            if st.get("generating") and not emitted_thinking:
                emitted_thinking = True
                await _emit_progress(progress_cb, "Thinking...")

            if (
                st.get("error")
                and not st.get("generating")
                and not (connector_name and st.get("allowPromptVisible"))
                and st["responses"] <= before["responses"]
            ):
                err_txt = str(st["error"])
                err_low = err_txt.lower()
                if any(k in err_low for k in ("limit", "quota", "too many", "429")):
                    raise QuotaBackendError(f"Gemini Web UI error: {err_txt}")
                if any(k in err_low for k in ("sign in", "log in", "session expired")):
                    raise AuthBackendError(f"Gemini Web UI auth error: {err_txt}")
                raise TransientBackendError(f"Gemini Web UI error: {err_txt}", submitted=True)

            if (
                st["responses"] > before["responses"]
                and not st.get("generating")
                and not (connector_name and st.get("allowPromptVisible"))
                and st["hasActions"]
                and st["lastLen"] > 0
            ):
                if st["lastLen"] == prev_len and st["quietMs"] >= 1200:
                    stable_polls += 1
                    if stable_polls >= 2:
                        return connector_allows_clicked
                else:
                    stable_polls = 0
                    prev_len = st["lastLen"]

            if await _sleep_or_cancel(0.4, cancel_event):
                await self._try_click_stop(page, hits)
                raise asyncio.CancelledError("Cancelled by caller")

        raise TransientBackendError(
            f"Timed out after {effective_timeout:.0f}s waiting for Gemini Web response.",
            submitted=True,
        )

    async def aclose(self) -> None:
        await self._close_browser_only()
        self.lock.release()


class BrowserChat:
    """ChatHandle driving one Gemini Web conversation inside BrowserRuntime."""

    def __init__(
        self,
        runtime: BrowserRuntime,
        model: str,
        *,
        chat_url: str | None = None,
    ) -> None:
        self._runtime = runtime
        self.model = model
        self.chat_url: str | None = strip_url_query(chat_url) if is_valid_chat_url(chat_url) else None
        self.chat_id: str | None = extract_chat_id(self.chat_url) if self.chat_url else None

    def persist(self) -> dict[str, Any]:
        return {
            "transport": "browser",
            "chat_url": self.chat_url,
            "chat_id": self.chat_id,
        }

    async def _dismiss_overlays(self, page: Any) -> None:
        try:
            dialogs = page.locator("mat-dialog-container")
            if await dialogs.count() > 0:
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.2)
        except Exception:
            pass

    async def _ensure_on_chat_page(self, page: Any) -> None:
        current = strip_url_query(page.url or "").rstrip("/")
        if self.chat_url:
            target = self.chat_url.rstrip("/")
            if current != target:
                await page.goto(self._runtime.with_lang_param(self.chat_url), wait_until="commit", timeout=60_000)
                if "accounts.google.com" in (page.url or ""):
                    raise AuthBackendError(f"Account {self._runtime.account_name!r} signed out during restore.")
                await page.wait_for_selector(SELECTORS["editor"][0], timeout=45_000)
                # Wait for prior chat history (user-query) to hydrate so before-counts are accurate
                try:
                    await page.wait_for_selector("user-query", timeout=15_000)
                except Exception:
                    pass
                await asyncio.sleep(0.8)
                landed = strip_url_query(page.url or "").rstrip("/")
                if "accounts.google.com" in landed:
                    raise AuthBackendError(f"Account {self._runtime.account_name!r} signed out during restore.")
                if not is_valid_chat_url(landed):
                    raise ChatGoneError(
                        f"Saved chat URL {self.chat_url} redirected to {landed} (deleted or Gemini Apps Activity off)."
                    )
        else:
            # Fresh chat: if currently on an existing /app/<id> chat, navigate back to clean /app
            if is_valid_chat_url(current) or "gemini.google.com" not in current:
                await page.goto(self._runtime.base_app_url(), wait_until="commit", timeout=60_000)
                await page.wait_for_selector(SELECTORS["editor"][0], timeout=45_000)
                await asyncio.sleep(1.0)

    async def _select_model_and_thinking(
        self,
        page: Any,
        thinking_level: str | None,
        selector_hits: dict[str, int],
        *,
        model_override: str | None = None,
    ) -> dict[str, Any]:
        info: dict[str, Any] = {"model_selected": None, "thinking_level": thinking_level or "default"}
        picker = await _resolve_locator(page, "mode_picker_btn", selector_hits)
        if await picker.count() == 0:
            return info

        model_tokens = match_model_tokens(model_override or self.model)
        thinking_tokens = match_thinking_tokens(thinking_level)

        async def _open_and_click(tokens: tuple[str, ...]) -> str | None:
            await picker.click(timeout=5_000)
            await asyncio.sleep(0.5)
            items = page.locator(SELECTORS["mode_menu_items"][0])
            count = await items.count()
            if count == 0:
                items = page.locator(SELECTORS["mode_menu_items"][1])
                count = await items.count()

            matched_idx: int | None = None
            matched_text: str | None = None
            already_selected = False

            for i in range(count):
                el = items.nth(i)
                raw = (await el.inner_text() or "").strip()
                norm = normalize_ui_text(raw)
                cls = (await el.get_attribute("class") or "").lower()
                checked = (await el.get_attribute("aria-checked") or "").lower()
                is_sel = "selected" in cls or checked == "true"
                if any(tok in norm for tok in tokens):
                    matched_idx = i
                    matched_text = raw.replace("\n", " ").strip()
                    already_selected = is_sel
                    break

            if matched_idx is not None and not already_selected:
                await items.nth(matched_idx).click(timeout=5_000)
                await asyncio.sleep(0.4)
            else:
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.2)
            return matched_text

        try:
            info["model_selected"] = await _open_and_click(model_tokens)
            if thinking_tokens:
                picked_thinking = await _open_and_click(thinking_tokens)
                info["thinking_level"] = picked_thinking or "unsupported"
        except Exception as exc:
            print(f"[gemini-web-mcp] model/thinking picker warning: {exc}", file=sys.stderr)
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
        return info

    async def _clear_composer_attachments(self, page: Any) -> None:
        """Remove any leftover attachment chips in the composer (prevents duplicates on retry)."""
        for _ in range(15):
            btns = page.locator(
                'input-area-v2 button[aria-label^="close " i], '
                'mat-basic-chip:has(.gem-attachment-text) button, '
                'uploader-file-preview button[aria-label*="Remove" i]'
            )
            cnt = await btns.count()
            if cnt == 0:
                break
            try:
                await btns.first.click(timeout=2_000)
                await asyncio.sleep(0.2)
            except Exception:
                break

    async def _upload_files(
        self,
        page: Any,
        files: list[Path],
        selector_hits: dict[str, int],
    ) -> None:
        resolved_paths = [Path(f).resolve() for f in files if Path(f).is_file()]
        if not resolved_paths:
            return
        if len(resolved_paths) > MAX_FILES_PER_TURN:
            raise ValueError(
                f"Cannot upload {len(resolved_paths)} files in a single Gemini Web message (max {MAX_FILES_PER_TURN})."
            )

        resolved_files = [str(p) for p in resolved_paths]
        total_mb = sum(p.stat().st_size for p in resolved_paths) / (1024.0 * 1024.0)
        upload_timeout = min(240.0, max(45.0, 30.0 + 20.0 * total_mb))

        plus_btn = await _resolve_locator(page, "upload_trigger_btn", selector_hits)
        await plus_btn.click(timeout=8_000)
        await asyncio.sleep(0.6)

        upload_item = await _resolve_locator(page, "upload_files_item", selector_hits)
        async with page.expect_file_chooser(timeout=10_000) as fc_info:
            await upload_item.click(timeout=8_000)
        fc = await fc_info.value
        await fc.set_files(resolved_files)

        # Wait for upload spinners to settle AND verify attachment chip count / upload error toasts
        expected_count = len(resolved_files)
        deadline = time.monotonic() + upload_timeout
        await asyncio.sleep(1.0)
        last_chips = 0
        while time.monotonic() < deadline:
            status = await page.evaluate(
                """() => {
                    const isVis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
                    const inputArea = document.querySelector('input-area-v2, .input-area-container, fieldset') || document;
                    const spinners = Array.from(inputArea.querySelectorAll('mat-progress-spinner, [role="progressbar"], .upload-progress')).filter(isVis).length;
                    const chips = document.querySelectorAll('mat-basic-chip:has(.gem-attachment-text), uploader-file-preview').length;
                    const toasts = Array.from(document.querySelectorAll('.mat-mdc-snack-bar-label, simple-snack-bar, [role="alert"]'))
                        .filter(isVis)
                        .map(el => (el.innerText || '').trim())
                        .filter(Boolean);
                    return { spinners, chips, toasts };
                }"""
            )
            last_chips = int(status.get("chips", 0))
            for toast in status.get("toasts") or []:
                low = toast.lower()
                if any(kw in low for kw in _UPLOAD_ERROR_KEYWORDS):
                    raise TransientBackendError(f"Gemini Web upload error: {toast}", submitted=False)
            if status.get("spinners", 0) == 0 and last_chips >= expected_count:
                break
            await asyncio.sleep(0.4)

        await asyncio.sleep(0.4)
        # Final check: if visible upload spinners in input area are still running or chips missing, fail pre-submit
        final_status = await page.evaluate(
            """() => {
                const isVis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
                const inputArea = document.querySelector('input-area-v2, .input-area-container, fieldset') || document;
                return {
                    spinners: Array.from(inputArea.querySelectorAll('mat-progress-spinner, [role="progressbar"], .upload-progress')).filter(isVis).length,
                    chips: document.querySelectorAll('mat-basic-chip:has(.gem-attachment-text), uploader-file-preview').length
                };
            }"""
        )
        if final_status.get("spinners", 0) > 0:
            raise TransientBackendError(
                f"File upload timed out after {upload_timeout:.0f}s ({final_status.get('chips', 0)}/{expected_count} chips ready).",
                submitted=False,
            )
        if expected_count > 0 and final_status.get("chips", 0) > 0 and final_status.get("chips", 0) < expected_count:
            raise TransientBackendError(
                f"Incomplete upload: expected {expected_count} attachments, found {final_status.get('chips', 0)} chips.",
                submitted=False,
            )

    async def _fill_prompt(
        self,
        page: Any,
        prompt: str,
        selector_hits: dict[str, int],
        *,
        clear_first: bool = True,
    ) -> None:
        editor = await _resolve_locator(page, "editor", selector_hits)
        before_len = 0
        if clear_first:
            await editor.click(timeout=8_000)
            # Clear any leftover draft safely
            await editor.evaluate(
                """(el) => {
                    el.focus();
                    if ((el.innerText || '').trim().length > 0) {
                        document.execCommand('selectAll', false, null);
                        document.execCommand('delete', false, null);
                    }
                }"""
            )
        else:
            before_len = int(await editor.evaluate("el => (el.innerText || '').trim().length") or 0)
        # Synthetic paste event (never touches user's OS clipboard)
        await editor.evaluate(
            """(el, text) => {
                el.focus();
                const dt = new DataTransfer();
                dt.setData('text/plain', text);
                el.dispatchEvent(new ClipboardEvent('paste', {
                    clipboardData: dt,
                    bubbles: true,
                    cancelable: true
                }));
            }""",
            prompt,
        )
        await asyncio.sleep(0.3)
        ed_len = int(await editor.evaluate("el => (el.innerText || '').trim().length") or 0)
        if ed_len <= before_len:
            if clear_first:
                await editor.fill(prompt)
            else:
                await page.keyboard.insert_text(prompt)
            await asyncio.sleep(0.3)

    async def _extract_reply(
        self,
        page: Any,
        selector_hits: dict[str, int],
    ) -> tuple[str, str | None, str]:
        last_resp = page.locator("model-response").last
        text = ""
        method = "dom"

        # Primary: Copy button via injected clipboard intercept (preserves ```neon-request fences!)
        try:
            await last_resp.hover(timeout=3_000)
            copy_btn = await _resolve_locator(last_resp, "response_copy_btn", selector_hits)
            if await copy_btn.count() > 0:
                t0 = await page.evaluate("() => Date.now()")
                await copy_btn.click(force=True, timeout=4_000)
                copied_text = None
                for _ in range(15):
                    await asyncio.sleep(0.2)
                    res = await page.evaluate(
                        "() => ({ text: window.__gwmCopied, at: window.__gwmCopiedAt || 0 })"
                    )
                    if res["at"] >= t0 and res["text"]:
                        copied_text = res["text"]
                        break
                if copied_text:
                    dom_len = await page.evaluate("() => window.__gwm.cleanInnerTextLen()")
                    if dom_len == 0 or (0.3 * dom_len <= len(copied_text) <= 4.0 * max(dom_len, 20)):
                        text = copied_text.strip()
                        method = "copy"
        except Exception:
            pass

        if not text:
            text = (await page.evaluate("() => window.__gwm.domToMarkdown()")) or ""
            method = "dom"

        # Optional thoughts extraction (never fatal)
        thoughts: str | None = None
        try:
            thoughts_el = last_resp.locator("model-thoughts").first
            if await thoughts_el.count() > 0:
                t_text = (await thoughts_el.inner_text() or "").strip()
                if t_text:
                    thoughts = t_text
        except Exception:
            pass

        return (text, thoughts, method)

    async def send(
        self,
        prompt: str,
        *,
        files: list[Path] | None = None,
        thinking_level: str | None = None,
        timeout: float = 300.0,
        model_override: str | None = None,
        connector_name: str | None = None,
        attach_connector: bool = False,
        cancel_event: asyncio.Event | None = None,
        progress_cb: ProgressCallback | None = None,
    ) -> Reply:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Cancelled by caller")

        _check_fault_injection(self._runtime.account_name, "pre")

        clean_connector = (connector_name or "").lstrip("@").strip() or None
        connector_mention_selected: bool | None = None
        connector_allows_clicked = 0
        temp_offload: Path | None = None
        send_files = list(files or [])
        send_prompt = prompt

        # Offload large prompts (>12k chars) as a clean .txt attachment (fallback for direct callers outside ingest.py)
        if len(send_prompt) > MAX_INLINE_PROMPT_CHARS:
            if len(send_files) >= MAX_FILES_PER_TURN:
                raise ValueError(
                    f"Cannot offload large prompt alongside {len(send_files)} files (max {MAX_FILES_PER_TURN}); use ingest planner."
                )
            fd, tmp_name = tempfile.mkstemp(prefix="prompt_context_", suffix=".txt")
            os.close(fd)
            temp_offload = Path(tmp_name)
            temp_offload.write_text(send_prompt, encoding="utf-8")
            send_files = send_files + [temp_offload]
            send_prompt = (
                f"Read the entire attached {temp_offload.name} file carefully and follow every instruction inside it."
            )

        if len(send_files) > MAX_FILES_PER_TURN:
            raise ValueError(
                f"Too many attachments for a single turn ({len(send_files)} > {MAX_FILES_PER_TURN}); use staged ingestion."
            )

        selector_hits: dict[str, int] = {}
        try:
            async with self._runtime.send_lock:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError("Cancelled by caller")

                page = None
                try:
                    page = await self._runtime.get_page()
                    await self._ensure_on_chat_page(page)
                    await self._dismiss_overlays(page)
                    await self._clear_composer_attachments(page)

                    picker_meta = await self._select_model_and_thinking(
                        page,
                        thinking_level,
                        selector_hits,
                        model_override=model_override,
                    )

                    if send_files:
                        await self._upload_files(page, send_files, selector_hits)

                    if attach_connector and clean_connector:
                        await _emit_progress(progress_cb, f"Attaching @{clean_connector} connector...")
                        connector_mention_selected = await self._runtime._insert_connector_mention(
                            page, clean_connector, selector_hits
                        )
                        if connector_mention_selected:
                            await page.keyboard.type(" ", delay=10)
                        await self._fill_prompt(page, send_prompt, selector_hits, clear_first=False)
                    else:
                        await self._fill_prompt(page, send_prompt, selector_hits, clear_first=True)

                    before = await page.evaluate("() => window.__gwm.state()")
                except BackendError as exc:
                    if page is not None:
                        await self._runtime.save_forensics(page, "pre_submit", exc)
                    raise
                except Exception as exc:
                    if page is not None:
                        await self._runtime.save_forensics(page, "pre_submit", exc)
                    raise TransientBackendError(str(exc), submitted=False) from exc

                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError("Cancelled by caller")

                # Network watcher for language-agnostic 429 / 401 / 403 detection
                net_error: list[tuple[int, str]] = []

                def _on_response(resp: Any) -> None:
                    u = resp.url or ""
                    if any(k in u for k in ("processSession", "StreamGenerate", "BardFrontendService")):
                        if resp.status in (401, 403, 429) or resp.status >= 500:
                            net_error.append((resp.status, u[:120]))

                page.on("response", _on_response)
                submitted = False
                try:
                    send_btn = await _resolve_locator(page, "send_btn", selector_hits)
                    if await send_btn.count() > 0 and not await send_btn.is_disabled():
                        await send_btn.click(timeout=15_000, no_wait_after=True)
                    else:
                        editor = await _resolve_locator(page, "editor", selector_hits)
                        await editor.press("Enter")
                    submitted = True

                    # Confirm query registered within 15s (else safe to retry)
                    reg_deadline = time.monotonic() + 15.0
                    registered = False
                    while time.monotonic() < reg_deadline:
                        if cancel_event is not None and cancel_event.is_set():
                            await self._runtime._try_click_stop(page, selector_hits)
                            raise asyncio.CancelledError("Cancelled by caller")
                        st = await page.evaluate("() => window.__gwm.state()")
                        if st["queries"] > before["queries"] or st["generating"] or st["responses"] > before["responses"]:
                            registered = True
                            break
                        if await _sleep_or_cancel(0.3, cancel_event):
                            await self._runtime._try_click_stop(page, selector_hits)
                            raise asyncio.CancelledError("Cancelled by caller")
                    if not registered:
                        raise TransientBackendError(
                            "Prompt submission did not register in Gemini Web UI.",
                            submitted=False,
                        )

                    # Test-only post-submit fault injection (for idempotency test L11)
                    _check_fault_injection(self._runtime.account_name, "post")

                    # Poll until response finishes streaming & stabilizes
                    connector_allows_clicked = await self._runtime._wait_for_response(
                        page,
                        before=before,
                        net_error=net_error,
                        timeout=timeout,
                        thinking_level=thinking_level,
                        connector_name=clean_connector,
                        cancel_event=cancel_event,
                        progress_cb=progress_cb,
                        selector_hits=selector_hits,
                    )

                except TransientBackendError as exc:
                    if exc.submitted:
                        # Idempotent recovery: reload once and harvest if answer actually finished
                        recovered = await self._try_recover_after_submit(
                            page,
                            before["queries"],
                            selector_hits,
                            connector_name=clean_connector,
                            connector_mention_selected=connector_mention_selected,
                        )
                        if recovered is not None:
                            return recovered
                    await self._runtime.save_forensics(page, "send", exc)
                    raise
                except BackendError as exc:
                    await self._runtime.save_forensics(page, "send", exc)
                    raise
                except Exception as exc:
                    await self._runtime.save_forensics(page, "send", exc)
                    raise TransientBackendError(str(exc), submitted=submitted) from exc
                finally:
                    try:
                        page.remove_listener("response", _on_response)
                    except Exception:
                        pass

                # Persist chat URL after first turn
                if not self.chat_url:
                    try:
                        await page.wait_for_url(
                            re.compile(r"/app/[A-Za-z0-9_-]{8,}"),
                            timeout=10_000,
                        )
                    except Exception:
                        pass
                cur_url = strip_url_query(page.url or "")
                if is_valid_chat_url(cur_url):
                    self.chat_url = cur_url
                    self.chat_id = extract_chat_id(cur_url)

                text, thoughts, extraction = await self._extract_reply(page, selector_hits)
                return Reply(
                    text=text,
                    thoughts=thoughts,
                    meta={
                        "transport": "browser",
                        "extraction": extraction,
                        "chat_url": self.chat_url,
                        "selector_hits": selector_hits,
                        "connector_name": clean_connector,
                        "connector_mention_selected": connector_mention_selected,
                        "connector_allows_clicked": connector_allows_clicked,
                        **picker_meta,
                    },
                )
        finally:
            if temp_offload is not None:
                try:
                    temp_offload.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _try_recover_after_submit(
        self,
        page: Any,
        before_queries: int,
        selector_hits: dict[str, int],
        *,
        connector_name: str | None = None,
        connector_mention_selected: bool | None = None,
    ) -> Reply | None:
        """Recover after a post-submit failure by reloading (if chat URL exists) or harvesting in-flight response."""
        try:
            cur_url = strip_url_query(page.url or "")
            target = self.chat_url or (cur_url if is_valid_chat_url(cur_url) else None)
            if target:
                await page.goto(self._runtime.with_lang_param(target), wait_until="commit", timeout=45_000)
                await page.wait_for_selector(SELECTORS["editor"][0], timeout=30_000)
            # Wait up to 45s for any in-flight generation to complete without resubmitting
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline:
                st = await page.evaluate("() => window.__gwm.state()")
                if (
                    st["queries"] >= before_queries + 1
                    and st["responses"] > 0
                    and not st["generating"]
                    and st["hasActions"]
                    and st["lastLen"] > 0
                ):
                    final_url = strip_url_query(page.url or target or "")
                    if is_valid_chat_url(final_url):
                        self.chat_url = final_url
                        self.chat_id = extract_chat_id(final_url)
                    text, thoughts, extraction = await self._extract_reply(page, selector_hits)
                    if text:
                        return Reply(
                            text=text,
                            thoughts=thoughts,
                            meta={
                                "transport": "browser",
                                "extraction": extraction,
                                "recovered_after_submit": True,
                                "chat_url": self.chat_url,
                                "selector_hits": selector_hits,
                                "connector_name": connector_name,
                                "connector_mention_selected": connector_mention_selected,
                                "connector_allows_clicked": 0,
                            },
                        )
                await asyncio.sleep(0.5)
        except Exception:
            pass
        return None


class BrowserBackend:
    """AccountBackend backed by a single warm persistent Chrome instance."""

    transport: Literal["browser", "api"] = "browser"
    supports_native_uploads: bool = True

    def __init__(
        self,
        *,
        name: str,
        profile_dir: Path,
        authuser: int = 0,
        default_model: str = "neon",
        browser_opts: dict[str, Any] | None = None,
    ) -> None:
        opts = browser_opts or {}
        self.name = name
        self.default_model = default_model
        self.runtime = BrowserRuntime(
            account_name=name,
            profile_dir=profile_dir,
            authuser=authuser,
            headless_mode=str(opts.get("headless", "new")),
            channel=str(opts.get("channel", "chrome")),
            force_english_ui=bool(opts.get("force_english_ui", True)),
        )

    def available_models(self) -> list[str]:
        return list(self.runtime.discovered_models)

    async def ensure_ready(self) -> None:
        await self.runtime.start()

    async def new_chat(self, model: str) -> BrowserChat:
        await self.ensure_ready()
        target_model = (model or self.default_model or "neon").strip()
        return BrowserChat(self.runtime, target_model, chat_url=None)

    async def restore_chat(self, model: str, persisted: dict[str, Any]) -> BrowserChat:
        await self.ensure_ready()
        target_model = (model or self.default_model or "neon").strip()
        saved_url = persisted.get("chat_url")
        if saved_url and not is_valid_chat_url(saved_url):
            saved_url = None
        return BrowserChat(self.runtime, target_model, chat_url=saved_url)

    async def aclose(self) -> None:
        await self.runtime.aclose()

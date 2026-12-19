"""Unit tests for Milestone 3: browser connector integration & AccountPool connector routing."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gemini_web.browser.account_pool import AccountPool
from gemini_web.browser.backend_base import (
    BackendError,
    QuotaBackendError,
    Reply,
    TransientBackendError,
)
from gemini_web.browser.browser_backend import BrowserChat, BrowserRuntime
from gemini_web.browser.gemini_dom import INIT_SCRIPT, SELECTORS, is_allow_prompt_label
from gemini_web.browser.ingest import AttachmentSpec


# ---------------------------------------------------------------------------
# Fake Playwright primitives
# ---------------------------------------------------------------------------


class FakeLocator:
    def __init__(
        self,
        *,
        count_val: int = 0,
        visible: bool = True,
        text: str = "",
        disabled: bool = False,
        click_error: Exception | None = None,
        on_click: Any = None,
        on_evaluate: Any = None,
        items: list[FakeLocator] | None = None,
    ) -> None:
        self._items = items
        self._count_val = len(items) if items is not None else count_val
        self._visible = visible
        self._text = text
        self._disabled = disabled
        self._click_error = click_error
        self._on_click = on_click
        self._on_evaluate = on_evaluate
        self.clicks = 0
        self.presses: list[str] = []
        self.fills: list[str] = []
        self.eval_calls: list[tuple[str, Any]] = []

    @property
    def first(self) -> FakeLocator:
        if self._items:
            return self._items[0]
        return self

    @property
    def last(self) -> FakeLocator:
        if self._items:
            return self._items[-1]
        return self

    def nth(self, idx: int) -> FakeLocator:
        assert self._items is not None
        return self._items[idx]

    def locator(self, css: str) -> FakeLocator:
        return FakeLocator(count_val=0)

    async def count(self) -> int:
        return self._count_val

    async def is_visible(self) -> bool:
        return self._visible

    async def is_disabled(self) -> bool:
        return self._disabled

    async def inner_text(self) -> str:
        return self._text

    async def click(self, timeout: int | None = None, force: bool = False, no_wait_after: bool = False) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()
        if self._click_error is not None:
            raise self._click_error

    async def press(self, key: str) -> None:
        self.presses.append(key)

    async def fill(self, value: str) -> None:
        self.fills.append(value)

    async def hover(self, timeout: int | None = None) -> None:
        return None

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        self.eval_calls.append((script, arg))
        if self._on_evaluate is not None:
            return self._on_evaluate(script, arg)
        return None


class FakeKeyboard:
    def __init__(self) -> None:
        self.typed: list[tuple[str, int | None]] = []
        self.pressed: list[str] = []
        self.inserted: list[str] = []

    async def type(self, text: str, delay: int | None = None) -> None:
        self.typed.append((text, delay))

    async def press(self, key: str) -> None:
        self.pressed.append(key)

    async def insert_text(self, text: str) -> None:
        self.inserted.append(text)


class FakePage:
    def __init__(
        self,
        *,
        locators: dict[str, FakeLocator] | None = None,
        eval_handler: Any = None,
        url: str = "https://gemini.google.com/app/abcdef123456",
    ) -> None:
        self.url = url
        self.keyboard = FakeKeyboard()
        self._locators = locators or {}
        self._eval_handler = eval_handler
        self.eval_scripts: list[str] = []
        self._listeners: dict[str, list[Any]] = {}

    def locator(self, css: str) -> FakeLocator:
        return self._locators.get(css, FakeLocator(count_val=0))

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        self.eval_scripts.append(script)
        if self._eval_handler is not None:
            return self._eval_handler(script, arg)
        return None

    def on(self, event: str, cb: Any) -> None:
        self._listeners.setdefault(event, []).append(cb)

    def remove_listener(self, event: str, cb: Any) -> None:
        if event in self._listeners and cb in self._listeners[event]:
            self._listeners[event].remove(cb)

    async def wait_for_url(self, pattern: Any, timeout: int = 10_000) -> None:
        return None

    async def wait_for_selector(self, css: str, timeout: int = 30_000) -> None:
        return None

    async def goto(self, url: str, wait_until: str = "commit", timeout: int = 60_000) -> None:
        self.url = url

    def is_closed(self) -> bool:
        return False


# ---------------------------------------------------------------------------
# 1. gemini_dom tests
# ---------------------------------------------------------------------------


def test_connector_selectors_and_init_script() -> None:
    assert "connector_allow_btn" in SELECTORS and len(SELECTORS["connector_allow_btn"]) >= 7
    assert "connector_menu_items" in SELECTORS
    for expected in ('[role="option"]', '[role="menuitem"]', "mat-option", ".mention-item"):
        assert expected in SELECTORS["connector_menu_items"]
    assert "clickAllowPrompt()" in INIT_SCRIPT
    assert "allowPromptVisible" in INIT_SCRIPT


def test_is_allow_prompt_label_english_and_arabic() -> None:
    # Positive English matches
    assert is_allow_prompt_label("Allow once")
    assert is_allow_prompt_label("  ALLOW   once \n")
    assert is_allow_prompt_label("Allow")
    assert is_allow_prompt_label("Always allow")
    assert is_allow_prompt_label("  always\tallow ")

    # Positive Arabic matches (with and without harakat / hamza variants)
    assert is_allow_prompt_label("السماح مرة واحدة")
    assert is_allow_prompt_label("السَّمَاحُ مَرَّةً وَاحِدَةً")
    assert is_allow_prompt_label("السماح")
    assert is_allow_prompt_label("السَّمَاحُ")
    assert is_allow_prompt_label("السماح دائماً")
    assert is_allow_prompt_label("السماح دائما")
    assert is_allow_prompt_label("السماح دايما")
    assert is_allow_prompt_label("السَّمَاحُ دَائِماً")

    # Negative non-matching buttons
    assert not is_allow_prompt_label("")
    assert not is_allow_prompt_label("   ")
    assert not is_allow_prompt_label("Cancel")
    assert not is_allow_prompt_label("Send")
    assert not is_allow_prompt_label("Don't allow")
    assert not is_allow_prompt_label("Allow access to microphone")
    assert not is_allow_prompt_label("Always allow cookies on this site")
    assert not is_allow_prompt_label("عدم السماح")
    assert not is_allow_prompt_label("السماح بالوصول إلى الميكروفون")


# ---------------------------------------------------------------------------
# 2. BrowserRuntime._insert_connector_mention & _wait_for_response tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_connector_mention_selects_matching_option(tmp_path: Path) -> None:
    rt = BrowserRuntime(account_name="acc-1", profile_dir=tmp_path / "prof")
    editor = FakeLocator(count_val=1)
    unrelated_opt = FakeLocator(count_val=1, visible=True, text="Google Drive")
    target_opt = FakeLocator(count_val=1, visible=True, text="GeminiWeb Local Workspace")
    hidden_opt = FakeLocator(count_val=1, visible=False, text="GeminiWeb Hidden")
    menu_group = FakeLocator(items=[unrelated_opt, hidden_opt, target_opt])

    page = FakePage(
        locators={
            SELECTORS["editor"][0]: editor,
            SELECTORS["connector_menu_items"][0]: menu_group,
        }
    )

    hits: dict[str, int] = {}
    selected = await rt._insert_connector_mention(page, "GeminiWeb", hits)

    assert selected is True
    assert editor.clicks == 1
    assert page.keyboard.typed == [("@GeminiWeb", 25)]
    assert unrelated_opt.clicks == 0
    assert hidden_opt.clicks == 0
    assert target_opt.clicks == 1
    assert hits["connector_menu_items"] == 0


@pytest.mark.asyncio
async def test_insert_connector_mention_falls_back_to_enter_when_click_fails(tmp_path: Path) -> None:
    rt = BrowserRuntime(account_name="acc-1", profile_dir=tmp_path / "prof")
    editor = FakeLocator(count_val=1)
    target_opt = FakeLocator(
        count_val=1,
        visible=True,
        text="GeminiWeb",
        click_error=RuntimeError("intercepted"),
    )
    page = FakePage(
        locators={
            SELECTORS["editor"][0]: editor,
            SELECTORS["connector_menu_items"][0]: FakeLocator(items=[target_opt]),
        }
    )

    selected = await rt._insert_connector_mention(page, "@GeminiWeb")
    assert selected is True
    assert page.keyboard.typed == [("@GeminiWeb", 25)]
    assert page.keyboard.pressed == ["Enter"]


@pytest.mark.asyncio
async def test_insert_connector_mention_no_match_types_trailing_space(tmp_path: Path) -> None:
    rt = BrowserRuntime(account_name="acc-1", profile_dir=tmp_path / "prof")
    editor = FakeLocator(count_val=1)
    unrelated_opt = FakeLocator(count_val=1, visible=True, text="YouTube")
    page = FakePage(
        locators={
            SELECTORS["editor"][0]: editor,
            SELECTORS["connector_menu_items"][0]: FakeLocator(items=[unrelated_opt]),
        }
    )

    selected = await rt._insert_connector_mention(page, "GeminiWeb")
    assert selected is False
    assert page.keyboard.typed == [("@GeminiWeb", 25), (" ", 10)]
    assert unrelated_opt.clicks == 0


@pytest.mark.asyncio
async def test_wait_for_response_auto_approves_allow_prompt_and_completes(tmp_path: Path) -> None:
    rt = BrowserRuntime(account_name="acc-1", profile_dir=tmp_path / "prof")
    progress_events: list[str] = []

    async def progress_cb(msg: str) -> None:
        progress_events.append(msg)

    # Sequence of state snapshots:
    # 1: generating with allow prompt visible -> triggers clickAllowPrompt()
    # 2: still generating after allow click
    # 3: complete (responses=1, hasActions=True, lastLen=42, quietMs=1500)
    # 4-5: stable polls -> returns connector_allows_clicked=1
    states = [
        {
            "responses": 1,
            "generating": True,
            "hasActions": False,
            "lastLen": 10,
            "quietMs": 100,
            "error": None,
            "allowPromptVisible": True,
        },
        {
            "responses": 1,
            "generating": True,
            "hasActions": False,
            "lastLen": 20,
            "quietMs": 200,
            "error": None,
            "allowPromptVisible": False,
        },
        {
            "responses": 1,
            "generating": False,
            "hasActions": True,
            "lastLen": 42,
            "quietMs": 1500,
            "error": None,
            "allowPromptVisible": False,
        },
        {
            "responses": 1,
            "generating": False,
            "hasActions": True,
            "lastLen": 42,
            "quietMs": 1900,
            "error": None,
            "allowPromptVisible": False,
        },
        {
            "responses": 1,
            "generating": False,
            "hasActions": True,
            "lastLen": 42,
            "quietMs": 2300,
            "error": None,
            "allowPromptVisible": False,
        },
    ]
    state_idx = 0
    allow_clicks = 0

    def eval_handler(script: str, arg: Any = None) -> Any:
        nonlocal state_idx, allow_clicks
        if "window.__gwm.state()" in script:
            st = states[min(state_idx, len(states) - 1)]
            state_idx += 1
            return st
        if "window.__gwm.clickAllowPrompt()" in script:
            allow_clicks += 1
            if allow_clicks == 1:
                return {"clicked": True, "label": "السماح مرة واحدة"}
            return {"clicked": False, "label": None}
        return None

    page = FakePage(eval_handler=eval_handler)
    allows = await rt._wait_for_response(
        page,
        before={"queries": 0, "responses": 0},
        net_error=[],
        timeout=10.0,
        connector_name="GeminiWeb",
        progress_cb=progress_cb,
    )

    assert allows == 1
    assert allow_clicks >= 1
    assert any("Approved connector tool call" in m and "السماح مرة واحدة" in m for m in progress_events)
    assert "Thinking..." in progress_events


@pytest.mark.asyncio
async def test_wait_for_response_cancel_event_clicks_stop_and_raises_cancelled(tmp_path: Path) -> None:
    rt = BrowserRuntime(account_name="acc-1", profile_dir=tmp_path / "prof")
    stop_btn = FakeLocator(count_val=1, visible=True)
    cancel_event = asyncio.Event()

    def eval_handler(script: str, arg: Any = None) -> Any:
        if "window.__gwm.state()" in script:
            return {
                "responses": 0,
                "generating": True,
                "hasActions": False,
                "lastLen": 0,
                "quietMs": 0,
                "error": None,
                "allowPromptVisible": False,
            }
        return None

    page = FakePage(
        locators={SELECTORS["stop_btn"][0]: stop_btn},
        eval_handler=eval_handler,
    )

    async def trigger_cancel() -> None:
        await asyncio.sleep(0.05)
        cancel_event.set()

    t0 = time.monotonic()
    cancel_task = asyncio.create_task(trigger_cancel())
    with pytest.raises(asyncio.CancelledError):
        await rt._wait_for_response(
            page,
            before={"queries": 0, "responses": 0},
            net_error=[],
            timeout=30.0,
            connector_name="GeminiWeb",
            cancel_event=cancel_event,
        )
    elapsed = time.monotonic() - t0
    await cancel_task

    assert stop_btn.clicks == 1
    assert elapsed < 0.35


@pytest.mark.asyncio
async def test_browser_chat_send_attaches_connector_without_clearing_mention(tmp_path: Path) -> None:
    rt = BrowserRuntime(account_name="acc-1", profile_dir=tmp_path / "prof")
    editor_text = ""
    editor_scripts: list[str] = []

    def editor_eval(script: str, arg: Any = None) -> Any:
        nonlocal editor_text
        editor_scripts.append(script)
        if "selectAll" in script:
            editor_text = ""
            return None
        if "ClipboardEvent" in script:
            editor_text += str(arg or "")
            return None
        if "innerText" in script:
            return len(editor_text.strip())
        return None

    editor = FakeLocator(count_val=1, on_evaluate=editor_eval)
    send_btn = FakeLocator(count_val=1, disabled=False)
    mention_opt = FakeLocator(
        count_val=1,
        visible=True,
        text="GeminiWeb",
        on_click=lambda: _set_editor("@GeminiWeb"),
    )

    def _set_editor(val: str) -> None:
        nonlocal editor_text
        editor_text = val

    state_calls = 0
    allow_called = 0

    def eval_handler(script: str, arg: Any = None) -> Any:
        nonlocal state_calls, allow_called
        if "window.__gwm.state()" in script:
            state_calls += 1
            if state_calls == 1:
                return {"queries": 0, "responses": 0, "generating": False, "hasActions": False, "lastLen": 0, "quietMs": 0, "error": None, "allowPromptVisible": False}
            if state_calls == 2:
                return {"queries": 1, "responses": 0, "generating": True, "hasActions": False, "lastLen": 0, "quietMs": 0, "error": None, "allowPromptVisible": False}
            if state_calls == 3:
                return {"queries": 1, "responses": 1, "generating": True, "hasActions": False, "lastLen": 5, "quietMs": 0, "error": None, "allowPromptVisible": True}
            return {"queries": 1, "responses": 1, "generating": False, "hasActions": True, "lastLen": 25, "quietMs": 2000, "error": None, "allowPromptVisible": False}
        if "window.__gwm.clickAllowPrompt()" in script:
            allow_called += 1
            if allow_called == 1:
                return {"clicked": True, "label": "Allow once"}
            return {"clicked": False, "label": None}
        if "window.__gwm.domToMarkdown()" in script:
            return "Connector reply finished."
        return None

    page = FakePage(
        locators={
            SELECTORS["editor"][0]: editor,
            SELECTORS["send_btn"][0]: send_btn,
            SELECTORS["connector_menu_items"][0]: FakeLocator(items=[mention_opt]),
        },
        eval_handler=eval_handler,
    )

    async def fake_get_page() -> FakePage:
        return page

    rt.get_page = fake_get_page  # type: ignore[method-assign]
    chat = BrowserChat(rt, "neon", chat_url="https://gemini.google.com/app/abcdef123456")
    progress: list[str] = []

    async def progress_cb(msg: str) -> None:
        progress.append(msg)

    reply = await chat.send(
        "Inspect repo status",
        connector_name="GeminiWeb",
        attach_connector=True,
        progress_cb=progress_cb,
    )

    assert reply.text == "Connector reply finished."
    assert reply.meta["connector_name"] == "GeminiWeb"
    assert reply.meta["connector_mention_selected"] is True
    assert reply.meta["connector_allows_clicked"] == 1
    # Editor was cleared only once (before typing @GeminiWeb), never after attaching mention
    assert sum("selectAll" in s for s in editor_scripts) == 1
    assert editor_text == "@GeminiWebInspect repo status"
    assert page.keyboard.typed == [("@GeminiWeb", 25), (" ", 10)]
    assert any("Attaching @GeminiWeb connector..." == m for m in progress)


# ---------------------------------------------------------------------------
# 3. AccountPool connector routing, forwarding & failover tests
# ---------------------------------------------------------------------------


class FakeChat:
    def __init__(self, name: str, model: str, behavior: Any = None, *, strict_sig: bool = False) -> None:
        self.name = name
        self.model = model
        self._behavior = behavior
        self.calls: list[dict[str, Any]] = []
        if strict_sig:
            # Bind a strict ApiChat-compatible send signature to verify kwargs filtering
            async def _strict_send(
                prompt: str,
                *,
                files: list[Path] | None = None,
                thinking_level: str | None = None,
                timeout: float = 300.0,
            ) -> Reply:
                return await self._do_send(
                    prompt, files=files, thinking_level=thinking_level, timeout=timeout
                )

            self.send = _strict_send  # type: ignore[method-assign]

    async def _do_send(self, prompt: str, **kwargs: Any) -> Reply:
        self.calls.append({"prompt": prompt, **kwargs})
        if callable(self._behavior):
            res = self._behavior(prompt, kwargs)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return Reply(text=f"ok from {self.name}", meta={"account": self.name})

    async def send(self, prompt: str, **kwargs: Any) -> Reply:
        return await self._do_send(prompt, **kwargs)

    def persist(self) -> dict[str, Any]:
        return {"transport": "browser", "chat_url": f"https://gemini.google.com/app/{self.name}123456"}


class FakeBackend:
    def __init__(
        self,
        name: str,
        *,
        transport: str = "browser",
        supports_native_uploads: bool = True,
        behavior: Any = None,
        strict_sig: bool = False,
    ) -> None:
        self.name = name
        self.transport = transport
        self.supports_native_uploads = supports_native_uploads
        self._behavior = behavior
        self._strict_sig = strict_sig
        self.chats: list[FakeChat] = []

    async def ensure_ready(self) -> None:
        return None

    async def new_chat(self, model: str) -> FakeChat:
        chat = FakeChat(self.name, model, behavior=self._behavior, strict_sig=self._strict_sig)
        self.chats.append(chat)
        return chat

    async def restore_chat(self, model: str, persisted: dict[str, Any]) -> FakeChat:
        return await self.new_chat(model)

    def available_models(self) -> list[str]:
        return ["neon"]

    async def aclose(self) -> None:
        return None


def _write_accounts(path: Path, accounts: list[dict[str, Any]]) -> None:
    path.write_text(json.dumps({"accounts": accounts}), encoding="utf-8")


@pytest.mark.asyncio
async def test_account_pool_loads_connector_fields_and_status_summary(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    _write_accounts(
        acc_file,
        [
            {"name": "plain-1", "transport": "browser", "enabled": True},
            {
                "name": "conn-1",
                "transport": "browser",
                "enabled": True,
                "connector_ready": True,
                "connector_name": " GeminiWeb ",
            },
        ],
    )
    pool = AccountPool(accounts_path=acc_file, sessions_path=tmp_path / "sessions.json")
    summary = pool.status_summary()
    by_name = {a["name"]: a for a in summary["accounts"]}
    assert by_name["plain-1"]["connector_ready"] is False
    assert by_name["plain-1"]["connector_name"] is None
    assert by_name["conn-1"]["connector_ready"] is True
    assert by_name["conn-1"]["connector_name"] == "GeminiWeb"


@pytest.mark.asyncio
async def test_account_pool_prefer_connector_selects_connector_ready(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    _write_accounts(
        acc_file,
        [
            {"name": "plain-1", "transport": "browser", "enabled": True},
            {
                "name": "conn-1",
                "transport": "browser",
                "enabled": True,
                "connector_ready": True,
                "connector_name": "GeminiWeb",
            },
        ],
    )
    pool = AccountPool(accounts_path=acc_file, sessions_path=tmp_path / "sessions.json")
    pool.slots[0].backend = FakeBackend("plain-1")
    pool.slots[0].initialized = True
    pool.slots[1].backend = FakeBackend("conn-1")
    pool.slots[1].initialized = True

    session = await pool.create_session(str(tmp_path), prefer_connector=True)
    assert session.account_name == "conn-1"
    assert session.connector_ready is True
    assert session.connector_name == "GeminiWeb"


@pytest.mark.asyncio
async def test_account_pool_prefer_connector_falls_back_gracefully(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    _write_accounts(
        acc_file,
        [{"name": "plain-1", "transport": "browser", "enabled": True}],
    )
    pool = AccountPool(accounts_path=acc_file, sessions_path=tmp_path / "sessions.json")
    pool.slots[0].backend = FakeBackend("plain-1")
    pool.slots[0].initialized = True

    session = await pool.create_session(str(tmp_path), prefer_connector=True)
    assert session.account_name == "plain-1"
    assert session.connector_ready is False
    assert session.connector_name is None


@pytest.mark.asyncio
async def test_account_pool_connector_required_raises_when_unavailable(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    _write_accounts(
        acc_file,
        [
            {"name": "plain-1", "transport": "browser", "enabled": True},
            {
                "name": "conn-cooling",
                "transport": "browser",
                "enabled": True,
                "connector_ready": True,
                "connector_name": "GeminiWeb",
            },
            {
                "name": "api-conn",
                "transport": "api",
                "cookie_header": "__Secure-1PSID=abc",
                "enabled": True,
                "connector_ready": True,
                "connector_name": "GeminiWeb",
            },
        ],
    )
    pool = AccountPool(accounts_path=acc_file, sessions_path=tmp_path / "sessions.json")
    pool.slots[1].cooldown_until = time.time() + 300

    with pytest.raises(BackendError, match="No connector-ready Gemini Web account available"):
        await pool.create_session(str(tmp_path), connector_required=True)


@pytest.mark.asyncio
async def test_account_pool_quota_failover_prefers_connector_account_and_reattaches(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    _write_accounts(
        acc_file,
        [
            {
                "name": "conn-a",
                "transport": "browser",
                "enabled": True,
                "connector_ready": True,
                "connector_name": "GeminiWeb",
            },
            {"name": "plain-mid", "transport": "browser", "enabled": True},
            {
                "name": "conn-b",
                "transport": "browser",
                "enabled": True,
                "connector_ready": True,
                "connector_name": "GeminiWeb",
            },
        ],
    )
    pool = AccountPool(accounts_path=acc_file, sessions_path=tmp_path / "sessions.json")

    def fail_quota(prompt: str, kwargs: dict[str, Any]) -> Reply:
        raise QuotaBackendError("429 quota exceeded")

    be_a = FakeBackend("conn-a", behavior=fail_quota)
    be_plain = FakeBackend("plain-mid")
    be_b = FakeBackend("conn-b")
    for slot, be in zip(pool.slots, (be_a, be_plain, be_b)):
        slot.backend = be
        slot.initialized = True

    session = await pool.create_session(str(tmp_path), connector_required=True)
    assert session.account_name == "conn-a"

    # Even with attach_connector=False on the follow-up turn, failover opens a fresh chat
    # on conn-b (ahead of plain-mid) and sets attach_connector=True!
    reply, updated, switched = await pool.send(
        session.session_id,
        "Run checks",
        connector_name="GeminiWeb",
        attach_connector=False,
    )

    assert switched is True
    assert updated.account_name == "conn-b"
    assert updated.connector_ready is True
    assert reply.text == "ok from conn-b"
    assert pool.slots[0].cooldown_until > time.time()
    assert len(be_plain.chats) == 0
    assert len(be_b.chats) == 1
    assert be_b.chats[0].calls[0]["connector_name"] == "GeminiWeb"
    assert be_b.chats[0].calls[0]["attach_connector"] is True


@pytest.mark.asyncio
async def test_account_pool_send_staged_failover_and_kwargs_filtering(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    _write_accounts(
        acc_file,
        [
            {
                "name": "conn-a",
                "transport": "browser",
                "enabled": True,
                "connector_ready": True,
                "connector_name": "GeminiWeb",
            },
            {"name": "plain-mid", "transport": "browser", "enabled": True},
            {
                "name": "conn-b",
                "transport": "browser",
                "enabled": True,
                "connector_ready": True,
                "connector_name": "GeminiWeb",
            },
        ],
    )
    pool = AccountPool(accounts_path=acc_file, sessions_path=tmp_path / "sessions.json")
    src = tmp_path / "note.txt"
    src.write_text("hello world\n", encoding="utf-8")

    def fail_quota(prompt: str, kwargs: dict[str, Any]) -> Reply:
        raise QuotaBackendError("quota exhausted")

    be_a = FakeBackend("conn-a", behavior=fail_quota)
    be_plain = FakeBackend("plain-mid")
    be_b = FakeBackend("conn-b")
    for slot, be in zip(pool.slots, (be_a, be_plain, be_b)):
        slot.backend = be
        slot.initialized = True

    session = await pool.create_session(str(tmp_path), connector_required=True)
    reply, updated, switched = await pool.send_staged(
        session.session_id,
        "Analyze note",
        attachments=[AttachmentSpec(src, "note.txt")],
        connector_name="GeminiWeb",
        attach_connector=False,
    )
    assert switched is True
    assert updated.account_name == "conn-b"
    assert reply.text == "ok from conn-b"
    assert len(be_plain.chats) == 0
    assert be_b.chats[0].calls[-1]["connector_name"] == "GeminiWeb"
    assert be_b.chats[0].calls[-1]["attach_connector"] is True

    # Strict-signature backend (like ApiChat) receives no unsupported connector/cancel kwargs
    api_file = tmp_path / "api_accounts.json"
    _write_accounts(
        api_file,
        [{"name": "api-1", "transport": "api", "cookie_header": "__Secure-1PSID=xyz", "enabled": True}],
    )
    api_pool = AccountPool(accounts_path=api_file, sessions_path=tmp_path / "api_sessions.json")
    strict_be = FakeBackend("api-1", transport="api", supports_native_uploads=False, strict_sig=True)
    api_pool.slots[0].backend = strict_be
    api_pool.slots[0].initialized = True

    api_session = await api_pool.create_session(str(tmp_path))
    async def noop_cb(msg: str) -> None:
        return None

    api_reply, _, api_switched = await api_pool.send_staged(
        api_session.session_id,
        "Hello strict",
        connector_name="GeminiWeb",
        attach_connector=True,
        cancel_event=asyncio.Event(),
        progress_cb=noop_cb,
    )
    assert api_switched is False
    assert api_reply.text == "ok from api-1"
    assert "connector_name" not in strict_be.chats[0].calls[0]
    assert "cancel_event" not in strict_be.chats[0].calls[0]


@pytest.mark.asyncio
async def test_account_pool_cancel_event_prevents_cooldown_and_failover(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    _write_accounts(
        acc_file,
        [
            {"name": "conn-a", "transport": "browser", "enabled": True, "connector_ready": True, "connector_name": "GeminiWeb"},
            {"name": "conn-b", "transport": "browser", "enabled": True, "connector_ready": True, "connector_name": "GeminiWeb"},
        ],
    )
    pool = AccountPool(accounts_path=acc_file, sessions_path=tmp_path / "sessions.json")
    cancel_event = asyncio.Event()

    def raise_after_cancel(prompt: str, kwargs: dict[str, Any]) -> Reply:
        cancel_event.set()
        raise TransientBackendError("interrupted by stop", submitted=False)

    be_a = FakeBackend("conn-a", behavior=raise_after_cancel)
    be_b = FakeBackend("conn-b")
    pool.slots[0].backend = be_a
    pool.slots[0].initialized = True
    pool.slots[1].backend = be_b
    pool.slots[1].initialized = True

    session = await pool.create_session(str(tmp_path), connector_required=True)

    with pytest.raises(asyncio.CancelledError):
        await pool.send(
            session.session_id,
            "Long task",
            connector_name="GeminiWeb",
            cancel_event=cancel_event,
        )

    assert pool.slots[0].error_count == 0
    assert pool.slots[0].cooldown_until == 0.0
    assert len(be_b.chats) == 0

    # Also verify pre-set cancel_event stops send_staged immediately without touching either account
    with pytest.raises(asyncio.CancelledError):
        await pool.send_staged(
            session.session_id,
            "Another task",
            connector_name="GeminiWeb",
            cancel_event=cancel_event,
        )
    assert pool.slots[0].error_count == 0
    assert pool.slots[0].cooldown_until == 0.0
    assert len(be_b.chats) == 0

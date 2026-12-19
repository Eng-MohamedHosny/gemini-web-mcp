"""Dual-engine ACP turn runner coordinating AccountPool, ControlBridgeServer, and embedded Remote MCP."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Awaitable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import uvicorn

from gemini_web.acp.sessions import ACPSession, SessionStore
from gemini_web.acp.t3_proxy import T3ProxyClient, process_t3_prompt_text
from gemini_web.browser.account_pool import AccountPool
from gemini_web.browser.ingest import AttachmentSpec, sweep_stale_ingest_dirs
from gemini_web.config import AppConfig, get_bridge_file, parse_model_id
from gemini_web.control_bridge import ControlBridgeServer
from gemini_web.remote_mcp.server import build_asgi_app
from gemini_web.security.workspace_context import (
    build_tree,
    fulfill_neon_request_with_attachments,
    get_git_context,
    parse_neon_resource_request,
)
from gemini_web.tunnel.health import check_local_health

logger = logging.getLogger(__name__)

_MAX_FALLBACK_ROUNDS = 3
_EMBEDDED_STARTUP_TIMEOUT = 8.0
_EMBEDDED_SHUTDOWN_TIMEOUT = 5.0

_MODE_RULES: dict[str, str] = {
    "agent": (
        "You may read, search, edit/write files, and run sandboxed shell commands inside the workspace "
        "via the connector tools. Mutations and commands may request user approval."
    ),
    "orchestrator": (
        "Read/search/git-inspection tools are allowed, but direct file edits/writes and shell commands are blocked. "
        "Delegate implementation changes via t3_delegate_task (use mode=\"async\"), or ask the user to switch to agent mode."
    ),
    "readonly": (
        "Strict read-only mode: only read/search/git-inspection tools are allowed. "
        "File edits/writes, shell commands, and T3 delegation tools are blocked."
    ),
}


@runtime_checkable
class TurnSink(Protocol):
    """Callback sink receiving live progress, tool lifecycle, permission, and answer events for one turn."""

    async def progress(self, text: str) -> None: ...

    async def tool_start(self, rec: dict[str, Any]) -> None: ...

    async def tool_end(self, rec: dict[str, Any]) -> None: ...

    async def request_permission(self, req: dict[str, Any]) -> tuple[bool, str]: ...

    async def answer(self, text: str, chat_url: str | None, meta: dict[str, Any]) -> None: ...

    async def failed(self, error: str) -> None: ...


@dataclass
class _ActiveTurn:
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    run_token: str | None = None
    task: asyncio.Task[Any] | None = None


def _extract_chat_url(pool_session: Any) -> str | None:
    chat = getattr(pool_session, "chat", None)
    if chat is None:
        return None
    direct = getattr(chat, "chat_url", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    persist = getattr(chat, "persist", None)
    if callable(persist):
        try:
            persisted = persist()
        except Exception:
            persisted = None
        if isinstance(persisted, dict):
            url = persisted.get("chat_url")
            if isinstance(url, str) and url.strip():
                return url.strip()
    return None


def _summarize_neon_request(req: dict[str, Any]) -> str:
    parts: list[str] = []
    if req.get("need_files"):
        files = req["need_files"]
        label = ", ".join(str(f) for f in files[:2])
        if len(files) > 2:
            label += f" (+{len(files) - 2})"
        parts.append(f"read {label}")
    if req.get("attach_files"):
        parts.append(f"attach {len(req['attach_files'])} file(s)")
    if req.get("grep"):
        parts.append(f"grep {req['grep'][0]!r}")
    if req.get("glob"):
        parts.append(f"glob {req['glob'][0]!r}")
    if req.get("git_diff"):
        parts.append("git diff")
    if req.get("git_log"):
        parts.append("git log")
    if req.get("git_show"):
        parts.append(f"git show {req['git_show'][0]}")
    return "Explore: " + ", ".join(parts) if parts else "Explore workspace"


def _to_attachment_specs(workspace_dir: str, paths: list[Path]) -> list[AttachmentSpec]:
    root = Path(workspace_dir).resolve(strict=False)
    specs: list[AttachmentSpec] = []
    for p in paths:
        try:
            rel = p.resolve(strict=False).relative_to(root).as_posix()
        except ValueError:
            rel = p.name
        specs.append(AttachmentSpec(path=p, rel_path=rel))
    return specs


def _build_connector_prompt(
    session: ACPSession,
    prompt: str,
    *,
    run_token: str,
    connector_name: str,
    t3_tools_available: bool,
    include_full_header: bool,
) -> str:
    cleaned = process_t3_prompt_text(
        prompt,
        t3_available=t3_tools_available,
        mode=session.mode,
    )
    mode_rules = _MODE_RULES.get(session.mode, _MODE_RULES["readonly"])

    if include_full_header:
        t3_line = (
            "- T3 subagents (enabled): t3_orchestrator_capabilities, t3_delegate_task, "
            "t3_task_status, t3_task_cancel\n"
            if t3_tools_available and session.mode in ("agent", "orchestrator")
            else "- T3 subagents: unavailable in this session/mode\n"
        )
        header = (
            "[Gemini Web ACP Session]\n"
            f"workspace_root: {session.cwd}\n"
            f"mode: {session.mode}\n"
            f"approval_policy: {session.approval_policy}\n"
            f"connector: {connector_name}\n"
            f"run_token: {run_token}\n"
            f"\n"
            f"Mode rules: {mode_rules}\n"
            f'Available connector tools (ALWAYS pass run_token="{run_token}" on every call):\n'
            "- Read/search: list_files, read_file, search, glob_files, git_status, git_diff, git_log, git_show\n"
            "- Edit/shell (agent mode): edit_file, write_file, run_command\n"
            f"{t3_line}\n"
            "Wait for tool results before claiming changes succeeded. Keep final answers concise and accurate."
        )
    else:
        header = (
            f'[Turn context | run_token="{run_token}" | mode={session.mode} | '
            f"approval_policy={session.approval_policy}]\n"
            f"Mode reminder: {mode_rules}\n"
            f'Always pass run_token="{run_token}" on every connector tool call in this turn.'
        )

    if cleaned.strip():
        return f"{header}\n\n{cleaned}"
    return header


def _build_fallback_prompt(
    session: ACPSession,
    prompt: str,
    *,
    include_context: bool,
) -> str:
    cleaned = process_t3_prompt_text(prompt, t3_available=False, mode=session.mode)
    if not include_context:
        return cleaned

    tree = build_tree(session.cwd, max_depth=3, max_entries=150)
    git_status = get_git_context(session.cwd, include_diff=False)
    header = (
        "[Gemini Web Local Read-Only Fallback]\n"
        f"workspace_root: {session.cwd}\n"
        f"mode: {session.mode} (remote connector unavailable; direct edits, shell, and T3 tools are disabled)\n\n"
        "To inspect workspace files before answering, emit a fenced ```neon-request JSON block with any of:\n"
        '  {"need_files": ["path/file.py:1-120"], "grep": ["pattern"], "glob": ["**/*.py"], '
        '"git_diff": true, "git_log": 10, "git_show": ["HEAD"]}\n'
        "When you have enough context, reply with your complete answer and NO ```neon-request block.\n\n"
        f"=== workspace tree ===\n{tree}\n\n"
        f"{git_status}"
    )
    if cleaned.strip():
        return f"{header}\n\n=== user request ===\n{cleaned}"
    return header


async def _await_or_cancel(coro: Awaitable[Any], cancel_event: asyncio.Event) -> Any:
    """Await a coroutine, cancelling it immediately if cancel_event is set."""
    if cancel_event.is_set():
        if hasattr(coro, "close"):
            coro.close()
        raise asyncio.CancelledError("Cancelled before start")

    work_task: asyncio.Task[Any] = asyncio.create_task(coro)  # type: ignore[arg-type]
    wait_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {work_task, wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_event.is_set() and work_task not in done:
            work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(work_task, timeout=2.0)
            raise asyncio.CancelledError("Cancelled by caller")
        if work_task in done:
            result = work_task.result()
            if cancel_event.is_set():
                raise asyncio.CancelledError("Cancelled by caller")
            return result
        raise asyncio.CancelledError("Cancelled by caller")
    except asyncio.CancelledError:
        if not work_task.done():
            work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(work_task, timeout=2.0)
        raise
    finally:
        if not wait_task.done():
            wait_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await wait_task


class ACPRunner:
    """Executes ACP coding turns across the Connector Engine and Local Fallback Engine."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        pool: AccountPool | None = None,
        store: SessionStore | None = None,
        bridge: ControlBridgeServer | None = None,
        local_only: bool = False,
        auto_start_remote_mcp: bool = True,
    ) -> None:
        self.cfg = cfg
        self._owns_pool = pool is None
        self.pool = (
            pool
            if pool is not None
            else AccountPool(
                accounts_path=cfg.resolved_accounts_path(),
                sessions_path=cfg.resolved_local_sessions_path(),
            )
        )
        self.store = store if store is not None else SessionStore(cfg.resolved_sessions_path())
        self.bridge = bridge if bridge is not None else ControlBridgeServer()
        self._started_bridge = False
        self.local_only = bool(local_only)
        self.auto_start_remote_mcp = bool(auto_start_remote_mcp)

        self._embedded_server: uvicorn.Server | None = None
        self._embedded_task: asyncio.Task[None] | None = None
        self._active_turns: dict[str, _ActiveTurn] = {}
        self._started = False
        self._start_lock = asyncio.Lock()

    async def start(self) -> None:
        """Start ControlBridgeServer and optionally an embedded Remote MCP HTTP server."""
        async with self._start_lock:
            if self._started:
                return

            with contextlib.suppress(Exception):
                sweep_stale_ingest_dirs()

            if not self.bridge.is_running:
                discovery_file = get_bridge_file()
                try:
                    await self.bridge.start(
                        host="127.0.0.1",
                        port=self.cfg.control_port,
                        discovery_file=discovery_file,
                    )
                except OSError as exc:
                    if self.cfg.control_port == 0:
                        raise
                    logger.warning(
                        "Control bridge port %d unavailable (%s); falling back to ephemeral port",
                        self.cfg.control_port,
                        exc,
                    )
                    await self.bridge.start(
                        host="127.0.0.1",
                        port=0,
                        discovery_file=discovery_file,
                    )
                self._started_bridge = True

            if (
                not self.local_only
                and self.auto_start_remote_mcp
                and self.cfg.public_url.strip()
            ):
                await self._maybe_start_embedded_remote_mcp()

            self._started = True

    async def _maybe_start_embedded_remote_mcp(self) -> None:
        if self._embedded_task is not None and not self._embedded_task.done():
            return

        if self.cfg.port >= 1:
            try:
                health = await check_local_health(self.cfg.port, timeout=1.0)
                if health.ok:
                    logger.info(
                        "External gemini-web remote MCP server already listening on 127.0.0.1:%d",
                        self.cfg.port,
                    )
                    return
            except Exception:
                pass

        try:
            app = build_asgi_app(
                self.cfg,
                self.bridge.make_inprocess_client(),
                host="127.0.0.1",
                port=self.cfg.port,
            )
            uv_cfg = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.cfg.port,
                log_level="debug" if self.cfg.debug else "warning",
                access_log=False,
                log_config=None,
            )
            server = uvicorn.Server(uv_cfg)
            if hasattr(server, "capture_signals"):
                server.capture_signals = contextlib.nullcontext  # type: ignore[assignment]

            async def _serve_embedded() -> None:
                try:
                    await server.serve()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Embedded remote MCP server exited with error: %s", exc)

            task = asyncio.create_task(_serve_embedded(), name="gwm-embedded-remote-mcp")
            self._embedded_server = server
            self._embedded_task = task

            # Wait briefly until uvicorn binds its socket or exits on error.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _EMBEDDED_STARTUP_TIMEOUT
            while not server.started and not task.done() and loop.time() < deadline:
                await asyncio.sleep(0.05)

            if task.done() and not server.started:
                self._embedded_server = None
                self._embedded_task = None
                with contextlib.suppress(BaseException):
                    task.result()
                logger.warning(
                    "Embedded remote MCP server did not start on 127.0.0.1:%d; continuing",
                    self.cfg.port,
                )
            else:
                logger.info(
                    "Started embedded remote MCP server on 127.0.0.1:%d",
                    self.cfg.port,
                )
        except Exception as exc:
            logger.warning(
                "Could not start embedded remote MCP server on 127.0.0.1:%d: %s",
                self.cfg.port,
                exc,
            )
            self._embedded_server = None
            self._embedded_task = None

    async def aclose(self) -> None:
        """Cancel active turns and cleanly stop embedded Remote MCP, ControlBridge, and owned pool."""
        for sid in list(self._active_turns.keys()):
            with contextlib.suppress(Exception):
                await self.cancel(sid)

        embedded_server = self._embedded_server
        embedded_task = self._embedded_task
        self._embedded_server = None
        self._embedded_task = None
        if embedded_server is not None:
            embedded_server.should_exit = True
        if embedded_task is not None:
            try:
                await asyncio.wait_for(embedded_task, timeout=_EMBEDDED_SHUTDOWN_TIMEOUT)
            except (TimeoutError, asyncio.CancelledError):
                embedded_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await embedded_task
            except Exception:
                pass

        if self._started_bridge:
            with contextlib.suppress(Exception):
                await self.bridge.stop()
            self._started_bridge = False

        if self._owns_pool:
            with contextlib.suppress(Exception):
                await self.pool.aclose()

        self._started = False

    async def cancel(self, session_id: str) -> bool:
        """Cancel the active turn for session_id (both browser wait and running bridge tools)."""
        turn = self._active_turns.get(session_id)
        if turn is None:
            return False
        turn.cancel_event.set()
        if turn.run_token is not None:
            with contextlib.suppress(Exception):
                await self.bridge.cancel_run(turn.run_token)
        return True

    async def _ensure_pool_session(
        self,
        session: ACPSession,
        *,
        base_model: str,
        prefer_connector: bool,
    ) -> Any:
        pool_session = None
        if session.pool_session_id:
            try:
                pool_session = await self.pool.get_or_restore_session(session.pool_session_id)
            except (KeyError, RuntimeError) as exc:
                logger.info(
                    "Could not restore pool session %s for %s (%s); creating new session",
                    session.pool_session_id,
                    session.session_id,
                    exc,
                )
                session.connector_attached = False
                pool_session = None

        if pool_session is None:
            pool_session = await self.pool.create_session(
                workspace_dir=session.cwd,
                model=base_model,
                prefer_connector=prefer_connector,
            )
            session.connector_attached = False

        if getattr(pool_session, "model", None) != base_model:
            with contextlib.suppress(AttributeError):
                pool_session.model = base_model
            chat = getattr(pool_session, "chat", None)
            if chat is not None:
                with contextlib.suppress(AttributeError):
                    chat.model = base_model

        return pool_session

    async def run_turn(
        self,
        session: ACPSession,
        prompt: str,
        sink: TurnSink,
        *,
        t3_proxy: T3ProxyClient | None = None,
        attachments: list[AttachmentSpec] | None = None,
    ) -> Literal["end_turn", "cancelled"]:
        """Run a single ACP turn using either the Connector Engine or Local Fallback Engine."""
        if not self._started:
            await self.start()

        turn = _ActiveTurn(task=asyncio.current_task())
        self._active_turns[session.session_id] = turn

        try:
            base_model, thinking_level = parse_model_id(session.model)
            prefer_connector = not self.local_only and bool(self.cfg.public_url.strip())

            pool_session = await _await_or_cancel(
                self._ensure_pool_session(
                    session,
                    base_model=base_model,
                    prefer_connector=prefer_connector,
                ),
                turn.cancel_event,
            )

            use_connector = (
                not self.local_only
                and bool(self.cfg.public_url.strip())
                and bool(getattr(pool_session, "connector_ready", False))
            )

            if use_connector:
                return await self._run_connector_turn(
                    session=session,
                    pool_session=pool_session,
                    prompt=prompt,
                    sink=sink,
                    turn=turn,
                    thinking_level=thinking_level,
                    t3_proxy=t3_proxy,
                    attachments=attachments,
                )

            return await self._run_local_fallback_turn(
                session=session,
                pool_session=pool_session,
                prompt=prompt,
                sink=sink,
                turn=turn,
                thinking_level=thinking_level,
                attachments=attachments,
            )
        except asyncio.CancelledError:
            return "cancelled"
        except Exception as exc:
            if turn.cancel_event.is_set():
                return "cancelled"
            logger.exception("Turn failed for session_id=%s", session.session_id)
            with contextlib.suppress(Exception):
                await sink.failed(f"{type(exc).__name__}: {exc}")
            return "end_turn"
        finally:
            if turn.run_token is not None:
                with contextlib.suppress(Exception):
                    self.bridge.unregister_run(turn.run_token)
                turn.run_token = None
            if self._active_turns.get(session.session_id) is turn:
                self._active_turns.pop(session.session_id, None)

    async def _run_connector_turn(
        self,
        *,
        session: ACPSession,
        pool_session: Any,
        prompt: str,
        sink: TurnSink,
        turn: _ActiveTurn,
        thinking_level: str | None,
        t3_proxy: T3ProxyClient | None,
        attachments: list[AttachmentSpec] | None,
    ) -> Literal["end_turn", "cancelled"]:
        t3_available = bool(t3_proxy is not None and t3_proxy.is_connected)

        async def _event_cb(ev: dict[str, Any]) -> None:
            ev_kind = ev.get("kind")
            if ev_kind == "tool_start":
                await sink.tool_start(ev)
            elif ev_kind == "tool_end":
                await sink.tool_end(ev)
            elif ev_kind == "progress":
                text = str(ev.get("text") or "")
                if text:
                    await sink.progress(text)

        async def _permission_cb(req: dict[str, Any]) -> tuple[bool, str]:
            return await sink.request_permission(req)

        async def _t3_call_cb(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if t3_proxy is None or not t3_proxy.is_connected:
                return {"ok": False, "error": "t3_tools_unavailable"}
            return await t3_proxy.call_tool(tool_name, arguments)

        ctx = self.bridge.register_run(
            session_id=session.session_id,
            workspace_dir=session.cwd,
            mode=session.mode,
            approval_policy=session.approval_policy,
            t3_tools_available=t3_available,
            event_cb=_event_cb,
            permission_cb=_permission_cb,
            t3_call_cb=_t3_call_cb,
        )
        turn.run_token = ctx.run_token

        if turn.cancel_event.is_set():
            await self.bridge.cancel_run(ctx.run_token)
            return "cancelled"

        connector_name = (
            getattr(pool_session, "connector_name", None) or self.cfg.connector_name
        )
        attach_connector = not session.connector_attached
        include_full_header = session.turns == 0 or not session.connector_attached
        full_prompt = _build_connector_prompt(
            session,
            prompt,
            run_token=ctx.run_token,
            connector_name=connector_name,
            t3_tools_available=t3_available,
            include_full_header=include_full_header,
        )

        reply, updated_pool_session, _failed_over = await _await_or_cancel(
            self.pool.send_staged(
                pool_session.session_id,
                full_prompt,
                attachments=attachments,
                thinking_level=thinking_level,
                connector_name=connector_name,
                attach_connector=attach_connector,
                cancel_event=turn.cancel_event,
                progress_cb=sink.progress,
            ),
            turn.cancel_event,
        )

        if turn.cancel_event.is_set():
            return "cancelled"

        session.engine = "connector"
        session.connector_attached = bool(
            getattr(updated_pool_session, "connector_ready", True)
        )
        session.pool_session_id = updated_pool_session.session_id
        session.chat_url = _extract_chat_url(updated_pool_session)
        session.account_name = getattr(updated_pool_session, "account_name", None)
        session.turns += 1
        self.store.save(session)

        await sink.answer(
            reply.text,
            session.chat_url,
            dict(getattr(reply, "meta", None) or {}),
        )
        return "end_turn"

    async def _run_local_fallback_turn(
        self,
        *,
        session: ACPSession,
        pool_session: Any,
        prompt: str,
        sink: TurnSink,
        turn: _ActiveTurn,
        thinking_level: str | None,
        attachments: list[AttachmentSpec] | None,
    ) -> Literal["end_turn", "cancelled"]:
        if session.turns == 0 or session.engine != "local_fallback":
            await sink.progress("Using Local Read-Only Fallback Engine...")

        if turn.cancel_event.is_set():
            return "cancelled"

        initial_prompt = _build_fallback_prompt(
            session,
            prompt,
            include_context=(session.turns == 0 or session.engine != "local_fallback"),
        )
        reply, updated_pool_session, _failed_over = await _await_or_cancel(
            self.pool.send_staged(
                pool_session.session_id,
                initial_prompt,
                attachments=attachments,
                thinking_level=thinking_level,
                cancel_event=turn.cancel_event,
                progress_cb=sink.progress,
            ),
            turn.cancel_event,
        )

        for _round in range(_MAX_FALLBACK_ROUNDS):
            if turn.cancel_event.is_set():
                return "cancelled"
            req = parse_neon_resource_request(reply.text)
            if not req:
                break

            call_id = f"gwm-fb-{secrets.token_hex(6)}"
            title = _summarize_neon_request(req)
            await sink.tool_start(
                {
                    "kind": "tool_start",
                    "tool_call_id": call_id,
                    "tool": "workspace_explore",
                    "title": title,
                    "args": dict(req),
                }
            )
            try:
                resource_text, extra_paths = await _await_or_cancel(
                    asyncio.to_thread(
                        fulfill_neon_request_with_attachments,
                        session.cwd,
                        req,
                    ),
                    turn.cancel_event,
                )
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await sink.tool_end(
                        {
                            "kind": "tool_end",
                            "tool_call_id": call_id,
                            "tool": "workspace_explore",
                            "ok": False,
                            "preview": "Cancelled",
                        }
                    )
                raise
            except Exception as exc:
                err_msg = f"Explore error: {type(exc).__name__}: {exc}"
                await sink.tool_end(
                    {
                        "kind": "tool_end",
                        "tool_call_id": call_id,
                        "tool": "workspace_explore",
                        "ok": False,
                        "preview": err_msg[:500],
                    }
                )
                raise

            await sink.tool_end(
                {
                    "kind": "tool_end",
                    "tool_call_id": call_id,
                    "tool": "workspace_explore",
                    "ok": True,
                    "preview": resource_text[:500],
                }
            )

            extra_specs = _to_attachment_specs(session.cwd, extra_paths)
            reply, updated_pool_session, _failed_over = await _await_or_cancel(
                self.pool.send_staged(
                    updated_pool_session.session_id,
                    resource_text,
                    attachments=extra_specs or None,
                    thinking_level=thinking_level,
                    cancel_event=turn.cancel_event,
                    progress_cb=sink.progress,
                ),
                turn.cancel_event,
            )

        if turn.cancel_event.is_set():
            return "cancelled"

        session.engine = "local_fallback"
        session.connector_attached = False
        session.pool_session_id = updated_pool_session.session_id
        session.chat_url = _extract_chat_url(updated_pool_session)
        session.account_name = getattr(updated_pool_session, "account_name", None)
        session.turns += 1
        self.store.save(session)

        await sink.answer(
            reply.text,
            session.chat_url,
            dict(getattr(reply, "meta", None) or {}),
        )
        return "end_turn"


__all__ = ["ACPRunner", "TurnSink"]

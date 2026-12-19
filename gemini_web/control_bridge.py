"""Cross-platform loopback TCP JSON-Lines RPC + push-event control bridge.

Connects the ACP Agent host process (`ControlBridgeServer`) with the Remote MCP
Server (`ControlBridgeClient` over `127.0.0.1`, or `InProcessBridgeClient` for
zero-overhead in-process / test usage).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import tempfile
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

RunMode = Literal["agent", "orchestrator", "readonly"]
ApprovalPolicy = Literal["ask-writes", "ask-shell", "auto"]

VALID_MODES: frozenset[str] = frozenset({"agent", "orchestrator", "readonly"})
VALID_APPROVAL_POLICIES: frozenset[str] = frozenset({"ask-writes", "ask-shell", "auto"})
ALLOWED_T3_TOOLS: frozenset[str] = frozenset(
    {
        "delegate_task",
        "orchestrator_capabilities",
        "task_status",
        "task_cancel",
    }
)

MAX_FRAME_BYTES = 4 * 1024 * 1024  # 4 MiB per JSON-Line frame
AUTH_TIMEOUT_SECONDS = 10.0
BROADCAST_TIMEOUT_SECONDS = 2.0
MAX_CANCELLED_TOKEN_CACHE = 4096

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]
PermissionCallback = Callable[[dict[str, Any]], Awaitable[tuple[bool, str]]]
T3CallCallback = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _is_loopback_ip(host: str) -> bool:
    """Return True strictly for loopback IP literals (e.g. 127.0.0.1, ::1)."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_loopback_host(host: str) -> None:
    if not _is_loopback_ip(host):
        raise ValueError(
            f"Control bridge host must be a loopback IP literal (got {host!r})"
        )


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically with owner-only (0o600) permissions on POSIX."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload).encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    """Retrieve exceptions from detached background tasks to prevent warnings."""
    if task.cancelled():
        return
    with contextlib.suppress(BaseException):
        exc = task.exception()
        if exc is not None:
            logger.debug("Detached control bridge task failed: %r", exc)


def _encode_frame(message: dict[str, Any]) -> bytes:
    encoded = (
        json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    if len(encoded) > MAX_FRAME_BYTES:
        raise ValueError(
            f"Control bridge frame exceeds limit ({len(encoded)} > {MAX_FRAME_BYTES} bytes)"
        )
    return encoded


def _format_t3_result(result: Any) -> dict[str, Any]:
    if isinstance(result, dict) and isinstance(result.get("ok"), bool):
        if not result["ok"]:
            return {
                "ok": False,
                "error": str(result.get("error") or "t3_tool_error"),
            }
        if "result" in result and set(result.keys()) <= {"ok", "result"}:
            return {"ok": True, "result": result["result"]}
    return {"ok": True, "result": result}


@dataclass
class RunContext:
    run_token: str
    session_id: str
    workspace_dir: str
    mode: RunMode = "agent"
    approval_policy: ApprovalPolicy = "ask-writes"
    t3_tools_available: bool = False
    cancelled: bool = False
    created_at: float = field(default_factory=time.time)


@dataclass
class _RunEntry:
    ctx: RunContext
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    event_cb: EventCallback | None = None
    permission_cb: PermissionCallback | None = None
    t3_call_cb: T3CallCallback | None = None
    pending_permissions: set[asyncio.Future[tuple[bool, str]]] = field(
        default_factory=set
    )
    pending_permission_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    pending_t3_tasks: set[asyncio.Task[Any]] = field(default_factory=set)


@dataclass(eq=False)
class _ClientConnection:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    authenticated: bool = False

    async def send(self, message: dict[str, Any]) -> None:
        data = _encode_frame(message)
        async with self.write_lock:
            if self.writer.is_closing():
                raise ConnectionError("Client connection is closing")
            self.writer.write(data)
            await self.writer.drain()

    async def close(self) -> None:
        if not self.writer.is_closing():
            self.writer.close()
        with contextlib.suppress(OSError, asyncio.CancelledError, RuntimeError):
            await self.writer.wait_closed()


@runtime_checkable
class BridgeClientProtocol(Protocol):
    async def validate_run(self, run_token: str) -> dict[str, Any]: ...

    async def emit_event(self, run_token: str, event: dict[str, Any]) -> None: ...

    async def request_permission(
        self,
        run_token: str,
        *,
        tool_call_id: str,
        tool_name: str,
        title: str,
        args: dict[str, Any],
        kind: str,
        timeout: float = 120.0,
    ) -> tuple[bool, str]: ...

    async def call_t3_tool(
        self,
        run_token: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = 60.0,
    ) -> dict[str, Any]: ...

    def get_cancel_event(self, run_token: str) -> asyncio.Event: ...


class InProcessBridgeClient:
    """Zero-overhead in-process bridge client sharing state with a server."""

    def __init__(self, server: ControlBridgeServer) -> None:
        self._server = server

    async def validate_run(self, run_token: str) -> dict[str, Any]:
        return self._server._validate_run_internal(run_token)

    async def emit_event(self, run_token: str, event: dict[str, Any]) -> None:
        res = await self._server._emit_event_internal(run_token, event)
        if not res.get("ok"):
            logger.warning(
                "emit_event failed for run_token=%s: %s",
                run_token[:8],
                res.get("error"),
            )

    async def request_permission(
        self,
        run_token: str,
        *,
        tool_call_id: str,
        tool_name: str,
        title: str,
        args: dict[str, Any],
        kind: str,
        timeout: float = 120.0,
    ) -> tuple[bool, str]:
        return await self._server._request_permission_internal(
            run_token,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            title=title,
            args=args,
            kind=kind,
            timeout=timeout,
        )

    async def call_t3_tool(
        self,
        run_token: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        return await self._server._call_t3_tool_internal(
            run_token,
            tool_name,
            arguments,
            timeout=timeout,
        )

    def get_cancel_event(self, run_token: str) -> asyncio.Event:
        return self._server._get_cancel_event_internal(run_token)


class ControlBridgeServer:
    """Loopback TCP JSON-Lines RPC + push-event server hosted by the ACP agent."""

    def __init__(self, secret: str | None = None) -> None:
        if secret is not None and not secret:
            raise ValueError("Control bridge secret must be non-empty")
        self.secret: str = secret if secret is not None else secrets.token_urlsafe(32)
        self.host: str | None = None
        self.port: int | None = None
        self._discovery_file: Path | None = None
        self._server: asyncio.AbstractServer | None = None
        self._runs: dict[str, _RunEntry] = {}
        self._clients: set[_ClientConnection] = set()
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False

    @property
    def is_running(self) -> bool:
        return self._server is not None

    async def start(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        discovery_file: Path | None = None,
    ) -> tuple[str, int]:
        """Start listening on a loopback IP address and optionally write discovery JSON."""
        if self._server is not None:
            raise RuntimeError("ControlBridgeServer is already running")
        _validate_loopback_host(host)
        if not (0 <= port <= 65535):
            raise ValueError(f"Invalid port: {port}")

        self._stopping = False
        server = await asyncio.start_server(
            self._handle_client,
            host=host,
            port=port,
            limit=MAX_FRAME_BYTES,
        )
        sockets = server.sockets or []
        if not sockets:
            server.close()
            await server.wait_closed()
            raise RuntimeError("ControlBridgeServer failed to bind a socket")

        actual_host, actual_port = sockets[0].getsockname()[:2]
        self._server = server
        self.host = str(actual_host)
        self.port = int(actual_port)

        if discovery_file is not None:
            disc_path = Path(discovery_file)
            try:
                _write_json_atomic(
                    disc_path,
                    {
                        "host": self.host,
                        "port": self.port,
                        "secret": self.secret,
                        "pid": os.getpid(),
                    },
                )
            except Exception:
                self._server = None
                self.host = None
                self.port = None
                server.close()
                await server.wait_closed()
                raise
            self._discovery_file = disc_path

        return self.host, self.port

    async def stop(self) -> None:
        """Close the server, disconnect all clients, and remove owned discovery file."""
        self._stopping = True

        # Unblock any pending permission or T3 call waiters across all runs.
        for entry in list(self._runs.values()):
            self._unblock_entry(entry, reason="server_stopped")

        server = self._server
        self._server = None
        if server is not None:
            server.close()

        clients = list(self._clients)
        self._clients.clear()
        for conn in clients:
            for task in list(conn.tasks):
                task.cancel()

        handler_tasks = list(self._client_tasks)
        self._client_tasks.clear()
        for task in handler_tasks:
            task.cancel()

        await asyncio.gather(*(conn.close() for conn in clients), return_exceptions=True)

        pending_tasks = list(handler_tasks)
        for conn in clients:
            pending_tasks.extend(conn.tasks)
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)

        if server is not None:
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await server.wait_closed()

        self._remove_owned_discovery_file()
        self.host = None
        self.port = None

    def _remove_owned_discovery_file(self) -> None:
        disc_path = self._discovery_file
        self._discovery_file = None
        if disc_path is None:
            return
        try:
            if not disc_path.exists():
                return
            data = json.loads(disc_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("pid") == os.getpid():
                disc_path.unlink()
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("Could not remove discovery file %s: %s", disc_path, exc)

    def register_run(
        self,
        *,
        session_id: str,
        workspace_dir: str,
        mode: str = "agent",
        approval_policy: str = "ask-writes",
        t3_tools_available: bool = False,
        event_cb: EventCallback | None = None,
        permission_cb: PermissionCallback | None = None,
        t3_call_cb: T3CallCallback | None = None,
    ) -> RunContext:
        if mode not in VALID_MODES:
            raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}")
        if approval_policy not in VALID_APPROVAL_POLICIES:
            raise ValueError(
                f"Invalid approval_policy {approval_policy!r}; "
                f"expected one of {sorted(VALID_APPROVAL_POLICIES)}"
            )
        run_token = secrets.token_urlsafe(32)
        ctx = RunContext(
            run_token=run_token,
            session_id=session_id,
            workspace_dir=workspace_dir,
            mode=mode,  # type: ignore[arg-type]
            approval_policy=approval_policy,  # type: ignore[arg-type]
            t3_tools_available=t3_tools_available,
            cancelled=False,
            created_at=time.time(),
        )
        self._runs[run_token] = _RunEntry(
            ctx=ctx,
            event_cb=event_cb,
            permission_cb=permission_cb,
            t3_call_cb=t3_call_cb,
        )
        return ctx

    def unregister_run(self, run_token: str) -> None:
        entry = self._runs.pop(run_token, None)
        if entry is None:
            return
        reason = "run_cancelled" if entry.ctx.cancelled else "run_unregistered"
        self._unblock_entry(entry, reason=reason)

    async def cancel_run(self, run_token: str) -> bool:
        entry = self._runs.get(run_token)
        if entry is None:
            return False
        entry.ctx.cancelled = True
        self._unblock_entry(entry, reason="run_cancelled")

        # Push cancellation notification to every authenticated connected client.
        message = {"type": "run_cancelled", "run_token": run_token}
        await self._broadcast(message)
        return True

    def get_run(self, run_token: str) -> RunContext | None:
        entry = self._runs.get(run_token)
        return entry.ctx if entry is not None else None

    def make_inprocess_client(self) -> InProcessBridgeClient:
        return InProcessBridgeClient(self)

    def _unblock_entry(self, entry: _RunEntry, *, reason: str) -> None:
        entry.cancel_event.set()
        for fut in list(entry.pending_permissions):
            if not fut.done():
                fut.set_result((False, reason))
        for task in list(entry.pending_permission_tasks):
            if not task.done():
                task.cancel()
        for task in list(entry.pending_t3_tasks):
            if not task.done():
                task.cancel()

    async def _broadcast(self, message: dict[str, Any]) -> None:
        targets = [conn for conn in self._clients if conn.authenticated]
        if not targets:
            return

        async def _send_one(conn: _ClientConnection) -> None:
            try:
                await asyncio.wait_for(
                    conn.send(message), timeout=BROADCAST_TIMEOUT_SECONDS
                )
            except Exception:
                self._clients.discard(conn)
                await conn.close()

        await asyncio.gather(*(_send_one(conn) for conn in targets), return_exceptions=True)

    def _get_cancel_event_internal(self, run_token: str) -> asyncio.Event:
        entry = self._runs.get(run_token)
        if entry is not None:
            return entry.cancel_event
        return asyncio.Event()

    def _validate_run_internal(self, run_token: str) -> dict[str, Any]:
        entry = self._runs.get(run_token)
        if entry is None:
            return {"ok": False, "error": "invalid_run_token"}
        ctx = entry.ctx
        return {
            "ok": True,
            "session_id": ctx.session_id,
            "workspace_dir": ctx.workspace_dir,
            "mode": ctx.mode,
            "approval_policy": ctx.approval_policy,
            "t3_tools_available": ctx.t3_tools_available,
            "cancelled": ctx.cancelled,
        }

    async def _emit_event_internal(
        self, run_token: str, event: dict[str, Any]
    ) -> dict[str, Any]:
        entry = self._runs.get(run_token)
        if entry is None:
            return {"ok": False, "error": "invalid_run_token"}
        if entry.event_cb is None:
            return {"ok": True}
        try:
            await entry.event_cb(dict(event))
            return {"ok": True}
        except Exception as exc:
            logger.exception("event_cb raised for session_id=%s", entry.ctx.session_id)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def _request_permission_internal(
        self,
        run_token: str,
        *,
        tool_call_id: str,
        tool_name: str,
        title: str,
        args: dict[str, Any],
        kind: str,
        timeout: float = 120.0,
    ) -> tuple[bool, str]:
        entry = self._runs.get(run_token)
        if entry is None:
            return False, "invalid_run_token"
        if entry.ctx.cancelled:
            return False, "run_cancelled"
        if entry.permission_cb is None:
            if entry.ctx.approval_policy == "auto":
                return True, "auto_approved"
            return False, "no_permission_handler"

        loop = asyncio.get_running_loop()
        cancel_fut: asyncio.Future[tuple[bool, str]] = loop.create_future()
        payload = {
            "run_token": run_token,
            "session_id": entry.ctx.session_id,
            "workspace_dir": entry.ctx.workspace_dir,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "title": title,
            "args": dict(args),
            "kind": kind,
        }
        cb_task = asyncio.create_task(entry.permission_cb(payload))
        cb_task.add_done_callback(_consume_task_exception)
        entry.pending_permissions.add(cancel_fut)
        entry.pending_permission_tasks.add(cb_task)

        try:
            done, _pending = await asyncio.wait(
                {cb_task, cancel_fut},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_fut in done:
                if not cb_task.done():
                    cb_task.cancel()
                return cancel_fut.result()
            if entry.ctx.cancelled:
                if not cb_task.done():
                    cb_task.cancel()
                return False, "run_cancelled"
            if cb_task in done:
                try:
                    result = cb_task.result()
                except asyncio.CancelledError:
                    return False, "run_cancelled"
                except Exception as exc:
                    return False, f"permission_error: {type(exc).__name__}: {exc}"
                if (
                    isinstance(result, tuple)
                    and len(result) == 2
                ):
                    return bool(result[0]), str(result[1])
                return False, "invalid_permission_response"

            # Timed out
            if not cb_task.done():
                cb_task.cancel()
            return False, "permission_timeout"
        except asyncio.CancelledError:
            if not cb_task.done():
                cb_task.cancel()
            raise
        finally:
            entry.pending_permissions.discard(cancel_fut)
            entry.pending_permission_tasks.discard(cb_task)

    async def _call_t3_tool_internal(
        self,
        run_token: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        entry = self._runs.get(run_token)
        if entry is None:
            return {"ok": False, "error": "invalid_run_token"}
        if entry.ctx.cancelled:
            return {"ok": False, "error": "run_cancelled"}
        if tool_name not in ALLOWED_T3_TOOLS:
            return {"ok": False, "error": f"disallowed_t3_tool: {tool_name}"}
        if entry.t3_call_cb is None:
            return {"ok": False, "error": "t3_tools_unavailable"}

        cb_task = asyncio.create_task(entry.t3_call_cb(tool_name, dict(arguments)))
        cb_task.add_done_callback(_consume_task_exception)
        entry.pending_t3_tasks.add(cb_task)
        cancel_wait_task = asyncio.create_task(entry.cancel_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {cb_task, cancel_wait_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if entry.ctx.cancelled or (
                cancel_wait_task in done and not cb_task.done()
            ):
                if not cb_task.done():
                    cb_task.cancel()
                return {"ok": False, "error": "run_cancelled"}
            if cb_task in done:
                try:
                    raw_result = cb_task.result()
                except asyncio.CancelledError:
                    return {"ok": False, "error": "run_cancelled"}
                except Exception as exc:
                    return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                return _format_t3_result(raw_result)

            if not cb_task.done():
                cb_task.cancel()
            return {"ok": False, "error": "t3_tool_timeout"}
        except asyncio.CancelledError:
            if not cb_task.done():
                cb_task.cancel()
            raise
        finally:
            if not cancel_wait_task.done():
                cancel_wait_task.cancel()
            entry.pending_t3_tasks.discard(cb_task)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        current_task = asyncio.current_task()
        if current_task is not None:
            self._client_tasks.add(current_task)

        conn = _ClientConnection(reader=reader, writer=writer)
        self._clients.add(conn)
        try:
            # First frame MUST be valid authentication.
            try:
                raw_auth = await asyncio.wait_for(
                    reader.readline(), timeout=AUTH_TIMEOUT_SECONDS
                )
            except (TimeoutError, asyncio.LimitOverrunError, ValueError):
                with contextlib.suppress(Exception):
                    await conn.send({"type": "auth_error", "error": "auth_timeout_or_invalid"})
                return

            if not raw_auth:
                return

            try:
                auth_msg = json.loads(raw_auth.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                with contextlib.suppress(Exception):
                    await conn.send({"type": "auth_error", "error": "invalid_json"})
                return

            if (
                not isinstance(auth_msg, dict)
                or auth_msg.get("type") != "auth"
                or not isinstance(auth_msg.get("secret"), str)
                or not hmac.compare_digest(auth_msg["secret"], self.secret)
            ):
                with contextlib.suppress(Exception):
                    await conn.send({"type": "auth_error", "error": "unauthorized"})
                return

            conn.authenticated = True
            await conn.send({"type": "auth_ok"})

            # Authenticated message loop: dispatch each RPC concurrently.
            while not self._stopping:
                try:
                    raw_line = await reader.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    with contextlib.suppress(Exception):
                        await conn.send({"type": "error", "error": "frame_too_large"})
                    break
                if not raw_line:
                    break
                try:
                    msg = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    with contextlib.suppress(Exception):
                        await conn.send({"type": "error", "error": "invalid_json"})
                    break

                if not isinstance(msg, dict) or msg.get("type") != "req":
                    with contextlib.suppress(Exception):
                        await conn.send({"type": "error", "error": "invalid_message_type"})
                    continue

                task = asyncio.create_task(self._dispatch_request(conn, msg))
                conn.tasks.add(task)
                task.add_done_callback(conn.tasks.discard)
                task.add_done_callback(_consume_task_exception)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            self._clients.discard(conn)
            for task in list(conn.tasks):
                task.cancel()
            if conn.tasks:
                await asyncio.gather(*list(conn.tasks), return_exceptions=True)
            await conn.close()
            if current_task is not None:
                self._client_tasks.discard(current_task)

    async def _dispatch_request(
        self, conn: _ClientConnection, msg: dict[str, Any]
    ) -> None:
        req_id = msg.get("req_id")
        method = msg.get("method")
        params = msg.get("params")
        if not isinstance(req_id, str) or not req_id:
            with contextlib.suppress(Exception):
                await conn.send({"type": "error", "error": "missing_req_id"})
            return
        if not isinstance(params, dict):
            with contextlib.suppress(Exception):
                await conn.send(
                    {
                        "type": "res",
                        "req_id": req_id,
                        "ok": False,
                        "error": "params must be an object",
                    }
                )
            return

        try:
            if method == "validate_run":
                run_token = params.get("run_token")
                if not isinstance(run_token, str):
                    response = {"type": "res", "req_id": req_id, "ok": False, "error": "invalid_params"}
                else:
                    data = self._validate_run_internal(run_token)
                    response = {"type": "res", "req_id": req_id, "ok": True, "data": data}
            elif method == "emit_event":
                run_token = params.get("run_token")
                event = params.get("event")
                if not isinstance(run_token, str) or not isinstance(event, dict):
                    response = {"type": "res", "req_id": req_id, "ok": False, "error": "invalid_params"}
                else:
                    res = await self._emit_event_internal(run_token, event)
                    if res.get("ok"):
                        response = {"type": "res", "req_id": req_id, "ok": True, "data": res}
                    else:
                        response = {
                            "type": "res",
                            "req_id": req_id,
                            "ok": False,
                            "error": str(res.get("error") or "emit_event_failed"),
                        }
            elif method == "request_permission":
                run_token = params.get("run_token")
                tool_call_id = params.get("tool_call_id")
                tool_name = params.get("tool_name")
                title = params.get("title")
                args = params.get("args")
                kind = params.get("kind")
                timeout_raw = params.get("timeout", 120.0)
                if (
                    not isinstance(run_token, str)
                    or not isinstance(tool_call_id, str)
                    or not isinstance(tool_name, str)
                    or not isinstance(title, str)
                    or not isinstance(args, dict)
                    or not isinstance(kind, str)
                    or not isinstance(timeout_raw, (int, float))
                    or timeout_raw <= 0
                ):
                    response = {"type": "res", "req_id": req_id, "ok": False, "error": "invalid_params"}
                else:
                    allowed, reason = await self._request_permission_internal(
                        run_token,
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        title=title,
                        args=args,
                        kind=kind,
                        timeout=float(timeout_raw),
                    )
                    response = {
                        "type": "res",
                        "req_id": req_id,
                        "ok": True,
                        "data": {"allowed": allowed, "reason": reason},
                    }
            elif method == "call_t3_tool":
                run_token = params.get("run_token")
                tool_name = params.get("tool_name")
                arguments = params.get("arguments")
                timeout_raw = params.get("timeout", 60.0)
                if (
                    not isinstance(run_token, str)
                    or not isinstance(tool_name, str)
                    or not isinstance(arguments, dict)
                    or not isinstance(timeout_raw, (int, float))
                    or timeout_raw <= 0
                ):
                    response = {"type": "res", "req_id": req_id, "ok": False, "error": "invalid_params"}
                else:
                    data = await self._call_t3_tool_internal(
                        run_token,
                        tool_name,
                        arguments,
                        timeout=float(timeout_raw),
                    )
                    response = {"type": "res", "req_id": req_id, "ok": True, "data": data}
            else:
                response = {
                    "type": "res",
                    "req_id": req_id,
                    "ok": False,
                    "error": f"unknown_method: {method}",
                }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Unhandled error dispatching bridge method=%r", method)
            response = {
                "type": "res",
                "req_id": req_id,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }

        with contextlib.suppress(ConnectionError, OSError):
            await conn.send(response)


class ControlBridgeClient:
    """Async TCP JSON-Lines RPC client with multiplexed push notifications."""

    def __init__(self) -> None:
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[Any] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._cancel_events: weakref.WeakValueDictionary[str, asyncio.Event] = (
            weakref.WeakValueDictionary()
        )
        self._cancelled_tokens: collections.OrderedDict[str, None] = (
            collections.OrderedDict()
        )
        self._host: str | None = None
        self._port: int | None = None
        self._secret: str | None = None
        self._discovery_path: Path | None = None
        self._disconnect_error: Exception | None = None

    @property
    def is_connected(self) -> bool:
        return (
            self._writer is not None
            and not self._writer.is_closing()
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    async def __aenter__(self) -> ControlBridgeClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def connect(
        self,
        host: str,
        port: int,
        secret: str,
        *,
        auth_timeout: float = AUTH_TIMEOUT_SECONDS,
    ) -> None:
        """Connect to a loopback ControlBridgeServer and authenticate."""
        _validate_loopback_host(host)
        if not (1 <= port <= 65535):
            raise ValueError(f"Invalid port: {port}")
        if not secret:
            raise ValueError("Bridge secret must be non-empty")

        await self.close()
        self._disconnect_error = None

        reader, writer = await asyncio.open_connection(
            host=host,
            port=port,
            limit=MAX_FRAME_BYTES,
        )
        try:
            auth_frame = _encode_frame({"type": "auth", "secret": secret})
            writer.write(auth_frame)
            await writer.drain()

            raw_reply = await asyncio.wait_for(reader.readline(), timeout=auth_timeout)
            if not raw_reply:
                raise PermissionError("Control bridge closed connection during authentication")
            reply = json.loads(raw_reply.decode("utf-8"))
            if not isinstance(reply, dict) or reply.get("type") != "auth_ok":
                err = reply.get("error") if isinstance(reply, dict) else "invalid_auth_reply"
                raise PermissionError(f"Control bridge authentication failed: {err}")
        except Exception:
            writer.close()
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await writer.wait_closed()
            raise

        self._host = host
        self._port = port
        self._secret = secret
        self._reader = reader
        self._writer = writer
        self._reader_task = asyncio.create_task(self._reader_loop(reader))

    @classmethod
    async def from_discovery_file(cls, path: Path) -> ControlBridgeClient:
        """Load host/port/secret from an atomic discovery file and connect."""
        disc_path = Path(path)
        data = json.loads(disc_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid discovery file format: {disc_path}")
        host = data.get("host")
        port = data.get("port")
        secret = data.get("secret")
        if (
            not isinstance(host, str)
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not isinstance(secret, str)
        ):
            raise ValueError(f"Discovery file missing required host/port/secret: {disc_path}")

        client = cls()
        client._discovery_path = disc_path
        await client.connect(host, port, secret)
        return client

    async def reconnect(self) -> None:
        """Reconnect using the discovery file (if any) or saved connection details."""
        if self._discovery_path is not None:
            data = json.loads(self._discovery_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Invalid discovery file format: {self._discovery_path}")
            host = data.get("host")
            port = data.get("port")
            secret = data.get("secret")
            if (
                not isinstance(host, str)
                or not isinstance(port, int)
                or isinstance(port, bool)
                or not isinstance(secret, str)
            ):
                raise ValueError(
                    f"Discovery file missing required host/port/secret: {self._discovery_path}"
                )
            await self.connect(host, port, secret)
            return
        if self._host is None or self._port is None or self._secret is None:
            raise ConnectionError("Cannot reconnect: no previous connection parameters")
        await self.connect(self._host, self._port, self._secret)

    async def close(self) -> None:
        reader_task = self._reader_task
        self._reader_task = None
        writer = self._writer
        self._writer = None
        self._reader = None

        if writer is not None and not writer.is_closing():
            writer.close()

        current = asyncio.current_task()
        if reader_task is not None and reader_task is not current:
            if not reader_task.done():
                reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader_task

        if writer is not None:
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await writer.wait_closed()

        self._fail_all_pending(ConnectionError("Control bridge client closed"))

    def _mark_cancelled(self, run_token: str) -> None:
        self._cancelled_tokens[run_token] = None
        self._cancelled_tokens.move_to_end(run_token)
        while len(self._cancelled_tokens) > MAX_CANCELLED_TOKEN_CACHE:
            self._cancelled_tokens.popitem(last=False)
        ev = self._cancel_events.get(run_token)
        if ev is not None:
            ev.set()

    def _fail_all_pending(self, exc: Exception) -> None:
        self._disconnect_error = exc
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    async def _reader_loop(self, reader: asyncio.StreamReader) -> None:
        close_exc: Exception = ConnectionError("Control bridge server closed connection")
        try:
            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                msg = json.loads(raw_line.decode("utf-8"))
                if not isinstance(msg, dict):
                    continue
                msg_type = msg.get("type")
                if msg_type == "res":
                    req_id = msg.get("req_id")
                    if isinstance(req_id, str):
                        fut = self._pending.pop(req_id, None)
                        if fut is not None and not fut.done():
                            fut.set_result(msg)
                elif msg_type == "run_cancelled":
                    run_token = msg.get("run_token")
                    if isinstance(run_token, str):
                        self._mark_cancelled(run_token)
                elif msg_type == "error":
                    logger.warning("Control bridge server error frame: %s", msg.get("error"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            close_exc = ConnectionError(f"Control bridge read error: {exc}")
        finally:
            self._fail_all_pending(close_exc)
            writer = self._writer
            if writer is not None and not writer.is_closing():
                writer.close()

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = 30.0,
    ) -> dict[str, Any]:
        if not self.is_connected or self._writer is None:
            raise ConnectionError(
                str(self._disconnect_error or "Control bridge client is not connected")
            )

        req_id = secrets.token_hex(12)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        frame = _encode_frame(
            {"type": "req", "req_id": req_id, "method": method, "params": params}
        )
        try:
            async with self._write_lock:
                if self._writer is None or self._writer.is_closing():
                    raise ConnectionError("Control bridge connection is closed")
                self._writer.write(frame)
                await self._writer.drain()
            if timeout is None:
                return await fut
            return await asyncio.wait_for(fut, timeout=timeout)
        except BaseException:
            self._pending.pop(req_id, None)
            raise

    def get_cancel_event(self, run_token: str) -> asyncio.Event:
        ev = self._cancel_events.get(run_token)
        if ev is None:
            ev = asyncio.Event()
            if run_token in self._cancelled_tokens:
                ev.set()
            self._cancel_events[run_token] = ev
        elif run_token in self._cancelled_tokens:
            ev.set()
        return ev

    async def validate_run(self, run_token: str) -> dict[str, Any]:
        resp = await self._rpc("validate_run", {"run_token": run_token})
        if not resp.get("ok"):
            return {"ok": False, "error": str(resp.get("error") or "rpc_error")}
        data = resp.get("data")
        if not isinstance(data, dict):
            return {"ok": False, "error": "invalid_response"}
        if data.get("ok") and data.get("cancelled"):
            self._mark_cancelled(run_token)
        return data

    async def emit_event(self, run_token: str, event: dict[str, Any]) -> None:
        resp = await self._rpc(
            "emit_event",
            {"run_token": run_token, "event": dict(event)},
        )
        if not resp.get("ok"):
            logger.warning(
                "emit_event failed for run_token=%s: %s",
                run_token[:8],
                resp.get("error"),
            )

    async def request_permission(
        self,
        run_token: str,
        *,
        tool_call_id: str,
        tool_name: str,
        title: str,
        args: dict[str, Any],
        kind: str,
        timeout: float = 120.0,
    ) -> tuple[bool, str]:
        cancel_ev = self.get_cancel_event(run_token)
        if cancel_ev.is_set():
            return False, "run_cancelled"

        rpc_task = asyncio.create_task(
            self._rpc(
                "request_permission",
                {
                    "run_token": run_token,
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "title": title,
                    "args": dict(args),
                    "kind": kind,
                    "timeout": timeout,
                },
                timeout=timeout + 5.0,
            )
        )
        cancel_task = asyncio.create_task(cancel_ev.wait())
        try:
            done, _pending = await asyncio.wait(
                {rpc_task, cancel_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_ev.is_set() and (cancel_task in done or not rpc_task.done()):
                if not rpc_task.done():
                    rpc_task.cancel()
                return False, "run_cancelled"
            if rpc_task in done:
                resp = rpc_task.result()
                if not resp.get("ok"):
                    return False, str(resp.get("error") or "permission_rpc_error")
                data = resp.get("data")
                if isinstance(data, dict):
                    return bool(data.get("allowed")), str(data.get("reason") or "")
                return False, "invalid_permission_response"
            if not rpc_task.done():
                rpc_task.cancel()
            return False, "permission_timeout"
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
            if not rpc_task.done():
                rpc_task.cancel()
                rpc_task.add_done_callback(_consume_task_exception)

    async def call_t3_tool(
        self,
        run_token: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        cancel_ev = self.get_cancel_event(run_token)
        if cancel_ev.is_set():
            return {"ok": False, "error": "run_cancelled"}

        rpc_task = asyncio.create_task(
            self._rpc(
                "call_t3_tool",
                {
                    "run_token": run_token,
                    "tool_name": tool_name,
                    "arguments": dict(arguments),
                    "timeout": timeout,
                },
                timeout=timeout + 5.0,
            )
        )
        cancel_task = asyncio.create_task(cancel_ev.wait())
        try:
            done, _pending = await asyncio.wait(
                {rpc_task, cancel_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_ev.is_set() and (cancel_task in done or not rpc_task.done()):
                if not rpc_task.done():
                    rpc_task.cancel()
                return {"ok": False, "error": "run_cancelled"}
            if rpc_task in done:
                resp = rpc_task.result()
                if not resp.get("ok"):
                    return {"ok": False, "error": str(resp.get("error") or "rpc_error")}
                data = resp.get("data")
                if isinstance(data, dict):
                    return data
                return {"ok": False, "error": "invalid_response"}
            if not rpc_task.done():
                rpc_task.cancel()
            return {"ok": False, "error": "t3_tool_timeout"}
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
            if not rpc_task.done():
                rpc_task.cancel()
                rpc_task.add_done_callback(_consume_task_exception)

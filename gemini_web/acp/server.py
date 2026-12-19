"""Cross-platform ACP JSON-RPC 2.0 stdio server with modes, live diffs, and interactive permissions."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import mimetypes
import os
import secrets
import shutil
import sys
import tempfile
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from gemini_web import __version__
from gemini_web.acp.runner import ACPRunner
from gemini_web.acp.sessions import ACPSession, generate_session_id, valid_session_id
from gemini_web.acp.t3_proxy import T3ProxyClient, find_t3_mcp_server
from gemini_web.browser.ingest import AttachmentSpec
from gemini_web.config import AVAILABLE_ACP_MODELS, AppConfig, load_config
from gemini_web.control_bridge import VALID_APPROVAL_POLICIES, VALID_MODES
from gemini_web.security.workspace_context import resolve_jailed_path

logger = logging.getLogger(__name__)

ACP_MODES: list[dict[str, str]] = [
    {
        "id": "agent",
        "name": "Agent",
        "description": (
            "Full workspace access: read, search, edit/write files, run sandboxed commands, "
            "and use T3 subagents subject to approval policy."
        ),
    },
    {
        "id": "orchestrator",
        "name": "Orchestrator",
        "description": (
            "Read-only workspace inspection plus T3 Code subagent delegation. "
            "Direct file edits and shell commands are blocked."
        ),
    },
    {
        "id": "readonly",
        "name": "Read-Only",
        "description": (
            "Strict read-only exploration and analysis. "
            "File edits, shell commands, and T3 delegation are blocked."
        ),
    },
]

_AVAILABLE_MODEL_IDS: frozenset[str] = frozenset(
    m["modelId"] for m in AVAILABLE_ACP_MODELS
)

_TOOL_KIND_MAP: dict[str, str] = {
    "list_files": "read",
    "read_file": "read",
    "git_status": "read",
    "git_diff": "read",
    "git_log": "read",
    "git_show": "read",
    "workspace_explore": "read",
    "search": "search",
    "glob_files": "search",
    "edit_file": "edit",
    "write_file": "edit",
    "run_command": "execute",
}

_ERR_PARSE = -32700
_ERR_INVALID_REQUEST = -32600
_ERR_METHOD_NOT_FOUND = -32601
_ERR_INVALID_PARAMS = -32602
_ERR_INTERNAL = -32603
_ERR_CONCURRENT_PROMPT = -32000
_ERR_SESSION_NOT_FOUND = -32002


class _RPCError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _map_acp_kind(raw_kind: str, tool_name: str) -> str:
    if tool_name in _TOOL_KIND_MAP:
        return _TOOL_KIND_MAP[tool_name]
    lower = (raw_kind or "").strip().lower()
    if lower in {"read", "search", "edit", "execute", "other"}:
        return lower
    return "other"


def _extract_locations(workspace_dir: str, args: dict[str, Any]) -> list[dict[str, str]]:
    raw_path = args.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return []
    try:
        resolved = resolve_jailed_path(workspace_dir, raw_path, allow_missing=True)
        return [{"path": str(resolved)}]
    except ValueError:
        return []


def _file_uri_to_path(uri: str) -> Path | None:
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        raw_path = url2pathname(f"//{parsed.netloc}{parsed.path}")
    else:
        raw_path = url2pathname(parsed.path)
    if not raw_path:
        return None
    return Path(raw_path)


def _guess_extension(mime_type: str | None, default: str = ".bin") -> str:
    if mime_type:
        guessed = mimetypes.guess_extension(mime_type.split(";", 1)[0].strip())
        if guessed:
            return guessed
    return default


def _write_temp_attachment(
    temp_dir_holder: list[Path],
    *,
    b64_data: str,
    filename_hint: str,
    mime_type: str | None = None,
) -> Path | None:
    try:
        raw = base64.b64decode(b64_data, validate=False)
    except Exception:
        return None
    if not temp_dir_holder:
        temp_dir_holder.append(Path(tempfile.mkdtemp(prefix="gwm_acp_attach_")))
    safe_name = Path(filename_hint).name.strip() or f"attachment{_guess_extension(mime_type)}"
    if "." not in safe_name:
        safe_name += _guess_extension(mime_type)
    target = temp_dir_holder[0] / f"{secrets.token_hex(4)}_{safe_name}"
    target.write_bytes(raw)
    return target


def _extract_prompt_and_attachments(
    raw_prompt: Any,
    workspace_dir: str,
) -> tuple[str, list[AttachmentSpec], Path | None]:
    """Parse ACP prompt content blocks into (text, attachments, temp_dir_to_cleanup)."""
    if isinstance(raw_prompt, str):
        return raw_prompt, [], None
    if not isinstance(raw_prompt, list):
        raise _RPCError(_ERR_INVALID_PARAMS, "prompt must be a list of content blocks or a string")

    text_parts: list[str] = []
    attachments: list[AttachmentSpec] = []
    temp_dir_holder: list[Path] = []
    root = Path(workspace_dir).resolve(strict=False)

    def _add_path_attachment(path: Path, rel_hint: str | None = None) -> None:
        if not path.is_file():
            return
        if rel_hint:
            rel = rel_hint
        else:
            try:
                rel = path.resolve(strict=False).relative_to(root).as_posix()
            except ValueError:
                rel = path.name
        attachments.append(AttachmentSpec(path=path, rel_path=rel))

    for block in raw_prompt:
        if isinstance(block, str):
            text_parts.append(block)
            continue
        if not isinstance(block, dict):
            continue

        btype = block.get("type")
        if btype == "text":
            txt = block.get("text")
            if isinstance(txt, str):
                text_parts.append(txt)
        elif btype == "resource_link":
            uri = block.get("uri")
            if isinstance(uri, str) and uri.startswith("file://"):
                local = _file_uri_to_path(uri)
                if local is not None:
                    name = block.get("name")
                    _add_path_attachment(
                        local,
                        rel_hint=name if isinstance(name, str) and name.strip() else None,
                    )
        elif btype == "resource":
            res = block.get("resource")
            if not isinstance(res, dict):
                continue
            uri = str(res.get("uri") or "")
            if isinstance(res.get("text"), str):
                label = uri or "embedded_resource"
                text_parts.append(f"=== Embedded resource: {label} ===\n{res['text']}")
            elif isinstance(res.get("blob"), str) and res["blob"].strip():
                local_hint = _file_uri_to_path(uri).name if uri.startswith("file://") and _file_uri_to_path(uri) else "embedded"
                mime = res.get("mimeType") if isinstance(res.get("mimeType"), str) else None
                saved = _write_temp_attachment(
                    temp_dir_holder,
                    b64_data=res["blob"],
                    filename_hint=local_hint,
                    mime_type=mime,
                )
                if saved is not None:
                    _add_path_attachment(saved, rel_hint=local_hint)
            elif uri.startswith("file://"):
                local = _file_uri_to_path(uri)
                if local is not None:
                    _add_path_attachment(local)
        elif btype == "image":
            uri = block.get("uri")
            if isinstance(uri, str) and uri.startswith("file://"):
                local = _file_uri_to_path(uri)
                if local is not None:
                    _add_path_attachment(local)
                    continue
            data = block.get("data")
            if isinstance(data, str) and data.strip():
                mime = block.get("mimeType") if isinstance(block.get("mimeType"), str) else "image/png"
                saved = _write_temp_attachment(
                    temp_dir_holder,
                    b64_data=data,
                    filename_hint="image",
                    mime_type=mime,
                )
                if saved is not None:
                    _add_path_attachment(saved, rel_hint=saved.name)

    temp_dir = temp_dir_holder[0] if temp_dir_holder else None
    return "\n\n".join(text_parts), attachments, temp_dir


def _parse_permission_outcome(resp: dict[str, Any]) -> tuple[bool, str, bool]:
    """Return (allowed, reason, remember_always) from a session/request_permission response."""
    if not isinstance(resp, dict) or "error" in resp:
        return False, "cancelled", False

    raw_result = resp.get("result")
    outcome: dict[str, Any] | None = None
    if isinstance(raw_result, dict):
        inner = raw_result.get("outcome")
        if isinstance(inner, dict):
            outcome = inner
        elif isinstance(inner, str):
            outcome = raw_result

    if outcome is None:
        return False, "cancelled", False

    outcome_kind = str(outcome.get("outcome") or "").strip().lower()
    if outcome_kind == "cancelled":
        return False, "cancelled", False
    if outcome_kind != "selected":
        return False, "cancelled", False

    option_id = str(outcome.get("optionId") or "").strip()
    if option_id == "allow_once":
        return True, "approved_once", False
    if option_id == "allow_always":
        return True, "approved_always", True
    if option_id == "reject_once":
        return False, "user_rejected", False
    return False, "user_rejected", False


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    with contextlib.suppress(BaseException):
        exc = task.exception()
        if exc is not None:
            logger.debug("ACP background task raised: %r", exc)


class ACPSink:
    """TurnSink adapter translating runner callbacks into ACP session/update & permission RPCs."""

    def __init__(self, server: ACPServer, session: ACPSession) -> None:
        self._server = server
        self._session = session

    async def progress(self, text: str) -> None:
        if not text:
            return
        await self._server.send_session_update(
            self._session.session_id,
            {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": text},
            },
        )

    async def tool_start(self, rec: dict[str, Any]) -> None:
        tool_name = str(rec.get("tool") or "")
        raw_kind = str(rec.get("acp_kind") or rec.get("tool_kind") or "")
        args = rec.get("args") if isinstance(rec.get("args"), dict) else {}
        tool_call_id = str(rec.get("tool_call_id") or f"gwm-{secrets.token_hex(6)}")
        title = str(rec.get("title") or tool_name or "Tool call")

        update: dict[str, Any] = {
            "sessionUpdate": "tool_call",
            "toolCallId": tool_call_id,
            "title": title,
            "kind": _map_acp_kind(raw_kind, tool_name),
            "status": "in_progress",
            "rawInput": dict(args),
        }
        locations = _extract_locations(self._session.cwd, args)
        if locations:
            update["locations"] = locations
        await self._server.send_session_update(self._session.session_id, update)

    async def tool_end(self, rec: dict[str, Any]) -> None:
        tool_call_id = str(rec.get("tool_call_id") or "")
        ok = bool(rec.get("ok"))
        diff = rec.get("diff")

        content: list[dict[str, Any]]
        locations: list[dict[str, str]] = []
        if isinstance(diff, dict) and isinstance(diff.get("path"), str) and "newText" in diff:
            content = [
                {
                    "type": "diff",
                    "path": diff["path"],
                    "oldText": diff.get("oldText"),
                    "newText": str(diff.get("newText") if diff.get("newText") is not None else ""),
                }
            ]
            if diff["path"]:
                locations = [{"path": diff["path"]}]
        else:
            preview = str(rec.get("preview") or "")
            content = (
                [{"type": "content", "content": {"type": "text", "text": preview}}]
                if preview
                else []
            )

        update: dict[str, Any] = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_call_id,
            "status": "completed" if ok else "failed",
        }
        if content:
            update["content"] = content
        if locations:
            update["locations"] = locations
        await self._server.send_session_update(self._session.session_id, update)

    async def request_permission(self, req: dict[str, Any]) -> tuple[bool, str]:
        tool_name = str(req.get("tool_name") or "").strip()
        if tool_name and self._server.is_tool_always_allowed(
            self._session.session_id, tool_name
        ):
            return True, "approved_always"

        tool_call_id = str(
            req.get("tool_call_id") or f"gwm-perm-{secrets.token_hex(4)}"
        )
        args = req.get("args") if isinstance(req.get("args"), dict) else {}
        title = str(req.get("title") or tool_name or "Tool action")
        acp_kind = _map_acp_kind(str(req.get("kind") or ""), tool_name)

        params = {
            "sessionId": self._session.session_id,
            "toolCall": {
                "toolCallId": tool_call_id,
                "title": title,
                "kind": acp_kind,
                "status": "pending",
                "rawInput": dict(args),
            },
            "options": [
                {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                {
                    "optionId": "allow_always",
                    "name": "Always allow in session",
                    "kind": "allow_always",
                },
                {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
            ],
        }
        resp = await self._server.send_client_request(
            "session/request_permission",
            params,
        )
        allowed, reason, remember = _parse_permission_outcome(resp)
        if allowed and remember and tool_name:
            self._server.add_always_allowed_tool(self._session.session_id, tool_name)
        return allowed, reason

    async def answer(
        self,
        text: str,
        chat_url: str | None,
        meta: dict[str, Any],
    ) -> None:
        del meta
        body = text or ""
        if chat_url:
            footer = f"\n\nChat: {chat_url}"
            body = f"{body}{footer}" if body else f"Chat: {chat_url}"
        await self._server.send_session_update(
            self._session.session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": body},
            },
        )

    async def failed(self, error: str) -> None:
        message = (
            f"Error: {error}\n\n"
            "Run `gemini-web doctor` to diagnose configuration, browser profiles, "
            "or remote MCP connectivity."
        )
        await self._server.send_session_update(
            self._session.session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": message},
            },
        )


class ACPServer:
    """Bidirectional cross-platform JSON-RPC 2.0 ACP server over stdio or injectable streams."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        runner: ACPRunner | None = None,
        local_only: bool = False,
        input_stream: Any = None,
        output_stream: Any = None,
        send_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.local_only = bool(local_only)
        self.runner = (
            runner
            if runner is not None
            else ACPRunner(cfg, local_only=self.local_only)
        )
        self._input_stream = input_stream
        self._output_stream = output_stream
        self._send_callback = send_callback

        self._write_lock = asyncio.Lock()
        self._next_request_id = 1
        self._pending_client_requests: dict[int | str, asyncio.Future[dict[str, Any]]] = {}
        self._sessions: dict[str, ACPSession] = {}
        self._t3_proxies: dict[str, T3ProxyClient] = {}
        self._always_allowed_tools: dict[str, set[str]] = {}
        self._active_prompt_sessions: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def is_tool_always_allowed(self, session_id: str, tool_name: str) -> bool:
        return tool_name in self._always_allowed_tools.get(session_id, ())

    def add_always_allowed_tool(self, session_id: str, tool_name: str) -> None:
        self._always_allowed_tools.setdefault(session_id, set()).add(tool_name)

    def _get_or_load_session(self, session_id: Any) -> ACPSession:
        if not valid_session_id(session_id):
            raise _RPCError(_ERR_INVALID_PARAMS, f"Invalid sessionId: {session_id!r}")
        sess = self._sessions.get(session_id)
        if sess is not None:
            return sess
        loaded = self.runner.store.get(session_id)
        if loaded is None:
            raise _RPCError(_ERR_SESSION_NOT_FOUND, f"Session not found: {session_id}")
        self._sessions[session_id] = loaded
        return loaded

    def _session_models_payload(self, session: ACPSession) -> dict[str, Any]:
        return {
            "currentModelId": session.model,
            "availableModels": list(AVAILABLE_ACP_MODELS),
        }

    def _session_modes_payload(self, session: ACPSession) -> dict[str, Any]:
        return {
            "currentModeId": session.mode,
            "availableModes": list(ACP_MODES),
        }

    async def _connect_t3_proxy_safely(
        self,
        session_id: str,
        mcp_servers: Any,
        *,
        replace_only_if_present: bool = False,
    ) -> None:
        if not isinstance(mcp_servers, list):
            return
        spec = find_t3_mcp_server(mcp_servers)
        if spec is None:
            if not replace_only_if_present:
                old = self._t3_proxies.pop(session_id, None)
                if old is not None:
                    with contextlib.suppress(Exception):
                        await old.aclose()
            return

        old = self._t3_proxies.pop(session_id, None)
        if old is not None:
            with contextlib.suppress(Exception):
                await old.aclose()

        proxy = T3ProxyClient()
        try:
            connected = await proxy.connect(spec)
        except Exception as exc:
            logger.warning("T3ProxyClient failed to connect for %s: %s", session_id, exc)
            connected = False

        if connected:
            self._t3_proxies[session_id] = proxy
        else:
            with contextlib.suppress(Exception):
                await proxy.aclose()

    async def _write_message(self, message: dict[str, Any]) -> None:
        if self._send_callback is not None:
            await self._send_callback(message)
            return

        out = self._output_stream
        if isinstance(out, asyncio.Queue):
            await out.put(message)
            return

        encoded_str = json.dumps(message, ensure_ascii=False) + "\n"
        encoded_bytes = encoded_str.encode("utf-8")

        async with self._write_lock:
            target = out
            if target is None:
                target = getattr(sys.stdout, "buffer", None) or sys.stdout

            if isinstance(target, asyncio.StreamWriter):
                target.write(encoded_bytes)
                await target.drain()
                return

            def _write_sync() -> None:
                try:
                    target.write(encoded_bytes)
                except TypeError:
                    target.write(encoded_str)
                flush = getattr(target, "flush", None)
                if callable(flush):
                    flush()

            await asyncio.to_thread(_write_sync)

    async def send_session_update(
        self,
        session_id: str,
        update: dict[str, Any],
    ) -> None:
        await self._write_message(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": update,
                },
            }
        )

    async def send_client_request(
        self,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        req_id = self._next_request_id
        self._next_request_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_client_requests[req_id] = fut

        try:
            await self._write_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
            return await fut
        finally:
            self._pending_client_requests.pop(req_id, None)

    async def _send_result(self, req_id: Any, result: dict[str, Any]) -> None:
        await self._write_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": result,
            }
        )

    async def _send_error(
        self,
        req_id: Any,
        code: int,
        message: str,
        data: Any = None,
    ) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        await self._write_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": err,
            }
        )

    def _resolve_client_response(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        fut = self._pending_client_requests.get(req_id)
        if fut is not None and not fut.done():
            fut.set_result(msg)

    def _fail_pending_client_requests(self, message: str = "connection closed") -> None:
        for req_id, fut in list(self._pending_client_requests.items()):
            if not fut.done():
                fut.set_result(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": message}}
                )
        self._pending_client_requests.clear()

    async def _dispatch_message(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        has_id = "id" in msg and req_id is not None
        method = msg.get("method")

        if not isinstance(method, str) or not method:
            if has_id:
                await self._send_error(req_id, _ERR_INVALID_REQUEST, "Invalid Request")
            return

        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if has_id:
                await self._send_error(req_id, _ERR_INVALID_PARAMS, "params must be an object")
            return

        try:
            result = await self._handle_method(method, params)
            if has_id:
                await self._send_result(req_id, result)
        except _RPCError as exc:
            if has_id:
                await self._send_error(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:
            logger.exception("Unhandled error handling ACP method %r", method)
            if has_id:
                await self._send_error(
                    req_id,
                    _ERR_INTERNAL,
                    f"{type(exc).__name__}: {exc}",
                )

    async def _handle_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {
                        "image": True,
                        "audio": False,
                        "embeddedContext": True,
                    },
                },
                "authMethods": [],
                "agentInfo": {
                    "name": "gemini-web",
                    "title": "Gemini Web (Neon)",
                    "version": __version__,
                },
            }

        if method == "authenticate":
            return {}

        if method == "session/new":
            raw_cwd = params.get("cwd") or os.getcwd()
            if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                raise _RPCError(_ERR_INVALID_PARAMS, "cwd must be a non-empty string")
            cwd = str(Path(raw_cwd).expanduser().resolve(strict=False))

            model_id = params.get("modelId") or params.get("model") or self.cfg.default_model
            if not isinstance(model_id, str) or model_id not in _AVAILABLE_MODEL_IDS:
                raise _RPCError(
                    _ERR_INVALID_PARAMS,
                    f"Unsupported modelId: {model_id!r}; expected one of {sorted(_AVAILABLE_MODEL_IDS)}",
                )

            mode_id = params.get("modeId") or params.get("mode") or self.cfg.default_mode
            if not isinstance(mode_id, str) or mode_id not in VALID_MODES:
                raise _RPCError(
                    _ERR_INVALID_PARAMS,
                    f"Unsupported modeId: {mode_id!r}; expected one of {sorted(VALID_MODES)}",
                )

            session = ACPSession(
                session_id=generate_session_id(),
                cwd=cwd,
                model=model_id,
                mode=mode_id,  # type: ignore[arg-type]
                approval_policy=self.cfg.approval_policy,
            )
            self._sessions[session.session_id] = session
            self.runner.store.save(session)

            await self._connect_t3_proxy_safely(
                session.session_id,
                params.get("mcpServers"),
            )
            return {
                "sessionId": session.session_id,
                "models": self._session_models_payload(session),
                "modes": self._session_modes_payload(session),
            }

        if method in {"session/load", "session/resume", "unstable_resumeSession"}:
            session = self._get_or_load_session(params.get("sessionId"))
            raw_cwd = params.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                session.cwd = str(Path(raw_cwd).expanduser().resolve(strict=False))
                self.runner.store.save(session)
            if "mcpServers" in params:
                await self._connect_t3_proxy_safely(
                    session.session_id,
                    params.get("mcpServers"),
                    replace_only_if_present=True,
                )
            return {
                "sessionId": session.session_id,
                "models": self._session_models_payload(session),
                "modes": self._session_modes_payload(session),
            }

        if method == "session/set_model":
            session = self._get_or_load_session(params.get("sessionId"))
            model_id = params.get("modelId")
            if not isinstance(model_id, str) or model_id not in _AVAILABLE_MODEL_IDS:
                raise _RPCError(
                    _ERR_INVALID_PARAMS,
                    f"Unsupported modelId: {model_id!r}; expected one of {sorted(_AVAILABLE_MODEL_IDS)}",
                )
            session.model = model_id
            self.runner.store.save(session)
            return {}

        if method == "session/set_mode":
            session = self._get_or_load_session(params.get("sessionId"))
            mode_id = params.get("modeId")
            if not isinstance(mode_id, str) or mode_id not in VALID_MODES:
                raise _RPCError(
                    _ERR_INVALID_PARAMS,
                    f"Unsupported modeId: {mode_id!r}; expected one of {sorted(VALID_MODES)}",
                )
            session.mode = mode_id  # type: ignore[assignment]
            self.runner.store.save(session)
            await self.send_session_update(
                session.session_id,
                {
                    "sessionUpdate": "current_mode_update",
                    "currentModeId": mode_id,
                },
            )
            return {}

        if method == "session/prompt":
            session = self._get_or_load_session(params.get("sessionId"))
            sid = session.session_id
            if sid in self._active_prompt_sessions:
                raise _RPCError(
                    _ERR_CONCURRENT_PROMPT,
                    f"A prompt is already running for session {sid}",
                )

            self._active_prompt_sessions.add(sid)
            temp_dir: Path | None = None
            try:
                prompt_text, attachments, temp_dir = _extract_prompt_and_attachments(
                    params.get("prompt"),
                    session.cwd,
                )
                stop_reason = await self.runner.run_turn(
                    session,
                    prompt_text,
                    ACPSink(self, session),
                    t3_proxy=self._t3_proxies.get(sid),
                    attachments=attachments or None,
                )
                return {"stopReason": stop_reason}
            finally:
                self._active_prompt_sessions.discard(sid)
                if temp_dir is not None:
                    shutil.rmtree(temp_dir, ignore_errors=True)

        if method == "session/cancel":
            session_id = params.get("sessionId")
            if isinstance(session_id, str) and session_id:
                await self.runner.cancel(session_id)
            return {}

        raise _RPCError(_ERR_METHOD_NOT_FOUND, f"Method not found: {method}")

    async def handle_raw_line(self, raw_line: str | bytes | dict[str, Any]) -> None:
        """Process one incoming JSON-RPC line or decoded dict without blocking the reader loop."""
        if isinstance(raw_line, dict):
            msg = raw_line
        else:
            if isinstance(raw_line, bytes):
                text = raw_line.decode("utf-8", errors="replace").strip()
            else:
                text = raw_line.strip()
            if not text:
                return
            try:
                msg = json.loads(text)
            except json.JSONDecodeError as exc:
                await self._send_error(None, _ERR_PARSE, f"Parse error: {exc}")
                return

        if not isinstance(msg, dict):
            await self._send_error(None, _ERR_INVALID_REQUEST, "JSON-RPC message must be an object")
            return

        # Bidirectional JSON-RPC 2.0: responses to server-initiated requests have "id" and no "method".
        if "id" in msg and "method" not in msg:
            self._resolve_client_response(msg)
            return

        task = asyncio.create_task(self._dispatch_message(msg))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        task.add_done_callback(_consume_task_exception)

    async def _iter_incoming(self) -> Any:
        inp = self._input_stream
        if isinstance(inp, asyncio.Queue):
            while True:
                item = await inp.get()
                if item is None:
                    break
                yield item
            return

        if isinstance(inp, asyncio.StreamReader):
            while True:
                line = await inp.readline()
                if not line:
                    break
                yield line
            return

        # Cross-platform stdin/file-like reader thread (safe on Windows ProactorEventLoop).
        stream = inp
        if stream is None:
            stream = getattr(sys.stdin, "buffer", None) or sys.stdin

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str | bytes | None] = asyncio.Queue()

        def _reader_thread() -> None:
            try:
                while True:
                    line = stream.readline()
                    if not line:
                        break
                    loop.call_soon_threadsafe(queue.put_nowait, line)
            except Exception as exc:
                logger.debug("ACP stdin reader thread stopped: %s", exc)
            finally:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, None)

        thread = threading.Thread(
            target=_reader_thread,
            name="gwm-acp-stdin-reader",
            daemon=True,
        )
        thread.start()

        while True:
            item = await queue.get()
            if item is None:
                break
            yield item

    async def run(self) -> None:
        """Start the runner, process incoming JSON-RPC messages until EOF, and shut down cleanly."""
        await self.runner.start()
        try:
            async for item in self._iter_incoming():
                await self.handle_raw_line(item)
            # Wait for any in-flight requests (e.g. final session/prompt) before closing.
            if self._bg_tasks:
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """Idempotently fail pending client requests, close T3 proxies, and stop the runner."""
        if self._closed:
            return
        self._closed = True

        self._fail_pending_client_requests()

        proxies = list(self._t3_proxies.values())
        self._t3_proxies.clear()
        for proxy in proxies:
            with contextlib.suppress(Exception):
                await proxy.aclose()

        await self.runner.aclose()

        remaining = list(self._bg_tasks)
        self._bg_tasks.clear()
        for task in remaining:
            if not task.done():
                task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)


async def serve(
    cfg: AppConfig | None = None,
    *,
    approval_policy: str | None = None,
    default_mode: str | None = None,
    local_only: bool = False,
) -> None:
    """Load configuration and run the ACP JSON-RPC 2.0 stdio server until EOF."""
    effective_cfg = cfg.model_copy(deep=True) if cfg is not None else load_config()
    if approval_policy is not None:
        if approval_policy not in VALID_APPROVAL_POLICIES:
            raise ValueError(
                f"Invalid approval_policy {approval_policy!r}; "
                f"expected one of {sorted(VALID_APPROVAL_POLICIES)}"
            )
        effective_cfg.approval_policy = approval_policy  # type: ignore[assignment]
    if default_mode is not None:
        if default_mode not in VALID_MODES:
            raise ValueError(
                f"Invalid default_mode {default_mode!r}; "
                f"expected one of {sorted(VALID_MODES)}"
            )
        effective_cfg.default_mode = default_mode  # type: ignore[assignment]

    server = ACPServer(effective_cfg, local_only=local_only)
    await server.run()


__all__ = ["ACP_MODES", "ACPServer", "ACPSink", "serve"]

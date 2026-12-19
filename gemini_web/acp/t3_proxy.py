"""MCP client proxy connecting the ACP agent to T3 Code's orchestration server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from contextlib import AsyncExitStack
from typing import Any

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.types import PaginatedRequestParams

from gemini_web.control_bridge import ALLOWED_T3_TOOLS

logger = logging.getLogger(__name__)

_MAX_LIST_TOOLS_PAGES = 20
_DEFAULT_SSE_READ_TIMEOUT = 300.0

_T3_INSTRUCTIONS_RE = re.compile(
    r"<t3_code_instructions\b[^>]*>.*?</t3_code_instructions>",
    re.DOTALL | re.IGNORECASE,
)
_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")

_COMPACT_T3_ORCHESTRATION_BLOCK = (
    "<t3_orchestration>\n"
    "You are running inside T3 Code with subagent orchestration tools available:\n"
    "- `t3_orchestrator_capabilities`: inspect available providers, models, options, and runtime modes.\n"
    "- `t3_delegate_task`: delegate a scoped task to a child agent.\n"
    "- `t3_task_status`: check the state/result of a delegated task after completion wakes you.\n"
    "- `t3_task_cancel`: cancel a delegated task you no longer need.\n"
    "\n"
    "Rules:\n"
    "- Call `t3_orchestrator_capabilities` once before your first delegation.\n"
    "- For long or parallel subagent tasks, ALWAYS use `mode=\"async\"`, then end your turn "
    "so T3 Code wakes you automatically upon completion (never sleep or poll in a loop).\n"
    "</t3_orchestration>"
)

_KNOWN_TOOL_PREFIXES: tuple[str, ...] = (
    "mcp_t3-code_",
    "mcp_t3_code_",
    "mcp__t3-code__",
    "mcp__t3_code__",
    "t3-code_",
    "t3_code_",
    "t3-code__",
    "t3_code__",
)


def _normalize_kv_pairs(raw: Any) -> dict[str, str]:
    """Normalize ACP list-of-{name,value} or dict env/header specifications."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        result: dict[str, str] = {}
        for key, value in raw.items():
            if key is None or value is None:
                continue
            key_str = str(key).strip()
            if key_str:
                result[key_str] = str(value)
        return result
    if isinstance(raw, (list, tuple)):
        result = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            value = item.get("value")
            if isinstance(name, str) and name.strip() and value is not None:
                result[name.strip()] = str(value)
        return result
    return {}


def _is_t3_server_name(name: str) -> bool:
    lower = name.strip().lower()
    if not lower:
        return False
    if lower in {"t3-code", "t3_code"}:
        return True
    if "t3-code" in lower or "t3_code" in lower:
        return True
    return "t3" in lower and "orchestrat" in lower


def _is_exact_t3_server_name(name: str) -> bool:
    return name.strip().lower() in {"t3-code", "t3_code"}


def _parse_transport_spec(entry: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Validate and parse an ACP mcpServers entry into (transport_kind, config)."""
    name = entry.get("name")
    name_str = name.strip() if isinstance(name, str) else ""
    raw_type = str(entry.get("type") or "").strip().lower()

    if raw_type == "sse":
        url = entry.get("url")
        if not isinstance(url, str) or not url.strip():
            return None
        return (
            "sse",
            {
                "name": name_str,
                "url": url.strip(),
                "headers": _normalize_kv_pairs(entry.get("headers")),
            },
        )

    if raw_type in {"http", "streamable-http", "streamable_http"} or (
        not raw_type and isinstance(entry.get("url"), str) and entry["url"].strip()
    ):
        url = entry.get("url")
        if not isinstance(url, str) or not url.strip():
            return None
        return (
            "http",
            {
                "name": name_str,
                "url": url.strip(),
                "headers": _normalize_kv_pairs(entry.get("headers")),
            },
        )

    if raw_type in {"", "stdio"}:
        command = entry.get("command")
        if not isinstance(command, str) or not command.strip():
            return None
        raw_args = entry.get("args")
        args = [str(a) for a in raw_args] if isinstance(raw_args, (list, tuple)) else []
        env = _normalize_kv_pairs(entry.get("env"))
        raw_cwd = entry.get("cwd")
        cwd = raw_cwd.strip() if isinstance(raw_cwd, str) and raw_cwd.strip() else None
        return (
            "stdio",
            {
                "name": name_str,
                "command": command.strip(),
                "args": args,
                "env": env,
                "cwd": cwd,
            },
        )

    return None


def find_t3_mcp_server(
    mcp_servers: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Find T3 Code's orchestration MCP server entry in ACP params.mcpServers."""
    if not mcp_servers or not isinstance(mcp_servers, list):
        return None

    fallback: dict[str, Any] | None = None
    for entry in mcp_servers:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not _is_t3_server_name(name):
            continue
        if _parse_transport_spec(entry) is None:
            continue
        if _is_exact_t3_server_name(name):
            return dict(entry)
        if fallback is None:
            fallback = dict(entry)
    return fallback


def _canonical_t3_tool_name(
    wire_name: str, server_name: str | None = None
) -> str | None:
    """Map an MCP wire tool name to its canonical ALLOWED_T3_TOOLS name."""
    if wire_name in ALLOWED_T3_TOOLS:
        return wire_name

    prefixes = list(_KNOWN_TOOL_PREFIXES)
    if server_name:
        cleaned = server_name.strip()
        if cleaned:
            prefixes.extend(
                [
                    f"mcp_{cleaned}_",
                    f"mcp__{cleaned}__",
                    f"{cleaned}_",
                    f"{cleaned}__",
                ]
            )

    for prefix in prefixes:
        if wire_name.startswith(prefix):
            suffix = wire_name[len(prefix) :]
            if suffix in ALLOWED_T3_TOOLS:
                return suffix

    lower = wire_name.lower()
    for canonical in ALLOWED_T3_TOOLS:
        marker = f"_{canonical}"
        if lower.endswith(marker):
            prefix = lower[: -len(marker)]
            if (
                "t3-code" in prefix
                or "t3_code" in prefix
                or ("t3" in prefix and "orchestrat" in prefix)
            ):
                return canonical
    return None


def _try_parse_json(text: str) -> tuple[bool, Any]:
    try:
        return True, json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return False, text


def _normalize_call_tool_result(result: Any) -> dict[str, Any]:
    """Normalize an MCP CallToolResult into {'ok': bool, 'result'|'error': ...}."""
    is_error = bool(
        getattr(result, "is_error", False) or getattr(result, "isError", False)
    )
    content = getattr(result, "content", None) or []
    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)

    texts: list[str] = []
    for block in content:
        block_type = getattr(block, "type", None)
        block_text = getattr(block, "text", None)
        if block_type == "text" and isinstance(block_text, str):
            texts.append(block_text)

    if is_error:
        if texts:
            err_msg = "\n".join(texts)
        elif structured is not None:
            try:
                err_msg = json.dumps(structured, ensure_ascii=False)
            except TypeError:
                err_msg = str(structured)
        else:
            err_msg = "t3_tool_error"
        return {"ok": False, "error": err_msg}

    if len(texts) == 1:
        ok_json, parsed = _try_parse_json(texts[0])
        return {"ok": True, "result": parsed if ok_json else texts[0]}

    if len(texts) > 1:
        joined = "\n".join(texts)
        ok_json, parsed = _try_parse_json(joined)
        if ok_json:
            return {"ok": True, "result": parsed}
        parsed_items: list[Any] = []
        all_json = True
        for item in texts:
            item_ok, item_val = _try_parse_json(item)
            if not item_ok:
                all_json = False
                break
            parsed_items.append(item_val)
        return {"ok": True, "result": parsed_items if all_json else joined}

    if structured is not None:
        return {"ok": True, "result": structured}

    if content:
        dumped: list[Any] = []
        for block in content:
            if hasattr(block, "model_dump"):
                dumped.append(block.model_dump())
            else:
                dumped.append(str(block))
        return {"ok": True, "result": dumped}

    return {"ok": True, "result": None}


def process_t3_prompt_text(
    text: str, *, t3_available: bool, mode: str = "agent"
) -> str:
    """Strip bulky <t3_code_instructions> boilerplate and inject compact orchestration rules."""
    has_t3_block = _T3_INSTRUCTIONS_RE.search(text) is not None
    cleaned = _T3_INSTRUCTIONS_RE.sub("", text) if has_t3_block else text
    if has_t3_block:
        cleaned = _EXCESS_NEWLINES_RE.sub("\n\n", cleaned).strip()

    if t3_available and mode in ("agent", "orchestrator"):
        cleaned_body = cleaned.strip()
        if not cleaned_body:
            return _COMPACT_T3_ORCHESTRATION_BLOCK
        return f"{_COMPACT_T3_ORCHESTRATION_BLOCK}\n\n{cleaned_body}"

    return cleaned


class T3ProxyClient:
    """Async MCP client proxy for T3 Code's orchestration tools.

    Maintains the underlying MCP transport and ClientSession inside a dedicated
    owner task so anyio cancel scopes are always entered and exited in the same
    asyncio task regardless of which task invokes connect() or aclose().
    """

    def __init__(self) -> None:
        self._session: ClientSession | None = None
        self._tool_map: dict[str, str] = {}
        self._server_name: str | None = None
        self._connected: bool = False
        self._lifecycle_task: asyncio.Task[None] | None = None
        self._close_event: asyncio.Event | None = None
        self._connect_lock = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        return (
            self._connected
            and self._session is not None
            and self._lifecycle_task is not None
            and not self._lifecycle_task.done()
        )

    @property
    def available_tools(self) -> set[str]:
        return set(self._tool_map.keys())

    @property
    def server_name(self) -> str | None:
        return self._server_name

    async def connect(
        self, server_spec: dict[str, Any], *, timeout: float = 15.0
    ) -> bool:
        """Connect to the specified MCP server and discover ALLOWED_T3_TOOLS."""
        parsed = _parse_transport_spec(server_spec)
        if parsed is None:
            logger.warning("Invalid T3 MCP server specification: %r", server_spec)
            return False
        transport_kind, config = parsed

        async with self._connect_lock:
            await self._aclose_unlocked()

            ready_event = asyncio.Event()
            close_event = asyncio.Event()
            outcome: dict[str, Any] = {"ok": False, "error": None}

            async def _run_owner() -> None:
                exit_stack = AsyncExitStack()
                session: ClientSession | None = None
                try:
                    async with exit_stack:
                        if transport_kind == "stdio":
                            params = StdioServerParameters(
                                command=config["command"],
                                args=config["args"],
                                env=config["env"] or None,
                                cwd=config["cwd"],
                            )
                            read_stream, write_stream = (
                                await exit_stack.enter_async_context(
                                    stdio_client(params)
                                )
                            )
                        elif transport_kind == "http":
                            http_client = await exit_stack.enter_async_context(
                                create_mcp_http_client(
                                    headers=config["headers"] or None,
                                    timeout=httpx2.Timeout(
                                        timeout,
                                        read=max(timeout, _DEFAULT_SSE_READ_TIMEOUT),
                                    ),
                                )
                            )
                            read_stream, write_stream = (
                                await exit_stack.enter_async_context(
                                    streamable_http_client(
                                        config["url"],
                                        http_client=http_client,
                                    )
                                )
                            )
                        else:  # sse
                            read_stream, write_stream = (
                                await exit_stack.enter_async_context(
                                    sse_client(
                                        config["url"],
                                        headers=config["headers"] or None,
                                        timeout=timeout,
                                        sse_read_timeout=max(
                                            timeout, _DEFAULT_SSE_READ_TIMEOUT
                                        ),
                                    )
                                )
                            )

                        session = await exit_stack.enter_async_context(
                            ClientSession(read_stream, write_stream)
                        )

                        tool_map: dict[str, str] = {}
                        with anyio.move_on_after(timeout) as scope:
                            await session.initialize()
                            tool_map = await self._discover_tools(
                                session, config["name"] or None
                            )

                        if scope.cancelled_caught:
                            outcome["error"] = f"connect_timeout after {timeout}s"
                            return
                        if not tool_map:
                            outcome["error"] = "no_allowed_t3_tools_found"
                            return

                        self._session = session
                        self._tool_map = tool_map
                        self._server_name = config["name"] or None
                        self._connected = True
                        outcome["ok"] = True
                        ready_event.set()

                        await close_event.wait()
                except asyncio.CancelledError:
                    outcome["error"] = "cancelled"
                    raise
                except Exception as exc:
                    outcome["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    self._connected = False
                    self._session = None
                    self._tool_map = {}
                    self._server_name = None
                    if not ready_event.is_set():
                        ready_event.set()

            task = asyncio.create_task(_run_owner(), name="t3-proxy-owner")
            self._lifecycle_task = task
            self._close_event = close_event

            try:
                # Allow stdio_client's shielded shutdown (flush + SIGTERM + reap <= ~4.5s)
                # to finish cleanly after anyio.move_on_after(timeout) cancels the handshake.
                await asyncio.wait_for(ready_event.wait(), timeout=timeout + 6.0)
            except TimeoutError:
                outcome["error"] = f"connect_timeout after {timeout}s"
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                self._lifecycle_task = None
                self._close_event = None
                logger.warning(
                    "Timed out connecting T3ProxyClient (%s %s)",
                    transport_kind,
                    config["name"] or config.get("url") or config.get("command"),
                )
                return False
            except asyncio.CancelledError:
                await self._aclose_unlocked()
                raise

            if not outcome["ok"]:
                logger.warning(
                    "Failed to connect T3ProxyClient (%s %s): %s",
                    transport_kind,
                    config["name"] or config.get("url") or config.get("command"),
                    outcome["error"],
                )
                await self._aclose_unlocked()
                return False

            logger.info(
                "Connected T3ProxyClient to %r with tools: %s",
                self._server_name,
                sorted(self._tool_map.keys()),
            )
            return True

    async def _discover_tools(
        self, session: ClientSession, server_name: str | None
    ) -> dict[str, str]:
        mapping: dict[str, str] = {}
        cursor: str | None = None
        for _ in range(_MAX_LIST_TOOLS_PAGES):
            if cursor is None:
                result = await session.list_tools()
            else:
                result = await session.list_tools(
                    params=PaginatedRequestParams(cursor=cursor)
                )
            for tool in getattr(result, "tools", None) or []:
                wire_name = getattr(tool, "name", None)
                if not isinstance(wire_name, str) or not wire_name:
                    continue
                canonical = _canonical_t3_tool_name(wire_name, server_name)
                if canonical is None:
                    continue
                if canonical not in mapping or wire_name == canonical:
                    mapping[canonical] = wire_name
            next_cursor = getattr(result, "next_cursor", None) or getattr(
                result, "nextCursor", None
            )
            if not next_cursor:
                break
            cursor = str(next_cursor)
        return mapping

    async def connect_from_acp_mcp_servers(
        self,
        mcp_servers: list[dict[str, Any]] | None,
        *,
        timeout: float = 15.0,
    ) -> bool:
        """Locate T3 Code's MCP server in ACP mcpServers and connect to it."""
        server_spec = find_t3_mcp_server(mcp_servers)
        if server_spec is None:
            return False
        return await self.connect(server_spec, timeout=timeout)

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Invoke an allowed T3 orchestration tool and return a normalized result dict."""
        if tool_name not in ALLOWED_T3_TOOLS:
            return {"ok": False, "error": f"disallowed_t3_tool: {tool_name}"}
        session = self._session
        if not self.is_connected or session is None:
            return {"ok": False, "error": "t3_proxy_not_connected"}
        wire_name = self._tool_map.get(tool_name)
        if wire_name is None:
            return {"ok": False, "error": f"t3_tool_unavailable: {tool_name}"}
        if not isinstance(arguments, dict):
            return {"ok": False, "error": "arguments must be a dict"}

        try:
            raw_result = await asyncio.wait_for(
                session.call_tool(wire_name, dict(arguments)),
                timeout=timeout,
            )
        except TimeoutError:
            return {
                "ok": False,
                "error": f"t3_tool_timeout: {tool_name} exceeded {timeout}s",
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        return _normalize_call_tool_result(raw_result)

    async def _aclose_unlocked(self) -> None:
        close_event = self._close_event
        task = self._lifecycle_task
        self._close_event = None
        self._lifecycle_task = None

        if close_event is not None:
            close_event.set()
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        self._connected = False
        self._session = None
        self._tool_map = {}
        self._server_name = None

    async def aclose(self) -> None:
        """Idempotently disconnect and clean up the underlying MCP transport."""
        async with self._connect_lock:
            await self._aclose_unlocked()

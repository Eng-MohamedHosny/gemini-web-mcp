"""Remote MCP server assembly, tool authorization gatekeeper, and ASGI runner."""

from __future__ import annotations

import ipaddress
import logging
import secrets
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .. import __version__
from ..config import AppConfig, ensure_passphrase
from ..control_bridge import BridgeClientProtocol
from .oauth import PassphraseOAuthProvider, register_login_routes

logger = logging.getLogger(__name__)

_VALID_MODES = frozenset({"readonly", "orchestrator", "agent"})


class ToolAuthError(Exception):
    """Raised when a tool call is rejected by token, mode, or permission checks."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def emit_tool_end(
    bridge: BridgeClientProtocol,
    run_token: str,
    *,
    tool_call_id: str,
    tool_name: str,
    ok: bool,
    preview: str,
    diff: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Emit a standardized tool_end event through the control bridge."""
    event: dict[str, Any] = {
        "kind": "tool_end",
        "tool_call_id": tool_call_id,
        "tool": tool_name,
        "ok": ok,
        "preview": preview[:500],
    }
    if diff is not None:
        event["diff"] = diff
    if extra:
        event.update(extra)
    try:
        await bridge.emit_event(run_token, event)
    except Exception as exc:
        logger.warning("Failed to emit tool_end for %s: %s", tool_name, exc)


async def authorize_tool_call(
    bridge: BridgeClientProtocol,
    run_token: str,
    *,
    tool_name: str,
    kind: str,
    title: str,
    args: dict[str, Any],
    mutating: bool = False,
    is_shell: bool = False,
    is_t3: bool = False,
    precheck: Callable[[dict[str, Any]], str | None] | None = None,
) -> tuple[dict[str, Any], str]:
    """Validate run_token, mode, and approval policy before executing a tool.

    Raises ToolAuthError with a user/model-readable error string if blocked.
    Returns (run_info, tool_call_id) when execution is permitted.
    """
    if not isinstance(run_token, str) or not run_token.strip():
        raise ToolAuthError("Error: invalid, expired, or cancelled run_token")

    try:
        run_info = await bridge.validate_run(run_token)
    except Exception as exc:
        raise ToolAuthError(f"Error: control bridge unavailable ({type(exc).__name__}: {exc})") from exc

    if not isinstance(run_info, dict) or not run_info.get("ok") or run_info.get("cancelled"):
        raise ToolAuthError("Error: invalid, expired, or cancelled run_token")

    mode = str(run_info.get("mode") or "readonly")
    if mode not in _VALID_MODES:
        raise ToolAuthError(f"Error: unsupported run mode {mode!r}")

    if mode == "readonly" and (mutating or is_shell or is_t3):
        raise ToolAuthError(
            f"Error: tool '{tool_name}' is not allowed in readonly mode"
        )

    if mode == "orchestrator" and (mutating or is_shell):
        raise ToolAuthError(
            f"Error: tool '{tool_name}' is blocked in orchestrator mode; "
            "delegate changes via t3_delegate_task or switch to agent mode"
        )

    if is_t3 and not run_info.get("t3_tools_available"):
        raise ToolAuthError("T3 subagent tools are not available in this session")

    tool_call_id = f"gwm-{secrets.token_hex(6)}"
    try:
        await bridge.emit_event(
            run_token,
            {
                "kind": "tool_start",
                "tool_call_id": tool_call_id,
                "tool": tool_name,
                "title": title,
                "args": dict(args),
            },
        )
    except Exception as exc:
        logger.warning("Failed to emit tool_start for %s: %s", tool_name, exc)

    if precheck is not None:
        precheck_error = precheck(run_info)
        if precheck_error:
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                ok=False,
                preview=precheck_error,
            )
            raise ToolAuthError(precheck_error)

    if mutating or is_shell:
        policy = str(run_info.get("approval_policy") or "ask-writes")
        if policy == "auto":
            needs_permission = False
        elif policy == "ask-shell":
            needs_permission = bool(is_shell)
        else:
            # ask-writes or any unrecognized policy fails closed.
            needs_permission = True

        if needs_permission:
            try:
                allowed, reason = await bridge.request_permission(
                    run_token,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    title=title,
                    args=dict(args),
                    kind=kind,
                )
            except Exception as exc:
                msg = f"Permission denied: permission check failed ({type(exc).__name__}: {exc})"
                await emit_tool_end(
                    bridge,
                    run_token,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    ok=False,
                    preview=msg,
                )
                raise ToolAuthError(msg) from exc

            if not allowed:
                msg = f"Permission denied: {reason or 'denied'}"
                await emit_tool_end(
                    bridge,
                    run_token,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    ok=False,
                    preview=msg,
                )
                raise ToolAuthError(msg)

    if bridge.get_cancel_event(run_token).is_set():
        msg = "Error: invalid, expired, or cancelled run_token"
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            ok=False,
            preview=msg,
        )
        raise ToolAuthError(msg)

    return run_info, tool_call_id


def _format_host_for_url(host: str) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _resolve_urls(
    cfg: AppConfig,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
) -> tuple[str, str]:
    raw_public = cfg.public_url.strip()
    if raw_public:
        parsed = urlsplit(raw_public)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Invalid public_url: {raw_public!r}")
        path = parsed.path.rstrip("/")
        if path.endswith("/mcp"):
            path = path[:-4]
        issuer_url = str(AnyHttpUrl(f"{parsed.scheme}://{parsed.netloc}{path}")).removesuffix("/")
    else:
        effective_port = cfg.port if port is None else int(port)
        fmt_host = _format_host_for_url(host)
        issuer_url = str(AnyHttpUrl(f"http://{fmt_host}:{effective_port}")).removesuffix("/")
    resource_server_url = f"{issuer_url}/mcp"
    return issuer_url, resource_server_url


def _build_transport_security(cfg: AppConfig) -> TransportSecuritySettings:
    allowed_hosts = [
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "[::1]",
        "[::1]:*",
    ]
    allowed_origins = [
        "http://127.0.0.1",
        "http://127.0.0.1:*",
        "http://localhost",
        "http://localhost:*",
        "http://[::1]",
        "http://[::1]:*",
    ]
    raw_public = cfg.public_url.strip()
    if raw_public:
        parsed = urlsplit(raw_public)
        if parsed.netloc and parsed.hostname:
            host_lit = _format_host_for_url(parsed.hostname)
            for candidate in (parsed.netloc, host_lit, f"{host_lit}:*"):
                if candidate not in allowed_hosts:
                    allowed_hosts.append(candidate)
            if parsed.scheme in {"http", "https"}:
                origin = f"{parsed.scheme}://{parsed.netloc}"
                if origin not in allowed_origins:
                    allowed_origins.append(origin)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def _validate_loopback_host(host: str) -> None:
    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError as exc:
        raise ValueError(
            f"Remote MCP server must bind to a loopback IP literal (got {host!r})"
        ) from exc
    if not is_loopback:
        raise ValueError(
            f"Remote MCP server must bind to a loopback IP literal (got {host!r})"
        )


def create_remote_mcp_server(
    cfg: AppConfig,
    bridge: BridgeClientProtocol,
    *,
    enable_oauth: bool = True,
    passphrase: str | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
) -> tuple[MCPServer, PassphraseOAuthProvider | None]:
    """Create and configure the remote MCPServer with routes and tools registered."""
    provider: PassphraseOAuthProvider | None = None
    if enable_oauth:
        pw = passphrase if passphrase is not None else ensure_passphrase(cfg)
        issuer_url, resource_server_url = _resolve_urls(cfg, host=host, port=port)
        provider = PassphraseOAuthProvider(
            passphrase=pw,
            issuer_url=issuer_url,
            resource_server_url=resource_server_url,
            state_path=cfg.resolved_oauth_state_path(),
        )
        auth_settings = AuthSettings(
            issuer_url=AnyHttpUrl(issuer_url),
            resource_server_url=AnyHttpUrl(resource_server_url),
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=["mcp", "offline_access"],
                default_scopes=["mcp"],
            ),
            revocation_options=RevocationOptions(enabled=True),
        )
        mcp_server = MCPServer(
            name=cfg.connector_name,
            version=__version__,
            auth_server_provider=provider,
            auth=auth_settings,
            debug=cfg.debug,
        )
        register_login_routes(mcp_server, provider)
    else:
        mcp_server = MCPServer(
            name=cfg.connector_name,
            version=__version__,
            debug=cfg.debug,
        )

    @mcp_server.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "version": __version__,
                "connector_name": cfg.connector_name,
                "sandbox_mode": cfg.sandbox_mode,
                "allow_network": cfg.allow_network,
            }
        )

    from .tools_fs import register_fs_tools
    from .tools_shell import register_shell_tools
    from .tools_t3 import register_t3_tools

    register_fs_tools(mcp_server, bridge)
    register_shell_tools(mcp_server, cfg, bridge)
    register_t3_tools(mcp_server, bridge)
    return mcp_server, provider


def build_asgi_app(
    cfg: AppConfig,
    bridge: BridgeClientProtocol,
    *,
    enable_oauth: bool = True,
    passphrase: str | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
    **streamable_kwargs: Any,
) -> Starlette:
    """Build the Starlette ASGI app serving Streamable HTTP, OAuth, and /health."""
    mcp_server, _provider = create_remote_mcp_server(
        cfg,
        bridge,
        enable_oauth=enable_oauth,
        passphrase=passphrase,
        host=host,
        port=port,
    )
    if "transport_security" not in streamable_kwargs:
        streamable_kwargs["transport_security"] = _build_transport_security(cfg)
    return mcp_server.streamable_http_app(host=host, **streamable_kwargs)


async def serve_remote_mcp(
    cfg: AppConfig,
    bridge: BridgeClientProtocol,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    enable_oauth: bool = True,
    passphrase: str | None = None,
) -> None:
    """Run the remote MCP server strictly bound to a loopback IP via uvicorn."""
    _validate_loopback_host(host)
    effective_port = cfg.port if port is None else int(port)
    if not (0 <= effective_port <= 65535):
        raise ValueError(f"Invalid port: {effective_port}")

    app = build_asgi_app(
        cfg,
        bridge,
        enable_oauth=enable_oauth,
        passphrase=passphrase,
        host=host,
        port=effective_port,
    )
    config = uvicorn.Config(
        app,
        host=host,
        port=effective_port,
        log_level="debug" if cfg.debug else "info",
    )
    server = uvicorn.Server(config)
    await server.serve()

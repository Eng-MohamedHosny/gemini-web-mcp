"""Remote MCP server (Streamable HTTP + OAuth 2.1) wired to the control bridge."""

from __future__ import annotations

from .oauth import PassphraseOAuthProvider, register_login_routes
from .server import (
    ToolAuthError,
    authorize_tool_call,
    build_asgi_app,
    create_remote_mcp_server,
    emit_tool_end,
    serve_remote_mcp,
)

__all__ = [
    "PassphraseOAuthProvider",
    "ToolAuthError",
    "authorize_tool_call",
    "build_asgi_app",
    "create_remote_mcp_server",
    "emit_tool_end",
    "register_login_routes",
    "serve_remote_mcp",
]

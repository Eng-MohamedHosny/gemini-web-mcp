"""Sandboxed shell execution MCP tool wired to the control bridge."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from ..config import AppConfig
from ..control_bridge import BridgeClientProtocol
from ..security.sandbox import CommandResult, run_sandboxed_command
from ..security.workspace_context import resolve_jailed_dir
from .server import ToolAuthError, authorize_tool_call, emit_tool_end


def _format_command_result(res: CommandResult) -> str:
    if res.cancelled:
        status = "cancelled"
    elif res.timed_out:
        status = "timed_out"
    else:
        status = "completed"

    lines = [
        f"exit_code: {res.exit_code}",
        f"status: {status}",
        f"timed_out: {str(res.timed_out).lower()}",
        f"cancelled: {str(res.cancelled).lower()}",
        f"truncated: {str(res.truncated).lower()}",
        f"duration_ms: {res.duration_ms}",
        f"sandbox: {res.sandbox_used}",
        "--- stdout ---",
        res.stdout if res.stdout else "(empty)",
        "--- stderr ---",
        res.stderr if res.stderr else "(empty)",
    ]
    return "\n".join(lines)


def register_shell_tools(
    mcp_server: MCPServer,
    cfg: AppConfig,
    bridge: BridgeClientProtocol,
) -> dict[str, Any]:
    """Register sandboxed shell execution tools on mcp_server."""

    async def run_command(
        run_token: str,
        command: str,
        cwd: str = ".",
        timeout: int = 60,
    ) -> str:
        """Execute a sandboxed shell command confined to the workspace directory."""
        clamped_timeout = max(1, min(300, int(timeout)))

        def _precheck(info: dict[str, Any]) -> str | None:
            if not command or not command.strip():
                return "Error: command must be non-empty"
            try:
                resolve_jailed_dir(str(info["workspace_dir"]), cwd)
            except ValueError as exc:
                return f"Error: {exc}"
            return None

        short_cmd = command.strip().splitlines()[0][:80] if command.strip() else ""
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="run_command",
                kind="execute",
                title=f"Run: {short_cmd}",
                args={
                    "command": command,
                    "cwd": cwd,
                    "timeout": clamped_timeout,
                },
                is_shell=True,
                precheck=_precheck,
            )
        except ToolAuthError as exc:
            return exc.message

        workspace_dir = str(run_info["workspace_dir"])
        try:
            res = await run_sandboxed_command(
                command,
                cwd,
                workspace_root=workspace_dir,
                timeout=float(clamped_timeout),
                sandbox_mode=cfg.sandbox_mode,
                allow_network=cfg.allow_network,
                cancel_event=bridge.get_cancel_event(run_token),
            )
        except (ValueError, RuntimeError, OSError) as exc:
            msg = f"Error: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="run_command",
                ok=False,
                preview=msg,
            )
            return msg

        formatted = _format_command_result(res)
        ok = res.exit_code == 0 and not res.timed_out and not res.cancelled
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="run_command",
            ok=ok,
            preview=formatted,
            extra={
                "exit_code": res.exit_code,
                "timed_out": res.timed_out,
                "cancelled": res.cancelled,
                "duration_ms": res.duration_ms,
                "sandbox_used": res.sandbox_used,
            },
        )
        return formatted

    mcp_server.tool(name="run_command", structured_output=False)(run_command)
    return {"run_command": run_command}

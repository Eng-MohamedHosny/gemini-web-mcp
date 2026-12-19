"""T3 Code orchestration MCP tools forwarded through the control bridge."""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from ..control_bridge import ALLOWED_T3_TOOLS, BridgeClientProtocol
from .server import ToolAuthError, authorize_tool_call, emit_tool_end

_VALID_ROLES = frozenset(
    {"implementation", "research", "review", "design", "test", "general"}
)
_VALID_ISOLATIONS = frozenset({"shared", "worktree"})
_VALID_DELEGATE_MODES = frozenset({"async", "wait"})


async def _forward_t3_call(
    bridge: BridgeClientProtocol,
    run_token: str,
    *,
    mcp_tool_name: str,
    underlying_name: str,
    title: str,
    args_preview: dict[str, Any],
    payload: dict[str, Any],
) -> str:
    if underlying_name not in ALLOWED_T3_TOOLS:
        return f"Error: disallowed T3 tool: {underlying_name}"

    try:
        _run_info, tool_call_id = await authorize_tool_call(
            bridge,
            run_token,
            tool_name=mcp_tool_name,
            kind="other",
            title=title,
            args=args_preview,
            is_t3=True,
        )
    except ToolAuthError as exc:
        return exc.message

    try:
        result = await bridge.call_t3_tool(run_token, underlying_name, payload)
    except Exception as exc:
        msg = json.dumps(
            {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
            ensure_ascii=False,
        )
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name=mcp_tool_name,
            ok=False,
            preview=msg,
        )
        return msg

    ok = bool(result.get("ok")) if isinstance(result, dict) else False
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    await emit_tool_end(
        bridge,
        run_token,
        tool_call_id=tool_call_id,
        tool_name=mcp_tool_name,
        ok=ok,
        preview=rendered,
    )
    return rendered


def register_t3_tools(
    mcp_server: MCPServer,
    bridge: BridgeClientProtocol,
) -> dict[str, Any]:
    """Register T3 subagent orchestration tools on mcp_server."""

    async def t3_orchestrator_capabilities(
        run_token: str,
        search: str = "",
    ) -> str:
        """List available T3 Code providers, models, and runtime options."""
        payload: dict[str, Any] = {
            "toolSummary": "Query orchestrator capabilities",
        }
        cleaned_search = search.strip()
        if cleaned_search:
            payload["search"] = cleaned_search
        return await _forward_t3_call(
            bridge,
            run_token,
            mcp_tool_name="t3_orchestrator_capabilities",
            underlying_name="orchestrator_capabilities",
            title="T3 orchestrator capabilities",
            args_preview={"search": cleaned_search} if cleaned_search else {},
            payload=payload,
        )

    async def t3_delegate_task(
        run_token: str,
        task: str,
        role: str = "implementation",
        model: str = "",
        provider_instance_id: str = "",
        options_json: str = "",
        isolation: str = "shared",
        mode: str = "async",
        title: str = "",
    ) -> str:
        """Delegate a scoped task to a T3 Code child agent via the control bridge."""
        cleaned_task = task.strip()
        cleaned_role = role.strip()
        cleaned_isolation = isolation.strip()
        cleaned_mode = mode.strip()
        cleaned_title = title.strip() or cleaned_task[:60]

        parsed_options: dict[str, Any] | None = None
        if options_json.strip():
            try:
                loaded = json.loads(options_json)
            except json.JSONDecodeError as exc:
                return f"Error: invalid options_json: {exc}"
            if not isinstance(loaded, dict):
                return "Error: options_json must decode to a JSON object"
            parsed_options = loaded

        if not cleaned_task:
            return "Error: task must be non-empty"
        if cleaned_role not in _VALID_ROLES:
            return f"Error: invalid role {role!r}; expected one of {sorted(_VALID_ROLES)}"
        if cleaned_isolation not in _VALID_ISOLATIONS:
            return (
                f"Error: invalid isolation {isolation!r}; "
                f"expected one of {sorted(_VALID_ISOLATIONS)}"
            )
        if cleaned_mode not in _VALID_DELEGATE_MODES:
            return (
                f"Error: invalid mode {mode!r}; "
                f"expected one of {sorted(_VALID_DELEGATE_MODES)}"
            )

        payload: dict[str, Any] = {
            "task": task,
            "role": cleaned_role,
            "isolation": cleaned_isolation,
            "mode": cleaned_mode,
            "title": cleaned_title,
            "toolSummary": (title.strip() or f"Delegate {cleaned_role} task")[:80],
        }
        target: dict[str, Any] = {}
        if model.strip():
            target["model"] = model.strip()
        if provider_instance_id.strip():
            target["providerInstanceId"] = provider_instance_id.strip()
        if parsed_options is not None:
            target["options"] = parsed_options
        if target:
            payload["target"] = target

        return await _forward_t3_call(
            bridge,
            run_token,
            mcp_tool_name="t3_delegate_task",
            underlying_name="delegate_task",
            title=f"Delegate: {cleaned_title}",
            args_preview={
                "role": cleaned_role,
                "isolation": cleaned_isolation,
                "mode": cleaned_mode,
                "title": cleaned_title,
                **({"target": target} if target else {}),
            },
            payload=payload,
        )

    async def t3_task_status(run_token: str, task_id: str) -> str:
        """Read the status and result of a delegated T3 Code child task."""
        cleaned_id = task_id.strip()
        if not cleaned_id:
            return "Error: task_id must be non-empty"
        return await _forward_t3_call(
            bridge,
            run_token,
            mcp_tool_name="t3_task_status",
            underlying_name="task_status",
            title=f"T3 task status {cleaned_id}",
            args_preview={"task_id": cleaned_id},
            payload={
                "taskId": cleaned_id,
                "toolSummary": "Check delegated task status",
            },
        )

    async def t3_task_cancel(run_token: str, task_id: str) -> str:
        """Cancel a running delegated T3 Code child task."""
        cleaned_id = task_id.strip()
        if not cleaned_id:
            return "Error: task_id must be non-empty"
        return await _forward_t3_call(
            bridge,
            run_token,
            mcp_tool_name="t3_task_cancel",
            underlying_name="task_cancel",
            title=f"Cancel T3 task {cleaned_id}",
            args_preview={"task_id": cleaned_id},
            payload={
                "taskId": cleaned_id,
                "toolSummary": "Cancel delegated task",
            },
        )

    tools = {
        "t3_orchestrator_capabilities": t3_orchestrator_capabilities,
        "t3_delegate_task": t3_delegate_task,
        "t3_task_status": t3_task_status,
        "t3_task_cancel": t3_task_cancel,
    }
    for name, fn in tools.items():
        mcp_server.tool(name=name, structured_output=False)(fn)
    return tools

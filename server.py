"""Gemini Web Planner MCP Server (Neon Web Planner <-> Hydrogen Antigravity Executor)."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

# Ensure Node BotGuard sidecar resolves node_modules/playwright-core if opt-in API transport is used
_PROJECT_ROOT = Path(__file__).parent.resolve()
_NODE_MODULES = str(_PROJECT_ROOT / "node_modules")
os.environ["NODE_PATH"] = (
    f"{_NODE_MODULES}{os.pathsep}{os.environ['NODE_PATH']}"
    if os.environ.get("NODE_PATH")
    else _NODE_MODULES
)

from mcp.server.mcpserver import MCPServer

from account_pool import AccountPool
from workspace_context import (
    MAX_ATTACHMENTS_PER_TURN,
    build_tree,
    fulfill_neon_request_with_attachments,
    get_git_context,
    parse_neon_resource_request,
    prepare_workspace_file,
    read_workspace_file,
    resolve_jailed_path,
)

PLANNER_SYSTEM_PREAMBLE = """You are acting as the Senior Architect & Planner (Gemini 4 Neon) paired with a fast Executor agent (Hydrogen) running inside Antigravity.
Hydrogen has full native tool calling (edit files, run terminal commands, run tests), while you provide deep reasoning, architecture, edge-case analysis, and code review.

AUTONOMOUS FILE ACCESS PROTOCOL:
If you need to inspect more files, search the codebase, or view git history/diffs BEFORE giving your final plan/review, respond ONLY with a fenced block like this (all fields optional):
```neon-request
{
  "need_files": ["src/app.ts:1-120", "package.json"],
  "attach_files": ["docs/diagram.png"],
  "glob": ["**/*.py"],
  "grep": ["symbolName"],
  "git_diff": false,
  "git_log": 10,
  "git_show": ["HEAD"]
}
```
Note: Large whole files (>12KB without a line range) are uploaded natively as attachments on the browser transport (along with a symbol outline), or summarized as an outline on API transport. Request exact slices via `need_files: ["path.py:START-END"]` when you only need a section.
The local bridge will gather those read-only resources from the user's workspace and reply immediately in this same session.
Do NOT invent file contents or line numbers you haven't seen.
Once you have enough context, respond WITHOUT any ```neon-request``` block and give a crisp, concrete, step-by-step plan (exact files, exact changes, edge cases, and verification commands) so Hydrogen can execute cleanly."""

pool = AccountPool()


@asynccontextmanager
async def _lifespan(_server: Any):
    try:
        yield {}
    finally:
        await pool.aclose()


mcp = MCPServer(
    name="gemini-web-planner",
    instructions=(
        "Use neon_plan to delegate deep planning/architecture to Gemini Web (Neon) with "
        "autonomous read-only workspace access, then execute the plan with your native tools, "
        "and use neon_followup to send diffs or errors back to the same Neon session."
    ),
    lifespan=_lifespan,
)


def _prepare_files_and_attachments(
    workspace_dir: str,
    files: list[str] | None,
    attach_files: list[str] | None,
    *,
    max_files: int = 12,
    auto_attach_large: bool = True,
) -> tuple[list[str], list[Path] | None]:
    """Prepare prompt sections and native attachments, optionally auto-attaching large whole files."""
    sections: list[str] = []
    attachments: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> bool:
        if p in seen:
            return True
        if len(attachments) >= MAX_ATTACHMENTS_PER_TURN:
            return False
        seen.add(p)
        attachments.append(p)
        return True

    for rel in (attach_files or [])[:8]:
        try:
            p = resolve_jailed_path(workspace_dir, rel)
        except ValueError as e:
            sections.append(f"=== attach {rel} ===\n[rejected: {e}]")
            continue
        if p.is_file():
            _add(p)

    for fspec in (files or [])[:max_files]:
        section, attach_path = prepare_workspace_file(
            workspace_dir,
            fspec,
            auto_attach_large=auto_attach_large,
        )
        if attach_path is not None:
            if not _add(attach_path):
                section = read_workspace_file(workspace_dir, fspec)
        sections.append(section)

    return (sections, attachments or None)


async def _run_explore_loop(
    session_id: str,
    initial_prompt: str,
    thinking_level: str | None,
    max_explore_rounds: int,
    attachments: list[Path] | None = None,
) -> dict[str, Any]:
    session = await pool.get_or_restore_session(session_id)
    prompt = initial_prompt
    files_to_send = attachments
    explore_log: list[dict[str, Any]] = []
    attached_history: list[str] = []
    final_text = ""
    final_thoughts: str | None = None
    last_meta: dict[str, Any] = {}
    failover_switched = False

    rounds = max(0, min(int(max_explore_rounds), 5))
    for round_idx in range(rounds + 1):
        if files_to_send:
            root = Path(session.workspace_dir).resolve()
            for p in files_to_send:
                try:
                    attached_history.append(p.resolve().relative_to(root).as_posix())
                except ValueError:
                    attached_history.append(p.name)

        resp, session, switched = await pool.send_with_failover(
            session.session_id,
            prompt,
            files=files_to_send,
            thinking_level=thinking_level,
            timeout=300.0,
        )
        if switched:
            failover_switched = True

        files_to_send = None
        final_text = getattr(resp, "text", "") or ""
        final_thoughts = getattr(resp, "thoughts", None)
        last_meta = getattr(resp, "meta", {}) or {}

        req = parse_neon_resource_request(final_text)
        if not req or round_idx == rounds:
            break

        explore_log.append({"round": round_idx + 1, "requested": req})
        auto_attach = pool.supports_native_uploads(session.session_id)
        prompt, round_attachments = fulfill_neon_request_with_attachments(
            session.workspace_dir,
            req,
            auto_attach_large=auto_attach,
        )
        files_to_send = round_attachments or None

    return {
        "session_id": session.session_id,
        "account": session.account_name,
        "transport": session.transport,
        "model": session.model,
        "turns": session.turns,
        "failover_switched": failover_switched,
        "attached_files": attached_history,
        "explore_rounds": explore_log,
        "extraction": last_meta.get("extraction"),
        "chat_url": last_meta.get("chat_url"),
        "thoughts_summary": (final_thoughts[:800] + "...") if final_thoughts and len(final_thoughts) > 800 else final_thoughts,
        "response": final_text,
    }


@mcp.tool()
def neon_status() -> str:
    """List configured Gemini Web accounts (without secrets), discovered models, and active sessions."""
    return json.dumps(pool.status_summary(), indent=2)


@mcp.tool()
async def neon_reload_accounts() -> str:
    """Reload accounts.json from disk without restarting the MCP server."""
    count = await pool.areload_accounts()
    return json.dumps({"reloaded_accounts": count, **pool.status_summary()}, indent=2)


@mcp.tool()
async def neon_plan(
    task: str,
    workspace_dir: str,
    files: list[str] | None = None,
    include_tree: bool = True,
    include_git_status: bool = True,
    model: str | None = "neon",
    thinking_level: str | None = "medium",
    max_explore_rounds: int = 3,
    attach_files: list[str] | None = None,
    account_name: str | None = None,
) -> str:
    """Start a Gemini Web (Neon) planning session with autonomous read-only workspace access.

    Args:
        task: Clear description of what needs to be planned, architected, or debugged.
        workspace_dir: Absolute path to the project root (strictly folder-jailed).
        files: Optional list of relative paths (supports 'path.py:10-120') to include upfront.
        include_tree: Include a compact directory tree of workspace_dir.
        include_git_status: Include git status summary.
        model: Target Gemini Web model name/slug (e.g. 'neon', 'hydrogen', 'auto').
        thinking_level: 'low', 'medium', or 'high' (default 'medium').
        max_explore_rounds: How many autonomous file/grep fetch rounds Neon may take (0-5).
        attach_files: Optional relative paths to images/PDFs/files to upload natively to Gemini Web.
        account_name: Optional specific account name from accounts.json.
    """
    session = await pool.create_session(
        workspace_dir=workspace_dir,
        model=model,
        account_name=account_name,
    )

    sections: list[str] = [PLANNER_SYSTEM_PREAMBLE, f"=== TASK ===\n{task}"]
    if include_tree:
        sections.append(f"=== WORKSPACE TREE ===\n{build_tree(session.workspace_dir)}")
    if include_git_status:
        sections.append(get_git_context(session.workspace_dir, include_diff=False))
    auto_attach = pool.supports_native_uploads(session.session_id)
    file_sections, attachments = _prepare_files_and_attachments(
        session.workspace_dir,
        files,
        attach_files,
        max_files=12,
        auto_attach_large=auto_attach,
    )
    sections.extend(file_sections)
    result = await _run_explore_loop(
        session_id=session.session_id,
        initial_prompt="\n\n".join(sections),
        thinking_level=thinking_level,
        max_explore_rounds=max_explore_rounds,
        attachments=attachments,
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@mcp.tool()
async def neon_followup(
    session_id: str,
    message: str,
    files: list[str] | None = None,
    include_git_diff: bool = False,
    thinking_level: str | None = "medium",
    max_explore_rounds: int = 2,
    attach_files: list[str] | None = None,
) -> str:
    """Continue an existing (or persisted) Neon planning session (e.g., send errors, test output, or git diff for review)."""
    session = await pool.get_or_restore_session(session_id)
    sections: list[str] = [message]
    if include_git_diff:
        sections.append(get_git_context(session.workspace_dir, include_diff=True))
    auto_attach = pool.supports_native_uploads(session.session_id)
    file_sections, attachments = _prepare_files_and_attachments(
        session.workspace_dir,
        files,
        attach_files,
        max_files=10,
        auto_attach_large=auto_attach,
    )
    sections.extend(file_sections)
    result = await _run_explore_loop(
        session_id=session.session_id,
        initial_prompt="\n\n".join(sections),
        thinking_level=thinking_level,
        max_explore_rounds=max_explore_rounds,
        attachments=attachments,
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@mcp.tool()
def neon_close_session(session_id: str) -> str:
    """Close and free an active Neon planning session."""
    closed = pool.close_session(session_id)
    return json.dumps({"session_id": session_id, "closed": closed})


if __name__ == "__main__":
    mcp.run(transport="stdio")

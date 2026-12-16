---
name: neon-web-planner
description: Use Gemini Web (Gemini 4 Neon) via the local gemini-web-mcp server to plan, architect, and review code while Hydrogen executes edits and commands with native Antigravity tools. Trigger when the user asks to plan with Neon web, split Neon planner / Hydrogen executor, or review a diff with Neon.
---

# Neon Web Planner + Hydrogen Executor Workflow

Use this workflow when running as a fast executor (e.g., Gemini 4 Hydrogen in Antigravity App, IDE, CLI, or T3 Code) and delegating deep architectural planning, debugging, or code review to Gemini Web (Gemini 4 Neon) via the `gemini-web-mcp` MCP server.

## Loop
1. **Plan with Neon**: Call `neon_plan` with:
   - `task`: exact user goal, constraints, and acceptance criteria.
   - `workspace_dir`: absolute path to the active workspace.
   - `files`: 2-6 key entry-point files (optional — Neon can autonomously request additional files, `glob`, `grep`, `git_diff`, `git_log`, `git_show`, or `attach_files` via `neon-request` rounds before returning the final plan).
   - `model`: `"neon"` (default).
   - `thinking_level`: `"medium"` (or `"high"` for complex architecture).
2. **Execute with Native Tools**: Follow Neon's returned step-by-step plan using your own native file editing, search, and terminal tools. Do NOT re-ask Neon for trivial edits.
3. **Verify & Review**:
   - Run real builds and tests.
   - If you hit a non-trivial bug, ambiguity, or before finishing a complex change, call `neon_followup(session_id=..., message=..., include_git_diff=True)` to get Neon's review or updated plan in the **same** session.
4. **Close Session**: When the task is complete, call `neon_close_session(session_id=...)`.

# T3 Code & Zed Guide

`gemini-web-mcp` registers as a native **Agent Client Protocol (ACP)** provider in **T3 Code** and **Zed**, giving you **Gemini 4 Neon** and **Gemini 4 Hydrogen** from Gemini Web with live workspace tools, sandboxed command execution, interactive approvals, and T3 subagent orchestration.

---

## 1. Register as an ACP Provider

After completing [Windows Setup](SETUP_WINDOWS.md) or [Linux & macOS Setup](SETUP_LINUX.md):

```bash
# Print T3 Code ACP provider JSON snippet
gemini-web config t3

# Print Zed agent_servers JSON snippet
gemini-web config zed
```

Paste the printed JSON into your T3 Code / Zed provider settings, restart the host (or reload providers), and verify connectivity with:

```bash
gemini-web doctor
```

---

## 2. Model Picker

The ACP provider exposes the 5 model IDs defined in `gemini_web/config.py`:

| Model ID | Display Name | Backend Mapping | Best For |
|---|---|---|---|
| `neon-high` | Gemini 4 Neon (High Thinking) | `("neon", "high")` | Complex architecture, subtle bugs, thorough reviews |
| `neon-medium` *(default)* | Gemini 4 Neon (Balanced) | `("neon", "medium")` | Everyday coding, planning, and orchestration |
| `neon-low` | Gemini 4 Neon (Fast Thinking) | `("neon", "low")` | Quick edits and light exploration |
| `hydrogen` | Gemini 4 Hydrogen (Quick) | `("hydrogen", None)` | Fast Q&A, small follow-ups, staging ACKs |
| `auto` | Gemini Web Auto | `("auto", None)` | Letting Gemini Web select the model automatically |

---

## 3. Mode Switcher

Modes are strictly enforced per call by `authorize_tool_call()` in `gemini_web/remote_mcp/server.py` using each turn's `run_token`:

| Mode | Read / Search / Git (`list_files`, `read_file`, `search`, `glob_files`, `git_*`) | Writes (`edit_file`, `write_file`) | Shell (`run_command`) | T3 Subagents (`t3_*`) | Use Case |
|---|---|---|---|---|---|
| `agent` *(default)* | Allowed | Allowed (per approval policy) | Allowed (per approval policy) | Allowed (when T3 tools connected) | End-to-end coding agent directly editing & testing files |
| `orchestrator` | Allowed | **Blocked** | **Blocked** | Allowed (when T3 tools connected) | Architect / reviewer delegating edits to child agents |
| `readonly` | Allowed | **Blocked** | **Blocked** | **Blocked** | Safe exploration, code review, and planning without changes |

In `orchestrator` mode, if the model attempts a write or shell command, the server blocks it and instructs the model to delegate changes via `t3_delegate_task` or switch to `agent` mode.

---

## 4. Approval Policies

Control when `ControlBridgeServer` pauses for interactive confirmation before executing Remote MCP tools:

| Policy | `edit_file` / `write_file` | `run_command` | Notes |
|---|---|---|---|
| `ask-writes` *(default)* | Asks user | Asks user | Fails closed — any unrecognized policy also behaves like `ask-writes` |
| `ask-shell` | Allowed automatically | Asks user | Fast file editing while keeping shell execution gated |
| `auto` | Allowed automatically | Allowed automatically | Unattended execution (recommended only with `bwrap` or `sandbox_mode="docker"`) |

Permission requests time out after **120 seconds** and immediately return `"run_cancelled"` if you cancel the turn.

---

## 5. Orchestrating Subagents in T3 Code (Async Wakeup Workflow)

When T3 Code launches `gemini-web acp`, `T3ProxyClient` discovers T3 Code's `t3-code` MCP server from ACP `mcpServers` and exposes 4 allowlisted tools through the Remote MCP server:

| Tool | Purpose |
|---|---|
| `t3_orchestrator_capabilities` | Inspect available providers, models, options, and runtime modes (call once before first delegation). |
| `t3_delegate_task` | Delegate a scoped task (`role`: `implementation`, `research`, `review`, `design`, `test`, `general`; `isolation`: `shared` or `worktree`; `mode`: `async` or `wait`, default `async`; optional `model`, `provider_instance_id`, `options_json`, `title`). |
| `t3_task_status` | Read the status and summary of a delegated child task after completion wakes you. |
| `t3_task_cancel` | Cancel a delegated task that is no longer needed. |

### Recommended Workflow: Neon (Web) Orchestrator → Parallel Subagents

1. Select **`neon-high`** (or `neon-medium`) and switch mode to **`orchestrator`**.
2. Ask Neon to plan, split into non-overlapping slices, and delegate in parallel using `mode="async"`:

> *"Analyze our auth middleware and split the refactor into non-overlapping backend and test tasks. Call `t3_orchestrator_capabilities`, then delegate the parallel tasks to Antigravity `Helium` / `Hydrogen` (or `Claude`) child agents using `t3_delegate_task` with `mode="async"` (and `isolation="worktree"` if edits could overlap). End your turn while they run; when T3 Code wakes you with their completion, read each result via `t3_task_status`, inspect the diff with `git_diff`, and give me a final review."*

3. Why this works smoothly:
   - `t3_delegate_task(mode="async")` returns each `taskId` **immediately**, avoiding Gemini Web Custom Connector HTTP timeouts.
   - Neon ends its turn cleanly while child agents run in parallel.
   - T3 Code wakes Neon automatically when each child finishes.
   - Neon inspects outputs with `t3_task_status` and verifies the workspace directly using its read-only tools (`read_file`, `search`, `git_diff`, `git_status`).
4. Note: `process_t3_prompt_text()` automatically strips bulky `<t3_code_instructions>` blocks and injects compact `<t3_orchestration>` rules in `agent` and `orchestrator` modes to keep Gemini Web prompts concise.

---

## 6. Practical Tips

- **Dual-engine resilience:** If your tunnel or Custom Connector is temporarily offline, sessions fall back to the local read-only `neon-request` engine so you can still plan and review without losing access.
- **Multi-account failover:** Add a backup Google account (`grab_cookies.py --name web-account-2` + `gemini-web accounts mark-connector web-account-2`). `AccountPool` automatically rotates around quota (`600s` cooldown), auth (`1800s` cooldown), and profile-lock (`30s` cooldown) errors.
- **Large files:** Native browser uploads automatically chunk files above `320 KB` with `N|` line numbers and receipt verification, bundling small files and staging across turns under a `2.5 MB` raw context budget.
- **Diagnostics:** Run `gemini-web doctor` after upgrading Python packages, changing tunnels, or moving machines.

> **ToS & Account Notice:** Automating Gemini Web drives your own browser session and may be subject to Google's Terms of Service. Use a **secondary Google account** and keep `ask-writes` or `ask-shell` enabled (or `gemini-web config set sandbox_mode docker`) when granting tool access to a repository.

---

## 7. Troubleshooting

| Issue | Resolution |
|---|---|
| `T3 subagent tools are not available in this session` | Ensure T3 Code passed its `t3-code` MCP server entry to the ACP session (`t3_tools_available: true`), and check that you are not in `readonly` mode. |
| Connector tools time out during delegation | Make sure the prompt tells Neon to use `mode="async"` (never `mode="wait"` for long coding tasks) and end its turn to wait for wakeup. |
| Arabic permission prompts stall the turn | Check that `force_english_ui: true` is set in `accounts.json`. Both EN (`Allow once`) and AR (`السماح مرة واحدة` / `السماح`) buttons are auto-detected, and `gemini-web doctor` verifies browser health. |
| `Permission denied: no_permission_handler` | Running headless without an interactive ACP client requires `approval_policy: "auto"` (only recommended inside a sandbox). |
| `edit_file` / `run_command` blocked with `orchestrator mode` message | Expected behavior in `orchestrator` mode — delegate edits via `t3_delegate_task` or switch mode to `agent`. |
| `Chrome profile is already in use` | Close any duplicate `gemini-web` / `server.py` / `grab_cookies.py` process holding `<profile>.mcp.lock`. |
| Connector unauthorized after restarting server | Verify `oauth_state.json` exists in your config dir and `passphrase` was not deleted/rotated. Re-authorize in Gemini Web Custom Connector settings if rotated. |

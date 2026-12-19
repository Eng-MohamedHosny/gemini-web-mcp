# Architecture

`gemini-web-mcp` is a cross-platform coding agent, orchestrator, and MCP bridge that connects **Google Gemini Web (`Gemini 4 Neon` & `Gemini 4 Hydrogen`)** to ACP editors/hosts (**T3 Code**, **Zed**) and local MCP clients (**Google Antigravity App / IDE / `agy` CLI**, etc.) using persistent Playwright browser sessions — without relying on fragile reverse-engineered HTTP cookies or BotGuard workarounds.

---

## System Overview

```mermaid
flowchart TB
    subgraph Clients["Clients"]
        ACP["T3 Code / Zed\n(ACP Host over stdio)"]
        LMCP["Local MCP Clients\n(Antigravity / agy CLI)"]
        CLI["gemini-web CLI\n(ask / setup / doctor / config)"]
    end

    subgraph Core["gemini-web Core Process"]
        RUNNER["ACPRunner & ACP Server\n(gemini_web/acp/)"]
        SESS["SessionStore\n(acp_sessions.json)"]
        BRIDGE["ControlBridgeServer\n(127.0.0.1 JSON-Lines RPC)"]
        T3P["T3ProxyClient\n(stdio / HTTP / SSE MCP)"]
        LOCAL["Local MCP Server\n(neon_plan / neon_followup)"]
        POOL["AccountPool\n(Failover & Connector Routing)"]
        PW["BrowserBackend + Playwright Chrome\n(Persistent Profile + ?hl=en + EN/AR DOM)"]
        INGEST["ingest.py\n(320 KB Chunks, Receipts, Bundling, Staging)"]
    end

    subgraph Remote["Remote MCP Server (127.0.0.1:8765)"]
        RMCP["RemoteMCPServer\n(Streamable HTTP /mcp + /health)"]
        OAUTH["PassphraseOAuthProvider\n(OAuth 2.1 + PKCE + Hashed Tokens)"]
        JAIL["Workspace Jail & Secret Denylist\n(workspace_context.py)"]
        SBX["Command Sandbox\n(Job Object / bwrap / Docker)"]
        TOOLS["15 Tools\n10 FS/Git · 1 Shell · 4 T3 Proxy"]
    end

    subgraph Ingress["HTTPS Tunnel"]
        TUN["Tailscale Funnel\nor Cloudflared"]
    end

    GW["Gemini Web\nCustom Connector (@GeminiWeb)"]

    ACP <-->|ACP protocol| RUNNER
    ACP -.->|t3-code MCP server| T3P
    CLI --> RUNNER
    CLI --> POOL
    LMCP <-->|MCP stdio| LOCAL

    RUNNER <--> SESS
    RUNNER <--> BRIDGE
    RUNNER --> POOL
    LOCAL --> POOL
    POOL --> INGEST
    POOL --> PW
    T3P <--> BRIDGE

    RMCP <-->|ControlBridgeClient\n(127.0.0.1 + secret)| BRIDGE
    RMCP --- OAUTH
    RMCP --- TOOLS
    TOOLS --- JAIL
    TOOLS --- SBX

    RMCP <-->|HTTP loopback| TUN
    TUN <-->|HTTPS + Bearer token| GW
    PW <-->|Browser UI automation\n& EN/AR Allow clicks| GW
```

---

## Package Layout

| Module | Responsibility |
|---|---|
| `gemini_web/config.py` | Unified `AppConfig`, model ID mapping (`neon-high`, `neon-medium`, `neon-low`, `hydrogen`, `auto`), platform config dirs, atomic `0o600` writes, and bridge passphrase management. |
| `gemini_web/control_bridge.py` | Loopback TCP JSON-Lines RPC + push-event server (`ControlBridgeServer`), client (`ControlBridgeClient`), and `InProcessBridgeClient` for in-process/test runs. |
| `gemini_web/acp/sessions.py` | Crash-safe atomic `SessionStore` persisting non-secret ACP session records (`acp_sessions.json`). |
| `gemini_web/acp/t3_proxy.py` | `T3ProxyClient` discovering and proxying T3 Code's orchestration MCP server (`stdio` / `http` / `sse`) and stripping verbose `<t3_code_instructions>` boilerplate. |
| `gemini_web/acp/runner.py`, `server.py` | ACP protocol adapter, turn orchestration, dual-engine selection, and permission/event forwarding. |
| `gemini_web/remote_mcp/server.py` | Starlette/uvicorn Streamable HTTP server (`/mcp`, `/health`), DNS rebinding protection, and `authorize_tool_call` gatekeeper. |
| `gemini_web/remote_mcp/oauth.py` | Single-owner passphrase-gated OAuth 2.1 provider with PKCE, dynamic client registration, refresh token rotation, rate limiting, and SHA-256 hashed token storage. |
| `gemini_web/remote_mcp/tools_fs.py` | 10 jailed filesystem, search, and git tools (`list_files`, `read_file`, `edit_file`, `write_file`, `search`, `glob_files`, `git_status`, `git_diff`, `git_log`, `git_show`). |
| `gemini_web/remote_mcp/tools_shell.py` | `run_command` wired to the cross-platform sandbox and `cancel_event`. |
| `gemini_web/remote_mcp/tools_t3.py` | 4 T3 orchestration tools (`t3_orchestrator_capabilities`, `t3_delegate_task`, `t3_task_status`, `t3_task_cancel`) forwarded through the Control Bridge. |
| `gemini_web/security/workspace_context.py` | Path jail, symlink/Windows Junction detection, secret denylist, `scrub_env()`, `git show` ref validation, and `neon-request` helpers. |
| `gemini_web/security/sandbox.py` | Subprocess isolation and process-tree termination (Win32 Job Objects, Linux `bubblewrap`, POSIX process groups, optional Docker). |
| `gemini_web/tunnel/manager.py`, `health.py` | Tailscale Funnel and Cloudflare Tunnel (`cloudflared`) detection, lifecycle, and async `/health` probes (HTTPS strictly enforced for public health checks). |
| `gemini_web/browser/account_pool.py` | Multi-account pool with round-robin selection, connector-ready prioritization, typed error cooldowns, failover, and receipt-verified staged ingestion. |
| `gemini_web/browser/browser_backend.py` | Warm persistent Playwright Chrome runtime, model/thinking picker, clipboard-free paste & Copy extraction, `@connector` mention attachment, and EN/AR consent prompt auto-approval. |
| `gemini_web/browser/gemini_dom.py` | Single source of truth for DOM selectors, Arabic/English UI normalization, URL validation, and `INIT_SCRIPT` clipboard interception. |
| `gemini_web/browser/ingest.py` | Smart chunking (320 KB cap), UTF-8 byte-safe mega-line splitting, CSV header repetition, small-file bundling, multi-stage ACK upload, receipt verification, adaptive half-split recovery, log compaction, and SHA-256 session ledger. |
| `gemini_web/browser/profile_lock.py` | Non-blocking OS-level lock (`<profile>.mcp.lock` via `msvcrt.locking` / `fcntl.flock`) and orphan Chrome cleanup. |
| `gemini_web/local_mcp/server.py` | Backward-compatible local stdio MCP server (`neon_plan`, `neon_followup`, `neon_status`, `neon_reload_accounts`, `neon_close_session`). |

Root-level scripts (`server.py`, `account_pool.py`, `browser_backend.py`, `gemini_dom.py`, `ingest.py`, `profile_lock.py`, `workspace_context.py`, `api_backend.py`, `backend_base.py`) are thin compatibility shims re-exporting from `gemini_web.*`.

---

## Dual-Engine Design

Sessions automatically operate on one of two engines (`ACPSession.engine` in `gemini_web/acp/sessions.py`), while always keeping persistent Playwright Chrome as the primary browser transport:

| Aspect | Connector Engine (`"connector"`) | Local Read-Only Fallback Engine (`"local_fallback"`) |
|---|---|---|
| **When used** | Remote MCP server + HTTPS tunnel are configured and an enabled browser account is marked `connector_ready: true`. | No connector-ready account or tunnel is available, or remote tool execution is unavailable. |
| **Capabilities** | Full read/search/git, edits (`edit_file`, `write_file`), sandboxed shell (`run_command`), and T3 subagent delegation (`t3_*`) depending on session mode. | Read-only planning, exploration, and code review via the `neon-request` protocol (`need_files`, `attach_files`, `glob`, `grep`, `git_diff`, `git_log`, `git_show`). |
| **Execution path** | Browser attaches `@<connector_name>` and auto-approves EN/AR consent dialogs; Gemini Web calls the Remote MCP server over HTTPS with the run's `run_token`. | Core executes read-only jailed workspace operations locally and feeds results/attachments back through `ingest.py` in the same Gemini Web chat. |
| **Permissions** | Enforced per call by `authorize_tool_call()` against `run_token`, mode, and approval policy (`ask-writes`, `ask-shell`, `auto`). | Strictly read-only; no mutations or shell commands are executed. |

`AccountPool` prioritizes `connector_ready` browser accounts during candidate ordering (`_ordered_candidates(prefer_connector=...)`) and failover (`_failover_candidates(prefer_connector=...)`). An opt-in legacy `api` transport (`gemini-webapi`) remains available behind `pip install -e ".[api]"`, but does not support native Chrome uploads or Custom Connectors.

---

## Control Bridge IPC

The ACP host process runs `ControlBridgeServer` and the Remote MCP server connects via `ControlBridgeClient` (or `InProcessBridgeClient` when running in-process/in tests).

- **Loopback-only transport:** `_validate_loopback_host()` accepts strictly loopback IP literals (`127.0.0.1`, `::1`).
- **Discovery & authentication:** On startup, the server optionally writes `bridge.json` (`host`, `port`, `secret`, `pid`) atomically with `0o600` permissions on POSIX and removes it on stop only if `pid` matches the owning process. The first JSON-Line frame from any client **must** be `{"type": "auth", "secret": "..."}` verified with `hmac.compare_digest()` within 10 seconds. In `gemini-web server`, `LazyBridgeClient` (`gemini_web/cli.py`) reads `bridge.json` lazily and auto-reconnects if the ACP host restarts or rotates `bridge.json`.
- **Framing:** Newline-delimited JSON with a **4 MiB** max frame limit (`MAX_FRAME_BYTES`). `tools_fs.py` caps emitted diff payloads at **1.5 MB** (`_MAX_DIFF_BYTES`) to stay well under that limit.
- **Per-run tokens:** Each turn calls `register_run()` to mint a `secrets.token_urlsafe(32)` `run_token` bound to:
  - `session_id` and jailed `workspace_dir`
  - `mode` (`agent`, `orchestrator`, `readonly`)
  - `approval_policy` (`ask-writes`, `ask-shell`, `auto`)
  - `t3_tools_available` flag
- **RPC methods:**
  - `validate_run` — verifies token validity, mode, workspace, policy, and cancellation state before every tool call.
  - `emit_event` — streams `tool_start` / `tool_end` events (including diffs and exit codes) back to the ACP host UI.
  - `request_permission` — blocks for interactive user approval (default 120s timeout; fails closed if no handler exists unless `approval_policy == "auto"`).
  - `call_t3_tool` — forwards strictly allowlisted orchestration calls (`delegate_task`, `orchestrator_capabilities`, `task_status`, `task_cancel`, default 60s timeout).
- **Instant cancellation:** Calling `cancel_run(run_token)` marks the run cancelled, immediately unblocks pending permission waiters with `(False, "run_cancelled")`, cancels in-flight permission and T3 tasks, sets `cancel_event`, and broadcasts `{"type": "run_cancelled", "run_token": ...}` to all authenticated clients. `ControlBridgeClient` sets its local `cancel_event`, which stops both browser polling (clicking Gemini's Stop button) and running shell commands/Docker containers.

---

## T3 Subagents Async Delegation & Wakeup Flow

When running inside T3 Code, `T3ProxyClient` locates T3 Code's orchestration MCP server from ACP `params.mcpServers` (supporting `stdio`, `http`/`streamable-http`, and `sse` transports), connects inside a dedicated owner task (keeping `anyio` cancel scopes balanced across start/stop), and discovers the 4 allowlisted tools (`orchestrator_capabilities`, `delegate_task`, `task_status`, `task_cancel`).

`process_t3_prompt_text()` strips bulky `<t3_code_instructions>` blocks from incoming prompts and prepends a compact `<t3_orchestration>` block in `agent` and `orchestrator` modes so Gemini Web context stays focused.

```mermaid
sequenceDiagram
    participant T3 as T3 Code Host
    participant ACP as gemini-web ACP + T3ProxyClient
    participant CB as ControlBridgeServer
    participant RMCP as RemoteMCPServer
    participant GW as Gemini Web (Neon)
    participant Sub as Child Agent (Helium / Hydrogen / Claude)

    T3->>ACP: Prompt (includes mcpServers with t3-code)
    ACP->>T3: Connect T3ProxyClient & discover 4 tools
    ACP->>CB: register_run(mode="orchestrator", t3_tools_available=true)
    ACP->>GW: Turn 1 (prompt + @GeminiWeb + run_token)
    GW->>RMCP: t3_orchestrator_capabilities(run_token)
    RMCP->>CB: call_t3_tool("orchestrator_capabilities")
    CB->>T3: Forward MCP call
    T3-->>GW: Available providers & models
    GW->>RMCP: t3_delegate_task(mode="async", ...)
    RMCP->>CB: call_t3_tool("delegate_task")
    CB->>T3: Spawn child agent(s)
    T3-->>Sub: Start parallel task(s)
    T3-->>GW: Return taskId immediately
    GW-->>T3: End turn (awaiting wakeup)
    Note over T3,Sub: No HTTP connection held open!
    Sub-->>T3: Child completes with result
    T3->>ACP: Reactive wakeup message
    ACP->>GW: Turn 2 (wakeup + run_token)
    GW->>RMCP: t3_task_status(run_token, task_id)
    RMCP->>CB: call_t3_tool("task_status")
    CB->>T3: Fetch result
    T3-->>GW: Child summary & diff
    GW-->>T3: Review & next step
```

### Why `mode="async"` Is Required

Gemini Web Custom Connector HTTP calls and browser polling loops have bounded timeouts. Waiting synchronously (`mode="wait"`) for a child coding agent to edit files, run tests, or compile can easily exceed connector HTTP timeouts and stall or fail the turn. Using `mode="async"` returns a `taskId` immediately, lets Gemini Web finish its turn cleanly, and relies on T3 Code's reactive wakeup to resume the parent session and inspect results via `t3_task_status`.

---

## Security Model

Security is layered across network, authentication, filesystem, environment, process execution, and session boundaries:

### 1. Network & OAuth 2.1 Boundary
- **Loopback binding:** Both `RemoteMCPServer` and `ControlBridgeServer` validate that their bind host is a loopback IP literal (`127.0.0.1`, `::1`); external traffic only arrives via an HTTPS tunnel (Tailscale Funnel or Cloudflared).
- **DNS rebinding protection:** `TransportSecuritySettings` restricts allowed `Host` and `Origin` headers to loopback addresses plus the configured `public_url`.
- **Passphrase-gated OAuth 2.1 + PKCE:**
  - Supports dynamic client registration (`mcp`, `offline_access`), resource indicator validation (`validate_token_resource=True`), PKCE `code_challenge`, and revocation.
  - Access tokens (24h TTL) and single-use rotating refresh tokens (30-day TTL) are persisted in `oauth_state.json` (`0o600` on POSIX) **only as SHA-256 hex digests** — raw tokens are never stored on disk.
  - `/login` uses constant-time passphrase comparison (`hmac.compare_digest`), strict security headers (`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, restrictive CSP), and brute-force rate limits (5 global failures per 15 minutes → HTTP `429`; 5 failures per authorization request → HTTP `403`).
  - Authorization requests expire in 10 minutes; authorization codes are single-use and expire in 5 minutes.

### 2. Run Authorization & Approval Gate
- Every Remote MCP tool call requires a live, uncancelled `run_token` verified against the Control Bridge.
- **Mode enforcement:**
  - `readonly`: blocks `edit_file`, `write_file`, `run_command`, and all `t3_*` tools.
  - `orchestrator`: blocks `edit_file`, `write_file`, and `run_command`; permits reads/search/git and `t3_*` delegation tools.
  - `agent`: permits all tools subject to `approval_policy` and `t3_tools_available`.
- **Fail-closed approvals:** `ask-writes` (default, and any unrecognized value) requires user approval for `edit_file`, `write_file`, and `run_command`; `ask-shell` requires approval for `run_command`; `auto` bypasses prompts. Any permission timeout or handler error denies execution.

### 3. Workspace Path Jail & Secret Denylist
- `resolve_jailed_path()` / `resolve_jailed_dir()` walk each path component from the resolved workspace root and reject null bytes, traversal (`..`), out-of-root absolute paths (including Windows drive and UNC paths), symlinks, and Windows Junctions/reparse points (`FILE_ATTRIBUTE_REPARSE_POINT`).
- Built-in secret denylist blocks sensitive directories (`.git`, `profiles`, `logs`, `.ssh`, `.aws`, `.gnupg`, `.cloudflared`, `.t3`, `oauth`) and file patterns (`accounts*.json`, `sessions*.json`, `cookies*.json`, `credentials*.json`, `oauth_state*.json`, `bridge.json`, `passphrase`, `service-account*.json`, `.env`, `.env.*`, `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, `*.pem`, `*.key`, `*.p8`, `*.pfx`, `*.p12`, `*.jks`, `*.keystore`, `*.kdbx`, `*.tfstate`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`) across reads, writes, `build_tree`, `glob`, and `grep` (while permitting `.env.example`, `.env.sample`, `.env.template`).
- `git_show` validates refs against `^[A-Za-z0-9._/~^@+-]+$`, rejects leading `-`, and passes `--no-ext-diff --no-textconv --`.
- Write/edit tools refuse binary extensions and null bytes, and write atomically via temp file + `fsync` + `os.replace`.

### 4. Environment Scrubbing
- `scrub_env()` strips sensitive environment variables before spawning shell commands, filtering names containing `TOKEN`, `SECRET`, `PASSWORD`, `PASSPHRASE`, `API_KEY`, `APIKEY`, `COOKIE`, `PRIVATE_KEY`, `AUTH`, `CREDENTIAL`, `AWS_`, `GH_`, `GITHUB_`, `OPENAI_`, `ANTHROPIC_`, `GEMINI_`, `GOOGLE_API`, `NPM_TOKEN`, `PYPI_`, `TAILSCALE_AUTHKEY`, or `CLOUDFLARE_`, while preserving safe OS variables (`PATH`, `HOME`, `USERPROFILE`, `SYSTEMROOT`, `TEMP`, `VIRTUAL_ENV`, `LC_*`, etc.).

### 5. Command Sandbox & Process-Tree Termination
| Platform / Mode | Isolation & Cleanup |
|---|---|
| **Windows (`native`)** | Runs via `cmd.exe /c` with `CREATE_NO_WINDOW` inside a **Win32 Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`); terminates entire process trees via `TerminateJobObject` (with `taskkill /F /T` fallback). |
| **Linux (`native`)** | Probes `bubblewrap` (`bwrap`). When available, mounts `/` read-only, binds only `workspace_root` read-write, mounts fresh `/tmp`, unshares PID namespace, passes `--die-with-parent`, and adds `--unshare-net` unless `allow_network=true`. Falls back to `process-group` (`start_new_session=True`, `SIGTERM` → grace → `SIGKILL` via `os.killpg`). |
| **macOS (`native`)** | Runs in an isolated POSIX process group (`start_new_session=True`, `SIGTERM` → grace → `SIGKILL` via `os.killpg`). |
| **Docker (`sandbox_mode="docker"`)** | Runs inside `docker run --rm -i` mounting only `workspace_root` at `/workspace` (default image `python:3.12-slim`, overridable via `GEMINI_WEB_DOCKER_IMAGE`), with `--network=none` unless `allow_network=true`, and explicit `docker kill` on cancel or timeout. Enable via `gemini-web config set sandbox_mode docker` or `GEMINI_WEB_SANDBOX_MODE=docker`. |

Output is capped at `128,000` bytes per stream and command timeout is clamped to `1..300s` (default `60s`).

### 6. Browser & Session Hygiene
- **Profile isolation:** `ProfileLock` holds a non-blocking OS lock (`<profile>.mcp.lock`) so concurrent processes fail fast instead of corrupting Chrome state.
- **No secret leakage in session files:** Neither `acp_sessions.json` nor `sessions.json` stores cookies or passphrases, and persisted `chat_url` values are validated against `^https://gemini\.google\.com/(u/\d+/)?app/[A-Za-z0-9_-]{8,}$`.
- **Zero OS clipboard pollution:** `INIT_SCRIPT` intercepts `Clipboard.prototype.writeText`, `Clipboard.prototype.write`, and `DataTransfer.prototype.setData` inside page JS.

---

## Configuration & State Directory Layout

Override the config directory on any OS with `GEMINI_WEB_CONFIG_DIR`.

| Platform | Default Directory |
|---|---|
| **Windows** | `%LOCALAPPDATA%\gemini-web` |
| **macOS** | `~/Library/Application Support/gemini-web` |
| **Linux** | `${XDG_CONFIG_HOME:-~/.config}/gemini-web` |

Files stored in this directory:
- `config.json` — `AppConfig` (ports `8765` / `8766`, `public_url`, `connector_name`, `default_model`, `default_mode`, `approval_policy`, `tunnel_provider`, `sandbox_mode`, `allow_network`, etc.)
- `passphrase` — auto-generated OAuth bridge passphrase (`0o600` on POSIX)
- `oauth_state.json` — registered OAuth clients and SHA-256 hashed access/refresh tokens (`0o600` on POSIX)
- `bridge.json` — transient loopback Control Bridge discovery file (`0o600` on POSIX, deleted on shutdown)
- `acp_sessions.json` — persisted ACP session records
- `accounts.json` / `sessions.json` — used here when no local `./accounts.json` or repo-root `accounts.json` is present

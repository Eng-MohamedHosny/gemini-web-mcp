# gemini-web-mcp

Unified cross-platform **ACP Coding Agent**, **Orchestrator**, **Remote MCP Bridge**, and **Local MCP Server** powered by **Google Gemini Web (`Gemini 4 Neon` & `Gemini 4 Hydrogen`)** over persistent Playwright Chrome sessions.

> **Why this exists:** Many Google accounts have **Gemini 4 Neon** available on Gemini Web (`gemini.google.com`) even when IDE/CLI quotas are exhausted. `gemini-web-mcp` drives a warm, persistent Chrome profile (avoiding fragile reverse-engineered HTTP/BotGuard breakage) and exposes it natively to **T3 Code**, **Zed**, and **Google Antigravity** — complete with workspace-jailed editing, sandboxed shell commands, interactive approvals, and async T3 subagent orchestration.

---

## Feature Highlights

| Feature | What It Gives You |
|---|---|
| **Windows / Linux / macOS** | Native cross-platform support (no WSL required on Windows); platform-native config dirs & locking. |
| **ACP Coding Agent & Orchestrator** | First-class ACP provider for **T3 Code** and **Zed** with model picker (`neon-high`, `neon-medium`, `neon-low`, `hydrogen`, `auto`), modes (`agent`, `orchestrator`, `readonly`), and approval policies (`ask-writes`, `ask-shell`, `auto`). |
| **Native Custom Connector + Local Fallback** | Dual-engine design: Gemini Web calls live workspace tools over HTTPS (`@GeminiWeb` Custom Connector with EN/AR auto-approval), and automatically falls back to the local read-only `neon-request` engine if no connector/tunnel is active. |
| **T3 Subagents Proxy** | Bridges `t3_orchestrator_capabilities`, `t3_delegate_task`, `t3_task_status`, and `t3_task_cancel` over the Control Bridge so Neon (Web) can delegate parallel `mode="async"` tasks to child agents with automatic wakeup review. |
| **Multi-Account Failover (`AccountPool`)** | Round-robin multi-account pool with connector-ready prioritization, typed error cooldowns (quota `600s`, auth `1800s`, profile-lock `30s`), and seamless chat failover. |
| **Receipt-Verified Multi-MB `ingest.py`** | Automatically chunks files above **320 KB** (under Gemini Web's ~393 KB limit) with `N|` line numbers, CSV header repetition, small-file bundling, 10-file/turn multi-stage uploads, adaptive half-split recovery, `2.5 MB` budget log compaction, `12,000`-char prompt offload, and SHA-256 session ledger deduplication. |
| **Security Jail, Sandbox & Approvals** | OAuth 2.1 + PKCE + SHA-256 hashed tokens, loopback-only Control Bridge IPC, path jail with symlink/Windows Junction checks, secret denylist, env scrubbing, Win32 Job Objects / Linux `bubblewrap` / optional Docker sandbox, and fail-closed per-call approvals. |
| **Arabic & Non-English UI Ready** | Forces English UI via `?hl=en` while also normalizing and detecting both English (`Allow once`) and Arabic (`السماح مرة واحدة` / `السماح`) connector prompts. |

---

## Architecture Snapshot

```mermaid
flowchart LR
    U[T3 Code / Zed ACP\nor Antigravity Local MCP] <--> CORE[gemini-web Core\nACPRunner · ControlBridge\nT3Proxy · AccountPool · ingest.py]
    CORE <--> PW[Persistent Chrome\nPlaywright + ?hl=en]
    CORE <--> RMCP[RemoteMCPServer\nOAuth 2.1 · Path Jail · Sandbox]
    RMCP <--> TUN[Tailscale Funnel\nor Cloudflared]
    TUN <--> GW[Gemini Web\nCustom Connector]
    PW <--> GW
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full architecture diagram, dual-engine design, Control Bridge IPC protocol, async T3 wakeup flow, and security model.

---

## Quick Start

### 1. Install

Requires **Python 3.11+** and **Google Chrome** (or Microsoft Edge).

```bash
git clone https://github.com/Eng-MohamedHosny/gemini-web-mcp.git
cd gemini-web-mcp

# Using uv (recommended)
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e .

# Or using pip (on Windows use .venv\Scripts\python.exe)
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### 2. Setup, Diagnostics & T3 Code Registration

```bash
gemini-web setup
gemini-web doctor
gemini-web config t3
```

For full step-by-step tunnel & Custom Connector instructions, see:
- **[Windows 10/11 Native Setup (no WSL)](docs/SETUP_WINDOWS.md)**
- **[Linux & macOS Setup (bwrap, Docker, systemd)](docs/SETUP_LINUX.md)**
- **[T3 Code & Zed Usage Guide](docs/T3_CODE_GUIDE.md)**

---

## CLI Command Reference

| Command | Description |
|---|---|
| `gemini-web --version` | Print installed package version (`1.0.0a1`). |
| `gemini-web setup` | Interactive setup wizard (supports `--non-interactive`, `--public-url`, `--tunnel`, `--connector-name`, `--model`, `--mode`, `--approval`, `--port`). |
| `gemini-web doctor` | Verify Python environment, accounts, browser profiles, tunnel health, OAuth, and sandbox (`--json`, `--live`). |
| `gemini-web acp` | Start the stdio ACP agent server for T3 Code / Zed (`--approval`, `--mode`, `--local-only`). |
| `gemini-web server` | Run the loopback Remote MCP server (`--port`, `--public-url`, `--no-tunnel`, `--host`, `--show-passphrase`). Set Docker sandboxing via `gemini-web config set sandbox_mode docker`. |
| `gemini-web mcp` | Start the backward-compatible Local MCP stdio server (`neon_plan`, `neon_followup`, etc.). |
| `gemini-web ask` | Run a one-shot prompt via the ACP runner (`-c/--continue`, `-m/--model`, `--mode`, `--approval`, `--cwd`, `--local-only`). |
| `gemini-web config show` / `set <key> <val>` | Print effective configuration (no secrets) or validate and save an `AppConfig` key. |
| `gemini-web config t3` / `zed` | Print ready-to-paste JSON snippets for T3 Code ACP providers or Zed `agent_servers`. |
| `gemini-web accounts list` | List configured accounts without exposing secrets (`--json`). |
| `gemini-web accounts mark-connector <name>` | Toggle `connector_ready` for an account in `accounts.json` (`--connector-name`, `--disable`). |

---

## Accounts & Browser Login (`grab_cookies.py` / `accounts.json`)

You can sign in and manage persistent browser profiles directly using the included helper scripts:

```bash
# Windows: .\.venv\Scripts\python.exe grab_cookies.py --name web-account-1
python grab_cookies.py --name web-account-1

# Add a second Google account for automatic failover
python grab_cookies.py --name web-account-2

# List configured accounts offline (no browser launched)
python verify_cookies.py --list

# Live verification against Gemini Web (persistent Chrome + Gemini 4 Neon)
python verify_cookies.py --transport browser
```

`grab_cookies.py` opens Chrome/Edge at `https://gemini.google.com/app`, saves the persistent profile under `profiles/<name>/`, and writes `accounts.json` (`"transport": "browser"`, `"headless": "new"`, `"force_english_ui": true`). Add `"connector_ready": true` (via `gemini-web accounts mark-connector <name>`) and optional `"connector_name": "GeminiWeb"` for accounts linked to your Remote MCP Custom Connector.

Cross-process profile locking (`<profile>.mcp.lock` via `msvcrt.locking` on Windows / `fcntl.flock` on POSIX) prevents profile corruption if two processes touch the same account simultaneously.

---

## Backward-Compatible Local MCP (`server.py` / `gemini-web mcp`)

The original Local MCP stdio server remains fully supported (root `server.py` is a compatibility shim for `gemini_web.local_mcp.server`):

| Tool | Purpose |
|---|---|
| `neon_plan` | Start a Gemini Web (`neon`) planning session with workspace tree, git status, starter files, and autonomous `neon-request` explore rounds (`need_files`, `attach_files`, `glob`, `grep`, `git_diff`, `git_log`, `git_show`). |
| `neon_followup` | Continue an active or persisted session (`sessions.json` with validated `gemini.google.com/app/<id>` URLs and zero cookies) to review errors, test logs, or `include_git_diff=True`. |
| `neon_status` | Show configured accounts (no secrets), transport mode, discovered models, cooldowns, health stats, and active/persisted sessions. |
| `neon_reload_accounts` | Hot-reload `accounts.json` without restarting the MCP server. |
| `neon_close_session` | Close and remove a session from memory and `sessions.json`. |

### Multi-MB Ingestion (`ingest.py`)
- Files `<= 12 KB` and explicit line ranges (`path.py:100-220`) are inlined with exact line numbers.
- Whole files `> 12 KB` upload natively on the browser transport; files `> 320 KB` are automatically chunked on clean line boundaries with `N|` absolute line numbers, CSV header repetition, UTF-8 byte-safe mega-line splitting, and per-part **receipt verification** (with adaptive half-split recovery if a receipt is missed).
- Small text files are auto-bundled to stay under Gemini Web's 10-file/turn cap; larger workloads stage across turns (using Hydrogen for fast ACK batches and Neon for the final task) with all-or-nothing failover.
- A `2.5 MB` default raw budget (`max_ingest_mb` / `ingest_mode`) applies needle-preserving log compaction to huge logs (never touching CSV/TSV), while a per-session SHA-256 **ingest ledger** avoids re-uploading unchanged files on follow-ups.

### Antigravity MCP Config & Skill

Add to your Antigravity MCP config (`~/.gemini/antigravity/mcp_config.json`, `~/.gemini/antigravity-ide/mcp_config.json`, or `~/.gemini/config/mcp_config.json`):

```json
{
  "mcpServers": {
    "gemini-web-planner": {
      "command": "/path/to/gemini-web-mcp/.venv/bin/python",
      "args": ["/path/to/gemini-web-mcp/server.py"],
      "disabled": false
    }
  }
}
```

Optionally copy [`skills/neon-web-planner/SKILL.md`](skills/neon-web-planner/SKILL.md) into `~/.gemini/antigravity/skills/neon-web-planner/SKILL.md` and `~/.gemini/config/skills/neon-web-planner/SKILL.md` to teach Hydrogen the full `neon_plan` → execute → `neon_followup(include_git_diff=True)` → `neon_close_session` workflow.

---

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — System diagram, dual-engine design, Control Bridge IPC, T3 async wakeup, and security model
- [docs/SETUP_WINDOWS.md](docs/SETUP_WINDOWS.md) — Native Windows 10/11 setup guide (no WSL required)
- [docs/SETUP_LINUX.md](docs/SETUP_LINUX.md) — Linux & macOS setup guide (`bubblewrap`, Docker, `systemd` user service)
- [docs/T3_CODE_GUIDE.md](docs/T3_CODE_GUIDE.md) — T3 Code & Zed ACP provider, models, modes, approvals, and subagent orchestration

---

## Development & Tests

```bash
pip install -e ".[dev]"
pytest -v --ignore=tests/live_stress_test.py
```

CI runs automatically on Ubuntu, Windows, and macOS (Python 3.11 & 3.12) via [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

---

## Notice & License

- **Terms of Service Notice:** `gemini-web-mcp` automates your own authenticated browser session on `gemini.google.com`. Use a secondary Google account and keep approvals and sandboxing enabled.
- Built on the official [Model Context Protocol Python SDK (`mcp`)](https://github.com/modelcontextprotocol/python-sdk) and [Playwright](https://playwright.dev/python/).
- Optional legacy `api` extra (`pip install -e ".[api]"`) wraps [`luuquangvu/Gemini-API`](https://github.com/luuquangvu/Gemini-API).
- Released under the [MIT License](LICENSE).

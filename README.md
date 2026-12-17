# gemini-web-mcp

A local **Model Context Protocol (MCP)** server that bridges **Google Gemini Web (`Gemini 4 Neon`)** as an autonomous, read-only **Planner & Reviewer** with **Google Antigravity App / IDE / `agy` CLI / T3 Code** (running a fast executor like **Gemini 4 Hydrogen**).

> **Why this exists:** Many Google accounts have **Gemini 4 Neon** available on the Gemini Web app (`gemini.google.com`) even when Antigravity IDE/CLI quota is exhausted or restricted to Hydrogen/Flash. Meanwhile, upstream PyPI `gemini-webapi` (`2.1.1`) and reverse-engineered HTTP `processSession` clients regularly break with 400 errors, SSL/BotGuard stalls, and upload timeouts.
>
> **`gemini-web-mcp`** drives a **warm, persistent Chrome browser session** via Playwright as its primary transport — zero reverse-engineered cookies/BotGuard breakage, full native multi-MB file uploads, real Gemini model + thinking-level picker (`Low` / `Medium` / `High`), clean Markdown extraction without touching your OS clipboard, and cross-process session restore via real `gemini.google.com/app/<id>` URLs. An opt-in `api` transport (`gemini-webapi` PR `#387`) is also kept available as a lazy fallback.

---

## Architecture (Hybrid Plan ↔ Execute)

```mermaid
flowchart LR
    U[User in Antigravity App / IDE / T3 Code] --> H[Hydrogen Executor\nNative file edits, terminal, tests]
    H -->|1. neon_plan| MCP[gemini-web-mcp\nLocal MCP Server]
    MCP -->|2. Tree + git status + starter files| N[Gemini Web via Persistent Chrome\nGemini 4 Neon]
    N -.->|3. Autonomous neon-request\nneed_files / glob / grep / git_log / git_show / attach_files| MCP
    MCP -.->|4. Folder-jailed reads +\nNative Chrome file uploads (>12KB) + Symbol Outline| N
    N -->|5. Concrete Step-by-Step Plan| H
    H -->|6. Execute & test natively| WS[(Local Workspace)]
    H -->|7. neon_followup + git diff| MCP --> N
```

- **Zero loss of native tool calling:** Hydrogen performs all file edits, terminal commands, and tests using Antigravity's native tools.
- **Autonomous read-only codebase exploration:** Neon isn't blind — if it needs more context before planning, it emits a `neon-request` block (`need_files`, `attach_files`, `glob`, `grep`, `git_diff`, `git_log`, `git_show`), and `gemini-web-mcp` fulfills it automatically inside a strict **folder jail** in the same Gemini Web session.

---

## Key Features & Capabilities

- **Rock-Solid Persistent Browser Transport (`browser_backend.py` + `gemini_dom.py`):**
  - One warm Chrome instance per account (`--headless=new` with automatic offscreen fallback, anti-occlusion flags, and forced English UI via `?hl=en`).
  - Native **Model & Thinking-Level Picker** (`Neon` / `Hydrogen` / `Auto` × `Low` / `Medium` / `High`).
  - **Zero OS Clipboard Interference:** Enters prompts via synthetic `ClipboardEvent('paste')` and captures clean Markdown (preserving fenced ```` ```neon-request ```` blocks and excluding thinking panels) by intercepting Gemini's Copy button inside page JS.
  - **Idempotent Post-Submit Recovery:** Never double-submits a prompt; if a turn interrupts after submit, it reloads the chat URL once and harvests the finished answer.
  - **Cross-Process Profile Lock (`profile_lock.py`):** Uses non-blocking OS locks (`profiles/<name>.mcp.lock`) so multiple MCP hosts fail fast (<100ms) instead of hanging on a busy Chrome profile, plus clean `MCPServer` lifespan shutdown with zero leaked `chrome.exe` processes.
- **Receipt-Verified Multi-MB Ingestion (`ingest.py` + `account_pool.py`):**
  - Small files and explicit line ranges (`path/to/file.py:100-220`) are inlined with exact line numbers.
  - Whole files larger than **12 KB** are uploaded natively via Chrome's file chooser. Files above **320 KB** (under Gemini Web's observed ~393 KB per-file truncation limit) are **automatically chunked on clean line boundaries** with `N|` absolute line numbers, CSV header repetition, UTF-8 byte-safe mega-line splitting, and per-part **receipt verification** (with automatic adaptive half-split recovery if a receipt is missed).
  - Multiple small text attachments are **auto-bundled** into a single structured `.txt` attachment to stay under Gemini Web's 10-file/turn cap; larger multi-file workloads stage across turns (using Hydrogen for fast ACK batches and Neon for the final task) with all-or-nothing failover.
  - **1M-Token Context Protection & Session Ledger:** Safe raw budget (`2.5 MB` default, configurable via `max_ingest_mb` / `ingest_mode`) applies needle-preserving **log compaction** to massive logs above budget (never touching tabular CSV/TSV), while a per-session SHA-256 **ingest ledger** skips re-uploading unchanged files on `neon_followup`.
  - Prompts exceeding **12,000 characters** are automatically offloaded (and chunked if needed) via the same ingest pipeline.
- **Autonomous Workspace Exploration (`neon-request` protocol):**
  - `need_files`, `attach_files`, `glob`, `grep` (streaming up to **20 MB** per file), `git_diff`, `git_log`, `git_show`.
- **Multi-Account Pool & Automatic Failover (`account_pool.py`):**
  - Configure multiple Google accounts in `accounts.json`.
  - Typed error classification (`QuotaBackendError` → 600s cooldown, `AuthBackendError` → 1800s cooldown + clean backend reset, `ProfileLockedError` → fast 30s failover, `ChatGoneError` → fresh chat on same account).
- **Cross-Process Session Persistence (`sessions.json`):**
  - Stores non-secret session state (`session_id`, `account_name`, `workspace_dir`, `model`, `turns`, validated `chat_url`) atomically — cookies are **never** written to `sessions.json`.
  - `neon_followup` restores the exact `gemini.google.com/app/<id>` conversation even across MCP server restarts.
- **Strict Read-Only Security & Secret Denylist (`workspace_context.py`):**
  - Every file read, glob, grep, and attachment is jailed inside `workspace_dir` (rejects `..`, absolute paths, and symlink escapes).
  - Built-in **secret denylist** blocks sensitive directories (`.git/`, `profiles/`, `logs/`) and files (`accounts*.json`, `sessions*.json`, `cookies*.json`, `credentials*.json`, `.env`, `.env.*`, `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `*.tfstate`, and SSH private keys) from `need_files`, `attach_files`, `build_tree`, `glob`, and `grep`.
  - `git show` refs are strictly validated (`^[A-Za-z0-9._/~^@+-]+$` and cannot start with `-`).

---

## Exposed MCP Tools

| Tool | Purpose |
|---|---|
| `neon_plan` | Start a Gemini Web (`neon`) planning session with workspace tree, git status, initial files, and autonomous explore rounds. |
| `neon_followup` | Continue an active or persisted session (send errors, test output, or `include_git_diff=True` for code review). |
| `neon_status` | Show configured accounts (no secrets), transport mode, discovered models, health metrics, active sessions, and persisted sessions. |
| `neon_reload_accounts` | Hot-reload `accounts.json` without restarting the MCP server (safely preserving active Chrome runtimes). |
| `neon_close_session` | Close and remove a session from memory and `sessions.json`. |

---

## Quickstart Installation

### Prerequisites
- **Python 3.11+** (recommended with [`uv`](https://docs.astral.sh/uv/))
- **Google Chrome** or **Microsoft Edge** installed locally

### 1. Clone & Install Dependencies

```powershell
git clone https://github.com/Eng-MohamedHosny/gemini-web-mcp.git
cd gemini-web-mcp

# Create Python virtual environment and install dependencies
uv venv --python 3.11 .venv
uv pip install --python .venv\Scripts\python.exe mcp==2.3.0 playwright pydantic
```

*(On macOS / Linux, replace `.venv\Scripts\python.exe` with `.venv/bin/python`.)*

### 2. Sign In & Create Your Persistent Browser Profile (1-Step)

```powershell
.\.venv\Scripts\python.exe grab_cookies.py --name web-account-1
```

A Chrome/Edge window will open at `https://gemini.google.com/app`. Sign in normally — as soon as Gemini loads, the script saves your persistent profile in `profiles/web-account-1/`, writes `accounts.json` (`"transport": "browser"`), and closes the window.

To add a second Google account for automatic failover:

```powershell
.\.venv\Scripts\python.exe grab_cookies.py --name web-account-2
```

### 3. Verify Your Setup

```powershell
# Offline check (list configured accounts without launching Chrome)
.\.venv\Scripts\python.exe verify_cookies.py --list

# Live verification against Gemini Web (tests Browser Transport + Gemini 4 Neon)
.\.venv\Scripts\python.exe verify_cookies.py --transport browser
```

Expected output:
```text
[INIT OK] web-account-1 (transport=browser, authuser=0) | model=neon (8.1s)
[CHAT OK] web-account-1 (15.3s, extraction=copy) -> 'NEON_WEB_OK'
  chat_url=https://gemini.google.com/app/...
```

---

## Connecting to Google Antigravity App, IDE, CLI & T3 Code

Add `gemini-web-planner` to your Antigravity MCP config file:

- **Antigravity App:** `~/.gemini/antigravity/mcp_config.json`
- **Antigravity IDE:** `~/.gemini/antigravity-ide/mcp_config.json`
- **Antigravity CLI (`agy`):** `~/.gemini/config/mcp_config.json`

```json
{
  "mcpServers": {
    "gemini-web-planner": {
      "command": "H:\\Side Projects\\Tools\\gemini-web-mcp\\.venv\\Scripts\\python.exe",
      "args": [
        "H:\\Side Projects\\Tools\\gemini-web-mcp\\server.py"
      ],
      "disabled": false
    }
  }
}
```

*(Replace `H:\\Side Projects\\Tools\\gemini-web-mcp` with your actual clone path.)*

### Optional: Install the Antigravity Skill

Copy [`skills/neon-web-planner/SKILL.md`](skills/neon-web-planner/SKILL.md) into:
- `~/.gemini/antigravity/skills/neon-web-planner/SKILL.md`
- `~/.gemini/config/skills/neon-web-planner/SKILL.md`

This teaches **Hydrogen** the full `neon_plan` → execute → `neon_followup(include_git_diff=True)` → `neon_close_session` loop automatically.

---

## Example Usage in Antigravity

Switch your Antigravity chat model to **Gemini 4 Hydrogen**, then prompt:

> *"Use `neon_plan` from `gemini-web-planner` to design the refactor for our authentication middleware. Let Neon inspect any files it needs, then implement the plan using your native tools, run the test suite, and send the final diff to `neon_followup` with `include_git_diff=True` for Neon's review."*

---

## License

- Built on the official [Model Context Protocol Python SDK (`mcp`)](https://github.com/modelcontextprotocol/python-sdk) and [Playwright](https://playwright.dev/python/).
- Optional legacy `api` transport fallback wraps [`luuquangvu/Gemini-API`](https://github.com/luuquangvu/Gemini-API) (PR `#387` fork of `HanaokaYuzu/Gemini-API`).
- Released under the [MIT License](LICENSE).

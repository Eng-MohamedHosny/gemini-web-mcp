# gemini-web-mcp

A local **Model Context Protocol (MCP)** server that bridges **Google Gemini Web (`Gemini 4 Neon`)** as an autonomous, read-only **Planner & Reviewer** with **Google Antigravity App / IDE / `agy` CLI / T3 Code** (running a fast executor like **Gemini 4 Hydrogen**).

> **Why this exists:** Many Google accounts have **Gemini 4 Neon** available on the Gemini Web app (`gemini.google.com`) even when Antigravity IDE/CLI quota is exhausted or restricted to Hydrogen/Flash. Meanwhile, upstream PyPI `gemini-webapi` (`2.1.1`) has been broken since late 2026 due to Google's full-cookie enforcement, BotGuard checks, and a `client.init()` deadlock.
>
> **`gemini-web-mcp`** ships a complete, working setup built on the live **Gemini 4 web transport** (`luuquangvu/Gemini-API` PR `#387` + `playwright-core` BotGuard sidecar), wrapped in a hybrid **Plan ↔ Execute** MCP architecture.

---

## Architecture (Hybrid Mix)

```mermaid
flowchart LR
    U[User in Antigravity App / IDE / T3 Code] --> H[Hydrogen Executor\nNative file edits, terminal, tests]
    H -->|1. neon_plan| MCP[gemini-web-mcp\nLocal MCP Server]
    MCP -->|2. Tree + git status + starter files| N[Gemini Web\nGemini 4 Neon]
    N -.->|3. Autonomous neon-request\nneed_files / glob / grep / git_log / git_show / attach_files| MCP
    MCP -.->|4. Folder-jailed reads +\nAuto-attached large files + Symbol Outline| N
    N -->|5. Concrete Step-by-Step Plan| H
    H -->|6. Execute & test natively| WS[(Local Workspace)]
    H -->|7. neon_followup + git diff| MCP --> N
```

- **Zero loss of native tool calling:** Hydrogen performs all file edits, terminal commands, and tests using Antigravity's native tools.
- **Autonomous read-only codebase exploration:** Neon isn't blind — if it needs more context before planning, it emits a `neon-request` block (`need_files`, `attach_files`, `glob`, `grep`, `git_diff`, `git_log`, `git_show`), and `gemini-web-mcp` fulfills it automatically inside a strict **folder jail** in the same Gemini Web session.

---

## Key Features & Capabilities

- **Live Gemini 4 Series Support (`gemini-neon`, `gemini-4-hydrogen`, etc.)** via PR `#387` live web transport + `playwright-core` BotGuard sidecar + `thinking_level` (`low` / `medium` / `high`).
- **Autonomous Workspace Exploration (`neon-request` protocol):**
  - `need_files`: read files or exact line ranges (`path/to/file.py:100-220`)
  - `attach_files`: natively upload images, PDFs, or logs
  - `glob`: folder-jailed filename pattern search (respects `IGNORED_DIRS`)
  - `grep`: regex search across the workspace
  - `git_diff`, `git_log`, `git_show`: inspect uncommitted changes and commit history (with strict git ref validation against option injection)
- **Smart Auto-Attach for Large Files + Symbol Outline:**
  - Small files and explicit line ranges are inlined with line numbers.
  - Whole files larger than **12 KB** (~300 lines) are **automatically uploaded as native file attachments** to Gemini Web (no truncation, clean chat context), accompanied by a compact **symbol outline** (`def`, `class`, `function`, `interface`, `struct`, `fn`, `func` with exact line numbers).
- **Multi-Account Cookie Pool & Automatic Failover:**
  - Configure multiple Google accounts in `accounts.json`.
  - Automatic error classification (`429`/quota → 600s cooldown, auth errors → 1800s cooldown + client reset) and seamless failover to the next healthy account.
  - Per-account health metrics (`success_count`, `error_count`, `last_used_at`, cooldown state).
- **Session Persistence Across Restarts (`sessions.json`):**
  - Saves non-secret session metadata (`session_id`, `account_name`, `workspace_dir`, `model`, `turns`, `chat_metadata`) atomically — cookies are **never** written to `sessions.json`.
  - `neon_followup` transparently restores persisted sessions even if the MCP server restarts.
- **One-Step Cookie Capture (`grab_cookies.py`):**
  - No DevTools digging: opens a real Chrome/Edge window, waits for you to sign in to `gemini.google.com`, automatically extracts all required session cookies + `authuser`, saves `accounts.json`, and closes the window.
- **Strict Read-Only Security:**
  - Every file read, glob, and attachment is jailed inside `workspace_dir` (rejects `..`, absolute paths, and symlink escapes).
  - `git show` refs are strictly validated (`^[A-Za-z0-9._/~^@+-]+$` and cannot start with `-`).

---

## Exposed MCP Tools

| Tool | Purpose |
|---|---|
| `neon_plan` | Start a Gemini Web (`neon`) planning session with workspace tree, git status, initial files, and autonomous explore rounds. |
| `neon_followup` | Continue an active or persisted session (send errors, test output, or `include_git_diff=True` for code review). |
| `neon_status` | Show configured accounts (no secrets), discovered models, health metrics, active sessions, and persisted sessions. |
| `neon_reload_accounts` | Hot-reload `accounts.json` without restarting the MCP server. |
| `neon_close_session` | Close and remove a session from memory and `sessions.json`. |

---

## Quickstart Installation

### Prerequisites
- **Python 3.11+** (recommended with [`uv`](https://docs.astral.sh/uv/))
- **Node.js + npm** (for the `playwright-core` BotGuard sidecar)
- **Google Chrome** or **Microsoft Edge** installed (used once by `grab_cookies.py`)

### 1. Clone & Install Dependencies

```powershell
git clone https://github.com/Eng-MohamedHosny/gemini-web-mcp.git
cd gemini-web-mcp

# Create Python virtual environment and install dependencies
uv venv --python 3.11 .venv
uv pip install --python .venv\Scripts\python.exe mcp==2.3.0 playwright msgspec certifi loguru pydantic curl-cffi
uv pip install --python .venv\Scripts\python.exe --no-deps "git+https://github.com/luuquangvu/Gemini-API.git@feat/live-web-migration-media-tools"

# Install playwright-core for the BotGuard sidecar
npm init -y
npm install playwright-core
```

*(On macOS / Linux, replace `.venv\Scripts\python.exe` with `.venv/bin/python`.)*

### 2. Sign In & Capture Cookies (1-Step)

```powershell
.\.venv\Scripts\python.exe grab_cookies.py --name web-account-1
```

A Chrome/Edge window will open at `https://gemini.google.com/app`. Sign in normally — as soon as Gemini loads, the script captures the full cookie set, saves `accounts.json` locally, and closes the window.

To add a second Google account for automatic failover:

```powershell
.\.venv\Scripts\python.exe grab_cookies.py --name web-account-2
```

### 3. Verify Your Setup

```powershell
# Offline check (list configured accounts without network calls)
.\.venv\Scripts\python.exe verify_cookies.py --list

# Live verification against Gemini Web (tests Gemini 4 Neon)
.\.venv\Scripts\python.exe verify_cookies.py
```

Expected output:
```text
[INIT OK] web-account-1 (authuser=0) | resolved_model=gemini-neon
[CHAT OK] web-account-1 -> 'NEON_WEB_OK'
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
      "env": {
        "NODE_PATH": "H:\\Side Projects\\Tools\\gemini-web-mcp\\node_modules"
      },
      "disabled": false
    }
  }
}
```

*(Replace `H:\\Side Projects\\Tools\\gemini-web-mcp` with your actual clone path. Setting `NODE_PATH` ensures the BotGuard sidecar finds `playwright-core` regardless of which workspace Antigravity opens.)*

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

## Credits & License

- Powered by [`HanaokaYuzu/Gemini-API`](https://github.com/HanaokaYuzu/Gemini-API) and the live Gemini 4 web transport refactor by [`luuquangvu` (PR #387)](https://github.com/HanaokaYuzu/Gemini-API/pull/387).
- Built on the official [Model Context Protocol Python SDK (`mcp`)](https://github.com/modelcontextprotocol/python-sdk).
- Released under the [MIT License](LICENSE).

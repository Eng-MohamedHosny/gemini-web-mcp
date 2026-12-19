# Windows Setup Guide (Native Windows 10/11 — No WSL Required)

This guide walks through setting up `gemini-web-mcp` natively on Windows 10 or 11 with PowerShell. WSL is **not** required.

---

## Prerequisites

- **Python 3.11+** (recommended: install [`uv`](https://docs.astral.sh/uv/) for fast venvs and installs)
- **Google Chrome** (or Microsoft Edge — `BrowserBackend` tries Chrome first, then Edge)
- **HTTPS tunnel CLI** (pick one):
  - **Tailscale for Windows** *(recommended)* — gives you a stable `https://<machine>.<tailnet>.ts.net` URL via Tailscale Funnel
  - **Cloudflare Tunnel (`cloudflared.exe`)** — supports ephemeral `trycloudflare.com` quick tunnels or named tunnels

Install Tailscale or `cloudflared` via WinGet (optional convenience):

```powershell
# Recommended: Tailscale
winget install Tailscale.Tailscale

# Alternative: Cloudflare Tunnel
winget install Cloudflare.cloudflared
```

---

## 1. Clone & Install

```powershell
git clone https://github.com/Eng-MohamedHosny/gemini-web-mcp.git
cd gemini-web-mcp

# Option A: using uv (recommended)
uv venv --python 3.11 .venv
uv pip install --python .venv\Scripts\python.exe -e .

# Option B: using standard python / pip
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -e .
```

Activate the virtual environment so `gemini-web` is on your `PATH`:

```powershell
.\.venv\Scripts\Activate.ps1
gemini-web --version
```

If you don't have Google Chrome or Edge installed (or want Playwright's bundled browser as a fallback):

```powershell
playwright install chromium
```

---

## 2. Run Interactive Setup & Sign In

Run the guided setup command:

```powershell
gemini-web setup
```

This creates your config directory at `%LOCALAPPDATA%\gemini-web` (including `config.json` and an auto-generated `passphrase` file) and walks you through account/tunnel setup.

To sign in and create a persistent browser profile manually (or add a second Google account for failover):

```powershell
python grab_cookies.py --name web-account-1
```

A Chrome/Edge window opens at `https://gemini.google.com/app`. Sign in normally — as soon as Gemini finishes loading, the script saves your persistent profile in `profiles\web-account-1\`, updates `accounts.json` with `"transport": "browser"`, and closes the window.

> **Recommendation:** Use a secondary Google account for browser automation and review Google's Terms of Service before automating web sessions.

---

## 3. Configure HTTPS Ingress (Tailscale Funnel or Cloudflared)

`RemoteMCPServer` binds strictly to `127.0.0.1:8765`, so you do **not** need to open any Windows Firewall inbound ports. Expose it over HTTPS with Tailscale Funnel or `cloudflared`.

### Option A: Tailscale Funnel (Recommended)

1. Sign in to the Tailscale Windows app and make sure **MagicDNS** and **Funnel** are enabled in your Tailscale admin console.
2. Start the background funnel pointing to local port `8765`:

```powershell
tailscale funnel --bg 8765
```

3. Find your public hostname (`https://<machine>.<tailnet>.ts.net`):

```powershell
tailscale status --json | ConvertFrom-Json | Select-Object -ExpandProperty Self | Select-Object DNSName
```

*(Strip the trailing dot from `DNSName` when pasting the URL.)*

### Option B: Cloudflared (`cloudflared.exe`)

For a quick test tunnel (ephemeral URL changes each run):

```powershell
cloudflared tunnel --url http://127.0.0.1:8765
```

Copy the printed `https://<slug>.trycloudflare.com` URL. For a permanent hostname, create a Cloudflare Named Tunnel pointing to `http://127.0.0.1:8765` and run `cloudflared tunnel run <tunnel-name>`.

### Start the Server & Verify `/health`

```powershell
gemini-web server
```

In a second PowerShell window, verify both local and public health endpoints:

```powershell
Invoke-RestMethod http://127.0.0.1:8765/health
Invoke-RestMethod https://<your-host>.ts.net/health
```

Both should return `ok: True`.

---

## 4. Connect the Custom Connector in Gemini Web

1. Read your auto-generated bridge passphrase (keep it private — never commit or share it):

```powershell
Get-Content "$env:LOCALAPPDATA\gemini-web\passphrase"
```

2. Open **Gemini Web** (`https://gemini.google.com/app`) using the same Google account you signed in with above.
3. Open **Settings → Extensions / Custom Connectors** (exact label may vary by account/region) and add a new Custom Connector:
   - **Name:** `GeminiWeb` (or your configured `connector_name` in `%LOCALAPPDATA%\gemini-web\config.json`)
   - **MCP Server URL:** `https://<your-host>.ts.net/mcp` (or `https://<slug>.trycloudflare.com/mcp`)
4. When redirected to the OAuth authorization page (`/login`), paste your passphrase and click **Authorize**.
   - Tokens are stored as SHA-256 hashes in `%LOCALAPPDATA%\gemini-web\oauth_state.json`, so the connector stays authorized across server restarts (access tokens last 24h, rotating refresh tokens last 30 days).

### Note on Arabic / Non-English Gemini Web UI

If your Google account is set to Arabic or another non-English locale, you do **not** need to change your Google account language:

- `BrowserBackend` forces English UI automatically via `?hl=en` and `--lang=en-US` (`"force_english_ui": true`).
- `gemini_dom.py` also includes normalized English and Arabic fallback selectors and connector consent detection, automatically clicking:
  - English: `Allow once`, `Allow`, `Always allow`
  - Arabic: `السماح مرة واحدة`, `السماح`, `السماح دائماً` / `السماح دائما` (normalized for harakat and alef/ya variants)

---

## 5. Mark Your Account as Connector-Ready

Once the Custom Connector is linked in Gemini Web for that account, mark it so `AccountPool` routes ACP `agent`/`orchestrator` turns to it:

```powershell
gemini-web accounts mark-connector web-account-1
```

If you used a custom connector name (other than `GeminiWeb`), pass `--connector-name` (or update `connector_name` in `accounts.json`) to match the `@name` shown in Gemini Web's mention menu:

```powershell
gemini-web accounts mark-connector web-account-1 --connector-name GeminiWeb
```

---

## 6. Register in T3 Code & Run Diagnostics

Print the ready-to-paste ACP provider JSON snippet for T3 Code (and optionally Zed):

```powershell
gemini-web config t3
# Optional: print Zed agent_servers JSON snippet
gemini-web config zed
```

Paste the printed JSON snippet into your T3 Code (or Zed) provider settings. Finally, run the full environment check:

```powershell
gemini-web doctor
```

Restart T3 Code (if running) and select `gemini-web` in the agent/model picker. See [T3_CODE_GUIDE.md](T3_CODE_GUIDE.md) for model choices, modes, approval policies, and async subagent orchestration.

---

## Windows-Specific Notes

- **Config directory:** `%LOCALAPPDATA%\gemini-web` (override with `$env:GEMINI_WEB_CONFIG_DIR`).
- **Process sandboxing:** Shell commands run via `cmd.exe /c` inside a **Win32 Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) with `CREATE_NO_WINDOW`, scrubbed environment variables, and full process-tree cleanup (`TerminateJobObject` + `taskkill /F /T` fallback). Optional Docker sandboxing (`gemini-web config set sandbox_mode docker` or `$env:GEMINI_WEB_SANDBOX_MODE="docker"`) works if Docker Desktop is installed.
- **Profile locking:** Cross-process locks use non-blocking `msvcrt.locking` on `<profile>.mcp.lock` so concurrent processes fail fast instead of hanging on a busy Chrome profile.
- **Path jail:** Rejects traversal (`..`), symlinks, Windows Junctions/reparse points, and out-of-root drive/UNC paths.
- **Detected CLI paths:** `tunnel/manager.py` automatically searches `PATH`, `C:\Program Files\Tailscale\tailscale.exe`, `C:\Program Files\cloudflared\cloudflared.exe`, `C:\Program Files (x86)\cloudflared\cloudflared.exe`, WinGet links, and Scoop shims.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `tailscale` not found | Ensure Tailscale for Windows is installed and running, or restart PowerShell so `PATH` refreshes. |
| `Chrome profile '...' is already in use` | Close any other running `gemini-web` / `server.py` / `grab_cookies.py` process using that profile. |
| OAuth `/login` shows `Invalid passphrase` | Re-read `$env:LOCALAPPDATA\gemini-web\passphrase` with no extra whitespace. After 5 failed attempts, wait 15 minutes (rate limit HTTP `429`). |
| `gemini-web doctor` reports tunnel unreachable | Confirm `gemini-web server` is running on port `8765`, `tailscale funnel status` shows port `8765` exposed over HTTPS, and `public_url` in `config.json` uses `https://`. |
| Connector calls never fire | Confirm `gemini-web accounts mark-connector <name>` was run and the connector URL ends with `/mcp`. |

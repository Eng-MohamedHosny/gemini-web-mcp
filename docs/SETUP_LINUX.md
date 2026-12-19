# Linux & macOS Setup Guide

This guide covers installing and running `gemini-web-mcp` on **Linux** (Ubuntu/Debian/Fedora/Arch) and **macOS**, including optional `bubblewrap` and Docker sandboxing and a `systemd` user service for background operation.

---

## Prerequisites

- **Python 3.11+** (recommended: [`uv`](https://docs.astral.sh/uv/))
- **Google Chrome** (or Playwright Chromium as fallback)
- **HTTPS tunnel CLI** (pick one):
  - **Tailscale** *(recommended)* with Funnel enabled
  - **Cloudflare Tunnel (`cloudflared`)**
- **Optional (Linux):** [`bubblewrap`](https://github.com/containers/bubblewrap) (`bwrap`) for kernel-namespace shell sandboxing
- **Optional (Linux & macOS):** **Docker** if you want Docker sandboxing (`sandbox_mode="docker"`)

---

## 1. Install System Packages (Optional)

### Linux — `bubblewrap`

In `native` sandbox mode on Linux, `gemini_web/security/sandbox.py` automatically probes `bwrap` and enables read-only `/` mounts, workspace-only write binds, fresh `/tmp`, PID namespace isolation, `--die-with-parent`, and `--unshare-net` (unless `allow_network: true`). Without `bwrap`, shell commands still run in an isolated process group with full tree cleanup on cancel/timeout.

```bash
# Debian / Ubuntu
sudo apt update && sudo apt install -y bubblewrap

# Fedora
sudo dnf install -y bubblewrap

# Arch Linux
sudo pacman -S bubblewrap
```

Verify `bwrap` works (note: Ubuntu 24.04+ restricts unprivileged user namespaces by default under AppArmor — see [Troubleshooting](#troubleshooting)):

```bash
bwrap --ro-bind / / --dev /dev --proc /proc --unshare-pid --die-with-parent -- true && echo "bwrap OK"
```

### Tunnel CLI

```bash
# Tailscale (Linux)
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up

# Tailscale (macOS)
brew install --cask tailscale

# Alternative: cloudflared
# Linux (Debian/Ubuntu): see https://pkg.cloudflare.com/
# macOS:
brew install cloudflared
```

---

## 2. Clone & Install `gemini-web-mcp`

```bash
git clone https://github.com/Eng-MohamedHosny/gemini-web-mcp.git
cd gemini-web-mcp

# Option A: uv (recommended)
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e .

# Option B: standard venv + pip
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e .
```

Activate `.venv` and check the CLI:

```bash
source .venv/bin/activate
gemini-web --version
```

If Google Chrome is not installed locally, install Playwright's Chromium:

```bash
playwright install chromium
```

---

## 3. Initial Setup & Browser Sign-In

```bash
gemini-web setup
```

Config directories created automatically (override with `GEMINI_WEB_CONFIG_DIR`):
- **Linux:** `${XDG_CONFIG_HOME:-~/.config}/gemini-web`
- **macOS:** `~/Library/Application Support/gemini-web`

Sign in to Gemini Web to create a persistent profile (if not already done during `setup`):

```bash
python grab_cookies.py --name web-account-1
```

> **Recommendation:** Use a secondary Google account for browser automation and review Google's Terms of Service before automating web sessions.

---

## 4. Configure HTTPS Tunnel (Tailscale Funnel or Cloudflared)

The Remote MCP server binds strictly to `127.0.0.1:8765`. Expose it over HTTPS:

### Option A: Tailscale Funnel (Recommended)

Ensure MagicDNS and Funnel are enabled in your Tailscale admin console, then run:

```bash
tailscale funnel --bg 8765
tailscale status --json | python3 -c "import json,sys; print('https://' + json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))"
```

*(On macOS with the Tailscale app bundle, `gemini_web/tunnel/manager.py` also automatically checks `/Applications/Tailscale.app/Contents/MacOS/Tailscale`.)*

### Option B: Cloudflared

```bash
# Quick ephemeral tunnel (URL changes every run)
cloudflared tunnel --url http://127.0.0.1:8765

# Or run a configured named tunnel
cloudflared tunnel run <tunnel-name>
```

---

## 5. Run the Server & Connect Gemini Web

Start the Remote MCP server:

```bash
gemini-web server
```

To force **Docker sandboxing** (isolates every `run_command` inside `docker run --rm -i --network=none` with only the workspace mounted at `/workspace`; default image `python:3.12-slim`, overridable via `GEMINI_WEB_DOCKER_IMAGE`), set `sandbox_mode` in config or via env var before starting the server:

```bash
gemini-web config set sandbox_mode docker
gemini-web server

# Or per-run via environment variable:
GEMINI_WEB_SANDBOX_MODE=docker gemini-web server
```

Verify health:

```bash
curl -s http://127.0.0.1:8765/health
curl -s https://<your-host>.ts.net/health
```

Read your auto-generated OAuth passphrase:

```bash
# Linux
cat "${XDG_CONFIG_HOME:-$HOME/.config}/gemini-web/passphrase"

# macOS
cat "$HOME/Library/Application Support/gemini-web/passphrase"
```

In **Gemini Web** (`https://gemini.google.com/app`), add a **Custom Connector**:
- **Name:** `GeminiWeb` (must match `connector_name` in `config.json`)
- **URL:** `https://<your-host>.ts.net/mcp`
- Authorize on `/login` using the passphrase above.

> **Arabic / non-English UI:** Works automatically — `BrowserBackend` appends `?hl=en` (`force_english_ui: true`) and `gemini_dom.py` detects and auto-clicks both English (`Allow once` / `Allow` / `Always allow`) and Arabic (`السماح مرة واحدة` / `السماح` / `السماح دائماً`) connector prompts.

Mark the account as connector-ready:

```bash
gemini-web accounts mark-connector web-account-1
```

---

## 6. Register in T3 Code / Zed & Run `doctor`

```bash
# Print T3 Code ACP provider JSON snippet to paste into T3 Code settings
gemini-web config t3
# Optional: print Zed agent_servers JSON snippet
gemini-web config zed

# Verify end-to-end health (accounts, tunnel, OAuth, sandbox, CLI)
gemini-web doctor
```

---

## 7. Optional: `systemd` User Service (Linux)

Run `gemini-web server` automatically in the background as a user service. Adjust `ExecStart` and `WorkingDirectory` to match your clone path (set `GEMINI_WEB_SANDBOX_MODE=docker` in `Environment=` if desired):

Create `~/.config/systemd/user/gemini-web.service`:

```ini
[Unit]
Description=gemini-web-mcp Remote MCP Server
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/YOUR_USER/gemini-web-mcp
ExecStart=/home/YOUR_USER/gemini-web-mcp/.venv/bin/gemini-web server
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1
# Optional: override config directory or Docker sandbox image
# Environment=GEMINI_WEB_CONFIG_DIR=/home/YOUR_USER/.config/gemini-web
# Environment=GEMINI_WEB_DOCKER_IMAGE=python:3.12-slim

[Install]
WantedBy=default.target
```

Enable, start, and inspect logs:

```bash
systemctl --user daemon-reload
systemctl --user enable --now gemini-web.service
systemctl --user status gemini-web.service
journalctl --user -u gemini-web.service -f

# Optional: keep the user service running after logout
loginctl enable-linger "$USER"
```

---

## macOS Notes

- Config & state live in `~/Library/Application Support/gemini-web`.
- Native sandboxing uses isolated POSIX process groups (`SIGTERM` → grace → `SIGKILL` via `os.killpg`). For filesystem/network isolation of shell commands on macOS, enable Docker sandboxing with `gemini-web config set sandbox_mode docker` (requires Docker Desktop or Colima).
- Cross-process Chrome profile locks use `fcntl.flock` on `<profile>.mcp.lock`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `bwrap: loopback: Failed RTM_NEWADDR` or permission denied on Ubuntu 24.04+ | Unprivileged user namespaces may be restricted by AppArmor; either install/configure a local `bwrap` AppArmor profile per your distro docs, let `sandbox.py` fall back to `process-group`, or enable `gemini-web config set sandbox_mode docker`. |
| `docker binary was not found on PATH` | Install Docker or switch back to native sandboxing with `gemini-web config set sandbox_mode native`. |
| `tailscale funnel` fails on Linux | Run `sudo tailscale up` and ensure Funnel is enabled in your tailnet ACLs (`nodeAttrs: funnel`). Run `sudo tailscale set --operator=$USER` to manage Funnel without `sudo`. |
| Chrome fails to launch on headless Linux | Ensure system shared libs are installed (`playwright install-deps chromium`) and Chrome uses `--headless=new`. |
| `gemini-web doctor` reports invalid/expired tunnel | Check `systemctl --user status gemini-web` (or running terminal), `tailscale funnel status`, and verify `public_url` uses `https://`. |

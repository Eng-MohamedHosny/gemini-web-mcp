"""Unified cross-platform CLI for gemini-web (ACP agent, MCP servers, setup, doctor)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import ipaddress
import json
import logging
import os
import shutil
import stat
import sys
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO
from urllib.parse import urlsplit

from gemini_web import __version__
from gemini_web.config import (
    AVAILABLE_ACP_MODELS,
    AppConfig,
    _atomic_write_text,
    _parse_bool_env,
    ensure_passphrase,
    get_bridge_file,
    get_config_dir,
    load_config,
    save_config,
)

logger = logging.getLogger(__name__)

StatusLevel = Literal["ok", "warn", "fail"]

_APPROVAL_CHOICES: tuple[str, ...] = ("ask-writes", "ask-shell", "auto")
_MODE_CHOICES: tuple[str, ...] = ("agent", "orchestrator", "readonly")
_TUNNEL_CHOICES: tuple[str, ...] = ("tailscale", "cloudflared", "none")

_CHROME_WINDOWS_PATHS: tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
_CHROME_MACOS_PATHS: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
_CHROME_CANDIDATE_NAMES: tuple[str, ...] = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
)


@dataclass
class CheckItem:
    """Single structured diagnostic result emitted by `gemini-web doctor`."""

    name: str
    status: StatusLevel
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


def _is_loopback_ip(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _format_host_for_url(host: str) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _normalize_base_url(url: str) -> str:
    """Strip trailing slashes and a trailing `/mcp` suffix from a base URL."""
    cleaned = url.strip().rstrip("/")
    if cleaned.lower().endswith("/mcp"):
        cleaned = cleaned[:-4].rstrip("/")
    return cleaned


def _validate_http_url(url: str) -> str:
    cleaned = _normalize_base_url(url)
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid URL (expected http:// or https://): {url!r}")
    return cleaned


def _read_discovery_target(path: Path) -> tuple[str, int, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid discovery file format: {path}")
    host = data.get("host")
    port = data.get("port")
    secret = data.get("secret")
    if (
        not isinstance(host, str)
        or not isinstance(port, int)
        or isinstance(port, bool)
        or not (1 <= port <= 65535)
        or not isinstance(secret, str)
        or not secret
    ):
        raise ValueError(f"Discovery file missing valid host/port/secret: {path}")
    return host, port, secret


class LazyBridgeClient:
    """Auto-connecting, auto-reconnecting proxy for ControlBridgeClient.

    Allows `gemini-web server` to start before `gemini-web acp` and seamlessly
    reconnect whenever `bridge.json` appears or rotates (e.g., ACP restart).
    """

    def __init__(self, discovery_path: Path | None = None) -> None:
        self.discovery_path: Path = (
            Path(discovery_path) if discovery_path is not None else get_bridge_file()
        )
        self._client: Any | None = None
        self._target: tuple[str, int, str] | None = None
        self._connect_lock = asyncio.Lock()
        self._fallback_cancel_events: weakref.WeakValueDictionary[str, asyncio.Event] = (
            weakref.WeakValueDictionary()
        )

    @property
    def is_connected(self) -> bool:
        return self._client is not None and bool(self._client.is_connected)

    async def _drop_client(self, expected: Any | None = None) -> None:
        client = self._client
        if expected is not None and client is not expected:
            return
        self._client = None
        self._target = None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

    async def _ensure_client(self) -> Any:
        from gemini_web.control_bridge import ControlBridgeClient

        if not self.discovery_path.is_file():
            async with self._connect_lock:
                await self._drop_client()
            raise ConnectionError(
                f"control bridge unavailable: discovery file not found at {self.discovery_path}"
            )

        try:
            target = _read_discovery_target(self.discovery_path)
        except FileNotFoundError as exc:
            async with self._connect_lock:
                await self._drop_client()
            raise ConnectionError(f"control bridge unavailable: {exc}") from exc
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise ConnectionError(f"control bridge unavailable: {exc}") from exc

        client = self._client
        if client is not None and client.is_connected and self._target == target:
            return client

        async with self._connect_lock:
            if not self.discovery_path.is_file():
                await self._drop_client()
                raise ConnectionError(
                    f"control bridge unavailable: discovery file not found at {self.discovery_path}"
                )
            try:
                target = _read_discovery_target(self.discovery_path)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                await self._drop_client()
                raise ConnectionError(f"control bridge unavailable: {exc}") from exc

            if self._client is not None and self._client.is_connected and self._target == target:
                return self._client

            await self._drop_client()
            new_client = ControlBridgeClient()
            new_client._discovery_path = self.discovery_path
            host, port, secret = target
            try:
                await new_client.connect(host, port, secret)
            except Exception as exc:
                with contextlib.suppress(Exception):
                    await new_client.close()
                raise ConnectionError(
                    f"control bridge unavailable: {type(exc).__name__}: {exc}"
                ) from exc

            self._client = new_client
            self._target = target
            return new_client

    async def close(self) -> None:
        async with self._connect_lock:
            await self._drop_client()

    def get_cancel_event(self, run_token: str) -> asyncio.Event:
        client = self._client
        if client is not None and client.is_connected:
            return client.get_cancel_event(run_token)
        ev = self._fallback_cancel_events.get(run_token)
        if ev is None:
            ev = asyncio.Event()
            self._fallback_cancel_events[run_token] = ev
        return ev

    async def validate_run(self, run_token: str) -> dict[str, Any]:
        last_exc: Exception | None = None
        for _attempt in range(2):
            try:
                client = await self._ensure_client()
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            try:
                return await client.validate_run(run_token)
            except (ConnectionError, OSError) as exc:
                last_exc = exc
                async with self._connect_lock:
                    await self._drop_client(expected=client)
        return {"ok": False, "error": f"control bridge unavailable: {last_exc}"}

    async def emit_event(self, run_token: str, event: dict[str, Any]) -> None:
        for _attempt in range(2):
            try:
                client = await self._ensure_client()
            except Exception as exc:
                logger.debug("Skipping emit_event (%s)", exc)
                return
            try:
                await client.emit_event(run_token, event)
                return
            except (ConnectionError, OSError) as exc:
                logger.debug("emit_event dropped (%s); reconnecting", exc)
                async with self._connect_lock:
                    await self._drop_client(expected=client)

    async def request_permission(
        self,
        run_token: str,
        *,
        tool_call_id: str,
        tool_name: str,
        title: str,
        args: dict[str, Any],
        kind: str,
        timeout: float = 120.0,
    ) -> tuple[bool, str]:
        try:
            client = await self._ensure_client()
        except Exception as exc:
            return False, str(exc)
        try:
            return await client.request_permission(
                run_token,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                title=title,
                args=args,
                kind=kind,
                timeout=timeout,
            )
        except (ConnectionError, OSError) as exc:
            async with self._connect_lock:
                await self._drop_client(expected=client)
            return False, f"control bridge unavailable: {exc}"

    async def call_t3_tool(
        self,
        run_token: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        try:
            client = await self._ensure_client()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        try:
            return await client.call_t3_tool(
                run_token,
                tool_name,
                arguments,
                timeout=timeout,
            )
        except (ConnectionError, OSError) as exc:
            async with self._connect_lock:
                await self._drop_client(expected=client)
            return {"ok": False, "error": f"control bridge unavailable: {exc}"}


class TerminalSink:
    """Interactive terminal TurnSink for `gemini-web ask`.

    Implements `gemini_web.acp.runner.TurnSink`: streams progress and tool
    activity to stderr, prompts on stdin for permission requests (auto-denying
    when stdin is not a TTY), and writes the final answer to stdout.
    """

    def __init__(
        self,
        *,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        stdin: TextIO | None = None,
    ) -> None:
        self.stdout: TextIO = sys.stdout if stdout is None else stdout
        self.stderr: TextIO = sys.stderr if stderr is None else stderr
        self.stdin: TextIO = sys.stdin if stdin is None else stdin
        self.wrote_text: bool = False
        self.had_error: bool = False
        self.error_message: str | None = None
        self.chat_url: str | None = None
        self.meta: dict[str, Any] = {}
        self._ended_with_newline: bool = True

    def _write_err(self, line: str) -> None:
        self.stderr.write(line if line.endswith("\n") else f"{line}\n")
        self.stderr.flush()

    async def progress(self, text: str) -> None:
        if text and text.strip():
            self._write_err(f"[progress] {text.strip()}")

    async def tool_start(self, rec: dict[str, Any]) -> None:
        label = str(rec.get("title") or rec.get("tool") or rec.get("tool_name") or "tool")
        self._write_err(f"[tool] -> {label}")

    async def tool_end(self, rec: dict[str, Any]) -> None:
        tool_name = str(rec.get("tool") or rec.get("tool_name") or "tool")
        status = "ok" if bool(rec.get("ok", False)) else "error"
        preview = str(rec.get("preview") or "")
        snippet = " ".join(preview.split())
        if len(snippet) > 120:
            snippet = snippet[:117] + "..."
        suffix = f" {snippet}" if snippet else ""
        self._write_err(f"[tool] <- {tool_name} [{status}]{suffix}")

    async def request_permission(self, req: dict[str, Any]) -> tuple[bool, str]:
        tool_name = str(req.get("tool_name") or req.get("tool") or "tool")
        title = str(req.get("title") or tool_name)
        kind = str(req.get("kind") or "action")
        args = req.get("args")

        if not self.stdin.isatty():
            self._write_err(f"[permission] Auto-denied {title} (non-interactive stdin)")
            return False, "non_interactive_stdin"

        self._write_err(f"[permission] Allow {title} ({kind})?")
        if isinstance(args, dict) and args:
            summary = json.dumps(args, ensure_ascii=False)
            if len(summary) > 240:
                summary = summary[:237] + "..."
            self._write_err(f"[permission] args: {summary}")
        self.stderr.write("[permission] Approve? [y/N]: ")
        self.stderr.flush()

        try:
            answer = await asyncio.to_thread(self.stdin.readline)
        except (EOFError, KeyboardInterrupt):
            self._write_err("[permission] Denied (interrupted)")
            return False, "user_denied"

        if answer.strip().lower() in {"y", "yes"}:
            return True, "user_approved"
        return False, "user_denied"

    async def answer(self, text: str, chat_url: str | None, meta: dict[str, Any]) -> None:
        self.chat_url = chat_url
        self.meta = dict(meta) if isinstance(meta, dict) else {}
        if not text:
            return
        self.stdout.write(text)
        self.wrote_text = True
        self._ended_with_newline = text.endswith("\n")
        if not self._ended_with_newline:
            self.stdout.write("\n")
            self._ended_with_newline = True
        self.stdout.flush()

    async def failed(self, error: str) -> None:
        self.had_error = True
        self.error_message = error
        self._write_err(f"Error: {error}")


def _detect_chrome_binary() -> str | None:
    for name in _CHROME_CANDIDATE_NAMES:
        found = shutil.which(name)
        if found:
            return found

    candidates: tuple[str, ...] = ()
    if sys.platform == "win32" or os.name == "nt":
        extra = list(_CHROME_WINDOWS_PATHS)
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            extra.append(
                str(Path(local_app_data) / "Google" / "Chrome" / "Application" / "chrome.exe")
            )
        candidates = tuple(extra)
    elif sys.platform == "darwin":
        candidates = _CHROME_MACOS_PATHS

    for path_str in candidates:
        if os.path.isfile(path_str):
            return path_str
    return None


def _detect_playwright_and_chrome() -> tuple[bool, str | None]:
    has_playwright = importlib.util.find_spec("playwright") is not None
    chrome_path = _detect_chrome_binary()
    return has_playwright, chrome_path


def _load_accounts_raw(accounts_path: Path) -> dict[str, Any]:
    if not accounts_path.is_file():
        raise FileNotFoundError(f"Accounts file not found: {accounts_path}")
    try:
        raw = json.loads(accounts_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in accounts file {accounts_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Accounts file {accounts_path} must contain a JSON object")
    accounts = raw.get("accounts")
    if not isinstance(accounts, list):
        raise ValueError(f"Accounts file {accounts_path} must contain an 'accounts' array")
    return raw


def _resolve_account_transport(item: dict[str, Any], accounts_path: Path) -> str:
    explicit = item.get("transport")
    if explicit in ("browser", "api"):
        return str(explicit)
    name = str(item.get("name") or "")
    raw_profile = item.get("profile_dir")
    if raw_profile:
        profile_dir = Path(str(raw_profile))
        if not profile_dir.is_absolute():
            profile_dir = accounts_path.parent / profile_dir
        if profile_dir.is_dir():
            return "browser"
    if name and (accounts_path.parent / "profiles" / name).is_dir():
        return "browser"
    return "api"


def load_accounts_summary(accounts_path: Path) -> list[dict[str, Any]]:
    """Load non-secret account metadata from accounts.json (strips all cookies/credentials)."""
    raw = _load_accounts_raw(accounts_path)
    summaries: list[dict[str, Any]] = []
    for idx, item in enumerate(raw["accounts"]):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or f"account-{idx + 1}")
        connector_name_raw = item.get("connector_name")
        connector_name = (
            str(connector_name_raw).strip() or None
            if connector_name_raw is not None
            else None
        )
        summaries.append(
            {
                "name": name,
                "transport": _resolve_account_transport(item, accounts_path),
                "enabled": bool(item.get("enabled", True)),
                "connector_ready": bool(item.get("connector_ready", False)),
                "connector_name": connector_name,
            }
        )
    return summaries


def mark_account_connector(
    accounts_path: Path,
    name: str,
    *,
    enabled: bool = True,
    connector_name: str | None = None,
) -> dict[str, Any]:
    """Atomically update connector_ready (and optional connector_name) for an account."""
    raw = _load_accounts_raw(accounts_path)
    target_item: dict[str, Any] | None = None
    for item in raw["accounts"]:
        if isinstance(item, dict) and str(item.get("name") or "") == name:
            target_item = item
            break

    if target_item is None:
        raise LookupError(f"Account {name!r} not found in {accounts_path}")

    target_item["connector_ready"] = bool(enabled)
    if connector_name is not None:
        target_item["connector_name"] = connector_name.strip()

    payload = json.dumps(raw, indent=2) + "\n"
    _atomic_write_text(accounts_path, payload, mode=0o600)

    resolved_connector_name = target_item.get("connector_name")
    return {
        "name": name,
        "enabled": bool(target_item.get("enabled", True)),
        "connector_ready": bool(target_item.get("connector_ready", False)),
        "connector_name": (
            str(resolved_connector_name).strip() or None
            if resolved_connector_name is not None
            else None
        ),
    }


def _coerce_config_value(key: str, raw_value: str) -> Any:
    field_info = AppConfig.model_fields[key]
    default = field_info.default
    if isinstance(default, bool) or field_info.annotation is bool:
        return _parse_bool_env(key, raw_value)
    if isinstance(default, int) or field_info.annotation is int:
        stripped = raw_value.strip()
        try:
            return int(stripped)
        except ValueError as exc:
            raise ValueError(f"Invalid integer value for {key}: {raw_value!r}") from exc
    return raw_value.strip()


def resolve_cli_command() -> tuple[str, list[str]]:
    """Resolve the executable and base args needed to invoke `gemini-web acp`."""
    exe = shutil.which("gemini-web")
    if exe:
        return exe, ["acp"]
    return sys.executable, ["-m", "gemini_web.cli", "acp"]


def build_t3_config_snippet() -> dict[str, Any]:
    """Return a ready-to-paste JSON snippet for registering gemini-web in T3 Code."""
    command, args = resolve_cli_command()
    return {
        "id": "gemini-web",
        "name": "Gemini Web (Neon)",
        "command": command,
        "args": args,
        "env": {},
    }


def build_zed_config_snippet() -> dict[str, Any]:
    """Return a ready-to-paste JSON snippet for Zed `agent_servers`."""
    command, args = resolve_cli_command()
    return {
        "agent_servers": {
            "Gemini Web (Neon)": {
                "command": command,
                "args": args,
            }
        }
    }


async def _run_doctor_async(cfg: AppConfig, *, live: bool = False) -> list[CheckItem]:
    from gemini_web.security import sandbox as sandbox_mod
    from gemini_web.tunnel import health as tunnel_health
    from gemini_web.tunnel import manager as tunnel_manager

    checks: list[CheckItem] = []

    # 1. config
    cfg_path = get_config_dir() / "config.json"
    cfg_state = "loaded" if cfg_path.is_file() else "defaults (no config.json yet)"
    checks.append(
        CheckItem(
            name="config",
            status="ok",
            detail=(
                f"{cfg_path} [{cfg_state}] "
                f"(port={cfg.port}, model={cfg.default_model}, mode={cfg.default_mode}, "
                f"approval={cfg.approval_policy}, tunnel={cfg.tunnel_provider}, "
                f"sandbox={cfg.sandbox_mode})"
            ),
        )
    )

    # 2. accounts (never print cookies or secrets)
    accounts_path = cfg.resolved_accounts_path()
    try:
        summaries = load_accounts_summary(accounts_path)
    except FileNotFoundError:
        has_env_cookie = bool(os.environ.get("GEMINI_WEB_COOKIE", "").strip())
        if has_env_cookie:
            checks.append(
                CheckItem(
                    name="accounts",
                    status="warn",
                    detail=(
                        f"{accounts_path} missing; GEMINI_WEB_COOKIE env var is set "
                        "(connector_ready=0)"
                    ),
                )
            )
        else:
            checks.append(
                CheckItem(
                    name="accounts",
                    status="fail",
                    detail=f"{accounts_path} not found",
                )
            )
    except ValueError as exc:
        checks.append(CheckItem(name="accounts", status="fail", detail=str(exc)))
    else:
        enabled_items = [a for a in summaries if a["enabled"]]
        ready_items = [a for a in enabled_items if a["connector_ready"]]
        if not enabled_items:
            status: StatusLevel = "fail"
        elif not ready_items:
            status = "warn"
        else:
            status = "ok"
        checks.append(
            CheckItem(
                name="accounts",
                status=status,
                detail=(
                    f"{accounts_path}: {len(enabled_items)} enabled / {len(summaries)} total, "
                    f"{len(ready_items)} connector_ready"
                ),
            )
        )

    # 3. playwright
    has_pw, chrome_path = _detect_playwright_and_chrome()
    if has_pw and chrome_path:
        checks.append(
            CheckItem(
                name="playwright",
                status="ok",
                detail=f"playwright installed; browser found at {chrome_path}",
            )
        )
    elif has_pw:
        checks.append(
            CheckItem(
                name="playwright",
                status="warn",
                detail="playwright installed; system Chrome/Chromium not detected on standard paths",
            )
        )
    else:
        detail = "playwright is not installed"
        if chrome_path:
            detail += f" (browser found at {chrome_path})"
        checks.append(CheckItem(name="playwright", status="fail", detail=detail))

    # 4. tunnel
    tunnels = tunnel_manager.detect_available_tunnels()
    configured = cfg.tunnel_provider
    if configured == "none":
        found_names = [k for k, info in tunnels.items() if info.available]
        extra = f"; detected: {', '.join(found_names)}" if found_names else ""
        checks.append(
            CheckItem(
                name="tunnel",
                status="ok",
                detail=f"tunnel_provider=none (disabled){extra}",
            )
        )
    else:
        info = tunnels.get(configured)
        if info is not None and info.available:
            detail = f"{configured} available"
            if info.version:
                detail += f" ({info.version})"
            if info.binary_path:
                detail += f" at {info.binary_path}"
            if configured == "tailscale":
                dns_name: str | None = None
                with contextlib.suppress(Exception):
                    ts = tunnel_manager.TailscaleTunnel(binary_path=info.binary_path)
                    dns_name = ts.get_dns_name()
                if dns_name:
                    detail += f"; dns={dns_name}"
            checks.append(CheckItem(name="tunnel", status="ok", detail=detail))
        else:
            note = info.notes if info is not None else "provider not detected"
            checks.append(
                CheckItem(
                    name="tunnel",
                    status="warn",
                    detail=f"{configured} unavailable: {note}",
                )
            )

    # 5. sandbox
    docker_bin = shutil.which("docker")
    docker_note = f"docker={docker_bin}" if docker_bin else "docker=missing"
    if os.name == "nt" or sys.platform == "win32":
        native_desc = "Windows Job Object"
        native_status: StatusLevel = "ok"
    elif sys.platform.startswith("linux"):
        if sandbox_mod._probe_bwrap():
            native_desc = "bwrap"
            native_status = "ok"
        else:
            native_desc = "process-group fallback (bwrap unavailable)"
            native_status = "warn"
    elif sys.platform == "darwin":
        native_desc = "process-group (macOS)"
        native_status = "ok"
    else:
        native_desc = "process-group"
        native_status = "warn"

    if cfg.sandbox_mode == "docker":
        if docker_bin:
            sb_status: StatusLevel = "ok"
            sb_detail = f"mode=docker ({docker_note}; native={native_desc})"
        else:
            sb_status = "fail"
            sb_detail = f"mode=docker requested but docker binary not found (native={native_desc})"
    elif cfg.sandbox_mode == "none":
        sb_status = "warn"
        sb_detail = f"mode=none (sandboxing disabled; native={native_desc}, {docker_note})"
    else:
        sb_status = native_status
        sb_detail = f"mode=native ({native_desc}; {docker_note})"
    checks.append(CheckItem(name="sandbox", status=sb_status, detail=sb_detail))

    # 6. passphrase_oauth
    pw_path = cfg.resolved_passphrase_path()
    oauth_path = cfg.resolved_oauth_state_path()
    env_pw_set = bool(os.environ.get("GEMINI_WEB_PASSPHRASE", "").strip())
    pw_issues: list[str] = []
    if env_pw_set:
        pw_desc = "passphrase=env(GEMINI_WEB_PASSPHRASE)"
    elif pw_path.is_file():
        pw_desc = f"passphrase={pw_path}"
        if os.name != "nt":
            try:
                mode = stat.S_IMODE(pw_path.stat().st_mode)
                if mode & 0o077:
                    pw_issues.append(f"loose permissions {oct(mode)} on {pw_path}")
            except OSError:
                pass
    else:
        pw_desc = f"passphrase=missing({pw_path})"
        pw_issues.append("passphrase file not created yet (run `gemini-web setup`)")

    oauth_desc = f"oauth_state={oauth_path}" + (" [present]" if oauth_path.is_file() else " [missing]")
    checks.append(
        CheckItem(
            name="passphrase_oauth",
            status="warn" if pw_issues else "ok",
            detail=f"{pw_desc}; {oauth_desc}" + (f" ({'; '.join(pw_issues)})" if pw_issues else ""),
        )
    )

    # 7. local_health
    if 1 <= cfg.port <= 65535:
        local_res = await tunnel_health.check_local_health(cfg.port, timeout=2.0)
        if local_res.ok:
            version = (local_res.payload or {}).get("version", "")
            ver_suffix = f" version={version}" if version else ""
            checks.append(
                CheckItem(
                    name="local_health",
                    status="ok",
                    detail=(
                        f"{local_res.url} HTTP {local_res.status_code} "
                        f"({local_res.latency_ms}ms){ver_suffix}"
                    ),
                )
            )
        else:
            checks.append(
                CheckItem(
                    name="local_health",
                    status="warn",
                    detail=f"{local_res.url} not reachable ({local_res.error or 'server not running'})",
                )
            )
    else:
        checks.append(
            CheckItem(
                name="local_health",
                status="warn",
                detail=f"skipped (port={cfg.port})",
            )
        )

    # 8. public_health
    if cfg.public_url.strip():
        pub_res = await tunnel_health.check_public_health(cfg.public_url, timeout=5.0)
        if pub_res.ok:
            checks.append(
                CheckItem(
                    name="public_health",
                    status="ok",
                    detail=(
                        f"{pub_res.url} HTTP {pub_res.status_code} ({pub_res.latency_ms}ms)"
                    ),
                )
            )
        else:
            checks.append(
                CheckItem(
                    name="public_health",
                    status="fail",
                    detail=f"{pub_res.url} failed ({pub_res.error or 'unhealthy'})",
                )
            )
    else:
        suffix = " (--live requested)" if live else ""
        checks.append(
            CheckItem(
                name="public_health",
                status="warn",
                detail=f"public_url is not configured{suffix}",
            )
        )

    return checks


def run_doctor(cfg: AppConfig, *, live: bool = False) -> list[CheckItem]:
    """Run all diagnostic checks synchronously and return structured CheckItem results."""
    return asyncio.run(_run_doctor_async(cfg, live=live))


def _prompt_with_default(label: str, default: str) -> str:
    try:
        raw = input(f"{label} [{default}]: ")
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    cleaned = raw.strip()
    return cleaned if cleaned else default


def _prompt_choice(label: str, choices: tuple[str, ...], default: str) -> str:
    joined = "/".join(choices)
    while True:
        answer = _prompt_with_default(f"{label} ({joined})", default).lower()
        if answer in choices:
            return answer
        print(f"Please enter one of: {joined}")


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _cmd_acp(args: argparse.Namespace) -> int:
    cfg = load_config()
    from gemini_web.acp.server import serve as serve_acp

    try:
        asyncio.run(
            serve_acp(
                cfg,
                approval_policy=args.approval,
                default_mode=args.mode,
                local_only=bool(args.local_only),
            )
        )
    except KeyboardInterrupt:
        return 0
    return 0


def _cmd_mcp(_args: argparse.Namespace) -> int:
    from gemini_web.local_mcp.server import mcp

    try:
        mcp.run(transport="stdio")
    except KeyboardInterrupt:
        return 0
    return 0


async def _serve_remote_command(cfg: AppConfig, args: argparse.Namespace) -> int:
    from gemini_web.remote_mcp.server import serve_remote_mcp
    from gemini_web.tunnel import manager as tunnel_manager

    host = str(args.host).strip()
    if not _is_loopback_ip(host):
        print(
            f"Error: --host must be a loopback IP literal (e.g. 127.0.0.1 or ::1), got {host!r}",
            file=sys.stderr,
        )
        return 1

    effective_port = cfg.port if args.port is None else int(args.port)
    if not (0 <= effective_port <= 65535):
        print(f"Error: invalid --port {effective_port} (expected 0..65535)", file=sys.stderr)
        return 1

    use_tunnel = (not args.no_tunnel) and (cfg.tunnel_provider != "none")
    if use_tunnel and effective_port == 0:
        print("Error: --port must be 1..65535 when a tunnel is enabled", file=sys.stderr)
        return 1

    updates: dict[str, Any] = {"port": effective_port}
    if args.public_url is not None:
        raw_pub = args.public_url.strip()
        if raw_pub:
            try:
                updates["public_url"] = _validate_http_url(raw_pub)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
        else:
            updates["public_url"] = ""
    elif cfg.public_url.strip():
        try:
            updates["public_url"] = _validate_http_url(cfg.public_url)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    effective_cfg = cfg.model_copy(update=updates)
    passphrase = ensure_passphrase(effective_cfg)
    bridge_file = get_bridge_file()
    bridge = LazyBridgeClient(discovery_path=bridge_file)
    cf_tunnel: Any | None = None

    try:
        if use_tunnel:
            provider = effective_cfg.tunnel_provider
            if provider == "tailscale":
                ts = tunnel_manager.TailscaleTunnel()
                tunnel_url = ts.start(effective_port)
                if not args.public_url and not effective_cfg.public_url.strip():
                    effective_cfg = effective_cfg.model_copy(update={"public_url": tunnel_url})
            elif provider == "cloudflared":
                cf_tunnel = tunnel_manager.CloudflaredTunnel()
                named = effective_cfg.cloudflared_tunnel_name.strip()
                if named:
                    tunnel_url = await cf_tunnel.start_named(
                        named,
                        public_url=effective_cfg.public_url.strip() or None,
                    )
                    if tunnel_url and not args.public_url and not effective_cfg.public_url.strip():
                        effective_cfg = effective_cfg.model_copy(update={"public_url": tunnel_url})
                else:
                    tunnel_url = await cf_tunnel.start_quick(effective_port)
                    if not args.public_url:
                        effective_cfg = effective_cfg.model_copy(update={"public_url": tunnel_url})

        fmt_host = _format_host_for_url(host)
        local_base = f"http://{fmt_host}:{effective_port}"
        public_base = _normalize_base_url(effective_cfg.public_url)
        pw_path = effective_cfg.resolved_passphrase_path()

        print("gemini-web remote MCP server starting", flush=True)
        print(f"  Local URL:       {local_base}", flush=True)
        print(f"  Local /health:   {local_base}/health", flush=True)
        if public_base:
            print(f"  Public /mcp:     {public_base}/mcp", flush=True)
            print(f"  Public /health:  {public_base}/health", flush=True)
        else:
            print("  Public /mcp:     (not configured; local only)", flush=True)
        print(f"  Bridge file:     {bridge_file}", flush=True)
        print(f"  Passphrase file: {pw_path}", flush=True)
        if args.show_passphrase:
            print(f"  Passphrase:      {passphrase}", flush=True)
        elif os.environ.get("GEMINI_WEB_PASSPHRASE", "").strip():
            print("  Passphrase:      (set via GEMINI_WEB_PASSPHRASE env; hidden)", flush=True)
        else:
            print("  Passphrase:      (hidden; use --show-passphrase to display)", flush=True)

        await serve_remote_mcp(
            effective_cfg,
            bridge,
            host=host,
            port=effective_port,
            enable_oauth=True,
            passphrase=passphrase,
        )
    except tunnel_manager.TunnelError as exc:
        print(f"Error: tunnel failed: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if cf_tunnel is not None:
            with contextlib.suppress(Exception):
                await cf_tunnel.stop()
        await bridge.close()
    return 0


def _cmd_server(args: argparse.Namespace) -> int:
    cfg = load_config()
    try:
        return asyncio.run(_serve_remote_command(cfg, args))
    except KeyboardInterrupt:
        return 0


async def _run_ask_async(cfg: AppConfig, args: argparse.Namespace) -> int:
    from gemini_web.acp.runner import ACPRunner
    from gemini_web.acp.sessions import ACPSession, SessionStore, generate_session_id

    prompt = " ".join(args.prompt).strip()
    if not prompt:
        print("Error: prompt must not be empty", file=sys.stderr)
        return 1

    cwd = str(Path(args.cwd).expanduser().resolve()) if args.cwd else str(Path.cwd().resolve())
    store = SessionStore(cfg.resolved_sessions_path())

    session: ACPSession | None = None
    if args.continue_session:
        session = store.latest_for_cwd(cwd)
        if session is None:
            print(
                f"[session] No previous session found for {cwd}; starting a new session.",
                file=sys.stderr,
            )
        else:
            if args.model is not None:
                session.model = args.model
            if args.mode is not None:
                session.mode = args.mode
            if args.approval is not None:
                session.approval_policy = args.approval

    if session is None:
        session = ACPSession(
            session_id=generate_session_id(),
            cwd=cwd,
            model=args.model or cfg.default_model,
            mode=args.mode or cfg.default_mode,
            approval_policy=args.approval or cfg.approval_policy,
        )

    sink = TerminalSink()
    runner = ACPRunner(cfg, local_only=bool(args.local_only))
    try:
        await runner.start()
        stop_reason = await runner.run_turn(session, prompt, sink)
        if stop_reason == "cancelled":
            return 130
        if sink.had_error:
            return 1
        store.save(session)
    finally:
        with contextlib.suppress(Exception):
            await runner.aclose()
    return 0


def _load_file_config_dict(cfg_path: Path | None = None) -> dict[str, Any]:
    path = cfg_path if cfg_path is not None else (get_config_dir() / "config.json")
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid config JSON in {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"Config file {path} must contain a JSON object")
    return loaded


def _cmd_ask(args: argparse.Namespace) -> int:
    cfg = load_config()
    try:
        return asyncio.run(_run_ask_async(cfg, args))
    except KeyboardInterrupt:
        return 130


def _cmd_setup(args: argparse.Namespace) -> int:
    from gemini_web.tunnel import manager as tunnel_manager

    cfg = load_config()
    interactive = (not args.non_interactive) and sys.stdin.isatty()

    has_pw, chrome_path = _detect_playwright_and_chrome()
    tunnels = tunnel_manager.detect_available_tunnels()
    accounts_path = cfg.resolved_accounts_path()
    try:
        accounts = load_accounts_summary(accounts_path)
        accounts_error: str | None = None
    except (FileNotFoundError, ValueError) as exc:
        accounts = []
        accounts_error = str(exc)

    print("gemini-web setup")
    print(f"  Playwright: {'installed' if has_pw else 'NOT installed'}")
    print(f"  Browser:    {chrome_path or 'not detected on standard paths'}")
    for name, info in tunnels.items():
        state = f"available ({info.binary_path})" if info.available else "not found"
        print(f"  Tunnel {name}: {state}")
    if accounts_error:
        print(f"  Accounts:   {accounts_error}")
    else:
        enabled_count = sum(1 for a in accounts if a["enabled"])
        ready_count = sum(1 for a in accounts if a["enabled"] and a["connector_ready"])
        print(
            f"  Accounts:   {enabled_count} enabled / {len(accounts)} total "
            f"({ready_count} connector_ready)"
        )

    updates: dict[str, Any] = {}
    if interactive:
        default_tunnel = args.tunnel or cfg.tunnel_provider
        chosen_tunnel = (
            args.tunnel
            if args.tunnel is not None
            else _prompt_choice("Tunnel provider", _TUNNEL_CHOICES, default_tunnel)
        )
        updates["tunnel_provider"] = chosen_tunnel

        if args.public_url is not None:
            updates["public_url"] = args.public_url.strip()
        elif chosen_tunnel == "tailscale" and tunnels.get("tailscale") and tunnels["tailscale"].available:
            suggested = cfg.public_url.strip()
            if not suggested:
                with contextlib.suppress(Exception):
                    ts = tunnel_manager.TailscaleTunnel(
                        binary_path=tunnels["tailscale"].binary_path
                    )
                    dns_name = ts.get_dns_name()
                    if dns_name:
                        suggested = f"https://{dns_name}"
            updates["public_url"] = _prompt_with_default(
                "Public HTTPS URL (blank to configure later)",
                suggested,
            )
        elif chosen_tunnel == "cloudflared":
            updates["public_url"] = _prompt_with_default(
                "Public HTTPS URL for named tunnel (blank for Quick Tunnel)",
                cfg.public_url.strip(),
            )
        else:
            updates["public_url"] = _prompt_with_default(
                "Public HTTPS URL (blank for local-only)",
                cfg.public_url.strip(),
            )

        updates["connector_name"] = (
            args.connector_name
            if args.connector_name is not None
            else _prompt_with_default("Connector name", cfg.connector_name)
        )

        if args.model is not None:
            updates["default_model"] = args.model
        else:
            model_ids = ", ".join(m["modelId"] for m in AVAILABLE_ACP_MODELS)
            updates["default_model"] = _prompt_with_default(
                f"Default model ({model_ids})",
                cfg.default_model,
            )

        updates["default_mode"] = (
            args.mode
            if args.mode is not None
            else _prompt_choice("Default mode", _MODE_CHOICES, cfg.default_mode)
        )
        updates["approval_policy"] = (
            args.approval
            if args.approval is not None
            else _prompt_choice("Approval policy", _APPROVAL_CHOICES, cfg.approval_policy)
        )

        if args.port is not None:
            updates["port"] = int(args.port)
        else:
            raw_port = _prompt_with_default("Local server port", str(cfg.port))
            try:
                updates["port"] = int(raw_port)
            except ValueError:
                print(f"Error: invalid port {raw_port!r}", file=sys.stderr)
                return 1
    else:
        if args.tunnel is not None:
            updates["tunnel_provider"] = args.tunnel
        if args.public_url is not None:
            updates["public_url"] = args.public_url.strip()
        if args.connector_name is not None:
            updates["connector_name"] = args.connector_name.strip()
        if args.model is not None:
            updates["default_model"] = args.model.strip()
        if args.mode is not None:
            updates["default_mode"] = args.mode
        if args.approval is not None:
            updates["approval_policy"] = args.approval
        if args.port is not None:
            updates["port"] = int(args.port)

    if updates.get("public_url"):
        try:
            updates["public_url"] = _validate_http_url(str(updates["public_url"]))
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    try:
        merged = cfg.to_dict()
        merged.update(updates)
        new_cfg = AppConfig.from_dict(merged)
    except Exception as exc:
        print(f"Error: invalid configuration: {exc}", file=sys.stderr)
        return 1

    saved_path = save_config(new_cfg)
    ensure_passphrase(new_cfg)
    pw_path = new_cfg.resolved_passphrase_path()

    print()
    print(f"Configuration saved to: {saved_path}")
    print(f"Passphrase file:        {pw_path}")
    print()
    print("Next steps:")
    if new_cfg.public_url:
        print(f"  1. Custom Connector URL: {new_cfg.public_url}/mcp")
    else:
        print("  1. Start a tunnel or set public_url: gemini-web config set public_url https://<your-host>")
    print(f"  2. Passphrase location:  {pw_path} (paste into the connector login page)")
    print("  3. Start remote bridge:  gemini-web server")
    print("  4. Print T3 Code config: gemini-web config t3")
    print("  5. Verify environment:   gemini-web doctor")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    try:
        cfg = load_config()
    except ValueError as exc:
        checks = [CheckItem(name="config", status="fail", detail=str(exc))]
    else:
        checks = run_doctor(cfg, live=bool(args.live))

    has_fail = any(item.status == "fail" for item in checks)
    if args.json:
        payload = {
            "ok": not has_fail,
            "checks": [item.to_dict() for item in checks],
        }
        print(json.dumps(payload, indent=2))
    else:
        for item in checks:
            tag = f"[{item.status.upper()}]"
            print(f"{tag:<6} {item.name:<18} {item.detail}")
    return 1 if has_fail else 0


def _cmd_config(args: argparse.Namespace) -> int:
    action = args.config_action
    if action == "show":
        cfg = load_config()
        payload = {
            "config_file": str(get_config_dir() / "config.json"),
            "bridge_file": str(get_bridge_file()),
            "config": cfg.to_dict(),
            "resolved_paths": {
                "accounts_path": str(cfg.resolved_accounts_path()),
                "sessions_path": str(cfg.resolved_sessions_path()),
                "local_sessions_path": str(cfg.resolved_local_sessions_path()),
                "oauth_state_path": str(cfg.resolved_oauth_state_path()),
                "passphrase_path": str(cfg.resolved_passphrase_path()),
            },
        }
        print(json.dumps(payload, indent=2))
        return 0

    if action == "set":
        key = str(args.key).strip()
        if key not in AppConfig.model_fields:
            valid_keys = ", ".join(sorted(AppConfig.model_fields))
            print(
                f"Error: unknown config key {key!r}. Valid keys: {valid_keys}",
                file=sys.stderr,
            )
            return 1
        try:
            coerced = _coerce_config_value(key, args.value)
            data = _load_file_config_dict()
            data[key] = coerced
            updated = AppConfig.from_dict(data)
        except Exception as exc:
            print(f"Error: invalid value for {key!r}: {exc}", file=sys.stderr)
            return 1
        saved_path = save_config(updated)
        print(f"Updated {key} = {json.dumps(getattr(updated, key))} in {saved_path}")
        return 0

    if action == "t3":
        print(json.dumps(build_t3_config_snippet(), indent=2))
        return 0

    if action == "zed":
        print(json.dumps(build_zed_config_snippet(), indent=2))
        return 0

    print(f"Error: unknown config subcommand {action!r}", file=sys.stderr)
    return 1


def _cmd_accounts(args: argparse.Namespace) -> int:
    cfg = load_config()
    accounts_path = cfg.resolved_accounts_path()
    action = args.accounts_action

    if action == "list":
        try:
            summaries = load_accounts_summary(accounts_path)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        if args.json:
            print(
                json.dumps(
                    {"accounts_path": str(accounts_path), "accounts": summaries},
                    indent=2,
                )
            )
            return 0

        if not summaries:
            print(f"No accounts found in {accounts_path}")
            return 0

        print(f"Accounts ({accounts_path}):")
        print(f"  {'NAME':<24} {'TRANSPORT':<10} {'ENABLED':<8} {'CONNECTOR':<10} CONNECTOR_NAME")
        for item in summaries:
            print(
                f"  {item['name']:<24} {item['transport']:<10} "
                f"{str(item['enabled']).lower():<8} "
                f"{str(item['connector_ready']).lower():<10} "
                f"{item['connector_name'] or '-'}"
            )
        return 0

    if action == "mark-connector":
        try:
            updated = mark_account_connector(
                accounts_path,
                args.name,
                enabled=not args.disable,
                connector_name=args.connector_name,
            )
        except (FileNotFoundError, LookupError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        print(
            f"Updated account '{updated['name']}': "
            f"connector_ready={str(updated['connector_ready']).lower()}, "
            f"connector_name={updated['connector_name'] or '-'} "
            f"({accounts_path})"
        )
        return 0

    print(f"Error: unknown accounts subcommand {action!r}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level argparse parser for the `gemini-web` CLI."""
    parser = argparse.ArgumentParser(
        prog="gemini-web",
        description="Unified ACP coding agent, local MCP server, and remote MCP bridge for Gemini Web.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"gemini-web {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # acp
    p_acp = subparsers.add_parser("acp", help="Run the ACP stdio agent server.")
    p_acp.add_argument("--approval", choices=_APPROVAL_CHOICES, default=None)
    p_acp.add_argument("--mode", choices=_MODE_CHOICES, default=None)
    p_acp.add_argument("--local-only", action="store_true", default=False)
    p_acp.set_defaults(handler=_cmd_acp)

    # mcp
    p_mcp = subparsers.add_parser("mcp", help="Run the legacy Local MCP stdio server.")
    p_mcp.set_defaults(handler=_cmd_mcp)

    # server
    p_server = subparsers.add_parser("server", help="Run the Remote MCP bridge HTTP server.")
    p_server.add_argument("--port", type=int, default=None)
    p_server.add_argument("--public-url", default=None)
    p_server.add_argument("--no-tunnel", action="store_true", default=False)
    p_server.add_argument("--host", default="127.0.0.1")
    p_server.add_argument("--show-passphrase", action="store_true", default=False)
    p_server.set_defaults(handler=_cmd_server)

    # ask
    p_ask = subparsers.add_parser("ask", help="Run a one-shot prompt against the ACP runner.")
    p_ask.add_argument("-c", "--continue", dest="continue_session", action="store_true")
    p_ask.add_argument("-m", "--model", default=None)
    p_ask.add_argument("--mode", choices=_MODE_CHOICES, default=None)
    p_ask.add_argument("--approval", choices=_APPROVAL_CHOICES, default=None)
    p_ask.add_argument("--cwd", default=None)
    p_ask.add_argument("--local-only", action="store_true", default=False)
    p_ask.add_argument("prompt", nargs="+")
    p_ask.set_defaults(handler=_cmd_ask)

    # setup
    p_setup = subparsers.add_parser("setup", help="Run the interactive setup wizard.")
    p_setup.add_argument("--non-interactive", action="store_true", default=False)
    p_setup.add_argument("--public-url", default=None)
    p_setup.add_argument("--tunnel", choices=_TUNNEL_CHOICES, default=None)
    p_setup.add_argument("--connector-name", default=None)
    p_setup.add_argument("--model", default=None)
    p_setup.add_argument("--mode", choices=_MODE_CHOICES, default=None)
    p_setup.add_argument("--approval", choices=_APPROVAL_CHOICES, default=None)
    p_setup.add_argument("--port", type=int, default=None)
    p_setup.set_defaults(handler=_cmd_setup)

    # doctor
    p_doctor = subparsers.add_parser("doctor", help="Check installation, tunnels, and health.")
    p_doctor.add_argument("--json", action="store_true", default=False)
    p_doctor.add_argument("--live", action="store_true", default=False)
    p_doctor.set_defaults(handler=_cmd_doctor)

    # config
    p_config = subparsers.add_parser("config", help="Inspect and edit gemini-web configuration.")
    cfg_sub = p_config.add_subparsers(dest="config_action", required=True)
    cfg_sub.add_parser("show", help="Print effective configuration (no secrets).")
    p_cfg_set = cfg_sub.add_parser("set", help="Validate and save a configuration key.")
    p_cfg_set.add_argument("key")
    p_cfg_set.add_argument("value")
    cfg_sub.add_parser("t3", help="Print T3 Code ACP provider JSON snippet.")
    cfg_sub.add_parser("zed", help="Print Zed agent_servers JSON snippet.")
    p_config.set_defaults(handler=_cmd_config)

    # accounts
    p_accounts = subparsers.add_parser("accounts", help="Inspect and manage account metadata.")
    acc_sub = p_accounts.add_subparsers(dest="accounts_action", required=True)
    p_acc_list = acc_sub.add_parser("list", help="List accounts without exposing secrets.")
    p_acc_list.add_argument("--json", action="store_true", default=False)
    p_acc_mark = acc_sub.add_parser(
        "mark-connector",
        help="Toggle connector_ready for an account in accounts.json.",
    )
    p_acc_mark.add_argument("name")
    p_acc_mark.add_argument("--connector-name", default=None)
    p_acc_mark.add_argument("--disable", action="store_true", default=False)
    p_accounts.set_defaults(handler=_cmd_accounts)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the `gemini-web` CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())

"""Cross-platform tunnel manager for Tailscale Funnel and Cloudflare Tunnel."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TAILSCALE_WINDOWS_PATHS: tuple[str, ...] = (
    r"C:\Program Files\Tailscale\tailscale.exe",
)
TAILSCALE_MACOS_PATHS: tuple[str, ...] = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
)
CLOUDFLARED_WINDOWS_PATHS: tuple[str, ...] = (
    r"C:\Program Files\cloudflared\cloudflared.exe",
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
)

TRYCLOUDFLARE_URL_RE = re.compile(
    r"https://[a-z0-9-]+\.trycloudflare\.com(?=$|[^a-z0-9.-])",
    re.IGNORECASE,
)


class TunnelError(RuntimeError):
    """Raised when a tunnel provider is unavailable or fails to operate."""


@dataclass
class TunnelInfo:
    provider: str
    available: bool
    binary_path: str | None
    version: str | None
    notes: str = ""


def _windows_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def _subprocess_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": _windows_creationflags()}
    return {}


def _validate_port(port: int) -> None:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid TCP port: {port!r}")


def _find_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths:
        if os.path.isfile(candidate):
            return candidate
    return None


def _extra_tailscale_paths() -> tuple[str, ...]:
    if sys.platform == "win32":
        return TAILSCALE_WINDOWS_PATHS
    if sys.platform == "darwin":
        return TAILSCALE_MACOS_PATHS
    return ()


def _extra_cloudflared_paths() -> tuple[str, ...]:
    if sys.platform != "win32":
        return ()
    paths = list(CLOUDFLARED_WINDOWS_PATHS)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        paths.append(
            str(
                Path(local_app_data)
                / "Microsoft"
                / "WinGet"
                / "Links"
                / "cloudflared.exe"
            )
        )
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        paths.append(str(Path(user_profile) / "scoop" / "shims" / "cloudflared.exe"))
    return tuple(paths)


def _find_tailscale_binary() -> str | None:
    return _find_binary("tailscale", _extra_tailscale_paths())


def _find_cloudflared_binary() -> str | None:
    return _find_binary("cloudflared", _extra_cloudflared_paths())


def _probe_version(binary_path: str, args: list[str], *, timeout: float = 5.0) -> tuple[str | None, str]:
    try:
        proc = subprocess.run(
            [binary_path, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"Version probe failed: {exc}"

    output = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        snippet = output.splitlines()[0] if output else f"exit code {proc.returncode}"
        return None, f"Version probe failed: {snippet}"

    first_line = output.splitlines()[0].strip() if output else ""
    return (first_line or None), ""


def extract_quick_tunnel_url(text: str) -> str | None:
    """Extract a `https://<slug>.trycloudflare.com` URL from cloudflared output."""
    match = TRYCLOUDFLARE_URL_RE.search(text)
    if match is None:
        return None
    return match.group(0).lower()


def detect_available_tunnels() -> dict[str, TunnelInfo]:
    """Detect installed tunnel CLIs across Windows, Linux, and macOS."""
    result: dict[str, TunnelInfo] = {}

    ts_bin = _find_tailscale_binary()
    if ts_bin:
        version, note = _probe_version(ts_bin, ["version"])
        result["tailscale"] = TunnelInfo(
            provider="tailscale",
            available=True,
            binary_path=ts_bin,
            version=version,
            notes=note or "Primary recommended provider (Tailscale Funnel).",
        )
    else:
        result["tailscale"] = TunnelInfo(
            provider="tailscale",
            available=False,
            binary_path=None,
            version=None,
            notes="Tailscale CLI not found. Install Tailscale and enable Funnel.",
        )

    cf_bin = _find_cloudflared_binary()
    if cf_bin:
        version, note = _probe_version(cf_bin, ["--version"])
        result["cloudflared"] = TunnelInfo(
            provider="cloudflared",
            available=True,
            binary_path=cf_bin,
            version=version,
            notes=note or "Secondary provider (Cloudflare Quick or Named Tunnel).",
        )
    else:
        result["cloudflared"] = TunnelInfo(
            provider="cloudflared",
            available=False,
            binary_path=None,
            version=None,
            notes="cloudflared CLI not found. Install Cloudflare Tunnel if needed.",
        )

    return result


class TailscaleTunnel:
    """Manages HTTPS ingress via Tailscale Funnel."""

    def __init__(self, binary_path: str | None = None) -> None:
        self.binary_path: str | None = (
            binary_path if binary_path is not None else _find_tailscale_binary()
        )

    def _require_binary(self) -> str:
        if not self.binary_path:
            raise TunnelError("Tailscale CLI binary was not found on this system.")
        return self.binary_path

    def _run(
        self, args: list[str], *, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        binary = self._require_binary()
        try:
            return subprocess.run(
                [binary, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TunnelError(f"tailscale {' '.join(args)} failed: {exc}") from exc

    def get_dns_name(self) -> str | None:
        """Return `Self.DNSName` from `tailscale status --json` without trailing dot."""
        proc = self._run(["status", "--json"], timeout=10.0)
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        self_info = data.get("Self")
        if not isinstance(self_info, dict):
            return None
        dns_name = self_info.get("DNSName")
        if not isinstance(dns_name, str):
            return None
        cleaned = dns_name.strip().rstrip(".")
        return cleaned or None

    def public_url(self, dns_name: str | None = None) -> str:
        """Return the HTTPS public URL for the given or detected MagicDNS name."""
        name = dns_name if dns_name is not None else self.get_dns_name()
        if not name:
            raise TunnelError(
                "Could not determine Tailscale MagicDNS name from `tailscale status --json`."
            )
        cleaned = name.strip().rstrip(".")
        if not cleaned or any(ch.isspace() or ch == "/" for ch in cleaned):
            raise TunnelError(f"Invalid Tailscale DNS name: {name!r}")
        return f"https://{cleaned}"

    def start(self, local_port: int) -> str:
        """Expose `127.0.0.1:<local_port>` via `tailscale funnel --bg <local_port>`."""
        _validate_port(local_port)
        proc = self._run(["funnel", "--bg", str(local_port)], timeout=30.0)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise TunnelError(
                f"Failed to start Tailscale Funnel for port {local_port}: {detail}"
            )
        return self.public_url()

    def stop(self, local_port: int | None = None) -> None:
        """Disable Tailscale Funnel (single bg funnel or full reset)."""
        if local_port is not None:
            _validate_port(local_port)
            args = ["funnel", "--bg", "off"]
        else:
            args = ["funnel", "reset"]
        proc = self._run(args, timeout=15.0)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise TunnelError(
                f"Failed to stop Tailscale Funnel ({' '.join(args)}): {detail}"
            )

    def status(self) -> dict[str, Any]:
        """Return Tailscale Funnel status as structured JSON or plain text."""
        proc = self._run(["funnel", "status", "--json"], timeout=10.0)
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout)
                return {
                    "ok": True,
                    "format": "json",
                    "data": parsed,
                    "returncode": 0,
                }
            except json.JSONDecodeError:
                pass

        plain = self._run(["funnel", "status"], timeout=10.0)
        return {
            "ok": plain.returncode == 0,
            "format": "text",
            "output": (plain.stdout or plain.stderr or "").strip(),
            "returncode": plain.returncode,
        }


class CloudflaredTunnel:
    """Manages Cloudflare Named Tunnels and ephemeral Quick Tunnels."""

    def __init__(self, binary_path: str | None = None) -> None:
        self.binary_path: str | None = (
            binary_path if binary_path is not None else _find_cloudflared_binary()
        )
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[Any] | None = None
        self.public_url: str | None = None
        self.mode: str | None = None

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def _require_binary(self) -> str:
        if not self.binary_path:
            raise TunnelError("cloudflared CLI binary was not found on this system.")
        return self.binary_path

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def start_quick(self, local_port: int, *, timeout: float = 20.0) -> str:
        """Start an ephemeral Quick Tunnel and return its `trycloudflare.com` URL."""
        _validate_port(local_port)
        binary = self._require_binary()
        if self.is_running:
            raise TunnelError("Cloudflared tunnel is already running.")

        proc = await asyncio.create_subprocess_exec(
            binary,
            "tunnel",
            "--url",
            f"http://127.0.0.1:{local_port}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_kwargs(),
        )
        self._process = proc
        self.mode = "quick"
        self.public_url = None

        assert proc.stderr is not None
        deadline = time.monotonic() + timeout
        recent_lines: list[str] = []

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {timeout:.1f}s waiting for trycloudflare.com URL."
                    )
                raw_line = await asyncio.wait_for(
                    proc.stderr.readline(), timeout=remaining
                )
                if not raw_line:
                    snippet = "\n".join(recent_lines[-10:]).strip()
                    detail = f": {snippet}" if snippet else ""
                    raise TunnelError(
                        f"cloudflared exited before publishing a Quick Tunnel URL{detail}"
                    )
                text = raw_line.decode("utf-8", errors="replace").strip()
                if text:
                    recent_lines.append(text)
                    if len(recent_lines) > 20:
                        recent_lines.pop(0)
                url = extract_quick_tunnel_url(text)
                if url is not None:
                    self.public_url = url
                    self._stderr_task = asyncio.create_task(
                        self._drain_stderr(proc.stderr)
                    )
                    return url
        except TimeoutError as exc:
            snippet = "\n".join(recent_lines[-10:]).strip()
            await self.stop()
            detail = f" Last stderr: {snippet}" if snippet else ""
            raise TunnelError(
                f"Timed out after {timeout:.1f}s waiting for trycloudflare.com URL.{detail}"
            ) from exc
        except Exception:
            await self.stop()
            raise

    async def start_named(
        self,
        tunnel_name: str,
        *,
        config_path: str | Path | None = None,
        public_url: str | None = None,
        startup_grace: float = 0.5,
    ) -> str | None:
        """Start a configured Cloudflare Named Tunnel (`cloudflared tunnel run <name>`)."""
        binary = self._require_binary()
        if self.is_running:
            raise TunnelError("Cloudflared tunnel is already running.")
        name = tunnel_name.strip()
        if not name or name.startswith("-"):
            raise ValueError(f"Invalid Cloudflare tunnel name: {tunnel_name!r}")

        cmd = [binary, "tunnel"]
        if config_path is not None:
            cmd.extend(["--config", str(config_path)])
        cmd.extend(["run", name])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_kwargs(),
        )
        self._process = proc
        self.mode = "named"
        self.public_url = public_url

        if startup_grace > 0:
            try:
                await asyncio.wait_for(proc.wait(), timeout=startup_grace)
            except TimeoutError:
                pass
            else:
                stderr_bytes = b""
                if proc.stderr is not None:
                    with contextlib.suppress(Exception):
                        stderr_bytes = await proc.stderr.read()
                detail = stderr_bytes.decode("utf-8", errors="replace").strip()
                await self.stop()
                suffix = f": {detail}" if detail else ""
                raise TunnelError(
                    f"cloudflared named tunnel '{name}' exited early "
                    f"(code {proc.returncode}){suffix}"
                )

        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr))
        return public_url

    async def stop(self, *, terminate_timeout: float = 5.0) -> None:
        """Cleanly terminate the cloudflared subprocess if running."""
        proc = self._process
        stderr_task = self._stderr_task
        self._process = None
        self._stderr_task = None
        self.public_url = None
        self.mode = None

        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=terminate_timeout)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(ProcessLookupError):
                    await proc.wait()

        if stderr_task is not None:
            if not stderr_task.done():
                stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stderr_task

"""Tests for gemini_web.tunnel (detection, Tailscale, Cloudflared, health)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gemini_web.tunnel import (
    CloudflaredTunnel,
    HealthCheckResult,
    TailscaleTunnel,
    TunnelError,
    check_health,
    check_local_health,
    check_public_health,
    detect_available_tunnels,
    extract_quick_tunnel_url,
)
from gemini_web.tunnel import manager as tunnel_manager


def _completed(
    args: list[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=args, returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_detect_available_tunnels_from_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_which(name: str) -> str | None:
        return {
            "tailscale": "/usr/bin/tailscale",
            "cloudflared": "/usr/local/bin/cloudflared",
        }.get(name)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd == ["/usr/bin/tailscale", "version"]:
            return _completed(cmd, stdout="1.80.2\n  tailscale commit: abc\n")
        if cmd == ["/usr/local/bin/cloudflared", "--version"]:
            return _completed(cmd, stdout="cloudflared version 2026.1.0 (built 2026-01-15)\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(tunnel_manager.shutil, "which", fake_which)
    monkeypatch.setattr(tunnel_manager.subprocess, "run", fake_run)

    tunnels = detect_available_tunnels()
    assert set(tunnels.keys()) == {"tailscale", "cloudflared"}
    assert tunnels["tailscale"].available is True
    assert tunnels["tailscale"].binary_path == "/usr/bin/tailscale"
    assert tunnels["tailscale"].version == "1.80.2"
    assert tunnels["cloudflared"].available is True
    assert tunnels["cloudflared"].binary_path == "/usr/local/bin/cloudflared"
    assert tunnels["cloudflared"].version == "cloudflared version 2026.1.0 (built 2026-01-15)"


def test_detect_available_tunnels_windows_and_macos_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tunnel_manager.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        tunnel_manager.subprocess,
        "run",
        lambda cmd, **_kw: _completed(cmd, stdout="1.79.0\n"),
    )

    # Windows fallback paths
    monkeypatch.setattr(tunnel_manager.sys, "platform", "win32")
    monkeypatch.setattr(
        tunnel_manager.os.path,
        "isfile",
        lambda p: p
        in {
            r"C:\Program Files\Tailscale\tailscale.exe",
            r"C:\Program Files\cloudflared\cloudflared.exe",
        },
    )
    win_tunnels = detect_available_tunnels()
    assert win_tunnels["tailscale"].available is True
    assert win_tunnels["tailscale"].binary_path == r"C:\Program Files\Tailscale\tailscale.exe"
    assert win_tunnels["cloudflared"].available is True
    assert win_tunnels["cloudflared"].binary_path == r"C:\Program Files\cloudflared\cloudflared.exe"

    # macOS fallback path for Tailscale; cloudflared absent
    monkeypatch.setattr(tunnel_manager.sys, "platform", "darwin")
    monkeypatch.setattr(
        tunnel_manager.os.path,
        "isfile",
        lambda p: p == "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    )
    mac_tunnels = detect_available_tunnels()
    assert mac_tunnels["tailscale"].available is True
    assert (
        mac_tunnels["tailscale"].binary_path
        == "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    )
    assert mac_tunnels["cloudflared"].available is False
    assert mac_tunnels["cloudflared"].binary_path is None


def test_tailscale_dns_parsing_start_stop_and_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        sub = cmd[1:]
        if sub == ["status", "--json"]:
            return _completed(
                cmd,
                stdout=json.dumps(
                    {
                        "Self": {
                            "HostName": "dev-box",
                            "DNSName": "dev-box.tail1234.ts.net.",
                        }
                    }
                ),
            )
        if sub == ["funnel", "--bg", "8765"]:
            return _completed(cmd, stdout="Available on the internet:\n")
        if sub == ["funnel", "--bg", "off"]:
            return _completed(cmd)
        if sub == ["funnel", "reset"]:
            return _completed(cmd)
        if sub == ["funnel", "status", "--json"]:
            return _completed(cmd, stdout=json.dumps({"AllowFunnel": {"dev-box.tail1234.ts.net:443": True}}))
        raise AssertionError(f"Unexpected call: {cmd}")

    monkeypatch.setattr(tunnel_manager.subprocess, "run", fake_run)
    ts = TailscaleTunnel(binary_path="/usr/bin/tailscale")

    assert ts.get_dns_name() == "dev-box.tail1234.ts.net"
    assert ts.public_url() == "https://dev-box.tail1234.ts.net"
    assert ts.public_url("custom.tail99.ts.net.") == "https://custom.tail99.ts.net"
    assert ts.start(8765) == "https://dev-box.tail1234.ts.net"

    st = ts.status()
    assert st["ok"] is True
    assert st["format"] == "json"
    assert st["data"]["AllowFunnel"]["dev-box.tail1234.ts.net:443"] is True

    ts.stop(8765)
    ts.stop()

    assert ["/usr/bin/tailscale", "funnel", "--bg", "8765"] in calls
    assert ["/usr/bin/tailscale", "funnel", "--bg", "off"] in calls
    assert ["/usr/bin/tailscale", "funnel", "reset"] in calls


def test_tailscale_status_plain_fallback_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[1:]
        if sub == ["status", "--json"]:
            return _completed(cmd, returncode=1, stderr="Tailscale is stopped.")
        if sub == ["funnel", "--bg", "9000"]:
            return _completed(cmd, returncode=1, stderr="Funnel not enabled on tailnet")
        if sub == ["funnel", "status", "--json"]:
            return _completed(cmd, returncode=1, stderr="unknown flag: --json")
        if sub == ["funnel", "status"]:
            return _completed(cmd, stdout="No serve config\n")
        raise AssertionError(f"Unexpected call: {cmd}")

    monkeypatch.setattr(tunnel_manager.subprocess, "run", fake_run)
    ts = TailscaleTunnel(binary_path="/usr/bin/tailscale")

    assert ts.get_dns_name() is None
    with pytest.raises(TunnelError, match="MagicDNS"):
        ts.public_url()
    with pytest.raises(TunnelError, match="Funnel not enabled"):
        ts.start(9000)

    st = ts.status()
    assert st == {
        "ok": True,
        "format": "text",
        "output": "No serve config",
        "returncode": 0,
    }

    missing_ts = TailscaleTunnel(binary_path="")
    with pytest.raises(TunnelError, match="not found"):
        missing_ts.start(9000)


def test_extract_quick_tunnel_url() -> None:
    banner = (
        "2026-12-19T12:00:00Z INF +-----------------------------------------------------------+\n"
        "2026-12-19T12:00:00Z INF |  https://solar-pine-42-dev.trycloudflare.com              |\n"
        "2026-12-19T12:00:00Z INF +-----------------------------------------------------------+\n"
    )
    assert extract_quick_tunnel_url(banner) == "https://solar-pine-42-dev.trycloudflare.com"
    assert extract_quick_tunnel_url("│https://alpha-beta.trycloudflare.com│") == "https://alpha-beta.trycloudflare.com"
    assert extract_quick_tunnel_url("https://fake.trycloudflare.com.evil.example") is None
    assert extract_quick_tunnel_url("no tunnel url here") is None


@pytest.mark.asyncio
async def test_cloudflared_quick_tunnel_lifecycle_with_fake_binary(
    tmp_path: Path,
) -> None:
    script = tmp_path / "fake_cloudflared.py"
    script.write_text(
        (
            "import sys, time\n"
            "sys.stderr.write('starting quick tunnel\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.05)\n"
            "sys.stderr.write('|  https://happy-cloud-99.trycloudflare.com  |\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)\n"
        ),
        encoding="utf-8",
    )

    cf = CloudflaredTunnel(binary_path=sys.executable)
    # Use a real wrapper script via shebang on POSIX, or monkeypatch exec args.
    orig_exec = asyncio.create_subprocess_exec

    async def fake_exec(binary: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        assert args == ("tunnel", "--url", "http://127.0.0.1:8765")
        return await orig_exec(sys.executable, str(script), *args, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(tunnel_manager.asyncio, "create_subprocess_exec", fake_exec)
    try:
        url = await cf.start_quick(8765, timeout=5.0)
        assert url == "https://happy-cloud-99.trycloudflare.com"
        assert cf.is_running is True
        assert cf.mode == "quick"
        assert cf.public_url == url

        await cf.stop()
        assert cf.is_running is False
        assert cf.public_url is None
        assert cf.mode is None
    finally:
        await cf.stop()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_cloudflared_quick_tunnel_timeout_cleans_up_process(
    tmp_path: Path,
) -> None:
    script = tmp_path / "silent_cloudflared.py"
    script.write_text(
        "import sys, time\nsys.stderr.write('still connecting...\\n')\nsys.stderr.flush()\ntime.sleep(30)\n",
        encoding="utf-8",
    )

    cf = CloudflaredTunnel(binary_path=sys.executable)
    orig_exec = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def fake_exec(binary: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await orig_exec(sys.executable, str(script), **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(tunnel_manager.asyncio, "create_subprocess_exec", fake_exec)
    try:
        with pytest.raises(TunnelError, match="Timed out"):
            await cf.start_quick(8765, timeout=0.25)
        assert not cf.is_running
        assert len(spawned) == 1
        assert spawned[0].returncode is not None
    finally:
        await cf.stop()
        monkeypatch.undo()


async def _start_mock_http_server(
    handler_fn: Any,
) -> tuple[asyncio.AbstractServer, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
            parts = request_line.decode("ascii", errors="replace").split()
            path = parts[1] if len(parts) >= 2 else "/"
            status, body, content_type = handler_fn(path)
            body_bytes = body.encode("utf-8")
            response = (
                f"HTTP/1.1 {status} TEST\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body_bytes)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii") + body_bytes
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    return server, port


@pytest.mark.asyncio
async def test_health_checks_and_https_enforcement() -> None:
    # 1. Healthy server
    ok_server, ok_port = await _start_mock_http_server(
        lambda path: (
            (200, json.dumps({"ok": True, "service": "gemini-web"}), "application/json")
            if path == "/health"
            else (404, "{}", "application/json")
        )
    )
    try:
        res = await check_local_health(ok_port)
        assert isinstance(res, HealthCheckResult)
        assert res.ok is True
        assert res.url == f"http://127.0.0.1:{ok_port}/health"
        assert res.status_code == 200
        assert res.latency_ms >= 0
        assert res.payload == {"ok": True, "service": "gemini-web"}
        assert res.error is None

        # Trailing slash handled cleanly
        res2 = await check_health(f"http://127.0.0.1:{ok_port}/")
        assert res2.ok is True
        assert res2.url == f"http://127.0.0.1:{ok_port}/health"
    finally:
        ok_server.close()
        await ok_server.wait_closed()

    # 2. HTTP 200 with ok=False (or non-bool truthy 1) must fail
    bad_payload_server, bad_port = await _start_mock_http_server(
        lambda _path: (200, json.dumps({"ok": 1}), "application/json")
    )
    try:
        bad_res = await check_local_health(bad_port)
        assert bad_res.ok is False
        assert bad_res.status_code == 200
        assert bad_res.error is not None
    finally:
        bad_payload_server.close()
        await bad_payload_server.wait_closed()

    # 3. Non-200 status must fail
    err_server, err_port = await _start_mock_http_server(
        lambda _path: (503, json.dumps({"ok": True}), "application/json")
    )
    try:
        err_res = await check_local_health(err_port)
        assert err_res.ok is False
        assert err_res.status_code == 503
        assert "503" in (err_res.error or "")
    finally:
        err_server.close()
        await err_server.wait_closed()

    # 4. Non-HTTPS public URL rejected before making any network request
    http_pub = await check_public_health("http://example.trycloudflare.com")
    assert http_pub.ok is False
    assert http_pub.status_code is None
    assert "https://" in (http_pub.error or "")

    empty_pub = await check_public_health("https://")
    assert empty_pub.ok is False
    assert empty_pub.status_code is None
    assert "https://" in (empty_pub.error or "")

"""Unit and integration tests for gemini_web.cli."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gemini_web
from gemini_web import cli
from gemini_web.config import ensure_passphrase, load_config, save_config
from gemini_web.control_bridge import BridgeClientProtocol, ControlBridgeServer
from gemini_web.tunnel.health import HealthCheckResult
from gemini_web.tunnel.manager import TunnelInfo

_ENV_KEYS_TO_CLEAR = (
    "GEMINI_WEB_PORT",
    "GEMINI_WEB_CONTROL_PORT",
    "GEMINI_WEB_PUBLIC_URL",
    "GEMINI_WEB_CONNECTOR_NAME",
    "GEMINI_WEB_DEFAULT_MODEL",
    "GEMINI_WEB_DEFAULT_MODE",
    "GEMINI_WEB_APPROVAL_POLICY",
    "GEMINI_WEB_TUNNEL_PROVIDER",
    "GEMINI_WEB_CLOUDFLARED_TUNNEL_NAME",
    "GEMINI_WEB_SANDBOX_MODE",
    "GEMINI_WEB_ALLOW_NETWORK",
    "GEMINI_WEB_ACCOUNTS_PATH",
    "GEMINI_WEB_ACCOUNTS_FILE",
    "GEMINI_WEB_SESSIONS_PATH",
    "GEMINI_WEB_SESSIONS_FILE",
    "GEMINI_WEB_LOCAL_SESSIONS_PATH",
    "GEMINI_WEB_OAUTH_STATE_PATH",
    "GEMINI_WEB_PASSPHRASE_PATH",
    "GEMINI_WEB_PASSPHRASE",
    "GEMINI_WEB_COOKIE",
    "GEMINI_WEB_DEBUG",
)


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolate config directory and clear env overrides for deterministic CLI tests."""
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(cfg_dir))
    for key in _ENV_KEYS_TO_CLEAR:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    return cfg_dir


class _FakeTTYStream(io.StringIO):
    def __init__(self, content: str = "", *, tty: bool = True) -> None:
        super().__init__(content)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--version"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == f"gemini-web {gemini_web.__version__}"


def test_config_show_set_errors_and_snippets(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # config show
    assert cli.main(["config", "show"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["config_file"] == str(isolated_env / "config.json")
    assert shown["bridge_file"] == str(isolated_env / "bridge.json")
    assert shown["config"]["port"] == 8765
    assert "resolved_paths" in shown
    assert "passphrase" not in shown["config"]

    # config set port 9000 & default_mode orchestrator & allow_network true
    assert cli.main(["config", "set", "port", "9000"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "set", "default_mode", "orchestrator"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "set", "allow_network", "true"]) == 0
    capsys.readouterr()

    loaded = load_config()
    assert loaded.port == 9000
    assert loaded.default_mode == "orchestrator"
    assert loaded.allow_network is True

    # Env override should not be baked into config.json when editing another key
    monkeypatch.setenv("GEMINI_WEB_PORT", "9999")
    assert cli.main(["config", "set", "connector_name", "CustomConn"]) == 0
    capsys.readouterr()
    raw_file = json.loads((isolated_env / "config.json").read_text(encoding="utf-8"))
    assert raw_file["port"] == 9000
    assert raw_file["connector_name"] == "CustomConn"
    monkeypatch.delenv("GEMINI_WEB_PORT", raising=False)

    # Invalid key & invalid values
    for bad_args in (
        ["config", "set", "nonexistent_key", "123"],
        ["config", "set", "port", "not-an-int"],
        ["config", "set", "port", "99999"],
        ["config", "set", "default_mode", "bogus-mode"],
        ["config", "set", "allow_network", "maybe"],
    ):
        assert cli.main(bad_args) == 1
        err = capsys.readouterr().err
        assert "Error:" in err

    # config t3 (when gemini-web binary is on PATH)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/local/bin/gemini-web" if name == "gemini-web" else None)
    assert cli.main(["config", "t3"]) == 0
    t3_data = json.loads(capsys.readouterr().out)
    assert t3_data["command"] == "/usr/local/bin/gemini-web"
    assert "acp" in t3_data["args"]

    # config zed (when gemini-web binary is not on PATH -> sys.executable fallback)
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    assert cli.main(["config", "zed"]) == 0
    zed_data = json.loads(capsys.readouterr().out)
    assert "agent_servers" in zed_data
    entry = zed_data["agent_servers"]["Gemini Web (Neon)"]
    assert entry["command"] == sys.executable
    assert entry["args"] == ["-m", "gemini_web.cli", "acp"]


def test_accounts_list_strips_secrets_and_mark_connector_roundtrip(
    isolated_env: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_cookie = "SID=SUPER_SECRET_COOKIE_VALUE_XYZ123"
    secret_proxy = "http://alice:TOP_SECRET_PROXY_PASS@proxy.internal:8080"
    accounts_file = isolated_env / "accounts.json"
    isolated_env.mkdir(parents=True, exist_ok=True)
    accounts_file.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "name": "primary",
                        "transport": "browser",
                        "enabled": True,
                        "cookie_header": secret_cookie,
                        "cookie_json_file": "secret_cookies.json",
                        "proxy": secret_proxy,
                        "connector_ready": False,
                    },
                    {
                        "name": "backup",
                        "enabled": False,
                        "cookies": {"__Secure-1PSID": "ANOTHER_SECRET_999"},
                    },
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Human-readable list
    assert cli.main(["accounts", "list"]) == 0
    out_text = capsys.readouterr().out
    assert "primary" in out_text
    assert "backup" in out_text
    assert secret_cookie not in out_text
    assert "SUPER_SECRET" not in out_text
    assert secret_proxy not in out_text
    assert "TOP_SECRET_PROXY_PASS" not in out_text
    assert "ANOTHER_SECRET_999" not in out_text

    # JSON list
    assert cli.main(["accounts", "list", "--json"]) == 0
    out_json = capsys.readouterr().out
    assert secret_cookie not in out_json
    assert secret_proxy not in out_json
    assert "ANOTHER_SECRET_999" not in out_json
    parsed = json.loads(out_json)
    assert len(parsed["accounts"]) == 2
    assert set(parsed["accounts"][0].keys()) == {
        "name",
        "transport",
        "enabled",
        "connector_ready",
        "connector_name",
    }

    # mark-connector enable with custom connector name
    assert (
        cli.main(["accounts", "mark-connector", "primary", "--connector-name", "GeminiWeb"])
        == 0
    )
    mark_out = capsys.readouterr().out
    assert secret_cookie not in mark_out
    assert "connector_ready=true" in mark_out
    assert "connector_name=GeminiWeb" in mark_out

    if os.name != "nt":
        assert stat.S_IMODE(accounts_file.stat().st_mode) == 0o600

    reloaded = json.loads(accounts_file.read_text(encoding="utf-8"))
    primary = reloaded["accounts"][0]
    assert primary["connector_ready"] is True
    assert primary["connector_name"] == "GeminiWeb"
    assert primary["cookie_header"] == secret_cookie  # preserved intact on disk

    # mark-connector --disable keeps connector_name while disabling connector_ready
    assert cli.main(["accounts", "mark-connector", "primary", "--disable"]) == 0
    capsys.readouterr()
    reloaded2 = json.loads(accounts_file.read_text(encoding="utf-8"))
    assert reloaded2["accounts"][0]["connector_ready"] is False
    assert reloaded2["accounts"][0]["connector_name"] == "GeminiWeb"

    # Unknown account fails cleanly
    assert cli.main(["accounts", "mark-connector", "does-not-exist"]) == 1
    assert "not found" in capsys.readouterr().err.lower()


def test_setup_non_interactive_persists_config_and_passphrase(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import gemini_web.tunnel.manager as tunnel_manager

    monkeypatch.setattr(
        tunnel_manager,
        "detect_available_tunnels",
        lambda: {
            "tailscale": TunnelInfo(
                provider="tailscale",
                available=True,
                binary_path="/usr/bin/tailscale",
                version="1.78.0",
                notes="ok",
            ),
            "cloudflared": TunnelInfo(
                provider="cloudflared",
                available=False,
                binary_path=None,
                version=None,
                notes="missing",
            ),
        },
    )

    rc = cli.main(
        [
            "setup",
            "--non-interactive",
            "--tunnel",
            "tailscale",
            "--public-url",
            "https://demo.ts.net",
            "--connector-name",
            "GeminiWeb",
            "--approval",
            "ask-shell",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out

    cfg = load_config()
    assert cfg.tunnel_provider == "tailscale"
    assert cfg.public_url == "https://demo.ts.net"
    assert cfg.connector_name == "GeminiWeb"
    assert cfg.approval_policy == "ask-shell"

    pw_path = cfg.resolved_passphrase_path()
    assert pw_path.is_file()
    raw_pw = pw_path.read_text(encoding="utf-8").strip()
    assert len(raw_pw) >= 24
    # Must never echo raw passphrase in stdout
    assert raw_pw not in out
    assert "https://demo.ts.net/mcp" in out
    assert str(pw_path) in out
    assert "gemini-web config t3" in out


def test_doctor_json_healthy_and_failed_public_health(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import gemini_web.security.sandbox as sandbox_mod
    import gemini_web.tunnel.health as tunnel_health
    import gemini_web.tunnel.manager as tunnel_manager

    secret_cookie = "SID=DOCTOR_MUST_NOT_LEAK_777"
    isolated_env.mkdir(parents=True, exist_ok=True)
    accounts_file = isolated_env / "accounts.json"
    accounts_file.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "name": "main",
                        "transport": "browser",
                        "enabled": True,
                        "connector_ready": True,
                        "cookie_header": secret_cookie,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config().model_copy(
        update={
            "public_url": "https://demo.ts.net",
            "tunnel_provider": "tailscale",
            "port": 8765,
        }
    )
    save_config(cfg)
    ensure_passphrase(cfg)

    monkeypatch.setattr(cli, "_detect_playwright_and_chrome", lambda: (True, "/usr/bin/chrome"))
    monkeypatch.setattr(sandbox_mod, "_probe_bwrap", lambda: True)
    monkeypatch.setattr(
        tunnel_manager,
        "detect_available_tunnels",
        lambda: {
            "tailscale": TunnelInfo(
                provider="tailscale",
                available=True,
                binary_path="/nonexistent/mock-tailscale",
                version="1.78.0",
                notes="ok",
            ),
            "cloudflared": TunnelInfo(
                provider="cloudflared",
                available=False,
                binary_path=None,
                version=None,
                notes="missing",
            ),
        },
    )

    async def _local_ok(port: int, *, timeout: float = 5.0) -> HealthCheckResult:
        _ = timeout
        return HealthCheckResult(
            ok=True,
            url=f"http://127.0.0.1:{port}/health",
            status_code=200,
            latency_ms=4,
            payload={"ok": True, "version": gemini_web.__version__},
            error=None,
        )

    async def _public_ok(url: str, *, timeout: float = 10.0) -> HealthCheckResult:
        _ = timeout
        return HealthCheckResult(
            ok=True,
            url=f"{url}/health",
            status_code=200,
            latency_ms=25,
            payload={"ok": True},
            error=None,
        )

    monkeypatch.setattr(tunnel_health, "check_local_health", _local_ok)
    monkeypatch.setattr(tunnel_health, "check_public_health", _public_ok)

    # Healthy -> exit 0
    assert cli.main(["doctor", "--json"]) == 0
    healthy_raw = capsys.readouterr().out
    assert secret_cookie not in healthy_raw
    healthy = json.loads(healthy_raw)
    assert healthy["ok"] is True
    by_name = {item["name"]: item for item in healthy["checks"]}
    assert set(by_name.keys()) == {
        "config",
        "accounts",
        "playwright",
        "tunnel",
        "sandbox",
        "passphrase_oauth",
        "local_health",
        "public_health",
    }
    assert by_name["local_health"]["status"] == "ok"
    assert by_name["public_health"]["status"] == "ok"
    assert by_name["accounts"]["status"] == "ok"

    # Server not running -> warn (still exit 0 if public is ok)
    async def _local_down(port: int, *, timeout: float = 5.0) -> HealthCheckResult:
        _ = timeout
        return HealthCheckResult(
            ok=False,
            url=f"http://127.0.0.1:{port}/health",
            status_code=None,
            latency_ms=1,
            payload=None,
            error="ConnectError: refused",
        )

    monkeypatch.setattr(tunnel_health, "check_local_health", _local_down)
    assert cli.main(["doctor", "--json"]) == 0
    warn_report = json.loads(capsys.readouterr().out)
    warn_by_name = {item["name"]: item for item in warn_report["checks"]}
    assert warn_by_name["local_health"]["status"] == "warn"

    # Failed public health -> exit 1
    async def _public_fail(url: str, *, timeout: float = 10.0) -> HealthCheckResult:
        _ = timeout
        return HealthCheckResult(
            ok=False,
            url=f"{url}/health",
            status_code=502,
            latency_ms=40,
            payload=None,
            error="Unexpected HTTP status 502",
        )

    monkeypatch.setattr(tunnel_health, "check_public_health", _public_fail)
    assert cli.main(["doctor", "--json", "--live"]) == 1
    fail_report = json.loads(capsys.readouterr().out)
    assert fail_report["ok"] is False
    fail_by_name = {item["name"]: item for item in fail_report["checks"]}
    assert fail_by_name["public_health"]["status"] == "fail"


@pytest.mark.asyncio
async def test_lazy_bridge_client_auto_connects_and_reconnects(tmp_path: Path) -> None:
    disc_file = tmp_path / "bridge.json"
    lazy = cli.LazyBridgeClient(discovery_path=disc_file)
    assert isinstance(lazy, BridgeClientProtocol)

    try:
        # Before bridge exists -> cleanly reports unavailable
        res = await lazy.validate_run("missing-token")
        assert res["ok"] is False
        assert "unavailable" in res["error"].lower()

        perm_ok, perm_reason = await lazy.request_permission(
            "missing-token",
            tool_call_id="tc-0",
            tool_name="write_file",
            title="Write file",
            args={},
            kind="edit",
        )
        assert perm_ok is False
        assert "unavailable" in perm_reason.lower()

        t3_res = await lazy.call_t3_tool("missing-token", "orchestrator_capabilities", {})
        assert t3_res["ok"] is False
        assert "unavailable" in t3_res["error"].lower()

        # Start first bridge server and write discovery file
        events: list[dict[str, Any]] = []

        async def _on_event(ev: dict[str, Any]) -> None:
            events.append(ev)

        server1 = ControlBridgeServer()
        await server1.start(host="127.0.0.1", port=0, discovery_file=disc_file)
        try:
            ctx1 = server1.register_run(
                session_id="sess-1",
                workspace_dir=str(tmp_path),
                mode="agent",
                approval_policy="ask-writes",
                event_cb=_on_event,
            )
            ok_res = await lazy.validate_run(ctx1.run_token)
            assert ok_res["ok"] is True
            assert ok_res["session_id"] == "sess-1"
            assert lazy.is_connected is True

            await lazy.emit_event(ctx1.run_token, {"kind": "progress", "message": "hi"})
            assert events == [{"kind": "progress", "message": "hi"}]
        finally:
            await server1.stop()

        # After server1 stops, validation reports unavailable cleanly
        after_stop = await lazy.validate_run("stale-token")
        assert after_stop["ok"] is False
        assert "unavailable" in after_stop["error"].lower()

        # Start second bridge server (new port & secret) -> auto-reconnects seamlessly
        server2 = ControlBridgeServer()
        await server2.start(host="127.0.0.1", port=0, discovery_file=disc_file)
        try:
            ctx2 = server2.register_run(
                session_id="sess-2",
                workspace_dir=str(tmp_path),
                mode="readonly",
                approval_policy="ask-writes",
            )
            ok_res2 = await lazy.validate_run(ctx2.run_token)
            assert ok_res2["ok"] is True
            assert ok_res2["session_id"] == "sess-2"
            assert ok_res2["mode"] == "readonly"
        finally:
            await server2.stop()
    finally:
        await lazy.close()


@pytest.mark.asyncio
async def test_terminal_sink_permissions_and_streams() -> None:
    from gemini_web.acp.runner import TurnSink

    # Non-TTY stdin auto-denies cleanly
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    sink = cli.TerminalSink(stdout=out_buf, stderr=err_buf, stdin=_FakeTTYStream("", tty=False))
    assert isinstance(sink, TurnSink)

    allowed, reason = await sink.request_permission(
        {"tool_name": "run_command", "title": "Run pytest", "kind": "execute", "args": {"cmd": "ls"}}
    )
    assert allowed is False
    assert reason == "non_interactive_stdin"
    assert "Auto-denied" in err_buf.getvalue()

    # Interactive TTY approval and denial
    sink_yes = cli.TerminalSink(stdout=out_buf, stderr=err_buf, stdin=_FakeTTYStream("y\n", tty=True))
    allowed_y, reason_y = await sink_yes.request_permission(
        {"tool_name": "write_file", "title": "Edit a.py", "kind": "edit", "args": {}}
    )
    assert (allowed_y, reason_y) == (True, "user_approved")

    sink_no = cli.TerminalSink(stdout=out_buf, stderr=err_buf, stdin=_FakeTTYStream("n\n", tty=True))
    allowed_n, reason_n = await sink_no.request_permission(
        {"tool_name": "write_file", "title": "Edit a.py", "kind": "edit", "args": {}}
    )
    assert (allowed_n, reason_n) == (False, "user_denied")

    # Progress & tool events go to stderr; final answer goes to stdout
    await sink.progress("Thinking")
    await sink.tool_start({"tool_call_id": "1", "tool": "read_file", "title": "Read x.py"})
    await sink.tool_end({"tool_call_id": "1", "tool": "read_file", "ok": True, "preview": "ok"})
    await sink.answer("Final answer", "https://gemini.google.com/app/abc", {"model": "neon"})

    assert out_buf.getvalue() == "Final answer\n"
    assert sink.chat_url == "https://gemini.google.com/app/abc"
    assert sink.meta == {"model": "neon"}
    err_val = err_buf.getvalue()
    assert "[progress] Thinking" in err_val
    assert "[tool] -> Read x.py" in err_val
    assert "[tool] <- read_file [ok]" in err_val

    await sink.failed("boom")
    assert sink.had_error is True
    assert "Error: boom" in err_buf.getvalue()


def test_ask_creates_and_continues_session(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import gemini_web.acp.runner as runner_mod

    seen: list[tuple[str, str, bool]] = []

    class _FakeRunner:
        def __init__(self, cfg: Any, *, local_only: bool = False) -> None:
            self.cfg = cfg
            self.local_only = local_only

        async def start(self) -> None:
            pass

        async def run_turn(self, session: Any, prompt: str, sink: Any) -> str:
            seen.append((session.session_id, prompt, self.local_only))
            await sink.progress("working")
            await sink.answer(f"echo:{prompt}", None, {})
            session.turns += 1
            return "end_turn"

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(runner_mod, "ACPRunner", _FakeRunner)

    ws = tmp_path / "repo"
    ws.mkdir()

    assert cli.main(["ask", "--cwd", str(ws), "--local-only", "hello", "world"]) == 0
    cap1 = capsys.readouterr()
    assert cap1.out == "echo:hello world\n"
    assert "[progress] working" in cap1.err
    assert len(seen) == 1
    first_sid = seen[0][0]
    assert seen[0][2] is True

    assert cli.main(["ask", "-c", "--cwd", str(ws), "follow", "up"]) == 0
    cap2 = capsys.readouterr()
    assert cap2.out == "echo:follow up\n"
    assert seen[1][0] == first_sid
    assert seen[1][2] is False


def test_server_rejects_non_loopback_and_hides_passphrase_by_default(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import gemini_web.remote_mcp.server as remote_srv
    import gemini_web.tunnel.manager as tunnel_manager

    # Reject non-loopback host
    assert cli.main(["server", "--no-tunnel", "--host", "0.0.0.0", "--port", "8765"]) == 1
    assert "loopback" in capsys.readouterr().err.lower()

    # Quick tunnel starts, passphrase hidden by default, quick tunnel stopped on exit
    stopped: list[bool] = []
    served_urls: list[str] = []

    class _FakeCloudflared:
        async def start_quick(self, port: int, *, timeout: float = 20.0) -> str:
            _ = timeout
            assert port == 8799
            return "https://fast-demo.trycloudflare.com"

        async def stop(self) -> None:
            stopped.append(True)

    async def _fake_serve(cfg: Any, bridge: Any, **kwargs: Any) -> None:
        _ = (bridge, kwargs)
        served_urls.append(cfg.public_url)

    monkeypatch.setattr(tunnel_manager, "CloudflaredTunnel", _FakeCloudflared)
    monkeypatch.setattr(remote_srv, "serve_remote_mcp", _fake_serve)
    assert cli.main(["config", "set", "tunnel_provider", "cloudflared"]) == 0
    capsys.readouterr()

    assert cli.main(["server", "--port", "8799"]) == 0
    banner = capsys.readouterr().out
    pw = ensure_passphrase(load_config())
    assert pw not in banner
    assert "https://fast-demo.trycloudflare.com/mcp" in banner
    assert "https://fast-demo.trycloudflare.com/health" in banner
    assert served_urls == ["https://fast-demo.trycloudflare.com"]
    assert stopped == [True]

    # Explicit --show-passphrase prints passphrase
    assert cli.main(["server", "--port", "8799", "--no-tunnel", "--show-passphrase"]) == 0
    banner_shown = capsys.readouterr().out
    assert pw in banner_shown

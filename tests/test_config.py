"""Unit tests for unified cross-platform config, model parsing, and backward-compatible shims."""

from __future__ import annotations

import json
import os
import stat
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gemini_web
from gemini_web.config import (
    AVAILABLE_ACP_MODELS,
    AppConfig,
    ensure_passphrase,
    get_bridge_file,
    get_config_dir,
    load_config,
    parse_model_id,
    save_config,
)


def test_version_and_pyproject_metadata() -> None:
    assert gemini_web.__version__ == "1.0.0a1"
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["version"] == "1.0.0a1"
    deps = " ".join(project["dependencies"])
    for expected in ("mcp==2.3.0", "playwright>=1.50.0", "pydantic>=2.12.0", "httpx>=0.27.0", "uvicorn>=0.30.0", "starlette>=0.40.0"):
        assert expected in deps
    assert "api" in project["optional-dependencies"]
    assert "pytest>=8.0.0" in project["optional-dependencies"]["dev"]
    assert "pytest-asyncio>=0.24.0" in project["optional-dependencies"]["dev"]
    assert project["scripts"]["gemini-web"] == "gemini_web.cli:main"
    assert pyproject["tool"]["setuptools"]["packages"]["find"]["include"] == ["gemini_web*"]


def test_config_dir_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    override_dir = tmp_path / "custom-config"
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(override_dir))
    assert get_config_dir() == override_dir
    assert get_bridge_file() == override_dir / "bridge.json"

    monkeypatch.delenv("GEMINI_WEB_CONFIG_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "name", "posix")
    xdg_dir = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    assert get_config_dir() == xdg_dir / "gemini-web"

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert get_config_dir() == Path.home() / ".config" / "gemini-web"

    monkeypatch.setattr(sys, "platform", "darwin")
    assert get_config_dir() == Path.home() / "Library" / "Application Support" / "gemini-web"

    monkeypatch.setattr(sys, "platform", "win32")
    local_app = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    assert get_config_dir() == local_app / "gemini-web"

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert get_config_dir() == Path.home() / "AppData" / "Local" / "gemini-web"


def test_save_and_load_config_roundtrip_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(cfg_dir))
    for var in (
        "GEMINI_WEB_PORT",
        "GEMINI_WEB_CONTROL_PORT",
        "GEMINI_WEB_PUBLIC_URL",
        "GEMINI_WEB_CONNECTOR_NAME",
        "GEMINI_WEB_DEBUG",
        "GEMINI_WEB_ALLOW_NETWORK",
        "GEMINI_WEB_DEFAULT_MODEL",
        "GEMINI_WEB_DEFAULT_MODE",
        "GEMINI_WEB_APPROVAL_POLICY",
        "GEMINI_WEB_TUNNEL_PROVIDER",
        "GEMINI_WEB_CLOUDFLARED_TUNNEL_NAME",
        "GEMINI_WEB_SANDBOX_MODE",
        "GEMINI_WEB_ACCOUNTS_PATH",
        "GEMINI_WEB_SESSIONS_PATH",
        "GEMINI_WEB_LOCAL_SESSIONS_PATH",
        "GEMINI_WEB_OAUTH_STATE_PATH",
        "GEMINI_WEB_PASSPHRASE_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    # Defaults when config file does not exist
    default_cfg = load_config()
    assert default_cfg.port == 8765
    assert default_cfg.control_port == 8766
    assert default_cfg.connector_name == "GeminiWeb"
    assert default_cfg.default_model == "neon-medium"
    assert default_cfg.default_mode == "agent"
    assert default_cfg.approval_policy == "ask-writes"
    assert default_cfg.tunnel_provider == "tailscale"
    assert default_cfg.sandbox_mode == "native"
    assert default_cfg.allow_network is False
    assert default_cfg.debug is False

    custom = AppConfig(
        port=9001,
        control_port=0,
        public_url="https://example.ts.net",
        connector_name="MyGemini",
        default_model="neon-high",
        default_mode="orchestrator",
        approval_policy="ask-shell",
        tunnel_provider="cloudflared",
        cloudflared_tunnel_name="my-tunnel",
        sandbox_mode="docker",
        allow_network=True,
        accounts_path=str(tmp_path / "acc.json"),
        sessions_path=str(tmp_path / "acp_sess.json"),
        local_sessions_path=str(tmp_path / "local_sess.json"),
        oauth_state_path=str(tmp_path / "oauth.json"),
        passphrase_path=str(tmp_path / "pw"),
        debug=True,
    )
    assert AppConfig.from_dict(custom.to_dict()) == custom

    saved_path = save_config(custom)
    assert saved_path == cfg_dir / "config.json"
    if os.name != "nt":
        assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600

    loaded = load_config()
    assert loaded == custom

    # Environment overrides take precedence over file values
    monkeypatch.setenv("GEMINI_WEB_PORT", "9123")
    monkeypatch.setenv("GEMINI_WEB_CONTROL_PORT", "9124")
    monkeypatch.setenv("GEMINI_WEB_PUBLIC_URL", "https://override.example")
    monkeypatch.setenv("GEMINI_WEB_CONNECTOR_NAME", "OverrideConn")
    monkeypatch.setenv("GEMINI_WEB_DEBUG", "false")
    monkeypatch.setenv("GEMINI_WEB_ALLOW_NETWORK", "0")
    overridden = load_config()
    assert overridden.port == 9123
    assert overridden.control_port == 9124
    assert overridden.public_url == "https://override.example"
    assert overridden.connector_name == "OverrideConn"
    assert overridden.debug is False
    assert overridden.allow_network is False

    # Invalid env values and corrupt JSON fail loudly
    monkeypatch.setenv("GEMINI_WEB_PORT", "not-an-int")
    with pytest.raises(ValueError):
        load_config()
    monkeypatch.delenv("GEMINI_WEB_PORT", raising=False)
    monkeypatch.setenv("GEMINI_WEB_DEBUG", "maybe")
    with pytest.raises(ValueError):
        load_config()
    monkeypatch.delenv("GEMINI_WEB_DEBUG", raising=False)

    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(bad_file)


def test_resolved_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("GEMINI_WEB_ACCOUNTS_PATH", raising=False)
    monkeypatch.delenv("GEMINI_WEB_ACCOUNTS_FILE", raising=False)
    monkeypatch.delenv("GEMINI_WEB_SESSIONS_PATH", raising=False)
    monkeypatch.delenv("GEMINI_WEB_SESSIONS_FILE", raising=False)

    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)

    cfg = AppConfig()
    assert cfg.resolved_sessions_path() == cfg_dir / "acp_sessions.json"
    assert cfg.resolved_oauth_state_path() == cfg_dir / "oauth_state.json"
    assert cfg.resolved_passphrase_path() == cfg_dir / "passphrase"

    cwd_accounts = cwd_dir / "accounts.json"
    cwd_accounts.write_text("{}", encoding="utf-8")
    assert cfg.resolved_accounts_path() == cwd_accounts


def test_ensure_passphrase_persistence_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("GEMINI_WEB_PASSPHRASE", raising=False)

    cfg = AppConfig()
    pw1 = ensure_passphrase(cfg)
    assert len(pw1) >= 24
    pw_path = cfg.resolved_passphrase_path()
    assert pw_path.is_file()
    assert pw_path.read_text(encoding="utf-8").strip() == pw1
    if os.name != "nt":
        assert stat.S_IMODE(pw_path.stat().st_mode) == 0o600

    # Subsequent calls return the persisted value
    pw2 = ensure_passphrase(cfg)
    assert pw2 == pw1

    # Env override wins without clobbering disk file
    monkeypatch.setenv("GEMINI_WEB_PASSPHRASE", "override-secret-value")
    assert ensure_passphrase(cfg) == "override-secret-value"
    assert pw_path.read_text(encoding="utf-8").strip() == pw1


def test_available_models_and_parse_model_id() -> None:
    expected = [
        {"modelId": "neon-high", "name": "Gemini 4 Neon (High Thinking)"},
        {"modelId": "neon-medium", "name": "Gemini 4 Neon (Balanced)"},
        {"modelId": "neon-low", "name": "Gemini 4 Neon (Fast Thinking)"},
        {"modelId": "hydrogen", "name": "Gemini 4 Hydrogen (Quick)"},
        {"modelId": "auto", "name": "Gemini Web Auto"},
    ]
    assert AVAILABLE_ACP_MODELS == expected

    assert parse_model_id("neon-high") == ("neon", "high")
    assert parse_model_id("neon-medium") == ("neon", "medium")
    assert parse_model_id("neon-low") == ("neon", "low")
    assert parse_model_id("hydrogen") == ("hydrogen", None)
    assert parse_model_id("auto") == ("auto", None)
    assert parse_model_id("  NEON-HIGH  ") == ("neon", "high")
    assert parse_model_id("custom-model-x") == ("custom-model-x", None)


def test_account_pool_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import gemini_web.browser.account_pool as ap

    acc_path = tmp_path / "custom_accounts.json"
    sess_path = tmp_path / "custom_sessions.json"
    acc_path.write_text(json.dumps({"accounts": []}), encoding="utf-8")

    monkeypatch.setenv("GEMINI_WEB_ACCOUNTS_PATH", str(acc_path))
    monkeypatch.setenv("GEMINI_WEB_SESSIONS_PATH", str(sess_path))
    monkeypatch.delenv("GEMINI_WEB_ACCOUNTS_FILE", raising=False)
    monkeypatch.delenv("GEMINI_WEB_SESSIONS_FILE", raising=False)
    pool = ap.AccountPool()
    assert pool.accounts_path == acc_path
    assert pool.sessions_path == sess_path

    # Legacy env var names remain supported
    monkeypatch.delenv("GEMINI_WEB_ACCOUNTS_PATH", raising=False)
    monkeypatch.delenv("GEMINI_WEB_SESSIONS_PATH", raising=False)
    monkeypatch.setenv("GEMINI_WEB_ACCOUNTS_FILE", str(acc_path))
    monkeypatch.setenv("GEMINI_WEB_SESSIONS_FILE", str(sess_path))
    pool2 = ap.AccountPool()
    assert pool2.accounts_path == acc_path
    assert pool2.sessions_path == sess_path


def test_backward_compatible_shims() -> None:
    import account_pool
    import api_backend
    import backend_base
    import browser_backend
    import gemini_dom
    import ingest
    import profile_lock
    import server
    from gemini_web.browser import (
        account_pool as pkg_account_pool,
        api_backend as pkg_api_backend,
        backend_base as pkg_backend_base,
        browser_backend as pkg_browser_backend,
        gemini_dom as pkg_gemini_dom,
        ingest as pkg_ingest,
        profile_lock as pkg_profile_lock,
    )
    from gemini_web.local_mcp import server as pkg_server

    assert backend_base is pkg_backend_base
    assert gemini_dom is pkg_gemini_dom
    assert profile_lock is pkg_profile_lock
    assert ingest is pkg_ingest
    assert browser_backend is pkg_browser_backend
    assert api_backend is pkg_api_backend
    assert account_pool is pkg_account_pool
    assert server is pkg_server

    # Underscore-prefixed helpers remain accessible via root shims
    assert hasattr(account_pool, "_classify_error")
    assert hasattr(api_backend, "_classify_api_error")
    assert hasattr(browser_backend, "_check_fault_injection")
    assert hasattr(server, "_run_explore_loop")
    assert hasattr(server, "_prepare_files_and_attachments")

    # Mutating server.pool propagates cleanly to gemini_web.local_mcp.server.pool
    orig_pool = pkg_server.pool
    sentinel = object()
    try:
        server.pool = sentinel  # type: ignore[assignment]
        assert pkg_server.pool is sentinel
    finally:
        server.pool = orig_pool

    # Project root calculation points to repository root (not gemini_web/local_mcp)
    assert pkg_server._PROJECT_ROOT == ROOT
    assert pkg_account_pool._PROJECT_ROOT == ROOT

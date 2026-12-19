"""Unified cross-platform configuration and model definitions for gemini-web."""

from __future__ import annotations

import json
import os
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

AVAILABLE_ACP_MODELS: list[dict[str, str]] = [
    {"modelId": "neon-high", "name": "Gemini 4 Neon (High Thinking)"},
    {"modelId": "neon-medium", "name": "Gemini 4 Neon (Balanced)"},
    {"modelId": "neon-low", "name": "Gemini 4 Neon (Fast Thinking)"},
    {"modelId": "hydrogen", "name": "Gemini 4 Hydrogen (Quick)"},
    {"modelId": "auto", "name": "Gemini Web Auto"},
]

_MODEL_ID_MAP: dict[str, tuple[str, str | None]] = {
    "neon-high": ("neon", "high"),
    "neon-medium": ("neon", "medium"),
    "neon-low": ("neon", "low"),
    "hydrogen": ("hydrogen", None),
    "auto": ("auto", None),
}

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def parse_model_id(model_id: str) -> tuple[str, str | None]:
    """Map an ACP model ID to a (backend_model, thinking_level) tuple."""
    key = (model_id or "").strip().lower()
    if key in _MODEL_ID_MAP:
        return _MODEL_ID_MAP[key]
    return (model_id, None)


def get_config_dir() -> Path:
    """Resolve the platform-native gemini-web configuration directory."""
    override = os.environ.get("GEMINI_WEB_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()

    if sys.platform == "win32" or os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / "gemini-web"

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "gemini-web"

    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "gemini-web"


def get_bridge_file() -> Path:
    """Return the path to the loopback control bridge discovery file."""
    return get_config_dir() / "bridge.json"


def _atomic_write_text(target: Path, content: str, *, mode: int = 0o600) -> Path:
    """Atomically write text to target, applying POSIX permissions before replacement."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return target


def _parse_bool_env(name: str, raw: str) -> bool:
    norm = raw.strip().lower()
    if norm in _TRUE_VALUES:
        return True
    if norm in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean value for {name}: {raw!r}")


class AppConfig(BaseModel):
    """Unified configuration shared by the ACP agent, local MCP server, and remote MCP bridge."""

    port: int = Field(default=8765, ge=0, le=65535)
    control_port: int = Field(default=8766, ge=0, le=65535)
    public_url: str = ""
    connector_name: str = "GeminiWeb"
    default_model: str = "neon-medium"
    default_mode: Literal["agent", "orchestrator", "readonly"] = "agent"
    approval_policy: Literal["ask-writes", "ask-shell", "auto"] = "ask-writes"
    tunnel_provider: Literal["tailscale", "cloudflared", "none"] = "tailscale"
    cloudflared_tunnel_name: str = ""
    sandbox_mode: Literal["native", "docker", "none"] = "native"
    allow_network: bool = False
    accounts_path: str = ""
    sessions_path: str = ""
    local_sessions_path: str = ""
    oauth_state_path: str = ""
    passphrase_path: str = ""
    debug: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to a plain JSON-compatible dictionary."""
        return self.model_dump()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        """Validate and construct an AppConfig from a plain dictionary."""
        return cls.model_validate(data)

    def resolved_accounts_path(self) -> Path:
        """Resolve accounts.json path (explicit -> env -> cwd/repo if present -> config dir)."""
        if self.accounts_path:
            return Path(self.accounts_path).expanduser()
        env_path = os.environ.get("GEMINI_WEB_ACCOUNTS_PATH") or os.environ.get("GEMINI_WEB_ACCOUNTS_FILE")
        if env_path and env_path.strip():
            return Path(env_path.strip()).expanduser()
        for candidate in (Path.cwd() / "accounts.json", _PROJECT_ROOT / "accounts.json"):
            if candidate.is_file():
                return candidate
        return get_config_dir() / "accounts.json"

    def resolved_sessions_path(self) -> Path:
        """Resolve ACP sessions persistence path."""
        if self.sessions_path:
            return Path(self.sessions_path).expanduser()
        return get_config_dir() / "acp_sessions.json"

    def resolved_local_sessions_path(self) -> Path:
        """Resolve local MCP sessions persistence path."""
        if self.local_sessions_path:
            return Path(self.local_sessions_path).expanduser()
        env_path = os.environ.get("GEMINI_WEB_SESSIONS_PATH") or os.environ.get("GEMINI_WEB_SESSIONS_FILE")
        if env_path and env_path.strip():
            return Path(env_path.strip()).expanduser()
        if (_PROJECT_ROOT / "accounts.json").is_file() or (_PROJECT_ROOT / "sessions.json").is_file():
            return _PROJECT_ROOT / "sessions.json"
        return get_config_dir() / "sessions.json"

    def resolved_oauth_state_path(self) -> Path:
        """Resolve OAuth state persistence path."""
        if self.oauth_state_path:
            return Path(self.oauth_state_path).expanduser()
        return get_config_dir() / "oauth_state.json"

    def resolved_passphrase_path(self) -> Path:
        """Resolve passphrase file path."""
        if self.passphrase_path:
            return Path(self.passphrase_path).expanduser()
        return get_config_dir() / "passphrase"


def load_config(path: Path | None = None) -> AppConfig:
    """Load AppConfig from JSON file (if present) and apply environment variable overrides."""
    cfg_path = path if path is not None else (get_config_dir() / "config.json")
    data: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid config JSON in {cfg_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Config file {cfg_path} must contain a JSON object")
        data.update(loaded)

    str_overrides = {
        "GEMINI_WEB_PUBLIC_URL": "public_url",
        "GEMINI_WEB_CONNECTOR_NAME": "connector_name",
        "GEMINI_WEB_DEFAULT_MODEL": "default_model",
        "GEMINI_WEB_DEFAULT_MODE": "default_mode",
        "GEMINI_WEB_APPROVAL_POLICY": "approval_policy",
        "GEMINI_WEB_TUNNEL_PROVIDER": "tunnel_provider",
        "GEMINI_WEB_CLOUDFLARED_TUNNEL_NAME": "cloudflared_tunnel_name",
        "GEMINI_WEB_SANDBOX_MODE": "sandbox_mode",
        "GEMINI_WEB_ACCOUNTS_PATH": "accounts_path",
        "GEMINI_WEB_SESSIONS_PATH": "sessions_path",
        "GEMINI_WEB_LOCAL_SESSIONS_PATH": "local_sessions_path",
        "GEMINI_WEB_OAUTH_STATE_PATH": "oauth_state_path",
        "GEMINI_WEB_PASSPHRASE_PATH": "passphrase_path",
    }
    for env_name, field_name in str_overrides.items():
        val = os.environ.get(env_name)
        if val is not None and val.strip() != "":
            data[field_name] = val.strip()

    for env_name, field_name in (
        ("GEMINI_WEB_PORT", "port"),
        ("GEMINI_WEB_CONTROL_PORT", "control_port"),
    ):
        val = os.environ.get(env_name)
        if val is not None and val.strip() != "":
            try:
                data[field_name] = int(val.strip())
            except ValueError as exc:
                raise ValueError(f"Invalid integer value for {env_name}: {val!r}") from exc

    for env_name, field_name in (
        ("GEMINI_WEB_ALLOW_NETWORK", "allow_network"),
        ("GEMINI_WEB_DEBUG", "debug"),
    ):
        val = os.environ.get(env_name)
        if val is not None and val.strip() != "":
            data[field_name] = _parse_bool_env(env_name, val)

    return AppConfig.from_dict(data)


def save_config(cfg: AppConfig, path: Path | None = None) -> Path:
    """Persist AppConfig atomically to disk (chmod 0600 on POSIX)."""
    cfg_path = path if path is not None else (get_config_dir() / "config.json")
    payload = json.dumps(cfg.to_dict(), indent=2) + "\n"
    return _atomic_write_text(cfg_path, payload, mode=0o600)


def ensure_passphrase(cfg: AppConfig) -> str:
    """Return the bridge passphrase from env or disk, generating and saving one if missing."""
    env_pw = os.environ.get("GEMINI_WEB_PASSPHRASE", "").strip()
    if env_pw:
        return env_pw

    pw_path = cfg.resolved_passphrase_path()
    if pw_path.is_file():
        existing = pw_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing

    pw = secrets.token_urlsafe(24)
    pw_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(pw_path), flags, 0o600)
    except FileExistsError:
        existing = pw_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
        _atomic_write_text(pw_path, f"{pw}\n", mode=0o600)
        return pw

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{pw}\n")
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(pw_path, 0o600)
    except Exception:
        try:
            pw_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return pw

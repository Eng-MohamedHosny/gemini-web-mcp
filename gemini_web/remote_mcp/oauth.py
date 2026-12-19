"""Passphrase-gated OAuth 2.1 authorization server provider for remote MCP."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import AnyHttpUrl, ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.mcpserver import MCPServer
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

DEFAULT_PENDING_TTL_SECONDS = 600.0  # 10 minutes
DEFAULT_AUTH_CODE_TTL_SECONDS = 300.0  # 5 minutes
DEFAULT_ACCESS_TOKEN_TTL_SECONDS = 86_400  # 24 hours
DEFAULT_REFRESH_TOKEN_TTL_SECONDS = 30 * 86_400  # 30 days
DEFAULT_MAX_FAILED_ATTEMPTS = 5
DEFAULT_RATE_WINDOW_SECONDS = 900.0  # 15 minutes
DEFAULT_MAX_REQ_FAILURES = 5

_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
}


def _hash_token(token: str) -> str:
    """Return a SHA-256 hex digest so raw bearer/refresh tokens are not stored on disk."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _normalize_url(url: str) -> str:
    return str(AnyHttpUrl(url)).removesuffix("/")


def _atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    """Atomically write JSON with owner-only permissions on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(path.parent),
        )
        tmp_path = Path(tmp_name)
        if os.name != "nt":
            os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _render_login_html(req_id: str, *, error: str | None = None) -> str:
    escaped_req = html.escape(req_id, quote=True)
    error_block = ""
    if error:
        error_block = f'<p class="err" role="alert">{html.escape(error)}</p>'
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Authorize GeminiWeb MCP</title>\n"
        "<style>\n"
        "body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}"
        ".card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:24px;"
        "width:100%;max-width:380px;box-shadow:0 10px 30px rgba(0,0,0,.35)}"
        "h1{font-size:1.15rem;margin:0 0 8px}"
        "p{font-size:.9rem;color:#94a3b8;margin:0 0 16px}"
        "label{display:block;font-size:.85rem;margin-bottom:6px;color:#cbd5e1}"
        "input[type=password]{width:100%;box-sizing:border-box;padding:10px 12px;"
        "border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f8fafc;font-size:1rem}"
        "button{margin-top:14px;width:100%;padding:10px 14px;border:0;border-radius:8px;"
        "background:#3b82f6;color:#fff;font-size:.95rem;font-weight:600;cursor:pointer}"
        "button:hover{background:#2563eb}"
        ".err{color:#fca5a5;background:#450a0a;border:1px solid #7f1d1d;"
        "padding:8px 10px;border-radius:8px;font-size:.85rem;margin-bottom:12px}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="card">\n'
        "<h1>Authorize Remote MCP</h1>\n"
        "<p>Enter your bridge passphrase to grant connector access.</p>\n"
        f"{error_block}\n"
        '<form method="post" action="/login" autocomplete="off">\n'
        f'<input type="hidden" name="req" value="{escaped_req}">\n'
        '<label for="passphrase">Passphrase</label>\n'
        '<input id="passphrase" name="passphrase" type="password" required autofocus>\n'
        '<button type="submit">Authorize</button>\n'
        "</form>\n"
        "</main>\n"
        "</body>\n"
        "</html>\n"
    )


def _render_error_html(title: str, message: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n"
        "<style>\n"
        "body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}"
        ".card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:24px;"
        "width:100%;max-width:380px}"
        "h1{font-size:1.1rem;margin:0 0 8px;color:#fca5a5}"
        "p{font-size:.9rem;color:#cbd5e1;margin:0}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="card">\n'
        f"<h1>{html.escape(title)}</h1>\n"
        f"<p>{html.escape(message)}</p>\n"
        "</main>\n"
        "</body>\n"
        "</html>\n"
    )


@dataclass(frozen=True)
class LoginResult:
    status_code: int
    redirect_url: str | None = None
    error: str | None = None


class PassphraseOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """Single-owner OAuth 2.1 provider authenticated by a local passphrase.

    Registered clients, access tokens (SHA-256 hashed), and refresh tokens
    (SHA-256 hashed) are persisted atomically with 0o600 permissions so remote
    connectors stay authorized across server restarts.
    """

    def __init__(
        self,
        *,
        passphrase: str,
        issuer_url: str,
        state_path: Path | None = None,
        resource_server_url: str | None = None,
        pending_ttl: float = DEFAULT_PENDING_TTL_SECONDS,
        auth_code_ttl: float = DEFAULT_AUTH_CODE_TTL_SECONDS,
        access_token_ttl: int = DEFAULT_ACCESS_TOKEN_TTL_SECONDS,
        refresh_token_ttl: int | None = DEFAULT_REFRESH_TOKEN_TTL_SECONDS,
        max_failed_attempts: int = DEFAULT_MAX_FAILED_ATTEMPTS,
        rate_window_seconds: float = DEFAULT_RATE_WINDOW_SECONDS,
        max_req_failures: int = DEFAULT_MAX_REQ_FAILURES,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        if not passphrase:
            raise ValueError("OAuth passphrase must be non-empty")
        self._passphrase = passphrase
        self.issuer_url = _normalize_url(issuer_url)
        if resource_server_url is not None and resource_server_url.strip():
            self.resource_server_url = _normalize_url(resource_server_url)
        else:
            self.resource_server_url = f"{self.issuer_url}/mcp"
        self.state_path = Path(state_path) if state_path is not None else None
        self.pending_ttl = float(pending_ttl)
        self.auth_code_ttl = float(auth_code_ttl)
        self.access_token_ttl = int(access_token_ttl)
        self.refresh_token_ttl = (
            int(refresh_token_ttl) if refresh_token_ttl is not None else None
        )
        self.max_failed_attempts = int(max_failed_attempts)
        self.rate_window_seconds = float(rate_window_seconds)
        self.max_req_failures = int(max_req_failures)
        self._now: Callable[[], float] = time_fn if time_fn is not None else time.time

        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._access_tokens: dict[str, dict[str, Any]] = {}
        self._refresh_tokens: dict[str, dict[str, Any]] = {}
        self.pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self._pending_failures: dict[str, int] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._failed_attempts: list[float] = []

        if self.state_path is not None and self.state_path.is_file():
            self._load()

    def _load(self) -> None:
        assert self.state_path is not None
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid OAuth state JSON in {self.state_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"OAuth state file {self.state_path} must contain a JSON object")

        now = self._now()
        clients_raw = raw.get("clients", {})
        if isinstance(clients_raw, dict):
            for client_id, info in clients_raw.items():
                if isinstance(client_id, str) and isinstance(info, dict):
                    self._clients[client_id] = OAuthClientInformationFull.model_validate(info)

        access_raw = raw.get("access_tokens", {})
        if isinstance(access_raw, dict):
            for digest, rec in access_raw.items():
                if not isinstance(digest, str) or not isinstance(rec, dict):
                    continue
                exp = rec.get("expires_at")
                if exp is not None and float(exp) < now:
                    continue
                self._access_tokens[digest] = dict(rec)

        refresh_raw = raw.get("refresh_tokens", {})
        if isinstance(refresh_raw, dict):
            for digest, rec in refresh_raw.items():
                if not isinstance(digest, str) or not isinstance(rec, dict):
                    continue
                exp = rec.get("expires_at")
                if exp is not None and float(exp) < now:
                    continue
                self._refresh_tokens[digest] = dict(rec)

    def _prune_tokens(self, now: float) -> bool:
        changed = False
        expired_access = [
            key
            for key, rec in self._access_tokens.items()
            if rec.get("expires_at") is not None and float(rec["expires_at"]) < now
        ]
        for key in expired_access:
            del self._access_tokens[key]
            changed = True

        expired_refresh = [
            key
            for key, rec in self._refresh_tokens.items()
            if rec.get("expires_at") is not None and float(rec["expires_at"]) < now
        ]
        for key in expired_refresh:
            del self._refresh_tokens[key]
            changed = True
        return changed

    def _prune_ephemeral(self, now: float) -> None:
        expired_pending = [
            req_id for req_id, (_cid, _params, exp) in self.pending.items() if exp <= now
        ]
        for req_id in expired_pending:
            self.pending.pop(req_id, None)
            self._pending_failures.pop(req_id, None)

        expired_codes = [
            code for code, rec in self._auth_codes.items() if rec.expires_at < now
        ]
        for code in expired_codes:
            self._auth_codes.pop(code, None)

        cutoff = now - self.rate_window_seconds
        self._failed_attempts = [ts for ts in self._failed_attempts if ts > cutoff]

    def _save(self) -> None:
        if self.state_path is None:
            return
        self._prune_tokens(self._now())
        payload = {
            "version": 1,
            "clients": {
                cid: info.model_dump(mode="json")
                for cid, info in self._clients.items()
            },
            "access_tokens": self._access_tokens,
            "refresh_tokens": self._refresh_tokens,
        }
        _atomic_write_json(self.state_path, payload, mode=0o600)

    def _validate_resource(self, resource: str | None) -> str:
        if resource is None or resource.strip() == "":
            return self.resource_server_url
        try:
            normalized = _normalize_url(resource)
        except ValidationError as exc:
            raise AuthorizeError(
                error="invalid_target",
                error_description=f"Invalid resource indicator: {resource!r}",
            ) from exc
        if normalized != self.resource_server_url:
            raise AuthorizeError(
                error="invalid_target",
                error_description=(
                    f"Resource {normalized!r} is not accepted by this server "
                    f"(expected {self.resource_server_url!r})"
                ),
            )
        return normalized

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self._clients[client_info.client_id] = client_info
        self._save()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        now = self._now()
        self._prune_ephemeral(now)
        self._validate_resource(params.resource)

        req_id = secrets.token_urlsafe(32)
        self.pending[req_id] = (client.client_id, params, now + self.pending_ttl)
        self._pending_failures[req_id] = 0
        return f"{self.issuer_url}/login?req={quote(req_id, safe='')}"

    def has_pending_request(self, req_id: str) -> bool:
        now = self._now()
        self._prune_ephemeral(now)
        return bool(req_id) and req_id in self.pending

    def verify_login(self, req_id: str, passphrase: str) -> LoginResult:
        """Verify a /login submission, enforcing global and per-request rate limits."""
        now = self._now()
        self._prune_ephemeral(now)

        if len(self._failed_attempts) >= self.max_failed_attempts:
            return LoginResult(
                status_code=429,
                error="Too many failed attempts. Please try again later.",
            )

        entry = self.pending.get(req_id)
        if entry is None:
            return LoginResult(
                status_code=400,
                error="Authorization request is missing or has expired.",
            )

        client_id, params, expires_at = entry
        if expires_at <= now:
            self.pending.pop(req_id, None)
            self._pending_failures.pop(req_id, None)
            return LoginResult(
                status_code=400,
                error="Authorization request has expired.",
            )

        matches = hmac.compare_digest(
            passphrase.encode("utf-8"),
            self._passphrase.encode("utf-8"),
        )
        if not matches:
            self._failed_attempts.append(now)
            failures = self._pending_failures.get(req_id, 0) + 1
            self._pending_failures[req_id] = failures
            if failures >= self.max_req_failures:
                self.pending.pop(req_id, None)
                self._pending_failures.pop(req_id, None)
                return LoginResult(
                    status_code=403,
                    error="Too many failed attempts for this authorization request.",
                )
            return LoginResult(
                status_code=401,
                error="Invalid passphrase.",
            )

        # Valid passphrase: consume pending request and mint single-use auth code.
        self.pending.pop(req_id, None)
        self._pending_failures.pop(req_id, None)

        client = self._clients.get(client_id)
        if client is None:
            return LoginResult(
                status_code=400,
                error="Client is no longer registered.",
            )

        effective_scopes = (
            list(params.scopes)
            if params.scopes is not None
            else (client.scope.split() if client.scope else ["mcp"])
        )
        effective_resource = (
            _normalize_url(params.resource)
            if params.resource and params.resource.strip()
            else self.resource_server_url
        )

        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=effective_scopes,
            expires_at=now + self.auth_code_ttl,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=effective_resource,
            subject="owner",
        )
        redirect_url = construct_redirect_uri(
            str(params.redirect_uri),
            code=code,
            state=params.state,
        )
        return LoginResult(status_code=302, redirect_url=redirect_url)

    def _issue_token_pair(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str,
        subject: str,
        now: float,
    ) -> OAuthToken:
        access_raw = secrets.token_urlsafe(32)
        refresh_raw = secrets.token_urlsafe(32)
        now_int = int(now)

        access_expires_at = now_int + self.access_token_ttl
        refresh_expires_at = (
            now_int + self.refresh_token_ttl
            if self.refresh_token_ttl is not None
            else None
        )

        self._access_tokens[_hash_token(access_raw)] = {
            "client_id": client_id,
            "scopes": list(scopes),
            "expires_at": access_expires_at,
            "resource": resource,
            "subject": subject,
        }
        self._refresh_tokens[_hash_token(refresh_raw)] = {
            "client_id": client_id,
            "scopes": list(scopes),
            "expires_at": refresh_expires_at,
            "resource": resource,
            "subject": subject,
        }
        self._save()

        return OAuthToken(
            access_token=access_raw,
            token_type="Bearer",
            expires_in=self.access_token_ttl,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_raw,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        now = self._now()
        self._prune_ephemeral(now)
        record = self._auth_codes.get(authorization_code)
        if record is None or record.client_id != client.client_id:
            return None
        if record.expires_at < now:
            self._auth_codes.pop(authorization_code, None)
            return None
        return record

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        now = self._now()
        self._prune_ephemeral(now)
        stored = self._auth_codes.pop(authorization_code.code, None)
        if stored is None or stored.client_id != client.client_id:
            raise TokenError(
                error="invalid_grant",
                error_description="Authorization code is invalid or already used",
            )
        if stored.expires_at < now:
            raise TokenError(
                error="invalid_grant",
                error_description="Authorization code has expired",
            )

        resource = stored.resource or self.resource_server_url
        return self._issue_token_pair(
            client_id=client.client_id,
            scopes=stored.scopes,
            resource=resource,
            subject=stored.subject or "owner",
            now=now,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        digest = _hash_token(refresh_token)
        rec = self._refresh_tokens.get(digest)
        if rec is None or rec.get("client_id") != client.client_id:
            return None
        exp = rec.get("expires_at")
        if exp is not None and float(exp) < self._now():
            del self._refresh_tokens[digest]
            self._save()
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=str(rec["client_id"]),
            scopes=list(rec.get("scopes") or []),
            expires_at=int(exp) if exp is not None else None,
            resource=rec.get("resource"),
            subject=rec.get("subject"),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        now = self._now()
        digest = _hash_token(refresh_token.token)
        rec = self._refresh_tokens.get(digest)
        if rec is None or rec.get("client_id") != client.client_id:
            raise TokenError(
                error="invalid_grant",
                error_description="Refresh token is invalid or revoked",
            )
        exp = rec.get("expires_at")
        if exp is not None and float(exp) < now:
            del self._refresh_tokens[digest]
            self._save()
            raise TokenError(
                error="invalid_grant",
                error_description="Refresh token has expired",
            )

        allowed_scopes = set(rec.get("scopes") or [])
        for scope in scopes:
            if scope not in allowed_scopes:
                raise TokenError(
                    error="invalid_scope",
                    error_description=f"Scope {scope!r} was not granted",
                )

        # Rotate refresh token (single-use).
        del self._refresh_tokens[digest]
        effective_scopes = list(scopes) if scopes else list(rec.get("scopes") or [])
        resource = rec.get("resource") or self.resource_server_url
        subject = rec.get("subject") or "owner"
        return self._issue_token_pair(
            client_id=client.client_id,
            scopes=effective_scopes,
            resource=resource,
            subject=subject,
            now=now,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        digest = _hash_token(token)
        rec = self._access_tokens.get(digest)
        if rec is None:
            return None
        exp = rec.get("expires_at")
        if exp is not None and float(exp) < self._now():
            del self._access_tokens[digest]
            self._save()
            return None
        return AccessToken(
            token=token,
            client_id=str(rec["client_id"]),
            scopes=list(rec.get("scopes") or []),
            expires_at=int(exp) if exp is not None else None,
            resource=rec.get("resource"),
            subject=rec.get("subject"),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        digest = _hash_token(token.token)
        changed = False
        if isinstance(token, AccessToken):
            if self._access_tokens.pop(digest, None) is not None:
                changed = True
        elif isinstance(token, RefreshToken):
            if self._refresh_tokens.pop(digest, None) is not None:
                changed = True
        if changed:
            self._save()


def register_login_routes(
    mcp_server: MCPServer,
    provider: PassphraseOAuthProvider,
) -> None:
    """Register GET and POST /login routes on the MCPServer."""

    @mcp_server.custom_route("/login", methods=["GET", "POST"], include_in_schema=False)
    async def login_handler(request: Request) -> Response:
        if request.method == "GET":
            req_id = request.query_params.get("req", "").strip()
            if not provider.has_pending_request(req_id):
                return HTMLResponse(
                    _render_error_html(
                        "Invalid Request",
                        "This authorization request is missing or has expired.",
                    ),
                    status_code=400,
                    headers=_SECURITY_HEADERS,
                )
            return HTMLResponse(
                _render_login_html(req_id),
                status_code=200,
                headers=_SECURITY_HEADERS,
            )

        form = await request.form()
        raw_req = form.get("req")
        if not isinstance(raw_req, str) or not raw_req.strip():
            raw_req = request.query_params.get("req", "")
        req_id = raw_req.strip() if isinstance(raw_req, str) else ""

        raw_pw = form.get("passphrase")
        passphrase = raw_pw if isinstance(raw_pw, str) else ""

        result = provider.verify_login(req_id, passphrase)
        if result.status_code == 302 and result.redirect_url is not None:
            return RedirectResponse(
                url=result.redirect_url,
                status_code=302,
                headers=_SECURITY_HEADERS,
            )
        if result.status_code == 401:
            return HTMLResponse(
                _render_login_html(req_id, error=result.error),
                status_code=401,
                headers=_SECURITY_HEADERS,
            )
        title = {
            400: "Invalid Request",
            403: "Authorization Blocked",
            429: "Too Many Attempts",
        }.get(result.status_code, "Authorization Error")
        return HTMLResponse(
            _render_error_html(title, result.error or "Authorization failed."),
            status_code=result.status_code,
            headers=_SECURITY_HEADERS,
        )

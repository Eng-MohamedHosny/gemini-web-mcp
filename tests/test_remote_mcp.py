"""Tests for remote MCP server (OAuth 2.1, HTTP routes, gatekeeper, and tools)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp.server.auth.provider import AccessToken, AuthorizationParams, AuthorizeError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gemini_web import __version__
from gemini_web.config import AppConfig
from gemini_web.control_bridge import ControlBridgeServer
from gemini_web.remote_mcp import (
    PassphraseOAuthProvider,
    build_asgi_app,
    create_remote_mcp_server,
    serve_remote_mcp,
)


def _pkce_pair(verifier: str = "test-pkce-verifier-0123456789abcdef0123456789") -> tuple[str, str]:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _tool_text(result: Any) -> str:
    """Extract text from MCPServer.call_tool return value."""
    return result.content[0].text


def _make_cfg(tmp_path: Path, **overrides: Any) -> AppConfig:
    defaults: dict[str, Any] = {
        "public_url": "https://example.test",
        "connector_name": "GeminiWebTest",
        "sandbox_mode": "none",
        "allow_network": False,
        "oauth_state_path": str(tmp_path / "oauth_state.json"),
        "passphrase_path": str(tmp_path / "passphrase"),
    }
    defaults.update(overrides)
    return AppConfig(**defaults)


def _init_git_repo(repo_dir: Path) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.test",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.test",
    }
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True, env=env)
    (repo_dir / "README.md").write_text("hello world\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        env=env,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    return sha


@pytest.mark.asyncio
async def test_health_and_no_auth_deprecation_warning(tmp_path: Path) -> None:
    bridge_srv = ControlBridgeServer()
    bridge = bridge_srv.make_inprocess_client()
    cfg = _make_cfg(tmp_path)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app = build_asgi_app(cfg, bridge, enable_oauth=True, passphrase="correct horse battery")

    mcp_warnings = [w for w in caught if "validate_token_resource" in str(w.message) or "Deprecation" in w.category.__name__]
    assert mcp_warnings == []

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://example.test",
    ) as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "version": __version__,
            "connector_name": "GeminiWebTest",
            "sandbox_mode": "none",
            "allow_network": False,
        }

        unauth = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers={"content-type": "application/json"},
        )
        assert unauth.status_code == 401
        assert "oauth-protected-resource/mcp" in unauth.headers.get("www-authenticate", "")

        prm = await client.get("/.well-known/oauth-protected-resource/mcp")
        assert prm.status_code == 200
        assert prm.json()["resource"].rstrip("/") == "https://example.test/mcp"

        as_meta = await client.get("/.well-known/oauth-authorization-server")
        assert as_meta.status_code == 200
        assert as_meta.json()["issuer"].rstrip("/") == "https://example.test"


@pytest.mark.asyncio
async def test_oauth_full_flow_persistence_rotation_and_revocation(tmp_path: Path) -> None:
    state_path = tmp_path / "oauth_state.json"
    bridge_srv = ControlBridgeServer()
    bridge = bridge_srv.make_inprocess_client()
    cfg = _make_cfg(tmp_path, oauth_state_path=str(state_path))
    passphrase = "super-secret-passphrase"

    app = build_asgi_app(cfg, bridge, enable_oauth=True, passphrase=passphrase)
    verifier, challenge = _pkce_pair()

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://example.test",
        ) as client:
            # Dynamic client registration.
            reg = await client.post(
                "/register",
                json={
                    "client_name": "Gemini Web Connector",
                    "redirect_uris": ["https://client.example/callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            assert reg.status_code == 201, reg.text
            reg_data = reg.json()
            client_id = reg_data["client_id"]
            client_secret = reg_data["client_secret"]

            # Authorization request redirects to /login?req=...
            auth_resp = await client.get(
                "/authorize",
                params={
                    "client_id": client_id,
                    "redirect_uri": "https://client.example/callback",
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "xyz-state",
                    "resource": "https://example.test/mcp",
                },
                follow_redirects=False,
            )
            assert auth_resp.status_code == 302
            login_url = auth_resp.headers["location"]
            assert login_url.startswith("https://example.test/login?req=")
            req_id = parse_qs(urlsplit(login_url).query)["req"][0]

            # GET /login renders form with security headers.
            form_page = await client.get("/login", params={"req": req_id})
            assert form_page.status_code == 200
            assert 'name="passphrase"' in form_page.text
            assert form_page.headers["cache-control"] == "no-store"
            assert form_page.headers["x-frame-options"] == "DENY"

            # Wrong passphrase returns 401.
            bad_login = await client.post(
                "/login",
                data={"req": req_id, "passphrase": "wrong"},
                follow_redirects=False,
            )
            assert bad_login.status_code == 401

            # Correct passphrase issues 302 redirect with code + state.
            ok_login = await client.post(
                "/login",
                data={"req": req_id, "passphrase": passphrase},
                follow_redirects=False,
            )
            assert ok_login.status_code == 302
            cb_parsed = urlsplit(ok_login.headers["location"])
            assert f"{cb_parsed.scheme}://{cb_parsed.netloc}{cb_parsed.path}" == "https://client.example/callback"
            cb_qs = parse_qs(cb_parsed.query)
            assert cb_qs["state"] == ["xyz-state"]
            auth_code = cb_qs["code"][0]

            # Pending request is single-use.
            reuse_req = await client.post(
                "/login",
                data={"req": req_id, "passphrase": passphrase},
                follow_redirects=False,
            )
            assert reuse_req.status_code == 400

            # Exchange authorization code for access + refresh tokens.
            tok_resp = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": "https://client.example/callback",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code_verifier": verifier,
                },
            )
            assert tok_resp.status_code == 200, tok_resp.text
            tokens = tok_resp.json()
            access_token = tokens["access_token"]
            refresh_token = tokens["refresh_token"]
            assert tokens["token_type"] == "Bearer"
            assert tokens["expires_in"] == 86400

            # Auth code cannot be replayed.
            replay = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": "https://client.example/callback",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code_verifier": verifier,
                },
            )
            assert replay.status_code == 400

            # Streamable HTTP /mcp accepts the minted Bearer token.
            mcp_init = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "1.0"},
                    },
                },
            )
            assert mcp_init.status_code == 200, mcp_init.text

            # Persistence file exists, is owner-only on POSIX, and does not contain raw tokens.
            assert state_path.is_file()
            raw_state = state_path.read_text(encoding="utf-8")
            assert access_token not in raw_state
            assert refresh_token not in raw_state
            if os.name != "nt":
                assert stat.S_IMODE(state_path.stat().st_mode) == 0o600

            # Reloading a fresh provider from disk preserves client + tokens.
            reloaded = PassphraseOAuthProvider(
                passphrase=passphrase,
                issuer_url="https://example.test",
                resource_server_url="https://example.test/mcp",
                state_path=state_path,
            )
            reloaded_client = await reloaded.get_client(client_id)
            assert reloaded_client is not None
            reloaded_access = await reloaded.load_access_token(access_token)
            assert reloaded_access is not None
            assert reloaded_access.client_id == client_id
            assert reloaded_access.subject == "owner"
            assert reloaded_access.resource == "https://example.test/mcp"

            # Refresh token rotation returns fresh pair and invalidates old refresh token.
            ref_resp = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert ref_resp.status_code == 200, ref_resp.text
            new_tokens = ref_resp.json()
            new_access = new_tokens["access_token"]
            new_refresh = new_tokens["refresh_token"]
            assert new_access != access_token
            assert new_refresh != refresh_token

            old_ref_retry = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert old_ref_retry.status_code == 400

            # Revoking the new access token causes /mcp to reject it.
            rev = await client.post(
                "/revoke",
                data={
                    "token": new_access,
                    "token_type_hint": "access_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert rev.status_code == 200

            denied = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {new_access}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            assert denied.status_code == 401


@pytest.mark.asyncio
async def test_oauth_rate_limit_lockout_and_resource_validation(tmp_path: Path) -> None:
    clock = [1_700_000_000.0]
    provider = PassphraseOAuthProvider(
        passphrase="right-password",
        issuer_url="https://example.test",
        resource_server_url="https://example.test/mcp",
        state_path=tmp_path / "oauth_state.json",
        time_fn=lambda: clock[0],
    )
    client = OAuthClientInformationFull(
        client_id="cid-1",
        redirect_uris=[AnyUrl("https://client.example/cb")],
    )
    await provider.register_client(client)

    _, challenge = _pkce_pair()

    # Mismatched resource indicator is rejected with invalid_target.
    with pytest.raises(AuthorizeError) as exc_info:
        await provider.authorize(
            client,
            AuthorizationParams(
                state="s",
                scopes=["mcp"],
                code_challenge=challenge,
                redirect_uri=AnyUrl("https://client.example/cb"),
                redirect_uri_provided_explicitly=True,
                resource="https://evil.example/mcp",
            ),
        )
    assert exc_info.value.error == "invalid_target"

    # Per-request lockout: 4 x 401, 5th -> 403 and pending deleted, 6th -> 429 global limit.
    auth_url = await provider.authorize(
        client,
        AuthorizationParams(
            state="s1",
            scopes=["mcp"],
            code_challenge=challenge,
            redirect_uri=AnyUrl("https://client.example/cb"),
            redirect_uri_provided_explicitly=True,
            resource="https://example.test/mcp",
        ),
    )
    req_id = parse_qs(urlsplit(auth_url).query)["req"][0]
    assert req_id in provider.pending

    for _ in range(4):
        res = provider.verify_login(req_id, "bad")
        assert res.status_code == 401
        assert req_id in provider.pending

    fifth = provider.verify_login(req_id, "bad")
    assert fifth.status_code == 403
    assert req_id not in provider.pending

    # Even a fresh request is now blocked with HTTP 429 (5 global failures in 15 min).
    auth_url_2 = await provider.authorize(
        client,
        AuthorizationParams(
            state="s2",
            scopes=["mcp"],
            code_challenge=challenge,
            redirect_uri=AnyUrl("https://client.example/cb"),
            redirect_uri_provided_explicitly=True,
            resource=None,
        ),
    )
    req_id_2 = parse_qs(urlsplit(auth_url_2).query)["req"][0]
    blocked = provider.verify_login(req_id_2, "right-password")
    assert blocked.status_code == 429

    # Advancing clock past 15-minute window clears global limit, but old pending (10 min TTL) expired.
    clock[0] += 901.0
    expired_req = provider.verify_login(req_id_2, "right-password")
    assert expired_req.status_code == 400

    # A brand new request succeeds after the rate-limit window expires.
    auth_url_3 = await provider.authorize(
        client,
        AuthorizationParams(
            state="s3",
            scopes=["mcp"],
            code_challenge=challenge,
            redirect_uri=AnyUrl("https://client.example/cb"),
            redirect_uri_provided_explicitly=True,
            resource=None,
        ),
    )
    req_id_3 = parse_qs(urlsplit(auth_url_3).query)["req"][0]
    ok = provider.verify_login(req_id_3, "right-password")
    assert ok.status_code == 302
    assert ok.redirect_url is not None

    # Wrong-resource token is rejected at /mcp with validate_token_resource=True.
    bad_tok_provider = PassphraseOAuthProvider(
        passphrase="right-password",
        issuer_url="https://example.test",
        resource_server_url="https://example.test/mcp",
        state_path=tmp_path / "oauth_state_2.json",
    )
    bad_tok_provider._access_tokens[hashlib.sha256(b"wrong-aud").hexdigest()] = {
        "client_id": "cid-1",
        "scopes": ["mcp"],
        "expires_at": int(time.time() + 3600),
        "resource": "https://other.example/mcp",
        "subject": "owner",
    }
    bad_tok_provider._save()
    loaded = await bad_tok_provider.load_access_token("wrong-aud")
    assert isinstance(loaded, AccessToken)

    bridge_srv = ControlBridgeServer()
    cfg = _make_cfg(tmp_path, oauth_state_path=str(tmp_path / "oauth_state_2.json"))
    app = build_asgi_app(cfg, bridge_srv.make_inprocess_client(), enable_oauth=True, passphrase="right-password")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://example.test",
    ) as http:
        resp = await http.post(
            "/mcp",
            headers={
                "Authorization": "Bearer wrong-aud",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_login_route_http_lockout_and_rate_limit(tmp_path: Path) -> None:
    bridge_srv = ControlBridgeServer()
    cfg = _make_cfg(tmp_path, oauth_state_path=str(tmp_path / "oauth_http_rl.json"))
    mcp_server, provider = create_remote_mcp_server(
        cfg, bridge_srv.make_inprocess_client(), enable_oauth=True, passphrase="correct-value"
    )
    assert provider is not None
    app = mcp_server.streamable_http_app(host="127.0.0.1")

    client_info = OAuthClientInformationFull(
        client_id="cid-http",
        redirect_uris=[AnyUrl("https://client.example/cb")],
    )
    await provider.register_client(client_info)
    _, challenge = _pkce_pair()
    login_url = await provider.authorize(
        client_info,
        AuthorizationParams(
            state="st",
            scopes=["mcp"],
            code_challenge=challenge,
            redirect_uri=AnyUrl("https://client.example/cb"),
            redirect_uri_provided_explicitly=True,
            resource="https://example.test/mcp",
        ),
    )
    req_id = parse_qs(urlsplit(login_url).query)["req"][0]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://example.test",
    ) as http:
        # Missing/unknown req returns 400.
        missing = await http.get("/login", params={"req": "does-not-exist"})
        assert missing.status_code == 400

        for _ in range(4):
            r = await http.post("/login", data={"req": req_id, "passphrase": "wrong"}, follow_redirects=False)
            assert r.status_code == 401
            assert r.headers["cache-control"] == "no-store"

        fifth = await http.post("/login", data={"req": req_id, "passphrase": "wrong"}, follow_redirects=False)
        assert fifth.status_code == 403
        assert req_id not in provider.pending

        sixth = await http.post("/login", data={"req": req_id, "passphrase": "wrong"}, follow_redirects=False)
        assert sixth.status_code == 429


@pytest.mark.asyncio
async def test_serve_remote_mcp_rejects_non_loopback(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    bridge_srv = ControlBridgeServer()
    bridge = bridge_srv.make_inprocess_client()

    for bad_host in ("0.0.0.0", "::", "localhost", "192.168.1.10"):
        with pytest.raises(ValueError, match="loopback"):
            await serve_remote_mcp(cfg, bridge, host=bad_host, port=0, enable_oauth=False)


@pytest.mark.asyncio
async def test_invalid_and_cancelled_run_token_rejected(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("hi\n", encoding="utf-8")

    bridge_srv = ControlBridgeServer()
    bridge = bridge_srv.make_inprocess_client()
    cfg = _make_cfg(tmp_path)
    mcp_server, _ = create_remote_mcp_server(cfg, bridge, enable_oauth=False)

    res_bad = _tool_text(await mcp_server.call_tool("read_file", {"run_token": "missing", "path": "hello.txt"}))
    assert "invalid, expired, or cancelled run_token" in res_bad

    res_empty = _tool_text(await mcp_server.call_tool("list_files", {"run_token": ""}))
    assert "invalid, expired, or cancelled run_token" in res_empty

    run = bridge_srv.register_run(session_id="s1", workspace_dir=str(ws), mode="agent", approval_policy="auto")
    await bridge_srv.cancel_run(run.run_token)

    res_cancelled = _tool_text(
        await mcp_server.call_tool("read_file", {"run_token": run.run_token, "path": "hello.txt"})
    )
    assert "invalid, expired, or cancelled run_token" in res_cancelled


@pytest.mark.asyncio
async def test_fs_and_git_tools_end_to_end(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("top secret\n", encoding="utf-8")

    head_sha = _init_git_repo(ws)
    (ws / "src").mkdir()
    (ws / "src" / "app.py").write_text("line1\nfoo = 1\nfoo = 2\nline4\n", encoding="utf-8")
    (ws / "src" / "crlf.txt").write_bytes(b"a = 1\r\nb = 2\r\n")
    (ws / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (ws / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (ws / "README.md").write_text("hello world\nmodified\n", encoding="utf-8")

    if hasattr(os, "symlink"):
        os.symlink(outside, ws / "escape_link.txt")

    events: list[dict[str, Any]] = []

    async def on_event(ev: dict[str, Any]) -> None:
        events.append(ev)

    bridge_srv = ControlBridgeServer()
    run = bridge_srv.register_run(
        session_id="s-fs",
        workspace_dir=str(ws),
        mode="agent",
        approval_policy="auto",
        event_cb=on_event,
    )
    cfg = _make_cfg(tmp_path)
    mcp_server, _ = create_remote_mcp_server(cfg, bridge_srv.make_inprocess_client(), enable_oauth=False)
    tok = run.run_token

    # list_files hides .env and lists src/
    tree = _tool_text(await mcp_server.call_tool("list_files", {"run_token": tok, "max_depth": 3}))
    assert "src/" in tree
    assert ".env" not in tree

    # read_file full and line range
    full = _tool_text(await mcp_server.call_tool("read_file", {"run_token": tok, "path": "src/app.py"}))
    assert "2: foo = 1" in full
    sliced = _tool_text(
        await mcp_server.call_tool("read_file", {"run_token": tok, "path": "src/app.py", "start_line": 2, "end_line": 3})
    )
    assert "1: line1" not in sliced
    assert "2: foo = 1" in sliced
    assert "3: foo = 2" in sliced

    # Secret and escape paths blocked
    secret_read = _tool_text(await mcp_server.call_tool("read_file", {"run_token": tok, "path": ".env"}))
    assert "sensitive file" in secret_read.lower()
    secret_write = _tool_text(
        await mcp_server.call_tool("write_file", {"run_token": tok, "path": ".env", "content": "x=1"})
    )
    assert "sensitive file" in secret_write.lower()
    escape_write = _tool_text(
        await mcp_server.call_tool("write_file", {"run_token": tok, "path": "../outside.txt", "content": "pwn"})
    )
    assert "escapes workspace" in escape_write.lower()
    assert outside.read_text(encoding="utf-8") == "top secret\n"

    if hasattr(os, "symlink"):
        sym_read = _tool_text(await mcp_server.call_tool("read_file", {"run_token": tok, "path": "escape_link.txt"}))
        assert "escapes workspace" in sym_read.lower()

    # search (with subdir prefix) and glob_files
    hits = _tool_text(await mcp_server.call_tool("search", {"run_token": tok, "pattern": "foo =", "path": "src"}))
    assert "src/app.py:2: foo = 1" in hits
    globbed = _tool_text(await mcp_server.call_tool("glob_files", {"run_token": tok, "pattern": "**/*.py"}))
    assert "src/app.py" in globbed
    bad_glob = _tool_text(await mcp_server.call_tool("glob_files", {"run_token": tok, "pattern": "../*.txt"}))
    assert "rejected" in bad_glob.lower()

    # edit_file: missing, ambiguous, exact, replace_all, empty, binary, CRLF preservation
    err_empty = _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": tok, "path": "src/app.py", "old_string": "", "new_string": "x"})
    )
    assert "non-empty" in err_empty
    err_missing = _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": tok, "path": "src/app.py", "old_string": "nope", "new_string": "x"})
    )
    assert "not found" in err_missing
    err_ambig = _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": tok, "path": "src/app.py", "old_string": "foo =", "new_string": "bar ="})
    )
    assert "matched 2 times" in err_ambig
    err_bin = _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": tok, "path": "img.png", "old_string": "PNG", "new_string": "JPG"})
    )
    assert "binary" in err_bin.lower()

    ok_edit = _tool_text(
        await mcp_server.call_tool(
            "edit_file",
            {"run_token": tok, "path": "src/app.py", "old_string": "foo = 1", "new_string": "baz = 10"},
        )
    )
    assert "1 replacement(s)" in ok_edit
    edit_end = [e for e in events if e["kind"] == "tool_end" and e["tool"] == "edit_file" and e["ok"]][-1]
    assert edit_end["diff"]["path"] == str((ws / "src" / "app.py").resolve())
    assert "foo = 1" in edit_end["diff"]["oldText"]
    assert "baz = 10" in edit_end["diff"]["newText"]

    ok_all = _tool_text(
        await mcp_server.call_tool(
            "edit_file",
            {
                "run_token": tok,
                "path": "src/app.py",
                "old_string": "1",
                "new_string": "9",
                "replace_all": True,
            },
        )
    )
    assert "2 replacement(s)" in ok_all
    assert "line9" in (ws / "src" / "app.py").read_text(encoding="utf-8")

    # CRLF preservation
    await mcp_server.call_tool(
        "edit_file",
        {"run_token": tok, "path": "src/crlf.txt", "old_string": "a = 1", "new_string": "a = 9"},
    )
    assert (ws / "src" / "crlf.txt").read_bytes() == b"a = 9\r\nb = 2\r\n"

    # write_file new (nested dirs) and overwrite
    created = _tool_text(
        await mcp_server.call_tool(
            "write_file",
            {"run_token": tok, "path": "nested/dir/new.txt", "content": "first\n"},
        )
    )
    assert "Created" in created
    create_end = [e for e in events if e["kind"] == "tool_end" and e["tool"] == "write_file" and e["ok"]][-1]
    assert create_end["diff"]["oldText"] is None
    assert create_end["diff"]["newText"] == "first\n"

    updated = _tool_text(
        await mcp_server.call_tool(
            "write_file",
            {"run_token": tok, "path": "nested/dir/new.txt", "content": "second\n"},
        )
    )
    assert "Updated" in updated
    update_end = [e for e in events if e["kind"] == "tool_end" and e["tool"] == "write_file" and e["ok"]][-1]
    assert update_end["diff"]["oldText"] == "first\n"
    assert update_end["diff"]["newText"] == "second\n"

    # git tools
    gs = _tool_text(await mcp_server.call_tool("git_status", {"run_token": tok}))
    assert "README.md" in gs
    gd = _tool_text(await mcp_server.call_tool("git_diff", {"run_token": tok}))
    assert "+modified" in gd
    gl = _tool_text(await mcp_server.call_tool("git_log", {"run_token": tok, "limit": 5}))
    assert "initial commit" in gl
    gsh = _tool_text(await mcp_server.call_tool("git_show", {"run_token": tok, "ref": head_sha}))
    assert "hello world" in gsh
    gsh_bad = _tool_text(await mcp_server.call_tool("git_show", {"run_token": tok, "ref": "--stat"}))
    assert "invalid git ref" in gsh_bad.lower()
    bad_range = _tool_text(
        await mcp_server.call_tool("read_file", {"run_token": tok, "path": "src/app.py", "start_line": 5, "end_line": 2})
    )
    assert "end_line" in bad_range
    bin_read = _tool_text(await mcp_server.call_tool("read_file", {"run_token": tok, "path": "img.png"}))
    assert "binary" in bin_read.lower()


@pytest.mark.asyncio
async def test_mode_enforcement_and_approval_policies(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "note.txt").write_text("alpha\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path)
    bridge_srv = ControlBridgeServer()
    mcp_server, _ = create_remote_mcp_server(cfg, bridge_srv.make_inprocess_client(), enable_oauth=False)

    # readonly blocks edit/write/shell/t3
    ro = bridge_srv.register_run(
        session_id="s-ro",
        workspace_dir=str(ws),
        mode="readonly",
        approval_policy="auto",
        t3_tools_available=True,
    )
    assert "alpha" in _tool_text(await mcp_server.call_tool("read_file", {"run_token": ro.run_token, "path": "note.txt"}))
    assert "readonly" in _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": ro.run_token, "path": "note.txt", "old_string": "alpha", "new_string": "beta"})
    )
    assert "readonly" in _tool_text(
        await mcp_server.call_tool("write_file", {"run_token": ro.run_token, "path": "x.txt", "content": "x"})
    )
    assert "readonly" in _tool_text(
        await mcp_server.call_tool("run_command", {"run_token": ro.run_token, "command": "echo hi"})
    )
    assert "readonly" in _tool_text(
        await mcp_server.call_tool("t3_delegate_task", {"run_token": ro.run_token, "task": "do work"})
    )

    # orchestrator blocks edit/write/shell, allows read + t3_delegate_task
    t3_calls: list[tuple[str, dict[str, Any]]] = []

    async def on_t3(name: str, args: dict[str, Any]) -> dict[str, Any]:
        t3_calls.append((name, args))
        return {"ok": True, "result": {"taskId": "task-123"}}

    orch = bridge_srv.register_run(
        session_id="s-orch",
        workspace_dir=str(ws),
        mode="orchestrator",
        approval_policy="auto",
        t3_tools_available=True,
        t3_call_cb=on_t3,
    )
    assert "alpha" in _tool_text(await mcp_server.call_tool("read_file", {"run_token": orch.run_token, "path": "note.txt"}))
    assert "orchestrator" in _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": orch.run_token, "path": "note.txt", "old_string": "alpha", "new_string": "beta"})
    )
    assert "orchestrator" in _tool_text(
        await mcp_server.call_tool("write_file", {"run_token": orch.run_token, "path": "x.txt", "content": "x"})
    )
    assert "orchestrator" in _tool_text(
        await mcp_server.call_tool("run_command", {"run_token": orch.run_token, "command": "echo hi"})
    )
    orch_t3 = _tool_text(await mcp_server.call_tool("t3_delegate_task", {"run_token": orch.run_token, "task": "implement feature"}))
    assert "task-123" in orch_t3
    assert t3_calls[0][0] == "delegate_task"

    # agent mode with t3_tools_available=False blocks t3 tools
    no_t3 = bridge_srv.register_run(
        session_id="s-no-t3",
        workspace_dir=str(ws),
        mode="agent",
        approval_policy="auto",
        t3_tools_available=False,
    )
    assert "not available" in _tool_text(
        await mcp_server.call_tool("t3_orchestrator_capabilities", {"run_token": no_t3.run_token})
    )

    # ask-writes prompts for edit, write, shell and respects deny
    prompts_writes: list[str] = []
    events_writes: list[dict[str, Any]] = []

    async def deny_all(payload: dict[str, Any]) -> tuple[bool, str]:
        prompts_writes.append(payload["tool_name"])
        return False, "user rejected"

    async def capture_ev(ev: dict[str, Any]) -> None:
        events_writes.append(ev)

    aw = bridge_srv.register_run(
        session_id="s-aw",
        workspace_dir=str(ws),
        mode="agent",
        approval_policy="ask-writes",
        permission_cb=deny_all,
        event_cb=capture_ev,
    )
    assert "Permission denied: user rejected" in _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": aw.run_token, "path": "note.txt", "old_string": "alpha", "new_string": "beta"})
    )
    assert "Permission denied: user rejected" in _tool_text(
        await mcp_server.call_tool("write_file", {"run_token": aw.run_token, "path": "new.txt", "content": "nope"})
    )
    assert "Permission denied: user rejected" in _tool_text(
        await mcp_server.call_tool("run_command", {"run_token": aw.run_token, "command": "echo no"})
    )
    # Secret path fails precheck without prompting permission.
    assert "sensitive file" in _tool_text(
        await mcp_server.call_tool("write_file", {"run_token": aw.run_token, "path": ".env", "content": "X=1"})
    ).lower()
    assert prompts_writes == ["edit_file", "write_file", "run_command"]
    assert (ws / "note.txt").read_text(encoding="utf-8") == "alpha\n"
    assert not (ws / "new.txt").exists()
    assert all(e["ok"] is False for e in events_writes if e["kind"] == "tool_end")

    # ask-shell auto-allows edit/write and prompts ONLY for run_command
    prompts_shell: list[str] = []

    async def deny_shell(payload: dict[str, Any]) -> tuple[bool, str]:
        prompts_shell.append(payload["tool_name"])
        return False, "no shell"

    ash = bridge_srv.register_run(
        session_id="s-ash",
        workspace_dir=str(ws),
        mode="agent",
        approval_policy="ask-shell",
        permission_cb=deny_shell,
    )
    assert "1 replacement(s)" in _tool_text(
        await mcp_server.call_tool("edit_file", {"run_token": ash.run_token, "path": "note.txt", "old_string": "alpha", "new_string": "beta"})
    )
    assert "Created" in _tool_text(
        await mcp_server.call_tool("write_file", {"run_token": ash.run_token, "path": "allowed.txt", "content": "yes\n"})
    )
    assert "Permission denied: no shell" in _tool_text(
        await mcp_server.call_tool("run_command", {"run_token": ash.run_token, "command": "echo blocked"})
    )
    assert prompts_shell == ["run_command"]
    assert (ws / "note.txt").read_text(encoding="utf-8") == "beta\n"


@pytest.mark.asyncio
async def test_run_command_execution_and_cancellation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "sub").mkdir()

    cfg = _make_cfg(tmp_path, sandbox_mode="none")
    bridge_srv = ControlBridgeServer()
    mcp_server, _ = create_remote_mcp_server(cfg, bridge_srv.make_inprocess_client(), enable_oauth=False)

    run = bridge_srv.register_run(
        session_id="s-sh",
        workspace_dir=str(ws),
        mode="agent",
        approval_policy="auto",
    )
    out = _tool_text(
        await mcp_server.call_tool(
            "run_command",
            {"run_token": run.run_token, "command": "echo hello_out && echo hello_err >&2 && pwd", "cwd": "sub"},
        )
    )
    assert "exit_code: 0" in out
    assert "status: completed" in out
    assert "hello_out" in out
    assert "hello_err" in out
    assert str((ws / "sub").resolve()) in out

    # Escaped cwd rejected.
    esc = _tool_text(
        await mcp_server.call_tool(
            "run_command",
            {"run_token": run.run_token, "command": "echo nope", "cwd": ".."},
        )
    )
    assert "escapes workspace" in esc.lower()

    # Instant cancellation via bridge.cancel_run().
    run_cancel = bridge_srv.register_run(
        session_id="s-sh-cancel",
        workspace_dir=str(ws),
        mode="agent",
        approval_policy="auto",
    )
    cmd_task = asyncio.create_task(
        mcp_server.call_tool(
            "run_command",
            {"run_token": run_cancel.run_token, "command": "sleep 30", "timeout": 30},
        )
    )
    await asyncio.sleep(0.15)
    assert await bridge_srv.cancel_run(run_cancel.run_token) is True
    cancelled_out = _tool_text(await asyncio.wait_for(cmd_task, timeout=5.0))
    assert "cancelled: true" in cancelled_out
    assert "status: cancelled" in cancelled_out


@pytest.mark.asyncio
async def test_t3_tools_forwarding_and_validation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    recorded: list[tuple[str, dict[str, Any]]] = []

    async def on_t3(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        recorded.append((tool_name, args))
        return {"ok": True, "result": {"echo_tool": tool_name, "echo_args": args}}

    cfg = _make_cfg(tmp_path)
    bridge_srv = ControlBridgeServer()
    run = bridge_srv.register_run(
        session_id="s-t3",
        workspace_dir=str(ws),
        mode="agent",
        approval_policy="auto",
        t3_tools_available=True,
        t3_call_cb=on_t3,
    )
    mcp_server, _ = create_remote_mcp_server(cfg, bridge_srv.make_inprocess_client(), enable_oauth=False)
    tok = run.run_token

    caps = json.loads(
        _tool_text(await mcp_server.call_tool("t3_orchestrator_capabilities", {"run_token": tok, "search": "claude"}))
    )
    assert caps["ok"] is True
    assert recorded[-1][0] == "orchestrator_capabilities"
    assert recorded[-1][1]["search"] == "claude"

    deleg = json.loads(
        _tool_text(
            await mcp_server.call_tool(
                "t3_delegate_task",
                {
                    "run_token": tok,
                    "task": "Write unit tests",
                    "role": "test",
                    "model": "claude-sonnet-5-5",
                    "provider_instance_id": "claudeAgent_2",
                    "options_json": '{"effort": "high"}',
                    "isolation": "worktree",
                    "mode": "wait",
                    "title": "Unit tests",
                },
            )
        )
    )
    assert deleg["ok"] is True
    assert recorded[-1][0] == "delegate_task"
    assert recorded[-1][1] == {
        "task": "Write unit tests",
        "role": "test",
        "isolation": "worktree",
        "mode": "wait",
        "title": "Unit tests",
        "toolSummary": "Unit tests",
        "target": {
            "model": "claude-sonnet-5-5",
            "providerInstanceId": "claudeAgent_2",
            "options": {"effort": "high"},
        },
    }

    # Explicit empty object "{}" is preserved under target.options.
    await mcp_server.call_tool(
        "t3_delegate_task",
        {"run_token": tok, "task": "Clear opts", "options_json": "{}"},
    )
    assert recorded[-1][1]["target"] == {"options": {}}

    # Invalid options_json rejected cleanly without calling bridge.
    before_count = len(recorded)
    bad_opts = _tool_text(
        await mcp_server.call_tool("t3_delegate_task", {"run_token": tok, "task": "x", "options_json": "[1,2]"})
    )
    assert "JSON object" in bad_opts
    bad_json = _tool_text(
        await mcp_server.call_tool("t3_delegate_task", {"run_token": tok, "task": "x", "options_json": "{nope"})
    )
    assert "invalid options_json" in bad_json
    assert len(recorded) == before_count

    status = json.loads(
        _tool_text(await mcp_server.call_tool("t3_task_status", {"run_token": tok, "task_id": "t-42"}))
    )
    assert status["ok"] is True
    assert recorded[-1] == ("task_status", {"taskId": "t-42", "toolSummary": "Check delegated task status"})

    cancelled = json.loads(
        _tool_text(await mcp_server.call_tool("t3_task_cancel", {"run_token": tok, "task_id": "t-42"}))
    )
    assert cancelled["ok"] is True
    assert recorded[-1] == ("task_cancel", {"taskId": "t-42", "toolSummary": "Cancel delegated task"})

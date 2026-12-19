"""Tests for gemini_web.control_bridge (in-process and loopback TCP IPC)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gemini_web.control_bridge import (
    BridgeClientProtocol,
    ControlBridgeClient,
    ControlBridgeServer,
    InProcessBridgeClient,
    RunContext,
)


def test_run_context_defaults() -> None:
    ctx = RunContext(run_token="tok", session_id="sess-1", workspace_dir="/tmp/ws")
    assert ctx.mode == "agent"
    assert ctx.approval_policy == "ask-writes"
    assert ctx.t3_tools_available is False
    assert ctx.cancelled is False
    assert isinstance(ctx.created_at, float)


@pytest.mark.asyncio
async def test_rejects_non_loopback_hosts() -> None:
    server = ControlBridgeServer()
    for bad_host in ("0.0.0.0", "::", "192.168.1.10", "example.com", "localhost"):
        with pytest.raises(ValueError, match="loopback"):
            await server.start(host=bad_host, port=0)
    assert not server.is_running

    with pytest.raises(ValueError, match="non-empty"):
        ControlBridgeServer(secret="")


@pytest.mark.asyncio
async def test_wrong_secret_and_unauthenticated_request_rejected() -> None:
    server = ControlBridgeServer()
    host, port = await server.start()
    try:
        client = ControlBridgeClient()
        with pytest.raises(PermissionError, match="unauthorized"):
            await client.connect(host, port, "wrong-secret")
        assert not client.is_connected

        # Raw TCP client sending an RPC frame before authenticating must be rejected.
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(
                (json.dumps({"type": "req", "req_id": "1", "method": "validate_run", "params": {"run_token": "x"}}) + "\n").encode()
            )
            await writer.drain()
            reply = json.loads((await asyncio.wait_for(reader.readline(), timeout=2.0)).decode())
            assert reply["type"] == "auth_error"
            assert reply["error"] == "unauthorized"
            eof = await asyncio.wait_for(reader.readline(), timeout=2.0)
            assert eof == b""
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_discovery_file_roundtrip_permissions_and_cleanup(tmp_path: Path) -> None:
    disc_file = tmp_path / "bridge" / "discovery.json"
    server = ControlBridgeServer()
    host, port = await server.start(discovery_file=disc_file)
    try:
        assert disc_file.is_file()
        data = json.loads(disc_file.read_text(encoding="utf-8"))
        assert data == {
            "host": host,
            "port": port,
            "secret": server.secret,
            "pid": os.getpid(),
        }
        if os.name != "nt":
            mode = stat.S_IMODE(disc_file.stat().st_mode)
            assert mode == 0o600

        client = await ControlBridgeClient.from_discovery_file(disc_file)
        try:
            assert client.is_connected
            ctx = server.register_run(
                session_id="sess-disc",
                workspace_dir=str(tmp_path),
                mode="orchestrator",
                approval_policy="ask-shell",
                t3_tools_available=True,
            )
            res = await client.validate_run(ctx.run_token)
            assert res == {
                "ok": True,
                "session_id": "sess-disc",
                "workspace_dir": str(tmp_path),
                "mode": "orchestrator",
                "approval_policy": "ask-shell",
                "t3_tools_available": True,
                "cancelled": False,
            }
        finally:
            await client.close()
    finally:
        await server.stop()

    assert not disc_file.exists()


@pytest.mark.asyncio
async def test_stop_preserves_discovery_file_owned_by_other_pid(tmp_path: Path) -> None:
    disc_file = tmp_path / "discovery.json"
    server = ControlBridgeServer()
    await server.start(discovery_file=disc_file)
    # Simulate another process having replaced the discovery file.
    disc_file.write_text(
        json.dumps({"host": "127.0.0.1", "port": 12345, "secret": "other", "pid": os.getpid() + 99999}),
        encoding="utf-8",
    )
    await server.stop()
    assert disc_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["inprocess", "tcp"])
async def test_bridge_contract_validate_events_permissions_and_t3(
    transport: str, tmp_path: Path
) -> None:
    server = ControlBridgeServer()
    client: BridgeClientProtocol
    tcp_client: ControlBridgeClient | None = None

    if transport == "inprocess":
        client = server.make_inprocess_client()
        assert isinstance(client, InProcessBridgeClient)
        assert isinstance(client, BridgeClientProtocol)
    else:
        host, port = await server.start()
        tcp_client = ControlBridgeClient()
        await tcp_client.connect(host, port, server.secret)
        client = tcp_client
        assert isinstance(client, BridgeClientProtocol)

    try:
        events: list[dict[str, Any]] = []
        perm_requests: list[dict[str, Any]] = []
        perm_behavior: dict[str, Any] = {"mode": "allow"}
        t3_calls: list[tuple[str, dict[str, Any]]] = []

        async def event_cb(event: dict[str, Any]) -> None:
            events.append(event)

        async def permission_cb(req: dict[str, Any]) -> tuple[bool, str]:
            perm_requests.append(req)
            mode = perm_behavior["mode"]
            if mode == "allow":
                return True, "user_approved"
            if mode == "deny":
                return False, "user_denied"
            if mode == "sleep":
                await asyncio.sleep(5.0)
                return True, "too_late"
            raise RuntimeError("permission boom")

        async def t3_call_cb(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            t3_calls.append((tool_name, arguments))
            if arguments.get("fail"):
                raise ValueError("delegate failed")
            if arguments.get("envelope_error"):
                return {"ok": False, "error": "quota_exceeded"}
            if arguments.get("envelope_ok"):
                return {"ok": True, "result": {"taskId": "t-env"}}
            return {"taskId": "t-123", "status": "queued"}

        # 1. Invalid token
        bad = await client.validate_run("nonexistent")
        assert bad["ok"] is False
        assert "error" in bad

        # 2. Valid run
        ctx = server.register_run(
            session_id="sess-1",
            workspace_dir=str(tmp_path),
            mode="agent",
            approval_policy="ask-writes",
            t3_tools_available=True,
            event_cb=event_cb,
            permission_cb=permission_cb,
            t3_call_cb=t3_call_cb,
        )
        assert server.get_run(ctx.run_token) is ctx
        assert await client.validate_run(ctx.run_token) == {
            "ok": True,
            "session_id": "sess-1",
            "workspace_dir": str(tmp_path),
            "mode": "agent",
            "approval_policy": "ask-writes",
            "t3_tools_available": True,
            "cancelled": False,
        }

        # 3. Streaming events
        e1 = {"kind": "tool_start", "tool_call_id": "c1", "tool": "write_file", "args": {"path": "a.py"}}
        e2 = {"kind": "progress", "text": "Writing a.py"}
        e3 = {"kind": "tool_end", "tool_call_id": "c1", "tool": "write_file", "ok": True, "preview": "ok", "diff": "+x"}
        await client.emit_event(ctx.run_token, e1)
        await client.emit_event(ctx.run_token, e2)
        await client.emit_event(ctx.run_token, e3)
        assert events == [e1, e2, e3]

        # 4. Permissions: allow, deny, error, timeout
        perm_behavior["mode"] = "allow"
        assert await client.request_permission(
            ctx.run_token,
            tool_call_id="c1",
            tool_name="write_file",
            title="Write a.py",
            args={"path": "a.py"},
            kind="edit",
        ) == (True, "user_approved")
        assert perm_requests[-1]["tool_call_id"] == "c1"
        assert perm_requests[-1]["session_id"] == "sess-1"

        perm_behavior["mode"] = "deny"
        assert await client.request_permission(
            ctx.run_token,
            tool_call_id="c2",
            tool_name="run_shell",
            title="Run rm",
            args={"cmd": "rm -rf /"},
            kind="execute",
        ) == (False, "user_denied")

        perm_behavior["mode"] = "error"
        allowed, reason = await client.request_permission(
            ctx.run_token,
            tool_call_id="c3",
            tool_name="write_file",
            title="Write b.py",
            args={},
            kind="edit",
        )
        assert allowed is False
        assert "permission boom" in reason

        perm_behavior["mode"] = "sleep"
        allowed, reason = await client.request_permission(
            ctx.run_token,
            tool_call_id="c4",
            tool_name="write_file",
            title="Slow perm",
            args={},
            kind="edit",
            timeout=0.1,
        )
        assert (allowed, reason) == (False, "permission_timeout")

        # 5. T3 tool forwarding: success, canonical envelope, disallowed, errors
        res = await client.call_t3_tool(ctx.run_token, "delegate_task", {"task": "do work"})
        assert res == {"ok": True, "result": {"taskId": "t-123", "status": "queued"}}

        res_env_ok = await client.call_t3_tool(ctx.run_token, "task_status", {"envelope_ok": True})
        assert res_env_ok == {"ok": True, "result": {"taskId": "t-env"}}

        res_env_err = await client.call_t3_tool(ctx.run_token, "orchestrator_capabilities", {"envelope_error": True})
        assert res_env_err == {"ok": False, "error": "quota_exceeded"}

        res_exc = await client.call_t3_tool(ctx.run_token, "task_cancel", {"fail": True})
        assert res_exc["ok"] is False
        assert "delegate failed" in res_exc["error"]

        res_disallowed = await client.call_t3_tool(ctx.run_token, "arbitrary_tool", {})
        assert res_disallowed["ok"] is False
        assert "disallowed_t3_tool" in res_disallowed["error"]

        assert len(t3_calls) == 4

        # 6. Cancel mid-wait permission immediately unblocks and fires cancel event
        cancel_ev = client.get_cancel_event(ctx.run_token)
        assert not cancel_ev.is_set()

        perm_behavior["mode"] = "sleep"
        perm_task = asyncio.create_task(
            client.request_permission(
                ctx.run_token,
                tool_call_id="c5",
                tool_name="write_file",
                title="Wait then cancel",
                args={},
                kind="edit",
                timeout=30.0,
            )
        )
        # Wait until the server callback actually begins running.
        await asyncio.sleep(0.05)

        # Also verify TCP connection is NOT head-of-line blocked by pending permission.
        mid_check = await asyncio.wait_for(client.validate_run(ctx.run_token), timeout=1.0)
        assert mid_check["ok"] is True
        assert mid_check["cancelled"] is False

        cancelled = await server.cancel_run(ctx.run_token)
        assert cancelled is True
        assert ctx.cancelled is True

        await asyncio.wait_for(cancel_ev.wait(), timeout=2.0)
        assert cancel_ev.is_set()

        allowed, reason = await asyncio.wait_for(perm_task, timeout=2.0)
        assert (allowed, reason) == (False, "run_cancelled")

        # Subsequent permission / T3 calls fail immediately with run_cancelled.
        assert await client.request_permission(
            ctx.run_token,
            tool_call_id="c6",
            tool_name="write_file",
            title="After cancel",
            args={},
            kind="edit",
        ) == (False, "run_cancelled")
        assert await client.call_t3_tool(ctx.run_token, "delegate_task", {}) == {
            "ok": False,
            "error": "run_cancelled",
        }

        # Unknown token cancel returns False; unregister cleans up.
        assert await server.cancel_run("missing-token") is False
        server.unregister_run(ctx.run_token)
        assert server.get_run(ctx.run_token) is None
        assert (await client.validate_run(ctx.run_token))["ok"] is False
    finally:
        if tcp_client is not None:
            await tcp_client.close()
        if server.is_running:
            await server.stop()


@pytest.mark.asyncio
async def test_tcp_cancel_before_get_cancel_event_and_multi_client_broadcast() -> None:
    server = ControlBridgeServer()
    host, port = await server.start()
    c1 = ControlBridgeClient()
    c2 = ControlBridgeClient()
    await c1.connect(host, port, server.secret)
    await c2.connect(host, port, server.secret)
    try:
        ctx = server.register_run(session_id="s-bcast", workspace_dir="/tmp")
        ev1 = c1.get_cancel_event(ctx.run_token)
        assert not ev1.is_set()

        await server.cancel_run(ctx.run_token)
        await asyncio.wait_for(ev1.wait(), timeout=2.0)

        # Even though c2 never called get_cancel_event beforehand, wait briefly
        # for push frame and verify get_cancel_event returns an already-set Event.
        for _ in range(40):
            ev2 = c2.get_cancel_event(ctx.run_token)
            if ev2.is_set():
                break
            await asyncio.sleep(0.025)
        assert c2.get_cancel_event(ctx.run_token).is_set()
    finally:
        await c1.close()
        await c2.close()
        await server.stop()


@pytest.mark.asyncio
async def test_client_disconnect_and_reconnect(tmp_path: Path) -> None:
    disc = tmp_path / "disc.json"
    server1 = ControlBridgeServer()
    await server1.start(discovery_file=disc)
    client = await ControlBridgeClient.from_discovery_file(disc)
    try:
        await server1.stop()
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(client.validate_run("tok"), timeout=2.0)
        assert not client.is_connected

        # Start a new server writing the same discovery file and reconnect cleanly.
        server2 = ControlBridgeServer()
        await server2.start(discovery_file=disc)
        try:
            await client.reconnect()
            assert client.is_connected
            ctx = server2.register_run(session_id="s-reconnect", workspace_dir=str(tmp_path))
            res = await client.validate_run(ctx.run_token)
            assert res["ok"] is True
            assert res["session_id"] == "s-reconnect"
        finally:
            await server2.stop()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_t3_unavailable_and_permission_no_handler() -> None:
    server = ControlBridgeServer()
    client = server.make_inprocess_client()

    ctx_ask = server.register_run(
        session_id="s-no-handlers",
        workspace_dir="/tmp",
        approval_policy="ask-writes",
    )
    assert await client.call_t3_tool(ctx_ask.run_token, "delegate_task", {}) == {
        "ok": False,
        "error": "t3_tools_unavailable",
    }
    assert await client.request_permission(
        ctx_ask.run_token,
        tool_call_id="p1",
        tool_name="write_file",
        title="No handler",
        args={},
        kind="edit",
    ) == (False, "no_permission_handler")

    ctx_auto = server.register_run(
        session_id="s-auto",
        workspace_dir="/tmp",
        approval_policy="auto",
    )
    assert await client.request_permission(
        ctx_auto.run_token,
        tool_call_id="p2",
        tool_name="write_file",
        title="Auto allowed",
        args={},
        kind="edit",
    ) == (True, "auto_approved")

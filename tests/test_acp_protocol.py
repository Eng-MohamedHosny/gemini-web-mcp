"""End-to-end protocol tests for ACPRunner and ACPServer (JSON-RPC 2.0, modes, diffs, permissions, fallback, cancel, T3)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from gemini_web.acp import ACP_MODES, ACPRunner, ACPServer, SessionStore
from gemini_web.browser.backend_base import Reply
from gemini_web.config import AVAILABLE_ACP_MODELS, AppConfig
from gemini_web.control_bridge import ControlBridgeServer
from gemini_web.remote_mcp.server import create_remote_mcp_server
from gemini_web.tunnel.health import check_local_health


@dataclass
class _FakeChat:
    model: str
    chat_url: str = "https://gemini.google.com/app/test-chat-1"

    def persist(self) -> dict[str, Any]:
        return {"chat_url": self.chat_url, "chat_id": "test-chat-1", "transport": "browser"}


@dataclass
class _FakePoolSession:
    session_id: str
    account_name: str
    workspace_dir: str
    model: str
    chat: _FakeChat
    transport: str = "browser"
    connector_ready: bool = True
    connector_name: str | None = "GeminiWeb"
    turns: int = 0
    ingest_ledger: dict[str, dict[str, Any]] = field(default_factory=dict)


class _FakeAccountPool:
    def __init__(
        self,
        *,
        connector_ready: bool = True,
        send_handler: Any = None,
    ) -> None:
        self.connector_ready = connector_ready
        self.send_handler = send_handler
        self.sessions: dict[str, _FakePoolSession] = {}
        self.create_calls: list[dict[str, Any]] = []
        self.send_calls: list[dict[str, Any]] = []
        self.closed = False
        self._counter = 0

    async def create_session(
        self,
        workspace_dir: str,
        model: str | None = None,
        account_name: str | None = None,
        *,
        prefer_connector: bool = False,
        connector_required: bool = False,
    ) -> _FakePoolSession:
        del account_name, connector_required
        self._counter += 1
        sid = f"neon-fake-{self._counter}"
        self.create_calls.append(
            {
                "workspace_dir": workspace_dir,
                "model": model,
                "prefer_connector": prefer_connector,
            }
        )
        sess = _FakePoolSession(
            session_id=sid,
            account_name="acc-1",
            workspace_dir=workspace_dir,
            model=model or "neon",
            chat=_FakeChat(model=model or "neon", chat_url=f"https://gemini.google.com/app/{sid}"),
            connector_ready=self.connector_ready,
            connector_name="GeminiWeb" if self.connector_ready else None,
        )
        self.sessions[sid] = sess
        return sess

    async def get_or_restore_session(self, session_id: str) -> _FakePoolSession:
        if session_id not in self.sessions:
            raise KeyError(f"Unknown session_id: {session_id}")
        return self.sessions[session_id]

    async def send_staged(
        self,
        session_id: str,
        prompt: str,
        *,
        attachments: list[Any] | None = None,
        thinking_level: str | None = None,
        timeout: float = 300.0,
        ingest_mode: str = "auto",
        max_ingest_mb: float = 2.5,
        connector_name: str | None = None,
        attach_connector: bool = False,
        cancel_event: asyncio.Event | None = None,
        progress_cb: Any = None,
    ) -> tuple[Reply, _FakePoolSession, bool]:
        del timeout, ingest_mode, max_ingest_mb
        sess = self.sessions[session_id]
        call = {
            "session_id": session_id,
            "prompt": prompt,
            "attachments": attachments,
            "thinking_level": thinking_level,
            "connector_name": connector_name,
            "attach_connector": attach_connector,
            "cancel_event": cancel_event,
            "progress_cb": progress_cb,
        }
        self.send_calls.append(call)
        if self.send_handler is None:
            return Reply(text="ok"), sess, False
        reply = await self.send_handler(call, sess)
        sess.turns += 1
        return reply, sess, False

    async def aclose(self) -> None:
        self.closed = True


class _FakeT3Proxy:
    def __init__(self, handler: Any = None) -> None:
        self.is_connected = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler
        self.closed = False

    async def connect(self, server_spec: dict[str, Any], *, timeout: float = 15.0) -> bool:
        del server_spec, timeout
        self.is_connected = True
        return True

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        del timeout
        self.calls.append((tool_name, dict(arguments)))
        if self._handler is not None:
            return await self._handler(tool_name, arguments)
        return {"ok": True, "result": {"tool": tool_name}}

    async def aclose(self) -> None:
        self.closed = True
        self.is_connected = False


def _extract_run_token(prompt: str) -> str:
    for line in prompt.splitlines():
        if line.startswith("run_token:"):
            return line.split(":", 1)[1].strip()
        if 'run_token="' in line:
            part = line.split('run_token="', 1)[1]
            return part.split('"', 1)[0]
    raise AssertionError(f"Could not find run_token in prompt:\n{prompt}")


def _extract_mcp_text(result: Any) -> str:
    content = getattr(result, "content", None)
    if isinstance(content, list):
        return _extract_mcp_text(content)
    if isinstance(result, str):
        return result
    if isinstance(result, tuple) and result:
        return _extract_mcp_text(result[0])
    if isinstance(result, list):
        parts: list[str] = []
        for item in result:
            text = getattr(item, "text", None)
            if isinstance(text, str):
                parts.append(text)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(result)


async def _wait_for_response(
    out_q: asyncio.Queue[dict[str, Any]],
    req_id: int,
    updates: list[dict[str, Any]] | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        assert remaining > 0, f"Timed out waiting for response id={req_id}"
        msg = await asyncio.wait_for(out_q.get(), timeout=remaining)
        if msg.get("id") == req_id and "method" not in msg:
            return msg
        if updates is not None:
            updates.append(msg)


def _make_cfg(tmp_path: Path, *, public_url: str = "https://neon.example.ts.net", port: int = 0) -> AppConfig:
    return AppConfig(
        port=port,
        control_port=0,
        public_url=public_url,
        connector_name="GeminiWeb",
        default_model="neon-medium",
        default_mode="agent",
        approval_policy="ask-writes",
        sandbox_mode="none",
        accounts_path=str(tmp_path / "accounts.json"),
        sessions_path=str(tmp_path / "acp_sessions.json"),
        local_sessions_path=str(tmp_path / "sessions.json"),
        oauth_state_path=str(tmp_path / "oauth_state.json"),
        passphrase_path=str(tmp_path / "passphrase"),
    )


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.asyncio
async def test_initialize_authenticate_and_raw_stdio_streams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = _make_cfg(tmp_path, public_url="")
    pool = _FakeAccountPool(connector_ready=False)
    runner = ACPRunner(cfg, pool=pool, auto_start_remote_mcp=False)

    raw_in = io.BytesIO(
        (
            'not-valid-json\n'
            '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1}}\n'
            '{"jsonrpc":"2.0","id":2,"method":"authenticate","params":{}}\n'
            '{"jsonrpc":"2.0","id":3,"method":"unknown/method","params":{}}\n'
        ).encode("utf-8")
    )
    raw_out = io.BytesIO()
    server = ACPServer(cfg, runner=runner, input_stream=raw_in, output_stream=raw_out)
    await server.run()

    lines = [json.loads(ln) for ln in raw_out.getvalue().decode("utf-8").splitlines() if ln.strip()]
    by_id = {m["id"]: m for m in lines if m.get("id") is not None}
    parse_errs = [m for m in lines if m.get("id") is None and m.get("error", {}).get("code") == -32700]

    assert len(parse_errs) == 1
    assert by_id[1]["result"]["protocolVersion"] == 1
    assert by_id[1]["result"]["agentCapabilities"]["loadSession"] is True
    assert by_id[1]["result"]["agentCapabilities"]["promptCapabilities"] == {
        "image": True,
        "audio": False,
        "embeddedContext": True,
    }
    assert by_id[1]["result"]["agentInfo"]["name"] == "gemini-web"
    assert by_id[2]["result"] == {}
    assert by_id[3]["error"]["code"] == -32601


@pytest.mark.asyncio
async def test_session_lifecycle_modes_models_and_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    cfg = _make_cfg(tmp_path, public_url="")
    pool = _FakeAccountPool(connector_ready=False)
    runner = ACPRunner(cfg, pool=pool, auto_start_remote_mcp=False)

    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    try:
        # session/new
        await in_q.put({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws1)}})
        res_new = await _wait_for_response(out_q, 1)
        sid = res_new["result"]["sessionId"]
        assert res_new["result"]["models"]["currentModelId"] == "neon-medium"
        assert res_new["result"]["models"]["availableModels"] == AVAILABLE_ACP_MODELS
        assert res_new["result"]["modes"]["currentModeId"] == "agent"
        assert res_new["result"]["modes"]["availableModes"] == ACP_MODES

        # session/set_mode emits current_mode_update
        updates: list[dict[str, Any]] = []
        await in_q.put({"jsonrpc": "2.0", "id": 2, "method": "session/set_mode", "params": {"sessionId": sid, "modeId": "orchestrator"}})
        res_mode = await _wait_for_response(out_q, 2, updates)
        assert res_mode["result"] == {}
        mode_updates = [
            u for u in updates
            if u.get("method") == "session/update"
            and u["params"]["update"].get("sessionUpdate") == "current_mode_update"
        ]
        assert len(mode_updates) == 1
        assert mode_updates[0]["params"]["sessionId"] == sid
        assert mode_updates[0]["params"]["update"]["currentModeId"] == "orchestrator"

        # invalid mode rejected
        await in_q.put({"jsonrpc": "2.0", "id": 3, "method": "session/set_mode", "params": {"sessionId": sid, "modeId": "root"}})
        res_bad_mode = await _wait_for_response(out_q, 3)
        assert res_bad_mode["error"]["code"] == -32602

        # session/set_model valid + invalid
        await in_q.put({"jsonrpc": "2.0", "id": 4, "method": "session/set_model", "params": {"sessionId": sid, "modelId": "neon-high"}})
        res_model = await _wait_for_response(out_q, 4)
        assert res_model["result"] == {}

        await in_q.put({"jsonrpc": "2.0", "id": 5, "method": "session/set_model", "params": {"sessionId": sid, "modelId": "bogus-model"}})
        res_bad_model = await _wait_for_response(out_q, 5)
        assert res_bad_model["error"]["code"] == -32602

        # Persist verified on disk
        persisted = SessionStore(cfg.resolved_sessions_path()).get(sid)
        assert persisted is not None
        assert persisted.mode == "orchestrator"
        assert persisted.model == "neon-high"

        # Clear memory cache and verify session/load, session/resume, unstable_resumeSession
        server._sessions.clear()
        await in_q.put({"jsonrpc": "2.0", "id": 6, "method": "session/load", "params": {"sessionId": sid, "cwd": str(ws2)}})
        res_load = await _wait_for_response(out_q, 6)
        assert res_load["result"]["sessionId"] == sid
        assert res_load["result"]["modes"]["currentModeId"] == "orchestrator"
        assert res_load["result"]["models"]["currentModelId"] == "neon-high"
        assert SessionStore(cfg.resolved_sessions_path()).get(sid).cwd == str(ws2.resolve())

        for req_id, method in ((7, "session/resume"), (8, "unstable_resumeSession")):
            await in_q.put({"jsonrpc": "2.0", "id": req_id, "method": method, "params": {"sessionId": sid}})
            res = await _wait_for_response(out_q, req_id)
            assert res["result"]["sessionId"] == sid

        # Unknown / invalid sessionId
        await in_q.put({"jsonrpc": "2.0", "id": 9, "method": "session/load", "params": {"sessionId": "missing-session"}})
        assert (await _wait_for_response(out_q, 9))["error"]["code"] == -32002

        await in_q.put({"jsonrpc": "2.0", "id": 10, "method": "session/load", "params": {"sessionId": "../bad"}})
        assert (await _wait_for_response(out_q, 10))["error"]["code"] == -32602
    finally:
        await in_q.put(None)
        await task


@pytest.mark.asyncio
async def test_connector_edit_file_allow_once_emits_permission_and_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "app.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path)
    bridge = ControlBridgeServer()
    mcp_server, _ = create_remote_mcp_server(
        cfg,
        bridge.make_inprocess_client(),
        enable_oauth=False,
    )
    tool_results: list[str] = []

    async def _send_handler(call: dict[str, Any], sess: _FakePoolSession) -> Reply:
        del sess
        run_token = _extract_run_token(call["prompt"])
        res = await mcp_server.call_tool(
            "edit_file",
            {
                "run_token": run_token,
                "path": "app.py",
                "old_string": "VALUE = 1",
                "new_string": "VALUE = 42",
            },
        )
        text = _extract_mcp_text(res)
        tool_results.append(text)
        return Reply(text="Updated VALUE to 42.")

    pool = _FakeAccountPool(connector_ready=True, send_handler=_send_handler)
    runner = ACPRunner(cfg, pool=pool, bridge=bridge, auto_start_remote_mcp=False)
    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    try:
        await in_q.put({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})
        sid = (await _wait_for_response(out_q, 1))["result"]["sessionId"]

        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Set VALUE to 42"}]},
            }
        )

        messages: list[dict[str, Any]] = []
        perm_req: dict[str, Any] | None = None
        prompt_resp: dict[str, Any] | None = None

        while prompt_resp is None:
            msg = await asyncio.wait_for(out_q.get(), timeout=5.0)
            messages.append(msg)
            if msg.get("method") == "session/request_permission":
                perm_req = msg
                assert msg["params"]["sessionId"] == sid
                assert msg["params"]["toolCall"]["kind"] == "edit"
                assert msg["params"]["toolCall"]["status"] == "pending"
                option_ids = [o["optionId"] for o in msg["params"]["options"]]
                assert option_ids == ["allow_once", "allow_always", "reject_once"]
                await in_q.put(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
                    }
                )
            elif msg.get("id") == 2 and "method" not in msg:
                prompt_resp = msg

        assert perm_req is not None
        assert prompt_resp["result"] == {"stopReason": "end_turn"}
        assert target.read_text(encoding="utf-8") == "VALUE = 42\n"
        assert "Edited app.py" in tool_results[0]
        assert pool.send_calls[0]["attach_connector"] is True
        assert pool.send_calls[0]["connector_name"] == "GeminiWeb"

        updates = [m["params"]["update"] for m in messages if m.get("method") == "session/update"]
        tool_starts = [u for u in updates if u.get("sessionUpdate") == "tool_call"]
        tool_ends = [u for u in updates if u.get("sessionUpdate") == "tool_call_update"]
        msg_chunks = [u for u in updates if u.get("sessionUpdate") == "agent_message_chunk"]

        assert len(tool_starts) == 1
        assert tool_starts[0]["kind"] == "edit"
        assert tool_starts[0]["locations"] == [{"path": str(target.resolve())}]

        assert len(tool_ends) == 1
        assert tool_ends[0]["status"] == "completed"
        diff = tool_ends[0]["content"][0]
        assert diff == {
            "type": "diff",
            "path": str(target.resolve()),
            "oldText": "VALUE = 1\n",
            "newText": "VALUE = 42\n",
        }

        assert len(msg_chunks) == 1
        assert "Updated VALUE to 42." in msg_chunks[0]["content"]["text"]
        assert "Chat: https://gemini.google.com/app/neon-fake-1" in msg_chunks[0]["content"]["text"]
    finally:
        await in_q.put(None)
        await task


@pytest.mark.asyncio
async def test_permission_allow_always_and_reject_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "notes.txt"
    target.write_text("v0\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path)
    bridge = ControlBridgeServer()
    mcp_server, _ = create_remote_mcp_server(
        cfg,
        bridge.make_inprocess_client(),
        enable_oauth=False,
    )
    tool_outputs: list[str] = []
    turn_idx = {"n": 0}

    async def _send_handler(call: dict[str, Any], sess: _FakePoolSession) -> Reply:
        del sess
        turn_idx["n"] += 1
        run_token = _extract_run_token(call["prompt"])
        if turn_idx["n"] == 1:
            res = await mcp_server.call_tool(
                "edit_file",
                {"run_token": run_token, "path": "notes.txt", "old_string": "v0", "new_string": "v1"},
            )
            tool_outputs.append(_extract_mcp_text(res))
            return Reply(text="done 1")
        if turn_idx["n"] == 2:
            res = await mcp_server.call_tool(
                "edit_file",
                {"run_token": run_token, "path": "notes.txt", "old_string": "v1", "new_string": "v2"},
            )
            tool_outputs.append(_extract_mcp_text(res))
            return Reply(text="done 2")
        res = await mcp_server.call_tool(
            "write_file",
            {"run_token": run_token, "path": "blocked.txt", "content": "nope\n"},
        )
        tool_outputs.append(_extract_mcp_text(res))
        return Reply(text="done 3")

    pool = _FakeAccountPool(connector_ready=True, send_handler=_send_handler)
    runner = ACPRunner(cfg, pool=pool, bridge=bridge, auto_start_remote_mcp=False)
    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    async def _run_prompt(req_id: int, sid: str, text: str, reply_option: str | None) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
            }
        )
        msgs: list[dict[str, Any]] = []
        perm_count = 0
        while True:
            msg = await asyncio.wait_for(out_q.get(), timeout=5.0)
            msgs.append(msg)
            if msg.get("method") == "session/request_permission":
                perm_count += 1
                assert reply_option is not None, "Unexpected permission prompt"
                await in_q.put(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {"outcome": {"outcome": "selected", "optionId": reply_option}},
                    }
                )
            elif msg.get("id") == req_id and "method" not in msg:
                return msg, msgs, perm_count

    try:
        await in_q.put({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})
        sid = (await _wait_for_response(out_q, 1))["result"]["sessionId"]

        # Turn 1: edit_file -> allow_always
        resp1, _, perms1 = await _run_prompt(2, sid, "edit 1", "allow_always")
        assert resp1["result"] == {"stopReason": "end_turn"}
        assert perms1 == 1
        assert target.read_text(encoding="utf-8") == "v1\n"

        # Turn 2: edit_file -> auto-approved without nagging!
        resp2, _, perms2 = await _run_prompt(3, sid, "edit 2", None)
        assert resp2["result"] == {"stopReason": "end_turn"}
        assert perms2 == 0
        assert target.read_text(encoding="utf-8") == "v2\n"
        assert pool.send_calls[1]["attach_connector"] is False

        # Turn 3: write_file (different tool) -> reject_once denies without modifying disk
        resp3, msgs3, perms3 = await _run_prompt(4, sid, "write blocked", "reject_once")
        assert resp3["result"] == {"stopReason": "end_turn"}
        assert perms3 == 1
        assert not (ws / "blocked.txt").exists()
        assert "user_rejected" in tool_outputs[2]
        ends3 = [
            m["params"]["update"]
            for m in msgs3
            if m.get("method") == "session/update"
            and m["params"]["update"].get("sessionUpdate") == "tool_call_update"
        ]
        assert ends3[0]["status"] == "failed"
    finally:
        await in_q.put(None)
        await task


@pytest.mark.asyncio
async def test_prompt_blocks_attachments_and_concurrent_prompt_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    linked = ws / "spec.md"
    linked.write_text("# spec\n", encoding="utf-8")

    started = asyncio.Event()
    release = asyncio.Event()

    async def _send_handler(call: dict[str, Any], sess: _FakePoolSession) -> Reply:
        del sess
        started.set()
        await release.wait()
        return Reply(text=f"saw {len(call['attachments'] or [])} attachment(s)")

    cfg = _make_cfg(tmp_path, public_url="")
    pool = _FakeAccountPool(connector_ready=False, send_handler=_send_handler)
    runner = ACPRunner(cfg, pool=pool, auto_start_remote_mcp=False)
    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    try:
        await in_q.put({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})
        sid = (await _wait_for_response(out_q, 1))["result"]["sessionId"]

        img_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [
                        {"type": "text", "text": "Review attachments"},
                        {"type": "resource_link", "uri": linked.as_uri(), "name": "spec.md"},
                        {"type": "resource", "resource": {"uri": "mem://doc.txt", "text": "inline ctx"}},
                        {"type": "image", "data": img_b64, "mimeType": "image/png"},
                    ],
                },
            }
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        # Concurrent prompt on same session must fail with -32000
        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "overlap"}]},
            }
        )
        overlap_resp = await _wait_for_response(out_q, 3)
        assert overlap_resp["error"]["code"] == -32000

        release.set()
        final_resp = await _wait_for_response(out_q, 2)
        assert final_resp["result"] == {"stopReason": "end_turn"}

        call = pool.send_calls[0]
        assert "Review attachments" in call["prompt"]
        assert "inline ctx" in call["prompt"]
        assert len(call["attachments"]) == 2
        assert call["attachments"][0].path == linked
    finally:
        release.set()
        await in_q.put(None)
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("mode_case", ["local_only", "no_public_url"])
async def test_local_fallback_engine_explore_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode_case: str,
) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "hello.py").write_text("SECRET_GREETING = 'marhaba'\n", encoding="utf-8")

    public_url = "https://neon.example.ts.net" if mode_case == "local_only" else ""
    cfg = _make_cfg(tmp_path, public_url=public_url)
    step = {"n": 0}

    async def _send_handler(call: dict[str, Any], sess: _FakePoolSession) -> Reply:
        del sess
        step["n"] += 1
        assert call["connector_name"] is None
        if step["n"] == 1:
            assert "<t3_code_instructions>" not in call["prompt"]
            assert "Check hello.py" in call["prompt"]
            return Reply(text='Need file:\n```neon-request\n{"need_files": ["hello.py"]}\n```')
        assert "marhaba" in call["prompt"]
        return Reply(text="Found SECRET_GREETING = 'marhaba'.")

    pool = _FakeAccountPool(connector_ready=(mode_case == "local_only"), send_handler=_send_handler)
    runner = ACPRunner(cfg, pool=pool, local_only=(mode_case == "local_only"), auto_start_remote_mcp=False)
    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    try:
        await in_q.put({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})
        sid = (await _wait_for_response(out_q, 1))["result"]["sessionId"]

        updates: list[dict[str, Any]] = []
        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [
                        {
                            "type": "text",
                            "text": "<t3_code_instructions>huge boilerplate</t3_code_instructions>\nCheck hello.py",
                        }
                    ],
                },
            }
        )
        resp = await _wait_for_response(out_q, 2, updates)
        assert resp["result"] == {"stopReason": "end_turn"}

        session = SessionStore(cfg.resolved_sessions_path()).get(sid)
        assert session is not None
        assert session.engine == "local_fallback"
        assert session.turns == 1

        payloads = [u["params"]["update"] for u in updates if u.get("method") == "session/update"]
        thoughts = [p["content"]["text"] for p in payloads if p.get("sessionUpdate") == "agent_thought_chunk"]
        assert any("Local Read-Only Fallback Engine" in t for t in thoughts)

        tool_starts = [p for p in payloads if p.get("sessionUpdate") == "tool_call"]
        tool_ends = [p for p in payloads if p.get("sessionUpdate") == "tool_call_update"]
        assert len(tool_starts) == 1
        assert tool_starts[0]["kind"] == "read"
        assert len(tool_ends) == 1
        assert tool_ends[0]["status"] == "completed"

        answers = [p["content"]["text"] for p in payloads if p.get("sessionUpdate") == "agent_message_chunk"]
        assert any("marhaba" in a for a in answers)
    finally:
        await in_q.put(None)
        await task


@pytest.mark.asyncio
async def test_session_cancel_cancels_browser_and_running_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    cfg = _make_cfg(tmp_path)
    bridge = ControlBridgeServer()
    mcp_server, _ = create_remote_mcp_server(
        cfg,
        bridge.make_inprocess_client(),
        enable_oauth=False,
    )

    tool_started = asyncio.Event()
    tool_cancelled = asyncio.Event()
    cmd_tasks: list[asyncio.Task[Any]] = []
    cmd_results: list[str] = []

    async def _send_handler(call: dict[str, Any], sess: _FakePoolSession) -> Reply:
        del sess
        run_token = _extract_run_token(call["prompt"])

        async def _watch_cmd() -> None:
            res = await mcp_server.call_tool(
                "run_command",
                {
                    "run_token": run_token,
                    "command": f'"{sys.executable}" -c "import time; time.sleep(30)"',
                    "timeout": 30,
                },
            )
            txt = _extract_mcp_text(res)
            cmd_results.append(txt)
            if "cancelled: true" in txt:
                tool_cancelled.set()

        cmd_task = asyncio.create_task(_watch_cmd())
        cmd_tasks.append(cmd_task)
        tool_started.set()
        await asyncio.sleep(30)
        return Reply(text="should not reach")

    pool = _FakeAccountPool(connector_ready=True, send_handler=_send_handler)
    runner = ACPRunner(cfg, pool=pool, bridge=bridge, auto_start_remote_mcp=False)
    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    try:
        await in_q.put({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})
        sid = (await _wait_for_response(out_q, 1))["result"]["sessionId"]

        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Run slow command"}]},
            }
        )

        msgs: list[dict[str, Any]] = []
        # Wait for permission prompt and approve it so the subprocess actually starts running!
        approved = False
        while not approved:
            msg = await asyncio.wait_for(out_q.get(), timeout=5.0)
            msgs.append(msg)
            if msg.get("method") == "session/request_permission":
                await in_q.put(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
                    }
                )
                approved = True

        # Give the sandboxed subprocess a moment to launch before cancelling.
        await asyncio.sleep(0.25)
        await in_q.put({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})

        resp = await _wait_for_response(out_q, 2, msgs, timeout=5.0)
        assert resp["result"] == {"stopReason": "cancelled"}
        await asyncio.wait_for(tool_cancelled.wait(), timeout=5.0)
        await asyncio.gather(*cmd_tasks, return_exceptions=True)

        updates = [m["params"]["update"] for m in msgs if m.get("method") == "session/update"]
        # Cancellation must NOT emit an error message chunk!
        assert not any(
            u.get("sessionUpdate") == "agent_message_chunk"
            and "gemini-web doctor" in u["content"]["text"]
            for u in updates
        )
    finally:
        for t in cmd_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*cmd_tasks, return_exceptions=True)
        await in_q.put(None)
        await task


@pytest.mark.asyncio
async def test_session_cancel_unblocks_pending_permission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "untouched.txt"
    target.write_text("keep\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path)
    bridge = ControlBridgeServer()
    mcp_server, _ = create_remote_mcp_server(
        cfg,
        bridge.make_inprocess_client(),
        enable_oauth=False,
    )
    edit_results: list[str] = []

    async def _send_handler(call: dict[str, Any], sess: _FakePoolSession) -> Reply:
        del sess
        run_token = _extract_run_token(call["prompt"])
        res = await mcp_server.call_tool(
            "edit_file",
            {"run_token": run_token, "path": "untouched.txt", "old_string": "keep", "new_string": "changed"},
        )
        edit_results.append(_extract_mcp_text(res))
        return Reply(text="should not reach")

    pool = _FakeAccountPool(connector_ready=True, send_handler=_send_handler)
    runner = ACPRunner(cfg, pool=pool, bridge=bridge, auto_start_remote_mcp=False)
    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    try:
        await in_q.put({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})
        sid = (await _wait_for_response(out_q, 1))["result"]["sessionId"]

        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Edit file"}]},
            }
        )

        msgs: list[dict[str, Any]] = []
        while not any(m.get("method") == "session/request_permission" for m in msgs):
            msgs.append(await asyncio.wait_for(out_q.get(), timeout=5.0))

        # Cancel without answering session/request_permission.
        await in_q.put({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
        resp = await _wait_for_response(out_q, 2, msgs, timeout=5.0)
        assert resp["result"] == {"stopReason": "cancelled"}
        assert target.read_text(encoding="utf-8") == "keep\n"
    finally:
        await in_q.put(None)
        await task


@pytest.mark.asyncio
async def test_t3_subagents_async_delegation_and_wakeup_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "mod.py").write_text("x = 1\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path)
    bridge = ControlBridgeServer()
    mcp_server, _ = create_remote_mcp_server(
        cfg,
        bridge.make_inprocess_client(),
        enable_oauth=False,
    )

    async def _t3_handler(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "delegate_task":
            assert arguments["mode"] == "async"
            return {"ok": True, "result": {"taskId": "task-abc-123", "status": "running"}}
        if tool_name == "task_status":
            assert arguments["taskId"] == "task-abc-123"
            return {"ok": True, "result": {"workState": "result_available", "summary": "All green"}}
        raise AssertionError(f"Unexpected T3 tool: {tool_name}")

    fake_proxy = _FakeT3Proxy(handler=_t3_handler)
    monkeypatch.setattr("gemini_web.acp.server.T3ProxyClient", lambda: fake_proxy)

    turn_counter = {"n": 0}
    seen_prompts: list[str] = []
    orch_block_msg: list[str] = []

    async def _send_handler(call: dict[str, Any], sess: _FakePoolSession) -> Reply:
        del sess
        turn_counter["n"] += 1
        seen_prompts.append(call["prompt"])
        run_token = _extract_run_token(call["prompt"])

        if turn_counter["n"] == 1:
            # Verify orchestrator mode blocks direct edits without sending permission prompts.
            blocked = await mcp_server.call_tool(
                "edit_file",
                {"run_token": run_token, "path": "mod.py", "old_string": "x = 1", "new_string": "x = 2"},
            )
            orch_block_msg.append(_extract_mcp_text(blocked))

            # Delegate async task through ControlBridgeServer -> T3ProxyClient.
            res = await mcp_server.call_tool(
                "t3_delegate_task",
                {
                    "run_token": run_token,
                    "task": "Write unit tests",
                    "role": "test",
                    "mode": "async",
                },
            )
            parsed = json.loads(_extract_mcp_text(res))
            assert parsed["ok"] is True
            assert parsed["result"]["taskId"] == "task-abc-123"
            return Reply(text="Delegated task-abc-123 asynchronously.")

        # Turn 2: T3 wakeup prompt checks task_status on the same session.
        res = await mcp_server.call_tool(
            "t3_task_status",
            {"run_token": run_token, "task_id": "task-abc-123"},
        )
        parsed = json.loads(_extract_mcp_text(res))
        assert parsed["ok"] is True
        assert parsed["result"]["summary"] == "All green"
        return Reply(text="Child task completed: All green.")

    pool = _FakeAccountPool(connector_ready=True, send_handler=_send_handler)
    runner = ACPRunner(cfg, pool=pool, bridge=bridge, auto_start_remote_mcp=False)
    in_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server = ACPServer(cfg, runner=runner, input_stream=in_q, output_stream=out_q)
    task = asyncio.create_task(server.run())

    try:
        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {
                    "cwd": str(ws),
                    "modeId": "orchestrator",
                    "mcpServers": [{"name": "t3-code", "type": "http", "url": "http://127.0.0.1:9999/mcp"}],
                },
            }
        )
        sid = (await _wait_for_response(out_q, 1))["result"]["sessionId"]

        # Turn 1: async delegation
        updates1: list[dict[str, Any]] = []
        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [
                        {
                            "type": "text",
                            "text": "<t3_code_instructions>long boilerplate</t3_code_instructions>\nDelegate tests",
                        }
                    ],
                },
            }
        )
        resp1 = await _wait_for_response(out_q, 2, updates1)
        assert resp1["result"] == {"stopReason": "end_turn"}
        assert "blocked in orchestrator mode" in orch_block_msg[0]
        assert "<t3_code_instructions>" not in seen_prompts[0]
        assert "<t3_orchestration>" in seen_prompts[0]
        assert not any(m.get("method") == "session/request_permission" for m in updates1)

        # Turn 2: T3 wakeup turn
        updates2: list[dict[str, Any]] = []
        await in_q.put(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": "Task task-abc-123 completed; inspect status."}],
                },
            }
        )
        resp2 = await _wait_for_response(out_q, 3, updates2)
        assert resp2["result"] == {"stopReason": "end_turn"}

        assert [name for name, _ in fake_proxy.calls] == ["delegate_task", "task_status"]
        answers2 = [
            m["params"]["update"]["content"]["text"]
            for m in updates2
            if m.get("method") == "session/update"
            and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        assert any("All green" in a for a in answers2)
    finally:
        await in_q.put(None)
        await task


@pytest.mark.asyncio
async def test_runner_bridge_port_fallback_and_embedded_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_WEB_CONFIG_DIR", str(tmp_path / "cfg"))

    # Occupy a port to force ControlBridgeServer ephemeral fallback.
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    occupied_port = int(blocker.getsockname()[1])
    mcp_port = _free_tcp_port()

    cfg = _make_cfg(tmp_path, public_url="https://neon.example.ts.net", port=mcp_port)
    cfg.control_port = occupied_port
    pool = _FakeAccountPool(connector_ready=True)
    runner = ACPRunner(cfg, pool=pool, auto_start_remote_mcp=True)

    try:
        await runner.start()
        assert runner.bridge.is_running
        assert runner.bridge.port is not None
        assert runner.bridge.port != occupied_port

        bridge_file = tmp_path / "cfg" / "bridge.json"
        assert bridge_file.is_file()
        disc = json.loads(bridge_file.read_text(encoding="utf-8"))
        assert disc["port"] == runner.bridge.port

        health = await check_local_health(mcp_port, timeout=3.0)
        assert health.ok is True
        assert health.payload is not None
        assert health.payload["connector_name"] == "GeminiWeb"
    finally:
        await runner.aclose()
        blocker.close()

    assert not runner.bridge.is_running
    assert pool.closed is False  # caller owns injected pool
    health_after = await check_local_health(mcp_port, timeout=0.5)
    assert health_after.ok is False

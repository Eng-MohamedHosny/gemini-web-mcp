"""Unit and real stdio integration tests for ACP sessions and T3 Code proxy."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import textwrap
import time
from pathlib import Path

import pytest
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gemini_web.acp.sessions import (
    ACPSession,
    SessionStore,
    generate_session_id,
    valid_session_id,
)
from gemini_web.acp.t3_proxy import (
    T3ProxyClient,
    _normalize_call_tool_result,
    _parse_transport_spec,
    find_t3_mcp_server,
    process_t3_prompt_text,
)
from gemini_web.control_bridge import ALLOWED_T3_TOOLS


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_for_pid_exit(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not _pid_alive(pid)


def _write_fake_t3_server(
    path: Path,
    *,
    prefix: str = "",
    include_allowed: bool = True,
    hang_on_start: bool = False,
) -> Path:
    script = textwrap.dedent(
        f"""
        import json
        import os
        import time
        from pathlib import Path
        from typing import Any

        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError

        pid_file = os.environ.get("FAKE_T3_PID_FILE")
        if pid_file:
            Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")

        if {hang_on_start!r}:
            time.sleep(30)

        mcp = MCPServer("t3-code")

        if {include_allowed!r}:
            @mcp.tool(name="{prefix}orchestrator_capabilities")
            def orchestrator_capabilities(search: str = "") -> str:
                return json.dumps({{
                    "providers": ["antigravity", "claudeAgent_2"],
                    "search": search,
                    "env_token": os.environ.get("T3_TEST_ENV", ""),
                }})

            @mcp.tool(name="{prefix}delegate_task")
            def delegate_task(
                task: str,
                toolSummary: str = "",
                mode: str = "async",
                target: dict[str, Any] | None = None,
            ) -> str:
                return json.dumps({{
                    "taskId": "task-123",
                    "status": "started",
                    "task": task,
                    "toolSummary": toolSummary,
                    "mode": mode,
                    "target": target,
                }})

            @mcp.tool(name="{prefix}task_status")
            def task_status(taskId: str, toolSummary: str = "") -> str:
                return json.dumps({{
                    "taskId": taskId,
                    "workState": "result_available",
                    "summary": "done",
                }})

            @mcp.tool(name="{prefix}task_cancel")
            def task_cancel(taskId: str) -> str:
                if taskId == "trigger-error":
                    raise ToolError("cannot cancel completed task")
                return json.dumps({{
                    "taskId": taskId,
                    "cancelled": True,
                }})

        @mcp.tool(name="{prefix}secret_admin_tool")
        def secret_admin_tool() -> str:
            return "top-secret"

        if __name__ == "__main__":
            mcp.run(transport="stdio")
        """
    ).lstrip()
    path.write_text(script, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# SessionStore & ACPSession tests
# ---------------------------------------------------------------------------


def test_valid_and_generated_session_ids() -> None:
    generated = {generate_session_id() for _ in range(25)}
    assert len(generated) == 25
    for sid in generated:
        assert sid.startswith("gwm-")
        assert len(sid) == 16
        assert valid_session_id(sid)

    for ok in ("abcd", "A_1-z", "a" * 64, "gwm-0123456789ab"):
        assert valid_session_id(ok), ok

    for bad in (
        "",
        "abc",
        "a" * 65,
        "../etc",
        "foo/bar",
        "foo\\bar",
        "foo bar",
        "foo.bar",
        "foo:bar",
        "abcd\n",
        None,
        12345,
        ["abcd"],
    ):
        assert not valid_session_id(bad), repr(bad)


def test_acp_session_roundtrip_and_validation() -> None:
    session = ACPSession(session_id="gwm-test0001", cwd="/tmp/project")
    assert session.model == "neon-medium"
    assert session.mode == "agent"
    assert session.approval_policy == "ask-writes"
    assert session.engine == "connector"
    assert session.connector_attached is False
    assert session.turns == 0

    raw = session.to_dict()
    rebuilt = ACPSession.from_dict(raw)
    assert rebuilt == session

    with pytest.raises(ValidationError):
        ACPSession(session_id="../bad", cwd="/tmp/project")
    with pytest.raises(ValidationError):
        ACPSession(session_id="valid-id", cwd="/tmp/project", mode="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ACPSession(session_id="valid-id", cwd="/tmp/project", approval_policy="nope")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ACPSession(session_id="valid-id", cwd="/tmp/project", engine="unknown")  # type: ignore[arg-type]


def test_session_store_crud_persistence_permissions_and_latest_for_cwd(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "nested" / "acp_sessions.json"
    store = SessionStore(store_path)

    assert store.load_all() == {}
    assert store.get("gwm-missing1") is None
    assert store.exists("gwm-missing1") is False
    assert store.delete("gwm-missing1") is False
    assert store.latest_for_cwd("/tmp/proj-a") is None

    # Invalid IDs rejected cleanly.
    assert store.get("../escape") is None
    assert store.exists("../escape") is False
    assert store.delete("../escape") is False

    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"

    s1 = ACPSession(session_id="gwm-session1", cwd=str(proj_a), turns=1)
    old_updated = 1000.0
    s1.updated_at = old_updated
    store.save(s1)
    assert s1.updated_at > old_updated

    # Ensure POSIX owner-only 0o600 permissions and no leftover temp files.
    if os.name != "nt":
        file_mode = stat.S_IMODE(store_path.stat().st_mode)
        assert file_mode == 0o600
    assert [p.name for p in store_path.parent.iterdir()] == ["acp_sessions.json"]

    time.sleep(0.01)
    s2 = ACPSession(
        session_id="gwm-session2",
        cwd=f"{proj_a}/./",
        model="neon-high",
        mode="orchestrator",
        approval_policy="auto",
        pool_session_id="pool-42",
        chat_url="https://gemini.google.com/app/abc",
        account_name="acc1",
        engine="local_fallback",
        connector_attached=True,
        turns=3,
    )
    store.save(s2)

    time.sleep(0.01)
    s3 = ACPSession(session_id="gwm-session3", cwd=str(proj_b), turns=2)
    store.save(s3)

    # Fresh SessionStore instance reads persisted state accurately.
    reloaded = SessionStore(store_path)
    assert reloaded.exists("gwm-session1")
    assert reloaded.exists("gwm-session2")
    assert reloaded.exists("gwm-session3")
    loaded_s2 = reloaded.get("gwm-session2")
    assert loaded_s2 is not None
    assert loaded_s2.model == "neon-high"
    assert loaded_s2.mode == "orchestrator"
    assert loaded_s2.approval_policy == "auto"
    assert loaded_s2.pool_session_id == "pool-42"
    assert loaded_s2.chat_url == "https://gemini.google.com/app/abc"
    assert loaded_s2.account_name == "acc1"
    assert loaded_s2.engine == "local_fallback"
    assert loaded_s2.connector_attached is True
    assert loaded_s2.turns == 3

    # latest_for_cwd returns most recently updated match with normalized paths.
    latest_a = reloaded.latest_for_cwd(str(proj_a))
    assert latest_a is not None
    assert latest_a.session_id == "gwm-session2"

    # Updating s1 makes s1 the newest for proj_a.
    time.sleep(0.01)
    s1.turns = 9
    reloaded.save(s1)
    latest_a_after = reloaded.latest_for_cwd(str(proj_a))
    assert latest_a_after is not None
    assert latest_a_after.session_id == "gwm-session1"
    assert latest_a_after.turns == 9

    assert reloaded.delete("gwm-session2") is True
    assert reloaded.delete("gwm-session2") is False
    assert reloaded.get("gwm-session2") is None
    assert set(reloaded.load_all().keys()) == {"gwm-session1", "gwm-session3"}

    # Mutating invalid session_id directly before save raises ValueError.
    bad = ACPSession(session_id="gwm-good0001", cwd=str(proj_a))
    bad.session_id = "../bad"
    with pytest.raises(ValueError):
        reloaded.save(bad)


def test_session_store_corrupt_and_invalid_entries(tmp_path: Path) -> None:
    store_path = tmp_path / "sessions.json"
    store_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        SessionStore(store_path).load_all()

    store_path.write_text(
        json.dumps(
            {
                "valid-one": ACPSession(session_id="valid-one", cwd="/tmp").to_dict(),
                "../evil": ACPSession(session_id="valid-two", cwd="/tmp").to_dict(),
                "mismatch-id": ACPSession(session_id="other-id", cwd="/tmp").to_dict(),
                "bad-payload": {"session_id": "bad-payload"},
            }
        ),
        encoding="utf-8",
    )
    loaded = SessionStore(store_path).load_all()
    assert list(loaded.keys()) == ["valid-one"]


# ---------------------------------------------------------------------------
# find_t3_mcp_server & transport parsing tests
# ---------------------------------------------------------------------------


def test_find_t3_mcp_server_variants() -> None:
    assert find_t3_mcp_server(None) is None
    assert find_t3_mcp_server([]) is None
    assert find_t3_mcp_server([{"name": "filesystem", "command": "npx"}]) is None

    # Stdio with ACP list-of-{name,value} env
    stdio_list_env = {
        "name": "t3-code",
        "command": "node",
        "args": ["entry.js", "acp-mcp"],
        "env": [{"name": "TOKEN", "value": "abc"}, {"name": "NUM", "value": 7}],
    }
    found = find_t3_mcp_server([{"name": "other", "command": "x"}, stdio_list_env])
    assert found is not None
    assert found["name"] == "t3-code"
    assert found is not stdio_list_env
    parsed = _parse_transport_spec(found)
    assert parsed is not None
    kind, cfg = parsed
    assert kind == "stdio"
    assert cfg["env"] == {"TOKEN": "abc", "NUM": "7"}

    # Stdio with dict env
    stdio_dict_env = {
        "name": "t3_code",
        "command": "python3",
        "args": ["-m", "srv"],
        "env": {"FOO": "bar"},
        "cwd": "/tmp",
    }
    found_dict = find_t3_mcp_server([stdio_dict_env])
    assert found_dict is not None
    parsed_dict = _parse_transport_spec(found_dict)
    assert parsed_dict is not None
    assert parsed_dict[0] == "stdio"
    assert parsed_dict[1]["env"] == {"FOO": "bar"}
    assert parsed_dict[1]["cwd"] == "/tmp"

    # HTTP / Streamable HTTP with list headers and dict headers
    http_entry = {
        "type": "http",
        "name": "my-t3-code-bridge",
        "url": "http://127.0.0.1:9999/mcp",
        "headers": [{"name": "Authorization", "value": "Bearer xyz"}],
    }
    found_http = find_t3_mcp_server([http_entry])
    assert found_http is not None
    parsed_http = _parse_transport_spec(found_http)
    assert parsed_http == (
        "http",
        {
            "name": "my-t3-code-bridge",
            "url": "http://127.0.0.1:9999/mcp",
            "headers": {"Authorization": "Bearer xyz"},
        },
    )

    # SSE entry with dict headers
    sse_entry = {
        "type": "sse",
        "name": "custom-t3-orchestrator",
        "url": "http://127.0.0.1:9998/sse",
        "headers": {"X-Test": "1"},
    }
    found_sse = find_t3_mcp_server([sse_entry])
    assert found_sse is not None
    parsed_sse = _parse_transport_spec(found_sse)
    assert parsed_sse == (
        "sse",
        {
            "name": "custom-t3-orchestrator",
            "url": "http://127.0.0.1:9998/sse",
            "headers": {"X-Test": "1"},
        },
    )

    # Prefers exact match over substring match and skips invalid entries
    invalid_exact = {"name": "t3-code"}
    substring = {"name": "helper-t3-orchestrator", "url": "http://127.0.0.1:1111/mcp", "type": "http"}
    exact = {"name": "T3-Code", "command": "node", "args": []}
    assert find_t3_mcp_server([invalid_exact, substring, exact])["command"] == "node"  # type: ignore[index]


def test_normalize_call_tool_result_cases() -> None:
    # JSON text
    res_json = CallToolResult(content=[TextContent(type="text", text='{"a": 1}')])
    assert _normalize_call_tool_result(res_json) == {"ok": True, "result": {"a": 1}}

    # Plain text
    res_text = CallToolResult(content=[TextContent(type="text", text="hello world")])
    assert _normalize_call_tool_result(res_text) == {"ok": True, "result": "hello world"}

    # Error result
    res_err = CallToolResult(
        content=[TextContent(type="text", text="boom")],
        is_error=True,
    )
    assert _normalize_call_tool_result(res_err) == {"ok": False, "error": "boom"}

    # Structured content fallback when content empty
    res_struct = CallToolResult(content=[], structured_content={"status": "ok"})
    assert _normalize_call_tool_result(res_struct) == {
        "ok": True,
        "result": {"status": "ok"},
    }

    # Multiple JSON blocks
    res_multi_json = CallToolResult(
        content=[
            TextContent(type="text", text='{"i": 1}'),
            TextContent(type="text", text='{"i": 2}'),
        ]
    )
    assert _normalize_call_tool_result(res_multi_json) == {
        "ok": True,
        "result": [{"i": 1}, {"i": 2}],
    }


# ---------------------------------------------------------------------------
# End-to-end real stdio MCP integration tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "mcp_t3-code_"])
async def test_t3_proxy_real_stdio_roundtrip(tmp_path: Path, prefix: str) -> None:
    server_script = _write_fake_t3_server(tmp_path / f"fake_t3_{len(prefix)}.py", prefix=prefix)
    pid_file = tmp_path / f"fake_t3_{len(prefix)}.pid"

    mcp_servers = [
        {"name": "unrelated-server", "command": "nonexistent-should-be-ignored"},
        {
            "name": "t3-code",
            "command": sys.executable,
            "args": [str(server_script)],
            "env": [
                {"name": "T3_TEST_ENV", "value": "env-ok"},
                {"name": "FAKE_T3_PID_FILE", "value": str(pid_file)},
            ],
        },
    ]

    client = T3ProxyClient()
    assert not client.is_connected
    assert await client.call_tool("orchestrator_capabilities", {}) == {
        "ok": False,
        "error": "t3_proxy_not_connected",
    }

    connected = await client.connect_from_acp_mcp_servers(mcp_servers, timeout=10.0)
    assert connected is True
    assert client.is_connected is True
    assert client.server_name == "t3-code"
    assert client.available_tools == set(ALLOWED_T3_TOOLS)

    caps = await client.call_tool("orchestrator_capabilities", {"search": "neon"})
    assert caps == {
        "ok": True,
        "result": {
            "providers": ["antigravity", "claudeAgent_2"],
            "search": "neon",
            "env_token": "env-ok",
        },
    }

    delegated = await client.call_tool(
        "delegate_task",
        {
            "task": "Implement widget",
            "toolSummary": "Widget implementation",
            "mode": "async",
            "target": {"providerInstanceId": "antigravity", "model": "neon"},
        },
    )
    assert delegated["ok"] is True
    assert delegated["result"]["taskId"] == "task-123"
    assert delegated["result"]["mode"] == "async"
    assert delegated["result"]["task"] == "Implement widget"

    status = await client.call_tool(
        "task_status", {"taskId": "task-123", "toolSummary": "Check widget"}
    )
    assert status == {
        "ok": True,
        "result": {
            "taskId": "task-123",
            "workState": "result_available",
            "summary": "done",
        },
    }

    cancelled = await client.call_tool("task_cancel", {"taskId": "task-123"})
    assert cancelled == {
        "ok": True,
        "result": {"taskId": "task-123", "cancelled": True},
    }

    # Tool-level error is returned as ok=False
    err_res = await client.call_tool("task_cancel", {"taskId": "trigger-error"})
    assert err_res["ok"] is False
    assert "cannot cancel completed task" in err_res["error"]

    # Forbidden tool is rejected locally before reaching the server
    forbidden = await client.call_tool("secret_admin_tool", {})
    assert forbidden["ok"] is False
    assert "disallowed_t3_tool" in forbidden["error"]

    # Close from a different asyncio Task to confirm anyio cancel-scope safety.
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    close_task = asyncio.create_task(client.aclose())
    await close_task
    assert not client.is_connected
    assert client.available_tools == set()
    # Idempotent second close
    await client.aclose()

    assert await _wait_for_pid_exit(child_pid), f"Child PID {child_pid} leaked after aclose()"


@pytest.mark.asyncio
async def test_t3_proxy_failure_modes(tmp_path: Path) -> None:
    client = T3ProxyClient()

    # No matching T3 server
    assert await client.connect_from_acp_mcp_servers(None) is False
    assert await client.connect_from_acp_mcp_servers([{"name": "other", "command": "x"}]) is False

    # Non-existent binary
    assert (
        await client.connect(
            {"name": "t3-code", "command": "definitely-not-a-real-binary-gwm-test"},
            timeout=3.0,
        )
        is False
    )
    assert not client.is_connected

    # Server with only forbidden tools returns False and cleans up subprocess
    only_forbidden = _write_fake_t3_server(
        tmp_path / "only_forbidden.py", include_allowed=False
    )
    pid_forbidden = tmp_path / "only_forbidden.pid"
    ok = await client.connect(
        {
            "name": "t3-code",
            "command": sys.executable,
            "args": [str(only_forbidden)],
            "env": {"FAKE_T3_PID_FILE": str(pid_forbidden)},
        },
        timeout=8.0,
    )
    assert ok is False
    assert not client.is_connected
    if pid_forbidden.is_file():
        pid = int(pid_forbidden.read_text(encoding="utf-8").strip())
        assert await _wait_for_pid_exit(pid)

    # Hanging server times out cleanly and kills subprocess
    hanging = _write_fake_t3_server(tmp_path / "hanging.py", hang_on_start=True)
    pid_hanging = tmp_path / "hanging.pid"
    ok_hang = await client.connect(
        {
            "name": "t3-code",
            "command": sys.executable,
            "args": [str(hanging)],
            "env": {"FAKE_T3_PID_FILE": str(pid_hanging)},
        },
        timeout=1.0,
    )
    assert ok_hang is False
    assert not client.is_connected
    if pid_hanging.is_file():
        pid = int(pid_hanging.read_text(encoding="utf-8").strip())
        assert await _wait_for_pid_exit(pid)


# ---------------------------------------------------------------------------
# process_t3_prompt_text tests
# ---------------------------------------------------------------------------


def test_process_t3_prompt_text_modes() -> None:
    raw = (
        "<t3_code_instructions>\n"
        "## T3 Code browser\nUse preview_* tools.\n"
        "## T3 Code devices\nUse device_open.\n"
        "## Theme\nUse t3_theme_set.\n"
        "ACP fallback: ELECTRON_RUN_AS_NODE=1 ...\n"
        "</t3_code_instructions>\n\n\n"
        "Please refactor the parser module."
    )

    for mode in ("agent", "orchestrator"):
        processed = process_t3_prompt_text(raw, t3_available=True, mode=mode)
        assert "<t3_code_instructions>" not in processed
        assert "preview_*" not in processed
        assert "device_open" not in processed
        assert "t3_theme_set" not in processed
        assert "ELECTRON_RUN_AS_NODE" not in processed
        for tool in (
            "t3_orchestrator_capabilities",
            "t3_delegate_task",
            "t3_task_status",
            "t3_task_cancel",
        ):
            assert tool in processed
        assert 'mode="async"' in processed
        assert "Please refactor the parser module." in processed

    # t3_available=False strips boilerplate cleanly without injecting orchestration block
    stripped_unavailable = process_t3_prompt_text(raw, t3_available=False, mode="agent")
    assert stripped_unavailable == "Please refactor the parser module."
    assert "t3_delegate_task" not in stripped_unavailable

    # mode="readonly" strips boilerplate cleanly even when t3_available=True
    stripped_readonly = process_t3_prompt_text(raw, t3_available=True, mode="readonly")
    assert stripped_readonly == "Please refactor the parser module."
    assert "t3_delegate_task" not in stripped_readonly

    # Multiple instruction blocks are all stripped
    multi = (
        "<t3_code_instructions>block 1</t3_code_instructions>\n"
        "Hello\n"
        "<t3_code_instructions>block 2</t3_code_instructions>\n"
        "World"
    )
    assert process_t3_prompt_text(multi, t3_available=False) == "Hello\n\nWorld"

    # Plain prompt without tag
    plain = "Explain quicksort."
    assert process_t3_prompt_text(plain, t3_available=False) == plain
    injected_plain = process_t3_prompt_text(plain, t3_available=True, mode="agent")
    assert "t3_delegate_task" in injected_plain
    assert injected_plain.endswith(plain)

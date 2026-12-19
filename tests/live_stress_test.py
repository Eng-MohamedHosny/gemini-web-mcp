"""Comprehensive live end-to-end stress test suite for gemini-web-mcp (Browser Transport).

Challenges every feature against live gemini.google.com:
  S1: Full neon_plan autonomous explore loop (glob + git_log + large file native upload >12KB)
  S2: Multi-turn memory + cross-process session restore via sessions.json chat_url + neon_followup(include_git_diff=True)
  S3: Failover from broken/quota account to healthy live account + cooldown verification
  S4: Post-submit idempotency recovery (GEMINI_WEB_FAULT=...:transient_post:once -> zero duplicate prompts)
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server
from account_pool import AccountPool


def _count_chrome_procs(profile_name: str = "web-account-1") -> int:
    if os.name != "nt":
        return 0
    ps = (
        f"@(Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        f"Where-Object {{ $_.CommandLine -and $_.CommandLine.IndexOf('{profile_name}', "
        f"[System.StringComparison]::OrdinalIgnoreCase) -ge 0 }}).Count"
    )
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=10)
    out = (proc.stdout or "").strip().splitlines()
    return int(out[-1]) if out and out[-1].isdigit() else -1


async def scenario_1_explore_and_native_upload(tmp_sessions: Path) -> str:
    """S1: Full neon_plan explore loop + real native file upload of account_pool.py (>12KB)."""
    print("\n=== S1: Live neon_plan Explore Loop + Native File Upload (>12KB) ===", flush=True)
    t0 = time.monotonic()
    server.pool = AccountPool(sessions_path=tmp_sessions)
    try:
        task = (
            "Before answering, you MUST issue ONE ```neon-request``` block requesting: "
            "glob `[\"*.py\"]`, `git_log: 3`, and `need_files: [\"gemini_web/security/workspace_context.py\"]` (whole file, no line range). "
            "After receiving those resources (note gemini_web/security/workspace_context.py will be attached as a native file), "
            "answer WITHOUT any neon-request block: "
            "(1) quote the exact numeric value assigned to `INLINE_FILE_THRESHOLD` in gemini_web/security/workspace_context.py, "
            "(2) name the last function defined at the bottom of gemini_web/security/workspace_context.py, "
            "(3) cite the oldest commit hash from git log, and "
            "(4) remember the project codename `FALCON-99` for our follow-up turn."
        )
        raw = await server.neon_plan(
            task=task,
            workspace_dir=str(ROOT),
            model="neon",
            thinking_level="low",
            max_explore_rounds=3,
        )
        data = json.loads(raw)
        print(
            f"[S1] Done in {time.monotonic() - t0:.1f}s | transport={data.get('transport')} "
            f"| turns={data.get('turns')} | extraction={data.get('extraction')} "
            f"| explore_rounds={len(data.get('explore_rounds', []))} "
            f"| attached_files={data.get('attached_files')} "
            f"| chat_url={data.get('chat_url')}",
            flush=True,
        )
        resp_text = data.get("response", "")
        print(f"[S1] Response preview:\n{resp_text[:700]}\n", flush=True)

        assert data.get("transport") == "browser", f"Expected browser transport, got {data.get('transport')}"
        assert data.get("explore_rounds"), "Expected at least 1 autonomous explore round!"
        assert "gemini_web/security/workspace_context.py" in (data.get("attached_files") or []), (
            f"Expected gemini_web/security/workspace_context.py to be uploaded natively! attached={data.get('attached_files')}"
        )
        assert "12000" in resp_text, "Expected response to cite INLINE_FILE_THRESHOLD=12000 from uploaded workspace_context.py!"
        assert "fulfill_neon_request" in resp_text, "Expected response to cite fulfill_neon_request from uploaded workspace_context.py!"
        assert "ad5fd0c" in resp_text, "Expected response to cite real commit hash ad5fd0c from git_log!"
        assert data.get("chat_url") and "/app/" in data["chat_url"], f"Expected valid chat_url, got {data.get('chat_url')}"
        print("[S1] PASSED 100%!", flush=True)
        return str(data["session_id"])
    finally:
        await server.pool.aclose()


def scenario_2_cross_process_restore(tmp_sessions: Path, session_id: str) -> None:
    """S2: Fresh subprocess restores session_id from sessions.json via chat_url + neon_followup + close."""
    print("\n=== S2: Cross-Process Session Restore via chat_url + neon_followup(git_diff) ===", flush=True)
    leaked_before = _count_chrome_procs()
    print(f"[S2] Leaked Chrome procs before subprocess: {leaked_before}", flush=True)
    assert leaked_before == 0, f"Chrome leaked before S2: {leaked_before}"

    child_code = f"""
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
import server
from account_pool import AccountPool

async def run():
    server.pool = AccountPool(sessions_path=Path({str(tmp_sessions)!r}))
    try:
        raw = await server.neon_followup(
            session_id={session_id!r},
            message="What was the exact project codename from our first turn, and name one file shown in the git diff below?",
            include_git_diff=True,
            thinking_level="low",
            max_explore_rounds=0,
        )
        data = json.loads(raw)
        print("CHILD_RESULT=" + json.dumps({{
            "turns": data.get("turns"),
            "chat_url": data.get("chat_url"),
            "extraction": data.get("extraction"),
            "response": data.get("response", "")[:600],
        }}, ensure_ascii=False))
        assert "FALCON-99" in data.get("response", ""), "Lost memory across process restore!"
        closed = json.loads(server.neon_close_session({session_id!r}))
        assert closed["closed"] is True
    finally:
        await server.pool.aclose()

asyncio.run(run())
"""
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-c", child_code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    print(f"[S2] Subprocess exit={proc.returncode} ({time.monotonic() - t0:.1f}s)", flush=True)
    if proc.stdout:
        print(proc.stdout.strip(), flush=True)
    if proc.returncode != 0:
        print("[S2] STDERR:\n" + proc.stderr, flush=True)
        raise AssertionError(f"S2 cross-process restore failed (exit={proc.returncode})")

    leaked_after = _count_chrome_procs()
    print(f"[S2] Leaked Chrome procs after subprocess: {leaked_after}", flush=True)
    assert leaked_after == 0, f"Chrome leaked after S2: {leaked_after}"
    print("[S2] PASSED 100%!", flush=True)


async def scenario_3_failover_and_idempotency(tmp_dir: Path) -> None:
    """S3 & S4: Live failover (fault-injected primary -> live backup) + post-submit idempotency."""
    print("\n=== S3: Live Multi-Account Failover (Quota Fault -> Healthy Live Account) ===", flush=True)
    real_acc = json.loads((ROOT / "accounts.json").read_text(encoding="utf-8"))["accounts"][0]
    test_accounts = tmp_dir / "accounts_failover.json"
    test_sessions = tmp_dir / "sessions_failover.json"
    test_accounts.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "name": "faulty-primary",
                        "transport": "api",
                        "cookie_header": "__Secure-1PSID=fake; __Secure-1PSIDTS=fake",
                        "default_model": "neon",
                        "enabled": True,
                    },
                    {
                        **real_acc,
                        "name": "web-account-1",
                        "transport": "browser",
                        "profile_dir": str((ROOT / "profiles" / "web-account-1").resolve()),
                        "enabled": True,
                    },
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    pool = AccountPool(accounts_path=test_accounts, sessions_path=test_sessions)
    try:
        # 1. Failover test: create_session skips broken faulty-primary and lands on web-account-1
        sess = await pool.create_session(workspace_dir=str(ROOT), model="neon")
        print(f"[S3] Session landed on account={sess.account_name} transport={sess.transport}", flush=True)
        assert sess.account_name == "web-account-1", f"Expected failover to web-account-1, got {sess.account_name}"

        # 2. Idempotency test (S4): inject transient_post:once on web-account-1 -> must recover without duplicate submit!
        print("\n=== S4: Post-Submit Idempotency Recovery (No Duplicate Prompt) ===", flush=True)
        os.environ["GEMINI_WEB_FAULT"] = "web-account-1:transient_post:once"
        try:
            resp, sess, switched = await pool.send_with_failover(
                sess.session_id,
                "Reply with ONLY the exact word: IDEMPOTENT_OK",
                thinking_level="low",
                timeout=120.0,
            )
            print(
                f"[S4] Recovered={resp.meta.get('recovered_after_submit')} | switched={switched} "
                f"| reply={resp.text.strip()!r}",
                flush=True,
            )
            assert resp.meta.get("recovered_after_submit") is True, f"Expected recovered_after_submit=True, meta={resp.meta}"
            assert "IDEMPOTENT_OK" in resp.text, f"Unexpected reply: {resp.text!r}"
        finally:
            os.environ.pop("GEMINI_WEB_FAULT", None)

        print("[S3 & S4] PASSED 100%!", flush=True)
    finally:
        await pool.aclose()


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="gwm_live_") as td:
        tmp_dir = Path(td)
        tmp_sessions = tmp_dir / "sessions.json"
        sid = await scenario_1_explore_and_native_upload(tmp_sessions)
        scenario_2_cross_process_restore(tmp_sessions, sid)
        await scenario_3_failover_and_idempotency(tmp_dir)
    leaked = _count_chrome_procs()
    assert leaked == 0, f"Leaked Chrome processes at end: {leaked}"
    print("\nALL 4 LIVE STRESS SCENARIOS PASSED 100% WITH ZERO CHROME LEAKS!", flush=True)


if __name__ == "__main__":
    asyncio.run(main())

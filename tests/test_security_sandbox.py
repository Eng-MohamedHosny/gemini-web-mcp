"""Tests for Milestone 1B: cross-platform workspace jailing, env scrubbing, and sandboxed command execution."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import workspace_context as shim_wc
from gemini_web.security import (
    CommandResult,
    is_reparse_or_symlink,
    is_secret_path,
    resolve_jailed_dir,
    resolve_jailed_path,
    run_sandboxed_command,
    scrub_env,
)
from gemini_web.security import sandbox as sandbox_mod
from gemini_web.security import workspace_context as real_wc


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_zombie(pid: int) -> bool:
    stat_path = Path(f"/proc/{pid}/stat")
    if not stat_path.exists():
        return False
    try:
        content = stat_path.read_text(encoding="utf-8")
        # Format: pid (comm) state ...
        after_comm = content.rsplit(")", 1)[1].strip()
        return after_comm.startswith("Z")
    except (OSError, IndexError):
        return False


def test_backward_compat_shim_reexports() -> None:
    assert shim_wc.resolve_jailed_path is real_wc.resolve_jailed_path
    assert shim_wc.resolve_jailed_dir is real_wc.resolve_jailed_dir
    assert shim_wc.is_reparse_or_symlink is real_wc.is_reparse_or_symlink
    assert shim_wc.scrub_env is real_wc.scrub_env
    assert shim_wc.SECRET_DIR_NAMES is real_wc.SECRET_DIR_NAMES
    assert shim_wc.SECRET_FILE_PATTERNS is real_wc.SECRET_FILE_PATTERNS
    assert shim_wc._glob_matches is real_wc._glob_matches
    assert shim_wc._extract_fallback_request_json is real_wc._extract_fallback_request_json
    assert shim_wc._SAFE_ENV_EXAMPLES is real_wc._SAFE_ENV_EXAMPLES


def test_expanded_secret_denylist(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    for secret_rel in (
        ".ssh/config",
        ".aws/config",
        ".gnupg/pubring.kbx",
        ".cloudflared/cert.pem",
        ".t3/state.json",
        "oauth/tokens.dat",
        "nested/oauth/state.json",
        "oauth_state.json",
        "oauth_state_prod.json",
        "bridge.json",
        "sub/bridge.json",
        "passphrase",
        "passphrase.txt",
        "AuthKey_ABC123.p8",
        "signing/app.jks",
        "android/release.keystore",
        "secrets/vault.kdbx",
        "gcp/service-account.json",
        "gcp/service-account-prod.json",
    ):
        assert is_secret_path(secret_rel), f"Expected secret path denied: {secret_rel}"
        with pytest.raises(ValueError, match="sensitive"):
            resolve_jailed_path(ws, secret_rel, allow_missing=True)

    # Safe env examples remain permitted
    assert not is_secret_path(".env.example")
    assert not is_secret_path(".env.sample")
    assert not is_secret_path(".env.template")

    # Tree, glob, and grep exclude expanded secret dirs/files
    (ws / ".ssh").mkdir()
    (ws / ".ssh" / "known_hosts").write_text("SECRET_MARKER_SSH\n", encoding="utf-8")
    (ws / "bridge.json").write_text("SECRET_MARKER_BRIDGE\n", encoding="utf-8")
    (ws / "app.py").write_text("print('ok')\n", encoding="utf-8")

    tree = real_wc.build_tree(ws)
    assert ".ssh" not in tree
    assert "bridge.json" not in tree
    assert "app.py" in tree
    assert "bridge.json" not in real_wc.glob_workspace(ws, "*.json")
    grep_out = real_wc.grep_workspace(ws, "SECRET_MARKER_")
    assert "SECRET_MARKER_SSH" not in grep_out
    assert "SECRET_MARKER_BRIDGE" not in grep_out
    assert "no matches" in grep_out


def test_absolute_path_and_null_byte_jailing(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sibling = tmp_path / "ws_other"
    sibling.mkdir()
    (ws / "sub").mkdir()
    inside_file = ws / "sub" / "hello.txt"
    inside_file.write_text("hello", encoding="utf-8")
    sibling_file = sibling / "evil.txt"
    sibling_file.write_text("nope", encoding="utf-8")

    # Null bytes rejected
    with pytest.raises(ValueError, match="null byte"):
        resolve_jailed_path(ws, "sub/hello\x00.txt")
    with pytest.raises(ValueError, match="null byte"):
        resolve_jailed_dir(ws, "sub\x00")

    # Absolute paths outside workspace rejected (including sibling prefix confusion)
    for bad in (
        "/etc/passwd",
        str(sibling_file),
        r"C:\Windows\win.ini",
        r"\\server\share\secret.txt",
        "../ws_other/evil.txt",
        "sub/../../ws_other/evil.txt",
    ):
        with pytest.raises(ValueError):
            resolve_jailed_path(ws, bad)
        with pytest.raises(ValueError):
            resolve_jailed_path(ws, bad, allow_missing=True)

    # Absolute path inside workspace accepted
    assert resolve_jailed_path(ws, str(inside_file)) == inside_file.resolve()
    assert resolve_jailed_dir(ws, str(ws / "sub")) == (ws / "sub").resolve()
    assert resolve_jailed_dir(ws, ".") == ws.resolve()
    assert resolve_jailed_dir(ws, "") == ws.resolve()

    # Non-dir and missing dir rejected by resolve_jailed_dir
    with pytest.raises(ValueError):
        resolve_jailed_dir(ws, "sub/hello.txt")
    with pytest.raises(ValueError):
        resolve_jailed_dir(ws, "nonexistent")


def test_symlink_and_write_jail(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.txt"
    outside_secret.write_text("top-secret", encoding="utf-8")

    # Symlink to outside file
    escape_file = ws / "escape.txt"
    escape_file.symlink_to(outside_secret)
    assert is_reparse_or_symlink(escape_file)
    assert not is_reparse_or_symlink(ws)
    assert not is_reparse_or_symlink(ws / "missing.txt")

    with pytest.raises(ValueError):
        resolve_jailed_path(ws, "escape.txt", allow_missing=False)
    with pytest.raises(ValueError):
        resolve_jailed_path(ws, "escape.txt", allow_missing=True)
    assert "rejected:" in real_wc.read_workspace_file(ws, "escape.txt").lower()

    # Symlink to outside directory (including new file creation inside it)
    escape_dir = ws / "escape_dir"
    escape_dir.symlink_to(outside)
    with pytest.raises(ValueError):
        resolve_jailed_path(ws, "escape_dir/secret.txt", allow_missing=False)
    with pytest.raises(ValueError):
        resolve_jailed_path(ws, "escape_dir/new_dir/pwn.txt", allow_missing=True)
    with pytest.raises(ValueError):
        resolve_jailed_dir(ws, "escape_dir")

    # Dangling symlink pointing outside
    dangling = ws / "dangling.txt"
    dangling.symlink_to(outside / "will_be_created.txt")
    with pytest.raises(ValueError):
        resolve_jailed_path(ws, "dangling.txt", allow_missing=False)
    with pytest.raises(ValueError):
        resolve_jailed_path(ws, "dangling.txt", allow_missing=True)

    # In-workspace symlink pointing to a secret file
    env_file = ws / ".env"
    env_file.write_text("SECRET=1\n", encoding="utf-8")
    link_to_env = ws / "harmless_name.txt"
    link_to_env.symlink_to(env_file)
    with pytest.raises(ValueError, match="sensitive"):
        resolve_jailed_path(ws, "harmless_name.txt")
    with pytest.raises(ValueError, match="sensitive"):
        resolve_jailed_path(ws, "harmless_name.txt", allow_missing=True)

    # Chained symlink escaping workspace
    inner_link = ws / "inner_link"
    inner_link.symlink_to(escape_dir)
    with pytest.raises(ValueError):
        resolve_jailed_path(ws, "inner_link/secret.txt")

    # Symlinked workspace root with absolute path inside it works
    ws_link = tmp_path / "ws_link"
    ws_link.symlink_to(ws)
    ok_file = ws / "ok.txt"
    ok_file.write_text("ok", encoding="utf-8")
    assert resolve_jailed_path(ws_link, str(ws_link / "ok.txt")) == ok_file.resolve()

    # allow_missing=True permits legitimate new nested files inside workspace
    new_target = resolve_jailed_path(ws, "new_pkg/sub/module.py", allow_missing=True)
    assert new_target == (ws / "new_pkg" / "sub" / "module.py").resolve()

    # allow_missing=True still rejects secret targets in missing dirs
    with pytest.raises(ValueError, match="sensitive"):
        resolve_jailed_path(ws, "new_pkg/.env", allow_missing=True)


def test_windows_reparse_point_detection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "junction"
    target.mkdir()

    def fake_lstat(path: Path) -> SimpleNamespace:
        return SimpleNamespace(st_mode=0o040755, st_file_attributes=0x0400)

    monkeypatch.setattr(os, "lstat", fake_lstat)
    assert is_reparse_or_symlink(target)


def test_scrub_env_strips_secrets_preserves_safe() -> None:
    base = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/tester",
        "SHELL": "/bin/bash",
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "LC_CTYPE": "UTF-8",
        "VIRTUAL_ENV": "/opt/venv",
        "PYTHONPATH": "/app",
        "NODE_PATH": "/app/node_modules",
        "USER": "tester",
        "TMPDIR": "/tmp",
        "SYSTEMROOT": r"C:\Windows",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
        "PATHEXT": ".COM;.EXE",
        "WINDIR": r"C:\Windows",
        "USERPROFILE": r"C:\Users\tester",
        "HOMEDRIVE": "C:",
        "HOMEPATH": r"\Users\tester",
        "TEMP": r"C:\Temp",
        "TMP": r"C:\Temp",
        "USERNAME": "tester",
        "LOGNAME": "tester",
        "NUMBER_OF_PROCESSORS": "8",
        "PROCESSOR_ARCHITECTURE": "AMD64",
        # Secrets that must all be stripped
        "MY_TOKEN": "t",
        "APP_SECRET": "s",
        "DB_PASSWORD": "p",
        "SSH_PASSPHRASE": "pp",
        "SERVICE_API_KEY": "ak",
        "CUSTOM_APIKEY": "ak2",
        "SESSION_COOKIE": "c",
        "RSA_PRIVATE_KEY": "pk",
        "SSH_AUTH_SOCK": "/tmp/agent",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/creds.json",
        "AWS_ACCESS_KEY_ID": "aws",
        "GH_TOKEN": "gh",
        "GITHUB_API_URL": "gh2",
        "OPENAI_API_KEY": "oa",
        "ANTHROPIC_KEY": "an",
        "GEMINI_API_KEY": "gm",
        "GOOGLE_API_KEY": "ga",
        "NPM_TOKEN": "npm",
        "PYPI_TOKEN": "pypi",
        "TAILSCALE_AUTHKEY": "ts",
        "CLOUDFLARE_ACCOUNT_ID": "cf",
        "lowercase_secret_token": "low",
        "PLAIN_HARMLESS_VAR": "keepme",
    }
    original_copy = dict(base)
    cleaned = scrub_env(base, extra={"INJECTED_FLAG": "yes"})

    # Base dict is never mutated
    assert base == original_copy

    for safe_key in (
        "PATH", "HOME", "SHELL", "TERM", "LANG", "LC_ALL", "LC_CTYPE",
        "VIRTUAL_ENV", "PYTHONPATH", "NODE_PATH", "USER", "TMPDIR",
        "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "USERPROFILE",
        "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP", "USERNAME", "LOGNAME",
        "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PLAIN_HARMLESS_VAR",
    ):
        assert cleaned[safe_key] == base[safe_key], f"Safe var dropped: {safe_key}"

    assert cleaned["INJECTED_FLAG"] == "yes"

    for secret_key in (
        "MY_TOKEN", "APP_SECRET", "DB_PASSWORD", "SSH_PASSPHRASE",
        "SERVICE_API_KEY", "CUSTOM_APIKEY", "SESSION_COOKIE", "RSA_PRIVATE_KEY",
        "SSH_AUTH_SOCK", "GOOGLE_APPLICATION_CREDENTIALS", "AWS_ACCESS_KEY_ID",
        "GH_TOKEN", "GITHUB_API_URL", "OPENAI_API_KEY", "ANTHROPIC_KEY",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "NPM_TOKEN", "PYPI_TOKEN",
        "TAILSCALE_AUTHKEY", "CLOUDFLARE_ACCOUNT_ID", "lowercase_secret_token",
    ):
        assert secret_key not in cleaned, f"Secret var leaked: {secret_key}"


def test_sandbox_normal_and_nonzero_exit(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sub = ws / "sub"
    sub.mkdir()

    res = asyncio.run(
        run_sandboxed_command(
            f"{sys.executable} -c \"import os, pathlib; print('hi', pathlib.Path.cwd().name)\"",
            "sub",
            workspace_root=ws,
            timeout=10.0,
        )
    )
    assert isinstance(res, CommandResult)
    assert res.exit_code == 0
    assert res.stdout.strip() == "hi sub"
    assert res.stderr == ""
    assert not res.timed_out
    assert not res.cancelled
    assert not res.truncated
    assert res.duration_ms >= 0
    assert res.sandbox_used in {"bwrap", "job-object", "process-group", "docker", "none"}

    err_res = asyncio.run(
        run_sandboxed_command(
            f"{sys.executable} -c \"import sys; sys.stderr.write('boom\\n'); sys.exit(7)\"",
            ".",
            workspace_root=ws,
            timeout=10.0,
        )
    )
    assert err_res.exit_code == 7
    assert "boom" in err_res.stderr


def test_sandbox_env_scrubbing_in_child(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("GEMINI_SECRET_TOKEN", "gm-should-not-leak")
    monkeypatch.setenv("DB_PASSWORD", "pw-should-not-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-should-not-leak")

    code = (
        "import json, os; "
        "print(json.dumps({"
        "'openai': 'OPENAI_API_KEY' in os.environ, "
        "'gemini': 'GEMINI_SECRET_TOKEN' in os.environ, "
        "'db_pw': 'DB_PASSWORD' in os.environ, "
        "'aws': 'AWS_SECRET_ACCESS_KEY' in os.environ, "
        "'has_path': 'PATH' in os.environ, "
        "'extra': os.environ.get('SAFE_EXTRA_VAR')"
        "}))"
    )
    res = asyncio.run(
        run_sandboxed_command(
            f"{sys.executable} -c \"{code}\"",
            ".",
            workspace_root=ws,
            extra_env={"SAFE_EXTRA_VAR": "ok123"},
            timeout=10.0,
        )
    )
    assert res.exit_code == 0, res.stderr
    assert '"openai": false' in res.stdout
    assert '"gemini": false' in res.stdout
    assert '"db_pw": false' in res.stdout
    assert '"aws": false' in res.stdout
    assert '"has_path": true' in res.stdout
    assert '"extra": "ok123"' in res.stdout


def test_sandbox_timeout_kills_slow_process(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    t0 = time.monotonic()
    res = asyncio.run(
        run_sandboxed_command(
            f"{sys.executable} -c \"import time; time.sleep(30)\"",
            ".",
            workspace_root=ws,
            timeout=0.35,
        )
    )
    elapsed = time.monotonic() - t0
    assert res.timed_out is True
    assert res.cancelled is False
    assert res.exit_code == -1
    assert elapsed < 5.0, f"Timeout took too long: {elapsed:.2f}s"


def test_sandbox_instant_cancel_kills_process_and_grandchild(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    pid_file = ws / "grandchild.pid"

    # Pre-set cancel_event returns immediately
    pre_cancelled = asyncio.Event()
    pre_cancelled.set()
    res_pre = asyncio.run(
        run_sandboxed_command(
            "echo should-not-run",
            ".",
            workspace_root=ws,
            cancel_event=pre_cancelled,
        )
    )
    assert res_pre.cancelled is True
    assert res_pre.exit_code == -1
    assert res_pre.stdout == ""

    script = ws / "spawn_tree.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "print('READY', flush=True)\n"
        "p.wait()\n",
        encoding="utf-8",
    )

    async def run_and_cancel() -> tuple[CommandResult, float, int]:
        cancel_ev = asyncio.Event()
        task = asyncio.create_task(
            run_sandboxed_command(
                f"{sys.executable} {script}",
                ".",
                workspace_root=ws,
                timeout=20.0,
                cancel_event=cancel_ev,
            )
        )
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert pid_file.exists(), "Grandchild PID file was not written in time"
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _pid_alive(gc_pid)

        cancel_started = time.monotonic()
        cancel_ev.set()
        result = await task
        cancel_elapsed = time.monotonic() - cancel_started
        return result, cancel_elapsed, gc_pid

    res, cancel_elapsed, gc_pid = asyncio.run(run_and_cancel())
    assert res.cancelled is True
    assert res.timed_out is False
    assert res.exit_code == -1
    assert cancel_elapsed < 3.0, f"Cancel took too long: {cancel_elapsed:.2f}s"

    # Give the kernel a tiny moment to reap the killed grandchild
    deadline = time.monotonic() + 2.0
    while _pid_alive(gc_pid) and not _is_zombie(gc_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _pid_alive(gc_pid) or _is_zombie(gc_pid), f"Grandchild pid={gc_pid} survived cancellation!"


def test_sandbox_bounded_output_truncation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    # >200KB stdout with 128KB cap
    res_out = asyncio.run(
        run_sandboxed_command(
            f"{sys.executable} -c \"import sys; sys.stdout.write('A' * 250_000)\"",
            ".",
            workspace_root=ws,
            max_output_bytes=128_000,
            timeout=15.0,
        )
    )
    assert res_out.exit_code == 0
    assert res_out.truncated is True
    assert len(res_out.stdout.encode("utf-8")) == 128_000

    # >200KB stderr with 64KB cap
    res_err = asyncio.run(
        run_sandboxed_command(
            f"{sys.executable} -c \"import sys; sys.stderr.write('E' * 220_000)\"",
            ".",
            workspace_root=ws,
            max_output_bytes=64_000,
            timeout=15.0,
        )
    )
    assert res_err.exit_code == 0
    assert res_err.truncated is True
    assert len(res_err.stderr.encode("utf-8")) == 64_000


def test_sandbox_cwd_escape_rejected(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = ws / "out_link"
    link.symlink_to(outside)
    (ws / ".ssh").mkdir()

    for bad_cwd in ("/etc", str(outside), "../outside", "out_link", ".ssh"):
        with pytest.raises(ValueError):
            asyncio.run(
                run_sandboxed_command(
                    "echo hi",
                    bad_cwd,
                    workspace_root=ws,
                    timeout=5.0,
                )
            )


def test_sandbox_argv_builders_and_docker_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sub = ws / "pkg"
    sub.mkdir()

    bwrap_nonet = sandbox_mod._build_bwrap_argv("/usr/bin/bwrap", ws, sub, "echo 1", allow_network=False)
    assert "--unshare-net" in bwrap_nonet
    assert "--bind" in bwrap_nonet
    assert "--chdir" in bwrap_nonet
    assert bwrap_nonet[-3:] == ["/bin/sh", "-c", "echo 1"]

    bwrap_net = sandbox_mod._build_bwrap_argv("/usr/bin/bwrap", ws, sub, "echo 1", allow_network=True)
    assert "--unshare-net" not in bwrap_net

    monkeypatch.setenv("GEMINI_WEB_DOCKER_IMAGE", "alpine:3.20")
    docker_nonet = sandbox_mod._build_docker_argv(
        "/usr/bin/docker", ws, sub, "echo 2", allow_network=False, container_name="test-c"
    )
    assert "--network=none" in docker_nonet
    assert "/workspace/pkg" in docker_nonet
    assert "alpine:3.20" in docker_nonet

    docker_net = sandbox_mod._build_docker_argv(
        "/usr/bin/docker", ws, ws, "echo 2", allow_network=True, container_name="test-c2"
    )
    assert "--network=none" not in docker_net
    assert "/workspace" in docker_net

    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="docker"):
        asyncio.run(
            run_sandboxed_command(
                "echo hi",
                ".",
                workspace_root=ws,
                sandbox_mode="docker",
            )
        )


def test_probe_bwrap_caches_result(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox_mod._probe_bwrap.cache_clear()
    calls = 0

    def fake_which(name: str) -> str | None:
        nonlocal calls
        calls += 1
        return None

    monkeypatch.setattr(sandbox_mod.shutil, "which", fake_which)
    monkeypatch.setattr(sandbox_mod.sys, "platform", "linux")
    try:
        assert sandbox_mod._probe_bwrap() is False
        assert sandbox_mod._probe_bwrap() is False
        assert calls == 1
    finally:
        sandbox_mod._probe_bwrap.cache_clear()

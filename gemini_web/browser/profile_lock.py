"""Cross-process profile lock and safe orphan Chrome cleanup for persistent profiles."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from gemini_web.browser.backend_base import ProfileLockedError

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class ProfileLock:
    """Non-blocking OS-level lock file (<profile_dir>.mcp.lock) owned by one process.

    Never touches Chrome's own internal `lockfile` or `SingletonLock`.
    """

    def __init__(self, profile_dir: Path) -> None:
        self.profile_dir = Path(profile_dir).resolve()
        self.lock_path = self.profile_dir.parent / f"{self.profile_dir.name}.mcp.lock"
        self._fd: int | None = None

    @property
    def is_held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            # Ensure file has at least 1 byte before locking byte 0 on Windows.
            os.lseek(fd, 0, os.SEEK_END)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b" ")
            os.lseek(fd, 0, os.SEEK_SET)

            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            owner = self._read_owner_info()
            detail = f" (held by pid={owner.get('pid')})" if owner and owner.get("pid") else ""
            raise ProfileLockedError(
                f"Chrome profile '{self.profile_dir.name}' is already in use by another process{detail}. "
                f"Lock file: {self.lock_path}"
            ) from exc

        self._fd = fd
        self._write_owner_info()

    def _write_owner_info(self) -> None:
        if self._fd is None:
            return
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "started_at": time.time(),
                "profile": str(self.profile_dir),
            }
        ).encode("utf-8")
        try:
            # Keep byte 0 locked; write payload starting at byte 1 so Windows lock stays valid.
            os.lseek(self._fd, 1, os.SEEK_SET)
            os.ftruncate(self._fd, 1 + len(payload))
            os.write(self._fd, payload)
        except OSError:
            pass

    def _read_owner_info(self) -> dict[str, Any] | None:
        try:
            # Read starting at byte 1 so we never touch locked byte 0 on Windows.
            fd = os.open(str(self.lock_path), os.O_RDONLY)
            try:
                os.lseek(fd, 1, os.SEEK_SET)
                raw = os.read(fd, 4096)
            finally:
                os.close(fd)
            if raw:
                return json.loads(raw.decode("utf-8", errors="ignore").strip())
        except Exception:
            pass
        return None

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "ProfileLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def cleanup_orphan_chrome(profile_dir: Path) -> int:
    """Terminate orphaned chrome.exe processes matching this exact --user-data-dir.

    MUST ONLY be called while holding ProfileLock for `profile_dir`.
    """
    resolved = str(Path(profile_dir).resolve())
    if os.name != "nt":
        return 0
    # Match exact --user-data-dir="<path>" bounded by quote, whitespace, or EOL (never kills web-account-10 when cleaning web-account-1).
    ps_script = (
        "$target = [Regex]::Escape($env:GWM_TARGET_PROFILE); "
        "$pattern = '--user-data-dir=\"?' + $target + '(?=[\"' + \"\\s\" + ']|$)'; "
        "$procs = Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -and ([Regex]::IsMatch($_.CommandLine, $pattern, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)) }; "
        "$count = 0; "
        "foreach ($p in $procs) { "
        "  try { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue; $count++ } catch {} "
        "}; "
        "Write-Output $count"
    )
    env = dict(os.environ)
    env["GWM_TARGET_PROFILE"] = resolved
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            creationflags=flags,
        )
        if proc.returncode == 0:
            out = (proc.stdout or "").strip().splitlines()
            if out and out[-1].isdigit():
                return int(out[-1])
    except Exception as exc:
        print(f"[gemini-web-mcp] orphan chrome cleanup warning: {exc}", file=sys.stderr)
    return 0

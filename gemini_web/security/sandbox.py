"""Cross-platform sandboxed command execution and process-tree termination."""

from __future__ import annotations

import asyncio
import ctypes
import functools
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .workspace_context import resolve_jailed_dir, scrub_env

_DEFAULT_DOCKER_IMAGE = "python:3.12-slim"
_READ_CHUNK_SIZE = 8192
_KILL_GRACE_SECONDS = 0.25
_IO_DRAIN_AFTER_KILL_SECONDS = 1.0


@dataclass(slots=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    duration_ms: int = 0
    sandbox_used: str = "none"


@functools.lru_cache(maxsize=1)
def _probe_bwrap() -> bool:
    """Probe once whether bubblewrap (bwrap) exists and can execute a sandboxed command."""
    if not sys.platform.startswith("linux"):
        return False
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False
    try:
        proc = subprocess.run(
            [
                bwrap,
                "--ro-bind", "/", "/",
                "--dev", "/dev",
                "--proc", "/proc",
                "--unshare-pid",
                "--die-with-parent",
                "--",
                "true",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _build_bwrap_argv(
    bwrap: str,
    workspace_root: Path,
    cwd: Path,
    command: str,
    *,
    allow_network: bool,
) -> list[str]:
    argv = [
        bwrap,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--bind", str(workspace_root), str(workspace_root),
        "--chdir", str(cwd),
        "--unshare-pid",
        "--die-with-parent",
    ]
    if not allow_network:
        argv.append("--unshare-net")
    argv.extend(["--", "/bin/sh", "-c", command])
    return argv


def _build_docker_argv(
    docker: str,
    workspace_root: Path,
    cwd: Path,
    command: str,
    *,
    allow_network: bool,
    container_name: str,
    image: str | None = None,
) -> list[str]:
    img = (image or os.environ.get("GEMINI_WEB_DOCKER_IMAGE") or _DEFAULT_DOCKER_IMAGE).strip()
    if not img:
        img = _DEFAULT_DOCKER_IMAGE
    rel_cwd = cwd.relative_to(workspace_root).as_posix()
    container_cwd = "/workspace" if rel_cwd == "." else f"/workspace/{rel_cwd}"
    argv = [
        docker,
        "run",
        "--rm",
        "-i",
        "--name", container_name,
        "-v", f"{workspace_root}:/workspace",
        "-w", container_cwd,
    ]
    if not allow_network:
        argv.append("--network=none")
    argv.extend([img, "/bin/sh", "-c", command])
    return argv


class _WinJobObject:
    """Thin ctypes wrapper around a Win32 Job Object with KILL_ON_JOB_CLOSE."""

    _JobObjectExtendedLimitInformation = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    def __init__(self) -> None:
        from ctypes import wintypes

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        self._k32 = k32
        self._handle: Any = None
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(
            handle,
            self._JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            k32.CloseHandle(handle)
            raise OSError(err, "SetInformationJobObject failed")
        self._handle = handle

    def assign_pid(self, pid: int) -> None:
        if not self._handle:
            raise OSError("Job object handle is closed")
        proc_handle = self._k32.OpenProcess(
            self._PROCESS_SET_QUOTA | self._PROCESS_TERMINATE,
            False,
            int(pid),
        )
        if not proc_handle:
            raise OSError(ctypes.get_last_error(), f"OpenProcess failed for pid={pid}")
        try:
            if not self._k32.AssignProcessToJobObject(self._handle, proc_handle):
                raise OSError(
                    ctypes.get_last_error(),
                    f"AssignProcessToJobObject failed for pid={pid}",
                )
        finally:
            self._k32.CloseHandle(proc_handle)

    def terminate(self, exit_code: int = 1) -> None:
        if self._handle:
            self._k32.TerminateJobObject(self._handle, exit_code)
            self.close()

    def close(self) -> None:
        if self._handle:
            self._k32.CloseHandle(self._handle)
            self._handle = None


async def _drain_stream(
    stream: asyncio.StreamReader | None,
    buf: bytearray,
    max_bytes: int,
    truncated_flag: list[bool],
) -> None:
    """Read stream to EOF, buffering at most max_bytes and discarding any excess."""
    if stream is None:
        return
    cap = max(0, max_bytes)
    while True:
        chunk = await stream.read(_READ_CHUNK_SIZE)
        if not chunk:
            break
        remaining = cap - len(buf)
        if remaining > 0:
            if len(chunk) <= remaining:
                buf.extend(chunk)
            else:
                buf.extend(chunk[:remaining])
                truncated_flag[0] = True
        else:
            truncated_flag[0] = True


async def _kill_docker_container(docker: str, container_name: str) -> None:
    try:
        killer = await asyncio.create_subprocess_exec(
            docker,
            "kill",
            container_name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        await asyncio.wait_for(killer.wait(), timeout=3.0)
    except (OSError, asyncio.TimeoutError, asyncio.CancelledError):
        pass


async def _taskkill_tree(pid: int) -> None:
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        await asyncio.wait_for(killer.wait(), timeout=3.0)
    except (OSError, asyncio.TimeoutError, asyncio.CancelledError):
        pass


async def _terminate_tree(
    proc: asyncio.subprocess.Process,
    wait_proc_task: asyncio.Task[int] | None,
    *,
    win_job: _WinJobObject | None,
    docker_info: tuple[str, str] | None,
) -> None:
    if docker_info is not None:
        await _kill_docker_container(docker_info[0], docker_info[1])

    if os.name == "nt":
        if win_job is not None:
            win_job.terminate(1)
        elif proc.pid:
            await _taskkill_tree(proc.pid)
        if wait_proc_task is not None and not wait_proc_task.done():
            await asyncio.wait({wait_proc_task}, timeout=_KILL_GRACE_SECONDS)
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        return

    pid = proc.pid
    if pid:
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if wait_proc_task is not None and not wait_proc_task.done():
        await asyncio.wait({wait_proc_task}, timeout=_KILL_GRACE_SECONDS)
    if pid:
        # Always sweep the process group with SIGKILL so surviving grandchildren die too.
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


async def run_sandboxed_command(
    command: str,
    cwd: str | Path,
    *,
    workspace_root: str | Path,
    timeout: float = 60.0,
    max_output_bytes: int = 128_000,
    sandbox_mode: str = "native",
    allow_network: bool = False,
    cancel_event: asyncio.Event | None = None,
    extra_env: dict[str, str] | None = None,
) -> CommandResult:
    """Run a shell command confined to workspace_root with scrubbed env and tree termination."""
    if sandbox_mode not in {"native", "docker", "none"}:
        raise ValueError(f"Unsupported sandbox_mode: {sandbox_mode!r}")

    root = Path(workspace_root).resolve()
    jailed_cwd = resolve_jailed_dir(root, str(cwd))
    started = time.monotonic()

    if cancel_event is not None and cancel_event.is_set():
        return CommandResult(
            exit_code=-1,
            stdout="",
            stderr="",
            cancelled=True,
            duration_ms=int((time.monotonic() - started) * 1000),
            sandbox_used="none",
        )

    env = scrub_env(extra=extra_env)
    docker_info: tuple[str, str] | None = None
    spawn_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": str(jailed_cwd),
        "env": env,
    }

    if sandbox_mode == "docker":
        docker = shutil.which("docker")
        if not docker:
            raise RuntimeError(
                "Docker sandbox requested (sandbox_mode='docker'), "
                "but 'docker' binary was not found on PATH."
            )
        container_name = f"gw-sandbox-{uuid.uuid4().hex[:12]}"
        argv = _build_docker_argv(
            docker,
            root,
            jailed_cwd,
            command,
            allow_network=allow_network,
            container_name=container_name,
        )
        docker_info = (docker, container_name)
        sandbox_used = "docker"
        if os.name == "nt":
            spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            spawn_kwargs["start_new_session"] = True
    elif os.name == "nt":
        argv = ["cmd.exe", "/c", command]
        spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        sandbox_used = "none"
    else:
        spawn_kwargs["start_new_session"] = True
        if sandbox_mode == "native" and _probe_bwrap():
            bwrap = shutil.which("bwrap") or "bwrap"
            argv = _build_bwrap_argv(
                bwrap,
                root,
                jailed_cwd,
                command,
                allow_network=allow_network,
            )
            sandbox_used = "bwrap"
        else:
            argv = ["/bin/sh", "-c", command]
            sandbox_used = "process-group"

    win_job: _WinJobObject | None = None
    proc: asyncio.subprocess.Process | None = None
    wait_proc_task: asyncio.Task[int] | None = None
    stdout_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    io_done_task: asyncio.Task[Any] | None = None
    cancel_task: asyncio.Task[bool] | None = None

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_trunc = [False]
    stderr_trunc = [False]
    timed_out = False
    cancelled = False

    try:
        proc = await asyncio.create_subprocess_exec(*argv, **spawn_kwargs)
        if os.name == "nt" and sandbox_mode != "docker":
            try:
                job = _WinJobObject()
                job.assign_pid(proc.pid)
                win_job = job
                sandbox_used = "job-object"
            except OSError:
                win_job = None
                sandbox_used = "none"
        elif os.name == "nt" and sandbox_mode == "docker":
            try:
                job = _WinJobObject()
                job.assign_pid(proc.pid)
                win_job = job
            except OSError:
                win_job = None

        wait_proc_task = asyncio.create_task(proc.wait())
        stdout_task = asyncio.create_task(
            _drain_stream(proc.stdout, stdout_buf, max_output_bytes, stdout_trunc)
        )
        stderr_task = asyncio.create_task(
            _drain_stream(proc.stderr, stderr_buf, max_output_bytes, stderr_trunc)
        )
        async def _wait_io() -> None:
            await asyncio.gather(wait_proc_task, stdout_task, stderr_task)

        io_done_task = asyncio.create_task(_wait_io())

        wait_set: set[asyncio.Task[Any]] = {io_done_task}
        if cancel_event is not None:
            cancel_task = asyncio.create_task(cancel_event.wait())
            wait_set.add(cancel_task)

        effective_timeout = max(0.0, float(timeout)) if timeout is not None else None
        done, _ = await asyncio.wait(
            wait_set,
            timeout=effective_timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )

        if cancel_task is not None and cancel_task in done and io_done_task not in done:
            cancelled = True
            await _terminate_tree(
                proc,
                wait_proc_task,
                win_job=win_job,
                docker_info=docker_info,
            )
        elif not done:
            timed_out = True
            await _terminate_tree(
                proc,
                wait_proc_task,
                win_job=win_job,
                docker_info=docker_info,
            )

        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)

        if timed_out or cancelled:
            if io_done_task is not None and not io_done_task.done():
                _, still_pending = await asyncio.wait(
                    {io_done_task}, timeout=_IO_DRAIN_AFTER_KILL_SECONDS
                )
                if still_pending:
                    io_done_task.cancel()
                    for t in (wait_proc_task, stdout_task, stderr_task):
                        if t is not None and not t.done():
                            t.cancel()
            await asyncio.gather(
                *(t for t in (io_done_task, wait_proc_task, stdout_task, stderr_task) if t is not None),
                return_exceptions=True,
            )
            exit_code = -1
        else:
            await io_done_task
            exit_code = int(proc.returncode if proc.returncode is not None else -1)

        return CommandResult(
            exit_code=exit_code,
            stdout=stdout_buf.decode("utf-8", errors="replace"),
            stderr=stderr_buf.decode("utf-8", errors="replace"),
            timed_out=timed_out,
            cancelled=cancelled,
            truncated=bool(stdout_trunc[0] or stderr_trunc[0]),
            duration_ms=int((time.monotonic() - started) * 1000),
            sandbox_used=sandbox_used,
        )
    except asyncio.CancelledError:
        if proc is not None:
            try:
                await _terminate_tree(
                    proc,
                    wait_proc_task,
                    win_job=win_job,
                    docker_info=docker_info,
                )
            except BaseException:
                pass
        for t in (cancel_task, io_done_task, wait_proc_task, stdout_task, stderr_task):
            if t is not None and not t.done():
                t.cancel()
        await asyncio.gather(
            *(t for t in (cancel_task, io_done_task, wait_proc_task, stdout_task, stderr_task) if t is not None),
            return_exceptions=True,
        )
        raise
    finally:
        if win_job is not None:
            win_job.close()

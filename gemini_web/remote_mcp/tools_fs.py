"""Workspace-jailed filesystem, search, and git MCP tools."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from ..control_bridge import BridgeClientProtocol
from ..security.workspace_context import (
    BINARY_EXTENSIONS,
    build_tree,
    get_git_context,
    get_git_log,
    get_git_show,
    glob_workspace,
    grep_workspace,
    read_workspace_file,
    resolve_jailed_dir,
    resolve_jailed_path,
)
from .server import ToolAuthError, authorize_tool_call, emit_tool_end

_MAX_DIFF_BYTES = 1_500_000  # stay safely under the 4 MiB control bridge frame limit


def _build_diff_payload(
    resolved_path: Path,
    old_text: str | None,
    new_text: str,
) -> dict[str, Any] | None:
    total_bytes = len(new_text.encode("utf-8")) + (
        len(old_text.encode("utf-8")) if old_text is not None else 0
    )
    if total_bytes > _MAX_DIFF_BYTES:
        return None
    return {
        "path": str(resolved_path),
        "oldText": old_text,
        "newText": new_text,
    }


def _atomic_write_utf8(target: Path, content: str, *, mode: int | None = None) -> None:
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(tmp_name)
        if os.name != "nt" and mode is not None:
            os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _prefix_grep_output(output: str, rel_dir: str) -> str:
    if not rel_dir or rel_dir == "." or output.startswith("["):
        return output
    prefix = f"{rel_dir}/"
    lines: list[str] = []
    for line in output.splitlines():
        if line.startswith("... [truncated"):
            lines.append(line)
        else:
            lines.append(f"{prefix}{line}")
    return "\n".join(lines)


def _read_text_for_edit(resolved: Path, display_path: str) -> tuple[str | None, str | None]:
    if not resolved.is_file():
        return None, f"Error: file not found: {display_path}"
    if resolved.suffix.lower() in BINARY_EXTENSIONS:
        return None, f"Error: cannot edit binary file: {display_path}"
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        return None, f"Error: failed to read {display_path}: {exc}"
    if b"\x00" in raw_bytes:
        return None, f"Error: cannot edit binary file: {display_path}"
    try:
        return raw_bytes.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, f"Error: file is not valid UTF-8: {display_path}"


def _read_existing_text_for_write(resolved: Path, display_path: str) -> tuple[str | None, bool, str | None]:
    """Return (old_text_or_None, existed, error_or_None)."""
    if not resolved.exists():
        return None, False, None
    if not resolved.is_file():
        return None, True, f"Error: path exists and is not a file: {display_path}"
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        return None, True, f"Error: failed to read existing file {display_path}: {exc}"
    if b"\x00" in raw_bytes:
        return None, True, f"Error: refusing to overwrite binary file: {display_path}"
    try:
        return raw_bytes.decode("utf-8"), True, None
    except UnicodeDecodeError:
        return None, True, f"Error: refusing to overwrite non-UTF-8 file: {display_path}"


def register_fs_tools(
    mcp_server: MCPServer,
    bridge: BridgeClientProtocol,
) -> dict[str, Any]:
    """Register filesystem, search, and git tools on mcp_server."""

    async def list_files(
        run_token: str,
        path: str = ".",
        max_depth: int = 3,
        max_entries: int = 200,
    ) -> str:
        """List files and directories inside the workspace as a deterministic tree."""
        clamped_depth = max(1, min(10, int(max_depth)))
        clamped_entries = max(1, min(1000, int(max_entries)))
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="list_files",
                kind="read",
                title=f"List {path}",
                args={
                    "path": path,
                    "max_depth": clamped_depth,
                    "max_entries": clamped_entries,
                },
            )
        except ToolAuthError as exc:
            return exc.message

        workspace_dir = str(run_info["workspace_dir"])
        try:
            target = await asyncio.to_thread(resolve_jailed_dir, workspace_dir, path)
            output = await asyncio.to_thread(
                build_tree,
                target,
                clamped_depth,
                clamped_entries,
            )
        except ValueError as exc:
            msg = f"Error: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="list_files",
                ok=False,
                preview=msg,
            )
            return msg

        ok = not output.startswith("[error:")
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="list_files",
            ok=ok,
            preview=output,
        )
        return output

    async def read_file(
        run_token: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        max_chars: int = 32000,
    ) -> str:
        """Read a UTF-8 text file (or line range) from the workspace with line numbers."""
        clamped_chars = max(100, min(128_000, int(max_chars)))
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="read_file",
                kind="read",
                title=f"Read {path}",
                args={
                    "path": path,
                    "start_line": start_line,
                    "end_line": end_line,
                    "max_chars": clamped_chars,
                },
            )
        except ToolAuthError as exc:
            return exc.message

        if start_line is not None and start_line < 1:
            msg = "Error: start_line must be >= 1"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="read_file",
                ok=False,
                preview=msg,
            )
            return msg
        if start_line is not None and end_line is not None and end_line < start_line:
            msg = "Error: end_line must be >= start_line"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="read_file",
                ok=False,
                preview=msg,
            )
            return msg

        workspace_dir = str(run_info["workspace_dir"])
        root = Path(workspace_dir).resolve()
        try:
            resolved = await asyncio.to_thread(resolve_jailed_path, root, path)
        except ValueError as exc:
            msg = f"Error: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="read_file",
                ok=False,
                preview=msg,
            )
            return msg

        if not resolved.is_file():
            msg = f"Error: file not found: {path}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="read_file",
                ok=False,
                preview=msg,
            )
            return msg
        if resolved.suffix.lower() in BINARY_EXTENSIONS:
            msg = f"Error: skipped binary file ({resolved.stat().st_size} bytes): {path}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="read_file",
                ok=False,
                preview=msg,
            )
            return msg

        rel_posix = resolved.relative_to(root).as_posix()
        if start_line is not None or end_line is not None:
            s = start_line if start_line is not None else 1
            e = end_line if end_line is not None else 999_999_999
            file_spec = f"{rel_posix}:{s}-{e}"
        else:
            file_spec = rel_posix

        output = await asyncio.to_thread(
            read_workspace_file,
            root,
            file_spec,
            clamped_chars,
        )
        ok = not (
            "\n[rejected:" in output
            or "\n[not found]" in output
            or "\n[skipped binary file" in output
            or "\n[read error:" in output
        )
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="read_file",
            ok=ok,
            preview=output,
        )
        return output

    async def edit_file(
        run_token: str,
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> str:
        """Edit an existing UTF-8 text file in the workspace using exact string replacement."""

        def _precheck(info: dict[str, Any]) -> str | None:
            if not old_string:
                return "Error: old_string must be non-empty"
            try:
                resolved = resolve_jailed_path(
                    str(info["workspace_dir"]),
                    path,
                    allow_missing=False,
                )
            except ValueError as exc:
                return f"Error: {exc}"
            _text, err = _read_text_for_edit(resolved, path)
            return err

        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="edit_file",
                kind="edit",
                title=f"Edit {path}",
                args={
                    "path": path,
                    "replace_all": bool(replace_all),
                    "old_chars": len(old_string),
                    "new_chars": len(new_string),
                    "old_preview": old_string[:500],
                    "new_preview": new_string[:500],
                },
                mutating=True,
                precheck=_precheck,
            )
        except ToolAuthError as exc:
            return exc.message

        workspace_dir = str(run_info["workspace_dir"])
        try:
            resolved = await asyncio.to_thread(
                resolve_jailed_path, workspace_dir, path, allow_missing=False
            )
        except ValueError as exc:
            msg = f"Error: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="edit_file",
                ok=False,
                preview=msg,
            )
            return msg

        old_text, read_err = await asyncio.to_thread(_read_text_for_edit, resolved, path)
        if read_err is not None or old_text is None:
            msg = read_err or f"Error: failed to read {path}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="edit_file",
                ok=False,
                preview=msg,
            )
            return msg

        count = old_text.count(old_string)
        if count == 0:
            msg = f"Error: old_string not found in {path}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="edit_file",
                ok=False,
                preview=msg,
            )
            return msg
        if count > 1 and not replace_all:
            msg = (
                f"Error: old_string matched {count} times in {path}; "
                "include more surrounding context or set replace_all=True"
            )
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="edit_file",
                ok=False,
                preview=msg,
            )
            return msg

        new_text = (
            old_text.replace(old_string, new_string)
            if replace_all
            else old_text.replace(old_string, new_string, 1)
        )
        replaced_count = count if replace_all else 1

        try:
            mode = (os.stat(resolved).st_mode & 0o777) if os.name != "nt" else None
            await asyncio.to_thread(_atomic_write_utf8, resolved, new_text, mode=mode)
        except OSError as exc:
            msg = f"Error: failed to write {path}: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="edit_file",
                ok=False,
                preview=msg,
            )
            return msg

        result_msg = f"Edited {path} ({replaced_count} replacement(s))"
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="edit_file",
            ok=True,
            preview=result_msg,
            diff=_build_diff_payload(resolved, old_text, new_text),
        )
        return result_msg

    async def write_file(
        run_token: str,
        path: str,
        content: str,
    ) -> str:
        """Create or overwrite a UTF-8 text file strictly inside the workspace."""

        def _precheck(info: dict[str, Any]) -> str | None:
            if "\x00" in content:
                return "Error: content contains null bytes"
            try:
                resolved = resolve_jailed_path(
                    str(info["workspace_dir"]),
                    path,
                    allow_missing=True,
                )
            except ValueError as exc:
                return f"Error: {exc}"
            if resolved.suffix.lower() in BINARY_EXTENSIONS:
                return f"Error: cannot write binary file extension: {path}"
            if resolved.exists() and not resolved.is_file():
                return f"Error: path exists and is not a file: {path}"
            return None

        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="write_file",
                kind="edit",
                title=f"Write {path}",
                args={
                    "path": path,
                    "bytes": len(content.encode("utf-8")),
                },
                mutating=True,
                precheck=_precheck,
            )
        except ToolAuthError as exc:
            return exc.message

        workspace_dir = str(run_info["workspace_dir"])
        root = Path(workspace_dir).resolve()
        try:
            resolved = await asyncio.to_thread(
                resolve_jailed_path, root, path, allow_missing=True
            )
        except ValueError as exc:
            msg = f"Error: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="write_file",
                ok=False,
                preview=msg,
            )
            return msg

        old_text, existed, read_err = await asyncio.to_thread(
            _read_existing_text_for_write, resolved, path
        )
        if read_err is not None:
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="write_file",
                ok=False,
                preview=read_err,
            )
            return read_err

        def _create_and_write() -> None:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            # Defense-in-depth: verify resolved parent remains strictly inside root.
            resolved.parent.resolve().relative_to(root)
            mode = (
                (os.stat(resolved).st_mode & 0o777)
                if (existed and os.name != "nt")
                else (0o644 if os.name != "nt" else None)
            )
            _atomic_write_utf8(resolved, content, mode=mode)

        try:
            await asyncio.to_thread(_create_and_write)
        except (OSError, ValueError) as exc:
            msg = f"Error: failed to write {path}: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="write_file",
                ok=False,
                preview=msg,
            )
            return msg

        action = "Updated" if existed else "Created"
        size_bytes = len(content.encode("utf-8"))
        result_msg = f"{action} {path} ({size_bytes} bytes)"
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="write_file",
            ok=True,
            preview=result_msg,
            diff=_build_diff_payload(resolved, old_text, content),
        )
        return result_msg

    async def search(
        run_token: str,
        pattern: str,
        path: str = ".",
        max_matches: int = 60,
    ) -> str:
        """Search text files inside the workspace (or subdirectory) using a regex pattern."""
        clamped_matches = max(1, min(500, int(max_matches)))
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="search",
                kind="search",
                title=f"Search {pattern!r}",
                args={"pattern": pattern, "path": path, "max_matches": clamped_matches},
            )
        except ToolAuthError as exc:
            return exc.message

        root = Path(str(run_info["workspace_dir"])).resolve()
        try:
            target = await asyncio.to_thread(resolve_jailed_dir, root, path)
            raw_output = await asyncio.to_thread(
                grep_workspace, target, pattern, clamped_matches
            )
        except ValueError as exc:
            msg = f"Error: {exc}"
            await emit_tool_end(
                bridge,
                run_token,
                tool_call_id=tool_call_id,
                tool_name="search",
                ok=False,
                preview=msg,
            )
            return msg

        rel_dir = target.relative_to(root).as_posix()
        output = _prefix_grep_output(raw_output, rel_dir)
        ok = not output.startswith("[grep error:")
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="search",
            ok=ok,
            preview=output,
        )
        return output

    async def glob_files(
        run_token: str,
        pattern: str,
        max_results: int = 100,
    ) -> str:
        """Find files inside the workspace matching a glob pattern."""
        clamped_results = max(1, min(500, int(max_results)))
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="glob_files",
                kind="search",
                title=f"Glob {pattern!r}",
                args={"pattern": pattern, "max_results": clamped_results},
            )
        except ToolAuthError as exc:
            return exc.message

        output = await asyncio.to_thread(
            glob_workspace,
            str(run_info["workspace_dir"]),
            pattern,
            clamped_results,
        )
        ok = not (
            output.startswith("[glob error:") or output.startswith("[glob rejected:")
        )
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="glob_files",
            ok=ok,
            preview=output,
        )
        return output

    async def git_status(run_token: str) -> str:
        """Return git status (--short --branch) for the workspace."""
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="git_status",
                kind="read",
                title="Git status",
                args={},
            )
        except ToolAuthError as exc:
            return exc.message

        output = await asyncio.to_thread(
            get_git_context,
            str(run_info["workspace_dir"]),
            False,
        )
        ok = not output.startswith("[not a git repository]")
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="git_status",
            ok=ok,
            preview=output,
        )
        return output

    async def git_diff(run_token: str, max_chars: int = 24000) -> str:
        """Return git status and unstaged diff for the workspace."""
        clamped_chars = max(500, min(128_000, int(max_chars)))
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="git_diff",
                kind="read",
                title="Git diff",
                args={"max_chars": clamped_chars},
            )
        except ToolAuthError as exc:
            return exc.message

        output = await asyncio.to_thread(
            get_git_context,
            str(run_info["workspace_dir"]),
            True,
            clamped_chars,
        )
        ok = not output.startswith("[not a git repository]")
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="git_diff",
            ok=ok,
            preview=output,
        )
        return output

    async def git_log(run_token: str, limit: int = 15) -> str:
        """Return recent git commits (--oneline) for the workspace."""
        bounded_limit = max(1, min(30, int(limit)))
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="git_log",
                kind="read",
                title=f"Git log ({bounded_limit})",
                args={"limit": bounded_limit},
            )
        except ToolAuthError as exc:
            return exc.message

        output = await asyncio.to_thread(
            get_git_log,
            str(run_info["workspace_dir"]),
            bounded_limit,
        )
        ok = not (
            output.startswith("[not a git repository]")
            or output.startswith("[git log error:")
        )
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="git_log",
            ok=ok,
            preview=output,
        )
        return output

    async def git_show(run_token: str, ref: str) -> str:
        """Show commit metadata and patch for a validated git ref."""
        try:
            run_info, tool_call_id = await authorize_tool_call(
                bridge,
                run_token,
                tool_name="git_show",
                kind="read",
                title=f"Git show {ref}",
                args={"ref": ref},
            )
        except ToolAuthError as exc:
            return exc.message

        output = await asyncio.to_thread(
            get_git_show,
            str(run_info["workspace_dir"]),
            ref,
        )
        ok = not (
            "\n[rejected:" in output
            or "\n[git show failed:" in output
            or "\n[git show error:" in output
            or "\n[error:" in output
        )
        await emit_tool_end(
            bridge,
            run_token,
            tool_call_id=tool_call_id,
            tool_name="git_show",
            ok=ok,
            preview=output,
        )
        return output

    tools = {
        "list_files": list_files,
        "read_file": read_file,
        "edit_file": edit_file,
        "write_file": write_file,
        "search": search,
        "glob_files": glob_files,
        "git_status": git_status,
        "git_diff": git_diff,
        "git_log": git_log,
        "git_show": git_show,
    }
    for name, fn in tools.items():
        mcp_server.tool(name=name, structured_output=False)(fn)
    return tools

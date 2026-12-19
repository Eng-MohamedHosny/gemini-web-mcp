"""Cross-platform folder-jailed workspace context and environment scrubbing helpers."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import stat
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".turbo",
    "out",
    "bin",
    "obj",
    ".idea",
    ".vs",
    "profiles",
    "logs",
}

SECRET_DIR_NAMES = {
    ".git",
    "profiles",
    "logs",
    ".ssh",
    ".aws",
    ".gnupg",
    ".cloudflared",
    ".t3",
    "oauth",
}

SECRET_FILE_PATTERNS = (
    "accounts.json",
    "accounts*.json",
    "sessions.json",
    "sessions*.json",
    "cookies.json",
    "cookies*.json",
    "credentials*.json",
    "oauth_state.json",
    "oauth_state*.json",
    "bridge.json",
    "service-account*.json",
    "*.cookie",
    "*.cookies",
    ".env",
    ".env.*",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    "passphrase",
    "passphrase.*",
    "*.pem",
    "*.key",
    "*.p8",
    "*.pfx",
    "*.p12",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.tfstate",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_ecdsa.*",
)

_SAFE_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}
_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_WIN_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")

_SECRET_ENV_PATTERNS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSPHRASE",
    "API_KEY",
    "APIKEY",
    "COOKIE",
    "PRIVATE_KEY",
    "AUTH",
    "CREDENTIAL",
    "AWS_",
    "GH_",
    "GITHUB_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_API",
    "NPM_TOKEN",
    "PYPI_",
    "TAILSCALE_AUTHKEY",
    "CLOUDFLARE_",
)

_SAFE_ENV_VARS = frozenset({
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "TEMP",
    "TMP",
    "TMPDIR",
    "SHELL",
    "TERM",
    "LANG",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "NODE_PATH",
    "USER",
    "USERNAME",
    "LOGNAME",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
})
_SAFE_ENV_PREFIXES = ("LC_",)


def scrub_env(
    base_env: dict[str, str] | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a copy of base_env with secret variables stripped and safe OS vars preserved."""
    source = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper in _SAFE_ENV_VARS or upper.startswith(_SAFE_ENV_PREFIXES):
            clean[key] = value
            continue
        if any(pat in upper for pat in _SECRET_ENV_PATTERNS):
            continue
        clean[key] = value
    if extra:
        clean.update(extra)
    return clean


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink, Windows Junction, or other reparse point."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def is_secret_path(rel_posix: str) -> bool:
    """Return True if any directory segment or filename matches sensitive/secret paths."""
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p]
    if not parts:
        return False
    # Deny sensitive folders (e.g. profiles/*, .git/*, .ssh/*, logs/*) at any depth
    for seg in parts[:-1]:
        if seg.lower() in SECRET_DIR_NAMES:
            return True
    name = parts[-1].lower()
    if name in SECRET_DIR_NAMES:
        return True
    if name in _SAFE_ENV_EXAMPLES:
        return False
    for pat in SECRET_FILE_PATTERNS:
        if fnmatch.fnmatchcase(name, pat):
            return True
    return False


BINARY_EXTENSIONS = {
    ".exe", ".dll", ".pdb", ".obj", ".o", ".a", ".lib", ".so", ".dylib",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svgz",
    ".pdf", ".zip", ".7z", ".tar", ".gz", ".rar", ".woff", ".woff2", ".ttf",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".sqlite", ".db", ".pyc", ".pyd",
}


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Failed to resolve path safely: {path}") from exc


def _check_inside_root(candidate: Path, root: Path, display_path: str) -> Path:
    try:
        return candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path escapes workspace root: {display_path}") from exc


def _walk_and_verify_components(
    root: Path,
    parts: list[str],
    display_path: str,
) -> Path:
    """Walk path components from root, rejecting any symlink/junction or traversal escape."""
    cur = root
    for part in parts:
        if not part or part == ".":
            continue
        if part == "..":
            cur = cur.parent
            _check_inside_root(_safe_resolve(cur), root, display_path)
            continue
        cur = cur / part
        if is_reparse_or_symlink(cur):
            target = _safe_resolve(cur)
            rel_target = _check_inside_root(target, root, display_path)
            if is_secret_path(rel_target.as_posix()):
                raise ValueError(f"Access denied (sensitive file): {rel_target.as_posix()}")
            cur = target
    return cur


def resolve_jailed_path(
    workspace_dir: str | Path,
    rel_path: str,
    *,
    allow_missing: bool = False,
) -> Path:
    """Resolve rel_path strictly inside workspace_dir; raise ValueError on escape or secret path.

    Defends against null bytes, absolute paths outside workspace_dir (including Windows drive
    and UNC paths), traversal escapes, and symlinks/Windows junctions pointing outside root
    or into sensitive paths. When allow_missing=True (e.g. write targets), all existing parent
    ancestors and any existing leaf symlink are verified, and the target relative path is checked
    against the secret denylist.
    """
    root = _safe_resolve(Path(workspace_dir))
    if not root.is_dir():
        raise ValueError(f"Workspace directory does not exist: {root}")
    if not isinstance(rel_path, str):
        raise ValueError("Path must be a string")
    if "\x00" in rel_path:
        raise ValueError("Invalid path: contains null byte")
    raw = rel_path.strip()
    if not raw:
        raise ValueError("Empty file path")

    raw_path = Path(raw)
    is_win_abs = bool(_WIN_ABS_RE.match(raw))
    if raw_path.is_absolute() or is_win_abs:
        if is_win_abs and os.name != "nt":
            raise ValueError(f"Path escapes workspace root: {rel_path}")
        ws_abs = Path(workspace_dir).absolute()
        rel_parts: list[str] | None = None
        for base in (root, ws_abs):
            try:
                rel_parts = list(raw_path.relative_to(base).parts)
                break
            except ValueError:
                continue
        if rel_parts is None:
            resolved_abs = _safe_resolve(raw_path)
            rel_abs = _check_inside_root(resolved_abs, root, rel_path)
            rel_parts = list(rel_abs.parts)
    else:
        rel_parts = [p for p in raw.replace("\\", "/").split("/") if p]

    # Check the requested relative path before following symlinks so secret aliases are blocked
    raw_rel_posix = "/".join(p for p in rel_parts if p and p != ".")
    if raw_rel_posix and is_secret_path(raw_rel_posix):
        raise ValueError(f"Access denied (sensitive file): {raw_rel_posix}")

    if allow_missing:
        # Walk existing ancestors (and target itself if it exists as a symlink/junction)
        walked = _walk_and_verify_components(root, rel_parts, rel_path)
        candidate = _safe_resolve(walked)
    else:
        walked = _walk_and_verify_components(root, rel_parts, rel_path)
        candidate = _safe_resolve(walked)

    rel = _check_inside_root(candidate, root, rel_path)
    rel_posix = rel.as_posix()
    if rel_posix != "." and is_secret_path(rel_posix):
        raise ValueError(f"Access denied (sensitive file): {rel_posix}")
    return candidate


def resolve_jailed_dir(workspace_dir: str | Path, rel_path: str = ".") -> Path:
    """Resolve a directory strictly inside workspace_dir; raise ValueError on escape or non-dir."""
    root = _safe_resolve(Path(workspace_dir))
    if not root.is_dir():
        raise ValueError(f"Workspace directory does not exist: {root}")
    if not isinstance(rel_path, str):
        raise ValueError("Directory path must be a string")
    if "\x00" in rel_path:
        raise ValueError("Invalid path: contains null byte")
    cleaned = rel_path.strip()
    if not cleaned or cleaned.replace("\\", "/") in {".", "./"}:
        return root
    target = resolve_jailed_path(root, cleaned, allow_missing=False)
    if not target.is_dir():
        raise ValueError(f"Directory does not exist inside workspace: {rel_path}")
    return target


def build_tree(
    workspace_dir: str | Path,
    max_depth: int = 4,
    max_entries: int = 250,
) -> str:
    """Return a compact, deterministic directory tree of workspace_dir."""
    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        return f"[error: workspace not found: {root}]"

    lines: list[str] = [f"{root.name}/"]
    count = 0
    truncated = False

    def walk(current: Path, depth: int, prefix: str) -> None:
        nonlocal count, truncated
        if depth > max_depth or truncated:
            return
        try:
            entries = sorted(
                current.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except OSError:
            return

        filtered: list[Path] = []
        for e in entries:
            if is_reparse_or_symlink(e):
                try:
                    e.resolve().relative_to(root)
                except (OSError, RuntimeError, ValueError):
                    continue
            if e.is_dir() and (e.name in IGNORED_DIRS or e.name.lower() in SECRET_DIR_NAMES):
                continue
            if not e.is_dir() and is_secret_path(e.name):
                continue
            filtered.append(e)

        for idx, entry in enumerate(filtered):
            if count >= max_entries:
                truncated = True
                return
            connector = "`-- " if idx == len(filtered) - 1 else "|-- "
            suffix = "/" if entry.is_dir() else ""
            lines.append(f"{prefix}{connector}{entry.name}{suffix}")
            count += 1
            if entry.is_dir() and depth < max_depth and not is_reparse_or_symlink(entry):
                ext = "    " if idx == len(filtered) - 1 else "|   "
                walk(entry, depth + 1, prefix + ext)

    walk(root, 1, "")
    if truncated:
        lines.append(f"... [truncated at {max_entries} entries]")
    return "\n".join(lines)


INLINE_FILE_THRESHOLD = 12000
MAX_ATTACHMENTS_PER_TURN = 10

_OUTLINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:async\s+)?def\s+[A-Za-z_]\w*"
    r"|class\s+[A-Za-z_]\w*"
    r"|(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+[A-Za-z_$][\w$]*"
    r"|(?:export\s+)?(?:interface|type|enum)\s+[A-Za-z_$][\w$]*"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+[A-Za-z_]\w*"
    r"|func\s+(?:\([^)]*\)\s*)?[A-Za-z_]\w*"
    r")",
)


def extract_symbol_outline(text: str, max_symbols: int = 40) -> str:
    """Return a compact line-numbered outline of top-level/notable symbols."""
    hits: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if _OUTLINE_RE.match(line):
            hits.append(f"  L{lineno}: {line.strip()[:120]}")
            if len(hits) >= max_symbols:
                hits.append(f"  ... [outline truncated at {max_symbols} symbols]")
                break
    return "\n".join(hits)


def prepare_workspace_file(
    workspace_dir: str | Path,
    file_spec: str,
    *,
    inline_threshold: int = INLINE_FILE_THRESHOLD,
    max_inline_chars: int = 24000,
    auto_attach_large: bool = False,
) -> tuple[str, Path | None]:
    """Return (prompt_section, attachment_path_or_None).

    - Small files (<= inline_threshold) and explicit line ranges are inlined with exact line numbers.
    - Large whole text files (> inline_threshold) send a clean compact Symbol Outline + head preview
      so chat context stays clean and Neon can request exact line ranges (e.g. file.py:500-650)
      without hitting Gemini Web's unstable processSession file-upload transport.
    - Set auto_attach_large=True only if native upload is explicitly desired.
    """
    rel_path, start_line, end_line = parse_file_spec(file_spec)
    try:
        path = resolve_jailed_path(workspace_dir, rel_path)
    except ValueError as e:
        return (f"=== {file_spec} ===\n[rejected: {e}]", None)

    if not path.is_file():
        return (f"=== {file_spec} ===\n[not found]", None)

    size_bytes = path.stat().st_size
    if path.suffix.lower() in BINARY_EXTENSIONS:
        return (f"=== {rel_path} ===\n[skipped binary file ({size_bytes} bytes); use attach_files if needed]", None)

    # Explicit line range -> always inline with exact line numbers
    if start_line is not None or end_line is not None:
        return (read_workspace_file(workspace_dir, file_spec, max_chars=max_inline_chars), None)

    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return (f"=== {file_spec} ===\n[read error: {e}]", None)

    if len(raw) <= inline_threshold:
        return (read_workspace_file(workspace_dir, file_spec, max_chars=max_inline_chars), None)

    all_lines = raw.splitlines()
    total_lines = len(all_lines)
    outline = extract_symbol_outline(raw, max_symbols=80)

    if auto_attach_large:
        summary = f"=== {rel_path} (ATTACHED as native file: {total_lines} lines, {size_bytes} bytes) ==="
        if outline:
            summary += f"\nSymbol outline:\n{outline}"
        return (summary, path)

    preview_count = min(60, total_lines)
    head_preview = "\n".join(f"{i}: {all_lines[i - 1]}" for i in range(1, preview_count + 1))
    parts = [
        f"=== {rel_path} (LARGE FILE OUTLINE: {total_lines} lines, {size_bytes} bytes) ===",
        "To keep chat context clean, only the symbol outline and head preview are shown. "
        f"Request exact slices via `need_files: [\"{rel_path}:START-END\"]` or search with `grep`.",
    ]
    if outline:
        parts.append(f"Symbol outline:\n{outline}")
    parts.append(f"Head preview (lines 1-{preview_count}):\n{head_preview}")
    return ("\n\n".join(parts), None)


def parse_file_spec(spec: str) -> tuple[str, int | None, int | None]:
    """Parse 'path/to/file.py' or 'path/to/file.py:10-120'."""
    m = re.match(r"^(.*?):(\d+)-(\d+)$", spec.strip())
    if m:
        return m.group(1), int(m.group(2)), int(m.group(3))
    m_single = re.match(r"^(.*?):(\d+)$", spec.strip())
    if m_single:
        line = int(m_single.group(2))
        return m_single.group(1), max(1, line - 15), line + 45
    return spec.strip(), None, None


def read_workspace_file(
    workspace_dir: str | Path,
    file_spec: str,
    max_chars: int = 24000,
) -> str:
    """Safely read a text file (or line range) from workspace_dir with line numbers."""
    rel_path, start_line, end_line = parse_file_spec(file_spec)
    try:
        path = resolve_jailed_path(workspace_dir, rel_path)
    except ValueError as e:
        return f"=== {file_spec} ===\n[rejected: {e}]"

    if not path.is_file():
        return f"=== {file_spec} ===\n[not found]"
    if path.suffix.lower() in BINARY_EXTENSIONS:
        return f"=== {file_spec} ===\n[skipped binary file ({path.stat().st_size} bytes)]"

    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"=== {file_spec} ===\n[read error: {e}]"

    all_lines = raw.splitlines()
    total = len(all_lines)
    s = max(1, start_line or 1)
    e = min(total, end_line or total)
    if s > total:
        return f"=== {rel_path} (total {total} lines) ===\n[requested start line {s} > {total}]"

    numbered = [f"{i}: {all_lines[i - 1]}" for i in range(s, e + 1)]
    body = "\n".join(numbered)
    trunc_note = ""
    if len(body) > max_chars:
        body = body[:max_chars]
        trunc_note = f"\n... [truncated at {max_chars} chars; request a narrower line range like {rel_path}:1-200]"

    header = f"=== {rel_path} (lines {s}-{e} of {total}) ==="
    return f"{header}\n{body}{trunc_note}"


def grep_workspace(
    workspace_dir: str | Path,
    pattern: str,
    max_matches: int = 40,
) -> str:
    """Search text files inside workspace_dir for regex pattern."""
    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        return f"[grep error: workspace not found: {root}]"
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return f"[grep error: invalid regex {pattern!r}: {e}]"

    matches: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in IGNORED_DIRS and d.lower() not in SECRET_DIR_NAMES
        )
        for fname in sorted(filenames):
            if is_secret_path(fname):
                continue
            fpath = Path(dirpath) / fname
            try:
                rel_path = fpath.resolve().relative_to(root)
            except (OSError, RuntimeError, ValueError):
                continue
            if is_secret_path(rel_path.as_posix()):
                continue
            if fpath.suffix.lower() in BINARY_EXTENSIONS:
                continue
            try:
                if fpath.stat().st_size > 20_000_000:
                    continue
                rel = fpath.relative_to(root).as_posix()
                with fpath.open("r", encoding="utf-8", errors="ignore") as fh:
                    for lineno, line in enumerate(fh, 1):
                        if rx.search(line):
                            matches.append(f"{rel}:{lineno}: {line.strip()[:200]}")
                            if len(matches) >= max_matches:
                                matches.append(f"... [truncated at {max_matches} matches]")
                                return "\n".join(matches)
            except OSError:
                continue
    if not matches:
        return f"[no matches for {pattern!r}]"
    return "\n".join(matches)


def _glob_matches(rel_posix: str, pattern: str) -> bool:
    """Match a relative POSIX path against a glob pattern, supporting '**/'."""
    if fnmatch.fnmatchcase(rel_posix, pattern):
        return True
    if "**/" in pattern:
        collapsed = pattern
        while "**/" in collapsed:
            collapsed = collapsed.replace("**/", "", 1)
            if fnmatch.fnmatchcase(rel_posix, collapsed):
                return True
    try:
        if PurePosixPath(rel_posix).match(pattern):
            return True
    except ValueError:
        pass
    return False


def glob_workspace(
    workspace_dir: str | Path,
    pattern: str,
    max_results: int = 100,
) -> str:
    """Folder-jailed glob search inside workspace_dir skipping IGNORED_DIRS."""
    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        return f"[glob error: workspace not found: {root}]"

    raw_pat = pattern.strip() if isinstance(pattern, str) else ""
    if not raw_pat:
        return "[glob rejected: empty pattern]"

    pat = raw_pat.replace("\\", "/")
    if (
        pat.startswith("/")
        or pat.startswith("~")
        or re.match(r"^[A-Za-z]:", pat)
        or Path(raw_pat).is_absolute()
        or ".." in pat
    ):
        return f"[glob rejected: unsafe pattern {pattern!r}]"

    limit = max(1, int(max_results))
    matched: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in IGNORED_DIRS and d.lower() not in SECRET_DIR_NAMES
        )
        for fname in sorted(filenames):
            if is_secret_path(fname):
                continue
            fpath = Path(dirpath) / fname
            try:
                rel_resolved = fpath.resolve().relative_to(root)
            except (OSError, RuntimeError, ValueError):
                continue
            if is_secret_path(rel_resolved.as_posix()):
                continue
            rel = fpath.relative_to(root).as_posix()
            if _glob_matches(rel, pat):
                matched.append(rel)

    matched.sort()
    if not matched:
        return f"[no files matching {pattern!r}]"
    if len(matched) > limit:
        return "\n".join(matched[:limit]) + f"\n... [truncated at {limit} results]"
    return "\n".join(matched)


def get_git_log(
    workspace_dir: str | Path,
    limit: int = 15,
) -> str:
    """Return recent git commits (--oneline) bounded to 1..30."""
    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        return f"[git log error: workspace not found: {root}]"

    bounded = max(1, min(30, int(limit)))
    try:
        proc = subprocess.run(
            ["git", "log", "--oneline", "-n", str(bounded)],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"[git log error: {exc}]"

    if proc.returncode != 0:
        return "[not a git repository]"
    out = proc.stdout.strip()
    return f"=== git log -n {bounded} ===\n{out or '(no commits)'}"


_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/~^@+-]+$")


def get_git_show(
    workspace_dir: str | Path,
    ref: str,
    max_chars: int = 16000,
) -> str:
    """Safely run `git show --stat -p <ref> --` after strict ref validation."""
    cleaned = ref.strip() if isinstance(ref, str) else ""
    if not cleaned or cleaned.startswith("-") or not _GIT_REF_RE.match(cleaned):
        return f"=== git show {ref} ===\n[rejected: invalid git ref {ref!r}]"

    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        return f"=== git show {cleaned} ===\n[error: workspace not found: {root}]"

    try:
        proc = subprocess.run(
            ["git", "show", "--no-ext-diff", "--no-textconv", "--stat", "-p", cleaned, "--"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"=== git show {cleaned} ===\n[git show error: {exc}]"

    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or "not a git repository or unknown ref"
        return f"=== git show {cleaned} ===\n[git show failed: {err}]"

    out = proc.stdout.strip()
    if len(out) > max_chars:
        out = out[:max_chars] + f"\n... [truncated at {max_chars} chars]"
    return f"=== git show {cleaned} ===\n{out}"


def get_git_context(
    workspace_dir: str | Path,
    include_diff: bool = False,
    max_chars: int = 16000,
) -> str:
    """Return git status (and optionally git diff) if workspace_dir is a git repo."""
    root = Path(workspace_dir).resolve()
    parts: list[str] = []

    def run_git(args: list[str]) -> str | None:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=_SUBPROCESS_FLAGS,
            )
            if proc.returncode != 0:
                return None
            return proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None

    status = run_git(["status", "--short", "--branch"])
    if status is None:
        return "[not a git repository]"
    parts.append(f"=== git status ===\n{status or '(clean)'}")

    if include_diff:
        diff_stat = run_git(["diff", "--no-ext-diff", "--no-textconv", "--stat"])
        diff_body = run_git(["diff", "--no-ext-diff", "--no-textconv"])
        if diff_stat:
            parts.append(f"=== git diff --stat ===\n{diff_stat}")
        if diff_body:
            if len(diff_body) > max_chars:
                diff_body = diff_body[:max_chars] + f"\n... [diff truncated at {max_chars} chars]"
            parts.append(f"=== git diff ===\n{diff_body}")
        else:
            parts.append("=== git diff ===\n(no unstaged diff)")

    return "\n\n".join(parts)


_NEON_REQ_BLOCK = re.compile(
    r"```neon-request\s*(\{.*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)


_NEON_REQ_KEYS = {
    "need_files",
    "attach_files",
    "grep",
    "glob",
    "git_diff",
    "git_log",
    "git_show",
}


def _extract_fallback_request_json(text: str) -> dict[str, Any] | None:
    """Scan from the end for the last top-level JSON object with known request keys."""
    decoder = json.JSONDecoder()
    idx = len(text)
    while idx > 0:
        pos = text.rfind("{", 0, idx)
        if pos == -1:
            break
        try:
            obj, _ = decoder.raw_decode(text, pos)
            if isinstance(obj, dict) and (_NEON_REQ_KEYS & set(obj.keys())):
                return obj
        except json.JSONDecodeError:
            pass
        idx = pos
    return None


def parse_neon_resource_request(text: str) -> dict[str, Any] | None:
    """Extract a ```neon-request { ... } ``` block (or fallback JSON) if Neon asked for workspace resources."""
    if not text:
        return None
    data: Any = None
    matches = list(_NEON_REQ_BLOCK.finditer(text))
    if matches:
        for m in reversed(matches):
            try:
                cand = json.loads(m.group(1))
                if isinstance(cand, dict):
                    data = cand
                    break
            except json.JSONDecodeError:
                continue
    if data is None:
        data = _extract_fallback_request_json(text)
    if not isinstance(data, dict):
        return None

    def _to_str_list(val: Any, limit: int) -> list[str]:
        if isinstance(val, str):
            val = [val]
        if not isinstance(val, list):
            return []
        return [x for x in val if isinstance(x, str) and x.strip()][:limit]

    need_files = _to_str_list(data.get("need_files"), 12)
    attach_files = _to_str_list(data.get("attach_files"), 8)
    grep_queries = _to_str_list(data.get("grep"), 6)
    glob_patterns = _to_str_list(data.get("glob"), 6)
    want_diff = bool(data.get("git_diff", False))
    git_show_refs = _to_str_list(data.get("git_show"), 3)

    raw_git_log = data.get("git_log", False)
    git_log_limit: int | None = None
    if isinstance(raw_git_log, bool):
        if raw_git_log:
            git_log_limit = 15
    elif isinstance(raw_git_log, int) and raw_git_log > 0:
        git_log_limit = max(1, min(30, raw_git_log))

    if (
        not need_files
        and not attach_files
        and not grep_queries
        and not glob_patterns
        and not want_diff
        and not git_log_limit
        and not git_show_refs
    ):
        return None

    return {
        "need_files": need_files,
        "attach_files": attach_files,
        "grep": grep_queries,
        "glob": glob_patterns,
        "git_diff": want_diff,
        "git_log": git_log_limit,
        "git_show": git_show_refs,
    }


def fulfill_neon_request_with_attachments(
    workspace_dir: str | Path,
    req: dict[str, Any],
    *,
    inline_threshold: int = INLINE_FILE_THRESHOLD,
    auto_attach_large: bool = False,
) -> tuple[str, list[Path]]:
    """Gather requested workspace resources, optionally auto-attaching large files as native uploads."""
    sections: list[str] = ["Here are the additional workspace resources you requested:"]
    attachments: list[Path] = []
    seen_attach: set[Path] = set()

    def _add_attachment(p: Path) -> bool:
        if p in seen_attach:
            return True
        if len(attachments) >= MAX_ATTACHMENTS_PER_TURN:
            return False
        seen_attach.add(p)
        attachments.append(p)
        return True

    for fspec in req.get("need_files", []):
        section, attach_path = prepare_workspace_file(
            workspace_dir,
            fspec,
            inline_threshold=inline_threshold,
            auto_attach_large=auto_attach_large,
        )
        if attach_path is not None:
            if not _add_attachment(attach_path):
                section = read_workspace_file(workspace_dir, fspec)
        sections.append(section)

    for rel in req.get("attach_files", []):
        try:
            p = resolve_jailed_path(workspace_dir, rel)
        except ValueError as e:
            sections.append(f"=== attach {rel} ===\n[rejected: {e}]")
            continue
        if not p.is_file():
            sections.append(f"=== attach {rel} ===\n[not found]")
            continue
        if _add_attachment(p):
            sections.append(f"=== {rel} (ATTACHED as native file: {p.stat().st_size} bytes) ===")
        else:
            sections.append(f"=== attach {rel} ===\n[skipped: per-turn attachment limit ({MAX_ATTACHMENTS_PER_TURN}) reached]")

    for pattern in req.get("glob", []):
        sections.append(f"=== glob: {pattern} ===\n{glob_workspace(workspace_dir, pattern)}")
    for pattern in req.get("grep", []):
        sections.append(f"=== grep: {pattern} ===\n{grep_workspace(workspace_dir, pattern)}")
    if req.get("git_diff"):
        sections.append(get_git_context(workspace_dir, include_diff=True))
    git_log_val = req.get("git_log")
    if git_log_val:
        limit = 15 if isinstance(git_log_val, bool) else int(git_log_val)
        sections.append(get_git_log(workspace_dir, limit=limit))
    for ref in req.get("git_show", []):
        sections.append(get_git_show(workspace_dir, ref))
    sections.append(
        "Now either request any remaining critical files using another ```neon-request``` block, "
        "or provide your complete, concrete implementation plan / review without a ```neon-request``` block."
    )
    return ("\n\n".join(sections), attachments)


def fulfill_neon_request(workspace_dir: str | Path, req: dict[str, Any]) -> str:
    """Backward-compatible wrapper returning text-only fulfilled workspace resources."""
    text, _ = fulfill_neon_request_with_attachments(workspace_dir, req)
    return text

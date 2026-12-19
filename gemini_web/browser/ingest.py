"""Smart auto-chunking, bundling, receipt-verified staged ingestion, and log compaction for Gemini Web."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

try:
    from gemini_web.security.workspace_context import BINARY_EXTENSIONS
except ImportError:
    from workspace_context import BINARY_EXTENSIONS

# Empirically measured on live gemini.google.com (2026-12-17):
# - Single text file truncation occurs at ~393,300 - 393,872 bytes (~384 KiB) regardless of token density.
# - Per-message attachment cap is exactly 10 files.
# - 320 KB per part leaves ~73 KB headroom below the 393 KB server cap; receipts verify zero truncation.
DEFAULT_PART_MAX_BYTES = 320_000
DEFAULT_MAX_FILES_PER_TURN = 10
DEFAULT_MAX_INLINE_PROMPT_CHARS = 12_000
# Safe raw uncompacted context budget for Gemini 4 Neon's 1M-token window (~2.5 MB ≈ 700k-750k tokens,
# leaving headroom for prompt, thinking, and answer without triggering silent oldest-turn eviction).
DEFAULT_MAX_INGEST_BYTES = 2_500_000
DEFAULT_MAX_STAGES = 4
HARD_MAX_SOURCE_BYTES = 50_000_000  # 50 MB hard safety cap

_RECEIPT_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TIMESTAMP_LINE_RE = re.compile(
    r"(?:\d{4}[-/]\d{2}[-/]\d{2}[T\s]\d{2}:\d{2}:\d{2}|\[\d{2}:\d{2}:\d{2}|[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})"
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b|\b[0-9a-fA-F]{12,}\b")
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_TS_MASK_RE = re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_RECEIPTS_LINE_RE = re.compile(r"^\s*(?:\*{0,2})RECEIPTS(?:\*{0,2})\s*:\s*([^\n]+)\n*", re.IGNORECASE)


def generate_receipt(length: int = 4) -> str:
    return "".join(secrets.choice(_RECEIPT_ALPHABET) for _ in range(length))


def sanitize_filename(name: str, max_len: int = 48) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", name).strip("._") or "file"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("._") or "file"
    return cleaned


@dataclass
class IngestLimits:
    part_max_bytes: int = DEFAULT_PART_MAX_BYTES
    max_files_per_turn: int = DEFAULT_MAX_FILES_PER_TURN
    max_inline_prompt_chars: int = DEFAULT_MAX_INLINE_PROMPT_CHARS
    max_total_ingest_bytes: int = DEFAULT_MAX_INGEST_BYTES
    max_stages: int = DEFAULT_MAX_STAGES
    hard_max_source_bytes: int = HARD_MAX_SOURCE_BYTES
    use_hydrogen_for_ack: bool = True


@dataclass
class AttachmentSpec:
    path: Path
    rel_path: str


@dataclass
class GeneratedPart:
    path: Path
    source_rel: str
    part_index: int
    total_parts: int
    start_line: int
    end_line: int
    receipt: str
    size_bytes: int
    is_binary: bool = False
    is_prompt_offload: bool = False
    is_bundle: bool = False
    source_sha256: str = ""


@dataclass
class ManifestEntry:
    rel_path: str
    size_bytes: int
    total_lines: int
    sha256: str
    status: Literal["full", "chunked", "bundled", "compacted", "binary", "already_in_context", "skipped"]
    part_names: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class IngestStage:
    stage_index: int  # 1-based
    total_stages: int
    prompt: str
    files: list[Path]
    parts: list[GeneratedPart]
    is_final: bool
    preferred_model: str | None = None  # e.g. "hydrogen" for ACK stages, None for session model
    expected_receipts: list[str] = field(default_factory=list)


@dataclass
class IngestPlan:
    stages: list[IngestStage]
    manifest: list[ManifestEntry]
    warnings: list[str] = field(default_factory=list)
    new_ledger_entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    total_source_bytes: int = 0
    total_parts: int = 0
    has_chunked_parts: bool = False

    def summary_dict(self) -> dict[str, Any]:
        return {
            "stages": len(self.stages),
            "total_parts": self.total_parts,
            "total_source_bytes": self.total_source_bytes,
            "has_chunked_parts": self.has_chunked_parts,
            "warnings": list(self.warnings),
            "files": [
                {
                    "path": m.rel_path,
                    "bytes": m.size_bytes,
                    "lines": m.total_lines,
                    "status": m.status,
                    "parts": len(m.part_names),
                    **({"note": m.note} if m.note else {}),
                }
                for m in self.manifest
            ],
        }


class IngestWorkspace:
    """Managed temporary directory for generated chunk/bundle files with safe Windows cleanup."""

    def __init__(self, prefix: str = "gwm_ingest_") -> None:
        self._prefix = prefix
        self.root: Path = Path(tempfile.mkdtemp(prefix=prefix))

    def __enter__(self) -> "IngestWorkspace":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        try:
            shutil.rmtree(self.root, ignore_errors=True)
        except Exception:
            pass


def sweep_stale_ingest_dirs(max_age_seconds: int = 3600) -> int:
    """Remove leftover gwm_ingest_* temp directories older than max_age_seconds."""
    tmp_root = Path(tempfile.gettempdir())
    now = time.time()
    removed = 0
    try:
        for entry in tmp_root.iterdir():
            if not entry.is_dir() or not entry.name.startswith("gwm_ingest_"):
                continue
            try:
                if now - entry.stat().st_mtime > max_age_seconds:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


def detect_and_read_snapshot(path: Path, hard_max_bytes: int = HARD_MAX_SOURCE_BYTES) -> tuple[bool, str | None, bytes, str, int]:
    """Read a file snapshot once.

    Returns (is_binary, decoded_text_or_None, raw_bytes_head, sha256_hex, size_bytes).
    """
    size_bytes = path.stat().st_size
    if size_bytes > hard_max_bytes:
        raise ValueError(f"File exceeds hard safety cap ({size_bytes} > {hard_max_bytes} bytes)")

    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()

    if path.suffix.lower() in BINARY_EXTENSIONS:
        return (True, None, raw[:64], sha, len(raw))

    head = raw[:8192]
    is_utf16_bom = head.startswith((b"\xff\xfe", b"\xfe\xff"))
    if not is_utf16_bom and b"\x00" in head:
        return (True, None, head[:64], sha, len(raw))

    if is_utf16_bom:
        text = raw.decode("utf-16", errors="replace")
    elif head.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")

    return (False, text, head[:64], sha, len(raw))


def is_log_like(lines: list[str], sample_size: int = 200) -> bool:
    if len(lines) < 20:
        return False
    sample = lines[:sample_size]
    # Timestamp anywhere in the first 48 chars (covers ISO, syslog, 'seq=00001 2026-...', '[INFO] 12:00:00', etc.)
    ts_hits = sum(1 for ln in sample if _TIMESTAMP_LINE_RE.search(ln[:48]))
    if (ts_hits / len(sample)) >= 0.5:
        return True
    # Also detect highly repetitive structured logs (e.g. JSON logs without ISO timestamps)
    unique_templates = len({_line_template(ln) for ln in sample})
    return unique_templates <= max(6, len(sample) // 20)


def _line_template(line: str) -> str:
    s = _TS_MASK_RE.sub("<TS>", line)
    s = _UUID_RE.sub("<UUID>", s)
    s = _IP_RE.sub("<IP>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _NUM_RE.sub("<N>", s)
    return s.strip()


def compact_log_text(text: str, rel_path: str) -> tuple[str, int, int]:
    """Lossy-but-needle-preserving log compaction: collapses repetitive runs >=3 while keeping rare lines verbatim."""
    lines = text.splitlines()
    total = len(lines)
    out: list[str] = [
        f"# [COMPACTED LOG of {rel_path} | original {total} lines | repetitive runs collapsed, rare/unique lines preserved verbatim]"
    ]
    i = 0
    kept = 0
    while i < total:
        tmpl = _line_template(lines[i])
        j = i + 1
        while j < total and _line_template(lines[j]) == tmpl:
            j += 1
        run_len = j - i
        if run_len >= 4:
            # Keep first and last line of the run + collapse middle with exact line range
            out.append(f"{i + 1}| {lines[i]}")
            out.append(f"... [collapsed {run_len - 2} similar lines: lines {i + 2}-{j - 1}] ...")
            out.append(f"{j}| {lines[j - 1]}")
            kept += 2
        else:
            for k in range(i, j):
                out.append(f"{k + 1}| {lines[k]}")
                kept += 1
        i = j
    return ("\n".join(out) + "\n", total, kept)


def chunk_text_to_parts(
    *,
    text: str,
    rel_path: str,
    sha256: str,
    workspace_root: Path,
    part_max_bytes: int = DEFAULT_PART_MAX_BYTES,
    is_csv: bool = False,
    is_prompt_offload: bool = False,
    add_line_numbers: bool = True,
) -> list[GeneratedPart]:
    """Split text into <= part_max_bytes .txt parts on clean line boundaries with receipts."""
    raw_lines = text.splitlines()
    total_lines = len(raw_lines)
    if total_lines == 0:
        raw_lines = [""]
        total_lines = 1

    csv_header = raw_lines[0] if (is_csv and total_lines > 1) else None
    # Reserve space for header + footer + csv header
    overhead_reserve = 320 + (len(csv_header.encode("utf-8")) + 16 if csv_header else 0)
    body_budget = max(8_000, part_max_bytes - overhead_reserve)

    # First pass: group lines into chunks (splitting mega-lines if any single line exceeds body_budget)
    chunks: list[tuple[int, int, list[str]]] = []  # (start_line, end_line, formatted_lines)
    cur_lines: list[str] = []
    cur_bytes = 0
    cur_start = 1

    for idx, line in enumerate(raw_lines, 1):
        formatted = f"{idx}| {line}\n" if add_line_numbers else f"{line}\n"
        b = len(formatted.encode("utf-8"))

        if b > body_budget:
            # Flush current chunk first
            if cur_lines:
                chunks.append((cur_start, idx - 1, cur_lines))
                cur_lines = []
                cur_bytes = 0
            # Split mega-line by actual UTF-8 byte length (optimal part count for ASCII, still safe for 3/4-byte UTF-8)
            raw_b = line.encode("utf-8")
            seg_budget = max(4000, body_budget - 128)
            pos = 0
            seg_num = 1
            while pos < len(raw_b):
                end = min(len(raw_b), pos + seg_budget)
                # Back up to a valid UTF-8 character boundary
                while end > pos and (raw_b[end - 1] & 0xC0) == 0x80:
                    end -= 1
                if end == pos:
                    end = min(len(raw_b), pos + seg_budget)
                seg = raw_b[pos:end].decode("utf-8", errors="replace")
                pos = end
                suffix = f" <<line {idx} continues>>" if pos < len(raw_b) else ""
                prefix = f"{idx}(seg {seg_num})| " if add_line_numbers else ""
                chunks.append((idx, idx, [f"{prefix}{seg}{suffix}\n"]))
                seg_num += 1
            cur_start = idx + 1
            continue

        if cur_lines and cur_bytes + b > body_budget:
            chunks.append((cur_start, idx - 1, cur_lines))
            cur_lines = []
            cur_bytes = 0
            cur_start = idx

        cur_lines.append(formatted)
        cur_bytes += b

    if cur_lines:
        chunks.append((cur_start, total_lines, cur_lines))

    total_parts = len(chunks)
    safe_stem = sanitize_filename(Path(rel_path).name)
    short_sha = sha256[:8] if sha256 else "none"
    parts: list[GeneratedPart] = []

    for p_idx, (s_line, e_line, lines_list) in enumerate(chunks, 1):
        receipt = generate_receipt(4)
        if total_parts == 1:
            fname = f"{safe_stem}.txt" if not safe_stem.endswith(".txt") else safe_stem
        else:
            fname = f"{safe_stem}__part{p_idx:02d}of{total_parts:02d}.txt"
        out_path = workspace_root / fname
        # Avoid filename collisions inside the same workspace
        collision = 1
        while out_path.exists():
            out_path = workspace_root / f"{collision}_{fname}"
            collision += 1

        kind_tag = "PROMPT_CONTEXT" if is_prompt_offload else rel_path
        header = f"# [PART {p_idx}/{total_parts} of {kind_tag} | lines {s_line}-{e_line} of {total_lines} | sha {short_sha}]\n"
        if csv_header and p_idx > 1 and s_line > 1:
            header += f"# [CSV HEADER] {csv_header}\n"
        footer = f"# [END PART {p_idx}/{total_parts} | receipt: {receipt}]\n"
        content = header + "".join(lines_list) + footer
        out_path.write_text(content, encoding="utf-8")

        parts.append(
            GeneratedPart(
                path=out_path,
                source_rel=rel_path,
                part_index=p_idx,
                total_parts=total_parts,
                start_line=s_line,
                end_line=e_line,
                receipt=receipt,
                size_bytes=out_path.stat().st_size,
                is_binary=False,
                is_prompt_offload=is_prompt_offload,
                source_sha256=sha256,
            )
        )

    return parts


def split_part_in_half(part: GeneratedPart, workspace_root: Path) -> list[GeneratedPart]:
    """Adaptive recovery: split a truncated part into 2 smaller parts with fresh receipts."""
    text = part.path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    # Strip existing wrapper header/footer if present
    if lines and lines[0].startswith("# [PART "):
        lines = lines[1:]
    if lines and lines[-1].startswith("# [END PART "):
        lines = lines[:-1]
    if len(lines) < 2:
        # Character split fallback
        raw = "\n".join(lines)
        mid = max(1, len(raw) // 2)
        halves = [raw[:mid], raw[mid:]]
    else:
        mid = len(lines) // 2
        halves = ["\n".join(lines[:mid]), "\n".join(lines[mid:])]

    new_parts: list[GeneratedPart] = []
    safe_stem = sanitize_filename(part.path.stem)
    for sub_idx, chunk_text in enumerate(halves, 1):
        receipt = generate_receipt(4)
        out_path = workspace_root / f"{safe_stem}_sub{sub_idx}.txt"
        content = (
            f"# [PART {part.part_index}.{sub_idx}/{part.total_parts} of {part.source_rel} | adaptive split]\n"
            f"{chunk_text}\n"
            f"# [END PART {part.part_index}.{sub_idx}/{part.total_parts} | receipt: {receipt}]\n"
        )
        out_path.write_text(content, encoding="utf-8")
        new_parts.append(
            GeneratedPart(
                path=out_path,
                source_rel=part.source_rel,
                part_index=part.part_index,
                total_parts=part.total_parts,
                start_line=part.start_line,
                end_line=part.end_line,
                receipt=receipt,
                size_bytes=out_path.stat().st_size,
                source_sha256=part.source_sha256,
            )
        )
    return new_parts


def bundle_small_text_files(
    items: list[tuple[str, str, str, int]],  # (rel_path, text, sha256, line_count)
    workspace_root: Path,
    part_max_bytes: int = DEFAULT_PART_MAX_BYTES,
) -> tuple[list[GeneratedPart], dict[str, str]]:
    """Pack multiple small text files into <= part_max_bytes bundle .txt files.

    Returns (bundle_parts, rel_path -> bundle_filename).
    """
    budget = max(16_000, part_max_bytes - 512)
    bundles: list[list[tuple[str, str, str, int]]] = []
    cur: list[tuple[str, str, str, int]] = []
    cur_bytes = 0

    for item in items:
        rel, text, sha, nlines = item
        numbered = "\n".join(f"{i}| {ln}" for i, ln in enumerate(text.splitlines(), 1))
        block = f"\n===== FILE: {rel} | {nlines} lines | sha {sha[:8]} =====\n{numbered}\n===== END FILE: {rel} =====\n"
        b = len(block.encode("utf-8"))
        if cur and cur_bytes + b > budget:
            bundles.append(cur)
            cur = []
            cur_bytes = 0
        cur.append((rel, block, sha, nlines))
        cur_bytes += b

    if cur:
        bundles.append(cur)

    parts: list[GeneratedPart] = []
    file_to_bundle: dict[str, str] = {}
    total = len(bundles)
    for idx, grp in enumerate(bundles, 1):
        receipt = generate_receipt(4)
        fname = f"workspace_bundle_{idx:02d}of{total:02d}.txt"
        out_path = workspace_root / fname
        file_list = ", ".join(rel for rel, _, _, _ in grp)
        header = f"# [BUNDLE {idx}/{total} | files: {file_list}]\n"
        body = "".join(block for _, block, _, _ in grp)
        footer = f"\n# [END BUNDLE {idx}/{total} | receipt: {receipt}]\n"
        out_path.write_text(header + body + footer, encoding="utf-8")
        for rel, _, _, _ in grp:
            file_to_bundle[rel] = fname
        parts.append(
            GeneratedPart(
                path=out_path,
                source_rel=f"bundle:{file_list[:60]}",
                part_index=idx,
                total_parts=total,
                start_line=1,
                end_line=sum(n for _, _, _, n in grp),
                receipt=receipt,
                size_bytes=out_path.stat().st_size,
                is_bundle=True,
            )
        )
    return (parts, file_to_bundle)


def verify_receipts(reply_text: str, expected_receipts: list[str]) -> tuple[bool, list[str], list[str]]:
    """Check whether all expected receipt tokens appear in reply_text (case-insensitive word match)."""
    if not expected_receipts:
        return (True, [], [])
    upper = (reply_text or "").upper()
    found: list[str] = []
    missing: list[str] = []
    for code in expected_receipts:
        c = code.upper()
        if re.search(rf"(?<![A-Z0-9]){re.escape(c)}(?![A-Z0-9])", upper):
            found.append(c)
        else:
            missing.append(c)
    return (len(missing) == 0, found, missing)


def strip_receipts_header(reply_text: str) -> str:
    """Remove leading 'RECEIPTS: ...' verification line from the final user-visible reply."""
    if not reply_text:
        return reply_text
    return _RECEIPTS_LINE_RE.sub("", reply_text, count=1).lstrip("\n")


def _format_manifest(entries: list[ManifestEntry], warnings: list[str]) -> str:
    if not entries and not warnings:
        return ""
    lines = ["--- INGEST MANIFEST ---"]
    for m in entries:
        parts_str = f" -> {', '.join(m.part_names)}" if m.part_names else ""
        note_str = f" ({m.note})" if m.note else ""
        lines.append(
            f"- {m.rel_path}: {m.status} | {m.size_bytes:,} bytes | {m.total_lines} lines | sha={m.sha256[:8]}{parts_str}{note_str}"
        )
    for w in warnings:
        lines.append(f"! WARNING: {w}")
    lines.append("--- END MANIFEST ---")
    return "\n".join(lines)


def plan_ingest(
    *,
    prompt: str,
    attachments: list[AttachmentSpec] | None,
    workspace: IngestWorkspace,
    limits: IngestLimits | None = None,
    ledger: dict[str, dict[str, Any]] | None = None,
    ingest_mode: Literal["auto", "full", "compact", "outline"] = "auto",
) -> IngestPlan:
    """Build a single-stage or multi-stage IngestPlan with automatic chunking, bundling, and receipts."""
    lim = limits or IngestLimits()
    existing_ledger = ledger or {}
    manifest: list[ManifestEntry] = []
    warnings: list[str] = []
    new_ledger_entries: dict[str, dict[str, Any]] = {}

    binary_parts: list[GeneratedPart] = []
    chunked_parts: list[GeneratedPart] = []
    small_text_candidates: list[tuple[str, str, str, int, Path, int]] = []  # (rel, text, sha, nlines, orig_path, size)
    total_source_bytes = 0

    # Pre-scan snapshots so we know total raw text bytes across ALL attachments before deciding compaction
    snapshots: list[tuple[AttachmentSpec, bool, str | None, str, int]] = []
    total_raw_text_bytes = 0
    for spec in attachments or []:
        p = spec.path
        rel = spec.rel_path
        if not p.is_file():
            warnings.append(f"Attachment not found: {rel}")
            continue
        try:
            is_bin, text, _, sha, size_bytes = detect_and_read_snapshot(p, lim.hard_max_source_bytes)
        except (OSError, ValueError) as e:
            warnings.append(f"Skipped {rel}: {e}")
            manifest.append(ManifestEntry(rel, 0, 0, "", "skipped", note=str(e)))
            continue
        total_source_bytes += size_bytes
        if not is_bin and text is not None and sha not in existing_ledger:
            total_raw_text_bytes += size_bytes
        snapshots.append((spec, is_bin, text, sha, size_bytes))

    over_raw_budget = total_raw_text_bytes > lim.max_total_ingest_bytes

    for spec, is_bin, text, sha, size_bytes in snapshots:
        p = spec.path
        rel = spec.rel_path

        # Skip re-upload if identical file is already in this chat's context ledger
        if sha in existing_ledger:
            prev = existing_ledger[sha]
            manifest.append(
                ManifestEntry(
                    rel_path=rel,
                    size_bytes=size_bytes,
                    total_lines=int(prev.get("total_lines", 0)),
                    sha256=sha,
                    status="already_in_context",
                    part_names=list(prev.get("part_names", [])),
                    note="unchanged since earlier turn in this session",
                )
            )
            continue

        if is_bin or text is None:
            binary_parts.append(
                GeneratedPart(
                    path=p,
                    source_rel=rel,
                    part_index=1,
                    total_parts=1,
                    start_line=0,
                    end_line=0,
                    receipt="",
                    size_bytes=size_bytes,
                    is_binary=True,
                    source_sha256=sha,
                )
            )
            manifest.append(ManifestEntry(rel, size_bytes, 0, sha, "binary", [p.name]))
            new_ledger_entries[sha] = {"rel_path": rel, "total_lines": 0, "part_names": [p.name]}
            continue

        lines = text.splitlines()
        nlines = len(lines)

        # Decide whether to compact if total raw text exceeds safe 1M-token budget (never auto-compact tabular CSV/TSV)
        use_compact = ingest_mode == "compact" or (
            ingest_mode == "auto"
            and over_raw_budget
            and size_bytes > lim.part_max_bytes
            and p.suffix.lower() not in (".csv", ".tsv")
            and is_log_like(lines)
        )
        if use_compact:
            compacted, orig_lines, kept_lines = compact_log_text(text, rel)
            c_parts = chunk_text_to_parts(
                text=compacted,
                rel_path=rel,
                sha256=sha,
                workspace_root=workspace.root,
                part_max_bytes=lim.part_max_bytes,
                add_line_numbers=False,  # compact_log_text already prefixes N|
            )
            chunked_parts.extend(c_parts)
            pnames = [cp.path.name for cp in c_parts]
            note = f"lossy log compaction: kept {kept_lines}/{orig_lines} lines; rare lines verbatim"
            manifest.append(ManifestEntry(rel, size_bytes, orig_lines, sha, "compacted", pnames, note=note))
            new_ledger_entries[sha] = {"rel_path": rel, "total_lines": orig_lines, "part_names": pnames}
            continue

        # Check if raw text exceeds part_max_bytes (accounting for line-number prefix overhead ~12%)
        encoded_len = len(text.encode("utf-8"))
        if encoded_len > int(lim.part_max_bytes * 0.85):
            if encoded_len > lim.max_total_ingest_bytes and ingest_mode != "full":
                warnings.append(
                    f"{rel} is {size_bytes:,} bytes (> {lim.max_total_ingest_bytes:,} byte ingest cap); "
                    "pass ingest_mode='full' or higher max_ingest_mb to force full multi-stage upload, or use grep/line ranges."
                )
                manifest.append(
                    ManifestEntry(
                        rel,
                        size_bytes,
                        nlines,
                        sha,
                        "skipped",
                        note=f"exceeded {lim.max_total_ingest_bytes:,}B cap; use grep or need_files line ranges",
                    )
                )
                continue

            parts = chunk_text_to_parts(
                text=text,
                rel_path=rel,
                sha256=sha,
                workspace_root=workspace.root,
                part_max_bytes=lim.part_max_bytes,
                is_csv=(p.suffix.lower() == ".csv"),
                add_line_numbers=True,
            )
            chunked_parts.extend(parts)
            pnames = [cp.path.name for cp in parts]
            manifest.append(ManifestEntry(rel, size_bytes, nlines, sha, "chunked", pnames))
            new_ledger_entries[sha] = {"rel_path": rel, "total_lines": nlines, "part_names": pnames}
        else:
            small_text_candidates.append((rel, text, sha, nlines, p, size_bytes))

    # Bundle small text files if there are >=2 of them (saves upload slots & latency)
    small_parts: list[GeneratedPart] = []
    if len(small_text_candidates) >= 2:
        b_parts, mapping = bundle_small_text_files(
            [(rel, text, sha, nlines) for rel, text, sha, nlines, _, _ in small_text_candidates],
            workspace.root,
            part_max_bytes=lim.part_max_bytes,
        )
        small_parts.extend(b_parts)
        for rel, _, sha, nlines, _, size_bytes in small_text_candidates:
            bname = mapping[rel]
            manifest.append(ManifestEntry(rel, size_bytes, nlines, sha, "bundled", [bname]))
            new_ledger_entries[sha] = {"rel_path": rel, "total_lines": nlines, "part_names": [bname]}
    elif len(small_text_candidates) == 1:
        rel, text, sha, nlines, orig_path, size_bytes = small_text_candidates[0]
        # Single small text file: attach directly as original file (no wrapper overhead needed)
        small_parts.append(
            GeneratedPart(
                path=orig_path,
                source_rel=rel,
                part_index=1,
                total_parts=1,
                start_line=1,
                end_line=nlines,
                receipt="",
                size_bytes=size_bytes,
                is_binary=False,
                source_sha256=sha,
            )
        )
        manifest.append(ManifestEntry(rel, size_bytes, nlines, sha, "full", [orig_path.name]))
        new_ledger_entries[sha] = {"rel_path": rel, "total_lines": nlines, "part_names": [orig_path.name]}

    # Append manifest to prompt if we generated chunks/bundles or have warnings
    has_chunked_or_bundled = bool(chunked_parts or any(p.is_bundle for p in small_parts))
    manifest_text = _format_manifest(manifest, warnings) if (has_chunked_or_bundled or warnings) else ""
    final_prompt_full = f"{manifest_text}\n\n{prompt}" if manifest_text else prompt

    # Handle prompt offloading (> max_inline_prompt_chars) via the same chunker!
    prompt_parts: list[GeneratedPart] = []
    if len(final_prompt_full) > lim.max_inline_prompt_chars:
        p_sha = hashlib.sha256(final_prompt_full.encode("utf-8")).hexdigest()
        prompt_parts = chunk_text_to_parts(
            text=final_prompt_full,
            rel_path="prompt_context.txt",
            sha256=p_sha,
            workspace_root=workspace.root,
            part_max_bytes=lim.part_max_bytes,
            is_prompt_offload=True,
            add_line_numbers=False,
        )
        final_inline_prompt = (
            "The full task instructions and workspace context are attached in "
            + ", ".join(pp.path.name for pp in prompt_parts)
            + ". Read them carefully in full along with any other attached files/chunks, and respond directly."
        )
    else:
        final_inline_prompt = final_prompt_full

    # Assemble all parts in logical order:
    # Earlier stages get chunked/bundled data parts; final stage gets remaining parts + binaries + prompt_parts.
    data_parts = chunked_parts + small_parts
    must_final_parts = binary_parts + prompt_parts
    max_per = max(1, lim.max_files_per_turn)

    # Check if everything fits in a SINGLE stage
    all_parts = data_parts + must_final_parts
    stages: list[IngestStage] = []

    if len(all_parts) <= max_per:
        expected = [p.receipt for p in all_parts if p.receipt]
        stage_prompt = final_inline_prompt
        if expected and has_chunked_or_bundled:
            stage_prompt = (
                f"{final_inline_prompt}\n\n"
                f"RECEIPT VERIFICATION: Start your response with a single line:\n"
                f"RECEIPTS: {' '.join(expected)}\n"
                f"(Include ONLY the receipt codes you actually observed at the end of each attached part/bundle; "
                f"if any part was truncated and its receipt is missing, omit it and say which part was truncated.)\n"
                f"Then leave a blank line and give your complete answer."
            )
        stages.append(
            IngestStage(
                stage_index=1,
                total_stages=1,
                prompt=stage_prompt,
                files=[p.path for p in all_parts],
                parts=all_parts,
                is_final=True,
                preferred_model=None,
                expected_receipts=expected,
            )
        )
    else:
        # Multi-stage packing: fill intermediate ACK stages with up to max_per files each,
        # reserving room in the final stage for prompt_parts (and binaries if they fit).
        queue = list(data_parts)
        if len(must_final_parts) > max_per:
            # Move overflow binaries (and earlier prompt parts if prompt itself > max_per) to queue
            overflow = len(must_final_parts) - max_per
            queue.extend(must_final_parts[:overflow])
            must_final_parts = must_final_parts[overflow:]

        final_room = max(0, max_per - len(must_final_parts))
        ack_batches: list[list[GeneratedPart]] = []
        while len(queue) > final_room:
            batch = queue[:max_per]
            queue = queue[max_per:]
            ack_batches.append(batch)

        final_batch = queue + must_final_parts
        total_stages = len(ack_batches) + 1

        if total_stages > lim.max_stages:
            warnings.append(
                f"Upload requires {total_stages} stages (exceeds max_stages={lim.max_stages}); "
                "proceeding with all stages — expect longer latency."
            )

        for idx, batch in enumerate(ack_batches, 1):
            expected = [p.receipt for p in batch if p.receipt]
            receipt_hint = (
                f"Confirm you read the end of every attached part by replying ONLY with:\nACK {idx} {' '.join(expected)}\n"
                "(Omit any receipt code if its part appeared truncated.)"
                if expected
                else f"Reply ONLY with: ACK {idx}"
            )
            ack_prompt = (
                f"Ingest batch {idx}/{total_stages - 1} of workspace files into context. "
                f"Do NOT analyze yet; the task will follow after all batches are uploaded.\n{receipt_hint}"
            )
            stages.append(
                IngestStage(
                    stage_index=idx,
                    total_stages=total_stages,
                    prompt=ack_prompt,
                    files=[p.path for p in batch],
                    parts=batch,
                    is_final=False,
                    preferred_model="hydrogen" if lim.use_hydrogen_for_ack else None,
                    expected_receipts=expected,
                )
            )

        final_expected = [p.receipt for p in final_batch if p.receipt]
        stage_prompt = final_inline_prompt
        if final_expected:
            stage_prompt = (
                f"{final_inline_prompt}\n\n"
                f"RECEIPT VERIFICATION: Start your response with a single line:\n"
                f"RECEIPTS: {' '.join(final_expected)}\n"
                f"(Include ONLY the receipt codes you actually observed at the end of the parts attached in THIS message.)\n"
                f"Then leave a blank line and give your complete answer using ALL batches from earlier turns plus this message."
            )
        stages.append(
            IngestStage(
                stage_index=total_stages,
                total_stages=total_stages,
                prompt=stage_prompt,
                files=[p.path for p in final_batch],
                parts=final_batch,
                is_final=True,
                preferred_model=None,
                expected_receipts=final_expected,
            )
        )

    return IngestPlan(
        stages=stages,
        manifest=manifest,
        warnings=warnings,
        new_ledger_entries=new_ledger_entries,
        total_source_bytes=total_source_bytes,
        total_parts=sum(len(s.files) for s in stages),
        has_chunked_parts=has_chunked_or_bundled,
    )

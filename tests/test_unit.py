"""Fast offline unit tests for security, parser hardening, DOM normalization, and profile locking."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend_base import ProfileLockedError
from gemini_dom import (
    extract_chat_id,
    is_valid_chat_url,
    match_model_tokens,
    match_thinking_tokens,
    normalize_ui_text,
)
from profile_lock import ProfileLock
from workspace_context import (
    build_tree,
    get_git_show,
    glob_workspace,
    grep_workspace,
    is_secret_path,
    parse_neon_resource_request,
    prepare_workspace_file,
    read_workspace_file,
)


def test_secret_denylist_and_jail() -> None:
    assert is_secret_path("accounts.json")
    assert is_secret_path("sub/accounts_prod.json")
    assert is_secret_path("sessions.json")
    assert is_secret_path(".env")
    assert is_secret_path(".env.local")
    assert not is_secret_path(".env.example")
    assert is_secret_path("id_rsa")
    assert is_secret_path("id_ecdsa")
    assert is_secret_path("certs/private.pem")
    assert is_secret_path(".npmrc")
    assert is_secret_path("credentials_prod.json")
    assert is_secret_path("profiles/web-account-1/Default/Network/Cookies")
    assert is_secret_path(".git/config")
    assert is_secret_path("logs/failures/20261217/state.json")

    assert "rejected:" in read_workspace_file(ROOT, "accounts.json").lower()
    assert "rejected:" in read_workspace_file(ROOT, "sessions.json").lower()
    assert "rejected:" in read_workspace_file(ROOT, ".env").lower()
    assert "rejected:" in read_workspace_file(ROOT, ".git/config").lower()
    assert "rejected:" in read_workspace_file(ROOT, "profiles/web-account-1/Default/Network/Cookies").lower()
    assert "rejected:" in read_workspace_file(ROOT, "../../Windows/win.ini").lower()
    assert "accounts.json" not in build_tree(ROOT)
    assert "accounts.json" not in glob_workspace(ROOT, "*.json")
    grep_out = grep_workspace(ROOT, "__Secure-1PSID")
    assert "accounts.json:" not in grep_out
    assert "sessions.json:" not in grep_out
    assert "rejected:" in get_git_show(ROOT, "--exec=calc").lower()


def test_parser_hardening() -> None:
    r1 = parse_neon_resource_request('```neon-request\n{"need_files": ["server.py:1-50"]}\n```')
    assert r1 is not None and r1["need_files"] == ["server.py:1-50"]

    r2 = parse_neon_resource_request('Some prose\n{"glob": ["*.py"], "git_log": 5}\nDone.')
    assert r2 is not None and r2["glob"] == ["*.py"] and r2["git_log"] == 5

    assert parse_neon_resource_request("No JSON request here at all.") is None


def test_large_file_prepare_modes() -> None:
    # gemini_web/security/workspace_context.py is >12KB
    sec_attach, path_attach = prepare_workspace_file(
        ROOT, "gemini_web/security/workspace_context.py", auto_attach_large=True
    )
    assert path_attach is not None and path_attach.name == "workspace_context.py"
    assert "ATTACHED as native file" in sec_attach

    sec_outline, path_outline = prepare_workspace_file(
        ROOT, "gemini_web/security/workspace_context.py", auto_attach_large=False
    )
    assert path_outline is None
    assert "LARGE FILE OUTLINE" in sec_outline


def test_dom_helpers() -> None:
    assert normalize_ui_text("المُتكيّف") == "المتكيف"
    assert normalize_ui_text("تحليل أعمق") == "تحليل اعمق"
    assert "4 neon" in match_model_tokens("neon")
    assert "medium" in (match_thinking_tokens("medium") or ())
    assert is_valid_chat_url("https://gemini.google.com/app/56594be5bf0cd32a")
    assert is_valid_chat_url("https://gemini.google.com/u/2/app/56594be5bf0cd32a?hl=en")
    assert not is_valid_chat_url("https://gemini.google.com/app")
    assert not is_valid_chat_url("https://evil.example/app/56594be5bf0cd32a")
    assert extract_chat_id("https://gemini.google.com/app/56594be5bf0cd32a?hl=en") == "56594be5bf0cd32a"


def test_profile_lock_contention() -> None:
    with tempfile.TemporaryDirectory() as td:
        pdir = Path(td) / "prof-1"
        pdir.mkdir()
        l1 = ProfileLock(pdir)
        l2 = ProfileLock(pdir)
        l1.acquire()
        try:
            try:
                l2.acquire()
                raise AssertionError("Expected ProfileLockedError")
            except ProfileLockedError as exc:
                assert "held by pid=" in str(exc), f"Expected owner PID in lock error: {exc}"
        finally:
            l1.release()
        l2.acquire()
        l2.release()


def test_ingest_chunker_bundler_ledger_and_compactor() -> None:
    from ingest import (
        AttachmentSpec,
        IngestLimits,
        IngestWorkspace,
        chunk_text_to_parts,
        compact_log_text,
        detect_and_read_snapshot,
        plan_ingest,
        split_part_in_half,
        strip_receipts_header,
        verify_receipts,
    )
    from workspace_context import grep_workspace

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # 1. UTF-16LE BOM log detection
        utf16_file = root / "win_utf16.log"
        utf16_file.write_bytes("line1\r\nline2\r\n".encode("utf-16"))
        is_bin, txt, _, sha, size = detect_and_read_snapshot(utf16_file)
        assert not is_bin and txt is not None and "line2" in txt and sha and size > 0

        # 2. Binary NUL detection (even with .dat extension)
        bin_file = root / "blob.dat"
        bin_file.write_bytes(b"\x89PNG\r\n\x00\x00\x01\x02")
        is_bin2, txt2, _, _, _ = detect_and_read_snapshot(bin_file)
        assert is_bin2 and txt2 is None

        # 3. Single mega-line & CSV header repetition & adaptive split
        with IngestWorkspace() as ws:
            mega = "A" * 50_000
            parts = chunk_text_to_parts(
                text=mega,
                rel_path="minified.js",
                sha256="deadbeef",
                workspace_root=ws.root,
                part_max_bytes=16_000,
            )
            assert len(parts) >= 3
            assert all("receipt:" in p.path.read_text(encoding="utf-8") for p in parts)

            csv_text = "id,name,val\n" + "".join(f"{i},user_{i},{i*10}\n" for i in range(1, 1500))
            csv_parts = chunk_text_to_parts(
                text=csv_text,
                rel_path="data.csv",
                sha256="cafebabe",
                workspace_root=ws.root,
                part_max_bytes=16_000,
                is_csv=True,
            )
            assert len(csv_parts) >= 2
            assert "# [CSV HEADER] id,name,val" in csv_parts[1].path.read_text(encoding="utf-8")

            halves = split_part_in_half(csv_parts[0], ws.root)
            assert len(halves) == 2 and halves[0].receipt != halves[1].receipt

        # 4. Multi-stage slot arithmetic + bundling + ledger dedup
        big_log = root / "huge.txt"
        line = "2026-12-17T12:00:00Z INFO worker req=12345 status=200 ok\n"
        big_log.write_text("".join(f"L{i:05d} {line}" for i in range(4500)) + "NEEDLE_999\n", encoding="utf-8")
        small_a = root / "a.py"
        small_b = root / "b.py"
        small_a.write_text("def a(): return 1\n", encoding="utf-8")
        small_b.write_text("def b(): return 2\n", encoding="utf-8")

        with IngestWorkspace() as ws:
            limits = IngestLimits(part_max_bytes=40_000, max_files_per_turn=4, use_hydrogen_for_ack=True)
            plan = plan_ingest(
                prompt="Find NEEDLE_999",
                attachments=[
                    AttachmentSpec(big_log, "huge.txt"),
                    AttachmentSpec(small_a, "a.py"),
                    AttachmentSpec(small_b, "b.py"),
                    AttachmentSpec(bin_file, "blob.dat"),
                ],
                workspace=ws,
                limits=limits,
            )
            assert len(plan.stages) >= 2, f"Expected multi-stage plan, got {len(plan.stages)}"
            assert all(len(st.files) <= 4 for st in plan.stages)
            assert plan.stages[0].preferred_model == "hydrogen"
            assert plan.stages[-1].is_final and plan.stages[-1].preferred_model is None
            assert any(m.status == "bundled" for m in plan.manifest)
            assert any(m.status == "chunked" for m in plan.manifest)
            assert any(m.status == "binary" for m in plan.manifest)

            # Ledger deduplication on follow-up turn
            plan2 = plan_ingest(
                prompt="Followup question",
                attachments=[AttachmentSpec(big_log, "huge.txt")],
                workspace=ws,
                limits=limits,
                ledger=plan.new_ledger_entries,
            )
            assert len(plan2.stages) == 1 and len(plan2.stages[0].files) == 0
            assert plan2.manifest[0].status == "already_in_context"

        # 5. Receipt verification & stripping
        ok, found, missing = verify_receipts("RECEIPTS: AB23 CD45\n\nHere is the answer.", ["AB23", "CD45"])
        assert ok and found == ["AB23", "CD45"] and not missing
        ok2, _, missing2 = verify_receipts("RECEIPTS: AB23\n\nAnswer", ["AB23", "ZZ99"])
        assert not ok2 and missing2 == ["ZZ99"]
        cleaned = strip_receipts_header("RECEIPTS: AB23 CD45\n\nActual answer here.")
        assert cleaned == "Actual answer here."

        # 6. Log compaction preserves rare needle verbatim
        compacted, orig_n, kept_n = compact_log_text(big_log.read_text(encoding="utf-8"), "huge.txt")
        assert orig_n == 4501 and kept_n < 100 and "NEEDLE_999" in compacted

        # 7. Streaming grep finds needle in >1 MB log file
        big_grep_log = root / "grep_2mb.log"
        big_grep_log.write_text(("x" * 100 + "\n") * 12000 + "ULTRA_RARE_NEEDLE_20MB\n", encoding="utf-8")
        grep_out = grep_workspace(root, "ULTRA_RARE_NEEDLE_20MB")
        assert "ULTRA_RARE_NEEDLE_20MB" in grep_out and "grep_2mb.log:12001" in grep_out


if __name__ == "__main__":
    test_secret_denylist_and_jail()
    test_parser_hardening()
    test_large_file_prepare_modes()
    test_dom_helpers()
    test_profile_lock_contention()
    test_ingest_chunker_bundler_ledger_and_compactor()
    print("ALL UNIT TESTS PASSED!")

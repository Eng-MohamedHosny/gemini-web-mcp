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
    # workspace_context.py is >12KB
    sec_attach, path_attach = prepare_workspace_file(ROOT, "workspace_context.py", auto_attach_large=True)
    assert path_attach is not None and path_attach.name == "workspace_context.py"
    assert "ATTACHED as native file" in sec_attach

    sec_outline, path_outline = prepare_workspace_file(ROOT, "workspace_context.py", auto_attach_large=False)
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


if __name__ == "__main__":
    test_secret_denylist_and_jail()
    test_parser_hardening()
    test_large_file_prepare_modes()
    test_dom_helpers()
    test_profile_lock_contention()
    print("ALL UNIT TESTS PASSED!")

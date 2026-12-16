"""Quick CLI script to verify accounts.json cookies against Gemini Web (PR #387)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from account_pool import DEFAULT_ACCOUNTS_PATH, AccountPool


def list_accounts(accounts_path: Path) -> int:
    """List configured accounts (name, authuser, default_model) without network requests."""
    if not accounts_path.is_file():
        print(f"Accounts file not found: {accounts_path}")
        return 1

    try:
        raw = json.loads(accounts_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Failed to read {accounts_path}: {exc}")
        return 1

    accounts = raw.get("accounts", []) if isinstance(raw, dict) else []
    if not isinstance(accounts, list) or not accounts:
        print(f"No accounts configured in {accounts_path}.")
        return 1

    for idx, item in enumerate(accounts, 1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or f"account-{idx}")
        authuser = int(item.get("authuser", 0) or 0)
        default_model = str(item.get("default_model") or "neon")
        enabled = bool(item.get("enabled", True))
        suffix = "" if enabled else " [disabled]"
        print(f"{name} | authuser={authuser} | default_model={default_model}{suffix}")

    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for verify_cookies.py."""
    parser = argparse.ArgumentParser(description="Verify Gemini Web accounts.json cookies.")
    parser.add_argument(
        "--list",
        action="store_true",
        help="List configured accounts (name, authuser, default_model) without making network requests.",
    )
    return parser.parse_args(argv)


async def main() -> int:
    pool = AccountPool()
    if not pool.slots:
        print(f"No accounts configured in {pool.accounts_path}.")
        print("Add a full Cookie header (from DevTools Network tab) or cookie_json_file.")
        return 1

    ok = 0
    for slot in pool.slots:
        if not slot.enabled:
            print(f"[SKIP] {slot.name} (disabled)")
            continue
        try:
            sess = await pool.create_session(workspace_dir=".", model=slot.default_model, account_name=slot.name)
            print(f"[INIT OK] {slot.name} (authuser={slot.authuser}) | resolved_model={sess.model}")
            print(f"  available_models ({len(slot.available_models)}): {slot.available_models}")
            resp = await asyncio.wait_for(
                sess.chat.send_message("Reply with exactly: NEON_WEB_OK", thinking_level="medium"),
                timeout=45,
            )
            print(f"[CHAT OK] {slot.name} -> {resp.text.strip()!r}")
            ok += 1
        except Exception as exc:
            print(f"[FAIL] {slot.name} -> {exc}")
        finally:
            if slot.client is not None:
                try:
                    await slot.client.close()
                except Exception:
                    pass
    return 0 if ok > 0 else 2


if __name__ == "__main__":
    args = parse_args()
    if args.list:
        accounts_file = Path(os.environ.get("GEMINI_WEB_ACCOUNTS_FILE", str(DEFAULT_ACCOUNTS_PATH)))
        sys.exit(list_accounts(accounts_file))
    sys.exit(asyncio.run(main()))

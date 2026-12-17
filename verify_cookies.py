"""Quick CLI script to verify Gemini Web accounts (Browser primary or API opt-in)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from account_pool import DEFAULT_ACCOUNTS_PATH, AccountPool


def list_accounts(accounts_path: Path) -> int:
    """List configured accounts without making network requests."""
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
        transport = str(item.get("transport") or "auto")
        authuser = int(item.get("authuser", 0) or 0)
        default_model = str(item.get("default_model") or "neon")
        enabled = bool(item.get("enabled", True))
        suffix = "" if enabled else " [disabled]"
        print(f"{name} | transport={transport} | authuser={authuser} | default_model={default_model}{suffix}")

    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify Gemini Web accounts.")
    parser.add_argument(
        "--list",
        action="store_true",
        help="List configured accounts without making network requests.",
    )
    parser.add_argument(
        "--transport",
        choices=("browser", "api"),
        default=None,
        help="Override transport for this verification run.",
    )
    return parser.parse_args(argv)


async def main(transport: str | None = None) -> int:
    if transport:
        os.environ["GEMINI_WEB_TRANSPORT"] = transport
    pool = AccountPool()
    if not pool.slots:
        print(f"No accounts configured in {pool.accounts_path}.")
        print("Run `grab_cookies.py --name web-account-1` to sign in and create a browser profile.")
        return 1

    ok = 0
    try:
        for slot in pool.slots:
            if not slot.enabled:
                print(f"[SKIP] {slot.name} (disabled)")
                continue
            t0 = time.monotonic()
            try:
                sess = await pool.create_session(
                    workspace_dir=".",
                    model=slot.default_model,
                    account_name=slot.name,
                )
                print(
                    f"[INIT OK] {slot.name} (transport={sess.transport}, authuser={slot.authuser}) "
                    f"| model={sess.model} ({time.monotonic() - t0:.1f}s)"
                )
                print(f"  available_models ({len(slot.available_models)}): {slot.available_models}")
                t1 = time.monotonic()
                resp = await sess.chat.send(
                    "Reply with exactly: NEON_WEB_OK",
                    thinking_level="low",
                    timeout=90.0,
                )
                print(
                    f"[CHAT OK] {slot.name} ({time.monotonic() - t1:.1f}s, "
                    f"extraction={resp.meta.get('extraction')}) -> {resp.text.strip()!r}"
                )
                if resp.meta.get("chat_url"):
                    print(f"  chat_url={resp.meta['chat_url']}")
                pool.close_session(sess.session_id)
                ok += 1
            except Exception as exc:
                print(f"[FAIL] {slot.name} -> {type(exc).__name__}: {exc}")
    finally:
        await pool.aclose()
    return 0 if ok > 0 else 2


if __name__ == "__main__":
    args = parse_args()
    if args.list:
        accounts_file = Path(os.environ.get("GEMINI_WEB_ACCOUNTS_FILE", str(DEFAULT_ACCOUNTS_PATH)))
        sys.exit(list_accounts(accounts_file))
    sys.exit(asyncio.run(main(transport=args.transport)))

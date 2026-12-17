"""One-step interactive browser login that extracts full Google cookies into accounts.json."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright

from profile_lock import ProfileLock

ROOT = Path(__file__).parent
ACCOUNTS_PATH = ROOT / "accounts.json"


async def grab(account_name: str, model: str, timeout_sec: int = 240) -> int:
    profile_dir = ROOT / "profiles" / account_name
    profile_dir.mkdir(parents=True, exist_ok=True)
    lock = ProfileLock(profile_dir)
    lock.acquire()
    try:
        return await _grab_locked(account_name, model, profile_dir, timeout_sec)
    finally:
        lock.release()


async def _grab_locked(account_name: str, model: str, profile_dir: Path, timeout_sec: int) -> int:

    async with async_playwright() as p:
        ctx = None
        for channel in ("chrome", "msedge"):
            try:
                ctx = await p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel=channel,
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"],
                    ignore_default_args=["--enable-automation"],
                )
                print(f"[INFO] Opened {channel} window for '{account_name}'. Sign in to gemini.google.com...")
                break
            except Exception as exc:
                print(f"[WARN] Could not launch {channel}: {exc}")

        if ctx is None:
            print("[ERR] Neither Chrome nor Edge could be launched via Playwright.")
            return 1

        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://gemini.google.com/app", wait_until="domcontentloaded")

        # Wait until user is signed in on gemini.google.com and __Secure-1PSID + __Secure-1PSIDTS exist
        elapsed = 0
        authuser = 0
        cookie_header = ""
        while elapsed < timeout_sec:
            await asyncio.sleep(2)
            elapsed += 2
            url = page.url or ""
            if "gemini.google.com" in url and "accounts.google.com" not in url:
                cookies = await ctx.cookies(["https://gemini.google.com", "https://www.google.com"])
                by_name = {c["name"]: c["value"] for c in cookies if c.get("name") and c.get("value")}
                if "__Secure-1PSID" in by_name and "__Secure-1PSIDTS" in by_name:
                    # Wait 3 extra seconds for all cookies (e.g. __Secure-1PSIDCC) to settle
                    await asyncio.sleep(3)
                    cookies = await ctx.cookies(["https://gemini.google.com", "https://www.google.com"])
                    by_name = {c["name"]: c["value"] for c in cookies if c.get("name") and c.get("value")}
                    cookie_header = "; ".join(f"{k}={v}" for k, v in by_name.items())
                    import re
                    m = re.search(r"/u/(\d+)/", url)
                    authuser = int(m.group(1)) if m else 0
                    print(f"[OK] Captured {len(by_name)} cookies from {url} (authuser={authuser})")
                    break

        await ctx.close()

        if not cookie_header:
            print("[ERR] Timed out waiting for Gemini login.")
            return 2

    # Clear stale gemini_webapi temp cache
    cache_dir = Path(tempfile.gettempdir()) / "gemini_webapi"
    if cache_dir.is_dir():
        for f in cache_dir.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass

    # Save into accounts.json
    if ACCOUNTS_PATH.is_file():
        data = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    else:
        data = {"accounts": []}

    accounts = [a for a in data.get("accounts", []) if a.get("name") != account_name]
    accounts.insert(0, {
        "name": account_name,
        "transport": "browser",
        "authuser": authuser,
        "default_model": model,
        "headless": "new",
        "force_english_ui": True,
        "cookie_header": cookie_header,
        "cookie_json_file": None,
        "proxy": None,
        "enabled": True,
    })
    ACCOUNTS_PATH.write_text(json.dumps({"accounts": accounts}, indent=2), encoding="utf-8")
    print(f"[SAVED] Updated {ACCOUNTS_PATH} for '{account_name}'")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Log in to Gemini Web and save full cookies to accounts.json")
    parser.add_argument("--name", default="web-account-1", help="Account slot name in accounts.json")
    parser.add_argument("--model", default="neon", help="Default model for this account")
    args = parser.parse_args()
    return asyncio.run(grab(args.name, args.model))


if __name__ == "__main__":
    sys.exit(main())

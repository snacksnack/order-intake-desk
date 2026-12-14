"""Sign in to the deployed demo once and keep the browser session for the recorder (RC1-757, ADR 0046 Q4).

    uv run python scripts/demo/login.py [--origin https://order-intake-desk.fly.dev] [--channel chrome]

Opens a visible Google Chrome at the site's sign-in, in a fresh temporary profile (not your everyday one, so saved
passwords and extensions are not there). The person running it signs in to Okta themselves; nothing here sees the
password. When the site answers /api/me, the session (a cookie, valid for HARBOR_SESSION_HOURS) is written to
.demo/state.json, which is gitignored and readable only by its owner. Delete it when the recordings are done.

If the fresh profile cannot sign in (a passkey kept in your everyday profile), copy the harbor_session cookie's value
from a browser that is signed in, write it to .demo/session-cookie (`pbpaste > .demo/session-cookie`), and run with
--from-cookie: the cookie is checked against /api/me, saved as the session, and the file is deleted.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / ".demo" / "state.json"
COOKIE_FILE = ROOT / ".demo" / "session-cookie"
COOKIE = "harbor_session"


def from_cookie(origin: str) -> int:
    value = COOKIE_FILE.read_text().strip() if COOKIE_FILE.exists() else ""
    if not value:
        print(f"no cookie value in {COOKIE_FILE}", file=sys.stderr)
        return 2
    host = urlsplit(origin).hostname
    state = {"cookies": [{"name": COOKIE, "value": value, "domain": host, "path": "/", "expires": -1,
                          "httpOnly": True, "secure": origin.startswith("https://"), "sameSite": "Lax"}],
             "origins": []}
    with sync_playwright() as p:
        api = p.request.new_context(base_url=origin, storage_state=state)
        me = api.get("/api/me")
        if not me.ok:
            print(f"/api/me answered {me.status}: the cookie is not a live session", file=sys.stderr)
            return 1
        STATE.write_text(json.dumps(state))
        os.chmod(STATE, 0o600)
        print(f"saved session for {me.json().get('actor')} with roles {me.json().get('roles')} to {STATE}")
    COOKIE_FILE.unlink()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--origin", default="https://order-intake-desk.fly.dev")
    parser.add_argument("--channel", default="chrome", help="installed browser to use: chrome, msedge, or chromium")
    parser.add_argument("--from-cookie", action="store_true", help=f"use the cookie value in {COOKIE_FILE.name}")
    args = parser.parse_args()
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    if args.from_cookie:
        return from_cookie(args.origin)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, channel=None if args.channel == "chromium" else args.channel)
        context = browser.new_context()
        page = context.new_page()
        page.goto(f"{args.origin}/auth/login")
        print("Sign in in the browser window; waiting up to 5 minutes...")
        page.wait_for_url(f"{args.origin}/**", timeout=300_000)
        me = context.request.get(f"{args.origin}/api/me")
        if not me.ok:
            print(f"signed in, but /api/me answered {me.status}", file=sys.stderr)
            return 1
        context.storage_state(path=str(STATE))
        os.chmod(STATE, 0o600)
        print(f"saved session for {me.json().get('actor')} with roles {me.json().get('roles')} to {STATE}")
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Shared Playwright persistent-profile helpers.

`python browser.py --login` opens a visible window with tabs for jobright.ai, Google, Gmail and LinkedIn so you can
sign in once; the sessions are stored in ./browser_session and reused by scraper/filter/applier.
Uses your installed Google Chrome (BROWSER_CHANNEL) because Google blocks sign-in from bundled Chromium.
Only one process can hold the profile at a time.
"""
import argparse
import asyncio
import os
import random
from pathlib import Path

from playwright.async_api import BrowserContext, Playwright, async_playwright

from config import ACTION_DELAY_RANGE, BROWSER_CHANNEL, BROWSER_PROFILE_DIR, PAGE_TIMEOUT_MS, PROFILE_PATH




_UA: str | None = None


async def _desktop_user_agent(pw: Playwright) -> str:
    """This Chrome's own user agent without the 'HeadlessChrome' token. Workday (and several company career sites)
    answer a HeadlessChrome UA with a 'Security Check' page instead of the job."""
    global _UA
    if _UA is None:
        b = await pw.chromium.launch(headless=True, channel=BROWSER_CHANNEL or None)
        try:
            _UA = (await (await b.new_page()).evaluate("navigator.userAgent")).replace("HeadlessChrome", "Chrome")
        finally:
            await b.close()
    return _UA


def profile_in_use(profile_dir: Path) -> bool:
    """True while a live Chrome holds this profile (its SingletonLock symlink points at '<host>-<pid>')."""
    try:
        target = os.readlink(Path(profile_dir) / "SingletonLock")
    except OSError:
        return False
    try:
        pid = int(target.rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return True                      # unreadable lock: assume someone holds it
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False                     # stale lock left by a crash / reboot
    except PermissionError:
        return True
    return True


async def open_context(pw: Playwright, headless: bool, profile_dir: Path | None = None) -> BrowserContext:
    """profile_dir defaults to the shared application profile; email checks pass their own (MAIL_PROFILE_DIR)."""
    profile_dir = Path(profile_dir or BROWSER_PROFILE_DIR)
    profile_dir.mkdir(exist_ok=True)
    extra = {"user_agent": await _desktop_user_agent(pw)} if headless else {}
    ctx = await pw.chromium.launch_persistent_context(
        str(profile_dir),
        headless=headless,
        channel=BROWSER_CHANNEL or None,   # real Chrome: its own user agent, accepted by Google sign-in
        viewport={"width": 1280, "height": 900},
        args=["--disable-blink-features=AutomationControlled"],
        **extra,
    )
    ctx.set_default_timeout(PAGE_TIMEOUT_MS)
    ctx.__dict__["_bot_headless"] = headless   # captcha / applier use this to defer human-only steps
    return ctx


async def human_pause(scale: float = 1.0):
    lo, hi = ACTION_DELAY_RANGE
    await asyncio.sleep(random.uniform(lo, hi) * scale)


LOGIN_TABS = [
    ("jobright", "https://jobright.ai/", "https://jobright.ai"),
    ("Google", "https://accounts.google.com/", "https://accounts.google.com"),
    ("Gmail", "https://mail.google.com/mail/u/0/#inbox", "https://mail.google.com"),
    ("LinkedIn", "https://www.linkedin.com/login", "https://www.linkedin.com"),
]
SESSION_COOKIES = {"Google": ("SID", "__Secure-1PSID"), "Gmail": ("SID", "__Secure-1PSID", "OSID", "COMPASS"), "LinkedIn": ("li_at",)}


async def login():
    import json
    email = json.loads(PROFILE_PATH.read_text())["personal"]["email"]
    async with async_playwright() as pw:
        ctx = await open_context(pw, headless=False)
        first = ctx.pages[0] if ctx.pages else await ctx.new_page()
        for i, (_, url, _) in enumerate(LOGIN_TABS):
            page = first if i == 0 else await ctx.new_page()
            await page.goto(url)
        await first.bring_to_front()
        print(f"""
Sign in once in the Chrome window that just opened (4 tabs):
  1. jobright.ai  – your jobright account (finds the employer apply links)
  2. Google       – sign in as {email} (used for 'Continue with Google' on job portals);
                    complete any 2-step verification and tick 'Don't ask again on this device' if offered
  3. Gmail        – open your school/Google inbox (finish the sign-in if asked); the bot reads ONLY
                    verification-code / confirmation-link emails from portals here
  4. LinkedIn     – optional; LinkedIn Easy Apply is NOT automated (kept in Needs Me), this only lets
                    linkedin job links open while logged in
Close the whole browser window when done.""", flush=True)
        # On macOS closing the last window doesn't quit Chrome, so watch for all tabs closing.
        while ctx.pages:
            await asyncio.sleep(1)
        report = []
        for name, _, origin in LOGIN_TABS:
            cookies = await ctx.cookies(origin)
            names = {c["name"] for c in cookies}
            if name == "jobright":
                ok = bool(cookies)
            else:
                ok = any(n in names for n in SESSION_COOKIES[name])
            report.append(f"  {name:9} {'signed in' if ok else 'NOT signed in'}")
        await ctx.close()  # flushes cookies to the profile on disk
        print("Saved sessions to", BROWSER_PROFILE_DIR, "\n" + "\n".join(report), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true", help="open browser to sign into jobright.ai, Google and LinkedIn")
    if ap.parse_args().login:
        asyncio.run(login())
    else:
        ap.print_help()

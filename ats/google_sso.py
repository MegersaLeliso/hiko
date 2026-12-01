"""'Continue with Google' / 'Sign in with Google' handler.

Uses the Google session saved in ./browser_session (sign in once via `./run.sh login`).
Safety rules:
  * only the profile's Google account is ever picked;
  * consent screens are approved only when they ask for basic identity (name, email, profile picture);
    anything mentioning Drive, Gmail, Calendar, Contacts, etc. -> NEEDS_YOU;
  * if Google asks for a password / 2FA, or the school's admin blocks the app -> NEEDS_YOU.
"""
import re

from ats.core import Blocked

GOOGLE_BTN_RX = re.compile(r"\b(continue|sign ?in|log ?in|sign ?up|apply|register)\s+(with|using|via)\s+google\b", re.I)
SENSITIVE_SCOPES = re.compile(
    r"google drive|\bdrive\b|gmail|read, compose|send email|calendar|contacts|google docs|sheets|photos|youtube|"
    r"see, edit|manage your|delete", re.I)


async def find_google_button(page):
    for loc in (page.locator("#google-button, [id*='google-button' i], [data-provider='google' i], a:has(img[alt*='google' i]), "
                             "button:has(img[alt*='google' i])").filter(has_text=re.compile("google", re.I)),
                page.get_by_role("button", name=GOOGLE_BTN_RX), page.get_by_role("link", name=GOOGLE_BTN_RX),
                page.locator("[aria-label*='Google' i]:visible, [title*='Google' i]:visible").filter(has_text=GOOGLE_BTN_RX),
                page.get_by_text(GOOGLE_BTN_RX)):
        try:
            if await loc.count() and await loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    # Google Identity Services renders its button in an iframe
    gsi = page.locator("iframe[src*='accounts.google.com/gsi/button']")
    if await gsi.count() and await gsi.first.is_visible():
        return gsi.first
    return None


async def google_sign_in(ctx, page, email: str, log: list) -> bool:
    """Click the Google button on `page` and complete Google's account chooser / consent.
    Returns True if Google sign-in was attempted and finished, False if there is no Google button."""
    btn = await find_google_button(page)
    if not btn:
        return False
    log.append("auth  clicking 'Continue with Google'")
    start_url = page.url
    popup = None
    try:
        async with ctx.expect_page(timeout=6_000) as info:
            if await btn.evaluate("e => e.tagName") == "IFRAME":
                box = await btn.bounding_box()
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            else:
                await btn.click()
        popup = await info.value
    except Exception:
        pass  # same-tab redirect
    g = popup or page

    seen_google = False
    for i in range(40):
        await page.wait_for_timeout(750)
        if g.is_closed():
            break
        if "accounts.google.com" not in g.url:
            if popup is not None:
                continue                      # popup still loading / closing
            if seen_google:                   # back from Google: wait out the site's SSO redirect hops
                if not re.search(r"/sps/|oidc|oauth|/authorize|/callback|/sso", g.url, re.I):
                    break
                continue
            if i < 13 and g.url == start_url:
                continue                      # same-tab navigation hasn't reached Google yet
            if i < 13:
                continue                      # on an intermediate SSO hop
            break                             # never reached Google (silent sign-in)
        seen_google = True
        try:
            body = (await g.inner_text("body"))[:4000]
        except Exception:
            continue
        if re.search(r"access blocked|has been blocked|admin(istrator)? (has )?(restricted|blocked)|isn.?t allowed|"
                     r"this app (is|has been) blocked|Error 400|Error 403", body, re.I):
            raise Blocked("Google sign-in refused (your school's Google admin may block this site's app) — apply manually")
        acct = g.locator(f'[data-identifier="{email}" i], [data-email="{email}" i]')
        if await acct.count():
            await acct.first.click()
            log.append(f"auth  picked Google account {email}")
            continue
        if await g.locator("input[type=password]:visible, input[type=email]:visible, #identifierId:visible").count():
            raise Blocked("Google session is signed out in the bot browser — run `./run.sh login` and sign in to Google")
        if re.search(r"2-step|verify it.?s you|confirm it.?s you|check your phone", body, re.I):
            raise Blocked("Google is asking to verify it's you — run `./run.sh login` and complete it once")
        btn2 = g.get_by_role("button", name=re.compile(r"^\s*(continue|allow|confirm)\s*$", re.I))
        if await btn2.count():
            if SENSITIVE_SCOPES.search(body):
                m = SENSITIVE_SCOPES.search(body)
                raise Blocked(f"Google sign-in asks for more than your name/email (“{m.group(0)}”) — not approving it")
            await btn2.first.click()
            log.append("auth  approved basic Google sign-in (name/email only)")
            continue
    else:
        raise Blocked("Google sign-in did not finish within 30s")
    if popup and not popup.is_closed():
        try:
            await popup.wait_for_event("close", timeout=10_000)
        except Exception:
            pass
    await page.wait_for_timeout(2500)
    return True

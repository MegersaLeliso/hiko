"""iCIMS (*.icims.com) + generic 'Enter your email' gates.

iCIMS career pages wrap the real content in an iframe (#icims_content_iframe); we load that frame's URL
top-level, click 'Apply for this job online', then pass the email gate (email + 'I accept' + Next).
After the gate iCIMS asks for a password (existing or new account) -> ats/accounts.py.
"""
import re

from ats import landing
from ats.accounts import password_auth

APPLY_RX = re.compile(r"apply for this job( online)?|^\s*apply( now)?\s*$|apply online", re.I)


async def check_like_a_user(target, cb):
    """Real click (label or box) so the site's own JS sees it; force-check only as a last resort."""
    if await cb.is_checked():
        return
    cid = await cb.get_attribute("id")
    for how in ("box", "label", "force"):
        try:
            if how == "box":
                await cb.click(timeout=2_000)
            elif how == "label" and cid:
                await target.locator(f'label[for="{cid}"]').first.click(timeout=2_000)
            elif how == "force":
                await cb.check(force=True)
        except Exception:
            continue
        if await cb.is_checked():
            return


async def form_target(page):
    if await page.locator("#icims_content_iframe").count():
        for f in page.frames:
            if "in_iframe=1" in f.url or f.name == "icims_content_iframe":
                return f
    return page


async def _form_or_login_visible(page) -> bool:
    if re.search(r"/login|/candidate|mode=apply", page.url, re.I):
        return True
    t = await form_target(page)
    try:
        return bool(await t.locator("input[type=email]:visible, #email:visible, input[type=password]:visible, "
                                    "form#enterEmailForm, input[name*=FirstName i]:visible").count())
    except Exception:
        return False


async def start(ctx, page, log):
    await landing.dismiss_cookies(page, log)
    if await _form_or_login_visible(page):
        return page
    target = await form_target(page)  # the job description itself lives in #icims_content_iframe
    btn = None
    for sel in landing.APPLY_SELECTORS["icims"]:
        loc = target.locator(sel)
        if await loc.count() and await loc.first.is_visible():
            btn = loc.first
            break
    if not btn:
        for loc in (target.get_by_role("link", name=APPLY_RX), target.get_by_role("button", name=APPLY_RX)):
            if await loc.count() and await loc.first.is_visible():
                btn = loc.first
                break
    if not btn:
        return page
    try:
        async with ctx.expect_page(timeout=4_000) as info:
            await btn.click()
        page = await info.value
    except Exception:
        pass
    log.append("nav   clicked 'Apply for this job online' (once)")
    for _ in range(30):  # up to 15 s: URL -> /login | /candidate | mode=apply, or the iframe shows the email gate
        await page.wait_for_timeout(500)
        if await _form_or_login_visible(page):
            log.append("nav   iCIMS application/login loaded")
            break
    else:
        log.append("      iCIMS form did not appear within 15s")
    return page


async def handle_auth(ctx, page, target, profile, log) -> bool:
    state = ctx.__dict__.setdefault("_bot_auth_state", {})
    return await password_auth(target, profile["personal"]["email"], state, log)


async def email_gate(target, email: str, log) -> bool:
    """'Enter Your Information' style gate: one email box (+ privacy accept) and a Next button, no password."""
    if await target.locator("input[type=password]:visible").count():
        return False
    texty = target.locator("input[type=text]:visible, input[type=email]:visible, input:not([type]):visible")
    n = await texty.count()
    if n == 0 or n > 2:
        return False
    email_box = None
    for i in range(n):
        el = texty.nth(i)
        hint = " ".join(filter(None, [await el.get_attribute(a) for a in ("type", "name", "id", "placeholder", "aria-label")]))
        if re.search(r"e-?mail", hint, re.I):
            email_box = el
    if not email_box or (await email_box.input_value()) == email:
        return False
    body = (await target.inner_text("body"))[:3000]
    if not re.search(r"enter your (information|email)|e-?mail address|get started|continue with email|to apply", body, re.I):
        return False
    await email_box.fill(email)
    for cb in await target.locator("input[type=checkbox]").all():
        lab = await cb.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : e.closest('label,div')?.innerText) || ''")
        if re.search(r"accept|agree|privacy|consent|acknowledge", lab, re.I) and not re.search(r"market|newsletter|sms|text me", lab, re.I):
            await check_like_a_user(target, cb)
    btn = target.get_by_role("button", name=re.compile(r"^\s*(next|continue|submit|get started|start)\s*$", re.I))
    if not await btn.count():
        btn = target.locator("input[type=submit]:visible, button[type=submit]:visible, #enterEmailSubmitButton")
    if not await btn.count():
        return False
    log.append(f"auth  email gate: entered {email}, accepted privacy notice")
    try:
        await btn.first.click(timeout=6_000)
    except Exception:
        from ats.core import Blocked
        raise Blocked("Email gate's Next button stayed disabled (an unticked agreement the bot couldn't find?) — apply manually")
    await target.wait_for_timeout(2500)
    return True

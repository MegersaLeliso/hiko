"""Oracle Recruiting Cloud (*.oraclecloud.com/hcmUI/CandidateExperience/...).

Job page 'Apply Now' -> /apply/email ("You don't need to have an account": email + terms checkbox + Next)
-> "Confirm your identity" 6-digit code emailed to you (read from Gmail by ats/email_verify.py; returning
visitors in this browser profile often skip it) -> one long application page (contact info, address, résumé,
education, questions, e-signature) -> Submit. Field filling uses the shared label matcher (ats/core.py).
"""
import re

from ats import email_verify, landing
from ats.core import Blocked

# React selects (Nationality, Dual citizenship, …) render a grey skeleton until their option lists load
LOADING = ".cx-select--loading:visible, [role=progressbar][aria-busy=true]:visible"


async def loading_labels(target) -> list[str]:
    loc = target.locator(LOADING)
    out = []
    for i in range(min(await loc.count(), 10)):
        lab = (await loc.nth(i).get_attribute("aria-label") or "").replace(" Loading screen", "").strip()
        out.append(lab or "a field")
    return out


async def before_fill(target, profile, log) -> bool:
    """Wait for loading skeletons to turn into real dropdowns; never fill (or submit) around them."""
    if not await target.locator(LOADING).count():
        return False
    first = await loading_labels(target)
    for _ in range(40):                       # up to ~40 s
        await target.wait_for_timeout(1000)
        if not await target.locator(LOADING).count():
            log.append(f"wait  Oracle: waited for {', '.join(first)} to finish loading")
            return True                       # caller re-scans
    # nudge: scrolling a skeleton into view triggers its lazy option request on some tenants
    for i in range(await target.locator(LOADING).count()):
        try:
            await target.locator(LOADING).nth(i).scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
    await target.wait_for_timeout(5000)
    if await target.locator(LOADING).count():
        raise Blocked(f"Oracle form fields never finished loading ({', '.join(await loading_labels(target))}) — "
                      "re-run this job later (not submitting a form with required fields still loading)")
    log.append(f"wait  Oracle: {', '.join(first)} loaded after scrolling to them")
    return True

APPLY_BTN = "button.apply-now-button, a.apply-now-button, button:has-text('Apply Now'), a:has-text('Apply Now')"


async def form_target(page):
    return page


async def start(ctx, page, log):
    await landing.dismiss_cookies(page, log)
    if "/apply" in page.url:
        return page
    btn = page.locator(APPLY_BTN)
    for _ in range(12):            # the Knockout page renders the button a few seconds after load
        if await btn.count() and await btn.first.is_visible():
            break
        await page.wait_for_timeout(500)
    if await btn.count():
        await btn.first.click()
        log.append("nav   Oracle: clicked Apply Now")
        for _ in range(20):
            await page.wait_for_timeout(500)
            if "/apply" in page.url and await page.locator("input:visible").count():
                break
    return page


async def handle_auth(ctx, page, target, profile, log) -> bool:
    """The /apply/email gate: email + 'I agree with the terms and conditions' + Next."""
    if "/apply/email" not in page.url:
        return False
    email = profile["personal"]["email"]
    state = ctx.__dict__.setdefault("_bot_auth_state", {})
    if state.get("oracle_email_sent", 0) >= 2:
        return False                 # let the wizard report what the page says
    box = page.locator("input[type=email]:visible, input[id*=email i]:visible, input[name*=email i]:visible, "
                       "input.input-row__control:visible").first
    if not await box.count():
        return False
    if (await box.input_value()) != email:
        await box.click()
        await box.fill("")
        await box.press_sequentially(email, delay=20)   # Knockout enables Next on keystrokes
        await box.press("Tab")
    disclaimer = page.locator("#legal-disclaimer-checkbox")
    if await disclaimer.count() and not await disclaimer.is_checked():
        # hidden input behind a styled label; click the label's checkbox area, not its 'terms' link
        lab = page.locator("label[for='legal-disclaimer-checkbox']").first
        try:
            await lab.click(position={"x": 12, "y": 12})
        except Exception:
            await disclaimer.check(force=True)
        if not await disclaimer.is_checked():
            await disclaimer.evaluate("e => { e.click(); }")
        log.append("auth  Oracle: accepted the terms and conditions / privacy notice")
    nxt = page.locator("button[title='Next']:visible, button:has-text('Next'):visible").first
    for _ in range(10):
        if await nxt.is_enabled():
            break
        await page.wait_for_timeout(300)
    email_verify.mark_requested(ctx)
    state["oracle_email_sent"] = state.get("oracle_email_sent", 0) + 1
    await nxt.click()
    log.append(f"auth  Oracle: entered {email} -> Next")
    for _ in range(20):
        await page.wait_for_timeout(500)
        if "/apply/email" not in page.url or await email_verify.code_inputs(page):
            break
    return True


async def next_button(target):
    btn = target.locator("button[title='Next']:visible, button.apply-flow-pagination__button:has-text('Next'):visible")
    return btn.first if await btn.count() and await btn.first.is_enabled() else None


async def submit_button(target):
    btn = target.locator("button[title='Submit']:visible, button:has-text('Submit'):visible")
    if await btn.count():
        return btn.first
    loc = target.get_by_role("button", name=re.compile(r"^\s*submit\s*$", re.I))
    return loc.first if await loc.count() else None

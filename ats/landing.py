"""Job landing pages: dismiss cookie banners, click the primary Apply button ONCE, wait for the form to render.

Many resolved URLs open on a job description (Greenhouse board, Workday, Avature, Eightfold, iCIMS) rather
than the form. Clicking Apply again before the form has loaded is what caused reload loops (iCIMS
"Apply for this job online" reloads with &mode=apply / loads the form inside #icims_content_iframe).
"""
import asyncio
import re
from urllib.parse import urljoin, urlsplit

from playwright.async_api import TimeoutError as PWTimeout

import handoff

COOKIE_CONTAINERS = ("#onetrust-banner-sdk, #onetrust-consent-sdk, #truste-consent-track, #CybotCookiebotDialog, "
                     "[id*='cookie' i], [class*='cookie' i], [id*='consent' i], [class*='consent' i], [aria-label*='cookie' i]")
COOKIE_ACCEPT_RX = re.compile(r"^\s*(accept( all)?( cookies)?|allow all( cookies)?|i accept|accept & close|agree|i agree|"
                              r"got it|ok(ay)?|accept and continue)\s*$", re.I)

# site-specific primary Apply buttons, tried before the generic text match
APPLY_SELECTORS = {
    "workday": ["[data-automation-id='adventureButton']"],
    "eightfold": ["[data-test-id='apply-button']", "button[class*='apply' i]:has-text('Apply')", "a:has-text('Apply Now')"],
    "avature": ["a.button--primary:has-text('Apply')", "a:has-text('Apply now')", "button:has-text('Apply now')"],
    "icims": ["a.iCIMS_ApplyOnlineButton", "a:has-text('Apply for this job online')", "#applyButton"],
    "greenhouse": ["#apply_button", "button:has-text('Apply')", "a:has-text('Apply for this job')"],
}
APPLY_TEXT_RX = re.compile(r"^\s*(apply( now| online| for this (job|position|role)( online)?| to (this )?job| here)?|"
                           r"start (your |my )?application|i'?m interested)\s*$", re.I)
FORM_READY_JS = """() => {
  // an APPLICATION form, not a job-search page: look for applicant fields, not search boxes / filter checkboxes
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const rx = /first.?name|last.?name|given.?name|family.?name|e-?mail|phone|resume|résumé|\\bcv\\b|cover.?letter|password/i;
  const inFilter = e => !!e.closest('[class*=filter i], [class*=search i], [role=search], [aria-label*=filter i]');
  const hint = e => [e.name, e.id, e.type, e.autocomplete, e.getAttribute('aria-label'), e.placeholder,
                     (e.labels && e.labels[0] && e.labels[0].innerText) || ''].join(' ');
  const fields = [...document.querySelectorAll('input:not([type=hidden]):not([type=search]), textarea, select')]
                 .filter(e => (vis(e) || e.type === 'file') && rx.test(hint(e)));
  // first AND last name boxes: an application, even inside a wrapper whose class says "search"/"filter" (BambooHR)
  const named = r => fields.some(e => vis(e) && r.test(hint(e)));
  const person = named(/first.?name|given.?name/i) && named(/last.?name|family.?name/i);
  const frame = document.querySelector('#icims_content_iframe, iframe[src*="job_app"], iframe[src*="application"]');
  return person || fields.some(e => !inFilter(e)) || !!frame;
}"""


# full-page layers that are neither a cookie container above nor part of the form; each has a button that only closes it
OVERLAY_CLOSERS = [
    ("cookie banner", "#usercentrics-root button[data-testid='uc-deny-all-button']"),       # Siemens (open shadow root)
    ("cookie banner", "#truste-consent-required:visible, #truste-consent-close:visible"),   # SAP (TrustArc)
    ("cookie banner", "[id^='footer_tc_privacy_button']:visible:text-matches('only (the )?necessary|reject|refuse|decline', 'i')"),  # 3DS
    ("site tour", "[class*='assistant-guide'] button[aria-label='Close guide']"),            # TikTok "Your AI assistant" pop-up
]


async def dismiss_overlays(target, log: list) -> bool:
    closed = False
    for what, sel in OVERLAY_CLOSERS:
        btn = target.locator(sel)
        try:
            if await btn.count() and await btn.first.is_visible():
                await btn.first.click(timeout=3_000)
                await target.wait_for_timeout(600)
                log.append(f"nav   closed a {what} covering the page")
                closed = True
        except Exception:
            continue
    return closed


async def click_uncovered(target, btn, log: list):
    """Click; if another layer keeps catching the click, close known overlays, leave the focused field (its hint bubble
    can cover the button) and try once more. A click that was caught never reached the button, so this can't double-send."""
    try:
        await btn.click(timeout=8_000)
        return
    except PWTimeout as e:
        if "intercepts pointer events" not in str(e):
            raise
    if not await dismiss_overlays(target, log):
        await target.evaluate("() => { const a = document.activeElement; if (a && a.blur) a.blur(); }")
        await target.wait_for_timeout(600)
        log.append("nav   left the current field: its pop-up covered the button")
    await btn.click(timeout=8_000)


async def dismiss_cookies(page, log: list) -> bool:
    try:
        for c in await page.locator(COOKIE_CONTAINERS).all():
            if not await c.is_visible():
                continue
            btn = c.get_by_role("button", name=COOKIE_ACCEPT_RX)
            if await btn.count() and await btn.first.is_visible():
                await btn.first.click(timeout=3_000)
                log.append("nav   dismissed cookie banner")
                await page.wait_for_timeout(600)
                return True
    except Exception:
        pass
    return False


async def form_ready(page) -> bool:
    for fr in page.frames:
        try:
            if await fr.evaluate(FORM_READY_JS):
                return True
        except Exception:
            continue
    return False


async def wait_for_form(page, seconds: int = 15) -> bool:
    for _ in range(seconds * 2):
        if await form_ready(page):
            return True
        await page.wait_for_timeout(500)
    return False


async def _steady(page, ats_url: str) -> None:
    """Returns once the form is on the page and has stopped growing (0.6 s without a new element)."""
    last, same = None, 0
    while True:
        try:
            # BambooHR draws its Apply button together with its click handler, so it can be used as soon as it shows
            ready = await form_ready(page) or ("bamboohr.com" in ats_url and await find_apply_button(page, "") is not None)
            n = await page.evaluate("document.getElementsByTagName('*').length") if ready else None
        except Exception:             # navigating
            n = None
        same = same + 1 if n is not None and n == last else 0
        if same >= 3:
            return
        last = n
        await asyncio.sleep(0.2)


async def first_load(page, slow) -> None:
    """Wait for a page we just opened: `slow` is the ordinary wait. In a hand-off you are watching, so go on as soon as the form
    is there. Never used after a click on Next: the old page's form would count as ready."""
    if handoff.session(page) is None:
        await slow
        return
    a, b = asyncio.ensure_future(slow), asyncio.ensure_future(_steady(page, page.url))
    try:
        await asyncio.wait({a, b}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (a, b):
            t.cancel()
        await asyncio.gather(a, b, return_exceptions=True)


async def find_apply_button(page, ats: str):
    for sel in APPLY_SELECTORS.get(ats, []):
        loc = page.locator(sel)
        try:
            if await loc.count() and await loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    for role in ("button", "link"):
        loc = page.get_by_role(role, name=APPLY_TEXT_RX)
        for i in range(min(await loc.count(), 5)):
            if await loc.nth(i).is_visible():
                return loc.nth(i)
    return None


async def open_application(ctx, page, ats: str, log: list):
    """On a job description page: cookies -> one Apply click -> wait for the form. Returns the page to use."""
    await dismiss_cookies(page, log)
    if await form_ready(page):
        return page
    btn = await find_apply_button(page, ats)
    if not btn:
        return page
    return await click_apply(ctx, page, btn, log)


async def late_new_tab(ctx, before: list, wait_s: float = 4):
    """A tab that opened after expect_page gave up (Apply -> splash page -> window.open), skipping about:blank."""
    for _ in range(int(wait_s * 2)):
        new = [p for p in ctx.pages if p not in before and not p.is_closed()]
        for p in reversed(new):
            if p.url not in ("", "about:blank"):
                try:
                    await p.wait_for_load_state("domcontentloaded", timeout=10_000)
                except Exception:
                    pass
                return p
        await asyncio.sleep(0.5)
    return None


async def click_apply(ctx, page, btn, log: list):
    """Click an Apply button once; if it is a link that didn't navigate (SPA links, e.g. Eightfold), open its href."""
    label = ((await btn.inner_text()) or "Apply").strip()[:40]
    href = await btn.get_attribute("href")
    before = page.url
    tabs_before = list(ctx.pages)
    if handoff.session(ctx) and not await form_ready(page):       # you are watching: go on as soon as the form (or a new tab) shows
        await btn.click()
        for _ in range(40):
            if [p for p in ctx.pages if p not in tabs_before] or page.url != before:
                break
            if await form_ready(page):
                log.append(f"nav   clicked “{label}”")
                try:
                    await asyncio.wait_for(_steady(page, ""), 4)
                except asyncio.TimeoutError:
                    pass
                return page
            await asyncio.sleep(0.2)
        new = await late_new_tab(ctx, tabs_before, 4 if len(ctx.pages) > len(tabs_before) else 0.5)
        page = new or page
        log.append(f"nav   clicked “{label}”{' (opened new tab)' if new else ''}")
        return await _after_apply(page, before, href, log)
    try:
        async with ctx.expect_page(timeout=4_000) as info:
            await btn.click()
        page = await info.value
        log.append(f"nav   clicked “{label}” (opened new tab)")
    except Exception:
        late = await late_new_tab(ctx, tabs_before)
        if late:
            page = late
            log.append(f"nav   clicked “{label}” (new tab opened late: {urlsplit(page.url).netloc})")
        else:
            log.append(f"nav   clicked “{label}”")
    return await _after_apply(page, before, href, log)


async def _after_apply(page, before: str, href: str | None, log: list):
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15_000)   # splash / redirect chains
    except Exception:
        pass
    await dismiss_cookies(page, log)
    ok = await wait_for_form(page, 8)
    if not ok and href and not href.startswith(("#", "javascript")) and page.url == before:
        target = urljoin(before, href)
        log.append(f"nav   Apply link didn't navigate -> opening {urlsplit(target).path}")
        await page.goto(target, wait_until="domcontentloaded")
        await dismiss_cookies(page, log)
        ok = await wait_for_form(page, 12)
    if not ok:
        log.append("      no form yet after Apply (may be a login wall or a slow page)")
    return page

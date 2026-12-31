"""Human CAPTCHA assist.

The bot never tries to solve CAPTCHAs and never waits for one. When an hCaptcha / reCAPTCHA / Turnstile challenge is
visible it raises Blocked("CAPTCHA required — apply manually") at once: the job goes to Needs Me, the run moves on.
Only in a hand-off you started on the dashboard (handoff.py) does it wait for YOU to solve it in the open window.
"""
import re
import sys

import handoff
from ats.core import Blocked

CAPTCHA_REASON = "CAPTCHA required — apply manually"

# (url pattern, name, kind) – "challenge" = image puzzle popup (gone when solved);
# "checkbox" = 'I'm not a robot' widget (stays visible; solved when its response token is filled)
CAPTCHA_FRAMES = [
    (r"hcaptcha\.com.*frame=challenge", "hCaptcha", "challenge"),
    (r"recaptcha/(api2|enterprise)/bframe", "reCAPTCHA", "challenge"),
    (r"hcaptcha\.com.*frame=checkbox(?!-invisible)", "hCaptcha", "checkbox"),
    (r"recaptcha/(api2|enterprise)/anchor(?!.*size=invisible)", "reCAPTCHA", "checkbox"),
    (r"challenges\.cloudflare\.com", "Cloudflare Turnstile", "checkbox"),
]
TOKEN_JS = """() => [...document.querySelectorAll(
  "textarea[name='g-recaptcha-response'], textarea[name='h-captcha-response'], input[name='cf-turnstile-response']")]
  .some(t => (t.value || '').length > 20)"""


async def find_captcha(page, kinds=("challenge", "checkbox")):
    """Return (name, kind) of a visible CAPTCHA in any frame of `page`, else None."""
    for fr in page.frames:
        for rx, name, kind in CAPTCHA_FRAMES:
            if kind not in kinds or not re.search(rx, fr.url or "", re.I):
                continue
            try:
                el = await fr.frame_element()
                if not await el.is_visible():
                    continue
                box = await el.bounding_box()
            except Exception:
                continue
            if box and box["width"] > 50 and box["height"] > 50 and box["y"] > -500:
                return name, kind
    return None


async def show(page) -> None:
    """Scroll the CAPTCHA to the middle of the window for you. Looks only: nothing in it is ever clicked."""
    for kind in ("challenge", "checkbox"):
        for fr in page.frames:
            if any(k == kind and re.search(rx, fr.url or "", re.I) for rx, _, k in CAPTCHA_FRAMES):
                try:
                    el = await fr.frame_element()
                    if await el.is_visible():
                        await el.evaluate("e => e.scrollIntoView({block: 'center'})")
                        return
                except Exception:
                    continue


async def _token_present(page) -> bool:
    for fr in page.frames:
        if re.search(r"hcaptcha|recaptcha|cloudflare", fr.url or ""):
            continue
        try:
            if await fr.evaluate(TOKEN_JS):
                return True
        except Exception:
            continue
    return False


async def assist(page, log: list, kinds=("challenge", "checkbox"), where: str = "") -> bool:
    """False if no CAPTCHA is showing. Raises Blocked(CAPTCHA_REASON) as soon as an unsolved one is; in a hand-off it waits for
    you instead and returns True once you solved it."""
    found = await find_captcha(page, kinds)
    if not found:
        return False
    name, kind = found
    if kind == "checkbox" and await _token_present(page):
        return False  # already solved
    if (s := handoff.session(page)):
        async def gone():
            now = await find_captcha(page, kinds)
            return now is None or (now[1] == "checkbox" and await _token_present(page))
        await show(page)
        await s.wait(page, "captcha", f"CAPTCHA required ({name})", gone, log)
        return True
    # never wait for a human and never open a window: the job goes to Needs Me and the run moves on
    log.append(f"captcha {name} {kind} shown{' (' + where + ')' if where else ''} — CAPTCHA required, apply manually")
    raise Blocked(CAPTCHA_REASON)

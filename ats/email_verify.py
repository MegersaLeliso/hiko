"""Read verification codes / confirmation links from Gmail in the shared browser profile (no IMAP: many school Google
Workspace disables App Passwords).

When a portal says "we sent you a code / link", the bot opens a background tab in the same persistent context at
mail.google.com, searches recent unread mail that arrived after the request, opens the newest match, pulls out the
4–8 digit code or the confirmation link, closes the tab and finishes the step on the application page.

Only verification emails are opened; nothing else in the inbox is read or logged, and codes are logged masked.
If Gmail shows a sign-in screen instead of the inbox -> Blocked("Gmail session expired — run ./run.sh login").
"""
from pathlib import Path
import json
import re
import time
from datetime import datetime
from urllib.parse import urlsplit

from ats.core import Blocked

GMAIL_URL = "https://mail.google.com/mail/u/0/"
POLL_EVERY_S = 3
POLL_FOR_S = 120         # Oracle code emails took over a minute to arrive in testing
SESSION_EXPIRED = "Gmail session expired — run ./run.sh login"

# a page that says a code / link was emailed (not an authenticator-app MFA prompt)
EMAILED_RX = re.compile(r"confirm your identity|registration code|one[- ]time pass ?code|verification code|security code|"
                        r"verify your e-?mail|we('ve| have)? (just )?(sent|emailed)|check your (e-?mail|inbox)|"
                        r"enter the (\d-digit )?code|code (was|has been) sent|sent (a|an) (code|e-?mail|link)|activate your account|"
                        r"confirmation (e-?mail|link)", re.I)
APP_MFA_RX = re.compile(r"authenticator app|security verify app|text message|sms|phone number ending", re.I)
LINK_ONLY_RX = re.compile(r"click (on )?the (link|button) in|confirmation link|activation link|verify your e-?mail address by|"
                          r"activate your account", re.I)
# a subject that is unmistakably a one-time code / email confirmation: accepted from ANY sender when no email names the
# employer or site (portals often mail from their platform vendor, e.g. Teradata codes come from jobs.gr8people.com)
STRONG_MAIL_RX = re.compile(r"verification code|one[- ]time (access |pass ?)?code|access code|security code|passcode|"
                            r"confirm your e-?mail|verify your e-?mail|registration code|activate your account", re.I)
MAIL_RX = re.compile(r"code|verify|verification|confirm|one-time|passcode|activate|registration|security", re.I)
CODE_NEAR_RX = re.compile(r"(?:code|passcode|pass code|pin|otp|password)\b[^0-9\n]{0,80}?\b(\d{4,8})\b", re.I)
CODE_LINE_RX = re.compile(r"^\s*(\d{4,8})\s*$", re.M)
CODE_INPUTS = ("input[autocomplete='one-time-code']:visible, input[name*='code' i]:visible, input[id*='code' i]:visible, "
               "input[aria-label*='code' i]:visible, input[placeholder*='code' i]:visible, input[name*='otp' i]:visible, "
               "input[id*='otp' i]:visible, input[name*='pin' i]:visible, input[id*='pin' i]:visible, "
               "input[aria-label*='digit' i]:visible, input[class*='pin' i]:visible, input[class*='code' i]:visible, "
               "input[class*='otp' i]:visible, input[aria-label*='otp' i]:visible, input[data-testid*='otp' i]:visible")
RESEND_RX = re.compile(r"send (a )?new code|resend( (the )?code| (the )?e-?mail)?|send (the )?code again|send another", re.I)
VERIFY_BTN_RX = re.compile(r"^\s*(verify|confirm|submit|continue|next|validate|done|sign ?in|log ?in)\b.{0,20}$", re.I)
LINK_RX = re.compile(r"verif|confirm|activat|validat|complete (your )?registration|sign ?in", re.I)
LINK_SKIP_RX = re.compile(r"unsubscribe|privacy|preferences|terms|help|support|mailto:|facebook|linkedin|twitter|instagram", re.I)
TS_FORMATS = ("%a, %b %d, %Y, %I:%M %p", "%a, %b %d, %Y at %I:%M %p", "%b %d, %Y, %I:%M %p")


_USED_FILE = Path(__file__).resolve().parent.parent / "data" / "used_codes.json"


def _load_used() -> set:
    """Codes already entered in the last 24h (any job, any run): never type the same emailed code twice."""
    try:
        d = json.loads(_USED_FILE.read_text())
        return {c for c, t in d.items() if time.time() - t < 86400}
    except Exception:
        return set()


def _save_used(code: str):
    try:
        d = json.loads(_USED_FILE.read_text()) if _USED_FILE.exists() else {}
    except Exception:
        d = {}
    d = {c: t for c, t in d.items() if time.time() - t < 86400}
    d[code] = time.time()
    _USED_FILE.write_text(json.dumps(d))


def _mask(code: str) -> str:
    return code[:1] + "•" * (len(code) - 2) + code[-1:]


def _hint_words(page_url: str, company: str) -> list[str]:
    host = urlsplit(page_url).netloc.lower()
    words = [w for w in re.split(r"[^a-z0-9]+", (company or "").lower()) if len(w) > 2 and w not in ("inc", "llc", "corp", "the", "company")][:2]
    for ats, word in (("myworkday", "workday"), ("oraclecloud", "oracle"), ("icims", "icims"), ("avature", "avature"),
                      ("greenhouse", "greenhouse"), ("sage", "sage"), ("eightfold", "eightfold"), ("successfactors", "successfactors")):
        if ats in host:
            words.append(word)
    parts = [p for p in host.split(".") if p not in ("www", "com", "net", "org", "io", "co", "us", "eu")]
    site = parts[-1] if parts else ""
    if len(site) > 2 and not site.startswith(("myworkday", "oraclecloud")) and site not in words:
        words.append(re.sub(r"\d+$", "", site))      # ziprecruiter, teradata, adp, ultipro (recruiting2 -> no)
    if "oraclecloud" in host:
        # Oracle codes come from '<tenant>.fa.sender@workflow…' with no company name in the inbox row
        words.append(host.split(".")[0] + ".fa.sender")
    return words


def _parse_ts(title: str) -> float | None:
    title = title.replace(" ", " ").strip()
    for fmt in TS_FORMATS:
        try:
            return datetime.strptime(title, fmt).timestamp()
        except ValueError:
            continue
    return None


async def _open_gmail(ctx, view: str):
    tab = await ctx.new_page()
    await tab.goto(GMAIL_URL + "#" + view, wait_until="domcontentloaded")
    await tab.wait_for_timeout(2500)
    if "mail.google.com" not in urlsplit(tab.url).netloc or await tab.locator("input[type=email]:visible, input[type=password]:visible").count():
        await tab.close()
        raise Blocked(SESSION_EXPIRED)
    try:
        await tab.locator("div[role=main] tr.zA").first.wait_for(timeout=15_000)
    except Exception:
        pass
    return tab


async def _refresh(tab):
    """Reload the Gmail list; a navigation abort (Gmail redirects itself mid-reload) is not fatal."""
    try:
        await tab.reload(wait_until="domcontentloaded")
    except Exception:
        try:
            await tab.goto(GMAIL_URL + "#all", wait_until="domcontentloaded")
        except Exception:
            pass


async def _newest_match(tab, since: float, hints: list[str]):
    """The newest All Mail row that arrived after `since` (epoch seconds) and looks like a verification email
    from this portal (judged from the row's sender/subject/snippet only), or None."""
    rows = tab.locator("div[role=main] tr.zA")
    hint_rx = re.compile("|".join(map(re.escape, hints)), re.I) if hints else None
    fallback = None
    for i in range(min(await rows.count(), 15)):
        row = rows.nth(i)
        if not await row.is_visible():
            continue
        title = await row.locator("td.xW span[title], td.xW span").first.get_attribute("title") or ""
        ts = _parse_ts(title)
        if ts is not None and ts < since - 90:     # Gmail shows minutes only; allow clock skew
            return fallback                        # rows are newest-first: nothing newer below
        text = await row.inner_text()
        # the row shows only the sender's display name ("no-reply"); its address (no-reply@oracle.com) is an attribute
        senders = await row.evaluate("r => [...r.querySelectorAll('[email]')].map(e => e.getAttribute('email')).join(' ')")
        if MAIL_RX.search(text) and (not hint_rx or hint_rx.search(text + " " + senders)):
            return row
        if fallback is None and STRONG_MAIL_RX.search(text):
            fallback = row       # newest unmistakable code email from another sender (portal vendor)
    return fallback


async def fetch(ctx, since: float, company: str, page_url: str, want: str, log: list, used: set | None = None) -> str:
    """Poll Gmail for a code (want='code') or confirmation link (want='link') that arrived after `since`."""
    hints = _hint_words(page_url, company)
    log.append(f"mail  waiting for the {'code' if want == 'code' else 'confirmation link'} in Gmail ({' / '.join(hints) or 'any sender'})")
    # All Mail, not a search: Gmail's full-text search index lags new mail by minutes (codes expire first)
    tab = await _open_gmail(ctx, "all")
    try:
        deadline = time.time() + POLL_FOR_S
        while time.time() < deadline:
            row = await _newest_match(tab, since, hints)
            if row:
                await row.click()
                body = tab.locator("div.a3s:visible").last
                await body.wait_for(timeout=10_000)
                text = await body.inner_text()
                subject = (await tab.locator("h2.hP").first.inner_text()) if await tab.locator("h2.hP").count() else ""
                if want == "code":
                    # a Gmail conversation can hold several codes with the same subject (two applications to one
                    # company): take the newest (last) one that hasn't been entered before
                    used_all = (used or set()) | _load_used()
                    found = [m.group(1) for rx in (CODE_NEAR_RX, CODE_LINE_RX) for m in rx.finditer(text)]
                    fresh = [c for c in found if c not in used_all]
                    if fresh:
                        log.append(f"mail  code {_mask(fresh[-1])} from “{subject[:60]}”")
                        return fresh[-1]
                    if found:
                        log.append("mail  newest code email holds a code already used; waiting for a newer one")
                        try:
                            await tab.goto(GMAIL_URL + "#all")
                        except Exception:
                            pass
                        await tab.wait_for_timeout(POLL_EVERY_S * 1000)
                        await _refresh(tab)
                        await tab.wait_for_timeout(1500)
                        continue
                else:
                    for a in await body.locator("a[href]").all():
                        href, label = await a.get_attribute("href") or "", (await a.inner_text()).strip()
                        if LINK_RX.search(label + " " + href) and not LINK_SKIP_RX.search(label + " " + href) and href.startswith("http"):
                            log.append(f"mail  confirmation link from “{subject[:60]}” ({urlsplit(href).netloc})")
                            return href
                log.append(f"mail  newest match “{subject[:60]}” had no {want}; still waiting")
                since = time.time()      # don't re-open the same email
                try:
                    await tab.goto(GMAIL_URL + "#all")
                except Exception:
                    pass
            await tab.wait_for_timeout(POLL_EVERY_S * 1000)
            await _refresh(tab)
            await tab.wait_for_timeout(1500)
        raise Blocked(f"No verification {want} arrived in Gmail within {POLL_FOR_S}s — check your inbox, then re-run this job")
    finally:
        if not tab.is_closed():
            await tab.close()


async def code_inputs(target):
    loc = target.locator(CODE_INPUTS)
    boxes = [loc.nth(i) for i in range(await loc.count())]
    singles = target.locator("input[maxlength='1']:visible")
    if not boxes and await singles.count() >= 4:
        boxes = [singles.nth(i) for i in range(await singles.count())]
    return boxes


async def enter_code(target, code: str, log: list) -> bool:
    boxes = await code_inputs(target)
    if not boxes:
        return False
    if len(boxes) > 1:      # one box per digit (Oracle pin-code-input, Greenhouse security-input-N)
        if len(boxes) < len(code):
            raise Blocked(f"The page has {len(boxes)} code boxes but the emailed code has {len(code)} digits — enter it manually")
        for box, digit in zip(boxes, code):
            await box.click()
            await box.fill("")
            await box.press_sequentially(digit, delay=40)   # real keystrokes: Knockout/React listen for input events
    else:
        await boxes[0].click()
        await boxes[0].fill("")
        await boxes[0].press_sequentially(code, delay=40)
    log.append("mail  entered the emailed code")
    for role in ("button", "link"):
        btn = target.get_by_role(role, name=VERIFY_BTN_RX)
        for i in range(min(await btn.count(), 6)):
            b = btn.nth(i)
            if await b.is_visible() and await b.is_enabled():
                await b.click()
                await target.wait_for_timeout(3000)
                return True
    return True    # some forms auto-submit once the last digit is typed


async def is_verification_page(target, email: str) -> str | None:
    """'code' / 'link' if the page is waiting for something we emailed, else None."""
    try:
        # an open modal first: on long pages (ZipRecruiter) the code dialog sits after thousands of characters of listings
        dialog = await target.evaluate("() => [...document.querySelectorAll('[role=dialog], [aria-modal=true], dialog[open]')]"
                                       ".filter(e => e.offsetParent || e.getClientRects().length).map(e => e.innerText).join('\\n')")
        body = ((dialog or "") + "\n" + await target.inner_text("body"))[:4000]
    except Exception:
        return None
    if not EMAILED_RX.search(body) or APP_MFA_RX.search(body):
        return None
    if await code_inputs(target):
        return "code"
    if LINK_ONLY_RX.search(body) or (email.lower() in body.lower() and re.search(r"sent|check your", body, re.I)):
        return "link"
    return None


async def handle(ctx, page, target, job: dict, email: str, log: list, since: float | None = None) -> bool:
    """If `target` is a 'we emailed you a code/link' screen: fetch it from Gmail and complete the step.
    Returns True if it acted (caller re-reads the page). Raises Blocked on timeout / expired Gmail session."""
    kind = await is_verification_page(target, email)
    if not kind:
        return False
    state = ctx.__dict__.setdefault("_bot_auth_state", {})
    n = state.get("email_verify_tries", 0)
    if n >= 2:
        raise Blocked("Emailed verification failed twice — check your inbox and finish this application manually")
    state["email_verify_tries"] = n + 1
    since = since or state.get("email_requested_at") or (time.time() - 120)
    used = state.setdefault("email_codes_used", set())
    try:
        got = await fetch(ctx, since, job.get("company", ""), page.url, kind, log, used=used)
    except Blocked as e:
        resend = target.get_by_role("button", name=RESEND_RX)
        if SESSION_EXPIRED in str(e) or state.get("email_resent") or not await resend.count():
            raise
        state["email_resent"] = True      # once per job: portals rate-limit codes (Oracle locks for 30 min)
        mark_requested(ctx)
        await resend.first.click()
        log.append("mail  nothing arrived — clicked “Send New Code” once")
        got = await fetch(ctx, state["email_requested_at"], job.get("company", ""), page.url, kind, log, used=used)
    used.add(got)
    if kind == "code":
        _save_used(got)
    state["email_requested_at"] = time.time()
    if kind == "code":
        await enter_code(target, got, log)
    else:
        await page.goto(got, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        log.append("mail  opened the confirmation link")
    return True


def mark_requested(ctx):
    """Call right before clicking the button that makes a portal send an email."""
    ctx.__dict__.setdefault("_bot_auth_state", {})["email_requested_at"] = time.time()

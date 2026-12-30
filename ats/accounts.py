"""Site-account sign-in / registration for portals without Google sign-in (iCIMS, Eightfold, Oracle, …).

Uses the one shared portal password from the macOS Keychain (secrets_store.py). Never logs the password.
Email-verification screens -> the code / link is read from Gmail by ats/email_verify.py (wizard loop).
"""
import re
from urllib.parse import urlsplit

import handoff
from ats import landing
from ats.core import Blocked
from secrets_store import portal_password

VERIFY_RX = re.compile(r"verify your (email|account)|verification (email|link|code)|check your (email|inbox)|"
                       r"we('ve| have) sent (you )?(an? )?(email|code|link)|activate your account|enter the code", re.I)
BAD_LOGIN_RX = re.compile(r"(invalid|incorrect|wrong|unrecognized) (email|user ?name|password|credentials|login)|"
                          r"(email|account|user) (not found|does not exist)|no account", re.I)
# what the page says after a "failed sign-in" that wasn't one (texts from the Needs Me queue)
ACCOUNT_EXISTS_RX = re.compile(r"already (been )?(associated|registered|in use|taken|exists?)\b", re.I)
# the same, as a stored Needs Me reason (never a form question that happens to contain those words)
ACCOUNT_EXISTS_REASON = re.compile(r"^An account or application already exists|^Could not sign in\b.*" + ACCOUNT_EXISTS_RX.pattern, re.I | re.S)
NOT_SIGN_IN_RX = re.compile(r"drag and drop|browse your files|drop (your )?files?|upload (a|your) (file|resume|résumé|cv)|"
                            r"complete all required fields|require a valid input|some errors, please correct|signed in successfully", re.I)
LOCKED_RX = re.compile(r"account (is |has been )?locked|too many (failed )?attempts", re.I)


def need_password(email: str) -> str:
    pw = portal_password(email)
    if not pw:
        raise Blocked("This portal needs an account, but no portal password is stored in the Keychain yet — "
                      "see README 'One-time setup' (security add-generic-password …)")
    return pw


def _names() -> tuple[str, str]:
    try:
        import json
        from config import PROFILE_PATH
        per = json.loads(PROFILE_PATH.read_text())["personal"]
        return per["first_name"], per["last_name"]
    except Exception:
        return "", ""


async def _fill_email(target, email, register: bool = False):
    """Fill EVERY email box, incl. 'Retype / Confirm Email' (SuccessFactors says “Invalid email” otherwise).
    Boxes are typed top-to-bottom with real keystrokes + Tab: portals validate 'Retype Email' on blur against the
    main box, so the main box must already hold the address. Values are trimmed and re-checked."""
    TEXTISH = ":not([type=checkbox]):not([type=radio]):not([type=hidden]):not([type=button]):not([type=submit])"
    sels = ["input[type=email]:visible", f"input[name*=email i]{TEXTISH}:visible", f"input[id*=email i]{TEXTISH}:visible",
            f"input[aria-label*=email i]{TEXTISH}:visible"]
    # on a registration form the e-mail box is often a plain 'username' box (SuccessFactors: fbclc_userName)
    user_sels = ["input[autocomplete=username]:visible", f"input[name*=user i]{TEXTISH}:visible",
                 f"input[id*=login i]{TEXTISH}:visible"]
    boxes: dict[str, tuple[float, object]] = {}
    for sel in sels + (user_sels if register else []):
        loc = target.locator(sel)
        for i in range(await loc.count()):
            box = loc.nth(i)
            key = await box.evaluate("e => e.id || e.name || e.outerHTML.slice(0, 120)")
            if key not in boxes:
                bb = await box.bounding_box()
                boxes[key] = ((bb or {}).get("y", 0), box)
    if not boxes and not register:
        for sel in user_sels:
            loc = target.locator(sel)
            if await loc.count():
                boxes["user"] = (0, loc.first)
                break
    for _, box in sorted(boxes.values(), key=lambda yb: yb[0]):
        if (await box.input_value()).strip().lower() != email.lower():
            await box.fill("")
            await box.press_sequentially(email, delay=15)
        await box.press("Tab")
    return bool(boxes)


TERMS_LINK_RX = re.compile(r"(read and )?accept .{0,30}(privacy|terms)|privacy acknowledg|data privacy (consent|statement)", re.I)
ACK_BTN_RX = re.compile(r"^\s*(emphasized\s+)?(acknowledge|accept|i accept|agree|i agree)\s*$", re.I)


async def _accept_terms_link(target, log: list):
    """Required 'Terms of Use: Read and accept the data privacy acknowledgment statement' (SuccessFactors): a link that
    opens the statement in a dialog -> click Acknowledge / Accept (never Decline). Same consent the bot already gives
    by ticking required terms/privacy checkboxes."""
    link = target.locator("a#dataPrivacyId:visible")          # SuccessFactors' fixed id, whatever the wording
    if not await link.count():
        link = target.locator("a:visible", has_text=TERMS_LINK_RX)
    if not await link.count():
        return
    await link.first.click()
    await target.wait_for_timeout(2500)
    btn = target.get_by_role("button", name=ACK_BTN_RX)
    for i in range(await btn.count()):
        if await btn.nth(i).is_visible():
            await btn.nth(i).click()
            await target.wait_for_timeout(1500)
            log.append("auth  accepted the required data-privacy statement")
            return


async def _fill_country(target):
    """Required 'Country/Region of Residence' on registration forms -> United States."""
    for sel in await target.locator("select:visible").all():
        meta = " ".join([await sel.get_attribute(a) or "" for a in ("name", "id", "aria-label")])
        lab = await sel.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : '')")
        if not re.search(r"country", f"{meta} {lab}", re.I):
            continue
        opts = await sel.evaluate("e => [...e.options].map(o => o.text.trim())")
        pick = next((o for o in opts if re.fullmatch(r"United States( of America)?( \(US\))?|USA|US", o, re.I)), None)
        if pick and not re.search(r"united states|^usa?$", (await sel.evaluate("e => e.options[e.selectedIndex]?.text || ''")), re.I):
            await sel.select_option(label=pick)


async def _fill_names(target):
    """Registration forms often require first / last name next to email + password."""
    first, last = _names()
    for rx, val in ((r"first ?name|given ?name|fname", first), (r"last ?name|sur ?name|family ?name|lname", last)):
        if not val:
            continue
        for box in await target.locator("input[type=text]:visible, input:not([type]):visible").all():
            attrs = " ".join([await box.get_attribute(a) or "" for a in ("name", "id", "aria-label", "placeholder")])
            lab = await box.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : '')")
            if re.search(rx, f"{attrs} {lab}", re.I) and not (await box.input_value()).strip():
                await box.fill(val)
                break

SIGNIN_FAILED: set[str] = set()      # sites whose sign-in failed 3 times in this run (one applier process)
ACCOUNT_EXISTS: dict[str, str] = {}  # sites that said "account already exists" in this run -> the reason, for its other jobs


def give_up_reason(site: str, said: str) -> str:
    """Why the password form was given up on: a real sign-in failure, an account you already have, or not a login problem at all."""
    where, quote = site or "this site", f" (page says: “{said}”)" if said else ""
    if ACCOUNT_EXISTS_RX.search(said):
        return f"An account or application already exists on {where} for your email — log in there yourself and finish it{quote}"
    if NOT_SIGN_IN_RX.search(said):
        return f"Application form on {where} was not accepted (it also has a password box, but this is not a login problem) — finish it manually{quote}"
    return f"Could not sign in / create a portal account after 3 tries — apply manually{quote}"


async def _page_error(target) -> str:
    """The error the page shows after a failed sign-in, if it marks one up."""
    try:
        for t in await target.locator("[role=alert]:visible, [class*='error' i]:visible, [class*='toast' i]:visible").all_inner_texts():
            if t.strip():
                return re.sub(r"\s+", " ", t).strip()[:120]
    except Exception:
        pass
    return ""


async def password_auth(target, email: str, state: dict, log: list) -> bool:
    """Handle a visible password form. Returns True if it acted (caller re-evaluates the page)."""
    pws = target.locator("input[type=password]:visible")
    n = await pws.count()
    if not n:
        return False
    handoff.refuse_typing(target)
    body = (await target.inner_text("body"))[:5000]
    if LOCKED_RX.search(body):
        raise Blocked("Portal account is locked (too many attempts) — sign in manually")
    if VERIFY_RX.search(body) and n == 0:
        raise Blocked(f"Portal sent a verification email to {email} — click the link, then re-run this job")
    tries = state.setdefault("auth_tries", 0)
    site = (urlsplit(getattr(target, "url", "") or "").hostname or "").lower()
    if tries >= 3:
        said = await _page_error(target)
        if not (ACCOUNT_EXISTS_RX.search(said) or NOT_SIGN_IN_RX.search(said)) and (m := BAD_LOGIN_RX.search(body)):
            said = m.group(0)
        why = give_up_reason(site, said)
        if site and why.startswith("Could not sign in"):
            SIGNIN_FAILED.add(site)
        elif site and ACCOUNT_EXISTS_RX.search(said):
            ACCOUNT_EXISTS[site] = why
        raise Blocked(why)
    if site in ACCOUNT_EXISTS:
        raise Blocked(ACCOUNT_EXISTS[site])
    if site in SIGNIN_FAILED:
        raise Blocked(f"Sign-in to {site} already failed 3 times in this run — not tried again, so the account doesn't get "
                      "locked. Check that you have an account there with Hiko's portal password, then re-run")
    state["auth_tries"] = tries + 1
    pw = need_password(email)

    if n == 1 and BAD_LOGIN_RX.search(body) and not state.get("tried_register"):
        link = target.get_by_role("link", name=re.compile(r"create (an )?account|register|sign ?up|new user", re.I))
        if not await link.count():
            link = target.get_by_role("button", name=re.compile(r"create (an )?account|register|sign ?up|new user", re.I))
        if await link.count():
            state["tried_register"] = True
            log.append("auth  sign-in failed; opening 'Create account'")
            href = await link.first.get_attribute("href") or ""
            await link.first.click()
            # the register form renders a moment later (often in place): wait for its 2nd password box,
            # otherwise the next pass sees the old sign-in form and just signs in again
            async def register_form(secs: int) -> bool:
                for _ in range(secs * 2):
                    await target.wait_for_timeout(500)
                    if await target.locator("input[type=password]:visible").count() >= 2:
                        return True
                return False
            if not await register_form(8) and href and not href.lower().startswith(("javascript", "#")):
                # SuccessFactors: after a failed sign-in the link's click handler does nothing -> open its URL
                from urllib.parse import urljoin
                await target.goto(urljoin(target.url, href), wait_until="domcontentloaded")
                log.append("auth  'Create account' click did nothing; opened its link directly")
                await register_form(8)
            state["auth_tries"] = tries   # opening the form is not a sign-in attempt
            return True
        raise Blocked(f"Portal sign-in failed (“{BAD_LOGIN_RX.search(body).group(0)}”) — apply manually")

    await _fill_email(target, email, register=n > 1)
    if n > 1:
        await _fill_names(target)
        await _fill_country(target)
    for i in range(n):
        await pws.nth(i).fill(pw)
    for cb in await target.locator("input[type=checkbox]:visible").all():
        lab = (await cb.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : e.closest('label,div')?.innerText) || ''"))
        if re.search(r"agree|accept|terms|privacy|consent", lab, re.I) and not re.search(r"market|newsletter|sms|text", lab, re.I):
            await cb.check(force=True)
    if n > 1:
        await _accept_terms_link(target, log)
    btn = target.get_by_role("button", name=re.compile(
        r"^\s*(sign ?in|log ?in|login|continue|next|submit|create (an )?account|register|sign ?up)\s*$", re.I))
    if not await btn.count():
        btn = target.locator("input[type=submit]:visible, button[type=submit]:visible")
    if not await btn.count():
        raise Blocked("Found a password form but no sign-in button — apply manually")
    where = urlsplit(getattr(target, "url", "") or "").path[:40]
    log.append(f"auth  {'registering' if n > 1 else 'signing in'} with {email} (password from Keychain; {n} password box(es), {where})")
    from ats import email_verify
    email_verify.mark_requested(getattr(target, "page", target).context)
    await landing.dismiss_overlays(target, log)
    await landing.click_uncovered(target, btn.first, log)
    await target.wait_for_timeout(3500)
    after = (await target.inner_text("body"))[:5000]
    if VERIFY_RX.search(after):
        log.append("auth  portal sent a verification email/code — reading it from Gmail")
    return True   # the wizard loop fetches the code / link from Gmail on the next pass

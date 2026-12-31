"""Multi-page application engine for everything that isn't a one-page Greenhouse / Lever / Ashby form:
Workday, iCIMS and unknown company career portals.

Per step:  blockers (bot-check / CAPTCHA / closed)  ->  login wall (Google SSO, site account, email gate)
           ->  fill visible fields with the label matcher  ->  click Next / Save and Continue
until the page shows a final Submit button. Dry-run stops there (screenshot). Live submits only when the
site type is approved (see approvals.py); otherwise it stops the same way and says it is awaiting approval.

Anything the bot can't answer truthfully -> Blocked -> NEEDS_YOU with the reason.
"""
import re
from pathlib import Path
from urllib.parse import urlsplit

import handoff
from ats import captcha, email_verify, icims, landing, oracle, workday
from ats.accounts import password_auth
from ats.core import CONFIRM_RX, Blocked, fill_form, hard_blockers, scan
from ats.google_sso import SSO_DOWN_KEY, find_google_button, google_sign_in, idp_host, sso_expired_message
from config import WIZARD_MAX_STEPS

SINGLE_PAGE_ATS = re.compile(r"greenhouse\.io|jobs\.lever\.co|ashbyhq\.com")
NEXT_RX = re.compile(r"^\s*(next|continue|save (and|&) continue|save and next|proceed|next step|(continue|go) to (the )?next step|"
                     r"review( application)?|create (my |an )?account|register|sign ?up|save( profile| and proceed)?|"
                     r"continue (to|with) application|start)\s*(›|>|→)?\s*$", re.I)
APPLICATION_FIELD_RX = re.compile(r"\b(first|last|full|legal|given|family) ?name\b|^name$|e-?mail|phone|resume|résumé|\bcv\b|"
                                  r"address|education|school|sponsor|authori[sz]", re.I)
SUBMIT_RX = re.compile(r"^\s*(submit( (my |your )?application)?|send( my)? application|finish|complete( application)?|"
                       r"apply|apply now|submit and apply)\s*$", re.I)
KEEP_SESSION_RX = re.compile(r"^\s*(continue working|stay (signed|logged) in|keep (me )?(signed|logged) in|extend (my )?session|continue session)\s*$", re.I)
START_RX = re.compile(r"^\s*(apply\b.{0,70}|i'?m interested|start (your |my )?application|begin application|apply manually)\s*$", re.I)
CLOSED_RX = re.compile(r"no longer (accepting|available|open)|position (has been )?(filled|closed)|job (is )?(closed|expired|not found)|"
                       r"this (job|posting|requisition) (is|has been) (closed|removed)|page (you are looking for )?(can.?t|cannot|could not) be found|"
                       r"(page|job|posting|position) you.{0,3}re? (are )?looking for (doesn.?t|does not|no longer) exists?|"      # Workday
                       r"opportunity is (currently not|not currently|not|no longer) available",                                               # UKG
                       re.I)
MFA_RX = re.compile(r"multi-?factor|two-?factor|2-?step verification|verification method|authenticator app|"
                    r"one-time (access )?(pass)?code|security verify app", re.I)
LOGIN_TEXT_RX = re.compile(r"\b(sign ?in|log ?in|create (an )?account|register)\b", re.I)


class Handover(Exception):
    """The portal redirected to a one-page ATS (Greenhouse/Lever/Ashby): finish there."""
    def __init__(self, url):
        super().__init__(url)
        self.url = url


def site_key(ats: str, url: str) -> str:
    return ats if ats not in ("unknown", "generic") else "site:" + urlsplit(url).netloc.removeprefix("www.")


async def settle(page, ms=1500):
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15_000)
        await page.wait_for_load_state("networkidle", timeout=8_000)
    except Exception:
        pass
    await page.wait_for_timeout(ms)


# SmartRecruiters' <spl-button> keeps its <button> in a shadow root and its label ("Next") in the light DOM via a <slot>.
# A click on that inner <button> is ignored by the page; a click on the slotted label goes through (seen on
# jobs.smartrecruiters.com oneclick-ui, Dec 2026). Other portals' buttons are returned unchanged.
SLOTTED_LABEL_HOSTS = ("SPL-BUTTON",)


async def _slotted_label(target, el, rx):
    host = await el.evaluate("e => { const h = e.getRootNode().host; return h ? h.tagName : ''; }")
    if host not in SLOTTED_LABEL_HOSTS:
        return None
    labels = target.locator(host.lower()).filter(has_text=rx).locator("xpath=./*[normalize-space()]")
    for i in range(min(await labels.count(), 6)):
        lab = labels.nth(i)
        if rx.search((await lab.inner_text()).strip()) and await lab.is_visible():
            return lab
    return None


async def _visible_button(target, rx):
    for role in ("button", "link"):
        loc = target.get_by_role(role, name=rx)
        n = await loc.count()
        for i in range(min(n, 6)):
            el = loc.nth(i)
            try:
                if await el.is_visible() and await el.is_enabled():
                    return await _slotted_label(target, el, rx) or el
            except Exception:
                continue
    loc = target.locator("input[type=submit]:visible, input[type=button]:visible")
    for i in range(min(await loc.count(), 6)):
        if rx.search(await loc.nth(i).get_attribute("value") or ""):
            return loc.nth(i)
    # design-system web components whose inner <button> has no accessible name (UKG ukg-button, ADP sdf-button)
    loc = target.locator(CUSTOM_BUTTONS)
    for i in range(min(await loc.count(), 20)):
        el = loc.nth(i)
        try:
            txt = ((await el.inner_text()) or await el.get_attribute("aria-label") or "").strip()
            if txt and rx.search(txt) and await el.is_visible():
                return el
        except Exception:
            continue
    return None


CUSTOM_BUTTONS = "ukg-button, sdf-button, [role=button]:not(button):not(a)"
CUSTOM_CHECKBOXES = "ukg-checkbox, sdf-checkbox, [role=checkbox]:not(input)"
CONSENT_TICK_RX = re.compile(r"privacy (policy|notice|statement)|terms (and|&) conditions|terms of (use|service)|"
                             r"i(?: have|'ve) read and (agree|accept)|data protection|personal data", re.I)
# custom checkbox state: `checked` may be a boolean property, an aria attribute, or a string attribute ("false" = unchecked)
CUSTOM_CHECKED_JS = """e => (typeof e.checked === 'boolean' ? e.checked : false) || e.getAttribute('aria-checked') === 'true'
    || (e.hasAttribute('checked') && !['false', '0'].includes(String(e.getAttribute('checked')).toLowerCase()))
    || !!(e.shadowRoot && e.shadowRoot.querySelector('input:checked, [aria-checked=true]'))"""
CONSENT_SKIP_RX = re.compile(r"marketing|newsletter|\bsms\b|text message|\bai\b|score my|future (jobs|opportunities)|"
                             r"talent (community|pool)|arbitration|cookie", re.I)


async def tick_custom_consents(target, log) -> bool:
    """Tick privacy-policy / terms consent boxes built as web components (the form scanner only sees real inputs)."""
    ticked = False
    loc = target.locator(CUSTOM_CHECKBOXES)
    for i in range(min(await loc.count(), 12)):
        el = loc.nth(i)
        try:
            if not await el.is_visible():
                continue
            text = await el.evaluate("""e => { let t = (e.innerText || e.getAttribute('aria-label') || '').trim();
                for (let a = e.parentElement, i = 0; (!t || t.length < 15) && a && i < 3; i++, a = a.parentElement) t = (a.innerText || '').trim();
                return t.slice(0, 300); }""")
            checked = await el.evaluate(CUSTOM_CHECKED_JS)
            if checked or not CONSENT_TICK_RX.search(text) or CONSENT_SKIP_RX.search(text):
                continue
            await el.click()
            await target.wait_for_timeout(300)
            if not await el.evaluate(CUSTOM_CHECKED_JS):
                icon = el.locator("ukg-checkbox-icon, [class*=icon i], [role=checkbox]").first
                if await icon.count():
                    await icon.click()
                    await target.wait_for_timeout(300)
            if not await el.evaluate(CUSTOM_CHECKED_JS):
                log.append(f"warn  [consent] could not tick “{text[:60]}”")
                continue
            log.append(f"fill  [consent] {text[:70]} -> ticked")
            ticked = True
        except Exception:
            continue
    return ticked


async def _unstick_consents(target, log) -> bool:
    """A page that won't advance often has an unticked policy-acceptance box the form treats as required without saying
    so in markup (ADP: "I've read and accept the Employer Privacy Policy"; UKG: visually hidden input behind a styled box).
    Tick only privacy/terms acceptance boxes — never marketing, SMS, AI scoring, arbitration or talent-pool opt-ins."""
    boxes = target.locator("input[type=checkbox]")
    ticked = False
    for i in range(min(await boxes.count(), 20)):
        el = boxes.nth(i)
        try:
            if await el.is_checked():
                continue
            text = await el.evaluate("""e => { let t = (e.labels && e.labels[0] && e.labels[0].innerText) || '';
                for (let a = e.parentElement, i = 0; t.trim().length < 15 && a && i < 3; i++, a = a.parentElement) t = a.innerText || '';
                return t.trim().slice(0, 300); }""")
            if not CONSENT_TICK_RX.search(text) or CONSENT_SKIP_RX.search(text):
                continue
            if await el.is_visible():
                try:
                    await el.check(timeout=3000)
                except Exception:
                    await el.click(force=True)
            else:      # styled checkbox: the real input is hidden, its label / wrapper takes the click
                await el.evaluate("e => ((e.labels && e.labels[0]) || e.closest('label') || e.parentElement).click()")
            await target.wait_for_timeout(500)
            if not await el.is_checked():
                continue
            log.append(f"fill  [consent] {text[:70]} -> ticked (page would not advance)")
            ticked = True
            # ticking can open the policy text in a pop-up that must be accepted (ADP: Disagree / Agree)
            await target.wait_for_timeout(1200)
            agree = target.get_by_role("button", name=re.compile(r"^\s*(i )?(agree|accept)\s*$", re.I))
            for j in range(await agree.count()):
                if await agree.nth(j).is_visible():
                    await agree.nth(j).click()
                    await target.wait_for_timeout(800)
                    log.append("fill  [consent] policy pop-up -> “Agree”")
                    break
        except Exception:
            continue
    return ticked

async def _accept_policy_popup(target, log) -> bool:
    """An open privacy-policy pop-up with Agree / Disagree (ADP) blocks Continue until accepted."""
    if not await target.get_by_role("button", name=re.compile(r"^\s*(disagree|decline|do not agree)\s*$", re.I)).count():
        return False
    agree = target.get_by_role("button", name=re.compile(r"^\s*(i )?(agree|accept)\s*$", re.I))
    for j in range(await agree.count()):
        if await agree.nth(j).is_visible():
            await agree.nth(j).click()
            await target.wait_for_timeout(1000)
            log.append("fill  [consent] policy pop-up -> “Agree”")
            return True
    return False


async def _click(ctx, page, el, log, what):
    """Click; follow a new tab if one opens. Returns the page to continue on."""
    before = list(ctx.pages)
    try:
        try:
            async with ctx.expect_page(timeout=4_000) as info:
                await el.click()
            newp = await info.value
        except Exception:
            newp = await landing.late_new_tab(ctx, before, wait_s=0.5)    # tab opened after a splash / redirect
            if not newp:
                raise
        await settle(newp)
        log.append(f"nav   {what} (opened new tab {urlsplit(newp.url).netloc})")
        if not page.is_closed():
            await page.close()
        return newp
    except Exception:
        log.append(f"nav   {what}")
        await settle(page)
        return page


async def _sf_upload_resume(target, log, path=None):
    """SuccessFactors 'My Documents': the required Resume is a tile ('Upload a Resume') whose ⊕ opens a
    'Select a source' dialog (Upload from Device / Dropbox / Google). Use the device file input; never the cloud ones."""
    from config import RESUME_PATH
    path = Path(path or RESUME_PATH)
    for comp in await target.locator(".attachmentComponentInput:visible").all():
        label = await comp.evaluate("""e => { const f = e.closest('.RCMFormField, .rcmFormElement');
            const l = f && f.querySelector('label'); return l ? l.innerText : ''; }""")
        if not re.search(r"^\W*(resume|résumé|cv)\b", label.strip(), re.I):
            continue
        done = comp.locator("[id$='_attachDownloadLabel']:not(.displayNone)")
        if await done.count() and (await done.first.inner_text()).strip() and \
                not re.search(r"^\s*upload a", await done.first.inner_text(), re.I):
            log.append(f"keep  [file] SuccessFactors Resume = {(await done.first.inner_text()).strip()[:40]}")
            return
        await comp.locator("span.addAttachments").first.click()
        await target.wait_for_timeout(2000)
        dlg = target.locator("[role=dialog]:visible, .sfDialogBox:visible", has_text=re.compile(r"upload from device", re.I))
        inp = dlg.locator("input[type=file]") if await dlg.count() else target.locator("input[type=file]")
        if not await inp.count():
            raise Blocked("SuccessFactors résumé upload dialog had no device file input — upload the résumé manually")
        await inp.first.set_input_files(str(path))
        for _ in range(30):
            await target.wait_for_timeout(1000)
            if await comp.locator("[id$='_attachSuccess']:not(.displayNone), [id$='_attachDownloadLabel']:not(.displayNone)").count():
                log.append(f"fill  [file] SuccessFactors Resume -> uploaded {path.name} (upload verified: site shows it attached)")
                return
        raise Blocked("SuccessFactors résumé upload did not finish — upload it manually")


async def _start_once(state, btn, page, log) -> bool:
    """Click each Apply/Start button at most once per job (re-clicking reloads some portals in a loop)."""
    label = ((await btn.inner_text()) or (await btn.get_attribute("value")) or "apply").strip().lower()[:40]
    if re.match(r"^\s*(apply|submit)\b", label) and await _visible_button(page, re.compile(r"^\s*save( (as )?draft)?\s*$", re.I)):
        # 'Save' + 'Apply' side by side = an application form's draft/submit pair (SuccessFactors draft page):
        # that Apply SUBMITS the application, so it is never clicked as a start button
        raise Blocked(f"Reached the application's final “{label[:20]}” button on {urlsplit(page.url).netloc} "
                      "before filling the form — not clicking it")
    seen = state.setdefault("start_clicked", set())
    if label not in seen:
        seen.add(label)
        return True
    log.append(f"      “{label}” was already clicked — waiting for the form instead of clicking again")
    if await landing.wait_for_form(page, 12):
        return False
    raise Blocked(f"Clicked “{label}” but the application form never appeared on {urlsplit(page.url).netloc} — apply manually")


async def _page_errors(target) -> list[str]:
    sel = ("[data-automation-id='errorMessage']:visible, [data-automation-id='inputAlert']:visible, [role=alert]:visible, "
           ".error:visible, .errorMessage:visible, .field-error:visible, [class*='error-message']:visible, [aria-invalid=true]:visible")
    try:
        texts = await target.locator(sel).all_inner_texts()
    except Exception:
        return []
    return [t.strip()[:140] for t in texts if t.strip()][:4]


async def _heading(target) -> str:
    """First visible heading (or page title), for blocker messages."""
    try:
        return (await target.evaluate("() => ([...document.querySelectorAll('h1,h2,h3')].find(e => e.offsetParent)"
                                      "?.innerText || document.title || '').trim().slice(0, 80)")) or "untitled"
    except Exception:
        return "untitled"


async def _fingerprint(target) -> str:
    """URL + visible headings + the identity of the visible form controls (not their values): a single-page app that
    reveals new fields after Continue (ADP: email -> phone -> ...) is progress, not a stuck page."""
    try:
        return await target.evaluate("""() => location.href + '|' + [...document.querySelectorAll('h1,h2,h3,legend')]
            .filter(e => e.offsetParent).map(e => e.innerText).join('|').slice(0, 400) + '|' +
            [...document.querySelectorAll('input:not([type=hidden]), select, textarea')].filter(e => e.offsetParent)
              .map(e => (e.type || e.tagName) + ':' + (e.name || e.id || e.getAttribute('aria-label') || '')).join(',').slice(0, 1500)""")
    except Exception:
        return ""


async def _stuck_details(page, target, nxt, job: dict) -> str:
    """Why didn't Next advance? Visible errors, invalid / empty required inputs, unticked required boxes, disabled button.
    Also saves logs/screenshots/job<ID>_stuck.png."""
    bits = []
    try:
        info = await target.evaluate("""() => {
            const vis = e => !!(e.offsetParent || e.getClientRects().length);
            const lab = e => (e.labels && e.labels[0] && e.labels[0].innerText) || e.getAttribute('aria-label') ||
                             e.placeholder || e.name || e.id || e.type;
            const ctl = [...document.querySelectorAll('input:not([type=hidden]), select, textarea')].filter(vis);
            const invalid = ctl.filter(e => e.matches(':invalid') || e.getAttribute('aria-invalid') === 'true').map(lab);
            const unticked = ctl.filter(e => ['checkbox', 'radio'].includes(e.type) && !e.checked &&
                                         (e.required || e.getAttribute('aria-required') === 'true')).map(lab);
            const alerts = [...document.querySelectorAll('[role=alert], [aria-live=assertive], [class*=error i], [class*=invalid i]')]
                .filter(vis).map(e => e.innerText.trim()).filter(t => t && t.length < 200);
            return {invalid: [...new Set(invalid)].slice(0, 4), unticked: [...new Set(unticked)].slice(0, 3),
                    alerts: [...new Set(alerts)].slice(0, 3)};
        }""")
        if info["alerts"]:
            bits.append("page says: " + " | ".join(a[:100] for a in info["alerts"]))
        if info["invalid"]:
            bits.append("invalid: " + ", ".join(x[:50] for x in info["invalid"]))
        if info["unticked"]:
            bits.append("unticked required: " + ", ".join(x[:50] for x in info["unticked"]))
    except Exception:
        pass
    try:
        ctl = await target.evaluate("""() => {
            const out = [];
            const walk = (root, depth) => {
                for (const e of root.querySelectorAll('input[type=checkbox], [role=checkbox], ukg-checkbox, sdf-checkbox, [class*=checkbox i]')) {
                    if (out.length > 8) return;
                    const r = e.getBoundingClientRect();
                    out.push(`${e.tagName.toLowerCase()}${e.type ? '[' + e.type + ']' : ''}${depth ? '@shadow' : ''}` +
                             ` vis=${r.width > 0 && r.height > 0} chk=${e.checked ?? e.getAttribute('aria-checked')}` +
                             ` "${((e.innerText || e.getAttribute('aria-label') || (e.parentElement && e.parentElement.innerText) || '').trim()).slice(0, 50)}"`);
                }
                for (const h of root.querySelectorAll('*')) if (h.shadowRoot && depth < 3) walk(h.shadowRoot, depth + 1);
            };
            walk(document, 0);
            return out;
        }""")
        if ctl:
            bits.append("checkboxes: " + " ; ".join(ctl))
    except Exception:
        pass
    try:
        if nxt is not None and not await nxt.is_enabled():
            bits.append("Next button is disabled")
    except Exception:
        pass
    try:
        from config import SCREENSHOT_DIR
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(SCREENSHOT_DIR / f"job{job.get('id', 'x')}_stuck.png"), full_page=True)
    except Exception:
        pass
    return ("; ".join(bits) or "no visible error") + f" (heading “{await _heading(target)}”)"


async def run(ctx, page, job: dict, profile: dict, ats: str, log: list, resume: bool = False):
    """_run; in a hand-off (handoff.py) a sign-in / bot-check wall waits for you, then the application goes on."""
    while True:
        try:
            return await _run(ctx, page, job, profile, ats, log, resume)
        except Blocked as b:
            page, resume = await handoff.clear_wall(ctx, page, b, log)      # raises `b` again in every ordinary run


async def _is_application(target) -> bool:
    """The application form itself: not a login, an "enter your e-mail" gate or a search page (their CAPTCHA comes first)."""
    if await target.locator("input[type=password]:visible").count():
        return False
    fields = await scan(target)
    return len(fields) >= 3 and any(f["kind"] == "file" or re.search(r"\b(first|last|full|legal|given|family) ?name\b|^name\b|resume|résumé", f["label"], re.I)
                                    for f in fields)


async def _run(ctx, page, job: dict, profile: dict, ats: str, log: list, resume: bool = False):
    """Drive the portal up to (not including) the final Submit click.
    resume=True continues on the current page (after a Submit that led to more form pages).
    Returns (page, target, submit_locator). Raises Blocked / Handover."""
    email = profile["personal"]["email"]
    adapter = {"workday": workday, "icims": icims, "oracle": oracle}.get(ats)
    if not resume:
        state = ctx.__dict__["_bot_auth_state"] = {}  # per-job sign-in attempt counters
        await handoff.goto(page, job["apply_url"])
        await landing.first_load(page, settle(page, 2500))
        if adapter:
            page = await adapter.start(ctx, page, log)
        else:  # Eightfold, Avature, company sites: cookies -> one Apply click -> wait for the form
            page = await landing.open_application(ctx, page, ats, log)
    else:
        state = ctx.__dict__.setdefault("_bot_auth_state", {})
        if handoff.session(ctx):
            adapter = state.get("adapter", adapter)      # still on the portal it was handed to: don't press Apply again

    last_fp, stuck = None, 0
    for step in range(1, WIZARD_MAX_STEPS + 1):
        ctx.__dict__["_bot_page"], state["adapter"] = page, adapter
        if SINGLE_PAGE_ATS.search(urlsplit(page.url).netloc):
            raise Handover(page.url)
        if idp_host(page.url):      # identity-provider login page (OneLogin/Okta…): a password wall, never an application step
            if any("Continue with Google" in l for l in log):          # reached through Google SSO: the school session expired
                ctx.__dict__[SSO_DOWN_KEY] = sso_expired_message(idp_host(page.url))
                raise Blocked(ctx.__dict__[SSO_DOWN_KEY])
            raise Blocked(f"Sign-in page of an identity provider ({idp_host(page.url)}) — not an application form; apply manually")
        host_adapter = workday if "myworkday" in page.url else icims if "icims.com" in page.url else \
            oracle if "oraclecloud.com" in page.url else None
        if host_adapter and host_adapter is not adapter:      # e.g. Eightfold 'Apply Now' -> Workday tab
            log.append(f"nav   portal handed off to {host_adapter.__name__.split('.')[-1]} ({urlsplit(page.url).netloc})")
            adapter = host_adapter
            page = await adapter.start(ctx, page, log)
            continue
        for fr in page.frames[1:]:  # company page embedding a Greenhouse / Lever / Ashby form
            if re.search(r"greenhouse\.io/embed/job_app|jobs\.lever\.co/[^/]+/[0-9a-f-]{36}|jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{36}", fr.url):
                raise Handover(fr.url)
        # CAPTCHA -> Needs Me at once. Hand-off: an "I'm not a robot" box on the application form waits until the form is filled
        fill_first = handoff.session(ctx) is not None and await _is_application(await (adapter.form_target(page) if adapter else icims.form_target(page)))
        await captcha.assist(page, log, kinds=("challenge",) if fill_first else ("challenge", "checkbox"), where=f"step {step}")
        target = await (adapter.form_target(page) if adapter else icims.form_target(page))
        body = (await target.inner_text("body"))[:6000]
        hb = await hard_blockers(target, allow_login=True)
        if hb:
            raise Blocked(f"{hb} (step {step}, {urlsplit(page.url).netloc})")
        m = re.search(r"too many (failed )?attempts|maximum number of attempts[^.]*\.?( try again in [^.]+)?", body, re.I)
        if m:
            raise Blocked(f"{urlsplit(page.url).netloc} says “{m.group(0).strip()[:90]}” — re-run this job later")
        # "we emailed you a code / link" -> read it from Gmail (ats/email_verify.py) and finish the step
        if await email_verify.handle(ctx, page, target, job, email, log):
            await settle(page)
            continue
        if MFA_RX.search(body[:1500]) and not await target.locator("input[type=email]:visible").count():
            raise Blocked(f"{urlsplit(page.url).netloc} requires multi-factor authentication (authenticator app / one-time code) — "
                          "set it up once manually, then re-run this job")
        if CLOSED_RX.search(body) and not await target.locator("input:visible, select:visible, textarea:visible").count():
            raise Blocked("Posting appears closed")

        # ---- login walls
        if adapter and await adapter.handle_auth(ctx, page, target, profile, log):
            continue
        if await icims.email_gate(target, email, log):
            await captcha.assist(page, log, where="email gate")
            await settle(page)
            continue
        if await find_google_button(target) and LOGIN_TEXT_RX.search(body):
            if not ctx.__dict__.get(SSO_DOWN_KEY):
                await google_sign_in(ctx, page, email, log)
                await settle(page)
                continue
            # school SSO already failed this run: try the site's own e-mail/password account instead of Google
            log.append("auth  skipping Google sign-in (school SSO session expired earlier this run)")
            if await password_auth(target, email, state, log):
                await settle(page)
                continue
            raise Blocked(ctx.__dict__[SSO_DOWN_KEY])
        if await password_auth(target, email, state, log):
            await settle(page)
            continue

        # ---- fill this page
        if re.search(r"successfactors\.(com|eu)|sapsf\.(com|eu)", page.url):
            exp = target.locator("a:visible, button:visible, [role=button]:visible, span:visible",
                                 has_text=re.compile(r"^\s*expand all sections\s*$", re.I))
            if await exp.count() and await exp.first.is_visible() and not state.get(f"sf_expanded_{step}"):
                state[f"sf_expanded_{step}"] = True
                await exp.first.click()
                await target.wait_for_timeout(1500)
                log.append("nav   SuccessFactors: expanded all form sections")
            await _sf_upload_resume(target, log, (profile.get("_job") or {}).get("resume_path"))
        # an idle-session warning ("Your session is about to expire": End Session / Continue Working) hides the form
        keep = await _visible_button(target, KEEP_SESSION_RX)
        if keep:
            await keep.click()
            await target.wait_for_timeout(1500)
            log.append("nav   dismissed a session-timeout warning (“Continue Working”)")
        fields = await scan(target)
        for i in range(10):       # SPA portals (Workday, Oracle) draw the form a few seconds after the page loads
            if fields:
                break
            has_next = await (adapter.next_button(target) if adapter and hasattr(adapter, "next_button") else _visible_button(target, NEXT_RX))
            shell = re.search(r"application form|fields marked with an asterisk|required fields? (are|is) marked",
                              (await target.inner_text("body"))[:1500], re.I)
            if not shell and (not has_next or i >= 4):
                break
            await target.wait_for_timeout(1500)
            fields = await scan(target)
        if fields and not any(APPLICATION_FIELD_RX.search(f["label"]) for f in fields):
            start = await _visible_button(target, START_RX)
            if start and await _start_once(state, start, page, log):  # a job/search page, not the application
                page = await landing.click_apply(ctx, page, start, log)
                continue
        if adapter and hasattr(adapter, "before_fill"):
            if await adapter.before_fill(target, profile, log):
                fields = await scan(target)
        if fields:
            log.append(f"---- step {step}: {len(fields)} field(s) on {urlsplit(page.url).netloc}")
            await fill_form(target, profile, log, allow_empty=True)
            # some portals reveal the rest of the form only after the résumé upload / first answers
            await target.wait_for_timeout(2500)
            later = await scan(target)
            if {f["label"] for f in later} - {f["label"] for f in fields} and state.get(f"refill_{step}", 0) < 3:
                state[f"refill_{step}"] = state.get(f"refill_{step}", 0) + 1
                log.append(f"      more fields appeared on step {step}; filling them")
                continue

        await tick_custom_consents(target, log)
        if adapter is oracle and await target.locator(oracle.LOADING).count():
            # last check before Next / Submit: a required dropdown that is still a loading skeleton was never filled
            raise Blocked(f"Oracle form fields still loading at Submit time ({', '.join(await oracle.loading_labels(target))}) — "
                          "re-run this job later")
        if not fields and await _visible_button(target, re.compile(r"^\s*(take|start|begin) (the )?(online )?assessment", re.I)):
            raise Blocked("Requires an online assessment (“Take Assessment”) — take it yourself, then finish the application")
        nxt = await (adapter.next_button(target) if adapter and hasattr(adapter, "next_button") else _visible_button(target, NEXT_RX))
        submit = await (adapter.submit_button(target) if adapter and hasattr(adapter, "submit_button") else _visible_button(target, SUBMIT_RX))
        if fill_first and (nxt or not submit) and await captcha.assist(page, log, where=f"step {step}, form filled"):
            # solved: look at the page again (you may have pressed a button yourself). On the last page apply_one() waits, next to Submit
            await handoff.check_not_sent(target, log)
            continue
        if submit and nxt and re.search(r"ukg\.net|ultipro\.com", page.url) and \
                re.match(r"^\s*save (and|&) continue", (await nxt.inner_text()).strip(), re.I) and \
                re.match(r"^\s*submit\b", (await submit.inner_text()).strip(), re.I):
            nxt = None     # UKG's one-page application: "Save and continue" only saves a draft; Submit is the real step
        if nxt and re.search(r"successfactors\.(com|eu)|sapsf\.(com|eu)", page.url) and \
                re.match(r"^\s*save( (as )?draft)?\s*$", (await nxt.inner_text() or await nxt.get_attribute("value") or "").strip(), re.I):
            nxt = None     # SuccessFactors: "Save" stores a draft; the application's own "Apply"/"Submit" is the real step
            if not submit:
                raise Blocked("SuccessFactors application: found only “Save” (draft), no Apply/Submit button — finish it manually")
        if submit and not nxt and (fields or step > 1):
            in_dialog = await submit.evaluate("e => !!e.closest('[role=dialog], [aria-modal=true], .modal, [class*=modal i]')")
            applied_something = any(re.match(r"(fill|keep)  \[(file|text|textarea|combobox)\] .*(name|e-?mail|phone|resume|résumé|cv)", l, re.I)
                                    or "uploaded" in l for l in log)
            sub_label = ((await submit.inner_text()) or (await submit.get_attribute("value")) or "").strip()
            if not applied_something and re.match(r"^\s*apply\b", sub_label, re.I) and \
                    await _visible_button(target, re.compile(r"^\s*save( (as )?draft)?\s*$", re.I)):
                # 'Save' + 'Apply' side by side = an application form's draft/submit pair (SuccessFactors), not a
                # job page's start button: never click it without having filled the form
                raise Blocked(f"Reached the application's final “{sub_label[:20]}” button on {urlsplit(page.url).netloc} "
                              "without filling any fields — not clicking it")
            if not applied_something and re.match(r"^\s*apply\b", sub_label, re.I):
                # an 'Apply' button before any application input is a START button (job page), never the final Submit
                if await _start_once(state, submit, page, log):
                    page = await landing.click_apply(ctx, page, submit, log)
                continue
            if not applied_something and not in_dialog:
                raise Blocked(f"Reached a “{sub_label[:30]}” button on {urlsplit(page.url).netloc} without filling any "
                              "application fields — not treating it as the final Submit")
            if in_dialog and not applied_something:
                # pre-application pop-up (e.g. 'Please review before continuing: country of residence') — not the real Submit
                page = await _click(ctx, page, submit, log, f"step {step}: pre-application pop-up “{(await submit.inner_text()).strip()[:20]}”")
                continue
            heading = await target.evaluate("() => [...document.querySelectorAll('h1,h2,h3,[role=dialog] h1,[role=dialog] h2')]"
                                            ".filter(e => e.offsetParent).map(e => e.innerText).join(' | ').slice(0, 120)")
            if re.search(r"create (your )?(profile|account)|sign ?up|register|join", heading, re.I):
                log.append(f"note  final page is titled “{heading}” — the portal may ask more questions after this Submit")
            return page, target, submit
        if nxt:
            fp = await _fingerprint(target)
            label = (await nxt.inner_text()).strip() or (await nxt.get_attribute("value") or "").strip()
            page = await _click(ctx, page, nxt, log, f"step {step}: “{label[:30]}”")
            if await captcha.assist(page, log, where=f"after Next on step {step}"):
                await settle(page)
            target = await (adapter.form_target(page) if adapter else icims.form_target(page))
            errs = await _page_errors(target)
            if errs and await _fingerprint(target) == fp:
                raise Blocked(f"Form rejected step {step}: " + " | ".join(errs))
            new_fp = await _fingerprint(target)
            stuck = stuck + 1 if new_fp == last_fp == fp else 0
            last_fp = new_fp
            if stuck >= 1 and not state.get(f"agree_{step}") and await _accept_policy_popup(target, log):
                state[f"agree_{step}"] = True
                stuck = 0
                continue
            if stuck >= 1 and not state.get(f"unstick_{step}") and await _unstick_consents(target, log):
                state[f"unstick_{step}"] = True
                stuck = 0
                continue
            if stuck >= 2:
                why = await _stuck_details(page, target, nxt, job)
                log.append(f"stuck {why}")
                raise Blocked(f"Stuck on the same page after clicking Next (step {step}): {why[:300]}")
            continue
        start = await _visible_button(target, START_RX)
        if start and not fields and await _start_once(state, start, page, log):
            page = await landing.click_apply(ctx, page, start, log)
            continue
        if not fields:
            # login pages often render their SSO buttons late: wait a little, but at most twice per job
            # (keyed per job, not per step: a per-step key spun silently until WIZARD_MAX_STEPS on Amazon passport)
            if LOGIN_TEXT_RX.search(body) and state.get("login_waits", 0) < 2:
                state["login_waits"] = state.get("login_waits", 0) + 1
                await page.wait_for_timeout(3000)
                continue
            if LOGIN_TEXT_RX.search(body):
                raise Blocked(f"Unrecognized sign-in page on {urlsplit(page.url).netloc} (“{await _heading(target)}”) — "
                              "no fields/buttons the bot can use; apply manually")
            # slow SPA hand-offs (Teradata after the emailed code): give the next page two more chances to render
            if state.get("empty_waits", 0) < 2:
                state["empty_waits"] = state.get("empty_waits", 0) + 1
                log.append("wait  page has no fields yet — waiting for it to render")
                await page.wait_for_timeout(5000)
                continue
            raise Blocked(f"No application form found on {urlsplit(page.url).netloc} — apply manually")
        why = await _stuck_details(page, target, None, job)
        log.append(f"stuck no Next/Submit: {why}")
        raise Blocked(f"Filled step {step} but found no Next or Submit button on {urlsplit(page.url).netloc}: {why[:250]}")
    raise Blocked(f"Gave up after {WIZARD_MAX_STEPS} form pages")


async def has_more_form(page) -> bool:
    """After a Submit: is the portal showing another application page (fields to fill / Next)?"""
    target = await icims.form_target(page)
    if CONFIRM_RX.search((await target.inner_text("body"))[:6000]):
        return False
    return bool(await scan(target)) or await _visible_button(target, NEXT_RX) is not None

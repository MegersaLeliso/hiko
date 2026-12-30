"""Workday (*.myworkdayjobs.com).

Job page 'Apply' -> 'Apply Manually' -> Create Account / Sign In (Google if the tenant offers it, otherwise the
shared Keychain password) -> My Information -> My Experience -> Application Questions -> Voluntary Disclosures
-> Self Identify -> Review (Submit). Each Workday company is a separate account.
"""
import re

import handoff
from ats import landing
from ats.core import Blocked
from ats.google_sso import SSO_DOWN_KEY, find_google_button, google_sign_in
from ats import email_verify
from ats.accounts import VERIFY_RX, need_password

A = lambda aid: f"[data-automation-id='{aid}']"


async def form_target(page):
    return page


async def _click_wd(page, aid):
    """Workday covers some buttons with a transparent 'click_filter' div; click that when present."""
    btn = page.locator(f"{A(aid)}:visible")
    if not await btn.count():
        return False
    filt = page.locator(f"{A(aid)} ~ {A('click_filter')}, {A('click_filter')}[aria-label*='{await btn.first.inner_text()}' i]")
    try:
        await btn.first.click(timeout=4_000)
    except Exception:
        if await filt.count():
            await filt.first.click(force=True)
        else:
            await btn.first.click(force=True)
    return True


async def start(ctx, page, log):
    await landing.dismiss_cookies(page, log)
    if await page.locator(A("adventureButton")).count():
        await page.locator(A("adventureButton")).first.click()
        for _ in range(16):   # wait for the Apply options modal / sign-in page instead of re-clicking
            await page.wait_for_timeout(500)
            if await page.locator(f"{A('applyManually')}:visible, {A('signInContent')}:visible, {A('email')}:visible").count():
                break
        log.append("nav   Workday: clicked Apply")
    manual = page.locator(f"{A('applyManually')}:visible")
    if await manual.count():
        await manual.first.click()
        await page.wait_for_timeout(3500)
        log.append("nav   Workday: Apply Manually")
    return page


async def handle_auth(ctx, page, target, profile, log) -> bool:
    if not await page.locator(f"{A('signInContent')}:visible, {A('password')}:visible").count():
        return False
    email = profile["personal"]["email"]
    state = ctx.__dict__.setdefault("_bot_auth_state", {})
    body = (await page.inner_text("body"))[:5000]
    if VERIFY_RX.search(body):
        raise Blocked(f"Workday sent a verification email to {email} — click the link in it, then re-run this job")
    if re.search(r"account (is |has been )?locked|too many", body, re.I):
        raise Blocked("Workday account locked (too many attempts) — reset it manually")
    tries = state.setdefault("wd_tries", 0)
    if tries >= 3:
        err = await page.locator(f"{A('errorMessage')}:visible, [role=alert]:visible").all_inner_texts()
        raise Blocked("Could not sign in to Workday after 3 tries" + (f": {' | '.join(e.strip() for e in err)[:200]}" if err else ""))
    state["wd_tries"] = tries + 1

    if await find_google_button(page) and not state.get("wd_google_tried") and not ctx.__dict__.get(SSO_DOWN_KEY):
        state["wd_google_tried"] = True
        await google_sign_in(ctx, page, email, log)
        return True

    handoff.refuse_typing(page)
    pw = need_password(email)
    creating = await page.locator(f"{A('verifyPassword')}:visible").count() > 0
    errors = " ".join(await page.locator(f"{A('errorMessage')}:visible, [role=alert]:visible").all_inner_texts())
    if creating and re.search(r"already (exists|in use|registered)|email.*(taken|used)", errors, re.I):
        log.append("auth  Workday account already exists -> Sign In")
        await _click_wd(page, "signInLink")
        await page.wait_for_timeout(2000)
        return True
    if not creating and re.search(r"(wrong|invalid|incorrect).*(email|password)|not (found|recognized)", errors, re.I) \
            and not state.get("wd_create_tried"):
        state["wd_create_tried"] = True
        log.append("auth  Workday sign-in failed -> Create Account")
        await _click_wd(page, "createAccountLink")
        await page.wait_for_timeout(2000)
        return True

    if not await page.locator(f"{A('email')}:visible").count():
        # sign-in page that starts with provider buttons ("Sign in with Google" / "Sign in with email"): open the email form
        email_btn = page.locator(f"{A('SignInWithEmailButton')}:visible").or_(
            page.get_by_role("button", name=re.compile(r"(sign in|continue|log ?in) (with|using) e-?mail|use e-?mail", re.I)))
        if await email_btn.count() and not state.get("wd_email_btn"):
            state["wd_email_btn"] = True
            await email_btn.first.click()
            log.append("auth  Workday: opened the e-mail sign-in form")
            await page.wait_for_timeout(2000)
            return True
        raise Blocked(ctx.__dict__.get(SSO_DOWN_KEY) or
                      "Workday sign-in page has no e-mail/password form the bot can use — apply manually")
    await page.locator(f"{A('email')}:visible").first.fill(email)
    await page.locator(f"{A('password')}:visible").first.fill(pw)
    if creating:
        await page.locator(f"{A('verifyPassword')}:visible").first.fill(pw)
        cb = page.locator(A("createAccountCheckbox"))
        if await cb.count() and not await cb.first.is_checked():
            await cb.first.check(force=True)
        log.append(f"auth  Workday: creating account for {email} (password from Keychain)")
        email_verify.mark_requested(ctx)
        await _click_wd(page, "createAccountSubmitButton")
    else:
        log.append(f"auth  Workday: signing in as {email}")
        await _click_wd(page, "signInSubmitButton")
    await page.wait_for_timeout(5000)
    if VERIFY_RX.search((await page.inner_text("body"))[:5000]):
        log.append("auth  Workday sent a verification email — reading it from Gmail")
        if await email_verify.handle(ctx, page, page, {"company": ""}, email, log):
            return True
        raise Blocked(f"Workday sent a verification email to {email} — click the link in it, then re-run this job")
    return True


async def before_fill(target, profile, log) -> bool:
    """My Experience: open one Education entry (Workday shows only an 'Add' button until you click it) and delete
    completely empty Work Experience entries (left by an earlier draft; the profile has no job to list)."""
    clicked = False
    profile.pop("_wd_fallback_exp", None)
    for _ in range(3):
        dels = target.locator("button[aria-label^='Delete Work Experience' i]:visible")
        if not await dels.count():
            break
        block = dels.first.locator("xpath=ancestor::*[.//textarea or .//input[@type='text']][1]")
        vals = await block.locator("input[type=text], textarea").evaluate_all("els => els.map(e => e.value.trim()).filter(Boolean)")
        if vals:
            break                                  # a filled-in entry: leave it alone
        await dels.first.click()
        await target.wait_for_timeout(1000)
        log.append("fill  Workday: removed an empty Work Experience entry")
        clicked = True
    # Self-ID (CC-305) form: its 'Date' is today's date, in Workday's month/day/year spin boxes (not seen by the scanner)
    body = (await target.inner_text("body"))[:3000]
    if re.search(r"self[- ]identif|disability", body, re.I):
        month = target.locator("input[data-automation-id='dateSectionMonth-input']:visible")
        for i in range(await month.count()):
            m = month.nth(i)
            if not (await m.input_value()).strip():
                from datetime import date
                try:
                    await m.click(timeout=3_000)
                except Exception:
                    await m.focus()                    # a display overlay sits on top of the spin boxes
                await target.keyboard.type(date.today().strftime("%m%d%Y"), delay=60)   # Workday auto-advances M -> D -> Y
                await target.keyboard.press("Tab")
                log.append(f"fill  Workday self-ID: Date -> {date.today():%m/%d/%Y} (today)")
                clicked = True
    # a required Work Experience entry with no Delete button: use the profile's approved fallback job
    title = target.locator("input[id*='jobTitle' i]:visible, [data-automation-id='jobTitle'] input:visible, "
                           "input[aria-label^='Job Title' i]:visible")
    if await title.count() and not (await title.first.input_value()).strip() and \
            not await target.locator("button[aria-label^='Delete Work Experience' i]:visible").count():
        fb = profile.get("employment", {}).get("fallback_work_experience")
        if fb:
            profile["_wd_fallback_exp"] = True
            log.append(f"note  Workday requires a Work Experience entry (no delete option) — using the approved fallback: "
                       f"{fb['job_title']}, {fb['company']}")
    for btn in await target.locator("button:visible").all():
        txt = (await btn.inner_text()).strip()
        aria = await btn.get_attribute("aria-label") or ""
        if not re.match(r"^add( another)?$", txt, re.I) and not re.search(r"^add (education|school)", aria, re.I):
            continue
        section = await btn.evaluate("""b => { let e = b; for (let i = 0; i < 6 && e; i++, e = e.parentElement) {
            const h = e.querySelector('h3,h4,legend,[role=heading]'); if (h) return h.innerText; } return ''; }""")
        if re.search(r"education", section + " " + aria, re.I):
            # an entry saved in an earlier draft shows its school as a selected pill (the search box is hidden), so also
            # count a visible 'School or University' label or a 'Delete Education' button as an existing entry
            has_school = await target.locator("input[id*='school' i]:visible, [data-automation-id*='school' i]:visible, "
                                              "button[aria-label^='Delete Education' i]:visible").count() or \
                await target.get_by_text(re.compile(r"^\s*school or university\b", re.I)).count()
            if not has_school:
                await btn.click()
                await target.wait_for_timeout(1200)
                log.append("fill  Workday: added an Education entry")
                clicked = True
    if await fill_experience_dates(target, profile, log):
        clicked = True
    return clicked


DATES_JS = """() => [...document.querySelectorAll("input[data-automation-id='dateSectionYear-input']")].map((y, i) => {
    const box = y.closest("[data-automation-id^='formField']") || y.parentElement;
    let label = ((box.querySelector('label, legend') || {}).innerText || box.getAttribute('data-automation-id') || '').trim();
    let section = '';
    for (let a = box; a && !section; a = a.parentElement) {
        const h = a.querySelector('h3, h4, [role=heading]');
        if (h && /work experience|education/i.test(h.innerText)) section = h.innerText.trim();
    }
    const m = box.querySelector("input[data-automation-id='dateSectionMonth-input']");
    const dd = box.querySelector("input[data-automation-id='dateSectionDay-input']");
    return {i, label, section, visible: !!y.offsetParent, year: y.value.trim(), hasMonth: !!m, hasDay: !!dd, month: m ? m.value.trim() : ''};
})"""
MONTHS = {m: f"{i:02d}" for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                               "september", "october", "november", "december"], 1)}


async def fill_experience_dates(target, profile, log) -> bool:
    """My Experience date boxes (From / To): Workday's month/year spin boxes are invisible to the form scanner, so an
    empty one makes Next fail with 'The field From is required'. Education: Aug 2026 – May 2030 (profile);
    Work Experience: only for the approved fallback job (from its start date; 'I currently work here' hides To)."""
    edu = profile.get("education", {})
    fb = profile.get("employment", {}).get("fallback_work_experience") or {}
    done = False
    for d in await target.evaluate(DATES_JS):
        day = None
        if not d["visible"] or d["year"]:
            continue
        frm = re.search(r"^from|start|first year", d["label"], re.I)
        to = re.search(r"^to\b|end|last year", d["label"], re.I)
        if re.search(r"education", d["section"], re.I):
            mon, yr = (MONTHS.get(edu.get("start_month", "").lower(), "08"), edu.get("start_year")) if frm else \
                      (MONTHS.get(edu.get("expected_graduation_month", "").lower(), "05"), edu.get("expected_graduation_year")) if to else (None, None)
        elif re.search(r"work experience", d["section"], re.I) and profile.get("_wd_fallback_exp") and frm:
            mon, yr = fb.get("from_month", "08"), fb.get("from_year")
        elif not d["section"] and re.search(r"(desired|earliest|available|availability|anticipated|preferred|expected)[^?]{0,20}start|"
                                            r"start date|date available|available to start|availab\w* (start )?date", d["label"], re.I) \
                and not re.search(r"end|graduat|birth|license|expir", d["label"], re.I):
            iso = (profile.get("availability") or {}).get("start_date_iso", "")      # internship start (profile): 2027-05-18
            if not iso:
                continue
            yr, mon, day = iso.split("-")
        else:
            continue
        if not yr:
            continue
        year = target.locator("input[data-automation-id='dateSectionYear-input']").nth(d["i"])
        box = year.locator("xpath=ancestor::*[@data-automation-id[starts-with(., 'formField')]][1]")
        first = box.locator("input[data-automation-id='dateSectionMonth-input']").first if d["hasMonth"] else year
        try:
            await first.click(timeout=3_000)
        except Exception:
            await first.focus()                     # a display overlay sits on top of the spin boxes
        day = day if d.get("hasDay") else None
        await target.keyboard.type((mon + (day or "") + yr) if d["hasMonth"] else yr, delay=70)   # Workday auto-advances M -> (D ->) Y
        await target.keyboard.press("Tab")
        await target.wait_for_timeout(300)
        got = (await year.input_value()).strip()
        shown = (f"{mon}/{day}/{yr}" if day else f"{mon}/{yr}") if d["hasMonth"] else yr
        if got == yr:
            log.append(f"fill  Workday {d['section'].split(chr(10))[0]}: {d['label'].rstrip('*')} -> {shown}")
            done = True
        else:
            log.append(f"warn  Workday {d['section']}: {d['label']} did not keep {shown} (shows {got!r})")
    return done


async def next_button(target):
    btn = target.locator(f"{A('pageFooterNextButton')}:visible, {A('bottom-navigation-next-button')}:visible")
    if await btn.count() and not re.search(r"submit", (await btn.first.inner_text()), re.I):
        return btn.first
    return None


async def submit_button(target):
    btn = target.locator(f"{A('pageFooterNextButton')}:visible, {A('bottom-navigation-next-button')}:visible")
    if await btn.count() and re.search(r"submit", (await btn.first.inner_text()), re.I):
        return btn.first
    loc = target.get_by_role("button", name=re.compile(r"^\s*submit\s*$", re.I))
    return loc.first if await loc.count() else None

"""AUTO-APPLIER.

    python applier.py                     # dry-run (default): fill visibly, stop before Submit, never submit
    python applier.py                     # LIVE (default): submit clean forms on APPROVED site types only
    python applier.py --dry-run           # fill but never submit
    python applier.py --job 42            # (re)try one job id
    python applier.py --approve workday   # allow --live to submit Workday forms (after reviewing dry-run screenshots)
    python applier.py --approvals         # list approved site types

Flow per job:
  1. route: Greenhouse / Lever / Ashby (one page)  |  Workday, iCIMS, any other portal (multi-page wizard)
     |  LinkedIn -> NEEDS_YOU (not automated, your choice)
  2. open the form; portals: Apply -> login wall (Google SSO / Keychain account / email gate) -> each step
  3. hard blockers: bot-check, visible CAPTCHA, closed posting, email verification
  4. scan every field, resolve each one against profile.json (answers.py)
     any "block" -> NEEDS_YOU immediately with the exact question, that page is not filled
  5. fill, re-scan, verify required fields + that no chosen answer changed
  6. dry-run: highlight Submit, screenshot -> DRY_RUN_READY
     live:    only for approved site types: click Submit, wait for confirmation -> APPLIED, else NEEDS_YOU
"""
import argparse
import asyncio
import json
import os
import re
from urllib.parse import urlsplit

from playwright.async_api import Page, async_playwright

import db
import handoff
import question_queue
import visa_queue
from exclusions import job_excluded
from answers import load_profile
from ats.core import CONFIRM_RX, Blocked, NeedsVisible, confirm_submission, fill_form, hard_blockers, scan  # noqa: F401 (re-exported)
from browser import open_context

JOB_TIMEOUT_S = 480    # one job may never stall a batch (a hung dry-run once ran for an hour)
from ats import captcha, landing, wizard
from ats.accounts import ACCOUNT_EXISTS_REASON
from config import (TAILOR_MODE, APPLY_HEADLESS, APPROVED_SITES_PATH, DAILY_LIVE_CAP, DRY_RUN_PAUSE_SECONDS, LIVE_APPROVED_DEFAULT,
                    MAX_APPLY_PER_RUN, RESUME_PATH, SCREENSHOT_DIR, SKIP_SITES, VISIBLE_ONLY_SITES, VISIBLE_PASS,
                    VISIBLE_PASS_DELAY_S)

SUPPORTED = {"greenhouse", "lever", "ashby"}
ATS_PATTERNS = [
    ("greenhouse", r"greenhouse\.io|gh_jid="), ("lever", r"jobs\.lever\.co"), ("ashby", r"ashbyhq\.com"),
    ("workday", r"myworkdayjobs\.com|workday\.com|wd\d+\.myworkday"), ("icims", r"icims\.com"),
    ("smartrecruiters", r"smartrecruiters\.com"), ("taleo", r"taleo\.net"), ("successfactors", r"successfactors"),
    ("oracle", r"oraclecloud\.com"), ("jobvite", r"jobvite\.com"), ("workable", r"workable\.com"),
    ("bamboohr", r"bamboohr\.com"), ("rippling", r"rippling\.com"), ("linkedin", r"linkedin\.com"),
    ("ukg", r"ultipro\.com|ukg\.net"), ("saashr", r"saashr\.com"), ("eightfold", r"eightfold\.ai"),
    ("avature", r"avature\.net"), ("paylocity", r"paylocity\.com"), ("paycor", r"paycor\.com"),
    ("careerplug", r"careerplug\.com"), ("sap", r"successfactors|jobs\.hr\.cloud\.sap"),
]
SUBMIT_SELECTORS = {
    "greenhouse": ["button[type=submit]:has-text('Submit')", "#submit_app", "input[type=submit]"],
    "lever": ["#btn-submit", "button:has-text('Submit application')"],
    "ashby": ["button:has-text('Submit Application')", "button[type=submit]"],
}


def detect_ats(url: str) -> str:
    for name, rx in ATS_PATTERNS:
        if re.search(rx, url or "", re.I):
            return name
    return "unknown"


def approved_sites() -> set[str]:
    try:
        return LIVE_APPROVED_DEFAULT | set(json.loads(APPROVED_SITES_PATH.read_text()))
    except (OSError, ValueError):
        return set(LIVE_APPROVED_DEFAULT)


def approve_site(key: str) -> set[str]:
    extra = approved_sites() - LIVE_APPROVED_DEFAULT | {key}
    APPROVED_SITES_PATH.write_text(json.dumps(sorted(extra), indent=2))
    return approved_sites()


# ------------------------------------------------------------------------- open form
def greenhouse_closed(url: str) -> bool:
    """Greenhouse sends a closed job to its board with ?error=true ("The job you are looking for is no longer open")."""
    u = urlsplit(url or "")
    return bool(re.search(r"(^|\.)greenhouse\.io$", u.netloc)) and bool(re.search(r"(^|&)error=true(&|$)", u.query))


def greenhouse_board_guesses(url: str) -> list[str]:
    """Board tokens to try for a company page's ?gh_jid= link: the site's name labels (careers.nintendo.com -> nintendo)."""
    labels = [x for x in urlsplit(url or "").netloc.lower().split(".")
              if x and x not in ("www", "careers", "jobs", "job", "boards", "apply", "com", "org", "net", "io", "co", "us", "ai")]
    return list(dict.fromkeys(re.sub(r"[^a-z0-9]", "", x) for x in labels))[:3]


async def greenhouse_embed_url(page: Page, url: str) -> str | None:
    """The standard Greenhouse form for this exact job, or None. Only used when Greenhouse's public job API confirms
    that the guessed board really has this job id (never a guess that isn't verified)."""
    m = re.search(r"[?&]gh_jid=(\d+)", url or "")
    if not m:
        return None
    jid = m.group(1)
    for tok in greenhouse_board_guesses(url):
        try:
            r = await page.request.get(f"https://boards-api.greenhouse.io/v1/boards/{tok}/jobs/{jid}", timeout=10_000)
            if r.status == 200 and str((await r.json()).get("id")) == jid:
                return f"https://job-boards.greenhouse.io/embed/job_app?for={tok}&token={jid}"
        except Exception:
            continue
    return None


async def open_form(page: Page, url: str, ats: str) -> str:
    await handoff.goto(page, url)

    async def quiet():
        try:
            await page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass
    await landing.first_load(page, quiet())

    # company career page embedding an ATS iframe -> go to the iframe directly
    # (only when we're NOT already on the ATS itself; Lever/Ashby pages contain their own helper iframes)
    # (gh_jid=... company pages count as NOT on the ATS: the Greenhouse form lives in their iframe)
    on_ats = re.search(r"greenhouse\.io|jobs\.lever\.co|ashbyhq\.com", urlsplit(page.url).netloc) is not None
    if greenhouse_closed(page.url):
        raise Blocked("Posting appears closed (Greenhouse: the job is no longer open)")
    framed = False
    for fr in ([] if on_ats else page.frames[1:]):
        if greenhouse_closed(fr.url):
            raise Blocked("Posting appears closed (Greenhouse: the job is no longer open)")
        if re.search(r"greenhouse\.io/embed/job_app|jobs\.lever\.co/[^/]+/[0-9a-f-]{36}|jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{36}", fr.url):
            await page.goto(fr.url, wait_until="domcontentloaded")
            ats = detect_ats(fr.url)
            framed = True
            break
    if not on_ats and not framed and ats == "greenhouse":
        # company career page with ?gh_jid= but no embedded form (Stripe links to its own apply page, Nintendo hides it
        # behind a login frame): open the same job's standard Greenhouse form, once the public API confirms the job
        emb = await greenhouse_embed_url(page, url)
        if emb:
            await page.goto(emb, wait_until="domcontentloaded")

    if ats == "unknown":
        ats = detect_ats(page.url)  # redirects
    if ats not in SUPPORTED:
        raise wizard.Handover(page.url)  # not a one-page form after all -> multi-page engine

    if ats == "lever" and not urlsplit(page.url).path.rstrip("/").endswith("/apply"):
        await page.goto(page.url.split("?")[0].rstrip("/") + "/apply", wait_until="domcontentloaded")
    elif ats == "ashby" and not urlsplit(page.url).path.rstrip("/").endswith("/application"):
        tab = page.get_by_role("tab", name=re.compile("application", re.I))
        if await tab.count():
            await tab.first.click()
        else:
            await page.goto(page.url.split("?")[0].rstrip("/") + "/application", wait_until="domcontentloaded")
    elif ats == "greenhouse":
        await landing.dismiss_cookies(page, [])
        if not await page.locator("input#first_name, input[name='job_application[first_name]']").count():
            btn = page.get_by_role("button", name=re.compile(r"^apply", re.I))
            if not await btn.count():
                btn = page.get_by_role("link", name=re.compile(r"^apply", re.I))
            if await btn.count():
                await btn.first.click()
                await landing.wait_for_form(page, 12)
    try:
        await page.wait_for_load_state("networkidle", timeout=8_000)
    except Exception:
        pass
    await page.wait_for_timeout(1500)
    return ats


SUBMIT_DIAG_JS = """e => { const r = e.getBoundingClientRect(); const x = r.left + r.width / 2, y = r.top + r.height / 2;
    const top = document.elementFromPoint(x, y);
    return {disabled: !!e.disabled || e.getAttribute('aria-disabled') === 'true', box: [Math.round(x), Math.round(y)],
            covered_by: top && top !== e && !e.contains(top) ? (top.tagName + '.' + (top.className || '') + ' ' +
            (top.innerText || '').slice(0, 40)).trim() : ''}; }"""


OPEN_DIALOG_JS = """() => { const vis = e => { const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
      return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
    const d = [...document.querySelectorAll('[role=dialog], [aria-modal=true], .modal.in, .modal.show')].filter(vis)
              .filter(e => (e.innerText || '').trim().length > 0)[0];
    if (!d) return null;
    return {id: d.id || '', text: (d.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 400),
            buttons: [...d.querySelectorAll('button, a.btn, input[type=button], input[type=submit]')].filter(vis)
                     .map(b => (b.innerText || b.value || b.getAttribute('aria-label') || '').trim()).filter(Boolean)}; }"""


# dialogs that legitimately open at Submit, and the answer that keeps the application as filled
KNOWN_SUBMIT_DIALOGS = [
    # UKG: "You've made changes to your documents. Would you like to save these changes to your presence? Yes No"
    # Yes = keep the newly attached (tailored) résumé; No could fall back to the profile's older document.
    (re.compile(r"made changes to your documents.*save these changes to your presence", re.I), re.compile(r"^\s*yes\s*$", re.I)),
]


async def answer_submit_dialog(target, log: list) -> bool:
    """If a known dialog opened at Submit, answer it. Returns True if one was answered."""
    for _ in range(6):                                   # it animates in after the click
        try:
            modal = await target.evaluate(OPEN_DIALOG_JS)
        except Exception:
            return False                                 # navigated away (confirmation page) — nothing to answer
        if modal:
            break
        await target.wait_for_timeout(500)
    else:
        return False
    for text_rx, btn_rx in KNOWN_SUBMIT_DIALOGS:
        if text_rx.search(modal["text"]):
            dlg = target.locator("[role=dialog]:visible, [aria-modal=true]:visible, .modal.in:visible, .modal.show:visible").first
            btn = dlg.get_by_role("button", name=btn_rx)
            if not await btn.count():
                btn = dlg.locator("button, a.btn").filter(has_text=btn_rx)
            await btn.first.click(timeout=8_000)
            log.append(f"note  answered Submit dialog “{modal['text'][:90]}” -> {btn_rx.pattern}")
            await target.wait_for_timeout(2_500)
            return True
    return False


async def click_submit(target, submit, log: list):
    """Click the final Submit robustly and record WHY a click fails (Playwright's full call log, overlay, disabled).
    1) normal click (+ answer a known Submit dialog)  2) re-find the button (the page may have re-rendered it) and click.
    Never force-clicks through an overlay. confirm_submission() still decides whether the job counts as submitted."""
    try:
        await submit.click(timeout=12_000)
    except Exception as e:
        msg = " ".join(str(e).split())
        log.append(f"note  Submit click #1 failed: {msg[-300:]}")
    else:
        try:
            await answer_submit_dialog(target, log)
        except Exception as e:      # the page navigated (e.g. to its confirmation) while we looked: the click worked
            log.append(f"note  page changed after Submit ({type(e).__name__}) — checking for confirmation")
        return
    diag = {}
    try:
        diag = await submit.evaluate(SUBMIT_DIAG_JS)
        log.append(f"note  Submit state: {diag} (matches: {await submit.count()})")
    except Exception as e:
        log.append(f"note  Submit button no longer resolvable: {type(e).__name__}")
    if await answer_submit_dialog(target, log):
        return
    try:
        modal = await target.evaluate(OPEN_DIALOG_JS)
    except Exception:
        modal = None
    if modal and CONFIRM_RX.search(modal["text"]):
        log.append(f"note  Submit already went through: confirmation dialog “{modal['text'][:100]}”")
        return                                           # confirm_submission() reads the same text and records APPLIED
    if modal:
        # a dialog opened over the form (e.g. UKG "You've made changes to your documents") — never click through it
        log.append(f"note  dialog over Submit: id={modal['id']!r} text=“{modal['text']}” buttons={modal['buttons']}")
        raise Blocked(f"A dialog opened at Submit (“{modal['text'][:120]}”, buttons: {', '.join(modal['buttons'])}) — "
                      "not clicking through it; finish manually")
    fresh = await wizard._visible_button(target, wizard.SUBMIT_RX)
    if fresh:
        try:
            await fresh.scroll_into_view_if_needed(timeout=5_000)
            await fresh.click(timeout=12_000)
            log.append("note  Submit clicked after re-finding the button")
            return
        except Exception as e:
            log.append(f"note  Submit click #2 failed: {' '.join(str(e).split())[-300:]}")
        submit = fresh
    raise Blocked("Could not click the final Submit button (details in the run log) — check the form and submit manually")


async def find_submit(page: Page, ats: str):
    for sel in SUBMIT_SELECTORS.get(ats, []):
        loc = page.locator(sel)
        if await loc.count():
            return loc.first
    loc = page.get_by_role("button", name=re.compile(r"submit", re.I))
    return loc.first if await loc.count() else None


DRY_BANNER_JS = """(msg) => {
  const b = document.createElement('div');
  b.textContent = msg;
  b.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:2147483647;background:#b91c1c;color:#fff;' +
    'font:600 15px system-ui;padding:10px 16px;text-align:center;box-shadow:0 2px 8px rgba(0,0,0,.3)';
  document.body.appendChild(b);
}"""


# ------------------------------------------------------------------------- per job
async def _single_page(page, url, ats, profile, log):
    ats = await open_form(page, url, ats)
    await captcha.assist(page, log, kinds=("challenge",), where="opening form")
    hb = await hard_blockers(page)
    if hb and await handoff.clear_page_wall(page, hb, log):      # you cleared it (hand-off only)
        hb = await hard_blockers(page)
    if hb:
        raise (NeedsVisible if page.context.__dict__.get("_bot_headless") and "Bot-check" in hb else Blocked)(hb)
    await fill_form(page, profile, log)
    submit = await find_submit(page, ats)
    if not submit:
        raise Blocked("Could not locate the Submit button")
    return page, page, submit, ats


async def prepare_resume(job: dict, profile: dict, log: list) -> int | None:
    """Per-application résumé (TAILOR_MODE): build + verify + record a tailored PDF.
    shadow: record it, keep uploading the master.  on: upload it; a build failure or a fit escalation -> Needs Me;
    no readable job description -> the master résumé (nothing to tailor from)."""
    import resume_render, resumes_db, tailor
    mode = TAILOR_MODE
    if (job.get("resume_mode") or "auto") == "master":
        log.append("resume master résumé (per-job setting on the dashboard)")
        return None
    if mode == "off":
        return None
    plan = None
    try:
        cand = tailor.load_candidate()
        plan = tailor.plan_for(job, cand)
        r = await resume_render.render(plan, cand, job["id"])
    except (resume_render.RenderError, ValueError, OSError) as e:
        vid = resumes_db.record_failure(job["id"], plan, f"{type(e).__name__}: {e}", mode)
        log.append(f"resume tailored résumé FAILED ({mode}): {e}")
        if mode == "on":
            raise Blocked(f"Tailored résumé could not be built/verified: {str(e)[:200]}")
        return None
    vid = resumes_db.record(job["id"], plan, r, mode)
    log.append(f"resume tailored ({mode}): tags {', '.join(plan.role_tags)} | matched {', '.join(plan.matched_skills[:8]) or '—'} | "
               f"{r.pdf.relative_to(r.pdf.parents[2])}" + (f" | missing required: {', '.join(plan.missing_required)}" if plan.missing_required else ""))
    if plan.escalate:
        log.append(f"resume needs review: {plan.escalate}")
    if mode == "on":
        if plan.escalate.startswith(tailor.NO_JD_ESCALATION):
            # nothing to tailor FROM (the posting text could not be read): the master résumé is the truthful default.
            # Fit escalations (hard requirements / missing skills) still go to Needs Me below.
            log.append("resume no readable job description — uploading the master résumé instead of a tailored one")
            return vid
        if plan.escalate:
            raise Blocked(f"Résumé tailoring: {plan.escalate}")
        profile["_job"]["resume_path"] = str(r.pdf)
    else:
        log.append("resume shadow mode: uploading the master résumé")
    return vid


def _record_upload(vid: int | None, log: list) -> None:
    import resumes_db
    if not vid:
        return
    ups = [l for l in log if "-> uploaded " in l and "_Resume." in l]      # real uploads ("kept …" lines are re-checks)
    if not ups:
        return
    ok = all("upload verified" in l for l in ups)
    parsed = [l for l in log if re.match(r"keep\s+\[text\] (e-?mail|email address|first name)\b", l, re.I)]
    resumes_db.mark_upload(vid, ok, "; ".join(ups)[:300] + (f" | prefilled/parsed fields kept: {len(parsed)}" if parsed else ""))


async def apply_one(ctx, job: dict, profile: dict, live: bool) -> tuple[str, dict]:
    log: list[str] = []
    page = await ctx.new_page()
    url = job["apply_url"]
    ats = detect_ats(url)
    status, extra = "NEEDS_YOU", {}
    clicking = False                     # the Submit click has started: an error from here on may be after a real submission
    vid = None
    ctx.__dict__["_bot_uploaded"] = set()        # per-job: files uploaded so far (never re-upload on later passes)
    try:
        if ats in SKIP_SITES:
            raise Blocked(SKIP_SITES[ats])
        vid = await handoff.load_while(page, url, prepare_resume(job, profile, log))
        try:
            if ats in SUPPORTED:
                page, target, submit, ats = await _single_page(page, url, ats, profile, log)
            else:
                page, target, submit = await wizard.run(ctx, page, job, profile, ats, log)
        except wizard.Handover as h:
            log.append(f"nav   handing over to one-page form: {h.url[:90]}")
            ats = detect_ats(h.url)
            page, target, submit, ats = await _single_page(page, h.url, ats, profile, log)
        extra["ats"] = ats
        key = wizard.site_key(ats, page.url)
        await submit.scroll_into_view_if_needed()
        shot = SCREENSHOT_DIR / f"job{job['id']}_{'live' if live else 'dry'}.png"
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

        if live and key not in approved_sites():
            log.append(f"LIVE skipped: site type “{key}” is not approved yet — review the screenshot, then "
                       f"`python applier.py --approve {key}`")
            live_ok = False
        else:
            live_ok = live
        if not live_ok and await captcha.find_captcha(page, ("checkbox",)):
            log.append("note  form has an 'I'm not a robot' CAPTCHA — in --live it goes to Needs Me (CAPTCHA required)")
        if live_ok:
            await handoff.watch_submit(ctx, submit)
            await captcha.assist(page, log, where="before Submit")  # CAPTCHA -> NEEDS_YOU at once
        if not live_ok:
            await submit.evaluate("e => { e.style.outline = '4px solid #dc2626'; e.style.outlineOffset = '3px'; }")
            await page.screenshot(path=str(shot), full_page=True)
            await target.evaluate(DRY_BANNER_JS, "DRY RUN — form filled, NOT submitted. Submit is outlined in red. "
                                                 "Close this tab to continue to the next job.")
            log.append(f"DRY-RUN: would click Submit ({key}). Screenshot: {shot.name}")
            status = "DRY_RUN_READY"
            if DRY_RUN_PAUSE_SECONDS > 0 and not live and not ctx.__dict__.get("_bot_headless") \
                    and not ctx.__dict__.get("_bot_visible_pass"):  # Playwright treats 0 as "forever"
                try:
                    await page.wait_for_event("close", timeout=DRY_RUN_PAUSE_SECONDS * 1000)
                except Exception:
                    pass
        else:
            await page.screenshot(path=str(shot), full_page=True)
            form_was = await wizard._fingerprint(target) if handoff.session(ctx) else ""
            if not await handoff.before_submit(ctx, target, submit, log):
                clicking = True
                await click_submit(target, submit, log)
            log.append("clicked Submit")
            status = await confirm_submission(target, log, job.get("company", ""))
            # multi-page portals: a Submit can lead to more form pages instead of a confirmation -> keep going
            rounds = 0
            while status != "APPLIED" and ats not in SUPPORTED and rounds < 3 and not page.is_closed() \
                    and not (handoff.session(ctx) and handoff.session(ctx).waited_after_submit) \
                    and not (form_was and await wizard._fingerprint(target) == form_was) \
                    and await wizard.has_more_form(page):     # (hand-off: the very same form again is not a next page: no second click)
                rounds += 1
                log.append(f"more form pages after Submit (round {rounds}) — continuing")
                page, target, submit = await wizard.run(ctx, page, job, profile, ats, log, resume=True)
                await captcha.assist(page, log, where="before Submit")
                if handoff.session(ctx) and handoff.session(ctx).waited_after_submit:
                    log.append(f"{handoff.UNCONFIRMED}: a CAPTCHA came up after it")      # never a second Submit click
                    break
                await click_submit(target, submit, log)
                log.append("clicked Submit")
                status = await confirm_submission(target, log, job.get("company", ""))
            if status == "APPLIED":
                extra["applied_at"] = db.now()
            else:
                extra["blocker_reason"] = log[-1]
    except Blocked as b:
        extra["blocker_reason"] = str(b)
        headless = ctx.__dict__.get("_bot_headless")
        if headless and (isinstance(b, NeedsVisible) or re.search(r"Bot-check|No application form found|never appeared", str(b))):
            log.append(f"DEFERRED to the visible-browser pass: {b}")
            status = "NEEDS_VISIBLE"     # not saved; retried in one visible window at the end of the run
        else:
            log.append(f"BLOCKED: {b}")
            status = "NEEDS_YOU"
    except Exception as e:
        why = f"{type(e).__name__}: {str(e)[:200]}"
        # from the Submit click on, the form may have been sent: say so, so that no re-run sends it twice
        extra["blocker_reason"] = (f"Error after the Submit click — application NOT confirmed (check manually, do NOT resubmit): {why}"
                                   if clicking or "clicked Submit" in log else f"Applier error: {why}")
        log.append(extra["blocker_reason"])
        log.append("full error: " + " ".join(str(e).split())[-600:])
        import traceback
        log.append("trace " + " <- ".join(f"{fr.name}:{fr.lineno}" for fr in reversed(traceback.extract_tb(e.__traceback__)[-4:])))
        status = "NEEDS_YOU"
    finally:
        if not page.is_closed():
            await page.close()
    extra.setdefault("ats", ats)
    try:
        _record_upload(vid, log)
    except Exception as e:
        log.append(f"warn  could not record the résumé upload: {e}")
    extra["run_log"] = "\n".join(log)
    return status, extra


# ------------------------------------------------------------------------- runner
async def run_applier(ctx, live: bool, job_id: int | None = None, limit: int = MAX_APPLY_PER_RUN, log=print,
                      jobs: list | None = None) -> list[dict]:
    """Apply to queued jobs in `ctx`. Returns the jobs deferred to a visible browser (headless ctx only)."""
    profile = load_profile()
    deferred: list[dict] = []
    if not RESUME_PATH.exists():
        raise SystemExit(f"Resume not found at {RESUME_PATH}")
    if jobs is not None:
        job_id = -1  # explicit list: no limit / no re-sorting
    elif job_id:
        with db.connect() as c:
            jobs = [dict(r) for r in c.execute("SELECT * FROM jobs WHERE id=?", (job_id,))]
    else:
        jobs = db.jobs_with_status("ELIGIBLE")
        if live:
            jobs = db.jobs_with_status("DRY_RUN_READY") + jobs
        # one-page ATS first (most likely to finish), then Workday/iCIMS, then other portals; LinkedIn last
        rank = {"greenhouse": 0, "lever": 0, "ashby": 0, "workday": 1, "icims": 1, "linkedin": 9}
        jobs.sort(key=lambda j: rank.get(detect_ats(j.get("apply_url") or ""), 2))
    attempted = 0
    seen_roles: dict[str, int] = {}   # company + normalized title -> job id (never apply to the same role twice)
    log(f"[apply] {'LIVE' if live else 'DRY-RUN'}: {len(jobs)} candidate job(s), form limit {limit}")
    for job in jobs:
        ats_guess = detect_ats(job.get("apply_url") or "")
        if (why := job_excluded(job)):          # whatever queued it (--job, --ids, Retry, Override): never opened
            db.update_job(job["id"], status="FILTERED_OUT", filter_reason=why)
            log(f"[apply] {job['company']} – {job['title']}: FILTERED_OUT ({why})")
            continue
        # per-run opt-out (e.g. BOT_DEFER_ATS=oracle while Oracle sites rate-limit sign-in codes): leave the job untouched
        if ats_guess in {x.strip() for x in os.environ.get("BOT_DEFER_ATS", "").split(",") if x.strip()}:
            continue
        if ats_guess in SKIP_SITES:
            db.update_job(job["id"], status="NEEDS_YOU", ats=ats_guess, blocker_reason=SKIP_SITES[ats_guess])
            continue
        if not job_id and attempted >= limit:
            break
        key = db.role_key(job["company"], job["title"])
        twin = db.already_applied_twin(job)
        if twin or key in seen_roles:
            why = (f"Same role as job #{twin['id']} ({twin['status']})" if twin
                   else f"Same role as job #{seen_roles[key]} handled earlier in this run")
            db.update_job(job["id"], status="DUPLICATE", blocker_reason=why)
            log(f"[apply] {job['company']} – {job['title']}: DUPLICATE ({why})")
            continue
        seen_roles[key] = job["id"]
        if ats_guess in VISIBLE_ONLY_SITES and ctx.__dict__.get("_bot_headless"):
            deferred.append(job)
            if VISIBLE_PASS:
                attempted += 1      # counts toward the per-run limit only when a visible pass will really fill it
            log(f"[apply] {job['company']} – {job['title']}: {ats_guess} -> visible-browser pass")
            continue
        if not job_id and attempted >= limit:
            break
        if not job.get("apply_url"):
            log(f"[apply] job {job['id']} has no resolved apply URL; skipping")
            continue
        if live and db.live_applied_today() >= DAILY_LIVE_CAP:
            log(f"[apply] daily live cap ({DAILY_LIVE_CAP}) reached; stopping")
            break
        log(f"[apply] {job['company']} – {job['title']}  ({job['apply_url'][:80]})")
        profile["_job"] = {"company": job["company"], "title": job["title"], "ats": job.get("ats") or "",   # for tailored short answers
                           "source": job.get("source") or "", "location": job.get("location") or ""}                                              # where the bot found the job ("How did you hear")
        profile["_job"]["own_answers"] = visa_queue.answers_for(job["id"])     # your visa answers, for this job only
        profile["_job"]["saved_answers"] = question_queue.answers_for(job["id"])     # your answers to other questions
        profile.pop("_gh_emp_block", None)
        profile.pop("_wd_fallback_exp", None)      # per-job: never carry the fallback job over from the previous application
        try:
            status, extra = await handoff.timed(apply_one(ctx, job, profile, live), ctx, JOB_TIMEOUT_S)
        except asyncio.TimeoutError:
            status, extra = "NEEDS_YOU", {"blocker_reason": f"Job took longer than {JOB_TIMEOUT_S // 60} minutes and was stopped — "
                                                            "check the portal (a draft may be saved; if you see a Submit confirmation, it was sent)"}
            for pg in list(ctx.pages)[1:]:
                try:
                    await pg.close()
                except Exception:
                    pass
        attempted += 1
        visa_queue.record(job["id"], profile["_job"].get("asked"))
        question_queue.record(job["id"], profile["_job"].get("asked_questions"))
        if status == "NEEDS_VISIBLE":
            job["_why"] = extra.get("blocker_reason") or ""
            job["_log"] = extra.get("run_log") or ""
            deferred.append(job)
            log(f"[apply]   -> deferred to visible window: {extra.get('blocker_reason')}")
            continue
        db.update_job(job["id"], status=status, **extra)
        log(f"[apply]   -> {status}" + (f": {extra.get('blocker_reason')}" if status == "NEEDS_YOU" else ""))
    return deferred


async def run_applier_passes(pw, live: bool, job_id: int | None = None, limit: int = MAX_APPLY_PER_RUN, log=print,
                             ids: list[int] | None = None):
    """Headless pass (no windows, no focus stealing), then ONE visible window only for jobs that need you.
    `ids`: apply to exactly these jobs (e.g. the dashboard's 'Re-run Applier on Needs Me')."""
    jobs = None
    if ids:
        with db.connect() as c:
            jobs = [dict(r) for r in c.execute(f"SELECT * FROM jobs WHERE id IN ({','.join('?' * len(ids))})", ids)]
        log(f"[apply] re-run on {len(jobs)} selected job(s)")
    ctx = await open_context(pw, headless=APPLY_HEADLESS)
    deferred = await run_applier(ctx, live=live, job_id=job_id, limit=limit, log=log, jobs=jobs)
    await ctx.close()
    if not deferred:
        return
    names = ", ".join(f"{j['company']}" for j in deferred[:6]) + ("…" if len(deferred) > 6 else "")
    if not VISIBLE_PASS:
        for j in deferred:
            why = j.get("_why", "")
            if re.search(r"bot-check|captcha", why, re.I):
                why = "CAPTCHA required — apply manually"
            elif detect_ats(j.get("apply_url") or "") == "workday" or re.search(r"workday", why, re.I):
                why = "Workday only loads in a visible browser — apply manually (no window is opened: VISIBLE_PASS = False)"
            else:
                why = f"Needs a visible browser — apply manually ({why[:120]})" if why else "Needs a visible browser — apply manually"
            db.update_job(j["id"], status="NEEDS_YOU", blocker_reason=why, **({"run_log": j["_log"]} if j.get("_log") else {}))
        log(f"[apply] {len(deferred)} job(s) need a visible browser; sent to Needs Me, no window opened ({names})")
        return
    print("\a", end="", flush=True)
    log(f"[apply] {len(deferred)} job(s) need YOU in a visible browser (CAPTCHA / bot-check): {names}. "
        f"Opening ONE Chrome window in {VISIBLE_PASS_DELAY_S}s — solve CAPTCHAs there when the terminal beeps.")
    await asyncio.sleep(VISIBLE_PASS_DELAY_S)
    ctx = await open_context(pw, headless=False)
    ctx.__dict__["_bot_visible_pass"] = True   # no 10-min review pause here: screenshots are on the dashboard
    await run_applier(ctx, live=live, log=log, jobs=deferred)
    await ctx.close()


# a submission may already have gone through for these: never re-queue them automatically
MAYBE_SUBMITTED_RX = re.compile(db.SUBMITTED_RX.pattern + r"|CAPTCHA after Submit|took longer than|clicked Submit|"
                                r"Submit already went through|dialog opened at Submit", re.I)


# "Re-run all" on the dashboard leaves these Needs Me jobs alone (first match wins; the label is shown in the summary)
RERUN_SKIP = [
    ("possibly submitted", re.compile(MAYBE_SUBMITTED_RX.pattern + r"|resubmit|not confirmed", re.I)),
    ("closed", re.compile(r"posting (appears )?closed|opportunity is (currently )?not available", re.I)),
    ("locked account", re.compile(r"account (is |has been )?locked|too many (failed |verification |sign-?in )?attempts", re.I)),
    ("waiting on an existing account", ACCOUNT_EXISTS_REASON),
    ("CAPTCHA", re.compile(r"captcha|bot-check|not a robot", re.I)),
    ("LinkedIn", re.compile(r"^LinkedIn\b", re.I)),
    ("not eligible", re.compile(r"^not eligible", re.I)),
]


def rerun_skip(blocker: str | None, run_log: str | None = "") -> str | None:
    """Why a bulk re-run must not touch this job, or None. The run log is checked too, but only for signs of a submit:
    its other lines describe steps that may have been passed."""
    if MAYBE_SUBMITTED_RX.search(run_log or ""):
        return RERUN_SKIP[0][0]
    return next((why for why, rx in RERUN_SKIP if rx.search(blocker or "")), None)


def requeue_needs_me(pattern: str, apply: bool = False, to: str = "ELIGIBLE") -> list[dict]:
    """Needs Me jobs whose blocker matches `pattern` (regex) -> back to ELIGIBLE (retry the form) or RESOLVED (re-read the
    job description through the filter first) so the next run retries them.
    Lists only unless `apply`. Skips anything that may already have been submitted."""
    rx = re.compile(pattern, re.I)
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT id, company, title, blocker_reason, run_log, apply_url FROM jobs "
                                            "WHERE status='NEEDS_YOU'")]
    picked = [r for r in rows if rx.search(r["blocker_reason"] or "") and r["apply_url"]
              and not MAYBE_SUBMITTED_RX.search(f"{r['blocker_reason'] or ''}\n{r['run_log'] or ''}")]
    if apply:
        for r in picked:
            db.update_job(r["id"], status=to, blocker_reason=None)
    return picked


async def _main(a):
    db.init_db()
    if a.requeue:
        picked = requeue_needs_me(a.requeue, apply=a.yes, to=a.requeue_to)
        for r in picked:
            print(f"  #{r['id']:<5} {r['company'][:28]:<28} {(r['blocker_reason'] or '')[:90]}")
        print(f"{len(picked)} Needs Me job(s) {'re-queued as ' + a.requeue_to if a.yes else 'match (add --yes to re-queue them)'}")
        return
    if a.approvals or a.approve:
        if a.approve:
            approve_site(a.approve)
        print("Site types approved for --live:", ", ".join(sorted(approved_sites())))
        return
    async with async_playwright() as pw:
        if a.handoff:
            await handoff.run(pw, a.handoff, not a.dry_run, run_applier, open_context)
            return
        ids = [int(x) for x in a.ids.split(",") if x.strip()] if a.ids else None
        await run_applier_passes(pw, live=not a.dry_run, job_id=a.job, limit=a.limit, ids=ids)
        await sync_email_status(pw, print)


async def sync_email_status(pw, log):
    """After a run: update interview / assessment / rejection status from Gmail (never fails the run)."""
    try:
        import email_tracker
        await email_tracker.sync_standalone(log=log, pw=pw, trigger="after-run")
    except Exception as e:
        log(f"[mail] status sync skipped: {type(e).__name__}: {str(e)[:150]}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="fill but never submit (for testing a new site)")
    mode.add_argument("--live", action="store_true", help="click Submit on clean forms (the default)")
    ap.add_argument("--job", type=int, help="apply to a single job id")
    ap.add_argument("--ids", help="comma-separated job ids to apply to (only these)")
    ap.add_argument("--handoff", type=int, metavar="ID", help="used by the dashboard's “Solve it now”: visible window, you clear the CAPTCHA / sign-in")
    ap.add_argument("--limit", type=int, default=MAX_APPLY_PER_RUN)
    ap.add_argument("--approve", metavar="SITE", help="approve a site type for --live (e.g. workday, icims, site:careers.ibm.com)")
    ap.add_argument("--approvals", action="store_true", help="list site types approved for --live")
    ap.add_argument("--requeue", metavar="REGEX", help="list Needs Me jobs whose reason matches REGEX (re-queue them with --yes)")
    ap.add_argument("--yes", action="store_true", help="with --requeue: really move them")
    ap.add_argument("--requeue-to", choices=("ELIGIBLE", "RESOLVED"), default="ELIGIBLE",
                    help="RESOLVED = re-read the job description through the filter before applying")
    asyncio.run(_main(ap.parse_args()))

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
from answers import load_profile
from ats.core import Blocked, NeedsVisible, confirm_submission, fill_form, hard_blockers, scan  # noqa: F401 (re-exported)
from browser import open_context

JOB_TIMEOUT_S = 480    # one job may never stall a batch (a hung dry-run once ran for an hour)
from ats import captcha, landing, wizard
from config import (APPLY_HEADLESS, APPROVED_SITES_PATH, DAILY_LIVE_CAP, DRY_RUN_PAUSE_SECONDS, LIVE_APPROVED_DEFAULT,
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
async def open_form(page: Page, url: str, ats: str) -> str:
    await page.goto(url, wait_until="domcontentloaded")
    try:
        await page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass

    # company career page embedding an ATS iframe -> go to the iframe directly
    # (only when we're NOT already on the ATS itself; Lever/Ashby pages contain their own helper iframes)
    # (gh_jid=... company pages count as NOT on the ATS: the Greenhouse form lives in their iframe)
    on_ats = re.search(r"greenhouse\.io|jobs\.lever\.co|ashbyhq\.com", urlsplit(page.url).netloc) is not None
    for fr in ([] if on_ats else page.frames[1:]):
        if re.search(r"greenhouse\.io/embed/job_app|jobs\.lever\.co/[^/]+/[0-9a-f-]{36}|jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{36}", fr.url):
            await page.goto(fr.url, wait_until="domcontentloaded")
            ats = detect_ats(fr.url)
            break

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
    if hb:
        raise (NeedsVisible if page.context.__dict__.get("_bot_headless") and "Bot-check" in hb else Blocked)(hb)
    await fill_form(page, profile, log)
    submit = await find_submit(page, ats)
    if not submit:
        raise Blocked("Could not locate the Submit button")
    return page, page, submit, ats


async def apply_one(ctx, job: dict, profile: dict, live: bool) -> tuple[str, dict]:
    log: list[str] = []
    page = await ctx.new_page()
    url = job["apply_url"]
    ats = detect_ats(url)
    status, extra = "NEEDS_YOU", {}
    try:
        if ats in SKIP_SITES:
            raise Blocked(SKIP_SITES[ats])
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
            await submit.click()
            log.append("clicked Submit")
            status = await confirm_submission(target, log, job.get("company", ""))
            # multi-page portals: a Submit can lead to more form pages instead of a confirmation -> keep going
            rounds = 0
            while status != "APPLIED" and ats not in SUPPORTED and rounds < 3 and not page.is_closed() \
                    and await wizard.has_more_form(page):
                rounds += 1
                log.append(f"more form pages after Submit (round {rounds}) — continuing")
                page, target, submit = await wizard.run(ctx, page, job, profile, ats, log, resume=True)
                await captcha.assist(page, log, where="before Submit")
                await submit.click()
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
        extra["blocker_reason"] = f"Applier error: {type(e).__name__}: {str(e)[:200]}"
        log.append(extra["blocker_reason"])
        import traceback
        log.append("trace " + " <- ".join(f"{fr.name}:{fr.lineno}" for fr in reversed(traceback.extract_tb(e.__traceback__)[-4:])))
        status = "NEEDS_YOU"
    finally:
        if not page.is_closed():
            await page.close()
    extra.setdefault("ats", ats)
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
        profile["_job"] = {"company": job["company"], "title": job["title"], "ats": job.get("ats") or ""}   # for tailored short answers
        profile.pop("_gh_emp_block", None)
        profile.pop("_wd_fallback_exp", None)      # per-job: never carry the fallback job over from the previous application
        try:
            status, extra = await asyncio.wait_for(apply_one(ctx, job, profile, live), timeout=JOB_TIMEOUT_S)
        except asyncio.TimeoutError:
            status, extra = "NEEDS_YOU", {"blocker_reason": f"Job took longer than {JOB_TIMEOUT_S // 60} minutes and was stopped — "
                                                            "check the portal (a draft may be saved; if you see a Submit confirmation, it was sent)"}
            for pg in list(ctx.pages)[1:]:
                try:
                    await pg.close()
                except Exception:
                    pass
        attempted += 1
        if status == "NEEDS_VISIBLE":
            job["_why"] = extra.get("blocker_reason") or ""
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
            db.update_job(j["id"], status="NEEDS_YOU", blocker_reason=why)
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


async def _main(a):
    db.init_db()
    if a.approvals or a.approve:
        if a.approve:
            approve_site(a.approve)
        print("Site types approved for --live:", ", ".join(sorted(approved_sites())))
        return
    async with async_playwright() as pw:
        ids = [int(x) for x in a.ids.split(",") if x.strip()] if a.ids else None
        await run_applier_passes(pw, live=not a.dry_run, job_id=a.job, limit=a.limit, ids=ids)
        await sync_email_status(pw, print)


async def sync_email_status(pw, log):
    """After a run: update interview / assessment / rejection status from Gmail (never fails the run)."""
    try:
        import email_tracker
        await email_tracker.sync_standalone(email_tracker.first_run_days(), log=log, pw=pw)
    except Exception as e:
        log(f"[mail] status sync skipped: {type(e).__name__}: {str(e)[:150]}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="fill but never submit (for testing a new site)")
    mode.add_argument("--live", action="store_true", help="click Submit on clean forms (the default)")
    ap.add_argument("--job", type=int, help="apply to a single job id")
    ap.add_argument("--ids", help="comma-separated job ids to apply to (only these)")
    ap.add_argument("--limit", type=int, default=MAX_APPLY_PER_RUN)
    ap.add_argument("--approve", metavar="SITE", help="approve a site type for --live (e.g. workday, icims, site:careers.ibm.com)")
    ap.add_argument("--approvals", action="store_true", help="list site types approved for --live")
    asyncio.run(_main(ap.parse_args()))

"""Sign-in / CAPTCHA hand-off: you solve the CAPTCHA or finish the login, Hiko carries on with the application.

"Solve it now" on a Needs Me job starts `applier.py --handoff <job id>`: ONE visible Chrome window for that ONE job. The
applier fills the form up to the wall, waits here until you have cleared it, and then resumes in the same browser session.
Everything else (dry-run / live, approved sites, daily cap, exclusions, duplicate check) is the applier's usual path.

Hiko only watches: it never clicks or solves a CAPTCHA and never types into an MFA or identity-provider page. Without a hand-off
session (every scheduled run, Run now, Re-run all) each hook below does nothing and the job goes to Needs Me at once.

States (table `handoffs`, moves guarded by MOVES):
    starting -> waiting -> solved -> resuming -> (waiting again | done);  timed_out / cancelled / failed end it early
"""
import asyncio
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import db
from ats.core import CONFIRM_RX, Blocked, hard_blockers, scan
from config import DAILY_LIVE_CAP, HANDOFF_TIMEOUT_S

MOVES = {
    "starting": ("waiting", "done", "cancelled", "failed"),
    "waiting": ("solved", "timed_out", "cancelled", "failed"),
    "solved": ("resuming", "cancelled", "failed"),
    "resuming": ("waiting", "done", "cancelled", "failed"),
    "done": (), "timed_out": (), "cancelled": (), "failed": (),
}
ACTIVE = tuple(s for s, to in MOVES.items() if to)
MAX_WAITS = 6             # walls per hand-off: a site that keeps asking is given up on
POLL_S = 1.0
SETTLE_S = 3.0            # the wall must stay gone this long (logins hop through several pages)
START_GRACE_S = 60        # a hand-off whose process never reported in is dead after this
UNCONFIRMED = "Submit was clicked during a hand-off — application NOT confirmed (check manually, do NOT resubmit)"
ANSWERS_FIRST_RX = re.compile(r"^(Required question not covered|Work-authorization question|Visa sponsorship question)", re.I)
SIGN_IN_NEEDED = "Sign-in needed — finish it in the open Chrome window"
# reasons raised by the sign-in code (ats/accounts, wizard, workday, google_sso, email_verify) that a person can clear
SIGN_IN_RX = re.compile(
    r"^(Could not sign in|Sign-in (to|page|needed)|Portal (sign-in|account|sent)|Workday (sent|account|sign-in)|"
    r"Google (sign-in|session|is asking)|Unrecognized sign-in|Found a password form|This portal needs an account|"
    r"No verification (code|link)|Emailed verification|Account login required)|requires multi-factor|"
    r"says “(too many|maximum number of) ", re.I)


class Stopped(Blocked):
    """The hand-off itself ended (timed out, cancelled, window closed): never waited on again."""


# ---------------------------------------------------------------- stored state
def latest(job_ids=None) -> dict[int, dict]:
    """{job id: its newest hand-off}."""
    with db.connect() as c:
        rows = c.execute("SELECT * FROM handoffs WHERE id IN (SELECT MAX(id) FROM handoffs GROUP BY job_id)").fetchall()
    return {r["job_id"]: dict(r) for r in rows if job_ids is None or r["job_id"] in job_ids}


def get(hid: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM handoffs WHERE id=?", (hid,)).fetchone()
    return dict(r) if r else None


def move(hid: int, to: str, detail: str | None = None, deadline: str | None = None) -> bool:
    """Go to state `to` if the current state allows it. False = it didn't (e.g. you cancelled in the meantime)."""
    allowed = [s for s, nxt in MOVES.items() if to in nxt]
    if not allowed:
        return False
    with db.connect() as c:
        return c.execute(f"UPDATE handoffs SET state=?, detail=?, deadline=?, updated_at=? WHERE id=? AND state IN "
                         f"({','.join('?' * len(allowed))})", (to, detail, deadline, db.now(), hid, *allowed)).rowcount == 1


def begin(job_id: int) -> int | None:
    """Open a hand-off for this job. None when one is already active: there is one browser, so one at a time."""
    reap()
    try:
        with db.connect() as c:      # the unique index on active rows makes two quick clicks safe
            return c.execute("INSERT INTO handoffs (job_id, state, started_at, updated_at) VALUES (?,'starting',?,?)",
                             (job_id, db.now(), db.now())).lastrowid
    except sqlite3.IntegrityError:
        return None


def set_pid(hid: int, pid: int) -> bool:
    with db.connect() as c:
        return c.execute(f"UPDATE handoffs SET pid=? WHERE id=? AND state IN {ACTIVE}", (pid, hid)).rowcount == 1


def cancel(job_id: int) -> bool:
    h = latest([job_id]).get(job_id)
    return bool(h) and move(h["id"], "cancelled", "You cancelled it.")


def resume(job_id: int) -> bool:
    """You pressed "I've finished it": for when Hiko doesn't notice by itself. wait() still checks that a CAPTCHA is really gone."""
    h = latest([job_id]).get(job_id)
    return bool(h) and move(h["id"], "solved", h["detail"], h["deadline"])


def _command(pid: int | None) -> str:
    return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout if pid else ""


def process_alive(pid: int, job_id: int) -> bool:
    """Is this pid still OUR applier? (A finished child stays as a zombie, and pids are reused: check its command.)"""
    return re.search(rf"--handoff {job_id}\b", _command(pid)) is not None


def started_live(h: dict) -> bool | None:
    """The mode this hand-off was really started in (the dashboard's switch may have moved since). None = can't tell."""
    cmd = _command(h["pid"])
    return True if "--live" in cmd else False if "--dry-run" in cmd else None


def stage(h: dict) -> str:
    """What to show: filling -> you -> resuming -> submitting, or the final state."""
    if h["state"] == "waiting":
        return "you"
    if h["state"] in ACTIVE:
        return "submitting" if h["submitted"] else "filling" if h["state"] == "starting" else "resuming"
    return h["state"]


def reap() -> int:
    """Hand-offs whose process is gone (crash, reboot) -> failed. The job itself was never taken out of Needs Me."""
    with db.connect() as c:
        rows = c.execute(f"SELECT * FROM handoffs WHERE state IN {ACTIVE}").fetchall()
    n = 0
    for r in rows:
        if r["pid"]:
            dead = not process_alive(r["pid"], r["job_id"])
        else:
            dead = datetime.now(timezone.utc) - datetime.fromisoformat(r["started_at"]) > timedelta(seconds=START_GRACE_S)
        if dead:
            n += move(r["id"], "failed", "The hand-off stopped unexpectedly (its process is gone)."
                      + (" Submit had been clicked: check the site before doing anything else." if r["submitted"] else ""))
    return n


# ---------------------------------------------------------------- inside the applier process
class Session:
    """One running hand-off; lives on the browser context, which is how the hooks find it."""

    def __init__(self, hid: int, no_typing: bool = False, timeout: float | None = None):
        self.id, self.timeout = hid, HANDOFF_TIMEOUT_S if timeout is None else timeout
        self.no_typing = no_typing          # you sign in, Hiko doesn't try its portal password (again)
        self.submitted = self.waited_after_submit = False
        self.waits, self._human, self._since = 0, 0.0, None

    def human_seconds(self) -> float:
        return self._human + (time.monotonic() - self._since if self._since else 0)

    @property
    def waiting(self) -> bool:
        return self._since is not None

    def stopped(self, what: str, how: str) -> Stopped:
        if self.submitted:
            return Stopped(f"{UNCONFIRMED}: {how}")
        return Stopped(f"{what} — {how}. Press “Solve it now” to try again, or apply manually")

    async def wait(self, page, kind: str, what: str, gone, log: list) -> None:
        """Wait until `gone()` stays true for SETTLE_S. `what` starts the Needs Me reason if you don't get to it."""
        self.waits += 1
        if self.waits > MAX_WAITS:
            move(self.id, "failed", "The site kept asking for a sign-in or CAPTCHA.")
            raise self.stopped(what, f"the site asked again after {MAX_WAITS} tries")
        end = datetime.now(timezone.utc) + timedelta(seconds=self.timeout)
        if not move(self.id, "waiting", what, end.isoformat(timespec="seconds")):
            raise self.stopped(what, "you cancelled the hand-off")
        self.waited_after_submit |= self.submitted
        log.append(f"handoff waiting for you: {what}")
        try:
            await page.bring_to_front()
        except Exception:
            pass
        self._since, clear_since = time.monotonic(), None
        try:
            while True:
                state = get(self.id)["state"]
                if state not in ("waiting", "solved"):       # solved = you pressed "I've finished it" (resume)
                    raise self.stopped(what, "you cancelled the hand-off")
                open_pages = [p for p in page.context.pages if not p.is_closed() and p.url not in ("", "about:blank")]
                if not open_pages or (kind == "captcha" and page.is_closed()):
                    move(self.id, "failed", "The Chrome window was closed.")
                    raise self.stopped(what, "the window was closed before it was finished")
                try:
                    clear = await gone()
                except Exception:           # the page is navigating
                    clear = False
                if state == "solved":
                    if clear or kind != "captcha":           # a login still showing is simply waited for again
                        break
                    if not (move(self.id, "resuming") and
                            move(self.id, "waiting", f"{what} — Hiko still sees it, so it can't go on yet", end.isoformat(timespec="seconds"))):
                        raise self.stopped(what, "you cancelled the hand-off")
                now = time.monotonic()
                clear_since = (clear_since or now) if clear else None
                if clear and now - clear_since >= SETTLE_S:
                    break
                if now - self._since > self.timeout:
                    move(self.id, "timed_out", f"Not finished within {round(self.timeout / 60)} minutes.")
                    raise self.stopped(what, "it was not finished in time")
                await asyncio.sleep(POLL_S)
        finally:
            self._human += time.monotonic() - self._since
            self._since = None
        if not ((move(self.id, "solved", what) or get(self.id)["state"] == "solved") and move(self.id, "resuming", "Filling in the rest of the application.")):
            raise self.stopped(what, "you cancelled the hand-off")
        log.append("handoff cleared by you — carrying on")


def session(where) -> Session | None:
    """The hand-off this page / frame / context belongs to, or None (every ordinary run)."""
    where = getattr(where, "page", where) if not hasattr(where, "context") else where
    ctx = getattr(where, "context", where)
    return getattr(ctx, "__dict__", {}).get("_bot_handoff")


def refuse_typing(target) -> None:
    """Called before the portal password is typed: in a hand-off about a sign-in, that is your part."""
    s = session(target)
    if s and s.no_typing:
        raise Blocked(SIGN_IN_NEEDED)


async def load_while(page, url: str, work):
    """Hand-off: the job's page loads while `work` (building the résumé) runs. Returns work's result."""
    if session(page) is None:
        return await work
    load = asyncio.ensure_future(page.goto(url, wait_until="domcontentloaded"))
    try:
        result = await work
        try:
            await load
            page.__dict__["_bot_opened"] = url
        except Exception:
            pass                      # goto() below opens it again and reports what is wrong
        return result
    finally:
        if not load.done():
            load.cancel()
        await asyncio.gather(load, return_exceptions=True)


async def goto(page, url: str) -> None:
    """Open the job's page, unless load_while() just did."""
    if page.__dict__.pop("_bot_opened", None) != url:
        await page.goto(url, wait_until="domcontentloaded")


async def check_not_sent(target, log: list) -> None:
    """After a CAPTCHA on a filled page: did you press the site's own Submit? Then this job must never be sent again."""
    s = session(target)
    if CONFIRM_RX.search(await target.inner_text("body")):
        with db.connect() as c:
            c.execute("UPDATE handoffs SET submitted=1 WHERE id=?", (s.id,))
        s.submitted = True
        log.append("handoff the page says the application was sent while you had the window")
        raise Stopped(f"{UNCONFIRMED}: it looks like you submitted it yourself in the window")


async def _sign_in_showing(ctx) -> bool:
    """A login, MFA or identity-provider page in any tab / pop-up."""
    from ats.google_sso import idp_host
    from ats.wizard import MFA_RX
    for p in ctx.pages:
        if p.is_closed() or p.url in ("", "about:blank"):
            continue
        host = (urlsplit(p.url).hostname or "").lower()
        if host == "mail.google.com":
            continue
        if host == "accounts.google.com" or idp_host(p.url):
            return True
        for fr in p.frames:
            if re.search(r"accounts\.google\.com|recaptcha|hcaptcha|cloudflare", fr.url or ""):
                continue
            if await fr.locator("input[type=password]:visible").count():
                return True
        if MFA_RX.search((await p.inner_text("body"))[:1500]):
            return True
        # first half of a two-step login: only an e-mail / username box and a Sign in / Next button
        if await p.locator("input[type=email]:visible, input[autocomplete=username]:visible").count() and \
                await p.locator("input:visible:not([type=checkbox]):not([type=submit]):not([type=button]), select:visible, textarea:visible").count() <= 2 and \
                await p.get_by_role("button", name=re.compile(r"^\s*(sign ?in|log ?in|next|continue)\s*$", re.I)).count():
            return True
    return False


async def _wait_out(page, why: str, log: list) -> bool:
    """Wait for you to clear the wall named by `why`. False when it is not a CAPTCHA / sign-in wall or there is no hand-off."""
    s = session(page)
    if s is None or s.submitted:
        return False
    if "Bot-check" in why:
        async def gone():
            return "Bot-check" not in (await hard_blockers(page, allow_login=True) or "")
        await s.wait(page, "captcha", "CAPTCHA required (the site is checking for bots)", gone, log)
        return True
    if not SIGN_IN_RX.search(why):
        return False
    from ats.wizard import _fingerprint
    s.no_typing = True
    had, before = await _sign_in_showing(page.context), await _fingerprint(page)

    async def gone():
        if await _sign_in_showing(page.context):
            return False
        return had or page.is_closed() or await _fingerprint(page) != before
    await s.wait(page, "sign-in", f"Sign-in needed on {urlsplit(page.url).netloc}", gone, log)
    return True


async def clear_page_wall(page, why: str, log: list) -> bool:
    """One-page forms: True once you cleared the wall `why`."""
    return await _wait_out(page, why, log)


async def clear_wall(ctx, page, blocked: Blocked, log: list):
    """Multi-page portals: re-raises `blocked` unless you just cleared it. Returns (page, resume): go on where you left off, or
    open the application again when the login ended somewhere else (e.g. the portal's home page)."""
    page = ctx.__dict__.get("_bot_page") or page
    if isinstance(blocked, Stopped) or page.is_closed() or not await _wait_out(page, str(blocked), log):
        raise blocked
    from ats.google_sso import SSO_DOWN_KEY
    from ats.icims import form_target
    from ats.wizard import APPLICATION_FIELD_RX, NEXT_RX, _visible_button, settle
    ctx.__dict__.pop(SSO_DOWN_KEY, None)               # the school session works again
    if page.is_closed():
        page = [p for p in ctx.pages if not p.is_closed()][-1]
    await settle(page)
    form = await form_target(page)
    in_form = any(APPLICATION_FIELD_RX.search(f["label"]) for f in await scan(form)) or await _visible_button(form, NEXT_RX)
    if not in_form:
        ctx.__dict__["_bot_uploaded"] = set()          # a fresh form: the résumé goes in again
        log.append("handoff signed in — opening the application again")
    return page, bool(in_form)


WATCH_JS = """e => {
  const w = e.ownerDocument.defaultView, d = e.ownerDocument;
  const sent = () => {      // with the CAPTCHA box still empty the site refuses it: that was not a submission
    const t = [...d.querySelectorAll("[name='g-recaptcha-response'], [name='h-captcha-response'], [name='cf-turnstile-response']")];
    if (!t.length || t.some(x => (x.value || '').length > 20)) w.__hikoYouSubmitted = true;
  };
  e.addEventListener('click', sent, true);
  if (e.form) e.form.addEventListener('submit', sent, true);
}"""


async def watch_submit(ctx, submit) -> None:
    """The filled form is about to wait for you at its CAPTCHA: notice it if you press the site's own Submit."""
    if session(ctx):
        await submit.evaluate(WATCH_JS)


async def before_submit(ctx, target, submit, log: list) -> bool:
    """Right before the Submit click. True = you already submitted it in the window: don't click. The job is marked "not
    confirmed" first, so a crash or cancel from here on can never lead to a second submission."""
    s = session(ctx)
    if s is None:
        return False
    with db.connect() as c:
        ok = c.execute(f"UPDATE handoffs SET submitted=1 WHERE id=? AND state IN {ACTIVE}", (s.id,)).rowcount
        if ok:
            c.execute("UPDATE jobs SET blocker_reason=? WHERE id=(SELECT job_id FROM handoffs WHERE id=?)", (UNCONFIRMED, s.id))
    if not ok:
        raise s.stopped("Sign-in / CAPTCHA step", "you cancelled the hand-off")
    s.submitted = True
    try:
        done = await target.evaluate("() => !!window.__hikoYouSubmitted") or \
            (CONFIRM_RX.search(await target.inner_text("body")) and not await submit.is_visible())
    except Exception:
        done = False
    if done:
        s.waited_after_submit = True          # from here on Hiko only looks for the confirmation: no further Submit click of its own
        log.append("handoff you already submitted it in the window — not clicking Submit")
    return bool(done)


async def timed(coro, ctx, limit: float):
    """asyncio.wait_for for one job, except that in a hand-off your own time doesn't count and Cancel stops the job."""
    s = session(ctx)
    if s is None:
        return await asyncio.wait_for(coro, timeout=limit)
    task, t0 = asyncio.ensure_future(coro), time.monotonic()

    async def stop():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    while True:
        done, _ = await asyncio.wait({task}, timeout=min(POLL_S, limit))
        if done:
            return task.result()
        if not s.waiting and get(s.id)["state"] == "cancelled":
            await stop()
            return "NEEDS_YOU", {"blocker_reason": str(s.stopped("Sign-in / CAPTCHA step", "you cancelled the hand-off"))}
        if time.monotonic() - t0 - s.human_seconds() > limit:
            await stop()
            raise asyncio.TimeoutError


async def run(pw, job_id: int, live: bool, run_applier, open_context, log=print) -> None:
    """`applier.py --handoff ID` (started by the dashboard's button): the only place that opens a visible window for a job."""
    h = latest([job_id]).get(job_id)
    if not h or h["state"] != "starting" or not set_pid(h["id"], os.getpid()):
        log(f"[handoff] job {job_id}: no hand-off was requested on the dashboard (or it was cancelled)")
        return
    ctx, s = None, None

    def job():
        with db.connect() as c:
            return dict(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    j = job()
    try:
        if j["status"] != "NEEDS_YOU":
            move(h["id"], "failed", "This job is no longer in Needs Me.")
            return
        if live and db.live_applied_today() >= DAILY_LIVE_CAP:
            move(h["id"], "failed", f"Not started: today's limit of {DAILY_LIVE_CAP} live applications is reached.")
            return
        ctx = await open_context(pw, headless=False)
        s = Session(h["id"], no_typing=bool(SIGN_IN_RX.search(j["blocker_reason"] or "")))
        ctx.__dict__["_bot_handoff"] = s
        ctx.__dict__["_bot_visible_pass"] = True         # no dry-run review pause: the screenshot is on the dashboard
        await run_applier(ctx, live=live, log=log, jobs=[j])
        j = job()
        why = j["blocker_reason"] or j["filter_reason"] or "see the run log"
        if j["status"] == "APPLIED":
            db.update_job(job_id, blocker_reason=None)
            move(h["id"], "done", "Application submitted ✓")
        elif j["status"] == "DRY_RUN_READY":
            db.update_job(job_id, blocker_reason=None)
            move(h["id"], "done", "Form filled, not submitted: it is under Applied as “Ready”.")
        elif get(h["id"])["state"] == "starting" and ANSWERS_FIRST_RX.search(why):
            move(h["id"], "done", f"Stopped before the CAPTCHA: the form has questions only you can answer. Answer them here, then try again: {why[:200]}")
        elif get(h["id"])["state"] == "resuming" and j["status"] == "NEEDS_YOU":
            move(h["id"], "done", f"Your part worked, but the application still needs you: {why[:200]}")
        else:
            move(h["id"], "failed", why[:240])
    except BaseException as e:
        move(h["id"], "failed", f"The hand-off stopped: {type(e).__name__}")
        raise
    finally:
        if ctx:
            try:
                await ctx.close()
            except Exception:
                pass                                     # you closed Chrome yourself
        log(f"[handoff] job {job_id}: {get(h['id'])['state']} — {get(h['id'])['detail']}")

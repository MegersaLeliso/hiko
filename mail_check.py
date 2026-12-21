"""On-demand email / application-status checks, independent of scheduled runs and of application browser runs.

Application runs (pipeline / applier / scraper / filter) and the digest's Gmail-web sending share one Chrome profile
(browser_session/), and only one process can hold a profile. Email checks therefore use their OWN profile
(browser_session_mail/, git-ignored) that holds just the Google/Gmail sign-in, so a check can run at any moment —
during an application run, before/after the digest, from the dashboard or the terminal — without waiting on or
disturbing anything else.

    Signing the mail profile in (once):
      * automatic: the first check that finds the shared profile idle copies ONLY its Google cookies into the mail
        profile (in memory, never written to logs or git), and the end of every application run does the same if needed
      * manual:    ./run.sh mail-login  (= python email_tracker.py --login: visible Chrome on the mail profile only;
                   sign in to Gmail, close it. Needed when the application browser's own Google sign-in has expired)

Only one email check runs at a time (file lock data/mail_check.lock): a second on-demand request is told a check is
already running; the digest waits for it briefly. Every check is recorded in table mail_checks (trigger, start/finish,
result, counts — no email content), which the dashboard and `python email_tracker.py --status` show.
"""
import asyncio
import fcntl
import os
import re
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import db
from ats.core import Blocked
from ats.email_verify import GMAIL_URL, SESSION_EXPIRED
from config import BROWSER_PROFILE_DIR, DATA_DIR, MAIL_PROFILE_DIR

LOCK_PATH = DATA_DIR / "mail_check.lock"
READY_MARKER = ".hiko_mail_ready"           # inside MAIL_PROFILE_DIR once Gmail opened signed-in there
# processes that use the SHARED application profile (email checks are deliberately not on this list)
MAIN_PROFILE_PROCS = r"(pipeline|applier|scraper|filter|digest)\.py"
GOOGLE_COOKIE_DOMAINS = ("google.com",)     # accounts.google.com, mail.google.com, .google.com
RELOGIN_CMD = "./run.sh mail-login"
MAIL_LOGIN_NEEDED = ("the email-check browser profile is not signed in to Gmail and the application browser is busy — "
                     f"it signs itself in when the current run ends, or Re-login Gmail now: {RELOGIN_CMD}")
# the application browser is idle but its own Google session no longer opens Gmail: nothing valid to copy
MAIL_SIGNED_OUT = ("Gmail sign-in has expired: the application browser's Google session no longer opens Gmail, so the "
                   "email-check profile can't copy it (an expired school SSO sign-in does this). "
                   f"Re-login Gmail: {RELOGIN_CMD} (a Chrome window opens on the email-check profile only; sign in, "
                   "then close it)")

# a failed check whose note is about the Gmail sign-in (new and older wordings): the dashboard shows the re-login hint
SIGNIN_PROBLEM_RX = re.compile(r"not signed in to gmail|sign-?in has expired|signed out|session (has )?expired|"
                              r"--login|mail-login", re.I)

MAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_checks (         -- one row per email/status check (no email content stored)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger     TEXT NOT NULL,                    -- dashboard | cli | digest | after-run
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL,                    -- running | ok | failed
    pid         INTEGER,
    days        INTEGER,
    emails      INTEGER,
    changed     INTEGER,
    note        TEXT
);
"""


class MailCheckBusy(Exception):
    """Another email check holds the lock."""


# ---------------------------------------------------------------- bookkeeping
_INITED: set[str] = set()


def init():
    """Once per process and database (the dashboard polls status every few seconds)."""
    if str(db.DB_PATH) in _INITED:
        return
    db.init_db()
    with db.connect() as c:
        c.executescript(MAIL_SCHEMA)
    _INITED.add(str(db.DB_PATH))


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _start_row(trigger: str, days: int) -> int:
    with db.connect() as c:
        return c.execute("INSERT INTO mail_checks (trigger, started_at, status, pid, days) VALUES (?,?,?,?,?)",
                         (trigger, db.now(), "running", os.getpid(), days)).lastrowid


def _finish_row(rid: int, status: str, stats: dict | None = None, note: str = ""):
    stats = stats or {}
    with db.connect() as c:
        c.execute("UPDATE mail_checks SET finished_at=?, status=?, emails=?, changed=?, note=? WHERE id=?",
                  (db.now(), status, stats.get("emails"), stats.get("changed"), note[:1000], rid))  # errors only, never email content


def recent_checks(n: int = 5) -> list[dict]:
    """Newest first. A 'running' row whose process is gone (crash, reboot, killed) is reported as 'interrupted'."""
    init()
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM mail_checks ORDER BY id DESC LIMIT ?", (n,))]
    for r in rows:
        if r["status"] == "running" and not _alive(r["pid"]):
            r["status"] = "interrupted"
    return rows


def last_check() -> dict | None:
    rows = recent_checks(1)
    return rows[0] if rows else None


def last_success() -> dict | None:
    init()
    with db.connect() as c:
        r = c.execute("SELECT * FROM mail_checks WHERE status='ok' ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def default_days() -> int:
    """Look back far enough to cover the gap since the last successful check (3..14 days; 14 the first time)."""
    init()
    with db.connect() as c:
        last = c.execute("SELECT MAX(t) FROM (SELECT MAX(finished_at) t FROM mail_checks WHERE status='ok' "
                         "UNION ALL SELECT MAX(processed_at) FROM email_outcomes)").fetchone()[0]
    if not last:
        return 14
    gap = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 86400
    return max(3, min(14, int(gap) + 2))


# ---------------------------------------------------------------- lock
@contextmanager
def mail_lock(path: Path | None = None):
    """Non-blocking exclusive lock; raises MailCheckBusy if another check holds it. Released on exit or process death."""
    path = Path(path or LOCK_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MailCheckBusy("an email check is already running") from None
        yield
    finally:
        fh.close()


def check_running() -> bool:
    """Read-only: is a check in progress (a 'running' row whose process is alive)? Never touches the lock, so status
    polling can't make a starting check think it is busy."""
    init()
    with db.connect() as c:
        pids = [r[0] for r in c.execute("SELECT pid FROM mail_checks WHERE status='running'")]
    return any(_alive(p) for p in pids)


async def _acquire(wait: float):
    """Async version with an optional wait (the digest waits for an on-demand check to finish)."""
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        cm = mail_lock()
        try:
            cm.__enter__()
            return cm
        except MailCheckBusy:
            if asyncio.get_running_loop().time() >= deadline:
                raise
        await asyncio.sleep(2)


# ---------------------------------------------------------------- profiles
def mail_profile_ready() -> bool:
    return (Path(MAIL_PROFILE_DIR) / READY_MARKER).exists()


def _set_ready(ok: bool):
    marker = Path(MAIL_PROFILE_DIR) / READY_MARKER
    if ok:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(db.now())
    else:
        marker.unlink(missing_ok=True)


def _other_main_profile_pids() -> set[int]:
    r = subprocess.run(["pgrep", "-f", MAIN_PROFILE_PROCS], capture_output=True, text=True)
    mine = {os.getpid(), os.getppid()}
    return {int(x) for x in r.stdout.split() if x.strip().isdigit()} - mine


def main_profile_free() -> bool:
    """The shared application profile may be opened briefly: no Chrome holds it and no OTHER bot process is running
    (the process calling this — e.g. the applier at the end of its own run — doesn't count)."""
    from browser import profile_in_use
    return not profile_in_use(BROWSER_PROFILE_DIR) and not _other_main_profile_pids()


async def _gmail_signed_in(ctx) -> bool:
    tab = await ctx.new_page()
    try:
        await tab.goto(GMAIL_URL, wait_until="domcontentloaded")
        await tab.wait_for_timeout(2_000)
        return "mail.google.com" in tab.url
    finally:
        await tab.close()


async def seed(pw, log=print) -> str:
    """Copy only the Google sign-in cookies from the idle shared profile into the mail profile, then confirm Gmail
    opens there. Cookies stay in memory; nothing is logged.
    Returns "ok", "busy" (shared profile in use), "no-google" (it has no Google sign-in) or "signed-out" (its Google
    session no longer opens Gmail)."""
    from browser import open_context
    if not main_profile_free():
        return "busy"
    main = await open_context(pw, headless=True)
    try:
        cookies = [c for c in await main.cookies() if c.get("domain", "").lstrip(".").endswith(GOOGLE_COOKIE_DOMAINS)]
    finally:
        await main.close()
    if not cookies:
        log(f"[mail] the application profile has no Google sign-in to copy (Re-login Gmail: {RELOGIN_CMD})")
        return "no-google"
    mail = await open_context(pw, headless=True, profile_dir=MAIL_PROFILE_DIR)
    try:
        await mail.add_cookies(cookies)
        ok = await _gmail_signed_in(mail)
    finally:
        await mail.close()
    _set_ready(ok)
    log("[mail] email-check profile signed in from the application profile" if ok else
        f"[mail] copied Google sign-in did not open Gmail in the email-check profile (Re-login Gmail: {RELOGIN_CMD})")
    return "ok" if ok else "signed-out"


async def seed_from_main(pw, log=print) -> bool:
    return await seed(pw, log) == "ok"


def _login_needed(reason: str) -> Blocked:
    return Blocked(MAIL_LOGIN_NEEDED if reason == "busy" else MAIL_SIGNED_OUT)


# ---------------------------------------------------------------- the check
async def _sync_in_mail_profile(pw, days: int, dry: bool, log) -> dict:
    import email_tracker
    from browser import open_context
    reason = "busy"
    for attempt in range(2):
        if not mail_profile_ready():
            reason = await seed(pw, log)
            if reason != "ok":
                raise _login_needed(reason)
        ctx = await open_context(pw, headless=True, profile_dir=MAIL_PROFILE_DIR)
        try:
            return await email_tracker.sync(ctx, days=days, dry=dry, log=log)
        except Blocked as e:
            if str(e) != SESSION_EXPIRED or attempt:
                raise
            _set_ready(False)            # Gmail signed out in the mail profile: re-seed once if possible
            log("[mail] email-check profile was signed out — refreshing its sign-in")
        finally:
            await ctx.close()
    raise _login_needed(reason)


async def run_check(trigger: str, days: int | None = None, dry: bool = False, log=print, wait: float = 0, pw=None) -> dict:
    """One email/status check. Raises MailCheckBusy if another check is running (after waiting up to `wait` s),
    Blocked if Gmail isn't reachable signed-in; otherwise returns the sync stats. Always records a mail_checks row."""
    init()
    lock = await _acquire(wait)
    try:
        days = days or default_days()
        rid = _start_row(trigger, days)
        try:
            if pw is not None:
                st = await _sync_in_mail_profile(pw, days, dry, log)
            else:
                from playwright.async_api import async_playwright
                async with async_playwright() as p:
                    st = await _sync_in_mail_profile(p, days, dry, log)
        except BaseException as e:
            _finish_row(rid, "failed", note=str(e) if isinstance(e, Blocked) else f"{type(e).__name__}: {str(e)[:800]}")
            raise
        _finish_row(rid, "ok", st, f"last {days} days" + (" (dry run, nothing saved)" if dry else ""))
        return st
    finally:
        lock.__exit__(None, None, None)


async def login():
    """Visible Chrome on the mail profile only (the application profile is untouched, so this works mid-run)."""
    from playwright.async_api import async_playwright
    from browser import open_context
    with mail_lock():
        async with async_playwright() as p:
            ctx = await open_context(p, headless=False, profile_dir=MAIL_PROFILE_DIR)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(GMAIL_URL)
            print("Sign in to Gmail in the window that just opened (email checks only), then close the window.", flush=True)
            while ctx.pages:
                await asyncio.sleep(1)
            ok = bool({c["name"] for c in await ctx.cookies("https://mail.google.com")} & {"SID", "__Secure-1PSID", "OSID"})
            await ctx.close()
    _set_ready(ok)
    print("email-check profile:", "signed in" if ok else "NOT signed in", flush=True)

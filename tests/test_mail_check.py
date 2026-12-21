"""Independent email/status checks (mail_check.py): own browser profile, own lock, recorded runs, never blocked by or
blocking application runs. Throwaway DB + temp profile dirs; the browser and Gmail are stubbed — nothing is opened."""
import asyncio, os, re, subprocess, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db
TMP = Path(tempfile.mkdtemp())
db.DB_PATH = TMP / "test_jobs.db"                                  # never touch data/jobs.db
import browser, digest, email_tracker, mail_check
from ats.core import Blocked
from ats.email_verify import SESSION_EXPIRED

mail_check.MAIL_PROFILE_DIR = TMP / "mail_profile"
mail_check.BROWSER_PROFILE_DIR = TMP / "main_profile"
mail_check.LOCK_PATH = TMP / "mail_check.lock"
mail_check._other_main_profile_pids = lambda: set()               # ignore real bot processes on this machine
(TMP / "main_profile").mkdir()

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


def hold_main_profile(pid: int | None):
    """Simulate Chrome holding (or a crash leaving) the shared application profile's SingletonLock."""
    lock = TMP / "main_profile" / "SingletonLock"
    lock.unlink(missing_ok=True)
    if pid is not None:
        os.symlink(f"test-host-{pid}", lock)


# ---- stubs for Playwright contexts and the Gmail sync
opened: list[str] = []
added: list[dict] = []
sync_results: list = []                   # each item: stats dict, or an exception to raise


class FakeCtx:
    def __init__(self, profile):
        self.profile = profile

    async def close(self):
        pass

    async def cookies(self, *_):
        return [{"name": "SID", "domain": ".google.com", "value": "x"}, {"name": "jr", "domain": "jobright.ai", "value": "y"}]

    async def add_cookies(self, cookies):
        added.extend(cookies)


async def fake_open_context(pw, headless, profile_dir=None):
    opened.append("mail" if profile_dir == mail_check.MAIL_PROFILE_DIR else "main")
    return FakeCtx(profile_dir)


async def fake_sync(ctx, days=3, dry=False, log=print):
    r = sync_results.pop(0)
    if isinstance(r, BaseException):
        raise r
    return r


async def fake_signed_in(ctx):
    return True


browser.open_context = fake_open_context
email_tracker.sync = fake_sync
mail_check._gmail_signed_in = fake_signed_in
PW = object()                             # run_check passes it through; never used by the stubs
quiet = lambda *_: None


def check(**kw):
    return asyncio.run(mail_check.run_check(kw.pop("trigger", "cli"), log=quiet, pw=PW, **kw))


# ---- profile_in_use reads Chrome's SingletonLock
hold_main_profile(None)
ok(not browser.profile_in_use(TMP / "main_profile"), "no SingletonLock -> profile free")
hold_main_profile(os.getpid())
ok(browser.profile_in_use(TMP / "main_profile"), "SingletonLock with a live pid -> profile in use")
dead = subprocess.Popen([sys.executable, "-c", "pass"]); dead.wait()
hold_main_profile(dead.pid)
ok(not browser.profile_in_use(TMP / "main_profile"), "stale SingletonLock (dead pid) -> profile free")

# ---- email checks are not counted as application-browser users, and don't wait on them
ok(not re.search(mail_check.MAIN_PROFILE_PROCS, "python -u email_tracker.py --trigger dashboard"),
   "dashboard busy-check ignores email checks")
ok(not re.search(digest.BOT_PROCS, "python email_tracker.py --trigger cli"), "digest busy-check ignores email checks")
ok(all(re.search(mail_check.MAIN_PROFILE_PROCS, f"python {p}.py") for p in ("pipeline", "applier", "scraper", "filter", "digest")),
   "dashboard still sees every shared-profile user")

# ---- mail profile not signed in + application browser busy: clear message, shared profile never opened
hold_main_profile(os.getpid())
opened.clear()
try:
    check()
    ok(False, "unseeded + busy should raise")
except Blocked as e:
    ok(mail_check.RELOGIN_CMD in str(e) and "busy" in str(e), "unseeded + busy -> explains re-login / waits for run end")
ok(opened == [], "busy shared profile was not touched")
ok(mail_check.last_check()["status"] == "failed", "failed check is recorded")

# ---- application browser free: seeds Google cookies only, then checks in the mail profile
hold_main_profile(None)
opened.clear()
sync_results[:] = [{"emails": 2, "changed": 1, "receipts": 0, "unmatched": 3}]
st = check(trigger="dashboard")
ok(st["changed"] == 1, "check returns sync stats")
ok(opened == ["main", "mail", "mail"], "seed reads shared profile once, then works only in the mail profile")
ok(mail_check.mail_profile_ready(), "mail profile marked signed in after seeding")
ok([c["domain"] for c in added] == [".google.com"], "only Google sign-in cookies are copied")
r = mail_check.last_check()
ok(r["status"] == "ok" and r["trigger"] == "dashboard" and r["emails"] == 2 and r["changed"] == 1 and r["finished_at"],
   "successful check recorded with trigger, counts and finish time")

# ---- THE point: an application run holding the shared profile does not block an on-demand check
hold_main_profile(os.getpid())
opened.clear()
sync_results[:] = [{"emails": 0, "changed": 0, "receipts": 0, "unmatched": 0}]
check()
ok(opened == ["mail"], "check runs during an application run, without opening the shared profile")
ok(mail_check.last_check()["status"] == "ok", "...and succeeds")

# ---- Gmail signed out in the mail profile: re-seed once when the shared profile is free, then retry
hold_main_profile(None)
opened.clear()
sync_results[:] = [Blocked(SESSION_EXPIRED), {"emails": 1, "changed": 0, "receipts": 1, "unmatched": 0}]
check()
ok(opened == ["mail", "main", "mail", "mail"], "expired mail session -> re-seed and retry once")
hold_main_profile(os.getpid())
sync_results[:] = [Blocked(SESSION_EXPIRED)]
try:
    check()
    ok(False, "expired + busy should raise")
except Blocked as e:
    ok(mail_check.RELOGIN_CMD in str(e), "expired mail session while app run is busy -> asks for re-login, no retry loop")
ok(not mail_check.mail_profile_ready(), "expired session clears the signed-in marker")
mail_check._set_ready(True)

# ---- application browser idle, but ITS Google session no longer opens Gmail: say so (not "busy") and how to re-login
mail_check._set_ready(False)
hold_main_profile(None)
mail_check._gmail_signed_in = lambda ctx: asyncio.sleep(0, result=False)
opened.clear()
try:
    check()
    ok(False, "signed-out shared profile should raise")
except Blocked as e:
    ok(str(e) == mail_check.MAIL_SIGNED_OUT, "idle but signed out -> “Gmail sign-in has expired”")
    ok("busy" not in str(e) and mail_check.RELOGIN_CMD in str(e), "…not blamed on a busy browser; names the re-login command")
ok(opened == ["main", "mail"], "tried the copy once, never synced")
ok(not mail_check.mail_profile_ready(), "mail profile stays marked not signed in")
ok(mail_check.last_check()["note"] == mail_check.MAIL_SIGNED_OUT, "full message recorded for the dashboard")
mail_check._gmail_signed_in = fake_signed_in
_cookies = FakeCtx.cookies
async def no_google(self, *_):
    return [{"name": "jr", "domain": "jobright.ai", "value": "y"}]
FakeCtx.cookies = no_google
try:
    check()
    ok(False, "no Google sign-in should raise")
except Blocked as e:
    ok(str(e) == mail_check.MAIL_SIGNED_OUT, "application profile without any Google sign-in -> re-login message")
FakeCtx.cookies = _cookies
mail_check._set_ready(True)

# ---- dashboard: the full error (never clipped) and the Re-login Gmail hint; tabs unaffected
from fastapi.testclient import TestClient
from markupsafe import escape
import dashboard
client = TestClient(dashboard.app)
html = client.get("/partials/mail-status").text
ok(str(escape(mail_check.MAIL_SIGNED_OUT)) in html, "dashboard shows the whole error text")
ok("Re-login Gmail:" in html and "<code>./run.sh mail-login</code>" in html, "dashboard shows the Re-login Gmail hint")
with db.connect() as c:
    c.execute("INSERT INTO mail_checks (trigger, started_at, finished_at, status, note) VALUES ('cli', ?, ?, 'failed', ?)",
              (db.now(), db.now(), "TimeoutError: Page.goto: Timeout 30000ms exceeded while opening " + "x" * 120))
html = client.get("/partials/mail-status").text
ok("x" * 120 in html, "a long non-sign-in error is shown in full too")
ok("Re-login Gmail:" not in html, "…without the re-login hint")
with db.connect() as c:
    c.execute("INSERT INTO mail_checks (trigger, started_at, finished_at, status, note, emails, changed) "
              "VALUES ('cli', ?, ?, 'ok', 'last 3 days', 4, 0)", (db.now(), db.now()))
html = client.get("/partials/mail-status").text
ok("Last email check" in html and "Re-login Gmail:" not in html, "successful check: no error, no hint")
ok(all(client.get(f"/partials/tab/{t}").status_code == 200 for t in ("needs", "applied")), "Needs Me / Applied tabs still load")

# ---- one check at a time: a second request is refused immediately, or waits when asked to
holder = subprocess.Popen([sys.executable, "-c",
                           "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); time.sleep(1.5)",
                           str(mail_check.LOCK_PATH)], stdout=subprocess.PIPE, text=True)
holder.stdout.readline()
n_before = len(mail_check.recent_checks(50))
t0 = time.time()
try:
    check()
    ok(False, "second concurrent check should be refused")
except mail_check.MailCheckBusy:
    ok(time.time() - t0 < 1, "concurrent on-demand check refused at once (no waiting)")
ok(len(mail_check.recent_checks(50)) == n_before, "refused check leaves no record")
sync_results[:] = [{"emails": 0, "changed": 0, "receipts": 0, "unmatched": 0}]
check(trigger="digest", wait=10)
ok(time.time() - t0 >= 1 and mail_check.last_check()["trigger"] == "digest", "digest waits for a running check, then checks")
holder.wait()

# ---- status reporting
mail_check._start_row("cli", 3)           # simulate a check whose process died mid-way (pid is ours: alive)
ok(mail_check.check_running(), "running row with live pid -> check in progress")
with db.connect() as c:
    c.execute("UPDATE mail_checks SET pid=? WHERE status='running'", (dead.pid,))
ok(not mail_check.check_running(), "running row whose process died -> not in progress")
ok(mail_check.last_check()["status"] == "interrupted", "...and shown as interrupted")
ok(mail_check.last_success()["trigger"] == "digest", "last successful check still reported")
with mail_check.mail_lock():
    try:
        with mail_check.mail_lock():
            ok(False, "lock must be exclusive")
    except mail_check.MailCheckBusy:
        ok(True, "lock is exclusive within one process too")

# ---- look-back window covers the gap since the last successful check
with db.connect() as c:
    c.execute("DELETE FROM mail_checks"); c.execute("DELETE FROM email_outcomes")
ok(mail_check.default_days() == 14, "first check ever backfills 14 days")
with db.connect() as c:
    c.execute("INSERT INTO mail_checks (trigger, started_at, finished_at, status) VALUES ('cli', ?, ?, 'ok')",
              ("2000-01-01T00:00:00+00:00",) * 2)
ok(mail_check.default_days() == 14, "long gap capped at 14 days")
with db.connect() as c:
    c.execute("INSERT INTO mail_checks (trigger, started_at, finished_at, status) VALUES ('cli', ?, ?, 'ok')", (db.now(),) * 2)
ok(mail_check.default_days() == 3, "recent check -> 3-day window")

print("\nall mail-check tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

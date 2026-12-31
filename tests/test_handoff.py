"""Sign-in / CAPTCHA hand-off: triage of real reasons, guarded states, dead processes, dashboard routes, and local pages where a
script plays the student. Headless only, example profile, throwaway DB; no network, no window, no AI."""
import asyncio, copy, json, os, subprocess, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
TMP = Path(tempfile.mkdtemp())
db.DB_PATH = TMP / "test_jobs.db"          # never touch data/jobs.db
import applier, config, dashboard, handoff
from ats import accounts, captcha, core
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


CAPTCHA = "CAPTCHA required — apply manually"
GAVE_UP = "Could not sign in / create a portal account after 3 tries — apply manually"
# ------------------------------------------------------------------ triage (texts from the Needs Me queue)
KINDS = {
    f"{GAVE_UP} (page says: “THE EMAIL ADDRESS IS ALREADY ASSOCIATED TO A PENDING APPLICATION. PLEASE LOGIN TO COMPLETE THE APPLICATION.”)": "account",
    f"{GAVE_UP} (page says: “Drag and drop your file here or browse your files”)": "resume",
    f"{GAVE_UP} (page says: “Please complete all required fields and re-submit. The following fields require a valid input: Resume, Source, What is ”)": "stall",
    f"{GAVE_UP} (page says: “There are some errors, please correct them. Show details There are some errors, please correct them. Are you currently e”)": "stall",
    f"{GAVE_UP} (page says: “You have signed in Successfully”)": "stall",
    f"{GAVE_UP} (page says: “The username or password may be incorrect, or access might be restricted. Login Email Password Log in”)": "access",
    f"{GAVE_UP} (page says: “The action cannot be completed. The user name and password combination you entered does not correspond to a registered u”)": "access",
    f"{GAVE_UP} (page says: “Hmm...We don't recognize those credentials. Try again?”)": "access",
    GAVE_UP: "access", CAPTCHA: "access",
    "Portal account is locked (too many attempts) — sign in manually": "access",
    "Unrecognized sign-in page on jobs.dayforcehcm.com (“Already Have an Account?”) — no fields/buttons the bot can use; apply manually": "access",
    "CAPTCHA after Submit — application NOT confirmed (check manually, do NOT blindly resubmit)": "unconfirmed",
    handoff.UNCONFIRMED: "unconfirmed",
    "Required question not covered by profile: “Is your email already registered with us?”": "question",
    f"Work-authorization question — needs your answer: “Are you authorized to work?” | {GAVE_UP} (page says: “already registered”)": "visa",
}
for reason, want in KINDS.items():
    got = dashboard.blocker_kind(reason)[0]
    ok(got == want, f"{want:<11} <- {reason[-75:]!r}" + ("" if got == want else f" (got {got})"))
    if want == "account":
        ok(applier.rerun_skip(reason) == "waiting on an existing account", "   …and Re-run all leaves it alone")
ok(applier.rerun_skip("Required question not covered by profile: “Is your email already registered with us?”") is None, "a question with those words is still re-run")
for said, want in (("Email already exists", "account"), ("Drag and drop your file here", "resume"), ("You have signed in Successfully", "stall"),
                   ("Please complete all required fields and re-submit", "stall"), ("Wrong password", "access"), ("", "access")):
    why = accounts.give_up_reason("jobs.example", said)
    ok(dashboard.blocker_kind(why)[0] == want and not (want != "access" and why.startswith("Could not sign in")), f"new reason for {said!r}: {want}")
ok(dashboard.BLOCKER_KINDS[0][0] == "visa", "work authorization is still matched first")

# ------------------------------------------------------------------ states
db.init_db()
db.init_db()                               # migration is repeatable


def add(i, blocker=CAPTCHA, log="", url="https://portal.example/apply", company=None, status="NEEDS_YOU"):
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO jobs (id, source_url, company, title, status, blocker_reason, run_log, apply_url, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)", (i, f"s{i}", company or f"Co{i}", "Software Intern", status, blocker, log, url, db.now(), db.now()))


def job(i):
    with db.connect() as c:
        return dict(c.execute("SELECT * FROM jobs WHERE id=?", (i,)).fetchone())


def force(hid, state):
    with db.connect() as c:
        c.execute("UPDATE handoffs SET state=? WHERE id=?", (state, hid))


hid = handoff.begin(900)
bad = []
for a in handoff.MOVES:
    for b in handoff.MOVES:
        force(hid, a)
        if handoff.move(hid, b) != (b in handoff.MOVES[a]) or handoff.get(hid)["state"] != (b if b in handoff.MOVES[a] else a):
            bad.append((a, b))
ok(not bad, f"every state change is allowed or refused as listed {bad or ''}")
force(hid, "waiting")
ok(handoff.begin(901) is None, "one hand-off at a time")
ok(handoff.cancel(900) and handoff.get(hid)["state"] == "cancelled" and not handoff.cancel(900), "cancel works once")
# dead processes
hid = handoff.begin(900)
ok(handoff.reap() == 0, "just started, no pid yet: left alone")
with db.connect() as c:
    c.execute("UPDATE handoffs SET started_at='2026-01-01T00:00:00+00:00' WHERE id=?", (hid,))
ok(handoff.reap() == 1 and handoff.get(hid)["state"] == "failed", "never reported in: failed")
alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "applier.py", "--handoff", "900"])
hid = handoff.begin(900)
handoff.set_pid(hid, alive.pid)
force(hid, "waiting")
ok(handoff.reap() == 0, "live process: kept")
alive.kill()                               # not wait()ed yet: a zombie, as under the dashboard
for _ in range(50):
    if handoff.reap():
        break
    __import__("time").sleep(0.1)
ok(handoff.get(hid)["state"] == "failed" and "unexpectedly" in handoff.get(hid)["detail"], "crashed process (zombie): not stuck in waiting")
alive.wait()
hid = handoff.begin(900)
handoff.set_pid(hid, os.getpid())
ok(handoff.reap() == 1, "a reused pid (some other program) doesn't count as alive")

# ------------------------------------------------------------------ dashboard
add(1)
add(2, "CAPTCHA after Submit — application NOT confirmed (check manually, do NOT blindly resubmit)")
add(3, CAPTCHA, log="clicked Submit")
add(4, company="TikTok")
add(5, "Required question not covered by profile: “GPA”")
add(6, f"{GAVE_UP} (page says: “email already exists”)")
started = []
dashboard.running = lambda: False
dashboard.get_mode = lambda: "dry"
dashboard._proc = type("P", (), {"pid": 1, "poll": lambda self: 0})()
dashboard._start = lambda cmd, **k: started.append(cmd) or True
client = TestClient(dashboard.app, raise_server_exceptions=False)
page = client.get("/partials/tab/needs").text
ok(page.count("Solve it now</button>") == 1 and 'hx-post="/jobs/1/handoff"' in page, "the button is offered for the plain CAPTCHA job only")
row = page[page.index('id="handoff-1"'):][:900]
ok("hx-confirm" not in row and "nothing is submitted" in row, "no browser pop-up; the button says what will happen")
for i in (2, 3, 4, 5, 6):
    client.post(f"/jobs/{i}/handoff")
ok(not started, "possibly submitted, excluded, question and existing-account jobs are refused by the server too")
handoff.process_alive, real_alive = (lambda pid, job_id: True), handoff.process_alive
r = client.post("/jobs/1/handoff").text
ok(len(started) == 1 and started[0][1:] == ["--handoff", "1", "--dry-run"], "one job, current mode")
ok("Dry-run: nothing is submitted" in r and "SUBMITS" not in r and "data-since=" in r and "Fill the form" in r, "the card: steps, elapsed time and mode")
ok("every 2s" in r and "Cancel" in r and job(1)["status"] == "NEEDS_YOU", "live status with Cancel; the job stays in Needs Me")
ok("already using the browser" in client.post("/jobs/1/handoff").text or len(started) == 1, "a second click starts nothing")
ok("every 2s" in client.get("/partials/tab/needs").text, "reloading the page keeps the live status")
h = handoff.latest()[1]
handoff.move(h["id"], "waiting", "CAPTCHA required (reCAPTCHA)", "2026-12-30T23:00:00+00:00")
ok("Your turn" in client.get("/jobs/1/handoff").text and "06:00 PM" in client.get("/jobs/1/handoff").text, "waiting: says what to do and until when")
# the bar: the same hand-off on every tab; an unchanged poll replaces nothing
import re as _re
bar = client.get("/partials/handoff").text
poll = _re.search(r'hx-get="(/partials/handoff[^"]+)"', bar)[1].replace("&amp;", "&")
ok("Co1" in bar and "Your turn" in bar and 'data-stage="you"' in bar and "every 2s" in bar and f"hid={h['id']}" in poll, "the bar shows it on every tab")
ok(client.get(poll).status_code == 204, "nothing new: 204, so the page (and keyboard focus) is left alone")
card = _re.search(r'hx-get="(/jobs/1/handoff[^"]+)"', client.get("/jobs/1/handoff").text)[1]
ok(client.get(card).status_code == 204, "…the job's card too")
r = client.post("/jobs/1/handoff/resume")
ok(handoff.latest()[1]["state"] == "solved" and r.headers["hx-trigger-after-settle"] == "handoff-changed" and client.get(poll).status_code == 200, "“I've finished it”: passed on, the bar updates")
ok(not handoff.resume(1), "…once")
handoff.move(h["id"], "resuming")
with db.connect() as c:
    c.execute("UPDATE handoffs SET submitted=1 WHERE id=?", (h["id"],))
r = client.get(poll)
ok('data-stage="submitting"' in r.text and "Don't submit it yourself" in r.text and "resume</button>" not in r.text and "undo" in r.text, "Submit clicked: “Submitting”, no resume button, Cancel says it can't undo it")
with db.connect() as c:
    c.execute("UPDATE handoffs SET submitted=0 WHERE id=?", (h["id"],))
dashboard.get_mode = lambda: "live"
real_cmd, handoff._command = handoff._command, lambda pid: "applier.py --handoff 1 --dry-run"
ok("nothing is submitted" in client.get("/jobs/1/handoff").text, "the card shows the mode it was started in, not today's switch")
handoff._command = real_cmd
dashboard.get_mode = lambda: "dry"
r = client.post("/jobs/1/handoff/cancel").text
ok("every 2s" not in r and "You cancelled it" in r and "Solve it now" in r, "cancelled: polling stops, can be started again")
r = client.get(poll)
ok(r.headers["hx-trigger-after-settle"] == "handoff-finished" and "You cancelled it" in r.text and "Back to dashboard" in r.text and "every 2s" not in r.text
   and 'data-tab="needs"' in r.text, "ended: the bar keeps the result, tells the page and offers “Back to dashboard”")
ok("Co1" not in client.get("/partials/handoff").text, "a freshly loaded page shows no old result")
dashboard.db.live_applied_today, real_today = (lambda: 10**6), db.live_applied_today
dashboard.get_mode = lambda: "live"
ok("limit" in client.post("/jobs/1/handoff", data={"mode": "live"}).text and len(started) == 1, "live: the daily cap applies")
db.live_applied_today = real_today
idle = lambda: not [x for x in handoff.latest().values() if x["state"] in handoff.ACTIVE]
for sent in ({}, {"mode": "dry"}, {"ok": "live"}):
    r = client.post("/jobs/1/handoff", data=sent).text
    ok(len(started) == 1 and "Live mode now" in r and idle() and '"mode": "live"' in r, f"a page that didn't say Live can't start a Live hand-off {sent}")
ok("Live: submits" in r and "Open Chrome, then submit" not in client.get("/partials/tab/needs").text and "Live: submits" in client.get("/partials/tab/needs").text,
   "the button itself says that it submits; no second confirmation")
r = client.post("/jobs/1/handoff", data={"mode": "live"}).text
ok(len(started) == 2 and started[1][1:] == ["--handoff", "1", "--live"] and "Live mode:" in r, "live: one click starts it")
client.post("/jobs/1/handoff", data={"mode": "live"})
ok(len(started) == 2, "…a double click starts it once")
handoff.cancel(1)
started.pop()
dashboard.running = lambda: True
ok("already using the browser" in client.post("/jobs/1/handoff", data={"mode": "live"}).text and len(started) == 1, "not while another run uses the browser")
handoff.process_alive = real_alive
ok(config.VISIBLE_PASS is False and config.APPLY_HEADLESS is True, "ordinary runs still open no window")

# ------------------------------------------------------------------ in the browser
handoff.POLL_S, handoff.SETTLE_S, handoff.HANDOFF_TIMEOUT_S = 0.1, 0.4, 20      # nobody answers in a test: fail, never hang
PROFILE = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())
(TMP / "resume.pdf").write_bytes(b"%PDF-1.4")
applier.RESUME_PATH, applier.TAILOR_MODE, applier.SCREENSHOT_DIR = TMP / "resume.pdf", "off", TMP
applier.load_profile = lambda: copy.deepcopy(PROFILE)
import answers, browser
answers.RESUME_PATH, browser.ACTION_DELAY_RANGE = applier.RESUME_PATH, (0, 0.01)
applier.approved_sites = lambda: {"site:portal.example"}
# ------------------------------------------------------------------ voluntary self-ID follows the profile; BambooHR's date box
OPTS = {"Gender": ["Female", "Male", "Decline to answer"], "Are you Hispanic or Latino?": ["Yes", "No", "I do not wish to answer"],
        "Race": ["White", "Black or African American", "Asian", "Decline to self-identify"], "Disability Status": ["Yes, I have a disability", "No, I do not have a disability", "I do not want to answer"],
        "Veteran Status": ["Veteran", "Not a Veteran", "Decline to answer"]}


def self_id(req=False, **eeo):
    p, out = copy.deepcopy(PROFILE), []
    p["eeo_demographics"].update(eeo)
    for lab, opts in OPTS.items():
        r = answers.resolve({"label": lab, "kind": "select", "options": opts, "required": req, "value": "", "bid": "1"}, p)
        out.append(opts[i] if r.action == "choice" and (i := next((n for rx in r.value for n, o in enumerate(opts) if __import__("re").search(rx, o, 2)), None)) is not None else r.action)
    return out


NOPE = dict.fromkeys(("gender", "hispanic_or_latino", "race_ethnicity", "disability_status", "veteran_status"), "Decline to answer")
ok(self_id(**NOPE) == [o[-1] for o in OPTS.values()], f"“decline” in the profile picks each form's decline option {self_id(**NOPE)}")
SET = dict(gender="Female", hispanic_or_latino="No", race_ethnicity="Asian", disability_status="No, I do not have a disability", veteran_status="I am not a veteran")
ok(self_id(**SET) == ["Female", "No", "Asian", "No, I do not have a disability", "Not a Veteran"], f"definite answers are used as they are {self_id(**SET)}")
ok(self_id(**dict.fromkeys(NOPE, "")) == ["skip"] * 5 and self_id(req=True, **dict.fromkeys(NOPE, "")) == ["block"] * 5, "not set: left blank, or Needs Me when required; never guessed")
p_us = {**copy.deepcopy(PROFILE), "_job": {"title": "Software Engineer Intern, Summer 2027", "location": "Austin, TX, United States", "company": "X"}}
date = {"label": "Date Available", "kind": "text", "options": [], "required": True, "value": "", "bid": "1"}
ok(answers.resolve(date, p_us).value == PROFILE["availability"]["start_date"] and answers.resolve(date, {**p_us, "_job": {"title": "Software Engineer", "location": "Berlin", "company": "X"}}).action == "block",
   "“Date Available”: the approved start date for a U.S. summer internship, Needs Me for anything else")
CHECKBOX = '<iframe src="https://www.google.com/recaptcha/api2/anchor?k=1" width="304" height="78"></iframe><textarea name="g-recaptcha-response" style="display:none"></textarea>'
FORM = """<h1>Your application</h1><form onsubmit="return false"><label for="n">First Name *</label><input id="n" required>
<label for="e">Email *</label><input id="e" type="email" required>%s<button type="button" onclick="%s">Submit application</button></form>"""
COUNT = "fetch('/submitted', {method: 'POST'});"
THANKS = "document.body.innerHTML = '<h1>Thank you for applying</h1>'"
CHALLENGE = "const f = document.createElement('iframe'); f.id = 'ch'; f.width = 400; f.height = 500; f.src = 'https://www.google.com/recaptcha/api2/bframe?k=1'; document.body.append(f)"
PAGES = {
    "captcha": FORM % (CHECKBOX, COUNT + THANKS),
    "after": FORM % ("", COUNT + CHALLENGE),
    "login": """<h1>Sign in</h1><form onsubmit="return false"><input type="email" name="email"><input type="password" name="pw"><button>Sign in</button></form>""",
    "form": FORM % ("", COUNT + THANKS),
}

# a BambooHR-like posting: Apply button, form inside a wrapper named "search…", upload boxes all called "file-input", CAPTCHA far below the fold
PAGES["bamboo"] = """<title>Intern</title><h1>Intern</h1><button id=a onclick="setTimeout(() => { this.remove(); document.getElementById('f').hidden = false }, 300)">Apply for This Job</button>
<div class="job-search-results"><form id=f hidden onsubmit="return false">
<label>First Name * <input name=firstName required></label><label>Last Name * <input name=lastName required></label><label>Email * <input name=email required></label>
<div><div><input type=file aria-label="file-input"><input type=hidden name=coverLetterFileId></div></div>
<div><div><input type=file aria-label="file-input" required><input type=hidden name=resumeFileId></div></div>
<label>Gender <select name=g><option value=""></option><option>Female</option><option>Male</option><option>Decline to answer</option></select></label>
<label>Veteran Status <select name=v><option value=""></option><option>Veteran</option><option>Not a Veteran</option><option>Decline to answer</option></select></label>QUESTION
<div style="height:3000px"></div><iframe id=cap src="https://www.google.com/recaptcha/api2/anchor?k=1" width=300 height=78></iframe>
<textarea name="g-recaptcha-response" style="display:none"></textarea>
<button type=button id=s onclick="fetch('/submitted', {method: 'POST'}); AFTER">Submit Application</button></form></div>
<script>window.capClicks = 0; document.getElementById('cap').addEventListener('mousedown', () => capClicks++)</script>"""
THANKS = "document.body.innerHTML = '<h1>Thank you for applying!</h1>'"
PAGES["bamboo_q"] = PAGES["bamboo"].replace("QUESTION", "<label>What is the airspeed of a swallow? * <input name=q required></label>").replace("AFTER", THANKS)
PAGES["bamboo_slow"] = PAGES["bamboo"].replace("QUESTION", "").replace("AFTER", "")          # the site shows nothing after Submit
PAGES["bamboo"] = PAGES["bamboo"].replace("QUESTION", "").replace("AFTER", THANKS)
PAGES["pages"] = PAGES["bamboo"].replace("Submit Application</button>", "Next</button>").replace("fetch('/submitted', {method: 'POST'}); " + THANKS,
    "document.getElementById('f').outerHTML = '<form><label>City * <input name=city required></label><button type=button onclick=&quot;fetch(\\'/submitted\\'); document.body.innerHTML=\\'Thank you for applying\\'&quot;>Submit</button></form>'")


async def until(cond, secs=60):
    for _ in range(int(secs * 10)):
        if cond():
            return True
        await asyncio.sleep(0.1)
    return False


async def browser_checks():
    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)

        async def context(first, submits, asked):
            ctx = await b.new_context()

            async def serve(route):
                url = route.request.url
                if "google.com/recaptcha" in url:
                    return await route.fulfill(content_type="text/html", body="<p>captcha</p>")
                if url.endswith("/submitted"):
                    submits.append(url)
                    return await route.fulfill(body="ok")
                return await route.fulfill(content_type="text/html", body=PAGES[first] if "portal.example" in url else "")
            await ctx.route("**/*", serve)

            async def opener(pw, headless):
                asked.append(headless)
                return ctx
            return ctx, opener

        # ---- no hand-off: exactly as before
        ctx, _ = await context("captcha", [], [])
        page = await ctx.new_page()
        await page.goto("https://portal.example/apply")
        await page.wait_for_timeout(300)
        t0 = asyncio.get_running_loop().time()
        try:
            await captcha.assist(page, [])
            why = ""
        except core.Blocked as e:
            why = str(e)
        ok(why == CAPTCHA and asyncio.get_running_loop().time() - t0 < 2, "ordinary run: a CAPTCHA blocks at once, nobody is waited for")
        ok(not await handoff.clear_page_wall(page, "Account login required", []) and not await handoff.before_submit(ctx, page, None, []), "ordinary run: the other hooks do nothing")
        try:
            await handoff.clear_wall(ctx, page, core.Blocked(GAVE_UP), [])
            why = "swallowed"
        except core.Blocked as e:
            why = str(e)
        ok(why == GAVE_UP, "ordinary run: a sign-in blocker is passed on unchanged")

        # ---- waiting: time-out, cancel, closed window, own time not counted
        def fresh(timeout=60, no_typing=False):
            s = handoff.Session(handoff.begin(1), no_typing, timeout)
            handoff.set_pid(s.id, os.getpid())
            ctx.__dict__["_bot_handoff"] = s
            return s

        async def wall():
            try:
                return await captcha.assist(page, [])
            except handoff.Stopped as e:
                return str(e)
        s = fresh(timeout=0.5)
        r = await wall()
        ok("not finished in time" in r and handoff.get(s.id)["state"] == "timed_out" and dashboard.blocker_kind(r)[0] == "access" and applier.rerun_skip(r) == "CAPTCHA",
           "timed out: clear reason, still a CAPTCHA job")
        s = fresh()
        t = asyncio.ensure_future(wall())
        await until(lambda: handoff.get(s.id)["state"] == "waiting")
        handoff.cancel(1)
        ok("cancelled" in await t and handoff.get(s.id)["state"] == "cancelled", "cancelled while waiting")
        s = fresh()
        t = asyncio.ensure_future(wall())
        await until(lambda: handoff.get(s.id)["state"] == "waiting")
        handoff.resume(1)
        await until(lambda: "still sees it" in (handoff.get(s.id)["detail"] or ""))
        ok(not t.done() and handoff.get(s.id)["state"] == "waiting", "“I've finished it” with the CAPTCHA still there: not believed, keeps waiting")
        handoff.cancel(1)
        ok("cancelled" in await t, "…and Cancel still works")
        s = fresh()

        async def never():
            return False
        t = asyncio.ensure_future(s.wait(page, "sign-in", "Sign-in needed on x", never, []))
        await until(lambda: handoff.get(s.id)["state"] == "waiting")
        handoff.resume(1)
        await t
        ok(handoff.get(s.id)["state"] == "resuming", "“I've finished it” for a sign-in Hiko didn't notice: goes on")
        handoff.cancel(1)
        s = fresh()

        async def job_with_wall():
            return "NEEDS_YOU", {"blocker_reason": await wall()}
        t = asyncio.ensure_future(handoff.timed(job_with_wall(), ctx, 0.6))
        await asyncio.sleep(1.5)
        ok(not t.done(), "your time in the window doesn't count towards the job's time limit")
        await page.evaluate("document.querySelector('[name=g-recaptcha-response]').value = 'x'.repeat(40)")
        ok((await t)[1]["blocker_reason"] is True and handoff.get(s.id)["state"] == "resuming", "token filled in: noticed, solved, resuming")
        try:
            await handoff.timed(asyncio.sleep(30), ctx, 0.3)
            r = "ran on"
        except asyncio.TimeoutError:
            r = "stopped"
        ok(r == "stopped", "…while Hiko's own time still does")
        t = asyncio.ensure_future(handoff.timed(asyncio.sleep(30), ctx, 20))
        handoff.cancel(1)
        status, extra = await t
        ok(status == "NEEDS_YOU" and "cancelled" in extra["blocker_reason"] and dashboard.blocker_kind(extra["blocker_reason"])[0] == "access", "cancelled while Hiko was filling: stopped")

        class Btn:
            async def is_visible(self): return True
        try:
            await handoff.before_submit(ctx, page, Btn(), [])
            r = "submitted"
        except handoff.Stopped:
            r = "refused"
        ok(r == "refused" and job(1)["blocker_reason"] == CAPTCHA, "a cancelled hand-off can't click Submit any more")
        s = fresh()
        ok(await handoff.before_submit(ctx, page, Btn(), []) is False and applier.rerun_skip(job(1)["blocker_reason"]) == "possibly submitted",
           "the job is marked not-confirmed BEFORE Submit, so a crash can't lead to a second one")
        t = asyncio.ensure_future(handoff.timed(asyncio.sleep(30), ctx, 20))
        handoff.cancel(1)
        r = (await t)[1]["blocker_reason"]
        ok(applier.rerun_skip(r) == "possibly submitted" and dashboard.blocker_kind(r)[0] == "unconfirmed", "cancelled after Submit: do not resubmit")
        await page.reload()
        s = fresh()
        t = asyncio.ensure_future(wall())
        await until(lambda: handoff.get(s.id)["state"] == "waiting")
        await page.close()
        ok("window was closed" in await t and handoff.get(s.id)["state"] == "failed", "you closed the window: ends at once")
        # a sign-in job: Hiko leaves the password box to you
        s = fresh(no_typing=True)
        page = await ctx.new_page()
        await page.set_content(PAGES["login"])
        try:
            await accounts.password_auth(page, "student@example.edu", {}, [])
            r = ""
        except core.Blocked as e:
            r = str(e)
        ok(r == handoff.SIGN_IN_NEEDED and await page.evaluate("[...document.querySelectorAll('input')].every(i => !i.value)"), "sign-in job: Hiko types nothing into the login form")
        handoff.cancel(1)
        await ctx.close()

        # ---- whole flow through handoff.run and the real applier
        async def flow(i, first, blocker, student, live=True):
            submits, asked = [], []
            ctx, opener = await context(first, submits, asked)
            add(i, blocker)
            hid = handoff.begin(i)
            run = asyncio.ensure_future(handoff.run(pw, i, live, applier.run_applier, opener, log=lambda *_: None))
            waited = await until(lambda: run.done() or handoff.get(hid)["state"] == "waiting") and not run.done()
            if waited:
                await student(ctx.pages[-1], hid)
            await run
            return waited, submits, asked, handoff.get(hid), job(i)

        async def solve(page, hid):
            await page.evaluate("document.querySelector('[name=g-recaptcha-response]').value = 'x'.repeat(40)")

        async def log_in(page, hid):
            ok(await page.evaluate("[...document.querySelectorAll('input')].every(i => !i.value)"), "login page: untouched while you sign in")
            await page.evaluate("h => { document.body.innerHTML = h }", PAGES["form"])

        async def solve_after(page, hid):
            await page.evaluate("document.getElementById('ch').remove()")
        core.LIVE_CONFIRM_TIMEOUT_S = 3
        waited, submits, asked, h, j = await flow(11, "captcha", CAPTCHA, solve)
        ok(waited and len(submits) == 1 and j["status"] == "APPLIED" and h["state"] == "done", f"CAPTCHA before Submit: you solve it, Hiko submits once ({j['status']}, {h['detail']})")
        ok(asked == [False], "the hand-off is the one run that asks for a visible window")
        waited, submits, _, h, j = await flow(12, "login", GAVE_UP, log_in, live=False)
        ok(waited and not submits and j["status"] == "DRY_RUN_READY" and h["state"] == "done", f"login: you sign in, Hiko fills the form; dry-run submits nothing ({j['status']}, {j['blocker_reason']})")
        ok("fill" in (j["run_log"] or "") and "cleared by you" in j["run_log"], "…and the run log shows both parts")
        waited, submits, _, h, j = await flow(13, "after", CAPTCHA, solve_after)
        ok(waited and len(submits) == 1, f"CAPTCHA after Submit: waits for you, never clicks Submit a second time ({len(submits)})")
        ok(j["status"] == "NEEDS_YOU" and applier.rerun_skip(j["blocker_reason"], j["run_log"]) == "possibly submitted" and dashboard._handoff_refusal(j),
           f"…and without a confirmation it is never retried or offered again ({(j['blocker_reason'] or '')[:60]})")

        # ---- the form is filled BEFORE you are asked, and the CAPTCHA is on screen
        seen = {}

        async def look(page):
            seen.update(await page.evaluate("""() => { const v = n => document.querySelector(`[name=${n}]`), r = document.getElementById('cap').getBoundingClientRect(), f = document.querySelectorAll('[type=file]');
                return {name: v('firstName').value, mail: v('email').value, g: v('g').value, v: v('v').value, cover: f[0].files.length, cv: f[1].files.length,
                        on: r.top >= 0 && r.bottom <= innerHeight, clicks: capClicks} }"""))

        ctx, _ = await context("bamboo", [], [])
        add(20)
        st, ex = await applier.apply_one(ctx, {**job(20)}, copy.deepcopy({**PROFILE, "_job": {}}), True)
        ok(st == "NEEDS_YOU" and ex["blocker_reason"] == CAPTCHA and "fill " not in ex["run_log"], "ordinary run: a CAPTCHA still goes to Needs Me at once, nothing filled or waited for")
        await ctx.close()

        async def look_and_solve(page, hid):
            await look(page)
            await solve(page, hid)
        t0 = asyncio.get_running_loop().time()
        waited, submits, _, h, j = await flow(21, "bamboo", CAPTCHA, look_and_solve)
        ok(waited and seen.get("name") and seen["mail"] and seen["cv"] == 1 and seen["cover"] == 0, f"BambooHR-like form: name, e-mail and résumé are in before the CAPTCHA; the cover-letter box stays empty {seen or j['run_log']}")
        ok(seen.get("g") == "Decline to answer" and seen.get("v") == "Not a Veteran", "…and the voluntary questions, as set in the profile")
        ok(seen.get("on") and seen.get("clicks") == 0, "…the CAPTCHA is scrolled into view and was not touched")
        ok(len(submits) == 1 and j["status"] == "APPLIED" and "no form yet" not in j["run_log"], f"…you solve it, Hiko submits once ({j['status']}, {j['blocker_reason']})")

        async def solve_and_send(page, hid):
            await page.evaluate("document.querySelector('[name=g-recaptcha-response]').value = 'x'.repeat(40); document.getElementById('s').click()")
        waited, submits, _, h, j = await flow(22, "bamboo", CAPTCHA, solve_and_send)
        ok(len(submits) == 1 and j["status"] == "APPLIED", f"you press Submit yourself: recorded as applied, not sent again ({len(submits)}, {j['status']})")
        waited, submits, _, h, j = await flow(23, "bamboo_slow", CAPTCHA, solve_and_send)
        ok(len(submits) == 1 and j["status"] == "NEEDS_YOU" and applier.rerun_skip(j["blocker_reason"], j["run_log"]) == "possibly submitted" and dashboard._handoff_refusal(j),
           f"…even when the site doesn't react and its button is still there ({len(submits)}, {(j['blocker_reason'] or '')[:50]})")

        async def too_early(page, hid):
            await page.evaluate("window.fetch = () => {}; document.getElementById('s').click()")       # refused by the site: CAPTCHA still empty
            await page.evaluate("fetch = (u) => { const x = new XMLHttpRequest(); x.open('POST', u); x.send() }")
            await solve(page, hid)
        waited, submits, _, h, j = await flow(24, "bamboo_slow", CAPTCHA, too_early)
        ok(len(submits) == 1 and applier.rerun_skip(j["blocker_reason"], j["run_log"]) == "possibly submitted",
           f"…a click before the CAPTCHA was solved doesn't count as yours; Hiko clicks once, not again on the same page ({len(submits)})")
        waited, submits, _, h, j = await flow(25, "bamboo_q", CAPTCHA, look_and_solve)
        ok(not waited and not submits and h["state"] == "done" and "before the CAPTCHA" in h["detail"] and "airspeed" in j["blocker_reason"] and j["status"] == "NEEDS_YOU",
           f"a question only you can answer: said before you are asked for the CAPTCHA ({h['detail'][:60]})")
        waited, submits, _, h, j = await flow(26, "bamboo", CAPTCHA, look_and_solve, live=False)
        ok(not waited and not submits and j["status"] == "DRY_RUN_READY", f"dry-run: fills the form and stops, no CAPTCHA to solve ({j['status']}, {j['blocker_reason']})")
        seen.clear()
        waited, submits, _, h, j = await flow(27, "pages", CAPTCHA, look_and_solve)
        ok(waited and seen.get("name") and len(submits) == 1 and j["status"] == "APPLIED", f"CAPTCHA on an earlier page: filled first, then Next, one Submit ({j['status']}, {j['blocker_reason']})")
        print(f"     seven hand-offs in {asyncio.get_running_loop().time() - t0:.0f} s")
        with db.connect() as c:
            c.execute("DELETE FROM handoffs")
        _, opener = await context("form", [], asked := [])
        await handoff.run(pw, 13, True, applier.run_applier, opener, log=lambda *_: None)
        ok(not asked, "--handoff without a click on the dashboard opens nothing")

        # ---- the dashboard page's own script (htmx replaced by a recorder: no network)
        page = await b.new_page()
        await page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=client.get("/").text) if r.request.url == "http://dash.test/" else r.abort())
        await page.add_init_script("window.calls = []; window.htmx = {trigger: (el, ev) => calls.push((el.dataset && el.dataset.tab) || el.id || el.className || el)}; let focused = 0; window.focus = () => { window.calls.push('focus') }")
        await page.goto("http://dash.test/")
        ok(await page.evaluate("typeof handoffBack") == "function" and await page.locator("#handoff-bar").count() == 1, "the page loads with the bar's place and script")
        put = """([stage, tab, extra]) => { document.getElementById('handoff-bar').outerHTML = `<div id="handoff-bar" data-stage="${stage}" data-tab="${tab}">${extra}<div class="ho-dirty" hidden></div></div>`;
                 calls.length = 0; document.dispatchEvent(new CustomEvent('htmx:afterSettle')); }"""
        await page.evaluate(put, ["you", "needs", f'<span data-since="{int(__import__("time").time()) - 65}"></span>'])
        await page.wait_for_timeout(1200)
        ok((await page.inner_text("[data-since]")).startswith("1:0") and "Your turn" in await page.title(), "elapsed time ticks; the tab title says it's your turn")
        await page.evaluate(put, ["submitting", "needs", ""])
        ok(await page.evaluate("calls") == ["focus"], "submitting: tries to come back")
        done = "calls.length = 0; document.body.dispatchEvent(new CustomEvent('handoff-finished', {bubbles: true}))"
        await page.evaluate(put, ["done", "applied", ""])
        await page.evaluate(done)
        ok(await page.evaluate("calls") == ["focus", "#stats", "needs"], "finished: comes back, counters and the open list reload")
        await page.evaluate("calls.length = 0; handoffBack(true)")
        ok(await page.evaluate("calls") == ["focus", "applied"], "“Back to dashboard”: opens the list the job is in now")
        await page.evaluate("document.getElementById('tab-body').innerHTML = '<form><input id=ans></form>'")
        await page.fill("#ans", "half an answer")
        await page.evaluate(put, ["done", "needs", ""])
        await page.evaluate(done)
        ok(await page.evaluate("calls") == ["focus", "#stats"] and await page.input_value("#ans") == "half an answer" and not await page.evaluate("document.querySelector('.ho-dirty').hidden"),
           "answers you are typing are never thrown away by the reload")
        await b.close()

asyncio.run(browser_checks())
print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

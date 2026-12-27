"""Needs Me recovery: the bulk re-run leaves closed / possibly submitted / locked / CAPTCHA jobs alone, dead Workday and
UKG pages are labelled closed, and the form reader finds the real question on Cornerstone, ClearCompany and
SmartRecruiters forms; pop-ups covering a sign-in button are closed.
Local pages in headless Chromium, example profile, throwaway DB: no network, no AI calls, no data/jobs.db."""
import asyncio, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import applier, dashboard
from ats import accounts, core, wizard
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


# ------------------------------------------------------------------ bulk re-run
SKIPPED = [
    ("Posting appears closed (step 1, careers.example.com)", "", "closed"),
    ("Posting appears closed (Greenhouse: the job is no longer open)", "", "closed"),
    ("Unrecognized sign-in page on recruiting.ultipro.com (“This opportunity is currently not available.”)", "", "closed"),
    ("No confirmation after Submit — check manually before resubmitting", "", "possibly submitted"),
    ("CAPTCHA after Submit — application NOT confirmed (check manually, do NOT blindly resubmit)", "", "possibly submitted"),
    ("A dialog opened at Submit (“Chatbot Sounds”)", "", "possibly submitted"),
    ("Applier error: TimeoutError", "fill  x\nclicked Submit", "possibly submitted"),
    ("Job took longer than 8 minutes and was stopped", "", "possibly submitted"),
    ("Portal account is locked (too many attempts) — sign in manually", "", "locked account"),
    ("Workday account locked (too many attempts) — reset it manually", "", "locked account"),
    ("Stuck on the same page: Too many verification attempts. Please try again later.", "", "locked account"),
    ("CAPTCHA required — apply manually", "", "CAPTCHA"),
    ("LinkedIn Easy Apply is not automated (your choice) — apply on LinkedIn manually", "", "LinkedIn"),
    ("Not eligible: role requires U.S. citizenship", "", "not eligible"),
]
RERUN = [
    ("Applier error: TimeoutError: Locator.click: Timeout 30000ms exceeded.", ""),
    ("Required question not covered by profile: “Contact Information”", ""),
    ("Could not sign in to Workday after 3 tries", ""),
    ("Work-authorization question — needs your answer: “Are you authorized to work?”", "note  form has an 'I'm not a robot' CAPTCHA"),
    ("Required question not covered by profile: “Do you use LinkedIn?”", ""),
]
for blocker, log, why in SKIPPED:
    ok(applier.rerun_skip(blocker, log) == why, f"left alone ({why}): {blocker[:60]}")
for blocker, log in RERUN:
    ok(applier.rerun_skip(blocker, log) is None, f"re-run: {blocker[:60]}")
ok(applier.rerun_skip(None, None) is None, "a job with no reason is re-run")

db.init_db()
with db.connect() as c:
    for i, (b, log) in enumerate([(b, lg) for b, lg, _ in SKIPPED] + RERUN, start=1):
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, blocker_reason, run_log, apply_url, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)", (i, f"s{i}", f"Co{i}", "Intern", "NEEDS_YOU", b, log, f"https://x.example/{i}", db.now(), db.now()))
started = []
dashboard.running = lambda: False
dashboard.get_mode = lambda: "dry-run"
dashboard._start = lambda cmd, **k: started.append(cmd) or True
client = TestClient(dashboard.app, raise_server_exceptions=False)
r = client.post("/needs/rerun")
ids = started[0][started[0].index("--ids") + 1].split(",")
ok(ids == [str(len(SKIPPED) + i) for i in range(1, len(RERUN) + 1)], "the button starts only the safe jobs")
ok("3 closed" in r.text and "3 locked account" in r.text and "1 CAPTCHA" in r.text, "…and says how many it left alone, and why")
with db.connect() as c:
    ok(c.execute("SELECT COUNT(*) FROM jobs WHERE status='NEEDS_YOU'").fetchone()[0] == len(SKIPPED) + len(RERUN), "no row changed by the button itself")
    c.execute("DELETE FROM jobs WHERE id > ?", (len(SKIPPED),))
started.clear()
ok("Nothing to re-run" in client.post("/needs/rerun").text and not started, "nothing safe left: no run is started")

# ------------------------------------------------------------------ closed pages
WD_GONE = "Careers English Sign In Search for Jobs The page you are looking for doesn't exist. Search for Jobs"
UKG_GONE = "Find Opportunities Sign In This opportunity is currently not available. Take a look at other opportunities."
ok(wizard.CLOSED_RX.search(WD_GONE) and wizard.CLOSED_RX.search(WD_GONE.replace("'", "’")), "closed: Workday “page … doesn't exist”")
ok(wizard.CLOSED_RX.search(UKG_GONE), "closed: UKG “opportunity is currently not available”")
for t in ("This opportunity is available to students in all majors", "This opportunity is currently available",
          "If your school doesn't exist in the list, choose Other"):
    ok(not wizard.CLOSED_RX.search(t), f"not closed: {t[:50]}")

# ------------------------------------------------------------------ form reader
CORNERSTONE = """<fieldset><h2 class="section-title">Contact Information</h2>
 <div data-tag="f1" class="form-row is-required"><div><label for="f1">First Name<span>*</span></label><div><input required aria-label="" aria-labelledby="f1-error"></div></div></div>
 <div data-tag="f2" class="form-row is-required"><div><label for="f2">Email<span>*</span></label><div><input required type="email" aria-label=""></div></div></div>
 <div data-tag="f3" class="form-row"><div><label for="f3">Address Line 2</label><div><input aria-label=""></div></div></div></fieldset>"""
CLEARCOMPANY = """<div class="form-group radio-group"><label class="radio-label">Would you like to be considered for other positions?</label>
 <div class="radio-input"><div class="btn-group"><label><input type="radio" name="future-consideration" value="true" required><span>Yes</span></label>
 <label><input type="radio" name="future-consideration" value="false" required><span>No</span></label></div></div></div>"""
GREENHOUSE = """<div class="field"><label for="a">City *</label><input id="a"></div>
 <div class="field"><label for="b">Website</label><input id="b"></div>"""
SMART = """<div id="root"></div><script>
 const mk = (tag, attrs, slot, inner) => { const h = document.createElement(tag); for (const k in attrs) h.setAttribute(k, attrs[k]);
   if (slot) { const p = document.createElement('p'); p.textContent = slot; h.append(p); }
   const s = h.attachShadow({mode: 'open'}); s.innerHTML = '<span>*</span><slot></slot>'; s.append(inner); return h; };
 // the real page's inner <label> holds only the required mark
 let n = 0;
 const input = (type) => { const w = document.createElement('div'), i = document.createElement('input'), l = document.createElement('label');
   i.type = type; i.id = 'q' + (++n); i.setAttribute('aria-required', 'true'); l.htmlFor = i.id; l.textContent = '*'; w.append(l, i); w.input = i; return w; };
 const Q = (tag, el) => { const q = document.createElement(tag); q.append(el); return q; };
 const root = document.getElementById('root');
 const cb = input('text'); cb.input.setAttribute('aria-autocomplete', 'list');
 root.append(Q('sr-question-field-select', mk('spl-autocomplete', {'aria-label': "Select **Are you authorized to work in the job's location?**"}, '',
             mk('spl-input', {label: ''}, '', cb))));
 root.append(Q('sr-question-field-text', mk('spl-input', {}, 'When is your expected graduation date? (MM/YY) 0/200', input('text'))));
 const box = input('checkbox'); box.input.setAttribute('aria-labelledby', 'nothing');
 root.append(mk('spl-checkbox', {}, 'You declare that you have read and understand the privacy notice.', box));
 // two nameless inputs under one host: its text belongs to neither for sure
 const two = document.createElement('div'); two.append(input('text'), input('text'));
 root.append(mk('spl-group', {}, 'Shared text', two));
</script>"""

# ------------------------------------------------------------------ pop-ups over the sign-in button
SIGNIN = """<body style="margin:0"><form onsubmit="window.sent=(window.sent||0)+1; return false">
 <input type="email" name="email"><input type="password" name="pw"><button type="submit">Sign in</button></form>%s</body>"""
TOUR = """<div class="hire-ai-assistant-guide-tt-mask" style="position:fixed;inset:0;background:#0008"><section role="dialog">
 <button aria-label="Close guide" onclick="document.querySelector('.hire-ai-assistant-guide-tt-mask').remove()">x</button>
 <button onclick="window.tried=1">Try Now</button></section></div>"""
COOKIES = """<div id="usercentrics-root"></div><script>const h = document.getElementById('usercentrics-root'), s = h.attachShadow({mode: 'open'});
 s.innerHTML = '<div style="position:fixed;inset:0;background:#0008"><button data-testid="uc-deny-all-button">Reject</button><button data-testid="uc-accept-all-button">Accept</button></div>';
 s.querySelector('[data-testid=uc-deny-all-button]').onclick = () => { window.denied = 1; h.remove(); };</script>"""
COVER = '<div id="cover" style="position:fixed;inset:0;background:#0008">%s</div>'
OFF = "document.getElementById('cover').remove()"
TRUSTARC = COVER % f"""<button id="truste-consent-button" onclick="window.tried=1">Understood</button><button id="truste-consent-required" style="display:none">Reject All</button>
 <button id="truste-consent-close" onclick="window.denied=1;{OFF}">x</button>"""
TRUSTCOMMANDER = COVER % f"""<button id="footer_tc_privacy_button_3" onclick="window.tried=1">Accept All</button>
 <button id="footer_tc_privacy_button_2" onclick="window.denied=1;{OFF}">Continue with only necessary cookies</button>"""
HINT = """<div id="hint" style="position:fixed;inset:0;display:none">Password must:</div><script>const p = document.querySelector('[name=pw]'), t = document.getElementById('hint');
 p.onfocus = () => t.style.display = 'block'; p.onblur = () => t.style.display = 'none'; </script>"""


async def browser_checks():
    accounts.need_password = lambda email: "not-a-real-password"
    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)

        async def fields(html):
            page = await b.new_page()
            await page.set_content(html)
            out = await core.scan(page)
            await page.close()
            return out

        async def signin(extra):
            page = await b.new_page()
            await page.set_content(SIGNIN % extra)
            log = []
            await accounts.password_auth(page, "student@example.edu", {}, log)
            got = await page.evaluate("() => ({sent: window.sent || 0, tried: !!window.tried, denied: !!window.denied})")
            await page.close()
            return got, log

        cs, cc, gh, sr, tour, cookies, trustarc, commander, hint = await asyncio.gather(
            fields(CORNERSTONE), fields(CLEARCOMPANY), fields(GREENHOUSE), fields(SMART), signin(TOUR), signin(COOKIES), signin(TRUSTARC),
            signin(TRUSTCOMMANDER), signin(HINT))
        ok([f["label"] for f in cs] == ["First Name", "Email", "Address Line 2"], "Cornerstone: each field gets its own label, not the section heading")
        ok([f["required"] for f in cs] == [True, True, False], "…and a neighbour's required mark does not make an optional field required")
        ok([(f["label"], f["options"], f["required"]) for f in cc] == [("Would you like to be considered for other positions?", ["Yes", "No"], True)],
           "ClearCompany: the question, not the input name “future-consideration”")
        ok([(f["label"], f["required"]) for f in gh] == [("City", True), ("Website", False)], "ordinary labelled fields are read as before")
        ok([f["label"] for f in sr[:3]] == ["Are you authorized to work in the job's location?", "When is your expected graduation date? (MM/YY)",
                                           "You declare that you have read and understand the privacy notice."], "SmartRecruiters: question text on the outer component")
        ok([f["label"] for f in sr[3:]] == ["", ""], "text shared by several inputs is not guessed onto one of them")
        a = applier.fill_form.__globals__["resolve"](sr[0], PROFILE)
        ok(a.action == "block" and a.extra.get("guard"), "a SmartRecruiters work-authorization question, now readable, goes to Needs Me")
        ok(tour[0]["sent"] == 1 and not tour[0]["tried"], "TikTok tour is closed (never “Try Now”), then signed in once")
        ok(cookies[0]["sent"] == 1 and cookies[0]["denied"], "Usercentrics banner: rejected, then signed in once")
        for name, (got, _) in (("TrustArc", trustarc), ("TrustCommander", commander)):
            ok(got["sent"] == 1 and got["denied"] and not got["tried"], f"{name} banner: closed without accepting, then signed in once")
        ok(hint[0]["sent"] == 1 and any("covered the button" in x for x in hint[1]), "password hint bubble: field left, then signed in once")
        # a site whose sign-in failed 3 times is not tried again by the run's other jobs
        page = await b.new_page()
        await page.route("https://jobs.example/**", lambda r: r.fulfill(content_type="text/html", body=SIGNIN % '<p role="alert">Something went wrong</p>'))
        await page.goto("https://jobs.example/login")

        async def refused(state):
            try:
                await accounts.password_auth(page, "student@example.edu", state, [])
            except core.Blocked as e:
                return str(e)
        first = await refused({"auth_tries": 3})
        ok("after 3 tries" in first and "Something went wrong" in first, "failed sign-in: the reason quotes the page's error")
        ok("already failed 3 times" in (await refused({}) or "") and await page.evaluate("() => !window.sent"), "next job on that site: no further sign-in attempt")
        accounts.SIGNIN_FAILED.clear()
        await b.close()


import json  # noqa: E402
PROFILE = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())
PROFILE["work_authorization"]["is_us_citizen_or_pr"] = False
asyncio.run(browser_checks())
print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

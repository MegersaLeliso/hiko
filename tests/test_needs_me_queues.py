"""Needs Me features together: visa answers, the questions queue and the sign-in / CAPTCHA hand-off on the same jobs, through the
dashboard routes and the real applier, plus the migration of an older database. Headless local pages, example profile,
throwaway DBs; no network, no window, no AI."""
import asyncio, copy, hashlib, json, os, sqlite3, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
TMP = Path(tempfile.mkdtemp())
db.DB_PATH = TMP / "test_jobs.db"          # never touch data/jobs.db
import ai_answers, answers, applier, dashboard, handoff, question_queue as qq, visa_queue as vq
from ats import core
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


ai_answers.suggest = lambda f, p: None
PROFILE = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())
PROFILE["work_authorization"]["is_us_citizen_or_pr"] = False
AUTH = "Are you legally authorized to work in the United States?"
BOX = "Allow us to process your personal information."
TEAM = "Which team are you most excited about?"
CITY = "Which office would you like to visit first?"
CAPTCHA = "CAPTCHA required — apply manually"
SIGN_IN = "Could not sign in / create a portal account after 3 tries — apply manually"
K, VK = qq.question_key, vq.question_key
nc = "Required question not covered by profile: “{}”".format
visa_reason = f"Work-authorization question — needs your answer: “{AUTH}” (options: Yes, No)"

# ------------------------------------------------------------------ migration of a database from before these features
OLD = """CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, source_url TEXT NOT NULL UNIQUE, category TEXT, company TEXT, title TEXT, location TEXT,
  work_model TEXT, posted_date TEXT, salary TEXT, graduate_time TEXT, qualifications TEXT, apply_url TEXT, ats TEXT, status TEXT NOT NULL DEFAULT 'NEW',
  filter_reason TEXT, blocker_reason TEXT, jd_text TEXT, run_log TEXT, applied_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE visa_answers (job_id INTEGER NOT NULL, qkey TEXT NOT NULL, label TEXT NOT NULL, what TEXT, kind TEXT, options TEXT, answer TEXT,
  seen_at TEXT, answered_at TEXT, PRIMARY KEY (job_id, qkey));"""


def content(path, cols):
    c = sqlite3.connect(path)
    out = {t: (c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0],
               hashlib.sha256(repr(c.execute(f"SELECT {','.join(cs)} FROM {t} ORDER BY rowid").fetchall()).encode()).hexdigest()) for t, cs in cols.items()}
    c.close()
    return out


old = TMP / "old.db"
c = sqlite3.connect(old)
c.executescript(OLD)
for i in range(1, 41):
    c.execute("INSERT INTO jobs (source_url, company, title, status, blocker_reason, run_log, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
              (f"s{i}", f"Çompany “{i}”", "Intern", ("NEEDS_YOU", "APPLIED", "DISMISSED", "ELIGIBLE")[i % 4], visa_reason if i % 4 == 0 else None, "log\nline", "2026-01-01", "2026-01-02"))
    c.execute("INSERT INTO visa_answers VALUES (?,?,?,?,?,?,?,?,?)", (i, VK(AUTH), AUTH, "Work-authorization", "radio", '["Yes", "No"]', "Yes" if i % 3 else None, "a", "b"))
c.commit()
cols = {t: [r[1] for r in c.execute(f"PRAGMA table_info({t})")] for t in ("jobs", "visa_answers")}
c.close()
before, real = content(old, cols), db.DB_PATH
db.DB_PATH = old
db.init_db()
once = sqlite3.connect(old).execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
first = content(old, cols)
db.init_db()
ok(before == first == content(old, cols), "migration keeps every job and visa answer, byte for byte")
ok(once == sqlite3.connect(old).execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall(), "…and running it again changes nothing")
with db.connect() as c:
    ok(not c.execute("SELECT COUNT(*) FROM visa_answers WHERE copied_from IS NOT NULL").fetchone()[0]
       and not any(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("question_answers", "question_reuse", "handoffs")), "no old answer becomes a copy; the new tables start empty")
ok(vq.answers_for(1) == {VK(AUTH): "Yes"} and vq.questions(4, visa_reason)[0]["answer"] == "Yes", "old visa answers still work")
db.DB_PATH = real
db.init_db()


def add(i, blocker, log="", company=None, status="NEEDS_YOU", visa=None, ask=()):
    with db.connect() as c:
        for t in ("visa_answers", "question_answers"):
            c.execute(f"DELETE FROM {t} WHERE job_id=?", (i,))
        c.execute("INSERT OR REPLACE INTO jobs (id, source_url, company, title, status, blocker_reason, run_log, apply_url, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)", (i, f"s{i}", company or f"Co{i}", "Software Intern", status, blocker, log, "https://portal.example/apply", db.now(), db.now()))
    if visa is not None:
        vq.record(i, [{"what": "Work-authorization", "kind": "radio", "options": ["Yes", "No"], "label": AUTH, **visa}])
    qq.record(i, [{"label": l, "kind": k, "options": [], "section": ""} for l, k in ask])


def job(i):
    with db.connect() as c:
        return dict(c.execute("SELECT * FROM jobs WHERE id=?", (i,)).fetchone())


client = TestClient(dashboard.app, raise_server_exceptions=False)
started = []
dashboard.running, dashboard.get_mode = (lambda: False), (lambda: "dry")
dashboard._start = lambda cmd, **k: started.append(cmd) or True
visa_post = lambda i, data: client.post(f"/jobs/{i}/visa-answers", data=data).text
ask_post = lambda i, given, **k: client.post(f"/jobs/{i}/question-answers", data={"k": list(map(K, given)), **{f"q:{K(q)}": a for q, a in given.items()}, **k}).text

# ------------------------------------------------------------------ work authorization never gets in through the questions queue
TRICKY = ["Legal Status", "Which best describes your work status?", "What is your residency status?", "Are you a protected individual under 8 U.S.C. 1324b(a)(3)?",
          "Are you a U.S. national?", "Are you a dual national?", "Do you hold a Green-Card?", "Do you possess valid working papers?", "Will you need an employer petition?",
          "Will you need us to file paperwork so you can work here?", "Can you work for any employer in the US?", "Do you currently hold a TN, E-3 or O-1?",
          "I certify that I can lawfully accept employment", "Are you an international student?", "Will you need employer support to remain in the country?",
          "Do you reside in any of the following countries: Cuba, Iran, North Korea, Syria?", "Employment authorization document number", "ARE YOU\u00a0AUTHORIZED  TO WORK?"]
PLAIN = ["Military Status", "What is your current student status?", "What is your current employment status with Acme?", "Please confirm which country you currently reside in",
         "Permanent Legal Address", "Legal Full Name", "Have you ever been denied a license, permit or privilege to operate a motor vehicle?",
         "I authorize the team to consider me for other job opportunities", "Are you eligible to receive college credit?", BOX, TEAM, CITY]
let_in = []
for n, q in enumerate(TRICKY):
    add(100, nc(q), ask=[(q, "text")])
    ask_post(100, {q: "Yes"}, all=K(q), then="queue")
    a = qq.answers_for(100)
    forged = {"job": {K(q): "SAVED"}, "reuse": {(K(q), "text", ""): "SAVED"}}
    r = answers.resolve({"label": q, "kind": "text", "required": True, "options": [], "value": ""},
                        {**copy.deepcopy(PROFILE), "_job": {"company": "A", "title": "I", "saved_answers": forged}})
    if a["job"] or any(k[0] == K(q) for k in a["reuse"]) or job(100)["status"] != "NEEDS_YOU" or r.value == "SAVED":
        let_in.append(q)
ok(not let_in, f"{len(TRICKY)} disguised work-authorization wordings: not saved, not reused, not queued, not used {let_in or ''}")
ok(not (wrong := [q for q in PLAIN if qq.restricted(q)]), f"ordinary look-alikes can still be answered {wrong or ''}")
ok(qq.restricted("Please choose", ["U.S. national", "Other"]), "an option that says it is enough")

# ------------------------------------------------------------------ identical visa questions, and only those
sig = lambda label=AUTH, options=("Yes", "No"), kind="radio", what="Work-authorization": vq.signature({"label": label, "options": list(options), "kind": kind, "what": what})
ok(sig() == sig(AUTH.upper() + " *", ("no", "YES"), "select") != None, "case, marks and option order don't matter")
ok(all(s != sig() for s in (sig(AUTH.replace("the United States", "the U.S.")), sig(AUTH.replace("legally ", "")), sig(options=("Yes", "No", "Not sure")), sig(kind="text", options=()))),
   "another wording, option set or kind of field is another question")
ok(sig(options=()) is sig("Are you authorized to work in the country where this job is located?") is sig(what="Permanent / unrestricted work-authorization") is None,
   "unknown options, job-dependent and permanent questions match nothing")
for i in (1, 2, 3):
    add(i, visa_reason, visa={})
add(4, visa_reason, visa={"options": ["Yes", "No", "Not sure"]})
visa_post(3, {f"q:{VK(AUTH)}": "No"})
visa_post(1, {f"q:{VK(AUTH)}": "Yes", f"copy:{VK(AUTH)}": "1"})
add(5, visa_reason, visa={})
ok([vq.answers_for(i).get(VK(AUTH)) for i in (1, 2, 3, 4, 5)] == ["Yes", "Yes", "No", None, None], "copied to the identical one; own answer, other options and a newly arrived job are left alone")
vq.record(2, [{"label": AUTH, "what": "Work-authorization", "kind": "radio", "options": ["I am authorized", "I am not"]}])
ok(vq.questions(2, "")[0]["answer"] is None, "a copy whose form turns out to have other options asks you again")

# ------------------------------------------------------------------ one job: visa + ordinary question + CAPTCHA
add(10, f"{visa_reason} | {nc(TEAM)}", visa={}, ask=[(TEAM, "text")])
r = ask_post(10, {TEAM: "Infra"}, then="queue")
ok("Visa / Auth questions still need" in r and job(10)["status"] == "NEEDS_YOU", "questions form: waits for the visa answer")
r = visa_post(10, {f"q:{VK(AUTH)}": "Yes", "then": "queue"})
ok("Saved and queued" in r and job(10)["status"] == "ELIGIBLE" and qq.answers_for(10)["job"] == {K(TEAM): "Infra"}, "then the visa form queues it, with both answers kept")
add(11, f"{visa_reason} | {nc(TEAM)} | {CAPTCHA}", visa={}, ask=[(TEAM, "text")])
r1, r2 = ask_post(11, {TEAM: "Infra"}, then="queue"), visa_post(11, {f"q:{VK(AUTH)}": "Yes", "then": "queue"})
ok("CAPTCHA" in r1 and "CAPTCHA" in r2 and job(11)["status"] == "NEEDS_YOU", "with a CAPTCHA neither form queues it")
ok(vq.answers_for(11) and qq.answers_for(11)["job"] and dashboard.blocker_kind(job(11)["blocker_reason"])[0] == "visa", "…but both answers are saved, and it stays under Visa / Auth")
client.post("/jobs/11/handoff")
ok(not started, "a hand-off is not offered while visa questions are named in the reason")

# ------------------------------------------------------------------ text the scanner cut
long = "I agree that " + "x" * 400
for n, cut in ((250, False), (299, True), (300, True), (301, False), (400, True)):
    add(20, nc(long[:n]), ask=[(long[:n], "checkbox")])
    page = client.get("/partials/tab/needs?kind=question").text
    form = page[page.index('id="question-20"'):page.index("</form>", page.index('id="question-20"'))]
    ok(("may be cut off" in form) == cut, f"{n} characters: {'warned that the text may be cut' if cut else 'no warning'}")
ok("may be cut off" in ask_post(20, {long[:400]: "Yes"}), "…and the warning stays after saving")

# ------------------------------------------------------------------ other buttons while a hand-off is working on the job
QUEUE = {"Retry": lambda i: client.post(f"/jobs/{i}/retry").text, "Dismiss": lambda i: client.post(f"/jobs/{i}/dismiss").text,
         "Applied": lambda i: client.post(f"/jobs/{i}/mark-applied").text, "visa Save and queue": lambda i: visa_post(i, {f"q:{VK(AUTH)}": "Yes", "then": "queue"}),
         "question Save and queue": lambda i: ask_post(i, {TEAM: "Infra"}, then="queue")}
real_alive = handoff.process_alive
for name, press in QUEUE.items():
    for reason in (SIGN_IN, handoff.UNCONFIRMED):
        add(30, reason, visa={}, ask=[(TEAM, "text")])
        if "question" in name:
            visa_post(30, {f"q:{VK(AUTH)}": "Yes"})
        handoff.process_alive = lambda pid, job_id: True
        hid = handoff.begin(30)
        handoff.set_pid(hid, 1)
        r = press(30)
        ok("Solve it now" in r and (job(30)["status"], job(30)["blocker_reason"]) == ("NEEDS_YOU", reason), f"{name} during a hand-off changes nothing ({reason[:24]}…)")
        handoff.process_alive = real_alive if name == "Retry" else handoff.process_alive
        if name != "Retry":
            handoff.cancel(30)
        if reason == SIGN_IN:
            press(30)
            ok(job(30)["status"] != "NEEDS_YOU", f"…and works again once it is {'dead' if name == 'Retry' else 'cancelled'}")
        else:
            handoff.reap()
    handoff.process_alive = real_alive
ok(vq.answers_for(30) or qq.answers_for(30)["job"], "answers given during a hand-off are still saved")

# ------------------------------------------------------------------ the real applier
handoff.POLL_S, handoff.SETTLE_S, core.LIVE_CONFIRM_TIMEOUT_S = 0.1, 0.4, 3
(TMP / "resume.pdf").write_bytes(b"%PDF-1.4")
applier.RESUME_PATH, applier.TAILOR_MODE, applier.SCREENSHOT_DIR = TMP / "resume.pdf", "off", TMP
applier.load_profile = lambda: copy.deepcopy(PROFILE)
applier.approved_sites = lambda: {"site:portal.example"}
CHECKBOX = '<iframe src="https://www.google.com/recaptcha/api2/anchor?k=1" width="304" height="78"></iframe><textarea name="g-recaptcha-response" style="display:none"></textarea>'
SUBMIT = "fetch('/submitted', {method: 'POST', body: JSON.stringify([...document.querySelectorAll('input[type=checkbox]')].map(b => b.checked).concat([...document.querySelectorAll('.q')].map(t => t.value)))});document.body.innerHTML = '<h1>Thank you for applying</h1>'"
RADIO = f'<fieldset><legend>{AUTH} *</legend><label><input type="radio" name="a" value="1" required>Yes</label><label><input type="radio" name="a" value="0">No</label></fieldset>'
q_text = lambda i, label: f'<div class="field"><label for="{i}">{label} *</label><input class="q" id="{i}" required></div>'
BOXES = f'<div class="field"><input id="b" type="checkbox" required><label for="b">{BOX} *</label></div><div class="field"><input id="o" type="checkbox"><label for="o">Show my profile to partner companies</label></div>'


def form(*extra):
    return f"""<h1>Your application</h1><form onsubmit="return false"><div class="field"><label for="n">First Name *</label><input id="n" required></div>
      <div class="field"><label for="e">Email *</label><input id="e" type="email" required></div>{''.join(extra)}<button type="button" onclick="{SUBMIT.replace('"', '&quot;')}">Submit application</button></form>"""


LOGIN = '<h1>Sign in</h1><form onsubmit="return false"><input type="email" name="email"><input type="password" name="pw"><button>Sign in</button></form>'


async def browser_checks():
    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)

        async def context(html, submits):
            ctx = await b.new_context()

            async def serve(route):
                url = route.request.url
                if url.endswith("/submitted"):
                    submits.append(json.loads(route.request.post_data))
                    return await route.fulfill(body="ok")
                await route.fulfill(content_type="text/html", body=html if "portal.example" in url else "<p>captcha</p>")
            await ctx.route("**/*", serve)
            return ctx

        async def attempt(i, html):
            """One ordinary live run of a job on a local page. Returns what was submitted."""
            submits = []
            ctx = await context(html, submits)
            await applier.run_applier(ctx, live=True, log=lambda *_: None, jobs=[job(i)])
            await ctx.close()
            return submits

        # ---- consent box: save -> queue -> retry -> blocked again -> retry
        add(40, "", status="ELIGIBLE")
        sent = await attempt(40, form(BOXES))
        ok(not sent and job(40)["status"] == "NEEDS_YOU" and BOX in job(40)["blocker_reason"] and [q["key"] for q in qq.questions(40, "")] == [K(BOX)],
           "unanswered required box: stopped, nothing sent, recorded")
        r = ask_post(40, {BOX: "No"}, then="queue")
        client.post("/jobs/40/retry")                    # Retry is your own button: it runs, but a No must still never tick
        sent = await attempt(40, form(BOXES))
        ok("left unticked" in r and not sent and "leave this box unticked" in job(40)["blocker_reason"] and qq.answers_for(40)["job"] == {K(BOX): "No"}, "a saved No: never ticked, kept")
        ask_post(40, {BOX: "Yes"}, then="queue")
        ok(job(40)["status"] == "ELIGIBLE", "changed to Yes: queued")
        sent = await attempt(40, form(BOXES, q_text("t", TEAM)))
        ok(not sent and TEAM in job(40)["blocker_reason"] and BOX not in job(40)["blocker_reason"] and qq.answers_for(40)["job"] == {K(BOX): "Yes"}, "blocked again by a new question: the Yes is kept")
        ask_post(40, {TEAM: "Infra"}, then="queue")
        sent = await attempt(40, form(BOXES, q_text("t", TEAM)))
        ok(sent == [[True, False, "Infra"]] and job(40)["status"] == "APPLIED", f"answered: sent once, required box ticked, the optional one left alone {sent}")

        # ---- hand-off
        async def flow(i, html, student):
            submits = []
            ctx = await context(html, submits)

            async def opener(pw, headless):
                return ctx
            hid = handoff.begin(i)
            run = asyncio.ensure_future(handoff.run(pw, i, True, applier.run_applier, opener, log=lambda *_: None))
            for _ in range(600):
                if run.done() or handoff.get(hid)["state"] == "waiting":
                    break
                await asyncio.sleep(0.1)
            states = [handoff.get(hid)["state"]]
            if not run.done():
                await student(ctx.pages[-1])
            await run
            return states + [handoff.get(hid)["state"]], submits, handoff.get(hid), job(i)

        async def log_in(page):
            await page.evaluate("h => { document.body.innerHTML = h }", form(BOXES, RADIO, q_text("t", TEAM)))

        async def solve(page):
            await page.evaluate("document.querySelector('[name=g-recaptcha-response]').value = 'x'.repeat(40)")

        add(50, SIGN_IN)
        states, sent, h, j = await flow(50, LOGIN, log_in)
        ok(states == ["waiting", "done"] and "still needs you" in h["detail"] and not sent and not h["submitted"], f"signed in, then questions: the hand-off ends, nothing sent {states}")
        ok(j["status"] == "NEEDS_YOU" and {q["key"] for q in qq.questions(50, "")} == {K(BOX), K(TEAM)} and [q["key"] for q in vq.questions(50, "")] == [VK(AUTH)],
           "…its questions are in the right queues, the visa one apart")
        page = client.get("/partials/tab/needs?kind=visa").text
        ok('id="visa-50"' in page and 'id="question-50"' in page, "…and both forms show on the job")
        ask_post(50, {BOX: "Yes", TEAM: "Infra"})
        visa_post(50, {f"q:{VK(AUTH)}": "Yes", "then": "queue"})
        ok(job(50)["status"] == "ELIGIBLE", "answering both queues it")
        sent = await attempt(50, form(CHECKBOX, BOXES, RADIO, q_text("t", TEAM)))
        ok(not sent and job(50)["blocker_reason"] == CAPTCHA and dashboard._handoff_refusal(job(50)) is None, "next run meets a CAPTCHA: nothing sent, “Solve it now” offered")
        states, sent, h, j = await flow(50, form(CHECKBOX, BOXES, RADIO, q_text("t", TEAM)), solve)
        ok(states == ["waiting", "done"] and sent == [[True, False, "Infra"]] and j["status"] == "APPLIED" and j["blocker_reason"] is None, f"you solve it: your saved answers are used and it is sent once ({len(sent)}, {j['status']})")
        ok(dashboard._handoff_refusal(job(50)) and applier.rerun_skip(None, j["run_log"]) == "possibly submitted", "…and it is never offered or re-run again")

        # ---- the form was sent, then the click step itself failed: never queued for a second submission
        real = applier.click_submit

        async def sent_then_error(target, submit, log):
            await real(target, submit, log)
            await target.wait_for_timeout(300)
            raise RuntimeError("connection closed")
        applier.click_submit = sent_then_error
        add(60, "", status="ELIGIBLE")
        add(61, CAPTCHA)
        runs = [("ordinary run", 60, await attempt(60, form()))]
        _, sent, h, _ = await flow(61, form(CHECKBOX), solve)
        runs.append(("hand-off", 61, sent))
        applier.click_submit = real
        for name, i, sent in runs:
            j = job(i)
            ok(len(sent) == 1 and j["status"] == "NEEDS_YOU" and applier.rerun_skip(j["blocker_reason"], j["run_log"]) == "possibly submitted"
               and applier.rerun_skip(j["blocker_reason"]) == "possibly submitted" and dashboard.blocker_kind(j["blocker_reason"])[0] == "unconfirmed" and dashboard._handoff_refusal(j),
               f"{name}: sent, then an error: marked not confirmed, never re-run ({(j['blocker_reason'] or '')[:70]})")
        # an error before Submit is still an ordinary error, free to re-run
        async def broken(*_):
            raise RuntimeError("no page")
        run, applier.wizard.run = applier.wizard.run, broken
        add(62, "", status="ELIGIBLE")
        sent = await attempt(62, form())
        applier.wizard.run = run
        ok(not sent and job(62)["blocker_reason"].startswith("Applier error") and applier.rerun_skip(job(62)["blocker_reason"], job(62)["run_log"]) is None, "an error before Submit: still re-run")
        await b.close()

asyncio.run(browser_checks())
print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

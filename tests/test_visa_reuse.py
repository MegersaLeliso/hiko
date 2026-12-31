"""Copying a visa answer to other pending jobs: only when you tick it, only for the identical question (wording + options), never
over an answer given on that job, never for permanent / job-dependent questions. Throwaway DB; no browser, no network, no AI."""
import re, sqlite3, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import dashboard, visa_queue as vq
from fastapi.testclient import TestClient

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


AUTH = "Are you legally authorized to work in the United States?"
SPON = "Will you now or in the future require visa sponsorship?"
ANYEMP = "Are you authorized to work for any employer in the United States?"
K = vq.question_key
Q = lambda label, options=("Yes", "No"), kind="radio", what="Work-authorization": {"label": label, "what": what, "kind": kind, "options": list(options)}
sig = lambda *a, **k: vq.signature(Q(*a, **k))

# ------------------------------------------------------------------ what counts as the identical question
ok(sig(AUTH) == sig("  are you legally  authorized to work in the United States? *") is not None, "case, spacing and a trailing * don't matter")
ok(sig(AUTH) == sig(AUTH, ("NO", " yes ")), "option order, case and spacing don't matter")
ok(sig(AUTH) == sig(AUTH, kind="select") == sig(AUTH, kind="yesno") == sig(AUTH, kind="combobox"), "radio, select, yes/no and opened drop-down are one kind")
for label in ("Are you authorized to work in the United States?", AUTH + " (Yes or No)", SPON, "Are you legally authorized to work in the United States for Acme?"):
    ok(sig(label) not in (None, sig(AUTH)), f"different wording is a different question: {label[:60]}")
for opts in (("Yes", "No", "Not sure"), ("Yes",), ("Yes, with sponsorship", "No")):
    ok(sig(AUTH, opts) != sig(AUTH), f"different options are a different question: {opts}")
ok(sig(AUTH, (), "text") == sig(AUTH, (), "textarea") is not None, "free text matches on the wording")
ok(len({sig(AUTH), sig(AUTH, (), "text"), sig(AUTH, (), "checkbox"), sig(AUTH, kind="checkbox_group")}) == 4, "text, tick box, multi-tick and choice never match each other")
ok(sig(AUTH, (), "combobox") is None, "a drop-down whose options were never seen can't be compared")
ok(sig(AUTH, [f"Option {i}" for i in range(14)], "combobox") is None, "…nor one whose option list may have been cut")
ok(sig(AUTH, kind="") is None, "a question known only from an old reason text can't be compared")
ok(sig(("Are you authorized to work in the United States? " * 9)[:300]) is None, "…nor one whose text was cut by the form scanner")
ok(sig(ANYEMP, what="Permanent / unrestricted work-authorization") is None, "permanent / unrestricted questions stay on their job")
for label in ("Are you legally authorized to work in the country of the job for which you are applying?", "Are you authorized to work in this country?",
              "Are you legally authorized to work in the country for which you are applying?", "Do you need sponsorship for this position?",
              "Are you eligible to work in the country where you're applying?", "Will you require sponsorship to work where this job is located?",
              "Are you authorized to work in the job location?", "Do you require sponsorship to work in the required location?",
              "If yes, what type of visa sponsorship?", "Do you need sponsorship for the role listed above?"):
    ok(sig(label) is None, f"depends on the job or form, stays per job: {label[:70]}")

# ------------------------------------------------------------------ migration
old = sqlite3.connect(db.DB_PATH)
old.execute("CREATE TABLE visa_answers (job_id INTEGER NOT NULL, qkey TEXT NOT NULL, label TEXT NOT NULL, what TEXT, kind TEXT, options TEXT, "
            "answer TEXT, seen_at TEXT, answered_at TEXT, PRIMARY KEY (job_id, qkey))")
old.execute("INSERT INTO visa_answers (job_id, qkey, label, kind, options, answer) VALUES (99, ?, ?, 'radio', '[\"Yes\", \"No\"]', 'Yes')", (K(AUTH), AUTH))
old.commit(); old.close()
db.init_db(); db.init_db()
with db.connect() as c:
    row = c.execute("SELECT answer, copied_from FROM visa_answers WHERE job_id=99").fetchone()
ok(tuple(row) == ("Yes", None), "an existing table gets the new column (twice is fine); saved answers count as given on their job")

# ------------------------------------------------------------------ copying
client = TestClient(dashboard.app, raise_server_exceptions=False)


def reset(jobs):
    """{id: (questions, extra blocker, run_log, status)}"""
    with db.connect() as c:
        c.execute("DELETE FROM jobs"); c.execute("DELETE FROM visa_answers")
    for i, (qs, extra, log, st) in jobs.items():
        add(i, qs, extra, log, st)


def add(i, qs, extra="", log="", st="NEEDS_YOU", company=None):
    why = " | ".join([f"{q['what']} question — needs your answer: “{q['label']}”" + (f" (options: {', '.join(q['options'])})" if q["options"] else "")
                      for q in qs] + ([extra] if extra else []))
    with db.connect() as c:
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, blocker_reason, run_log, apply_url, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (i, f"s{i}", company or f"Co{i}", "Intern", st, why, log, f"https://x.example/{i}", db.now(), db.now()))
    vq.record(i, qs)


def col(i, what="status"):
    with db.connect() as c:
        return c.execute(f"SELECT {what} FROM jobs WHERE id=?", (i,)).fetchone()[0]


def ans(i, label=AUTH):
    with db.connect() as c:
        r = c.execute("SELECT answer, copied_from FROM visa_answers WHERE job_id=? AND qkey=?", (i, K(label))).fetchone()
    return tuple(r) if r else (None, None)


def post(i, answers, copy=(), then=None):
    return client.post(f"/jobs/{i}/visa-answers", data={**{f"q:{K(k)}": v for k, v in answers.items()}, **{f"copy:{K(k)}": "1" for k in copy},
                                                       **({"then": then} if then else {})}).text


S = Q(SPON, what="Visa sponsorship")
N = "NEEDS_YOU"
reset({1: ([Q(AUTH)], "", "", N), 2: ([Q(AUTH, ("YES", "NO"), "yesno")], "", "", N), 3: ([Q(AUTH), S], "", "", N), 4: ([Q(AUTH, ("Yes", "No", "Other"))], "", "", N),
       5: ([Q("Are you authorized to work in the U.S.?")], "", "", N), 6: ([Q(AUTH, (), "combobox")], "", "", N), 7: ([Q(AUTH)], "", "", "ELIGIBLE"),
       8: ([Q(AUTH)], "CAPTCHA required — apply manually", "", N), 9: ([Q(AUTH)], "", "clicked Submit", N), 10: ([Q(AUTH)], "", "", N),
       11: ([Q(AUTH)], "Required question not covered by profile: “GPA”", "", N)})
page = client.get("/partials/tab/needs?kind=visa").text
form1 = page[page.index('id="visa-1"'):page.index("</form>", page.index('id="visa-1"'))]
ok("for 6 other pending jobs" in form1 and "Co2 · Co3 · Co8 · Co9 · Co10 · Co11" in form1, "the box says how many jobs and which ones")
ok(" checked" not in page and " selected" not in page, "nothing is ticked, pre-selected or suggested")
form4 = page[page.index('id="visa-4"'):page.index("</form>", page.index('id="visa-4"'))]
ok("copy:" not in form4 and "queue_all" not in form4, "no box where no other job asks the identical question")

r = post(1, {AUTH: "Yes"})
ok("Saved for this job only." in r and ans(1) == ("Yes", None) and all(ans(i)[0] is None for i in range(2, 12)), "box not ticked: only this job")
r = post(1, {AUTH: "Yes"}, then="queue_all")
ok(col(1) == "ELIGIBLE" and "tick the questions" in r and all(ans(i)[0] is None for i in range(2, 12)), "queue all without a tick: only this job, and says so")
with db.connect() as c:
    c.execute("UPDATE jobs SET status='NEEDS_YOU', blocker_reason='x' WHERE id=1")
ok("not one of the form" in post(1, {AUTH: "Maybe"}, [AUTH]) and ans(2)[0] is None, "a refused answer is not copied")
ok(post(10, {AUTH: "No"}) and ans(10) == ("No", None), "job 10 gets its own answer")
r = post(1, {AUTH: "Yes"}, [AUTH])
ok("Copied to 5 other pending jobs. 1 kept the answer you gave there." in r, "copying says what it did")
ok(ans(2) == ("YES", 1) and ans(3) == ("Yes", 1) and ans(3, SPON) == (None, None), "copied as that form spells it, only for that question")
ok(ans(10) == ("No", None), "an answer given on the job itself always wins")
ok(ans(4)[0] is ans(5)[0] is ans(6)[0] is None, "other options, other wording and an unopened drop-down get nothing")
ok(ans(7)[0] is None, "a job that isn't pending gets nothing")
ok(all(col(i) == N for i in (2, 3, 8, 9, 10, 11)), "copying queues nothing")
page = client.get("/partials/tab/needs?kind=visa").text
ok("Copied from Co1." in page[page.index('id="visa-2"'):page.index("</form>", page.index('id="visa-2"'))], "the other job says where its answer came from")
ok(vq.answers_for(2) == {K(AUTH): "YES"}, "the applier gets the copied answer for that job")
add(12, [Q(AUTH)])
ok(ans(12)[0] is None and vq.answers_for(12) == {}, "a job that shows up later asks you again")

# ------------------------------------------------------------------ override on one job
post(3, {AUTH: "Yes", SPON: "Yes"})
ok(ans(3) == ("Yes", 1) and ans(3, SPON) == ("Yes", None), "saving without changing a copied answer keeps it a copy")
post(3, {AUTH: "No"})
ok(ans(3) == ("No", None), "changing a copied answer makes it that job's own")
post(1, {AUTH: "Yes"}, [AUTH])
ok(ans(3) == ("No", None), "…and copying again doesn't replace it")
post(1, {AUTH: "No"})
ok(ans(2) == ("YES", 1), "changing the first job alone leaves the copies")
post(1, {AUTH: "No"}, [AUTH])
ok(ans(2) == ("NO", 1), "copying the new answer updates the earlier copies")
post(1, {AUTH: ""}, [AUTH])
ok(ans(1)[0] is None and ans(2) == ("NO", 1), "clearing an answer is never copied")

# ------------------------------------------------------------------ save and queue all matching
TT = next(iter(dashboard.job_excluded.__globals__["EXCLUDED_COMPANIES"]))
reset({1: ([Q(AUTH)], "", "", N), 2: ([Q(AUTH)], "", "", N), 3: ([Q(AUTH), S], "", "", N), 4: ([Q(AUTH)], "CAPTCHA required — apply manually", "", N),
       5: ([Q(AUTH)], "", "clicked Submit", N), 6: ([Q(AUTH)], "Required question not covered by profile: “GPA”", "", N), 7: ([Q(AUTH)], "", "", N)})
add(8, [Q(AUTH)], company=TT)
post(7, {AUTH: "Yes"})
r = post(1, {AUTH: "Yes"}, [AUTH], "queue_all")
ok(col(1) == "ELIGIBLE" and col(2) == "ELIGIBLE" and col(2, "blocker_reason") is None, "this job and the matching one with nothing else open are queued")
ok(all(col(i) == N for i in (3, 4, 5, 6, 7, 8)), "unanswered, CAPTCHA, possibly submitted, otherwise blocked, own-answer and excluded jobs are not")
ok("Queued 1 of them" in r and all(t in r for t in ("1 other questions unanswered", "1 CAPTCHA", "1 possibly submitted", "1 also blocked by something else",
                                                  "1 at an excluded company", "1 kept the answer")), f"…and the counts say why: {re.sub('<[^>]+>', ' ', r)[-260:]}")
r = post(3, {AUTH: "Yes"}, [AUTH], "queue_all")
ok(col(3) == N and "answer every question first" in r, "the job itself is still not queued half-answered")

# ------------------------------------------------------------------ never copied, even when the request asks for it
CLAIM = "Yes, authorized to work permanently for any employer"
P = Q(ANYEMP, what="Permanent / unrestricted work-authorization")
D = Q("Are you authorized to work in the country of the job for which you are applying?")
reset({1: ([P, D], "", "", N), 2: ([P, D], "", "", N), 3: ([Q(AUTH, (CLAIM, "No"))], "", "", N), 4: ([Q(AUTH, (CLAIM, "No"))], "", "", N)})
page = client.get("/partials/tab/needs?kind=visa").text
ok(all("copy:" not in page[page.index(f'id="visa-{i}"'):page.index("</form>", page.index(f'id="visa-{i}"'))] for i in (1, 2)), "no copy box on permanent or job-dependent questions")
post(1, {ANYEMP: "No", D["label"]: "Yes"}, [ANYEMP, D["label"]], "queue_all")
ok(ans(2, ANYEMP)[0] is None and ans(2, D["label"])[0] is None and col(2) == N, "permanent and job-dependent questions are not copied on a forged request")
ok("never submits" in post(3, {AUTH: CLAIM}, [AUTH]) and ans(3)[0] is None and ans(4)[0] is None, "an unrestricted claim is refused and not copied")
with db.connect() as c:
    c.execute("UPDATE visa_answers SET answer=? WHERE job_id=3", (CLAIM,))
ok(vq.copy_to_pending(3, "", {K(AUTH)})["copied"] == set() and ans(4)[0] is None, "…not even one already in the database")

print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

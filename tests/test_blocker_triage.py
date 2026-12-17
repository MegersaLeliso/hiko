"""Needs Me triage groups (timeouts / stalls / sign-in walls / closed postings / AI-helper failures / unconfirmed
submits), the short row headline with the full error kept under "more", accurate chip counts, plus the profile
fixes behind some blockers (legal middle name, completed-degree question, SQL covered by SQLite). Example profile and a
throwaway DB only; no browser, no AI calls."""
import copy, json, re, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import answers, dashboard, tailor
from fastapi.testclient import TestClient

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


TIMEOUT = ('Applier error: TimeoutError: Locator.click: Timeout 30000ms exceeded.\nCall log:\n  - waiting for get_by_role('
           '"button", name=re.compile(r"^\\s*(sign ?in|log ?in|login|continue|next|submit)\\s*$"')
CASES = {   # real blocker texts (shapes copied from the Needs Me queue) -> group
    TIMEOUT: "timeout",
    "Applier error: Error: Page.goto: net::ERR_INTERNET_DISCONNECTED at https://x.example.com": "timeout",
    "Filled step 1 but found no Next or Submit button on jobs.example.com: checkboxes: input[checkbox] vis=false": "stall",
    "Could not locate the Submit button": "stall",
    "Gave up after 14 form pages": "stall",
    "Workday only loads in a visible browser — apply manually (no window is opened: VISIBLE_PASS = False)": "stall",
    "CAPTCHA required — apply manually": "access",
    "Could not sign in / create a portal account after 3 tries — apply manually": "access",
    "Workday sent a verification email to you@example.edu — click the link in it, then re-run this job": "access",
    "Posting appears closed (step 1, careers.example.com)": "closed",
    "Unrecognized sign-in page on x.ultipro.com (“This opportunity is currently not available.”) — apply manually": "closed",
    "Required question not covered by profile: “Have you done robotics?” — AI helper unavailable (GeminiError)": "ai",
    "AI helper unavailable: Gemini model 'gemini-x' not found": "ai",
    "Required question not covered by profile: “What interests you in this role? (Max 500 words)” — AI helper skipped: "
    "long-form / own-words answers need you": "question",
    "Required GPA field (first-semester freshman, no GPA yet): “Current GPA”": "question",
    "Required cover letter upload (not the résumé): “Cover letter”": "question",
    "No confirmation after Submit — check manually before resubmitting": "unconfirmed",
    "CAPTCHA after Submit — application NOT confirmed (check manually, do NOT blindly resubmit)": "unconfirmed",
    "Résumé tailoring: Required skills you don't have (C++, C) and none of yours are named — review before applying": "resume",
    "LinkedIn Easy Apply is not automated (your choice) — apply on LinkedIn manually": "other",
    # visa / sponsorship wins over every other group, even when the AI helper also failed on it
    "Required question not covered by profile: “Will you require sponsorship?” — AI helper unavailable (GeminiError)": "visa",
    "No matching option for “Will you require sponsorship for employment now or in the future?”": "visa",
    None: "other",
}
for reason, want in CASES.items():
    got = dashboard.blocker_kind(reason)[0]
    ok(got == want, f"{want:<11} <- {str(reason)[:70]!r}" + ("" if got == want else f" (got {got})"))

# ---- headline: debug noise dropped, raw timeout rewritten, stored text untouched
h = dashboard.blocker_headline(TIMEOUT)
ok("Call log" not in h and "get_by_role" not in h and "30 s" in h and "Locator.click" in h, "timeout headline is short and readable")
h = dashboard.blocker_headline("Filled step 1 but found no Next or Submit button on jobs.example.com: checkboxes: input[x] vis=false")
ok(h == "Filled step 1 but found no Next or Submit button on jobs.example.com", "form-scan dump cut from the headline")
plain = "CAPTCHA required — apply manually"
ok(dashboard.blocker_headline(plain) == plain, "plain blockers are shown unchanged")
ok(dashboard.blocker_headline("a | b") == "a | b", "multi-part blockers keep every part")
ok(len(dashboard.blocker_headline("x" * 900)) <= 240, "very long blockers are clipped in the headline")
ok(dashboard.blocker_headline(None) == "", "no blocker -> empty headline")

# ---- counts: every job in exactly one group; chips ordered with the risky groups first
jobs = [{"blocker_reason": r} for r in CASES]
kc = dashboard.kind_counts(jobs)
ok(sum(n for *_, n in kc) == len(jobs), "chip counts add up to the Needs Me total")
ok([k for k, *_ in kc][:2] == ["visa", "unconfirmed"], "Visa / Auth and Submit unconfirmed chips come first")
ok(all(n > 0 for *_, n in kc), "empty groups get no chip")

# ---- unconfirmed submits are never bulk re-queued
for r, want in CASES.items():
    if want == "unconfirmed":
        ok(dashboard.NO_RERUN.search(r) is not None, f"Re-run all skips {r[:40]!r}")

# ---- rendered Needs Me tab
db.init_db()
now = db.now()
with db.connect() as c:
    for i, r in enumerate([TIMEOUT, "CAPTCHA required — apply manually",
                           "No confirmation after Submit — check manually before resubmitting",
                           "Required question not covered by profile: “Visa status?” — AI helper unavailable (GeminiError)"], 1):
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, blocker_reason, apply_url, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (i, f"s{i}", f"Co{i}", "Software Intern", "NEEDS_YOU", r, "https://x.example.com", now, now))
html = TestClient(dashboard.app).get("/partials/tab/needs").text
ok('data-kind="timeout"' in html and "Page timeout / error <span" in html, "timeout chip + row group rendered")
ok('data-kind="access"' in html and 'data-kind="unconfirmed"' in html and 'data-kind="visa"' in html, "every row carries its group")
ok('>All <span class="n">4</span>' in html, "All chip counts every row")
ok("Timed out after 30 s" in html and "Full error:" in html and "Call log:" in html,
   "timeout row shows the headline, full error kept under more")
ok("Submit unconfirmed — check before resubmitting" in html and "Visa / Auth — your answer needed" in html,
   "risky groups get the red badge")
with db.connect() as c:
    ok(c.execute("SELECT blocker_reason FROM jobs WHERE id=1").fetchone()[0] == TIMEOUT, "stored blocker text is not modified")

# ---- counts cover the WHOLE queue even when the table shows only TAB_LIMIT rows; a group filter runs before the limit
orig_limit = dashboard.TAB_LIMIT
dashboard.TAB_LIMIT = 2
cl = TestClient(dashboard.app)
html = cl.get("/partials/tab/needs").text
ok('>All <span class="n">4</span>' in html and html.count('<tr data-kind=') == 2, "All chip counts every Needs Me job, not just the rendered rows")
ok("Showing the newest 2 of 4" in html, "a truncated table says so")
ok(re.search(r'data-kind="timeout"[^>]*>Page timeout / error <span class="n">1</span>', html) is not None,
   "group chip counts cover the whole queue")
html = cl.get("/partials/tab/needs", params={"kind": "access"}).text
ok(html.count('<tr data-kind="access"') == 1 and '<tr data-kind="timeout"' not in html, "?kind= shows only that group's rows")
ok('class="chip kind on" data-kind="access"' in html and '>All <span class="n">4</span>' in html
   and 'class="chip kind on" data-kind=""' not in html, "group view keeps the full counts and marks only its chip")
ok("Showing the newest" not in html, "a small group is not truncated")
ok(cl.get("/partials/tab/needs", params={"kind": "nonsense"}).status_code == 200, "unknown group falls back to All")
ok('hx-get="/partials/tab/needs?kind=visa"' in html, "chips reload the tab on the server (no client-only filter)")
dashboard.TAB_LIMIT = orig_limit

# ---- profile fixes behind some blockers (example profile; never invents a value)
BASE = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())


def res(label, p=None, kind="text", req=True, options=None):
    return answers.resolve({"label": label, "kind": kind, "required": req, "value": "", "options": options or []}, p or BASE)


a = res("Legal middle name")
ok(a.action == "block" and "middle name" in a.value, "required legal middle name with none in profile -> Needs Me (no guess)")
ok(res("Legal middle name", req=False).action == "skip", "optional legal middle name -> left blank")
p = copy.deepcopy(BASE)
p["personal"]["middle_name"] = "Q"
ok(res("Legal Middle Name", p).value == "Q", "middle name filled only from profile.personal.middle_name")
hs = copy.deepcopy(BASE)
hs.setdefault("standard_answers", {})["highest_completed_degree"] = "High School Diploma"
a = res("Have you completed your undergraduate or graduate degree?", hs, kind="radio", options=["Yes", "No"])
ok(a.action == "choice" and answers.pick_option(["Yes", "No"], a.value) == "No", "completed-degree question -> No (high-school diploma in profile)")
nd = copy.deepcopy(BASE)
nd.setdefault("standard_answers", {})["highest_completed_degree"] = ""
a = res("Have you completed your undergraduate or graduate degree?", nd, kind="radio", options=["Yes", "No"])
ok(not (a.action == "choice" and answers.pick_option(["Yes", "No"], a.value) == "No" and "high-school" in (a.note or "")),
   "completed-degree rule needs the profile fact (not assumed)")
for q in ("Are you legally authorized to work in the U.S.?", "Will you now or in the future require visa sponsorship?"):
    a = res(q, kind="radio", options=["Yes", "No"])
    ok("AI" not in (a.note or ""), f"work-auth question never answered by the AI helper: {q[:40]!r}")

# ---- tailoring: SQLite covers a required "SQL" (no false skill-mismatch escalation); real gaps still flagged
have = {"Python", "SQLite"}
miss, _ = tailor.find_gaps("Requirements: experience with SQL and Excel.", "", have)
ok(miss == ["Excel"], "required SQL is covered by SQLite; Excel still a gap")
miss, _ = tailor.find_gaps("Requirements: experience with SQL.", "", {"Python"})
ok(miss == ["SQL"], "without SQLite, SQL is still a gap")
cand = json.loads((Path(__file__).resolve().parent.parent / "data" / "candidate.example.json").read_text())
plan = tailor.plan_for({"id": 1, "title": "Data Intern", "jd_text": "Requirements: experience with SQL and Excel. " * 20}, cand)
shown = {s for v in plan.skills_by_category.values() for s in v}
ok("SQL" not in shown and "Excel" not in shown, "gap skills are never added to the résumé")

print("\nall blocker-triage tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

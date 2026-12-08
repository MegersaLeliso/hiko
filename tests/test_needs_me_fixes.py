"""Needs Me backlog fixes: school-SSO detection, JD usability / dead postings, master-résumé fallback when no JD
was captured, school-name answers, and the safe bulk re-queue (uses the example profile and a temp DB only)."""
import asyncio, copy, json, sqlite3, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import answers, applier, db, filter as jfilter, tailor
from ats.core import Blocked
from ats.google_sso import idp_host, sso_expired_message

fails = 0


def check(name, cond):
    global fails
    if not cond:
        fails += 1
        print("FAIL", name)


# ---- school identity provider pages (Google SSO -> vassar.onelogin.com when the school session expired)
check("onelogin is an IdP", idp_host("https://vassar.onelogin.com/login2/?saml=1") == "vassar.onelogin.com")
check("okta is an IdP", idp_host("https://acme.okta.com/app/x") == "acme.okta.com")
check("school weblogin is an IdP", idp_host("https://weblogin.example.edu/idp/profile") == "weblogin.example.edu")
for u in ("https://accounts.google.com/o/oauth2", "https://careers.ibm.com/job", "https://jobs.lever.co/x/1",
          "https://acme.wd5.myworkdayjobs.com/x", "https://myjobs.adp.com/x", "https://notonelogin.com.evil.io/"):
    check(f"not an IdP: {u}", idp_host(u) is None)
check("SSO message tells the user how to fix it", "./run.sh login" in sso_expired_message("vassar.onelogin.com"))

# ---- JD usability + dead postings
REAL_JD = ("About the role: you will build internal tools. Responsibilities: write Python services. "
           "Qualifications: currently pursuing a degree in Computer Science; experience with Git. ") * 3
check("real JD is usable", tailor.jd_usable(REAL_JD))
check("cookie banner is not usable", not tailor.jd_usable("Manage Cookie Consent To provide the best experiences, we use "
                                                         "technologies like cookies to store device information. " * 5))
check("short text is not usable", not tailor.jd_usable("Software Engineer Intern. Responsibilities. Qualifications."))
gm = ("Skip to main content English Sign In Career Home Search for Jobs The page you are looking for doesn't exist. "
      "Search for Jobs Follow Us Privacy")
check("Workday 404 is a closed posting", (jfilter.posting_gone(gm) or "").startswith("Posting closed"))
check("'no longer accepting applications' is closed", jfilter.posting_gone("This job is no longer accepting applications.") is not None)
check("a real JD mentioning 'filled' elsewhere is NOT closed",
      jfilter.posting_gone(REAL_JD + " Similar jobs: this position has been filled.") is None)
check("plain landing page is not 'closed'", jfilter.posting_gone("Careers at Acme. Search jobs. Sign in.") is None)
check("iCIMS frames are read", jfilter.JD_FRAME_RX.search("https://careers-acme.icims.com/jobs/1/intern/job?in_iframe=1"))

# ---- tailoring: no JD -> master résumé; real fit escalations -> still Needs Me
import resume_render, resumes_db


class _R:
    def __init__(self, d):
        self.pdf = Path(d) / "a" / "b" / "1" / "X_Resume.pdf"


async def _prep(job):
    prof = {"_job": {"company": job["company"], "title": job["title"]}}
    log: list = []
    try:
        await applier.prepare_resume(job, prof, log)
        return "ok", prof, log
    except Blocked as e:
        return f"blocked: {e}", prof, log

with tempfile.TemporaryDirectory() as d:
    resume_render.render = lambda plan, cand, jid: asyncio.sleep(0, _R(d))
    resumes_db.record = lambda *a, **k: 7
    resumes_db.record_failure = lambda *a, **k: 8
    tailor.load_candidate = lambda *a, **k: json.loads((Path(__file__).resolve().parent.parent / "data" / "candidate.example.json").read_text()) \
        if (Path(__file__).resolve().parent.parent / "data" / "candidate.example.json").exists() else None
    real_plan_for = tailor.plan_for

    def fake_plan(escalate):
        def pf(job, cand=None):
            p = real_plan_for({**job, "jd_text": REAL_JD}, cand) if cand else None
            if p is None:
                p = tailor.Plan(job_id=job["id"], role_tags=["software"], matched_skills=[], skills_by_category={}, projects=[],
                                experience=[], leadership=[], coursework_current=[], coursework_planned=[], planned_term="",
                                section_order=[], missing_required=[], missing_preferred=[], hard_blockers=[], score=0)
            p.escalate = escalate
            return p
        return pf

    applier.TAILOR_MODE = "on"
    job = {"id": 1, "company": "Acme", "title": "Software Intern", "jd_text": ""}
    tailor.plan_for = fake_plan(f"{tailor.NO_JD_ESCALATION} (login/cookie page or too short) — can't tailor safely")
    res, prof, log = asyncio.run(_prep(job))
    check("no JD -> not blocked", res == "ok")
    check("no JD -> master résumé (no tailored path set)", not prof["_job"].get("resume_path"))
    check("no JD -> logged", any("master résumé" in l for l in log))
    check("master résumé is what gets uploaded", answers.resume_for(prof) == str(applier.RESUME_PATH))

    tailor.plan_for = fake_plan("Required skills you don't have (SQL, Excel) and none of yours are named — review")
    res, prof, _ = asyncio.run(_prep(job))
    check("skill-gap escalation still goes to Needs Me", res.startswith("blocked: Résumé tailoring"))

    tailor.plan_for = fake_plan("")
    res, prof, _ = asyncio.run(_prep(job))
    check("clean plan uploads the tailored résumé", res == "ok" and prof["_job"].get("resume_path", "").endswith("X_Resume.pdf"))
    tailor.plan_for = real_plan_for

# ---- school-name questions
P = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())
P["_job"] = {"company": "Acme", "title": "Software Intern"}
school = P["education"]["university"]
for L in ("What is the name of the school or institution you currently attend or most recently attended?",
          "What college are you currently attending or most recently graduated from?",
          "Which university do you currently attend?"):
    a = answers.resolve({"label": L, "kind": "text", "required": True, "value": "", "options": []}, copy.deepcopy(P))
    check(f"school answer: {L[:50]}", a.action == "text" and a.value == school)
a = answers.resolve({"label": "What year are you currently attending?", "kind": "text", "required": True, "value": "", "options": []},
                    copy.deepcopy(P))
check("'what year are you attending' is NOT answered with the school name", a.value != school)
a = answers.resolve({"label": "Are you legally authorized to work in the United States?", "kind": "radio", "required": True,
                     "value": "", "options": ["Yes", "No"]}, copy.deepcopy(P))
check("work-authorization rule unchanged (not routed to the school answer)", a.value != school)

# ---- bulk re-queue never touches anything that may already have been submitted
with tempfile.TemporaryDirectory() as d:
    db.DB_PATH = Path(d) / "jobs.db"
    db.init_db()
    rows = [("No usable job description", "", "u1"),
            ("Stuck on the same page after clicking Next (step 4) vassar.onelogin.com", "", "u2"),
            ("No confirmation after Submit — check manually before resubmitting", "clicked Submit", "u3"),
            ("No usable job description", "clicked Submit\nCAPTCHA after Submit", "u4"),
            ("Job took longer than 8 minutes and was stopped", "", "u5"),
            ("No usable job description", "", None)]
    with db.connect() as c:
        for r, lg, url in rows:
            c.execute("INSERT INTO jobs (source_url, company, title, status, blocker_reason, run_log, apply_url, created_at, updated_at) "
                      "VALUES (?, 'Acme', 'Intern', 'NEEDS_YOU', ?, ?, ?, ?, ?)", (f"s-{r}-{url}", r, lg, url, db.now(), db.now()))
    picked = applier.requeue_needs_me(r"usable job description|onelogin|Submit|took longer", apply=False)
    check("preview finds only the safe rows", sorted(p["apply_url"] for p in picked) == ["u1", "u2"])
    with db.connect() as c:
        check("preview changes nothing", c.execute("SELECT COUNT(*) FROM jobs WHERE status='NEEDS_YOU'").fetchone()[0] == 6)
    applier.requeue_needs_me(r"usable job description", apply=True, to="RESOLVED")
    with db.connect() as c:
        st = dict(c.execute("SELECT apply_url, status FROM jobs").fetchall())
    check("requeue to RESOLVED", st["u1"] == "RESOLVED" and st["u4"] == "NEEDS_YOU" and st[None] == "NEEDS_YOU")

print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

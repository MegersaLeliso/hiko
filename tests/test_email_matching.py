"""Email -> application matching and invite handling (email_tracker.py): spacing-tolerant company names, invites from
senders that match no tracked application are opened and recorded (never silently dropped), earlier skips are
re-checked once, and the digest reports them. Throwaway DB, Gmail stubbed — no browser, no real mail."""
import asyncio, json, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import digest, email_tracker as et

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


INVITE = "Acme Labs invited you to interview for Software Engineering Intern - Full-Stack (TypeScript + Java)"
ROUND1 = "Sam, your first-round interview for Software Engineering Intern - Full-Stack at AcmeLabs"

# ---- invite detection from subject / preview only
ok(et.looks_like_invite(INVITE, ""), "'X invited you to interview for …' is an invite")
ok(et.looks_like_invite(ROUND1, ""), "'your first-round interview for …' is an invite")
ok(et.looks_like_invite("Complete your HackerRank assessment", ""), "assessment invite")
ok(not et.looks_like_invite("Thank you for applying to Initech", ""), "receipt is not an invite")
ok(not et.looks_like_invite("Applied Intelligence News: AI ROI, Customer Success", ""), "newsletter is not an invite")
ok(not et.looks_like_invite("Interview prep webinar this Thursday", "Join our webinar"), "webinar is not an invite")
ok(not et.looks_like_invite("Your verification code", "invited you to interview"), "verification mail is not an invite")

# ---- a receipt line in the body doesn't hide an invite that the subject itself announces
RECEIPT_BODY = "Thank you for applying to Acme Labs! Your first-round interview is a 20-minute video conversation."
ok(et.classify(ROUND1, RECEIPT_BODY) == "interview", "interview subject + 'thank you for applying' body -> interview")
ok(et.classify("Your coding assessment for Acme Labs", "Thank you for applying. Complete the coding challenge below.")
   == "assessment", "assessment subject + receipt body -> assessment")
ok(et.classify("Application received — Acme Labs", "Thank you for applying. Your first-round interview may follow.") is None,
   "receipt SUBJECT still wins (interview only mentioned)")
ok(et.classify("Thanks for applying to Acme Labs", "We received your application. Shortlisted candidates are invited to interview.")
   is None, "receipt describing the process is still a receipt")
ok(et.classify("Your application to Acme Labs", "Thank you for applying! Next round interview details to follow.") is None,
   "neutral subject + receipt body is still a receipt")

# ---- company name guessed for display
ok(et.guess_company(INVITE) == "Acme Labs", "company from 'X invited you to …'")
ok(et.guess_company(ROUND1) == "AcmeLabs", "company from '… interview … at X'")
ok(et.guess_company("Next steps") == "Unknown company", "no guess -> Unknown company")

# ---- spacing-tolerant company matching, both directions
J = lambda i, co, t="Software Engineering Intern": {"id": i, "company": co, "title": t}
ids = lambda hits: [j["id"] for j in hits[0]]
ok(ids(et.match_jobs("AcmeLabs Careers", "Interview invitation", "", [J(1, "Acme Labs Inc"), J(2, "Initech")])) == [1],
   "'Acme Labs Inc' job matches mail from 'AcmeLabs'")
ok(ids(et.match_jobs("Acme Labs <jobs@example.com>", "Interview invitation", "", [J(3, "AcmeLabs")])) == [3],
   "'AcmeLabs' job matches mail from 'Acme Labs'")
ok(ids(et.match_jobs("Me Ta Travel", "Interview", "", [J(4, "Meta")])) == [], "short names never match across words")
ok(ids(et.match_jobs("Pineapple Express", "Interview", "", [J(5, "Apple")])) == [], "no match inside a longer word")
ok(ids(et.match_jobs("Minitab", "Important information about your Job Application With Minitab", "",
                     [J(6, "Minitab"), J(7, "Initech")])) == [6], "ordinary single-word match unchanged")

# ---- full sync with stubbed Gmail: invite from an unknown company is opened, recorded and reported
db.init_db()
now = datetime.now(db.LOCAL_TZ)
mail_date = f"{now:%a, %b %-d, %Y, %-I:%M %p}"
with db.connect() as c:
    c.execute("INSERT INTO jobs (id, company, title, status, source_url, apply_url, applied_at, outcome, created_at, updated_at) VALUES "
              "(10, 'Initech', 'Backend Intern', 'APPLIED', 'https://example.com/s10', 'https://example.com/10', ?1, 'waiting', ?1, ?1)",
              ((datetime.now(timezone.utc) - timedelta(days=5)).isoformat(timespec="seconds"),))
    # an earlier sync skipped this invite as unrelated (the old behavior): it must be looked at again
    c.execute("INSERT INTO email_outcomes VALUES ('t-round1', '[]', 'ignored', ?, ?, ?)", (ROUND1, mail_date, db.now()))
    c.execute("INSERT INTO email_outcomes VALUES ('t-old-news', '[]', 'ignored', 'Weekly news', ?, ?)", (mail_date, db.now()))

MAIL = [
    {"key": "t-invite", "sender": "Acme Labs Inc. talent@example.com", "subject": INVITE, "snippet": "We'd love to meet", "date": mail_date},
    {"key": "t-round1", "sender": "AcmeLabs Caree. talent@example.com", "subject": ROUND1, "snippet": "Pick a time", "date": mail_date},
    {"key": "t-news", "sender": "Newsletter news@example.com", "subject": "Weekly news", "snippet": "Top stories", "date": mail_date},
    {"key": "t-reject", "sender": "Initech no-reply@example.com", "subject": "Your Initech application",
     "snippet": "Unfortunately", "date": mail_date},
]
BODIES = {"t-invite": "Hi Sam, Acme Labs invited you to interview. Please select a time for your interview.",
          "t-round1": "Your first-round interview is ready. Please schedule your interview here.",
          "t-reject": "Unfortunately we decided to move forward with other candidates for the Backend Intern role.",
          "t-news": "Top stories this week."}
opened_bodies, searched = [], []


async def fake_search(tab, q):
    searched.append(q)
    return [dict(m) for m in MAIL]


async def fake_read(tab, q, row):
    opened_bodies.append(row["key"])
    return BODIES[row["key"]]


class Tab:
    async def close(self): pass


class Ctx:
    async def new_page(self): return Tab()


et._search, et._read = fake_search, fake_read
st = asyncio.run(et.sync(Ctx(), days=3, log=lambda *_: None))
with db.connect() as c:
    rows = {k: (ids, o) for k, ids, o in c.execute("SELECT msg_key, job_ids, outcome FROM email_outcomes")}
    initech = c.execute("SELECT outcome FROM jobs WHERE id=10").fetchone()[0]
ok("t-invite" in opened_bodies and rows["t-invite"] == ("[]", "interview"), "unknown-company invite opened and recorded as interview")
ok("t-round1" in opened_bodies and rows["t-round1"] == ("[]", "interview"), "invite skipped by an older sync is re-checked")
ok("t-news" not in opened_bodies and rows.get("t-news", ("", ""))[1] == "ignored", "unrelated mail still not opened")
ok(initech == "rejected" and st["changed"] == 1, "matched rejection still updates the tracked job")
ok(st["untracked"] == 2, "stats count invites not linked to an application")
u = et.untracked_invites(14)
ok(len(u) == 2 and {x["company"] for x in u} == {"Acme Labs", "AcmeLabs"} and all(x["outcome"] == "interview" for x in u),
   "untracked_invites lists them with a company guess (dashboard)")

# second sync: nothing is re-read
opened_bodies.clear()
asyncio.run(et.sync(Ctx(), days=3, log=lambda *_: None))
ok(opened_bodies == [], "recorded invites are not re-read on the next sync")

# ---- digest: untracked invites are announced as interview requests, clearly labelled
with db.connect() as c:
    d = digest.collect(c, datetime.now(timezone.utc))
titles = [i["title"] for i in d["new"]["interview"]]
ok(titles.count("not linked to a tracked application") == 2, "digest lists untracked invites as new interview requests")
ok(digest.select_subject(len(d["new"]["interview"]), len(d["new"]["assessment"])).startswith("Good News"),
   "digest subject reflects the interview invites")
b = digest.format_body({**d, "sync": "ok"}, datetime.now(db.LOCAL_TZ))
ok("• Acme Labs — not linked to a tracked application" in b, "digest body names company and says it isn't linked")

print("\nall email-matching tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

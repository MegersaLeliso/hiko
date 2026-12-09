"""Keep / Remove for invite emails not linked to a tracked application (dashboard Applied tab).
Throwaway DB, no browser, no mail: choices persist across reloads and email checks, and never change job outcomes."""
import sys, tempfile, warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import dashboard, digest, email_tracker as et
from fastapi.testclient import TestClient

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


db.init_db()
now = db.now()
old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
with db.connect() as c:
    for i, (status, outcome) in enumerate([("APPLIED", "interview"), ("APPLIED", "waiting"), ("APPLIED", "waiting"),
                                           ("MANUALLY_APPLIED", "rejected"), ("APPLIED", "assessment")], start=1):
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, outcome, created_at, updated_at, applied_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (i, f"s{i}", f"Co{i}", "Intern", status, outcome, now, now, now))
    rows = [("m-acme", "[]", "interview", "Acme Labs invited you to interview for Software Engineering Intern", "Dec 7", now),
            ("m-quiz", "[]", "assessment", "Complete your HackerRank assessment from Globex", "Dec 6", now),
            ("m-linked", "[1]", "interview", "Interview with Co1", "Dec 5", now),
            ("m-news", "[]", "ignored", "Newsletter", "Dec 5", now),
            ("m-old", "[]", "interview", "Old invite from Initech", "Nov 8", old),
            ("m-weird", "[]", "interview", "Interview at Weird \"Co\" <b>&'</b>", "Dec 4", now)]
    c.executemany("INSERT INTO email_outcomes VALUES (?,?,?,?,?,?)", rows)


def keys():
    return [u["key"] for u in et.untracked_invites(14)]


def counts():
    return dashboard.outcome_counts()


def jobs_snapshot():
    with db.connect() as c:
        return c.execute("SELECT id, status, outcome, outcome_note, outcome_updated_at, updated_at FROM jobs ORDER BY id").fetchall()


before_counts, before_jobs = counts(), jobs_snapshot()
ok(set(keys()) == {"m-acme", "m-quiz", "m-weird"}, "only unlinked interview/assessment emails in the last 14 days are listed")
ok(all(not u["kept"] for u in et.untracked_invites(14)), "nothing is marked kept yet")

# ---- Keep
ok(et.review_invite("m-acme", "kept"), "keep an invite")
u = {x["key"]: x for x in et.untracked_invites(14)}
ok(u["m-acme"]["kept"] and not u["m-quiz"]["kept"], "kept invite stays listed and is marked kept")

# ---- Remove
ok(et.review_invite("m-quiz", "removed"), "remove an invite")
ok("m-quiz" not in keys(), "removed invite is hidden")
ok(et.removed_invite_keys() == {"m-quiz"}, "removed key recorded")

# ---- persists across an email check rewriting the same thread (INSERT OR REPLACE in email_outcomes)
et._remember({"key": "m-quiz", "subject": "Complete your HackerRank assessment from Globex", "date": "Dec 6"}, [], "assessment", False)
et._remember({"key": "m-acme", "subject": "Acme Labs invited you to interview for Software Engineering Intern", "date": "Dec 7"},
             [], "interview", False)
ok("m-quiz" not in keys(), "removed invite stays hidden after an email check re-records it")
ok({x["key"]: x["kept"] for x in et.untracked_invites(14)}.get("m-acme") is True, "kept invite stays kept after an email check")

# ---- Remove after Keep, and a kept invite outlives the 14-day window
ok(et.review_invite("m-old", "kept"), "keep an older invite")
ok("m-old" in keys(), "kept invite stays visible past the 14-day window")
ok(et.review_invite("m-old", "removed") and "m-old" not in keys(), "a kept invite can still be removed")

# ---- only real unlinked invites can be reviewed
ok(not et.review_invite("m-linked", "removed"), "a linked (tracked) email cannot be removed here")
ok(not et.review_invite("m-news", "kept"), "an ignored email cannot be kept")
ok(not et.review_invite("nope", "kept"), "unknown key is refused")
try:
    et.review_invite("m-acme", "archived")
    ok(False, "bad decision raises")
except ValueError:
    ok(True, "bad decision raises")

# ---- tracked application counts and job rows are untouched
ok(counts() == before_counts, f"Interviews / Waiting / … counts unchanged ({counts()})")
ok(jobs_snapshot() == before_jobs, "no job row changed")
ok(counts()["interview"] == 1 and counts()["waiting"] == 2, "counts still reflect only tracked applications")

# ---- digest does not announce removed invites
with db.connect() as c:
    d = digest.collect(c, datetime.now(timezone.utc))
subjects = [x.get("subject", "") for xs in d.get("new", {}).values() for x in xs] if isinstance(d.get("new"), dict) else []
ok(not any("HackerRank" in s for s in subjects), "digest skips a removed invite")
ok(any("Acme Labs" in s for s in subjects), "digest still lists a kept invite")

# ---- dashboard: section on the Applied tab, buttons, endpoint
client = TestClient(dashboard.app)
html = client.get("/partials/tab/applied").text
ok('id="invites"' in html and "Invite emails not linked to a tracked application" in html, "Applied tab renders the invites section")
ok("Acme Labs" in html and "Kept" in html and "HackerRank" not in html, "section shows kept invite, hides removed one")
ok(html.count('"decision": "removed"') == 2 and html.count('"decision": "kept"') == 1,
   "Remove on every item, Keep only on items not yet kept")
ok("Dec 7" in html, "timestamp shown")
ok("<b>&" not in html, "subject is HTML-escaped")
ok('id="invites"' not in client.get("/partials/tab/needs").text, "section only on the Applied tab")

r = client.post("/invites/review", data={"key": "m-weird", "decision": "kept"})
ok(r.status_code == 200 and 'id="invites"' in r.text and r.text.count("badge-kept") == 2, "Keep endpoint returns the refreshed section")
r = client.post("/invites/review", data={"key": "m-weird", "decision": "removed"})
ok(r.status_code == 200 and "Weird" not in r.text, "Remove endpoint hides it in the refreshed section")
ok("Weird" not in client.get("/partials/tab/applied").text, "removal persists across a reload")
ok(client.post("/invites/review", data={"key": "m-acme", "decision": "x"}).status_code == 400, "bad decision -> 400")
ok(client.post("/invites/review", data={"key": "m-linked", "decision": "removed"}).status_code == 404, "linked email -> 404")
ok(counts() == before_counts and jobs_snapshot() == before_jobs, "endpoint left application counts and jobs untouched")

# removing the last one leaves an empty (hidden) swap target
et.review_invite("m-acme", "removed")
r = client.get("/partials/tab/applied").text
ok('id="invites"' in r and "is-empty" in r, "empty section is kept as a hidden swap target")

print("\nall invite-review tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

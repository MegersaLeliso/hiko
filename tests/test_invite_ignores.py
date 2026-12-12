"""Ignore rules (sender / company / subject) for invite emails not linked to a tracked application.
Throwaway DB, no browser, no mail: rules hide unlinked invites on the dashboard and in the digest, persist across
email checks, can be undone, and never touch tracked applications, their outcomes, or linked emails."""
import sys, tempfile, warnings
from datetime import datetime, timezone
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


ROLE = "Software Engineering Intern - Full-Stack (TypeScript/Next.js + Java/Spring Boot)"
db.init_db()
now = db.now()
with db.connect() as c:
    for i, (status, outcome, co) in enumerate([("APPLIED", "interview", "TheInterviews"), ("APPLIED", "waiting", "Globex"),
                                               ("APPLIED", "rejected", "Initech")], start=1):
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, outcome, created_at, updated_at, applied_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (i, f"s{i}", co, "Intern", status, outcome, now, now, now))
    # the three noisy ones from the Applied tab, plus a real unlinked invite and a linked email naming the same company
    rows = [("t-inc", "[]", "interview", f"TheInterviews Inc. invited you to interview for {ROLE}", "Dec 4", now),
            ("t-round", "[]", "interview", f"Megersa, your first-round interview for {ROLE} at TheInterviews", "Dec 4", now),
            ("t-unknown", "[]", "interview", f"You're invited to interview for {ROLE.replace(' - ', ' — ')}", "Dec 5", now),
            ("m-acme", "[]", "interview", "Acme Labs invited you to interview for Software Engineering Intern", "Dec 7", now),
            ("m-linked", "[1]", "interview", "Interview with TheInterviews", "Dec 6", now)]
    c.executemany("INSERT INTO email_outcomes VALUES (?,?,?,?,?,?)", rows)
    c.execute("INSERT INTO email_senders VALUES ('t-unknown', 'TheInterviews noreply@theinterviews.ai')")
    c.execute("INSERT INTO email_senders VALUES ('m-acme', 'Acme Recruiting <jobs@acmelabs.com>')")


def keys(**kw):
    return [u["key"] for u in et.untracked_invites(14, **kw)]


def snapshot():
    with db.connect() as c:
        return (c.execute("SELECT * FROM jobs ORDER BY id").fetchall(),
                c.execute("SELECT * FROM email_outcomes ORDER BY msg_key").fetchall(),
                c.execute("SELECT * FROM invite_reviews").fetchall())


before_counts, before = dashboard.outcome_counts(), snapshot()
ok(set(keys()) == {"t-inc", "t-round", "t-unknown", "m-acme"}, "all four unlinked invites listed before any rule")

# ---- helpers
ok(et.sender_address("TheInterviews noreply@theinterviews.ai") == "noreply@theinterviews.ai", "sender address from 'name email'")
ok(et.sender_address("Acme <Jobs@AcmeLabs.com>") == "jobs@acmelabs.com", "sender address from 'name <email>', lowercased")
ok(et.sender_address("No address") == "", "no address -> ''")
ok(et.ignore_value("company", "TheInterviews Inc.") == et.ignore_value("company", "TheInterviews") == "theinterviews",
   "company rules ignore legal suffixes")
ok(et.ignore_value("company", "Unknown company") == "", "the 'Unknown company' placeholder can't become a rule")
ok(et.ignore_value("subject", " a ") == "", "too-short values are refused (would hide everything)")
ok(not et.add_ignore_rule("company", "Unknown company") and not et.add_ignore_rule("subject", "in"), "unusable rules not stored")
try:
    et.add_ignore_rule("domain", "x.com")
    ok(False, "bad kind raises")
except ValueError:
    ok(True, "bad kind raises")

# ---- company rule: catches the guessed company and the company named in a subject
ok(et.add_ignore_rule("company", "TheInterviews Inc."), "ignore company")
ok(et.add_ignore_rule("company", "theinterviews"), "adding the same rule again is harmless")
ok(len(et.ignore_rules()) == 1, "duplicate rule not stored twice")
ok(set(keys()) == {"t-unknown", "m-acme"}, "company rule hides 'TheInterviews Inc.' and '... at TheInterviews'")
ok({u["key"]: bool(u["ignored"]) for u in et.untracked_invites(14, include_ignored=True)} ==
   {"t-inc": True, "t-round": True, "t-unknown": False, "m-acme": False}, "include_ignored reports which rule hides what")

# ---- sender rule: catches the one with no company in its subject
ok(et.add_ignore_rule("sender", "NoReply@TheInterviews.ai"), "ignore sender")
ok(keys() == ["m-acme"], "sender rule hides the 'Unknown company' invite from that sender")

# ---- subject rule
ok(et.add_ignore_rule("subject", "Acme Labs invited"), "ignore subject phrase")
ok(keys() == [], "subject rule hides a matching invite")
rid = next(r["id"] for r in et.ignore_rules() if r["kind"] == "subject")
ok(et.remove_ignore_rule(rid) and keys() == ["m-acme"], "removing a rule shows its invites again")
ok(not et.remove_ignore_rule(rid), "removing an unknown rule -> False")

# ---- rules never touch tracked applications or linked emails
ok(dashboard.outcome_counts() == before_counts and snapshot() == before,
   "jobs, outcomes, email_outcomes and Keep/Remove choices unchanged")
ok(et.ignored_by({"subject": "Interview with TheInterviews", "sender": "", "company": "TheInterviews"}, et.ignore_rules()),
   "sanity: the linked email's subject would match the company rule ...")
with db.connect() as c:
    ok(c.execute("SELECT outcome FROM jobs WHERE id=1").fetchone()[0] == "interview",
       "... yet the tracked TheInterviews application keeps its Interview outcome")

# ---- an email check re-recording a thread keeps it hidden and stores the sender for later rules
et._remember({"key": "t-inc", "subject": f"TheInterviews Inc. invited you to interview for {ROLE}", "date": "Dec 4",
              "sender": "TheInterviews <hello@theinterviews.ai>"}, [], "interview", False)
et._remember({"key": "m-new", "subject": "Please share your availability for an interview", "date": "Dec 8",
              "sender": "Hooli Talent talent@hooli.com"}, [], "interview", False)
with db.connect() as c:
    ok(dict(c.execute("SELECT msg_key, sender FROM email_senders")).get("m-new") == "Hooli Talent talent@hooli.com",
       "email check stores the sender of each thread")
ok(set(keys()) == {"m-acme", "m-new"}, "ignored invites stay hidden after an email check; new ones appear")
et._remember({"key": "m-dry", "subject": "Interview at Dry Co", "date": "Dec 8", "sender": "x@dry.co"}, [], "interview", True)
with db.connect() as c:
    ok(not c.execute("SELECT 1 FROM email_senders WHERE msg_key='m-dry'").fetchone(), "dry runs store nothing")

# ---- digest skips ignored invites, still lists the rest
with db.connect() as c:
    d = digest.collect(c, datetime.now(timezone.utc))
subjects = [x.get("subject", "") for xs in d["new"].values() for x in xs]
ok(not any("TheInterviews" in s or "You're invited" in s for s in subjects if "Interview with" not in s),
   "digest skips ignored unlinked invites")
ok(any("Acme Labs" in s for s in subjects) and any("availability" in s for s in subjects), "digest still lists the others")

# ---- dashboard
client = TestClient(dashboard.app)
html = client.get("/partials/tab/applied").text
ok("Acme Labs" in html and "TheInterviews Inc." not in html and "first-round" not in html, "Applied tab hides ignored invites")
ok("Ignoring company “theinterviews” · 2 hidden" in html, "rule list shows what each rule hides")
ok("Ignoring sender “noreply@theinterviews.ai” · 1 hidden" in html, "sender rule listed with its hidden count")
ok('"kind": "company", "value": "Acme Labs"' in html and "from jobs@acmelabs.com" in html and
   '"kind": "sender", "value": "jobs@acmelabs.com"' in html, "Ignore company / Ignore sender buttons and sender shown")
ok('name="kind" value="subject"' in html, "subject-ignore form shown")

r = client.post("/invites/ignore", data={"kind": "sender", "value": "talent@hooli.com"})
ok(r.status_code == 200 and "availability" not in r.text and 'id="invites"' in r.text, "ignore endpoint returns the refreshed section")
ok(client.post("/invites/ignore", data={"kind": "nope", "value": "Hooli"}).status_code == 400, "bad kind -> 400")
ok(client.post("/invites/ignore", data={"kind": "company", "value": "Unknown company"}).status_code == 400, "unusable value -> 400")
hid = next(r["id"] for r in et.ignore_rules() if r["value"] == "talent@hooli.com")
r = client.post("/invites/unignore", data={"rule_id": hid})
ok(r.status_code == 200 and "availability" in r.text, "unignore endpoint shows them again")
ok(client.post("/invites/unignore", data={"rule_id": 9999}).status_code == 404, "unknown rule -> 404")
ok(dashboard.outcome_counts() == before_counts, "endpoints left application counts untouched")

# all invites hidden but rules exist: section stays visible so rules can be undone
for k in ("m-acme", "m-new"):
    et.review_invite(k, "removed")
html = client.get("/partials/tab/applied").text
ok('id="invites"' in html and "is-empty" not in html and "Stop ignoring" in html, "rules stay reachable when nothing is listed")
for r in et.ignore_rules():
    et.remove_ignore_rule(r["id"])
html = client.get("/partials/tab/applied").text
ok(set(keys()) == {"t-inc", "t-round", "t-unknown"} and "TheInterviews Inc." in html,
   "with every rule gone the ignored invites come back (only Remove is permanent)")

print("\nall invite-ignore tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

"""Your own mail (Hiko's digest / status emails, notes to yourself) is never an "interview from others", never matched
to an application and never digest news; interview / assessment rows link straight to their Gmail thread, and rows
without a real thread id or known mailbox get no link (never a guessed one). Throwaway DB + temp profile; no browser."""
import asyncio, json, sys, tempfile, warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
TMP = Path(tempfile.mkdtemp())
db.DB_PATH = TMP / "test_jobs.db"                                # never touch data/jobs.db
import config, digest
config.PROFILE_PATH = TMP / "profile.json"                       # never read data/profile.json
config.PROFILE_PATH.write_text(json.dumps({"personal": {"email": "student@example.edu"}}))
digest.CONFIG_PATH = TMP / "digest.json"                         # never read data/digest.json
digest.CONFIG_PATH.write_text(json.dumps({"to": "alias@example.com"}))
import dashboard, email_tracker as et
from fastapi.testclient import TestClient

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


# ---- detection
ok(et.own_addresses() == {"student@example.edu", "alias@example.com"}, "own addresses = profile email + digest recipient")
for snd, subj in [("me student@example.edu", "anything"), ("me", "Interview tomorrow?"),
                  ("Student student@example.edu", "Interview notes"), ("Alias <ALIAS@example.com>", "Fwd: invite"),
                  ("", "Good News: Job application and 3 interview requests here"),
                  ("someone x@example.org", "Re: Just Normal Internship status of the day"),
                  ("", "Internship status: Some Assessment been requested")]:
    ok(et.self_or_digest(snd, subj) is not None, f"own / digest mail detected: {snd!r} · {subj[:40]!r}")
for snd, subj in [("Acme Talent talent@acme.example", "Acme invited you to interview"),
                  ("Megan Smith megan@acme.example", "Interview invitation"),          # 'me' only as a whole word
                  ("student@example.edu.evil.io", "Interview")]:
    ok(et.self_or_digest(snd, subj) is None, f"external mail kept: {snd!r}")

# ---- links: only real thread ids + a known mailbox
ok(et.gmail_link("1a283aa66e38ef7d|Thu, Dec 17, 2026, 6:01 AM") ==
   "https://mail.google.com/mail/u/student@example.edu/#all/1a283aa66e38ef7d", "thread key -> direct Gmail link in your account")
ok(et.gmail_link("Acme talent@x.com|Interview|Dec 4") is None, "older sender|subject keys get no link")
ok(et.gmail_link("") is None and et.gmail_link(None) is None, "no key -> no link")
ok(et.gmail_link("1a283aa66e38ef7d|Dec 17", account="") is None, "unknown mailbox -> no link")
ok(et.gmail_link("<script>|x") is None, "anything that isn't a thread id -> no link")

# ---- database: self-sent digests, an external unlinked invite, a linked interview + assessment, a link-less one
db.init_db()
now = db.now()
with db.connect() as c:
    for i, (co, outcome) in enumerate([("Acme", "interview"), ("Ramp", "assessment"), ("Oldco", "interview"),
                                       ("Waitco", "waiting")], start=1):
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, outcome, created_at, updated_at, applied_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (i, f"s{i}", co, "Intern", "APPLIED", outcome, now, now, now))
    rows = [("1a26ab93b9f48024|Dec 12", "[]", "interview", "Good News: Job application and 3 interview requests here", "Dec 12", now),
            ("1a280cf237a3d6aa|Dec 16", "[]", "interview", "Just Normal Internship status of the day", "Dec 16", now),
            ("1a2700000000abcd|Dec 15", "[]", "interview", "Interview prep notes", "Dec 15", now),
            ("1a247e1d8b489cec|Dec 5", "[]", "interview", "You're invited to interview for Software Engineering Intern", "Dec 5", now),
            ("Globex x@globex.example|Assessment|Dec 4", "[]", "assessment", "Complete your Globex assessment", "Dec 4", now),
            ("1a21fa1fbba40b34|Nov 27", "[2]", "assessment", "Ramp invited you to take an assessment", "Nov 27", now),
            ("1a2000000000aaaa|Dec 1", "[1]", "interview", "Interview with Acme", "Dec 1", now),
            ("old-key|Dec 2", "[3]", "interview", "Interview with Oldco", "Dec 2", now)]
    c.executemany("INSERT INTO email_outcomes VALUES (?,?,?,?,?,?)", rows)
    c.executemany("INSERT INTO email_senders (msg_key, sender) VALUES (?,?)",
                  [("1a26ab93b9f48024|Dec 12", "me student@example.edu"), ("1a280cf237a3d6aa|Dec 16", "me student@example.edu"),
                   ("1a2700000000abcd|Dec 15", "Student student@example.edu"),
                   ("1a247e1d8b489cec|Dec 5", "Recruiting jobs@startup.example")])
jobs_before = None
with db.connect() as c:
    jobs_before = c.execute("SELECT * FROM jobs ORDER BY id").fetchall()

inv = {u["key"]: u for u in et.untracked_invites(14, include_ignored=True)}
ok(set(inv) == {"1a247e1d8b489cec|Dec 5", "Globex x@globex.example|Assessment|Dec 4"},
   "only external invites are 'from others' (digests and notes-to-self are gone)")
ok(inv["1a247e1d8b489cec|Dec 5"]["email_url"].endswith("/#all/1a247e1d8b489cec"), "external invite carries its Gmail link")
ok(inv["Globex x@globex.example|Assessment|Dec 4"]["email_url"] is None, "invite without a thread id: no link")

links = et.outcome_email_links([1, 2, 3, 4])
ok(links.get(1, {}).get("interview", "").endswith("/#all/1a2000000000aaaa"), "linked interview -> its email")
ok(links.get(2, {}).get("assessment", "").endswith("/#all/1a21fa1fbba40b34"), "linked assessment -> its email")
ok(3 not in links and 4 not in links, "no thread id / no email -> no link")

html = TestClient(dashboard.app).get("/partials/tab/applied").text
ok("Good News: Job application" not in html and "Just Normal Internship" not in html and "Interview prep notes" not in html,
   "Applied tab shows none of your own emails")
ok(html.count("Open email ↗") == 3, "Open email links on: external invite, Acme interview, Ramp assessment")
ok('href="https://mail.google.com/mail/u/student@example.edu/#all/1a247e1d8b489cec"' in html, "invite row link rendered")
ok('target="_blank" rel="noopener noreferrer"' in html, "links open in a new tab without referrer")
r = TestClient(dashboard.app).post("/jobs/4/outcome", data={"outcome": "interview"})
ok(r.status_code == 200 and "Open email" not in r.text, "outcome set by hand with no email: no link")
r = TestClient(dashboard.app).post("/jobs/1/outcome", data={"outcome": "interview"})
ok("/#all/1a2000000000aaaa" in r.text, "re-rendered outcome keeps its email link")
with db.connect() as c:
    ok([tuple(x) for x in c.execute("SELECT * FROM jobs WHERE id IN (2,3) ORDER BY id")] ==
       [tuple(x) for x in jobs_before if x[0] in (2, 3)], "showing links never changes a job row")

# ---- digest: an earlier digest is never news (no digest-counts-itself loop)
with db.connect() as c:
    data = digest.collect(c, datetime.now(timezone.utc))
if True:
    subjects = [i["subject"] for k in ("interview", "assessment") for i in data["new"][k]]
    ok(not any("Good News" in s or "Just Normal" in s or "prep notes" in s for s in subjects), "digest ignores your own emails")
    ok(any("invited to interview" in s for s in subjects), "digest still reports the external invite")

# ---- sync: your own threads are skipped before any job matching or reading
MAIL = [{"key": "1a2900000000aaaa", "sender": "me student@example.edu", "subject": "Good News: Job application and 1 interview request here",
         "snippet": "Acme interview", "date": "Dec 17"},
        {"key": "1a2900000000bbbb", "sender": "Acme Talent talent@acme.example", "subject": "Acme invited you to interview",
         "snippet": "Pick a time", "date": "Dec 17"}]
opened = []


async def fake_search(tab, q):
    return [dict(m, tid=m["key"], key=f"{m['key']}|{m['date']}") for m in MAIL]


async def fake_read(tab, q, row):
    opened.append(row["key"])
    return "Acme invited you to interview. Please select a time for your interview."


class Tab:
    async def close(self): pass


class Ctx:
    async def new_page(self): return Tab()


et._search, et._read = fake_search, fake_read
st = asyncio.run(et.sync(Ctx(), days=3, log=lambda *_: None))
with db.connect() as c:
    own = c.execute("SELECT job_ids, outcome FROM email_outcomes WHERE msg_key='1a2900000000aaaa|Dec 17'").fetchone()
ok(st["self"] == 1 and tuple(own) == ("[]", "ignored"), "own digest recorded as ignored, never linked to a job")
ok("1a2900000000aaaa|Dec 17" not in opened and "1a2900000000bbbb|Dec 17" in opened, "own thread never opened; external one read")

print("\nall self-mail / email-link tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

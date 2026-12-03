"""Daily digest: subject priority, body formatting, 'new since last digest' bookkeeping, once-per-day claim,
schedule window, and the e-mail classifier additions. Uses a throwaway SQLite file — no real data, no sending."""
import json, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import digest, email_tracker

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


# ---- subject priority + singular/plural
ok(digest.select_subject(1, 0) == "Good News: Job application and 1 interview request here", "1 interview -> singular")
ok(digest.select_subject(3, 2) == "Good News: Job application and 3 interview requests here", "interviews beat assessments, plural")
ok(digest.select_subject(0, 1) == "Internship status: Some Assessment been requested", "assessment subject")
ok(digest.select_subject(0, 4) == "Internship status: Some Assessment been requested", "several assessments, same subject")
ok(digest.select_subject(0, 0) == "Just Normal Internship status of the day", "routine subject")

# ---- body formatting
T = {"submitted": 10, "submitted_24h": 2, "waiting": 7, "assessment": 1, "interview": 1, "rejected": 1, "needs_me": 4}
NOW = datetime(2027, 1, 5, 6, 0, tzinfo=db.LOCAL_TZ)
empty = {"new": {"interview": [], "assessment": [], "rejected": []}, "active": {"interview": [], "assessment": []}, "totals": T, "sync": "ok"}
b = digest.format_body(empty, NOW)
ok("No new interview requests, assessments or rejections" in b, "quiet day says so explicitly")
ok("NEW INTERVIEW REQUESTS (0) — none" in b and "Waiting to hear back: 7" in b, "quiet day still has totals")
ok("Tuesday, January 5, 2027 · 6:00 AM" in b, "date line")
ok("STILL IN PROGRESS" not in b, "no in-progress section when nothing is active")
item = lambda co, t="SWE Intern", s="Interview invitation", w="Jan 4, 3:00 PM": {"company": co, "title": t, "subject": s, "when": w}
busy = {"new": {"interview": [item("Acme")] + [item(f"Co{i}") for i in range(19)], "assessment": [], "rejected": []},
        "active": {"interview": [item("Globex")], "assessment": []}, "totals": T, "sync": "ok"}
b = digest.format_body(busy, NOW)
ok("  • Acme — SWE Intern" in b and "“Interview invitation” · Jan 4, 3:00 PM" in b, "item lines")
ok("NEW INTERVIEW REQUESTS (20)" in b and "… and 5 more" in b and b.count("• Co") == digest.MAX_LIST - 1, "long lists truncated")
ok("Interviews: 1 — Globex" in b, "in-progress section lists earlier news")
ok("No new interview requests" not in b, "no quiet-day line on a busy day")

# ---- rejections: only Microsoft is named; every other rejection is counted, never listed
rej = lambda *items: digest.format_body({"new": {"interview": [], "assessment": [], "rejected": list(items)},
                                         "active": {"interview": [], "assessment": []}, "totals": T, "sync": "ok"}, NOW)
b = rej(item("Microsoft", "Software Engineering Intern", "Update on your Microsoft application"),
        item("Initech", "Backend Intern", "Your application to Initech"), item("Umbrella Corp", "Data Intern", "Umbrella update"))
ok("NEW REJECTIONS (3)" in b, "rejection header counts every rejection")
ok("  • Microsoft — Software Engineering Intern" in b and "“Update on your Microsoft application”" in b, "Microsoft rejection listed with details")
ok("Initech" not in b and "Backend Intern" not in b and "Umbrella" not in b and "Data Intern" not in b,
   "non-Microsoft company, role and email subject never appear")
ok("  • 2 other rejections (companies not listed)" in b, "non-Microsoft rejections summarised as a count")
b = rej(item("MICROSOFT CORPORATION", "SWE Intern"), item("microsoft", "Explore Intern"))
ok("• MICROSOFT CORPORATION — SWE Intern" in b and "• microsoft — Explore Intern" in b and "not listed" not in b,
   "Microsoft match is case-insensitive")
b = rej(item("Initech", "Backend Intern"))
ok("NEW REJECTIONS (1)" in b and "  • 1 rejection (companies not listed)" in b and "Initech" not in b, "single non-Microsoft rejection")
b = rej(*[item(f"Co{i}") for i in range(30)])
ok("  • 30 rejections (companies not listed)" in b and "Co1" not in b and "more" not in b, "many non-Microsoft rejections: one line")
ok("Rejected: 1" in b, "totals line unchanged")
b = digest.format_body({"new": {"interview": [item("Acme")], "assessment": [item("Globex", s="Complete your assessment")],
                                "rejected": [item("Initech")]}, "active": {"interview": [], "assessment": []}, "totals": T, "sync": "ok"}, NOW)
ok("• Acme — SWE Intern" in b and "• Globex — SWE Intern" in b and "Initech" not in b, "interviews + assessments still listed normally")
ok(digest.select_subject(0, 0) == "Just Normal Internship status of the day", "rejections alone never change the routine subject")
ok(digest.select_subject(1, 1).startswith("Good News") and digest.select_subject(0, 1).startswith("Internship status"),
   "interviews, then assessments, still decide the subject")

# ---- 'new since last digest' bookkeeping (temporary DB)
db.init_db()
now_utc = datetime.now(timezone.utc)
iso = lambda dt: dt.isoformat(timespec="seconds")
with db.connect() as c:
    def job(i, co, outcome, upd, note="Subject line · date — snippet", status="APPLIED"):
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, outcome, outcome_note, outcome_updated_at, applied_at, "
                  "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (i, f"u{i}", co, "Software Intern", status, outcome, note, upd, iso(now_utc - timedelta(days=5)), db.now(), db.now()))
    job(1, "OldInterview", "interview", iso(now_utc - timedelta(days=3)))          # before the first digest -> baseline
    job(2, "FreshInterview", "interview", iso(now_utc - timedelta(hours=2)))
    job(3, "FreshAssess", "assessment", iso(now_utc - timedelta(hours=3)))
    job(4, "FreshReject", "rejected", iso(now_utc - timedelta(hours=1)))
    job(5, "ManualInterview", "interview", iso(now_utc - timedelta(hours=1)), note="set by you on the dashboard")
    job(6, "Waiting", "waiting", None)
    job(7, "Blocked", "waiting", None, status="NEEDS_YOU")
    digest.claim(c, "2027-01-04")                   # the real flow claims the day BEFORE the baseline runs
    digest.baseline_if_first(c, now_utc)
    d = digest.collect(c, now_utc)
names = lambda k: sorted(i["company"] for i in d["new"][k])
ok(names("interview") == ["FreshInterview"], "first digest: only fresh, non-manual interviews are new (baseline after claim)")
ok(names("assessment") == ["FreshAssess"] and names("rejected") == ["FreshReject"], "fresh assessment + rejection are new")
ok(sorted(j["company"] for j in d["active"]["interview"]) == ["ManualInterview", "OldInterview"], "older/manual interviews shown as in progress")
ok(d["totals"]["submitted"] == 6 and d["totals"]["needs_me"] == 1 and d["totals"]["interview"] == 3, "totals")
ok(digest.select_subject(len(d["new"]["interview"]), len(d["new"]["assessment"])).startswith("Good News"), "subject from data")
with db.connect() as c:                                     # simulate a successful send
    digest.claim(c, "2027-01-05")
    digest.mark_reported(c, d["announce"])
    digest.finish(c, "2027-01-05", "sent", "s", "test", "ok")
    d2 = digest.collect(c, datetime.now(timezone.utc))
ok(not any(d2["new"][k] for k in digest.NEWS), "next digest does not re-report anything")
with db.connect() as c:                                     # a new interview e-mail thread arrives after that digest
    c.execute("UPDATE jobs SET outcome='interview', outcome_updated_at=? WHERE id=3", (db.now(),))
    c.execute("INSERT INTO email_outcomes VALUES (?,?,?,?,?,?)",
              ("t1", json.dumps([3]), "interview", "Schedule your interview", "Jan 5, 2027, 7:00 AM", iso(datetime.now(timezone.utc) + timedelta(seconds=5))))
    c.execute("INSERT INTO email_outcomes VALUES (?,?,?,?,?,?)",          # stale: job 6 never moved to assessment
              ("t2", json.dumps([6]), "assessment", "Assessment", "Jan 5, 2027, 7:05 AM", iso(datetime.now(timezone.utc) + timedelta(seconds=5))))
    d3 = digest.collect(c, datetime.now(timezone.utc))
ok(sorted(i["company"] for i in d3["new"]["interview"]) == ["FreshAssess"], "new interview thread reported once (assessment -> interview)")
ok(d3["new"]["interview"][0]["subject"] == "Schedule your interview", "thread subject used")
ok(not d3["new"]["assessment"], "thread whose outcome the job no longer has is not reported")

# fresh news for the end-to-end run below (an interview + a non-Microsoft rejection)
with db.connect() as c:
    job(8, "Hooli", "interview", db.now())
    job(9, "Initech", "rejected", db.now())

# ---- once per day: claims survive crashes / reboots / overlapping triggers without ever doubling
import os, subprocess
dead_pid = subprocess.Popen(["true"]); dead_pid.wait(); dead_pid = dead_pid.pid      # a pid that no longer exists
other_live = os.getppid()                                                             # a live process that isn't us
with db.connect() as c:
    ok(digest.claim(c, "2027-01-06") and not digest.claim(c, "2027-01-06"), "second claim the same day refused (same process)")
    ok(not digest.claim(c, "2027-01-06", pid=other_live), "another live process can't take a fresh claim")
    c.execute("UPDATE digest_runs SET pid=? WHERE day='2027-01-06'", (dead_pid,))
    ok(digest.claim(c, "2027-01-06", pid=other_live), "claim of a crashed / rebooted process is taken over")
    old = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(timespec="seconds")
    c.execute("UPDATE digest_runs SET claimed_at=? WHERE day='2027-01-06'", (old,))
    ok(digest.claim(c, "2027-01-06"), "claim with a stale heartbeat (hung process) is taken over")
    digest.heartbeat(c, "2027-01-06")
    ok(not digest.claim(c, "2027-01-06", pid=other_live), "heartbeat keeps a live claim")
    digest.finish(c, "2027-01-06", "failed", note="x")
    ok(not digest.claim(c, "2027-01-06"), "a failed day is not hammered: waits retry_failed_minutes")
    older = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat(timespec="seconds")
    c.execute("UPDATE digest_runs SET claimed_at=? WHERE day='2027-01-06'", (older,))
    ok(digest.claim(c, "2027-01-06"), "a failed day is retried after the back-off")
    digest.finish(c, "2027-01-06", "sent")
    ok(not digest.claim(c, "2027-01-06") and not digest.claim(c, "2027-01-06", pid=dead_pid) and digest.sent_today(c, "2027-01-06"),
       "a sent day is never re-sent")
    ok(digest.claim(c, "2027-01-07"), "the next calendar day gets its own digest")

# ---- schedule window: at/after 06:00, first chance of the day, no evening cutoff
cfg = dict(digest.DEFAULTS)
at = lambda h, m: datetime(2027, 1, 5, h, m, tzinfo=db.LOCAL_TZ)
ok(not digest.is_due(at(0, 0), cfg) and not digest.is_due(at(5, 59), cfg), "never before 06:00")
ok(all(digest.is_due(at(h, m), cfg) for h, m in ((6, 0), (7, 0), (8, 0), (14, 0), (22, 30), (23, 59))),
   "due at 06:00 and any later time that day (7:00, 8:00, 22:30, 23:59)")
ok(not digest.is_due(at(7, 0), {**cfg, "enabled": False}), "disabled in config")
G = digest.scheduled_gate
ok(G(at(5, 59), cfg, None, True, False, "gmail_web") == "not due", "gate: before 6:00")
ok(G(at(8, 0), cfg, None, True, False, "gmail_web") is None, "gate: first wake at 8:00 sends")
ok(G(at(8, 0), cfg, "sent", True, False, "gmail_web") == "already sent today", "gate: sent today")
ok(G(at(8, 0), cfg, None, False, False, "gmail_web").startswith("offline"), "gate: just woke, no network yet -> retry")
ok(G(at(8, 0), cfg, None, True, True, "gmail_web").startswith("browser busy") and G(at(8, 0), cfg, None, True, True, "smtp") is None,
   "gate: busy browser only blocks the Gmail-web method")
x = digest.plist_xml(cfg)
ok("<key>Hour</key><integer>6</integer><key>Minute</key><integer>0</integer>" in x and "--scheduled" in x, "LaunchAgent fires at 6:00")
ok("<key>RunAtLoad</key><true/>" in x, "LaunchAgent runs at login / power-on")
ok("<key>StartInterval</key><integer>300</integer>" in x, "LaunchAgent re-checks every 5 minutes (wake, network back)")
ok("@" not in x, "LaunchAgent has no e-mail address in it")

# ---- dashboard hold: pipeline runs wait for a pending digest, but never for long
import dashboard
H = dashboard.digest_hold
ok(H(at(5, 40), cfg, None, None, 0) and not H(at(5, 20), cfg, None, None, 0), "hold from 30 min before 6:00")
ok(H(at(8, 0), cfg, None, None, 1000.0), "first wake at 8:00: hold until the digest is out")
ok(not H(at(8, 0), cfg, None, 0.0, 46 * 60.0), "hold capped at 45 min (offline / stuck digest can't block runs)")
ok(not H(at(8, 0), cfg, "sent", None, 0) and not H(at(8, 0), cfg, "failed", None, 0), "no hold once sent or failed")

# ---- end-to-end scheduled runs (send + Gmail sync stubbed; temporary DB; nothing leaves this machine)
import asyncio
sent_mail = []
async def fake_sync(cfg): return "synced (test)"
async def fake_send(to, subject, body, since, midnight=None):
    sent_mail.append((subject, body)); return "confirmed in Sent"
digest.sync_outcomes, digest.send_gmail_web = fake_sync, fake_send
digest.online, digest.bot_busy = (lambda *a, **k: True), (lambda: False)
digest.recipient, digest.pick_method = (lambda cfg: "test@example.invalid"), (lambda cfg, to: "gmail_web")
digest.log = lambda msg: None
always = {**digest.DEFAULTS, "hour": 0, "minute": 0}            # due whenever the test runs
day = datetime.now(db.LOCAL_TZ).date().isoformat()
R = lambda mode="scheduled", c=always: asyncio.run(digest.run(mode, c))
digest.bot_busy = lambda: True
R(); ok(not sent_mail and digest.today_state(day) is None, "busy browser: quiet exit, no claim, no failure recorded")
digest.bot_busy = lambda: False
digest.online = lambda *a, **k: False
R(); ok(not sent_mail and digest.today_state(day) is None, "offline right after wake: quiet exit, tries again later")
digest.online = lambda *a, **k: True
R(); ok(len(sent_mail) == 1 and digest.today_state(day) == "sent", "first due run of the day sends")
for _ in range(3):
    R()
R("send")
ok(len(sent_mail) == 1, "later ticks / wakes / logins / manual --send the same day never send again")
s1, b1 = sent_mail[0]
ok(s1 == "Good News: Job application and 2 interview requests here" and "• Hooli" in b1 and "• FreshAssess" in b1,
   "subject priority preserved in a real run (both unreported interviews counted and listed)")
ok("Initech" not in b1 and "NEW REJECTIONS" in b1, "Microsoft-only rejection naming preserved in a real run")
with db.connect() as c:          # crash/reboot after Gmail sent it but before it was recorded
    c.execute("UPDATE digest_runs SET status='sending', pid=?, claimed_at=? WHERE day=?", (dead_pid, db.now(), day))
async def found_in_sent(*a, **k): return "ALREADY_SENT"
digest.send_gmail_web = found_in_sent
R(); ok(len(sent_mail) == 1 and digest.today_state(day) == "sent", "crashed mid-send: Sent-folder check records it, no 2nd email")
with db.connect() as c:          # a crashed attempt that never reached Gmail: taken over and sent once
    c.execute("UPDATE digest_runs SET status='sending', pid=?, claimed_at=? WHERE day=?", (dead_pid, db.now(), day))
digest.send_gmail_web = fake_send
R(); ok(len(sent_mail) == 2 and digest.today_state(day) == "sent", "crashed before sending: retried once, then done")
with db.connect() as c:          # another live digest process is mid-send: this run must back off
    c.execute("UPDATE digest_runs SET status='sending', pid=?, claimed_at=? WHERE day=?", (other_live, db.now(), day))
R(); ok(len(sent_mail) == 2, "never sends while another live digest holds today's claim")

# ---- classifier additions
C = email_tracker.classify
ok(C("Interview confirmation: Acme", "Your video interview is on Dec 5 at 2 PM.") == "interview", "interview confirmation")
ok(C("Acme Superday invitation", "We are excited to invite you to our Superday.") == "interview", "superday")
ok(C("Next steps with Acme", "Please complete the HackerEarth assessment by Friday.") == "assessment", "HackerEarth assessment")
ok(C("Thank you for applying to Acme", "We received your application. If selected, you may be invited to a video interview.") is None,
   "receipt that mentions a possible interview stays a receipt")
ok(C("Acme application update", "Unfortunately we will not be moving forward.") == "rejected", "rejection still wins")

print("digest tests:", "OK" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)

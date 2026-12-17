"""Dashboard tab switching: each tab partial renders ITS view (Applied must never come back as the Needs Me queue),
the Applied view survives odd/legacy invite data instead of failing with a 500 (htmx would then silently leave
Needs Me on screen under the Applied tab), and the page wires tab requests so a stale or failed answer can't stick.
Throwaway DB, no browser."""
import re, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import dashboard, email_tracker as et
from fastapi.testclient import TestClient

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


db.init_db()
now = db.now()
with db.connect() as c:
    for i, (status, co, extra) in enumerate([
            ("NEEDS_YOU", "BlockedCo", "CAPTCHA required — apply manually"),
            ("APPLIED", "AppliedCo", None), ("MANUALLY_APPLIED", "ManualCo", None),
            ("FILTERED_OUT", "FilteredCo", None)], start=1):
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, blocker_reason, filter_reason, outcome, apply_url, "
                  "created_at, updated_at, applied_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (i, f"s{i}", co, "Software Intern", status, extra, "Not US-based" if status == "FILTERED_OUT" else None,
                   "interview" if co == "AppliedCo" else "waiting", f"https://jobs.example.com/{i}", now, now, now))
    c.execute("INSERT INTO email_outcomes VALUES ('m1','[]','interview','Acme Labs invited you to interview','Dec 7',?)", (now,))

client = TestClient(dashboard.app, raise_server_exceptions=False)


def view(html):
    m = re.search(r'data-view="(\w+)"', html)
    return m.group(1) if m else None


# ---- each partial renders its own view
r = client.get("/partials/tab/applied")
ok(r.status_code == 200, "Applied partial loads (200)")
ok(view(r.text) == "applied", "Applied partial is marked data-view=applied")
ok("AppliedCo" in r.text and "ManualCo" in r.text, "Applied list shows submitted applications")
ok("BlockedCo" not in r.text and "Blocked by" not in r.text and "/retry" not in r.text,
   "Applied list is NOT the Needs Me queue (no Blocked by / Retry)")
ok("<th>Outcome</th>" in r.text, "Applied list has the Outcome column")
ok('class="row-others"' in r.text and "Acme Labs" in r.text and "Interview from others" in r.text,
   "Applied table includes unlinked invites as 'interview from others' rows")
ok('id="invites"' not in r.text, "no separate invites card above the table")

r = client.get("/partials/tab/needs")
ok(r.status_code == 200 and view(r.text) == "needs" and "BlockedCo" in r.text and "AppliedCo" not in r.text,
   "Needs Me partial renders the Needs Me queue")
r = client.get("/partials/tab/filtered")
ok(r.status_code == 200 and view(r.text) == "filtered" and "FilteredCo" in r.text, "Filtered out partial renders its list")

# switching back and forth keeps returning the right view (no server-side 'current tab' state)
seq = ["needs", "applied", "needs", "filtered", "applied"]
ok([view(client.get(f"/partials/tab/{t}").text) for t in seq] == seq, "needs→applied→needs→filtered→applied each render their own view")
ok(view(client.get("/partials/tab/applied", params={"q": "Applied", "source": ""}).text) == "applied",
   "Applied with search/source params (as the page sends them) still renders Applied")

# ---- Applied survives odd invite data instead of a 500 (the original bug: stale code + new template)
orig = et.untracked_invites
et.untracked_invites = lambda days=14: [{"outcome": "interview", "subject": "Old-style invite", "when": "Dec 1", "company": "OldCo"}]
r = client.get("/partials/tab/applied")
ok(r.status_code == 200 and view(r.text) == "applied" and "OldCo" in r.text, "legacy invite dicts (no key/kept) still render Applied")
ok('"decision"' not in r.text, "no Remove button without an invite key")


def boom(days=14):
    raise RuntimeError("mail table broken")


et.untracked_invites = boom
r = client.get("/partials/tab/applied")
ok(r.status_code == 200 and view(r.text) == "applied" and "AppliedCo" in r.text, "invite lookup failure doesn't break Applied")
et.untracked_invites = orig

# ---- the page: tab buttons, request syncing, visible errors, stale-answer guard
page = client.get("/").text
for t in ("needs", "applied", "filtered"):
    ok(re.search(rf'data-tab="{t}"[^>]*hx-get="/partials/tab/{t}"[^>]*hx-target="#tab-body"', page, re.S) is not None,
       f"{t} tab button requests its own partial into #tab-body")
ok(page.count('hx-sync="#tab-body:replace"') >= 5 and 'hx-sync="this:replace"' in page,
   "all #tab-body requests share one queue (a newer tab click aborts the older request)")
ok("htmx:responseError" in page and "htmx:sendError" in page and "showTabError" in page,
   "a failed tab load shows an error instead of leaving the previous view")
ok("dataset.view !== currentTab()" in page, "a late answer for another tab triggers a reload of the selected tab")

# ---- runs started from the dashboard live in their own session, so a dashboard restart (launchd kills the job's
# process group) can never kill a live run
import subprocess
calls = []


class FakePopen:
    def __init__(self, *a, **k): calls.append(k)
    def poll(self): return 0


orig_popen, orig_running, orig_log = subprocess.Popen, dashboard.running, dashboard.LOG_DIR
subprocess.Popen, dashboard.running, dashboard.LOG_DIR = FakePopen, (lambda: False), Path(tempfile.mkdtemp())
try:
    started = dashboard._start(["pipeline.py", "--dry-run"])
finally:
    subprocess.Popen, dashboard.running, dashboard.LOG_DIR = orig_popen, orig_running, orig_log
ok(started and calls and calls[0].get("start_new_session") is True, "pipeline runs start in their own session (survive a dashboard restart)")

print("\nall dashboard-tab tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

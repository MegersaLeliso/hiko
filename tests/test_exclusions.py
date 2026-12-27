"""Excluded companies (config.EXCLUDED_COMPANIES): filtered at every entry point and never opened by the applier.
Throwaway DB; no browser, no network, no data/jobs.db."""
import asyncio, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import applier, dashboard, exclusions, scraper
from fastapi.testclient import TestClient

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


ex = exclusions.excluded_reason
for company, url in (("TikTok", None), ("TikTok USDS Joint Venture", None), ("tiktok inc.", ""), ("Unknown", "https://lifeattiktok.com/search/1"),
                     ("", "https://careers.tiktokusds.com/x"), (None, "https://careers.tiktok.com/x")):
    ok(ex(company, url) == "Excluded company: TikTok (your choice)", f"excluded: {company!r} {url or ''}")
for company, url in (("ByteDance", None), ("Bytedance Ltd.", ""), ("Unknown", "https://jobs.bytedance.com/en/position/1"), (None, "https://joinbytedance.com/search/1")):
    ok(ex(company, url) == "Excluded company: ByteDance (your choice)", f"excluded: {company!r} {url or ''}")
for company, url in (("Byte Dance Studio", "https://dance.example/bytedance-partners"), ("Acme", "https://acme.com/jobs/tiktok-shop-integrations"), (None, None)):
    ok(ex(company, url) is None, f"not excluded: {company!r} {url or ''}")

db.init_db()
STATUSES = ["NEW", "RESOLVED", "ELIGIBLE", "NEEDS_YOU", "DRY_RUN_READY", "APPLIED", "DISMISSED", "DUPLICATE"]


def add(i, company, status, url="https://x.example/1"):
    with db.connect() as c:
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, blocker_reason, apply_url, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (i, f"s{i}", company, "Intern", status, "Applier error: TimeoutError", f"{url}{i}", db.now(), db.now()))


def st(i):
    with db.connect() as c:
        return c.execute("SELECT status, filter_reason, blocker_reason FROM jobs WHERE id=?", (i,)).fetchone()


for i, s in enumerate(STATUSES, 1):
    add(i, "TikTok", s)
    add(i + 20, "Acme", s)
ok(len(exclusions.sweep(apply=False)) == 5 and st(4)[0] == "NEEDS_YOU", "listing them changes nothing")
exclusions.sweep()
ok([st(i)[0] for i in range(1, 9)] == ["FILTERED_OUT"] * 5 + STATUSES[5:], "queued jobs move to Filtered out; submitted and dismissed ones stay")
ok(st(4)[2] == "Applier error: TimeoutError" and "TikTok" in st(4)[1], "the old blocker is kept beside the new reason")
ok([st(i + 20)[0] for i in range(1, 9)] == STATUSES, "other companies are untouched")
ok(exclusions.sweep() == [], "running it twice does nothing more")

# the applier never opens one, however it was queued
add(50, "TikTok", "ELIGIBLE")
add(60, "Beta", "ELIGIBLE")
opened = []


async def fake_apply(ctx, job, profile, live):
    opened.append(job["id"])
    return "NEEDS_YOU", {"blocker_reason": "x"}

applier.apply_one = fake_apply
applier.load_profile = lambda: {}
applier.RESUME_PATH = Path(__file__)
with db.connect() as c:
    jobs = [dict(r) for r in c.execute("SELECT * FROM jobs WHERE id IN (50, 60)")]
asyncio.run(applier.run_applier(type("Ctx", (), {"pages": []})(), live=True, log=lambda *_: None, jobs=jobs))
ok(opened == [60] and st(50)[0] == "FILTERED_OUT", "applier: excluded job skipped, the other one processed")

# dashboard buttons
add(51, "TikTok", "NEEDS_YOU")
started = []
dashboard.running, dashboard.get_mode = (lambda: False), (lambda: "dry")
dashboard._start = lambda cmd, **k: started.append(cmd) or True
client = TestClient(dashboard.app, raise_server_exceptions=False)
r = client.post("/needs/rerun").text
ok("1 excluded company" in r and "51" not in started[0][started[0].index("--ids") + 1].split(","), "Re-run all leaves it alone and says so")
ok("Excluded company" in client.post("/jobs/51/retry").text and st(51)[0] == "NEEDS_YOU", "Retry refuses it")
ok("Excluded company" in client.post("/jobs/1/restore").text and st(1)[0] == "FILTERED_OUT", "Override refuses it")
ok("Queued" in client.post("/jobs/60/retry").text and st(60)[0] == "ELIGIBLE", "Retry still works for other companies")

# a new listing goes straight to Filtered out (intern-list source; the others use the same check)
today = db.now()[:10]
row = lambda n, co: {"Apply": {"url": f"https://jobright.ai/jobs/info/{n}"}, "Company": co, "Position Title": "Software Engineer Intern", "Date": today,
                     "Location": "New York, NY", "Work Model": "On Site", "Qualifications": ""}
scraper.fetch_view = lambda client, share: [row("a1", "TikTok"), row("a2", "Acme Two")]
scraper.scout(lambda *_: None)
with db.connect() as c:
    got = dict(c.execute("SELECT company, status FROM jobs WHERE source_url LIKE '%jobright%'").fetchall())
ok(got == {"TikTok": "FILTERED_OUT", "Acme Two": "NEW"}, f"new listings: {got}")
for m in ("simplify_source", "underclassmen_source", "shelf_source"):
    src = (Path(__file__).resolve().parent.parent / f"{m}.py").read_text()
    ok(src.count("excluded_reason(") == 1, f"{m} checks exclusions before inserting")
print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

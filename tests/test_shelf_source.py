"""Offline tests for shelf_source (fixture registry + mocked ATS APIs; no live network)."""
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dashboard  # noqa: E402
import db  # noqa: E402
import filter as jobfilter  # noqa: E402
import shelf_source as shelf  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
REGISTRY = (FIX / "shelf_companies.yaml").read_text()
_recent = datetime.now(timezone.utc) - timedelta(days=3)
BOARDS = json.loads((FIX / "shelf_boards.json").read_text()
                    .replace('"RECENT_MS"', str(int(_recent.timestamp() * 1000)))
                    .replace('"RECENT"', json.dumps(_recent.isoformat())))
QUIET = lambda _msg: None  # noqa: E731
passed = 0


def ok(cond, label):
    global passed
    assert cond, label
    passed += 1


def mock_client(calls: list):
    """httpx client whose transport answers like the four ATS APIs from the fixture (404 for unknown boards)."""
    def handler(request: httpx.Request):
        calls.append(str(request.url))
        host, path = request.url.host, request.url.path
        if host == "boards-api.greenhouse.io":
            key = f"greenhouse:{path.split('/')[3]}"
        elif host == "api.lever.co":
            key = f"lever:{path.split('/')[3]}"
        elif host == "api.ashbyhq.com":
            key = f"ashby:{path.split('/')[3]}"
        elif host == "api.smartrecruiters.com":
            key = f"smartrecruiters:{path.split('/')[3]}"
        else:
            return httpx.Response(500)
        return httpx.Response(200, json=BOARDS[key]) if key in BOARDS else httpx.Response(404, json={})
    return httpx.Client(transport=httpx.MockTransport(handler))


class Sandbox:
    """Temp DB + temp cache dir; registry served from the offline cache (network refused)."""
    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.saved = (db.DB_PATH, shelf.SHELF_CACHE, shelf.SHELF_REQUEST_PAUSE)
        db.DB_PATH = root / "jobs.db"
        shelf.SHELF_CACHE = root / "cache" / "shelf_companies.yaml"
        shelf.SHELF_REQUEST_PAUSE = 0
        shelf.SHELF_CACHE.parent.mkdir(parents=True)
        shelf.SHELF_CACHE.write_text(REGISTRY)
        db.init_db()
        self.offline = patch("shelf_source.httpx.get", side_effect=httpx.ConnectError("offline"))
        self.offline.start()
        return self

    def __exit__(self, *exc):
        self.offline.stop()
        db.DB_PATH, shelf.SHELF_CACHE, shelf.SHELF_REQUEST_PAUSE = self.saved
        self.tmp.cleanup()


def test_registry_and_due_boards():
    companies = shelf.parse_registry(REGISTRY)
    ok(len(companies) == 9, "malformed (string) entries are dropped")
    try:
        shelf.parse_registry("name: not-a-list")
        ok(False, "non-list registry must raise")
    except ValueError:
        ok(True, "non-list registry raises ValueError")
    due = shelf.due_boards(companies, {}, now=1_000_000)
    keys = [shelf.board_key(c) for c in due]
    ok(keys == ["greenhouse:acmecloud", "lever:leverly", "ashby:ashworks", "smartrecruiters:smartco1",
                "greenhouse:goneboard"], f"workday/direct/unresponsive/duplicate boards excluded: {keys}")
    state = {"greenhouse:acmecloud": {"t": 1_000_000 - 3600}, "lever:leverly": {"t": 1_000_000 - 13 * 3600}}
    keys = [shelf.board_key(c) for c in shelf.due_boards(companies, state, now=1_000_000)]
    ok("greenhouse:acmecloud" not in keys, "a board polled 1h ago is not re-polled")
    ok(keys[-1] == "lever:leverly", "never-polled boards go before stale ones")
    ok(len(shelf.due_boards(companies, {}, now=1_000_000, limit=2)) == 2, "per-run board budget is honoured")
    with patch.object(shelf, "SHELF_ATS", {"greenhouse"}):
        ok({c["ats"] for c in shelf.due_boards(companies, {}, now=1_000_000)} == {"greenhouse"}, "SHELF_ATS restricts ATSes")


def test_parsers_and_keys():
    gh = shelf.parse_greenhouse({"slug": "acmecloud"}, BOARDS["greenhouse:acmecloud"])
    ok(gh[0]["url"] == "https://job-boards.greenhouse.io/acmecloud/jobs/1001", "custom-domain gh URL -> canonical board")
    lv = shelf.parse_lever({"slug": "leverly"}, BOARDS["lever:leverly"])
    ok(lv[0]["posted"] == _recent.date().isoformat() and lv[0]["commitment"] == "Intern", "lever epoch-ms date")
    ab = shelf.parse_ashby({"slug": "ashworks"}, BOARDS["ashby:ashworks"])
    ok(len(ab) == 1 and ab[0]["remote"] and "Remote (US)" in ab[0]["location"], "ashby: unlisted dropped, locations merged")
    sr = shelf.parse_smartrecruiters({"slug": "SmartCo1"}, BOARDS["smartrecruiters:SmartCo1"])
    ok(sr[0]["url"] == "https://jobs.smartrecruiters.com/SmartCo1/744000012345678", "smartrecruiters apply URL")
    ok(shelf.parse_greenhouse({"slug": "x"}, {"jobs": ["junk", {"id": 1}]}) == [], "malformed postings skipped")

    same = ["https://acme.example.com/careers?gh_jid=1001", "https://boards.greenhouse.io/acmecloud/jobs/1001",
            "https://job-boards.greenhouse.io/acmecloud/jobs/1001/application?utm_source=x"]
    ok(len({shelf.posting_key(u) for u in same}) == 1, "greenhouse identity across hosts / custom domains")
    lever = "https://jobs.lever.co/leverly/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    ok(shelf.posting_key(lever) == shelf.posting_key(lever + "/apply"), "lever /apply is the same posting")
    ok(shelf.posting_key("https://boards.greenhouse.io/a/jobs/1") != shelf.posting_key("https://boards.greenhouse.io/a/jobs/2"),
       "different greenhouse jobs stay distinct")

    ok(shelf.relevance_skip("Internal Audit Manager") == "not an intern role", "'internal' is not 'intern'")
    ok(shelf.relevance_skip("International Sales Associate") == "not an intern role", "'international' is not 'intern'")
    ok(shelf.relevance_skip("Marketing Intern") == "outside the SWE/data lane", "non-tech intern skipped")
    ok(shelf.relevance_skip("Software Engineering Intern") is None, "SWE intern kept")
    ok(shelf.relevance_skip("Explore Program Intern") is None, "freshman program kept even without tech words")


def test_scout_end_to_end():
    with Sandbox():
        ts = db.now()
        with db.connect() as c:   # already tracked from intern-list, under a different greenhouse URL
            c.execute("""INSERT INTO jobs (source_url, apply_url, company, title, status, source, created_at, updated_at)
                         VALUES (?,?,?,?,?,?,?,?)""",
                      ("https://jobright.ai/jobs/info/xyz", "https://job-boards.greenhouse.io/acmecloud/jobs/1006/application",
                       "Acme", "Backend SWE Intern", "APPLIED", "intern_list", ts, ts))
        calls = []
        with mock_client(calls) as client:
            r = shelf.scout(log=QUIET, client=client, now=None)
        ok(len(calls) == 5, f"one request per due board ({len(calls)})")
        ok(r["polled"] == 5 and r["companies"] == 9, "counts")
        ok(r["duplicates"] == 1, "already-tracked posting (different URL form) deduplicated")
        ok(r["stale"] == 1, "posting older than the window skipped")
        with db.connect() as c:
            rows = {row["title"]: dict(row) for row in c.execute(
                "SELECT * FROM jobs WHERE source='shelf'")}
            run = dict(c.execute("SELECT * FROM source_runs WHERE source='shelf'").fetchone())
        ok(set(rows) == {"Software Engineering Intern (Summer 2027)", "Software Engineer Intern - London",
                         "Freshman Software Engineering Internship", "Machine Learning Intern", "IT Co-op"},
           f"in-lane intern roles inserted: {sorted(rows)}")
        ok(rows["Software Engineer Intern - London"]["status"] == "FILTERED_OUT"
           and "Not US-based" in rows["Software Engineer Intern - London"]["filter_reason"], "non-US prefiltered")
        swe = rows["Software Engineering Intern (Summer 2027)"]
        ok(swe["status"] == "RESOLVED" and swe["apply_url"].startswith("https://job-boards.greenhouse.io/"), "RESOLVED")
        ok(swe["source_ref"] == "greenhouse:acmecloud:1001" and swe["category"] == "shelf/greenhouse", "source fields")
        ok(swe["rank_score"] is not None, "rank_score set so the filter cap reads best roles first")
        ok(rows["Freshman Software Engineering Internship"]["rank_score"] > swe["rank_score"], "freshman roles rank higher")
        ok(rows["Machine Learning Intern"]["work_model"] == "Remote", "remote flag carried")
        ok(run["fetch"] == "cache" and run["inserted"] == 5, "offline registry fallback + source_runs row")
        state = shelf.load_poll_state()
        ok("err" in state["greenhouse:goneboard"] and state["greenhouse:acmecloud"]["n"] == 6, "poll state records errors")

        calls.clear()
        with mock_client(calls) as client:
            r2 = shelf.scout(log=QUIET, client=client)
        ok(calls == [] and r2["inserted"] == 0, "second run inside the refresh window makes no requests")
        with mock_client(calls) as client:
            r3 = shelf.scout(log=QUIET, client=client, now=datetime.now().timestamp() + 13 * 3600)
        ok(r3["inserted"] == 0 and r3["duplicates"] == 6, "re-poll after refresh: everything already tracked")


def test_registry_fetch_offline_without_cache():
    with Sandbox():
        shelf.SHELF_CACHE.unlink()
        try:
            shelf.fetch_registry(QUIET)
            ok(False, "no cache + offline must raise")
        except RuntimeError as e:
            ok("no cache" in str(e), "clear error when offline with no cache")


def test_filter_cap_and_dashboard():
    with Sandbox():
        ts = db.now()
        with db.connect() as c:
            for i in range(5):
                c.execute("""INSERT INTO jobs (source_url, apply_url, company, title, status, source, rank_score,
                             created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                          (f"shelf#{i}", f"https://jobs.lever.co/x/{i}", f"ShelfCo{i}", "Software Engineering Intern",
                           "RESOLVED", "shelf", i, ts, ts))
            c.execute("""INSERT INTO jobs (source_url, apply_url, company, title, status, source, created_at, updated_at)
                         VALUES (?,?,?,?,?,?,?,?)""",
                      ("jr#1", "https://jobs.lever.co/y/1", "ListCo", "SWE Intern", "RESOLVED", "intern_list", ts, ts))
        seen = []

        async def fake_extract(page, url):
            seen.append(url)
            return ""

        class Ctx:
            async def new_page(self):
                class P:
                    async def close(self):
                        pass
                return P()

        with patch.object(jobfilter, "extract_jd_text", fake_extract), patch("config.SHELF_FILTER_LIMIT", 2):
            asyncio.run(jobfilter.run_filter(Ctx(), log=QUIET))
        ok(seen == ["https://jobs.lever.co/y/1", "https://jobs.lever.co/x/4", "https://jobs.lever.co/x/3"],
           f"filter reads uncapped sources + top-ranked Shelf roles only: {seen}")

        with db.connect() as c:
            c.execute("UPDATE jobs SET status='NEEDS_YOU', blocker_reason='Visa question' WHERE source_url='shelf#4'")
            c.execute("UPDATE jobs SET status='APPLIED', applied_at=? WHERE source_url='shelf#3'", (ts,))
        client = TestClient(dashboard.app)
        home = client.get("/")
        ok(home.status_code == 200 and 'value="shelf">Shelf</option>' in home.text, "Shelf in the source dropdown")
        needs = client.get("/partials/tab/needs?source=shelf")
        ok(needs.status_code == 200 and "ShelfCo4" in needs.text and "ListCo" not in needs.text, "source filter")
        ok("ggambhirdev/shelf" in needs.text, "Shelf badge on Needs Me rows")
        applied = client.get("/partials/tab/applied?source=shelf")
        ok(applied.status_code == 200 and 'data-view="applied"' in applied.text, "Applied tab renders")
        ok("ShelfCo3" in applied.text and "ShelfCo4" not in applied.text, "Applied tab shows applied Shelf rows only")
        ok(client.get("/partials/tab/filtered?source=shelf").status_code == 200, "Filtered tab renders")


if __name__ == "__main__":
    test_registry_and_due_boards()
    test_parsers_and_keys()
    test_scout_end_to_end()
    test_registry_fetch_offline_without_cache()
    test_filter_cap_and_dashboard()
    print(f"ok ({passed} checks)")

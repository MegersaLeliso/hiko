"""Dashboard source-filter regression tests; use an isolated database and no network."""
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dashboard  # noqa: E402
import db  # noqa: E402
import underclassmen_source as source  # noqa: E402


def test_underclassmen_source_routes_with_no_active_listings():
    original_path = db.DB_PATH
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            db.DB_PATH = Path(temp_dir) / "jobs.db"
            db.init_db()
            inactive = {
                "id": "closed-1",
                "company_name": "Closed Company",
                "title": "Closed Internship",
                "url": "https://jobs.example.com/closed",
                "active": False,
                "is_visible": True,
            }
            with patch.object(source, "fetch", return_value=([inactive], "fetched", "etag-1")):
                assert source.scout(log=lambda _: None) == 0

            timestamp = db.now()
            with db.connect() as conn:
                conn.execute(
                    """INSERT INTO jobs (source_url, company, title, status, source, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    ("https://jobright.ai/job/other", "Other Company", "Other Internship", "NEEDS_YOU",
                     "intern_list", timestamp, timestamp),
                )
                assert conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE source=?", (source.SOURCE,)
                ).fetchone()[0] == 0

            client = TestClient(dashboard.app)
            home = client.get("/")
            assert home.status_code == 200
            assert 'value="underclassmen_opportunities">Underclassmen Opportunities</option>' in home.text

            filtered = client.get("/partials/tab/needs?source=underclassmen_opportunities")
            assert filtered.status_code == 200
            assert "Nothing needs you right now" in filtered.text
            assert "Other Company" not in filtered.text

            with db.connect() as conn:
                conn.execute(
                    """INSERT INTO jobs (source_url, apply_url, company, title, status, blocker_reason, source,
                       created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                    ("https://github.com/cjxsez/underclassmen-opportunities#test",
                     "https://jobs.example.com/underclassmen", "Underclassmen Co", "Freshman Internship",
                     "NEEDS_YOU", "Review application", source.SOURCE, timestamp, timestamp),
                )
            filtered = client.get("/partials/tab/needs?source=underclassmen_opportunities")
            assert filtered.status_code == 200
            assert "Underclassmen Co" in filtered.text
            assert "Found on cjxsez/underclassmen-opportunities" in filtered.text
            assert "Other Company" not in filtered.text
    finally:
        db.DB_PATH = original_path


if __name__ == "__main__":
    test_underclassmen_source_routes_with_no_active_listings()
    print("dashboard source tests: OK")

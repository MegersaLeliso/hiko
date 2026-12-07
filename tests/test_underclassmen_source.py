"""Offline tests for underclassmen_source (fixture data only; no live network)."""
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db  # noqa: E402
import underclassmen_source as source  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "underclassmen_listings.json"
LISTINGS = json.loads(FIXTURE.read_text())


def test_normalize():
    job = source.normalize(LISTINGS[0])
    assert job is not None
    assert job["source_ref"] == "listing-001"
    assert job["source_url"].endswith("#listing-001")
    assert job["apply_url"] == "https://jobs.example.com/acme/one"
    assert job["category"] == "underclassmen/Internship"
    assert "Computer Science, Software Engineering" in job["qualifications"]
    assert "Freshman (1st year)" in job["qualifications"]
    assert job["posted_date"] == "2026-11-02"
    assert source.normalize(LISTINGS[3]) is not None
    assert source.normalize({"company_name": "Missing URL", "title": "Intern"}) is None


def test_scout_and_dedup():
    original_path = db.DB_PATH
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            db.DB_PATH = Path(temp_dir) / "jobs.db"
            db.init_db()
            with patch.object(source, "fetch", return_value=(LISTINGS, "fetched", "etag-1")):
                assert source.scout(log=lambda _: None) == 2
                assert source.scout(log=lambda _: None) == 0
            with db.connect() as conn:
                jobs = [dict(row) for row in conn.execute(
                    "SELECT company, title, apply_url, status, source, source_ref, qualifications FROM jobs ORDER BY id"
                )]
                runs = conn.execute("SELECT COUNT(*) FROM source_runs WHERE source=?", (source.SOURCE,)).fetchone()[0]
            assert len(jobs) == 2
            assert all(job["source"] == source.SOURCE for job in jobs)
            assert jobs[0]["source_ref"] == "listing-001"
            assert jobs[0]["apply_url"] == "https://jobs.example.com/acme/one"
            assert jobs[0]["status"] == "RESOLVED"
            assert jobs[1]["status"] == "FILTERED_OUT"
            assert "Citizenship" in jobs[1]["qualifications"]
            assert runs == 2
    finally:
        db.DB_PATH = original_path


def test_fetch_uses_cache_offline():
    original_cache = source.UNDERCLASSMEN_CACHE
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            source.UNDERCLASSMEN_CACHE = Path(temp_dir) / "listings.json"
            source.UNDERCLASSMEN_CACHE.write_text(json.dumps(LISTINGS))
            with patch("underclassmen_source.httpx.get", side_effect=httpx.ConnectError("offline")):
                result, status, etag = source.fetch(log=lambda _: None)
            assert result == LISTINGS
            assert status == "cache"
            assert etag == ""
    finally:
        source.UNDERCLASSMEN_CACHE = original_cache


if __name__ == "__main__":
    test_normalize()
    test_scout_and_dedup()
    test_fetch_uses_cache_offline()
    print("ok")

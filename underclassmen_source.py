"""Discovery source: cjxsez/underclassmen-opportunities.

The source publishes structured listings in .github/scripts/listings.json. Active entries
enter as RESOLVED and continue through Hiko's normal eligibility and application pipeline.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

import db
from exclusions import excluded_reason
from config import UNDERCLASSMEN_CACHE, UNDERCLASSMEN_LISTINGS_URL
from filter import check_location, check_text

SOURCE = "underclassmen_opportunities"
REPO_URL = "https://github.com/cjxsez/underclassmen-opportunities"
UA = {"User-Agent": "hiko-job-scout/1.0 (personal internship tracker)"}


def _read_listings(path) -> list[dict]:
    data = json.loads(path.read_text())
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("unexpected underclassmen listings.json format")
    return data


def fetch(log=print) -> tuple[list[dict], str, str]:
    """Fetch the upstream list, using ETag and cached data when the network is unavailable."""
    UNDERCLASSMEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
    meta_path = UNDERCLASSMEN_CACHE.with_suffix(".meta.json")
    try:
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}

    headers = dict(UA)
    if meta.get("etag") and UNDERCLASSMEN_CACHE.exists():
        headers["If-None-Match"] = meta["etag"]
    try:
        response = httpx.get(UNDERCLASSMEN_LISTINGS_URL, headers=headers, timeout=60, follow_redirects=True)
        if response.status_code == 304 and UNDERCLASSMEN_CACHE.exists():
            return _read_listings(UNDERCLASSMEN_CACHE), "not_modified", meta.get("etag", "")
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError("unexpected underclassmen listings.json format")
        UNDERCLASSMEN_CACHE.write_text(response.text)
        etag = response.headers.get("etag", "")
        meta_path.write_text(json.dumps({"etag": etag, "fetched_at": db.now()}))
        return data, "fetched", etag
    except (httpx.HTTPError, ValueError, OSError) as exc:
        if UNDERCLASSMEN_CACHE.exists():
            try:
                cached = _read_listings(UNDERCLASSMEN_CACHE)
            except (OSError, ValueError) as cache_exc:
                raise RuntimeError(f"underclassmen fetch failed and cached data is invalid: {cache_exc}") from exc
            log(f"[underclassmen] fetch failed ({type(exc).__name__}: {str(exc)[:120]}); using cached listings")
            return cached, "cache", meta.get("etag", "")
        raise RuntimeError(f"underclassmen fetch failed and no cache is available: {exc}") from exc


def clean_url(url: str) -> str:
    parts = urlsplit((url or "").strip())
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if not key.lower().startswith("utm_")
             and not (key.lower() in ("ref", "source") and value.lower() in ("underclassmen", "opportunities"))]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def url_key(url: str) -> str:
    parts = urlsplit((url or "").strip())
    host = parts.netloc.lower().removeprefix("www.")
    return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/").lower(), "", ""))


def name_key(company: str, title: str) -> str:
    clean = lambda text: re.sub(r"[^a-z0-9]", "", (text or "").lower())
    return f"{clean(company)}|{clean(title)}"


def _date(value) -> str:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).date().isoformat()
    if isinstance(value, str):
        return value[:10]
    return ""


def _qualification_text(listing: dict) -> str:
    fields = (
        ("Category", listing.get("category")),
        ("Opportunity type", listing.get("opportunity_type")),
        ("Field / major", listing.get("field")),
        ("Eligible class years", listing.get("target_year")),
        ("Season", listing.get("season")),
        ("Sponsorship", listing.get("sponsorship")),
        ("Deadline", listing.get("deadline")),
        ("Scholarship amount", listing.get("scholarship_amount")),
        ("Eligibility / notes", listing.get("eligibility") or listing.get("notes")),
    )
    lines = []
    for label, value in fields:
        if value:
            text = ", ".join(str(item) for item in value if item) if isinstance(value, list) else str(value)
            if text:
                lines.append(f"{label}: {text}")
    return "\n".join(lines)


def normalize(listing: dict) -> dict | None:
    """Convert one upstream entry into Hiko's jobs-table representation."""
    company = str(listing.get("company_name") or "").strip()
    title = str(listing.get("title") or "").strip()
    apply_url = clean_url(str(listing.get("url") or ""))
    parsed_url = urlsplit(apply_url)
    if not company or not title or parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return None

    ref = str(listing.get("id") or hashlib.sha256(f"{company}|{title}|{apply_url}".encode()).hexdigest()[:20])
    locations = listing.get("locations") or []
    if not isinstance(locations, list):
        locations = [locations]
    locations = [str(location).strip() for location in locations if location]
    location = "; ".join(locations)[:300]
    work_model = "Remote" if any(re.search(r"\bremote\b", place, re.I) for place in locations) else ""
    qualifications = _qualification_text(listing)
    source_url = f"{REPO_URL}/blob/main/.github/scripts/listings.json#{ref}"
    return {
        "source_url": source_url,
        "apply_url": apply_url,
        "source_ref": ref,
        "source_meta": listing,
        "company": company,
        "title": title,
        "category": f"underclassmen/{listing.get('category') or 'Opportunity'}",
        "location": location,
        "work_model": work_model,
        "posted_date": _date(listing.get("date_posted")),
        "qualifications": qualifications,
    }


def scout(log=print) -> int:
    raw, fetch_status, etag = fetch(log)
    candidates = []
    skipped = 0
    for listing in raw:
        if not listing.get("active", True) or not listing.get("is_visible", True):
            skipped += 1
            continue
        job = normalize(listing)
        if job:
            candidates.append(job)
        else:
            skipped += 1

    with db.connect() as conn:
        rows = conn.execute("SELECT id, source_url, apply_url, company, title FROM jobs").fetchall()
    source_urls = {row["source_url"] for row in rows}
    apply_urls = {url_key(row["apply_url"] or "") for row in rows if row["apply_url"]}
    apply_urls.update(url_key(row["source_url"] or "") for row in rows)
    role_keys = {name_key(row["company"], row["title"]) for row in rows}

    inserted = filtered = duplicates = 0
    seen_urls, seen_roles = set(), set()
    timestamp = db.now()
    with db.connect() as conn:
        for job in candidates:
            apply_key = url_key(job["apply_url"])
            role = name_key(job["company"], job["title"])
            if (job["source_url"] in source_urls or apply_key in apply_urls or role in role_keys
                    or apply_key in seen_urls or role in seen_roles):
                duplicates += 1
                continue
            seen_urls.add(apply_key)
            seen_roles.add(role)

            reason = excluded_reason(job["company"], job["apply_url"]) \
                or check_location(job["location"], job["work_model"], job["apply_url"], job["qualifications"]) \
                or check_text(f"{job['title']}.\n{job['qualifications']}", job["title"])
            conn.execute(
                """INSERT OR IGNORE INTO jobs (source_url, apply_url, category, company, title, location, work_model,
                   posted_date, qualifications, status, filter_reason, source, source_ref, source_meta,
                   created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job["source_url"], job["apply_url"], job["category"], job["company"], job["title"], job["location"],
                 job["work_model"], job["posted_date"], job["qualifications"], "FILTERED_OUT" if reason else "RESOLVED",
                 reason, SOURCE, job["source_ref"], json.dumps(job["source_meta"], ensure_ascii=False), timestamp,
                 timestamp))
            if conn.execute("SELECT changes()").fetchone()[0]:
                inserted += 1
                filtered += bool(reason)

        conn.execute(
            """INSERT INTO source_runs (source, fetched_at, fetch, etag, listings, candidates, inserted,
               prefiltered, duplicates, note) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (SOURCE, timestamp, fetch_status, etag, len(raw), len(candidates), inserted, filtered, duplicates,
             f"Skipped {skipped} inactive, hidden, or malformed entries"))
    log(f"[underclassmen] {len(raw)} listings ({fetch_status}); inserted {inserted} "
        f"({filtered} filtered, {duplicates} already tracked, {skipped} skipped)")
    return inserted


if __name__ == "__main__":
    db.init_db()
    scout()

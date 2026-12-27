"""Discovery source: ggambhirdev/shelf (Apache-2.0).

Shelf does not publish a listings feed: its outputs (output/all.json, latest.md) are gitignored and generated per
user. What it *does* publish is `companies.yaml`, a curated registry of ~900 companies mapped to their ATS board
(Greenhouse / Lever / Ashby / SmartRecruiters / Workday / ...). This adapter uses that registry the way Shelf does:
it polls each company's *public, unauthenticated, documented* job-board API, keeps intern roles in Hiko's lane,
and inserts them as RESOLVED (the URL is already the employer's apply page), tagged source = 'shelf'.
From there the normal pipeline takes over: JD filter -> tailored résumé -> applier -> Needs Me.

Load is bounded: at most SHELF_MAX_COMPANIES_PER_RUN boards per run, each re-polled no more than every
SHELF_REFRESH_HOURS, ≤ SHELF_CONCURRENCY_PER_ATS requests in flight per ATS host, and a pause after each request.

    python shelf_source.py --dry-run      # poll + count; writes nothing to jobs.db (still updates the poll cache)
    python shelf_source.py                # ingest
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import yaml

import db
from exclusions import excluded_reason
from config import (SHELF_ATS, SHELF_CACHE, SHELF_CONCURRENCY_PER_ATS, SHELF_DAYS_WINDOW, SHELF_MAX_COMPANIES_PER_RUN,
                    SHELF_REFRESH_HOURS, SHELF_REGISTRY_URL, SHELF_REQUEST_PAUSE)
from filter import check_location, check_text
from simplify_source import ADJ_TITLE_RX, CORE_SWE_RX, FRESHMAN_RX, rank as simplify_rank
from underclassmen_source import name_key, url_key

SOURCE = "shelf"
REPO_URL = "https://github.com/ggambhirdev/shelf"
UA = {"User-Agent": "hiko-job-scout/1.0 (personal internship tracker)", "Accept": "application/json"}
SUPPORTED_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters")

# "intern" as a word — not "internal", "international", "internet"
INTERN_RX = re.compile(r"\bintern(s|ship|ships)?\b|\bco-?op\b|\bapprentice(ship)?\b", re.I)


# ------------------------------------------------------------------ registry
def parse_registry(text: str) -> list[dict]:
    """companies.yaml -> list of {name, ats, slug, ...}. Raises ValueError on a wrong top-level shape."""
    data = yaml.safe_load(text)
    if not isinstance(data, list):
        raise ValueError("unexpected shelf companies.yaml format (expected a list)")
    out = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        name, ats, slug = (str(entry.get(k) or "").strip() for k in ("name", "ats", "slug"))
        if name and ats:
            out.append({**entry, "name": name, "ats": ats.lower(), "slug": slug})
    return out


def fetch_registry(log=print) -> tuple[list[dict], str, str]:
    """-> (companies, fetch_status, etag). ETag-conditional; falls back to the cached copy on any failure."""
    SHELF_CACHE.parent.mkdir(parents=True, exist_ok=True)
    meta_path = SHELF_CACHE.with_suffix(".meta.json")
    try:
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    headers = {"User-Agent": UA["User-Agent"]}
    if meta.get("etag") and SHELF_CACHE.exists():
        headers["If-None-Match"] = meta["etag"]
    try:
        r = httpx.get(SHELF_REGISTRY_URL, headers=headers, timeout=60, follow_redirects=True)
        if r.status_code == 304 and SHELF_CACHE.exists():
            return parse_registry(SHELF_CACHE.read_text()), "not_modified", meta.get("etag", "")
        r.raise_for_status()
        companies = parse_registry(r.text)
        SHELF_CACHE.write_text(r.text)
        etag = r.headers.get("etag", "")
        meta_path.write_text(json.dumps({"etag": etag, "fetched_at": db.now()}))
        return companies, "fetched", etag
    except (httpx.HTTPError, ValueError, OSError, yaml.YAMLError) as exc:
        if SHELF_CACHE.exists():
            try:
                cached = parse_registry(SHELF_CACHE.read_text())
            except (OSError, ValueError, yaml.YAMLError) as cache_exc:
                raise RuntimeError(f"shelf registry fetch failed and the cache is invalid: {cache_exc}") from exc
            log(f"[shelf] registry fetch failed ({type(exc).__name__}: {str(exc)[:120]}); using cached copy")
            return cached, "cache", meta.get("etag", "")
        raise RuntimeError(f"shelf registry fetch failed and no cache is available: {exc}") from exc


# ------------------------------------------------------------------ per-board poll state
def _poll_path():
    return SHELF_CACHE.with_name("shelf_poll_state.json")


def load_poll_state() -> dict:
    try:
        state = json.loads(_poll_path().read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_poll_state(state: dict):
    _poll_path().parent.mkdir(parents=True, exist_ok=True)
    _poll_path().write_text(json.dumps(state, indent=0, sort_keys=True))


def board_key(c: dict) -> str:
    return f"{c['ats']}:{c['slug'].lower()}"


def due_boards(companies: list[dict], state: dict, now: float | None = None,
               limit: int | None = None) -> list[dict]:
    """Supported, responsive boards not polled within SHELF_REFRESH_HOURS — never-polled / stalest first."""
    now = time.time() if now is None else now
    limit = SHELF_MAX_COMPANIES_PER_RUN if limit is None else limit
    seen, due = set(), []
    for c in companies:
        if c["ats"] not in SHELF_ATS or c["ats"] not in SUPPORTED_ATS or not c["slug"] or c.get("unresponsive"):
            continue
        key = board_key(c)
        if key in seen:
            continue
        seen.add(key)
        last = (state.get(key) or {}).get("t", 0)
        if now - last >= SHELF_REFRESH_HOURS * 3600:
            due.append((last, c))
    due.sort(key=lambda pair: pair[0])
    return [c for _, c in due[:limit]]


# ------------------------------------------------------------------ ATS clients (public board APIs)
def _iso(value) -> str:
    if isinstance(value, (int, float)):           # Lever: epoch milliseconds
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return ""
    return str(value)[:10] if isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\d", value) else ""


def parse_greenhouse(c: dict, data: dict) -> list[dict]:
    out = []
    for j in (data or {}).get("jobs") or []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("title"):
            continue
        out.append({"id": str(j["id"]), "title": j["title"], "location": (j.get("location") or {}).get("name", ""),
                    "url": f"https://job-boards.greenhouse.io/{c['slug']}/jobs/{j['id']}",
                    "posted": _iso(j.get("first_published") or j.get("updated_at")), "remote": False})
    return out


def parse_lever(c: dict, data: list) -> list[dict]:
    out = []
    for j in data if isinstance(data, list) else []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("text"):
            continue
        cats = j.get("categories") or {}
        locs = cats.get("allLocations") or [cats.get("location") or ""]
        out.append({"id": j["id"], "title": j["text"], "location": "; ".join(l for l in locs if l),
                    "url": j.get("hostedUrl") or f"https://jobs.lever.co/{c['slug']}/{j['id']}",
                    "posted": _iso(j.get("createdAt")), "remote": (j.get("workplaceType") or "") == "remote",
                    "commitment": cats.get("commitment") or ""})
    return out


def parse_ashby(c: dict, data: dict) -> list[dict]:
    out = []
    for j in (data or {}).get("jobs") or []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("title") or j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []
                                            if isinstance(s, dict)]
        out.append({"id": j["id"], "title": j["title"], "location": "; ".join(dict.fromkeys(l for l in locs if l)),
                    "url": j.get("jobUrl") or f"https://jobs.ashbyhq.com/{c['slug']}/{j['id']}",
                    "posted": _iso(j.get("publishedAt")), "remote": bool(j.get("isRemote")),
                    "commitment": j.get("employmentType") or ""})
    return out


def parse_smartrecruiters(c: dict, data: dict) -> list[dict]:
    out = []
    for j in (data or {}).get("content") or []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("name"):
            continue
        loc = j.get("location") or {}
        where = loc.get("fullLocation") or ", ".join(p for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p)
        out.append({"id": str(j["id"]), "title": j["name"], "location": where,
                    "url": f"https://jobs.smartrecruiters.com/{c['slug']}/{j['id']}",
                    "posted": _iso(j.get("releasedDate")), "remote": bool(loc.get("remote")),
                    "commitment": (j.get("typeOfEmployment") or {}).get("label", "")})
    return out


ENDPOINTS = {
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", {}, parse_greenhouse),
    "lever": ("https://api.lever.co/v0/postings/{slug}", {"mode": "json"}, parse_lever),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{slug}", {"includeCompensation": "false"}, parse_ashby),
    "smartrecruiters": ("https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                        {"limit": 100, "q": "intern"}, parse_smartrecruiters),
}


def fetch_board(client: httpx.Client, c: dict) -> list[dict]:
    """One request per board (SmartRecruiters is pre-filtered server-side with q=intern). Raises on HTTP errors."""
    url, params, parse = ENDPOINTS[c["ats"]]
    r = client.get(url.format(slug=c["slug"]), params=params, headers=UA, timeout=20)
    r.raise_for_status()
    return parse(c, r.json())


def poll_boards(boards: list[dict], state: dict, log=print, client: httpx.Client | None = None) -> list[tuple[dict, dict]]:
    """Poll boards with a per-ATS concurrency cap; returns [(company, posting)] and updates `state` in place."""
    sems = {ats: threading.Semaphore(SHELF_CONCURRENCY_PER_ATS) for ats in SUPPORTED_ATS}
    lock = threading.Lock()
    results: list[tuple[dict, dict]] = []
    errors: list[str] = []
    own = client is None
    client = client or httpx.Client(follow_redirects=True)

    def one(c):
        with sems[c["ats"]]:
            try:
                postings, err = fetch_board(client, c), ""
            except (httpx.HTTPError, ValueError) as exc:
                postings, err = [], f"{type(exc).__name__}: {str(exc)[:80]}"
            finally:
                if SHELF_REQUEST_PAUSE:
                    time.sleep(SHELF_REQUEST_PAUSE)
        with lock:
            state[board_key(c)] = {"t": time.time(), "n": len(postings), **({"err": err} if err else {})}
            results.extend((c, p) for p in postings)
            if err:
                errors.append(f"{c['name']} ({c['ats']}): {err}")

    try:
        with ThreadPoolExecutor(max_workers=max(1, SHELF_CONCURRENCY_PER_ATS * len(SUPPORTED_ATS))) as pool:
            list(pool.map(one, boards))
    finally:
        if own:
            client.close()
    if errors:
        log(f"[shelf] {len(errors)} board(s) failed, e.g. {errors[0]}")
    return results


# ------------------------------------------------------------------ normalize / prefilter / dedupe
def posting_key(url: str) -> str:
    """ATS-aware identity for a posting URL so the same job matches across hosts, custom domains and /application."""
    parts = urlsplit((url or "").strip())
    host, path = parts.netloc.lower(), parts.path
    gh = parse_qs(parts.query).get("gh_jid")
    if gh and gh[0].isdigit():
        return f"gh:{gh[0]}"
    if "greenhouse.io" in host and (m := re.search(r"/jobs/(\d+)", path)):
        return f"gh:{m.group(1)}"
    if host.endswith("lever.co") and (m := re.search(r"/([0-9a-f]{8}-[0-9a-f-]{27,})", path, re.I)):
        return f"lever:{m.group(1).lower()}"
    if "ashbyhq.com" in host and (m := re.search(r"/([0-9a-f]{8}-[0-9a-f-]{27,})", path, re.I)):
        return f"ashby:{m.group(1).lower()}"
    if "smartrecruiters.com" in host and (m := re.search(r"/(\d{6,})", path)):
        return f"sr:{m.group(1)}"
    return url_key(url)


def relevance_skip(title: str) -> str | None:
    """Pre-insert gate: Hiko only tracks intern roles in its SWE/data lane (everything else isn't stored)."""
    if not INTERN_RX.search(title):
        return "not an intern role"
    if not (CORE_SWE_RX.search(title) or ADJ_TITLE_RX.search(title) or FRESHMAN_RX.search(title)):
        return "outside the SWE/data lane"
    return None


def normalize(c: dict, p: dict, today: date | None = None) -> dict:
    today = today or datetime.now(timezone.utc).date()
    try:
        age = (today - date.fromisoformat(p["posted"])).days if p.get("posted") else None
    except ValueError:
        age = None
    location = (p.get("location") or "")[:300]
    work_model = "Remote" if p.get("remote") or re.search(r"\bremote\b", location, re.I) else ""
    ref = f"{c['ats']}:{c['slug']}:{p['id']}"
    quals = "\n".join(line for line in (
        f"ATS board: {c['ats']} / {c['slug']}",
        f"Employment type: {p['commitment']}" if p.get("commitment") else "",
        f"Location: {location}" if location else "") if line)
    return {
        "source_url": f"{REPO_URL}/blob/main/companies.yaml#{ref}",
        "apply_url": p["url"],
        "source_ref": ref,
        "company": c["name"],
        "title": re.sub(r"\s+", " ", p["title"]).strip(),
        "category": f"shelf/{c['ats']}",
        "location": location,
        "work_model": work_model,
        "posted_date": p.get("posted") or "",
        "age_days": age,
        "qualifications": quals,
        "meta": {"ats": c["ats"], "slug": c["slug"], "id": p["id"], "registry_name": c["name"]},
    }


def scout(dry_run: bool = False, log=print, client: httpx.Client | None = None, now: float | None = None) -> dict:
    companies, fetch_status, etag = fetch_registry(log)
    state = load_poll_state()
    boards = due_boards(companies, state, now=now)
    postings = poll_boards(boards, state, log, client=client)
    save_poll_state(state)

    counts = {"companies": len(companies), "polled": len(boards), "postings": len(postings), "not_intern": 0,
              "off_lane": 0, "stale": 0, "duplicates": 0, "inserted": 0, "filtered": 0}
    with db.connect() as conn:
        rows = conn.execute("SELECT source_url, apply_url, company, title FROM jobs").fetchall()
    source_urls = {r["source_url"] for r in rows}
    url_keys = {posting_key(r["apply_url"]) for r in rows if r["apply_url"]}
    url_keys |= {posting_key(r["source_url"]) for r in rows if r["source_url"]}
    role_keys = {name_key(r["company"], r["title"]) for r in rows}

    keep = []
    for c, p in postings:
        why = relevance_skip(p["title"])
        if why:
            counts["not_intern" if why.startswith("not") else "off_lane"] += 1
            continue
        n = normalize(c, p)
        if n["age_days"] is not None and n["age_days"] > SHELF_DAYS_WINDOW:
            counts["stale"] += 1
            continue
        ukey, rkey = posting_key(n["apply_url"]), name_key(n["company"], n["title"])
        if n["source_url"] in source_urls or ukey in url_keys or rkey in role_keys:
            counts["duplicates"] += 1
            continue
        source_urls.add(n["source_url"]); url_keys.add(ukey); role_keys.add(rkey)
        n["reason"] = excluded_reason(n["company"], n["apply_url"]) \
            or check_location(n["location"], n["work_model"], n["apply_url"], "") \
            or check_text(f"{n['title']}.", n["title"])
        n["rank"], n["why"] = simplify_rank({"title": n["title"], "apply_url": n["apply_url"],
                                             "age_days": n["age_days"] if n["age_days"] is not None else 15,
                                             "terms": ["Summer"] if re.search(r"summer|2027", n["title"], re.I) else []})
        keep.append(n)

    ts = db.now()
    if not dry_run:
        with db.connect() as conn:
            for n in keep:
                conn.execute(
                    """INSERT OR IGNORE INTO jobs (source_url, apply_url, category, company, title, location, work_model,
                       posted_date, qualifications, status, filter_reason, source, source_ref, source_meta, rank_score,
                       created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (n["source_url"], n["apply_url"], n["category"], n["company"], n["title"], n["location"],
                     n["work_model"], n["posted_date"], n["qualifications"], "FILTERED_OUT" if n["reason"] else "RESOLVED",
                     n["reason"], SOURCE, n["source_ref"],
                     json.dumps(n["meta"] | {"rank_why": n["why"]}, ensure_ascii=False), n["rank"], ts, ts))
                if conn.execute("SELECT changes()").fetchone()[0]:
                    counts["inserted"] += 1
                    counts["filtered"] += bool(n["reason"])
            conn.execute(
                """INSERT INTO source_runs (source, fetched_at, fetch, etag, listings, candidates, inserted,
                   prefiltered, duplicates, note) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (SOURCE, ts, fetch_status, etag, counts["postings"], len(keep), counts["inserted"], counts["filtered"],
                 counts["duplicates"],
                 f"Polled {len(boards)}/{len(companies)} boards; skipped {counts['not_intern']} non-intern, "
                 f"{counts['off_lane']} off-lane, {counts['stale']} older than {SHELF_DAYS_WINDOW}d"))
    log(f"[shelf] registry {len(companies)} companies ({fetch_status}); polled {len(boards)} boards -> "
        f"{counts['postings']} postings; {len(keep)} intern roles in lane "
        + (f"(dry run, nothing written)" if dry_run else
           f"inserted {counts['inserted']} ({counts['filtered']} filtered, {counts['duplicates']} already tracked)"))
    counts["keep"] = keep
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="poll + count; write nothing to jobs.db")
    a = ap.parse_args()
    db.init_db()
    s = scout(dry_run=a.dry_run)
    for n in sorted(s["keep"], key=lambda n: -n["rank"])[:20]:
        print(f"  {n['rank']:5.2f}  {n['company'][:22]:22} {n['title'][:55]:55} {n['posted_date']:10} "
              f"{'FILTERED: ' + n['reason'][:40] if n['reason'] else ''}")


if __name__ == "__main__":
    main()

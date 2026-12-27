"""Discovery source: SimplifyJobs/Summer2027-Internships (public GitHub list).

Fetches .github/scripts/listings.json (the file the repo's README is generated from), normalizes each listing,
pre-filters it with the same constraints Hiko already uses, ranks what is left, and inserts new roles into jobs.db
as RESOLVED (the URL is already the employer's apply page), tagged source = 'simplify_summer2027'.
From there the normal pipeline takes over: JD filter -> tailored résumé -> applier -> Needs Me.

    python simplify_source.py --dry-run          # counts per stage + top 20 ranked; writes nothing to jobs.db
    python simplify_source.py                    # ingest
"""
from __future__ import annotations

import argparse
import json
import re
import time
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

import db
from exclusions import excluded_reason
from config import (SIMPLIFY_ALLOW_ADVANCED, SIMPLIFY_CACHE, SIMPLIFY_CATEGORIES, SIMPLIFY_DAYS_WINDOW,
                    SIMPLIFY_LISTINGS_URL, SIMPLIFY_TERM)
from filter import check_location, check_text

SOURCE = "simplify_summer2027"
UA = {"User-Agent": "hiko-job-scout/1.0 (personal internship tracker)"}

# Simplify's own flag semantics (list_updater/formatter.py)
NO_SPONSOR = "Does Not Offer Sponsorship"          # 🛂
CITIZEN_ONLY = "U.S. Citizenship is Required"      # 🇺🇸
ADVANCED = {"master's", "phd", "mba"}
BASIC = {"bachelor's", "associate's"}

FRESHMAN_RX = re.compile(r"freshm[ae]n|sophomore|first[- ]year|1st[- ]year|underclass(men)?\b|\bexplore (program|intern)|"
                         r"\bstep (program|intern)", re.I)
CORE_SWE_RX = re.compile(r"\bsoftware|\bdeveloper|\bprogrammer|\bfull[- ]?stack|\bback[- ]?end|\bfront[- ]?end|\bweb\b|"
                         r"\bplatform engineer|\bdevops|\bios\b|\bandroid\b|\bmobile (app|developer|engineer|software)", re.I)
ADJ_TITLE_RX = re.compile(r"\bengineer|\bdata\b|\bml\b|\bai\b|\bmachine learning|\bautomation|\bit\b|\banalytics", re.I)
# hosts: + = approved/usually works headless, - = repeatedly blocked (CAPTCHA, unknown sign-in, unsupported browser)
HOST_WEIGHT = [(r"greenhouse\.io", 1.5), (r"lever\.co", 1.5), (r"ashbyhq\.com", 1.5), (r"myworkdayjobs\.com", 1.0),
               (r"workable\.com", 1.0), (r"ultipro\.com|ukg", 0.5), (r"icims\.com", 0.3), (r"oraclecloud\.com", -0.5),
               (r"metacareers\.com|amazon\.jobs|teradata\.com|linkedin\.com", -2.0)]


# ------------------------------------------------------------------ fetch
def fetch(log=print) -> tuple[list[dict], str, str]:
    """-> (listings, fetch_status, etag). Uses the cached copy when GitHub says it is unchanged (ETag) or on error."""
    SIMPLIFY_CACHE.parent.mkdir(parents=True, exist_ok=True)
    meta_path = SIMPLIFY_CACHE.with_suffix(".meta.json")
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    headers = dict(UA)
    if meta.get("etag") and SIMPLIFY_CACHE.exists():
        headers["If-None-Match"] = meta["etag"]
    try:
        r = httpx.get(SIMPLIFY_LISTINGS_URL, headers=headers, timeout=90, follow_redirects=True)
        if r.status_code == 304:
            return json.loads(SIMPLIFY_CACHE.read_text()), "not_modified", meta.get("etag", "")
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, list) or not data or "url" not in data[0]:
            raise ValueError("unexpected listings.json format")
        SIMPLIFY_CACHE.write_text(r.text)
        etag = r.headers.get("etag", "")
        meta_path.write_text(json.dumps({"etag": etag, "fetched_at": db.now()}))
        return data, "fetched", etag
    except Exception as e:
        if SIMPLIFY_CACHE.exists():
            log(f"[simplify] fetch failed ({type(e).__name__}: {str(e)[:120]}); using the cached copy")
            return json.loads(SIMPLIFY_CACHE.read_text()), "cache", meta.get("etag", "")
        raise


# ------------------------------------------------------------------ normalize
def clean_url(u: str) -> str:
    """Drop Simplify's tracking params, keep the ones ATSs need (gh_jid, jobId, ...)."""
    p = urlsplit((u or "").strip())
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if not (k.lower().startswith("utm_") or (k.lower() in ("ref", "source") and v.lower() == "simplify"))]
    path = p.path
    # Simplify often links Lever/Ashby straight to the application FORM; the job description lives on the posting page
    # (the filter must read the JD; the applier clicks "Apply" from there as it does for other sources)
    if re.search(r"(^|\.)lever\.co$", p.netloc, re.I):
        path = re.sub(r"/apply/?$", "", path)
    if re.search(r"(^|\.)ashbyhq\.com$", p.netloc, re.I):
        path = re.sub(r"/application/?$", "", path)
        q = [(k, v) for k, v in q if k.lower() != "embed"]
    return urlunsplit((p.scheme, p.netloc, path, urlencode(q), ""))


def url_key(u: str) -> str:
    p = urlsplit((u or "").strip())
    return urlunsplit((p.scheme.lower(), p.netloc.lower().removeprefix("www."), p.path.rstrip("/").lower(), "", ""))


def name_key(company: str, title: str) -> str:
    k = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
    return f"{k(company)}|{k(title)}"


def flags(l: dict) -> list[str]:
    out = []
    if l.get("sponsorship") == NO_SPONSOR:
        out.append("🛂")
    if l.get("sponsorship") == CITIZEN_ONLY:
        out.append("🇺🇸")
    deg = {d.lower() for d in l.get("degrees") or []}
    if deg & ADVANCED and not deg & BASIC:
        out.append("🎓")
    return out


def normalize(l: dict) -> dict:
    locs = [x for x in (l.get("locations") or []) if x]
    return {
        "source_url": f"https://simplify.jobs/p/{l['id']}",
        "apply_url": clean_url(l["url"]),
        "company": (l.get("company_name") or "").strip(),
        "title": (l.get("title") or "").strip(),
        "location": "; ".join(locs)[:300],
        "locations": locs,
        "work_model": "Remote" if any(re.search(r"\bremote\b", x, re.I) for x in locs) else "",
        "posted_date": datetime.fromtimestamp(l.get("date_posted") or 0).date().isoformat(),
        "age_days": (time.time() - (l.get("date_posted") or 0)) / 86400,
        "category": l.get("category") or "",
        "terms": l.get("terms") or [],
        "flags": flags(l),
        "meta": {k: l.get(k) for k in ("id", "category", "terms", "degrees", "sponsorship", "locations", "date_posted",
                                       "date_updated", "source")},
    }


# ------------------------------------------------------------------ constraints + ranking
def skip_reason(l: dict) -> str | None:
    """Listings we never insert at all (not Summer 2027, closed, outside the window / categories)."""
    if not l.get("active") or not l.get("is_visible", True):
        return "inactive / hidden"
    terms = l.get("terms") or []
    if not (any(SIMPLIFY_TERM in t for t in terms) or terms in ([], ["N/A"])):
        return f"term {', '.join(terms)[:40]}"
    if (time.time() - (l.get("date_posted") or 0)) / 86400 > SIMPLIFY_DAYS_WINDOW:
        return f"older than {SIMPLIFY_DAYS_WINDOW} days"
    if (l.get("category") or "") not in SIMPLIFY_CATEGORIES:
        return f"category {l.get('category')}"
    return None


def constraint_reason(n: dict) -> str | None:
    """Same constraints as the rest of Hiko -> FILTERED_OUT (Override on the Filtered tab if a flag is wrong)."""
    if "🇺🇸" in n["flags"]:
        return "Requires US Citizenship (Simplify 🇺🇸 flag)"
    if "🛂" in n["flags"]:
        return "No visa sponsorship (Simplify 🛂 flag)"
    if "🎓" in n["flags"] and not SIMPLIFY_ALLOW_ADVANCED:
        return "Advanced degree required (Simplify 🎓 flag: Master's/PhD/MBA only)"
    locs = n["locations"] or [""]
    loc_reasons = [check_location(x, n["work_model"], n["apply_url"]) for x in locs]
    if all(loc_reasons):
        return loc_reasons[0]
    return check_text(f"{n['title']}.", n["title"])


def rank(n: dict) -> tuple[float, list[str]]:
    """Pre-JD rank (higher first): freshness, freshman-targeted title, SWE/skill words, site reliability, season."""
    import tailor
    why, s = [], 0.0
    fresh = max(0.0, (SIMPLIFY_DAYS_WINDOW - n["age_days"]) / SIMPLIFY_DAYS_WINDOW) * 3
    s += fresh
    why.append(f"fresh {fresh:.1f}")
    if FRESHMAN_RX.search(n["title"]):
        s += 3
        why.append("freshman/underclass +3")
    if CORE_SWE_RX.search(n["title"]):
        s += 1.5
        why.append("core swe title +1.5")
    elif ADJ_TITLE_RX.search(n["title"]):
        s += 0.5
        why.append("adjacent title +0.5")
    hits = [k for k, rx in tailor.SKILL_RX.items() if re.search(rx, n["title"], re.I)]
    if hits:
        s += min(len(hits), 3)
        why.append(f"skills {','.join(hits[:3])}")
    for rx, w in HOST_WEIGHT:
        if re.search(rx, n["apply_url"], re.I):
            s += w
            why.append(f"site {w:+}")
            break
    if n["terms"] in ([], ["N/A"]):
        s -= 0.5
        why.append("term N/A -0.5")
    if re.search(r"\b(senior|staff|principal|lead|manager|mba|ph\.?d|master'?s)\b", n["title"], re.I):
        s -= 2
        why.append("seniority/advanced title -2")
    return round(s, 2), why


# ------------------------------------------------------------------ ingest
def scout(dry_run: bool = False, log=print, top: int = 20) -> dict:
    raw, fetch_status, etag = fetch(log)
    stages = {"listings": len(raw)}
    skipped: dict[str, int] = {}
    cands = []
    for l in raw:
        why = skip_reason(l)
        if why:
            key = re.sub(r"\d+.*", "", why).strip() if why.startswith("term") else why.split(" ")[0] if why.startswith("category") else why
            skipped[key] = skipped.get(key, 0) + 1
            continue
        cands.append(normalize(l))
    stages["active Summer 2027 / N/A, ≤window, category"] = len(cands)

    with db.connect() as c:
        rows = c.execute("SELECT id, source_url, apply_url, company, title FROM jobs").fetchall()
    by_src = {r["source_url"]: r for r in rows}
    by_url = {url_key(r["apply_url"] or ""): r for r in rows if r["apply_url"]}
    by_url.update({url_key(r["source_url"]): r for r in rows})
    by_name = {name_key(r["company"], r["title"]): r for r in rows}

    new, dupes, also = [], 0, []
    seen = set()
    for n in cands:
        k = (url_key(n["apply_url"]), name_key(n["company"], n["title"]))
        if n["source_url"] in by_src:
            dupes += 1
            continue
        hit = by_url.get(k[0]) or by_name.get(k[1])
        if hit:
            dupes += 1
            also.append((hit["id"], n))
            continue
        if k in seen or k[1] in {s[1] for s in seen}:
            dupes += 1                                   # same role listed twice in Simplify (several locations)
            continue
        seen.add(k)
        new.append(n)
    stages["new (not already in jobs.db)"] = len(new)

    filtered, keep = [], []
    for n in new:
        n["reason"] = excluded_reason(n["company"], n["apply_url"]) or constraint_reason(n)
        n["rank"], n["why"] = rank(n)
        (filtered if n["reason"] else keep).append(n)
    keep.sort(key=lambda n: (-n["rank"], n["age_days"]))
    stages["pass constraints -> RESOLVED (JD filter next)"] = len(keep)
    stages["rejected by constraints -> FILTERED_OUT"] = len(filtered)
    reasons: dict[str, int] = {}
    for n in filtered:
        r = re.sub(r":.*|“.*", "", n["reason"]).strip()
        reasons[r] = reasons.get(r, 0) + 1

    summary = {"fetch": fetch_status, "stages": stages, "skipped": skipped, "duplicates": dupes,
               "already_listed_elsewhere": len(also), "filtered_reasons": reasons, "top": keep[:top]}
    if dry_run:
        return summary

    ts = db.now()
    with db.connect() as c:
        for n in keep + filtered:
            c.execute(
                """INSERT OR IGNORE INTO jobs (source_url, category, company, title, location, work_model, posted_date,
                   apply_url, status, filter_reason, source, source_ref, source_meta, rank_score, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (n["source_url"], f"simplify/{n['category']}", n["company"], n["title"], n["location"], n["work_model"],
                 n["posted_date"], n["apply_url"], "FILTERED_OUT" if n["reason"] else "RESOLVED", n["reason"], SOURCE,
                 str(n["meta"]["id"]), json.dumps(n["meta"] | {"flags": n["flags"], "rank_why": n["why"]}, ensure_ascii=False),
                 n["rank"], ts, ts))
        for job_id, n in also:                           # attribution only: the role is already tracked
            r = c.execute("SELECT source_meta FROM jobs WHERE id=?", (job_id,)).fetchone()
            meta = json.loads(r["source_meta"] or "{}") if r else {}
            lst = meta.setdefault("also_listed_on", [])
            ref = f"{SOURCE}:{n['meta']['id']}"
            if ref not in lst:
                lst.append(ref)
                c.execute("UPDATE jobs SET source_meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), job_id))
        c.execute("INSERT INTO source_runs (source, fetched_at, fetch, etag, listings, candidates, inserted, prefiltered,"
                  " duplicates, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (SOURCE, ts, fetch_status, etag, len(raw), len(cands), len(keep) + len(filtered), len(filtered), dupes,
                   json.dumps(reasons, ensure_ascii=False)[:500]))
    log(f"[simplify] {len(raw)} listings ({fetch_status}); {len(cands)} in window; inserted {len(keep)} RESOLVED + "
        f"{len(filtered)} FILTERED_OUT; {dupes} already tracked")
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="fetch + count + rank; write nothing to jobs.db")
    ap.add_argument("--top", type=int, default=20)
    a = ap.parse_args()
    if not a.dry_run:
        db.init_db()
    s = scout(dry_run=a.dry_run, top=a.top)
    print(f"fetch: {s['fetch']}")
    for k, v in s["stages"].items():
        print(f"{v:7}  {k}")
    print(f"skipped before matching: {s['skipped']}")
    print(f"duplicates of tracked jobs: {s['duplicates']}  (of which {s['already_listed_elsewhere']} get Simplify attribution)")
    print(f"constraint rejections: {s['filtered_reasons']}")
    print(f"\nTop {len(s['top'])} ranked (would enter as RESOLVED, JD read in this order):")
    for i, n in enumerate(s["top"], 1):
        host = urlsplit(n["apply_url"]).netloc.removeprefix("www.")
        print(f"{i:2}. {n['rank']:5.2f}  {n['company'][:24]:24} {n['title'][:58]:58} {n['posted_date']}  {host[:28]}")
        print(f"           {'; '.join(n['why'])}  | {n['location'][:60]}")


if __name__ == "__main__":
    main()

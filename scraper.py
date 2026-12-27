"""SCOUT.

1. Discover the Airtable shared views embedded on intern-list.com for the configured categories.
2. Pull each view's rows through Airtable's public shared-view JSON endpoint (no DOM scraping).
3. Insert listings from the last DAYS_WINDOW days that we haven't seen (dedupe on jobright URL).
   A cheap pre-filter runs on intern-list's own fields (title/location/qualifications).
4. `resolve_urls(ctx)` opens each new jobright page with the logged-in browser profile and follows
   "Apply on Employer Site" to get the real ATS URL.
"""
import asyncio
import html
import re
from datetime import date, timedelta
from urllib.parse import urlsplit, urlunsplit

import httpx

import db
from exclusions import excluded_reason
from config import (CATEGORIES, DAYS_WINDOW, FRESHMAN_ONLY_CATEGORIES, FRESHMAN_TEXT_RX, FRESHMAN_TITLE_RX,
                    MAX_RESOLVE_PER_RUN, SOURCE_URL)
from filter import check_location, check_text

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131 Safari/537.36"}
ATS_URL_RX = re.compile(
    r"https?://[^\s\"'<>]*(greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|workday\.com|"
    r"smartrecruiters\.com|icims\.com|jobvite\.com|taleo\.net|successfactors|oraclecloud\.com|"
    r"workable\.com|bamboohr\.com|rippling\.com|dover\.com|recruitee\.com)[^\s\"'<>]*", re.I)


# ----------------------------------------------------------------------------- discovery
def targets_freshmen(title: str, qualifications: str = "") -> bool:
    return bool(re.search(FRESHMAN_TITLE_RX, title or "") or re.search(FRESHMAN_TEXT_RX, qualifications or ""))


def discover_views(client: httpx.Client) -> dict[str, str]:
    views = {**CATEGORIES, **FRESHMAN_ONLY_CATEGORIES}
    try:
        page = client.get(SOURCE_URL).text
        for path, share in re.findall(
                r'data-job-path="([^"]+)"\s+airtable-link="https://airtable\.com/embed/(app\w+/shr\w+)', page):
            if path in views:
                views[path] = share
    except httpx.HTTPError as e:
        print(f"[scout] discovery failed ({e}); using fallback share ids")
    return views


def fetch_view(client: httpx.Client, share: str) -> list[dict]:
    """Return rows as {column name: python value} using Airtable's shared-view JSON."""
    app_id = share.split("/")[0]
    embed = client.get(f"https://airtable.com/embed/{share}").text
    m = re.search(r'urlWithParams = "([^"]+)"', embed)
    if not m:
        raise RuntimeError(f"Airtable view {share}: data URL not found (page format changed?)")
    path = html.unescape(m.group(1)).replace("\\u002F", "/")
    path = path.replace("allowMsgpackOfResult%22%3Atrue", "allowMsgpackOfResult%22%3Afalse")
    r = client.get("https://airtable.com" + path, headers={
        "x-airtable-application-id": app_id, "x-requested-with": "XMLHttpRequest",
        "x-time-zone": "America/New_York", "x-user-locale": "en"})
    r.raise_for_status()
    table = r.json()["data"]["table"]

    cols = {}
    for c in table["columns"]:
        choices = {k: v["name"] for k, v in ((c.get("typeOptions") or {}).get("choices") or {}).items()}
        cols[c["id"]] = (c["name"], choices)

    rows = []
    for row in table["rows"]:
        out = {}
        for cid, val in row["cellValuesByColumnId"].items():
            name, choices = cols.get(cid, (cid, {}))
            if isinstance(val, list):
                val = ", ".join(choices.get(v, str(v)) for v in val)
            elif isinstance(val, str) and val in choices:
                val = choices[val]
            out[name] = val
        rows.append(out)
    return rows


def normalize_url(u: str) -> str:
    p = urlsplit(u.strip())
    return urlunsplit((p.scheme, p.netloc, p.path.rstrip("/"), "", ""))


# ----------------------------------------------------------------------------- ingest
def scout(log=print) -> int:
    db.init_db()
    cutoff = (date.today() - timedelta(days=DAYS_WINDOW)).isoformat()
    inserted = prefiltered = 0
    with httpx.Client(headers=HEADERS, timeout=60, follow_redirects=True) as client:
        for path, share in discover_views(client).items():
            try:
                rows = fetch_view(client, share)
            except Exception as e:
                log(f"[scout] {path}: failed – {e}")
                continue
            recent = [r for r in rows if (r.get("Date") or "")[:10] >= cutoff]
            note = ""
            if path in FRESHMAN_ONLY_CATEGORIES:
                recent = [r for r in recent if targets_freshmen(r.get("Position Title", ""), r.get("Qualifications", ""))]
                note = " (freshman-targeted only)"
            log(f"[scout] {path}: {len(rows)} rows, {len(recent)} in last {DAYS_WINDOW} days{note}")
            with db.connect() as c:
                for r in recent:
                    apply = r.get("Apply") or {}
                    url = apply.get("url") if isinstance(apply, dict) else None
                    if not url:
                        continue
                    url = normalize_url(url)
                    if c.execute("SELECT 1 FROM jobs WHERE source_url=?", (url,)).fetchone():
                        continue
                    title, loc = r.get("Position Title", ""), r.get("Location", "")
                    reason = excluded_reason(r.get("Company"), url) or check_location(loc, r.get("Work Model", "")) or \
                        check_text(f"{title}.\n{r.get('Qualifications', '')}", title)
                    ts = db.now()
                    c.execute(
                        """INSERT INTO jobs (source_url, category, company, title, location, work_model,
                           posted_date, salary, graduate_time, qualifications, status, filter_reason,
                           created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (url, path, r.get("Company"), title, loc, r.get("Work Model"), (r.get("Date") or "")[:10],
                         r.get("Salary"), r.get("Graduate Time"), r.get("Qualifications"),
                         "FILTERED_OUT" if reason else "NEW", reason, ts, ts))
                    inserted += 1
                    prefiltered += bool(reason)
    log(f"[scout] inserted {inserted} new listings ({prefiltered} rejected by pre-filter)")
    return inserted


# ----------------------------------------------------------------------------- resolve
async def _resolve_one(ctx, page, url: str) -> tuple[str | None, str]:
    """Return (employer_url or None, jobright page text)."""
    await page.goto(url, wait_until="domcontentloaded")
    try:  # logged-in jobright keeps polling, so networkidle may never come; wait for the apply link instead
        await page.get_by_text(re.compile(r"original job post|apply on employer site|apply now", re.I)).first.wait_for(timeout=12_000)
    except Exception:
        pass
    text = await page.inner_text("body")

    # Logged-in job pages expose the employer URL directly as an "Original Job Post" link.
    link = page.get_by_role("link", name=re.compile(r"original job post", re.I))
    if await link.count():
        href = await link.first.get_attribute("href")
        if href and href.startswith("http") and "jobright.ai" not in href:
            href = re.sub(r"[?&]jr_id=[^&]*", "", href).rstrip("?&")
            return href, text

    # Click "Apply on Employer Site" / "Apply Now" and see where it goes
    for label in ("Apply on Employer Site", "APPLY NOW", "Apply Now"):
        btn = page.get_by_text(label, exact=True).first
        if not await btn.count():
            continue
        try:
            async with ctx.expect_page(timeout=10_000) as new_page_info:
                await btn.click()
            newp = await new_page_info.value
            try:
                await newp.wait_for_load_state("domcontentloaded", timeout=15_000)
            except Exception:
                pass
            dest = newp.url
            await newp.close()
            if dest and "jobright.ai" not in dest and dest != "about:blank":
                return dest, text
        except Exception:
            if "jobright.ai" not in page.url:  # same-tab navigation
                dest = page.url
                return dest, text
    return None, text


async def resolve_urls(ctx, log=print, limit: int = MAX_RESOLVE_PER_RUN):
    jobs = db.jobs_with_status("NEW", limit=limit)
    log(f"[resolve] resolving {len(jobs)} jobright links (max {limit}/run)")
    page = await ctx.new_page()
    for job in jobs:
        try:
            dest, jr_text = await _resolve_one(ctx, page, job["source_url"])
        except Exception as e:
            if "has been closed" in str(e):
                log("[resolve] the browser window was closed – stopping resolve (unresolved jobs stay queued for next run)")
                break
            log(f"[resolve] error on {job['source_url']}: {type(e).__name__}: {e}")
            continue  # stays NEW; retried next run
        if "onboarding" in page.url or re.search(r"upload your resume|one last step", jr_text[:600], re.I):
            log("[resolve] jobright is asking you to finish account onboarding (resume upload) before it shows jobs. "
                "Run `./run.sh login`, finish onboarding, close the window, then run again. Stopping resolve.")
            break
        if re.search(r"security check|verify you are human|just a moment", jr_text[:400], re.I):
            log("[resolve] jobright is showing a security check – complete it in the browser window "
                "(or re-run `./run.sh login`) and run again. Stopping resolve.")
            break
        if re.search(r"sign in|join now", jr_text[:300], re.I) and not dest:
            log("[resolve] jobright appears logged out – run `./run.sh login`. Stopping resolve.")
            break
        if not dest:
            db.update_job(job["id"], status="NEEDS_YOU", jd_text=jr_text[:50_000],
                          blocker_reason="Could not find the employer apply link on jobright – open it manually")
            continue
        dest = dest.split("#")[0]
        with db.connect() as c:
            dup = c.execute("SELECT id FROM jobs WHERE apply_url=? AND id<>?", (dest, job["id"])).fetchone()
        if dup:
            db.update_job(job["id"], status="DUPLICATE", apply_url=dest)
            continue
        db.update_job(job["id"], status="RESOLVED", apply_url=dest, jd_text=jr_text[:50_000])
        log(f"[resolve] {job['company']} – {job['title']} -> {dest[:90]}")
    await page.close()


if __name__ == "__main__":
    import argparse
    from playwright.async_api import async_playwright
    from browser import open_context
    from config import HEADLESS_RESOLVE

    ap = argparse.ArgumentParser()
    ap.add_argument("--no-resolve", action="store_true", help="only ingest from Airtable")
    a = ap.parse_args()
    scout()
    if not a.no_resolve:
        async def _main():
            async with async_playwright() as pw:
                ctx = await open_context(pw, headless=HEADLESS_RESOLVE)
                await resolve_urls(ctx)
                await ctx.close()
        asyncio.run(_main())

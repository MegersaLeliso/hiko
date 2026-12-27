"""Companies the student never wants to apply to (config.EXCLUDED_COMPANIES). Checked wherever a job enters or moves:
every listing source, resolve, filter, the applier and the dashboard's re-run / Retry / Override buttons."""
import re
from urllib.parse import urlsplit

import db
from config import EXCLUDED_COMPANIES

# not yet applied and still in play; submitted, dismissed, duplicate and already filtered rows are left as they are
QUEUED = ("NEW", "RESOLVED", "ELIGIBLE", "NEEDS_YOU", "DRY_RUN_READY")


def excluded_reason(company: str | None, *urls: str | None) -> str | None:
    """'Excluded company: TikTok (your choice)' when the company name, or the host of a job link, matches; else None."""
    hosts = [(urlsplit(u or "").hostname or "") for u in urls]
    for name, rx in EXCLUDED_COMPANIES.items():
        if re.search(rf"\b(?:{rx})\b", company or "", re.I) or any(re.search(rx, h, re.I) for h in hosts):
            return f"Excluded company: {name} (your choice)"
    return None


def job_excluded(job) -> str | None:
    return excluded_reason(job["company"], job["apply_url"], job["source_url"])


def sweep(apply: bool = True) -> list[dict]:
    """Move excluded companies' queued jobs to Filtered out. The old blocker and run log stay on the row."""
    marks = ",".join("?" * len(QUEUED))
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(f"SELECT id, company, title, status, apply_url, source_url FROM jobs WHERE status IN ({marks})", QUEUED)]
        hits = [{**r, "reason": why} for r in rows if (why := job_excluded(r))]
        if apply and hits:
            c.executemany(f"UPDATE jobs SET status='FILTERED_OUT', filter_reason=?, updated_at=? WHERE id=? AND status IN ({marks})",
                          [(h["reason"], db.now(), h["id"], *QUEUED) for h in hits])
    return hits


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="List queued jobs at excluded companies; --yes moves them to Filtered out")
    ap.add_argument("--yes", action="store_true")
    a = ap.parse_args()
    found = sweep(apply=a.yes)
    for h in found:
        print(f"  #{h['id']:<5} {h['status']:<13} {h['company'][:28]:<28} {h['title'][:60]}")
    print(f"{len(found)} job(s) {'moved to Filtered out' if a.yes else 'match (add --yes to move them)'}")

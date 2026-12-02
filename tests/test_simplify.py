"""Offline checks for simplify_source (synthetic listings, no network, no jobs.db writes)."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import simplify_source as s  # noqa: E402

NOW = time.time()
ok = fail = 0


def check(name, cond):
    global ok, fail
    ok += bool(cond)
    fail += not cond
    print(("PASS " if cond else "FAIL ") + name)


def L(**kw):
    base = {"id": "x1", "company_name": "Acme", "title": "Software Engineering Intern", "active": True, "is_visible": True,
            "terms": ["Summer 2027"], "date_posted": NOW - 2 * 86400, "date_updated": NOW, "category": "Software",
            "url": "https://boards.greenhouse.io/acme/jobs/1?gh_jid=1&utm_source=Simplify&ref=Simplify",
            "locations": ["New York, NY"], "sponsorship": "Other", "degrees": ["Bachelor's"], "source": "Simplify"}
    return base | kw


check("tracking params stripped, ATS params kept", s.clean_url(L()["url"]) == "https://boards.greenhouse.io/acme/jobs/1?gh_jid=1")
check("Lever /apply -> posting page", s.clean_url("https://jobs.lever.co/veeva/abc/apply") == "https://jobs.lever.co/veeva/abc")
check("Ashby /application?embed -> posting page",
      s.clean_url("https://jobs.ashbyhq.com/acme/abc/application?embed=true") == "https://jobs.ashbyhq.com/acme/abc")
check("url_key ignores case/www/trailing slash", s.url_key("https://WWW.Acme.com/Jobs/1/") == s.url_key("https://acme.com/jobs/1"))
check("name_key ignores punctuation", s.name_key("Acme, Inc.", "SWE Intern – Summer") == s.name_key("acme inc", "swe intern summer"))
check("active Summer 2027 kept", s.skip_reason(L()) is None)
check("inactive skipped", s.skip_reason(L(active=False)) is not None)
check("Fall 2026 skipped", s.skip_reason(L(terms=["Fall 2026"])) is not None)
check("term N/A kept", s.skip_reason(L(terms=["N/A"])) is None)
check("older than window skipped", s.skip_reason(L(date_posted=NOW - 45 * 86400)) is not None)
check("Hardware category skipped by default", s.skip_reason(L(category="Hardware")) is not None)
check("🛂 flag -> rejected", "sponsorship" in (s.constraint_reason(s.normalize(L(sponsorship="Does Not Offer Sponsorship"))) or "").lower())
check("🇺🇸 flag -> rejected", "citizenship" in (s.constraint_reason(s.normalize(L(sponsorship="U.S. Citizenship is Required"))) or "").lower())
check("🎓 only-advanced -> rejected", "advanced degree" in (s.constraint_reason(s.normalize(L(degrees=["Master's", "PhD"]))) or "").lower())
check("Bachelor's + Master's is not 🎓", "🎓" not in s.normalize(L(degrees=["Bachelor's", "Master's"]))["flags"])
check("sponsorship 'Other' passes", s.constraint_reason(s.normalize(L())) is None)
check("non-US location rejected", s.constraint_reason(s.normalize(L(locations=["Toronto, ON, Canada"]))) is not None)
check("one US location among several passes", s.constraint_reason(s.normalize(L(locations=["London, UK", "Austin, TX"]))) is None)
a, _ = s.rank(s.normalize(L(title="Freshman Software Engineering Intern")))
b, _ = s.rank(s.normalize(L()))
c, _ = s.rank(s.normalize(L(date_posted=NOW - 28 * 86400)))
d, _ = s.rank(s.normalize(L(url="https://www.metacareers.com/jobs/1")))
check("freshman title ranks higher", a > b)
check("fresher posting ranks higher", b > c)
check("blocked site ranks lower", b > d)
check("rank is deterministic", s.rank(s.normalize(L()))[0] == b)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)

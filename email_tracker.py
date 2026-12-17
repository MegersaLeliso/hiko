"""Application Status Tracker: reads your Gmail (same logged-in browser profile as ats/email_verify.py, no OAuth)
and sets each submitted job's outcome: waiting / assessment / interview / rejected.

    python email_tracker.py            # check now (covers the gap since the last check: 3-14 days)
    python email_tracker.py --days 14  # backfill
    python email_tracker.py --dry      # classify and print, change nothing
    python email_tracker.py --status   # when the last checks ran and what they found
    python email_tracker.py --login    # sign the email-check browser profile in to Gmail (rarely needed)

Checks run in their own browser profile (see mail_check.py), so they work at any time — also while an application
run or the digest is using the main browser — and never block those.

Only emails that match a company you applied to (or come from an ATS domain) are opened. Each Gmail thread is
classified once (table email_outcomes), so a status you set by hand on the dashboard sticks until a NEW email
about that job arrives. Emails that were unread are marked unread again after reading. Generic "thanks for
applying" receipts never change a status. Nothing from the mail is logged except subject/date/snippet, which go
into outcome_note so you can see why a status changed.

Searches cover regular Gmail messages only (never Spam or Trash); SMS and external ATS APIs are not ingested.
"""
import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from playwright.async_api import async_playwright

import db
from ats.core import Blocked
from ats.email_verify import GMAIL_URL, SESSION_EXPIRED

ATS_DOMAINS = ("myworkday.com", "greenhouse.io", "greenhouse-mail.io", "lever.co", "ashbyhq.com", "icims.com",
               "oraclecloud.com", "hackerrank.com", "codesignal.com", "hirevue.com", "eightfold.ai", "ukg.net",
               "ultipro.com", "workablemail.com", "smartrecruiters.com", "codility.com", "shl.com",
               # added 2026-12-02: more ATS / scheduling / assessment senders (matched on the first label, e.g. "jobvite")
               "jobvite.com", "taleo.net", "successfactors.com", "avature.net", "paradox.ai", "rippling.com", "bamboohr.com",
               "applytojob.com", "breezy.hr", "pinpointhq.com", "goodtime.io", "calendly.com", "hackerearth.com", "pymetrics.com",
               "byteboard.dev", "modernhire.com", "harver.com", "theinterviews.ai")
RANK = {"waiting": 0, "rejected": 1, "assessment": 2, "interview": 3}
LEGAL_SUFFIXES = {"inc", "llc", "ltd", "corp", "corporation", "co", "company"}
STOP_WORDS = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "group", "the", "and", "of", "technologies",
              "technology", "holdings", "international", "usa", "us", "na", "north", "america", "services", "systems"}

# --- classification (subject + body text). Order matters: rejection language wins over everything ---------------
REJECT_RX = re.compile(
    r"unfortunately|regret to (inform|let you know)|not (been )?selected|were not selected|"
    r"decided (to )?(move|go|proceed) forward with (other|another|a different)|"
    r"(pursue|pursuing|proceed with) other (candidates|applicants)|other candidates (whose|who)|"
    r"(will|would) not be (moving|proceeding) forward|won'?t be (moving|proceeding) forward|not (to )?(move|moving) forward with your|"
    r"decided not to (move|proceed|advance)|no longer (under|being) consider|position has (been|now been) filled|"
    r"(role|position|requisition) (has been|is now|was) (closed|cancell?ed)|not able to offer you|unable to offer you|"
    r"not (a|the right) (match|fit) at this time", re.I)
ASSESS_RX = re.compile(
    r"hackerrank|codesignal|codility|hirevue|\bshl\b|coderbyte|karat|testgorilla|hackerearth|pymetrics|byteboard|"
    r"modern ?hire|harver|\bmettl\b|imocha|testdome|qualified\.io|criteria (corp|cognitive)|"
    r"online assessment|\bOA\b|coding (challenge|assessment|test|exercise)|technical (assessment|challenge)|"
    r"take[- ]home|(complete|take|finish) (an?|the|your|this) [\w\s-]{0,30}?(assessment|challenge|test)|"
    r"assessment (invitation|invite|link)|invit\w+ (you )?to (complete|take)", re.I)
INTERVIEW_RX = re.compile(
    r"\binterview(s|ing)?\b.{0,60}\b(schedul|invit|availab|time slot|book)|(schedul|invit|book)\w*.{0,40}\binterview|"
    r"phone screen|recruiter (call|screen|chat)|technical interview|goodtime|calendly|"
    r"interview (request|invitation|confirmation|confirmed)|superday|"
    r"(first|second|final|1st|2nd|next)[- ]round interview|(video|virtual|zoom|teams|onsite|on-site) interview\b|"
    r"(move|moving|advance) (you )?(forward )?to the next (step|round|stage)|next round|"
    r"(would|'d) (like|love) to (speak|chat|talk|meet|connect) with you|share (your|some) availability|"
    r"select a time|pick a time", re.I)
RECEIPT_RX = re.compile(
    r"thank(s| you) for (applying|your application|submitting|your interest)|(we('ve| have)? )?received your application|"
    r"application (has been |was )?(submitted|received)|application confirmation|we('ll| will) (review|be in touch)|"
    r"successfully (applied|submitted)", re.I)
# a receipt that merely *mentions* future steps ("you may be asked to take an assessment") is still a receipt
STRONG_ASSESS_RX = re.compile(r"hackerrank\.com|codesignal\.com|codility\.com|hirevue\.com|"
                              r"(please|invited to) (complete|take)|complete (it|the assessment) (by|within)", re.I)
# sentences about what MIGHT happen ("If you are not selected…", "candidates who move forward will take a HackerRank
# test", "you will receive an email from HackerRank") describe the process, not your status: dropped before matching
HYPOTHETICAL_RX = re.compile(r"\bif (you|we|your|there|selected|not)\b|\bshould (you|we|your)\b|in the event|\bunless\b|"
                             r"\bcandidates who\b|\bapplicants who\b|\bmay (be|include|receive|ask)|\bmight\b|"
                             r"\byou will (receive|get) an? (e-?mail|invit)|\bif\b.{0,80}\bhear\b|\btypically\b|\bour process\b", re.I)


def _factual(text: str) -> str:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return "\n".join(p for p in parts if not HYPOTHETICAL_RX.search(p))
STRONG_INTERVIEW_RX = re.compile(r"goodtime|calendly|schedule (your|an|a) (interview|call|time)|select a time|"
                                 r"share (your|some) availability|invite you to (an? )?interview|"
                                 r"interview (invitation|confirmation|confirmed)|superday", re.I)
NOT_STATUS_RX = re.compile(r"verification code|one[- ]time pass|confirm your (identity|email)|reset your password|"
                           r"activate your account|job alert|jobs? (you might|recommended|for you)|newsletter|webinar", re.I)


def classify(subject: str, body: str) -> str | None:
    """'rejected' / 'assessment' / 'interview', or None (receipt / unrelated: keep the current status)."""
    body = _factual(body[:6000])
    text = f"{subject}\n{body}"
    if NOT_STATUS_RX.search(subject):
        return None
    if REJECT_RX.search(text):
        return "rejected"
    receipt = bool(RECEIPT_RX.search(subject) or RECEIPT_RX.search(body[:400]))
    # a subject that itself announces the next step ("your first-round interview for …") outweighs a "thank you
    # for applying" line in the body; a receipt SUBJECT ("Application received …") never does
    subj_step = not RECEIPT_RX.search(subject)
    if ASSESS_RX.search(text) and (not receipt or STRONG_ASSESS_RX.search(text) or (subj_step and ASSESS_RX.search(subject))):
        return "assessment"
    if INTERVIEW_RX.search(text) and (not receipt or STRONG_INTERVIEW_RX.search(text) or (subj_step and INTERVIEW_RX.search(subject))):
        return "interview"
    return None


def looks_like_invite(subject: str, snippet: str) -> bool:
    """Subject + preview alone read like an interview / assessment invite (worth opening even if no company matched)."""
    return classify(subject, snippet or "") in ("interview", "assessment")


INVITE_COMPANY_RXS = (re.compile(r"^(.+?) (?:has )?invited you to", re.I),
                      re.compile(r"\binterview (?:for .+? )?(?:at|with) (.+?)\s*[.!]?$", re.I),
                      re.compile(r"\b(?:at|with|from) ([A-Z][\w&.\- ]{1,40}?)\s*[.!]?$"))


def guess_company(subject: str) -> str:
    """Best-effort company name from an invite subject ('Acme Inc. invited you to interview ...' -> 'Acme Inc.')."""
    for rx in INVITE_COMPANY_RXS:
        m = rx.search(subject or "")
        if m and 2 <= len(m.group(1).strip()) <= 60:
            return m.group(1).strip().rstrip(",")
    return "Unknown company"


def untracked_invites(days: int = 14, include_ignored: bool = False) -> list[dict]:
    """Interview / assessment emails that no tracked application matched, for the dashboard (newest first).
    'Remove'd ones are hidden for good; 'Keep'-ed ones stay listed (marked kept) even after the `days` window.
    Ones matching an ignore rule (sender / company) are left out unless `include_ignored`; each item's
    'ignored' is then the matching rule (or None)."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with db.connect() as c:
        rules = ignore_rules(c)
        rows = c.execute("SELECT e.msg_key, e.outcome, e.subject, e.mail_date, s.sender, r.decision "
                         "FROM email_outcomes e LEFT JOIN invite_reviews r ON r.msg_key = e.msg_key "
                         "LEFT JOIN email_senders s ON s.msg_key = e.msg_key "
                         "WHERE e.job_ids='[]' AND e.outcome IN ('interview','assessment') "
                         "AND COALESCE(r.decision, '') != 'removed' AND (e.processed_at > ? OR r.decision = 'kept') "
                         "ORDER BY e.processed_at DESC", (since,)).fetchall()
    out = []
    own = own_addresses()
    for k, o, subj, d, snd, dec in rows:
        if self_or_digest(snd or "", subj or "", own):
            continue                    # your own digest / status / note-to-self mail is never an invite from others
        item = {"key": k, "outcome": o, "subject": subj or "", "when": d or "", "company": guess_company(subj or ""),
                "sender": snd or "", "sender_addr": sender_address(snd or ""), "kept": dec == "kept",
                "email_url": gmail_link(k)}
        item["ignored"] = ignored_by(item, rules)
        if include_ignored or not item["ignored"]:
            out.append(item)
    return out


# --- your own mail: never an interview / assessment from someone else -----------------------------------------------
def own_addresses() -> set[str]:
    """Your addresses: profile.json personal.email plus the digest recipient (data/digest.json "to"). Lowercase."""
    out: set[str] = set()
    try:
        from config import PROFILE_PATH
        out.add(str(json.loads(PROFILE_PATH.read_text())["personal"]["email"]).strip().lower())
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        import digest
        to = (digest.load_config().get("to") or "").strip().lower()
        if to:
            out.add(to)
    except Exception:
        pass
    return {a for a in out if "@" in a}


def self_or_digest(sender: str, subject: str, own: set[str] | None = None) -> str | None:
    """Why this thread is your own mail (Hiko's digest / status emails, notes to yourself), or None. Such threads are
    never matched to applications and never listed as an interview or assessment."""
    import digest
    subj = re.sub(r"^\s*((re|fwd?|fw)\s*:\s*)+", "", subject or "", flags=re.I).strip()
    if digest.DIGEST_SUBJECT_RX.match(subj):
        return "Hiko digest / status email"
    snd = (sender or "").strip()
    if re.match(r"^me\b", snd, re.I):                   # Gmail labels your own messages "me"
        return "sent by you"
    addr = sender_address(snd)
    if addr and addr in (own_addresses() if own is None else own):
        return "sent from your own address"
    return None


GMAIL_THREAD_RX = re.compile(r"[0-9a-f]{12,20}")       # Gmail's legacy thread id (data-legacy-thread-id)


def gmail_link(msg_key: str, account: str | None = None) -> str | None:
    """Direct Gmail link to the thread behind an email_outcomes row, or None when the row has no real thread id (older
    'sender|subject|date' keys) or the mailbox address is unknown: never a guessed link. The address goes in the URL
    (/mail/u/<address>/) so it opens the right account even when several are signed in."""
    tid = (msg_key or "").split("|", 1)[0]
    if not GMAIL_THREAD_RX.fullmatch(tid):
        return None
    if account is None:
        try:
            from config import PROFILE_PATH
            account = str(json.loads(PROFILE_PATH.read_text())["personal"]["email"]).strip()
        except (OSError, ValueError, KeyError, TypeError):
            account = ""
    if "@" not in (account or ""):
        return None
    return f"https://mail.google.com/mail/u/{quote(account, safe='@')}/#all/{tid}"


def outcome_email_links(job_ids: list[int], account: str | None = None) -> dict[int, dict[str, str]]:
    """{job_id: {outcome: Gmail link}} from the newest classified email that set each interview / assessment."""
    if not job_ids:
        return {}
    want = set(job_ids)
    out: dict[int, dict[str, str]] = {}
    with db.connect() as c:
        rows = c.execute("SELECT msg_key, job_ids, outcome FROM email_outcomes WHERE outcome IN ('interview','assessment') "
                         "AND job_ids NOT IN ('', '[]') ORDER BY processed_at").fetchall()
    for key, ids, outcome in rows:                     # oldest first: a newer email about the same job wins
        try:
            linked = set(json.loads(ids or "[]")) & want
        except ValueError:
            continue
        url = gmail_link(key, account) if linked else None
        for jid in linked:
            if url:
                out.setdefault(jid, {})[outcome] = url
    return out


# --- ignore rules for unlinked invites: only ever hide items from the "not linked" list / digest -------------------
def sender_address(sender: str) -> str:
    """'TheInterviews <noreply@theinterviews.ai>' / 'TheInterviews noreply@theinterviews.ai' -> 'noreply@theinterviews.ai'."""
    m = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", sender or "")
    return m.group(0).lower() if m else ""


def ignore_value(kind: str, value: str) -> str:
    """Normalized rule value ('' = unusable). Company rules drop legal suffixes so 'TheInterviews Inc.' == 'TheInterviews'."""
    v = re.sub(r"\s+", " ", value or "").strip().lower()
    if kind == "company":
        if v == "unknown company":
            return ""
        v = " ".join(w for w in _norm(v).split() if w not in LEGAL_SUFFIXES)
    return v[:120] if len(v) >= 3 else ""


def ignore_rules(c=None) -> list[dict]:
    if c is None:
        with db.connect() as c:
            return ignore_rules(c)
    return [{"id": i, "kind": k, "value": v} for i, k, v in
            c.execute("SELECT id, kind, value FROM invite_ignores ORDER BY id")]


def ignored_by(item: dict, rules: list[dict]) -> dict | None:
    """The first rule that hides this unlinked invite, if any. Sender rules match the sender's address (or name);
    company rules the guessed company, or the company named as a whole word in the subject."""
    subject = (item.get("subject") or "").lower()
    sender = (item.get("sender") or "").lower()
    company = ignore_value("company", item.get("company") or "")
    for r in rules:
        v = r["value"]
        if (r["kind"] == "sender" and sender and v in sender) or \
                (r["kind"] == "company" and (company == v or _term_in(v, _hay(subject)))):
            return r
    return None


def add_ignore_rule(kind: str, value: str) -> bool:
    """Ignore future and current unlinked invites like this. Never touches a job or a linked email. False if unusable."""
    if kind not in db.INVITE_IGNORE_KINDS:
        raise ValueError(f"bad ignore kind {kind}")
    v = ignore_value(kind, value)
    if not v:
        return False
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO invite_ignores (kind, value, created_at) VALUES (?,?,?)", (kind, v, db.now()))
    return True


def remove_ignore_rule(rule_id: int) -> bool:
    with db.connect() as c:
        return c.execute("DELETE FROM invite_ignores WHERE id=?", (rule_id,)).rowcount > 0


def review_invite(msg_key: str, decision: str) -> bool:
    """Keep / Remove an unlinked invite (dashboard buttons). Only touches invite_reviews — never a job's outcome.
    Returns False if `msg_key` is not an unlinked invite (nothing stored)."""
    if decision not in db.INVITE_DECISIONS:
        raise ValueError(f"bad decision {decision}")
    with db.connect() as c:
        hit = c.execute("SELECT 1 FROM email_outcomes WHERE msg_key=? AND job_ids='[]' "
                        "AND outcome IN ('interview','assessment')", (msg_key,)).fetchone()
        if not hit:
            return False
        c.execute("INSERT OR REPLACE INTO invite_reviews (msg_key, decision, decided_at) VALUES (?,?,?)",
                  (msg_key, decision, db.now()))
    return True


def removed_invite_keys() -> set[str]:
    with db.connect() as c:
        return {k for (k,) in c.execute("SELECT msg_key FROM invite_reviews WHERE decision='removed'")}


# --- matching mail -> applied jobs ----------------------------------------------------------------------------
def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def company_terms(company: str) -> list[str]:
    """'Genuine Parts Company' -> ['genuine parts']; 'KLA' -> ['kla']. Used as whole-word matches."""
    raw = re.sub(r"\(.*?\)", "", company or "")
    raw = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", raw)
    n = _norm(raw)
    all_words = n.split()
    words = [w for w in all_words if w not in STOP_WORDS]
    terms = []
    if len(words) > 1 or len(all_words) == 1:
        terms.append(" ".join(words))       # 'Copart Technology' -> 'copart' (stop words removed)
    full = [w for w in all_words if w not in LEGAL_SUFFIXES]
    if len(full) > 1:
        terms.extend((" ".join(full), "".join(full)))
    return [t for t in dict.fromkeys(terms) if len(t) >= 3]


def company_alias(company: str) -> str | None:
    """A first-word alias for a multiword company; callers use it only when unique among tracked companies."""
    raw = re.sub(r"\(.*?\)", "", company or "")
    raw = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", raw)
    all_words = _norm(raw).split()
    identity = [w for w in all_words if w not in LEGAL_SUFFIXES]
    words = [w for w in identity if w not in STOP_WORDS]
    multiword = len(words) > 1 or (bool(words) and words[0] == identity[0] and len(identity) > 1) or \
        (len(identity) == 1 and len(all_words) > 1)
    return words[0] if multiword and len(words[0]) >= 4 else None


def _company_alias_owners(companies: set[str]) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for company in companies:
        terms = company_terms(company)
        alias = company_alias(company)
        if alias:
            terms.append(alias)
        for term in terms:
            if " " not in term:
                owners.setdefault(term, set()).add(company)
    return owners


def _hay(text: str) -> str:
    """Normalized text padded with spaces, plus every 2-3 word run written without spaces, so a one-word company
    name ('AcmeLabs') also matches 'Acme Labs' (only used for names of 6+ letters, see match_jobs)."""
    words = _norm(text).split()
    joined = ["".join(words[i:i + k]) for k in (2, 3) for i in range(len(words) - k + 1)]
    return " " + " ".join(words) + " | " + " ".join(joined) + " "


def _term_in(term: str, hay: str) -> bool:
    main, _, joined = hay.partition(" | ")
    return f" {term} " in main + " " or (len(term) >= 6 and " " not in term and f" {term} " in " " + joined)


def applied_jobs() -> list[dict]:
    with db.connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, company, title, applied_at, updated_at, outcome, outcome_note, outcome_updated_at FROM jobs "
            "WHERE status IN ('APPLIED','MANUALLY_APPLIED')")]


def _title_words(title: str) -> set[str]:
    junk = {"intern", "internship", "summer", "fall", "spring", "winter", "2026", "2027", "2028", "and", "the", "of", "for",
            "in", "to", "a", "co", "op", "student", "program", "us", "usa", "remote", "hybrid", "onsite"}
    return {w for w in _norm(title).split() if w not in junk and len(w) > 1}


def match_jobs(sender: str, subject: str, body: str, jobs: list[dict]) -> tuple[list[dict], bool]:
    """Jobs this email is about, and whether the role itself was identified (vs. company only)."""
    hay = _hay(f"{sender} {subject} {body[:4000]}")
    by_co: dict[str, list[dict]] = {}
    matched_terms: dict[str, set[str]] = {}
    for j in jobs:
        for t in company_terms(j["company"]):
            if _term_in(t, hay):
                by_co.setdefault(j["company"], []).append(j)
                matched_terms.setdefault(j["company"], set()).add(t)
                break
    alias_owners = _company_alias_owners({j["company"] for j in jobs if j.get("company")})
    for company in list(by_co):
        strong = any(" " in term or len(alias_owners.get(term, {company})) == 1
                     for term in matched_terms[company])
        if not strong:
            del by_co[company]
    if not by_co:
        alias_hits = [(alias, next(iter(companies))) for alias, companies in alias_owners.items()
                      if len(companies) == 1 and _term_in(alias, hay)]
        if len(alias_hits) == 1:
            alias, company = alias_hits[0]
            candidates = [j for j in jobs if j["company"] == company]
            if _term_in(alias, _hay(sender)):
                words = set(_norm(f"{subject} {body[:4000]}").split())
                scored = sorted(
                    ((len(_title_words(j["title"]) & words) / max(1, len(_title_words(j["title"]))), j)
                     for j in candidates), key=lambda x: -x[0])
                if scored[0][0] >= 0.6 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
                    by_co[company] = [scored[0][1]]
    if not by_co:
        return [], False
    # several companies mentioned (e.g. a job-board digest): keep the one whose name is longest / in the sender
    if len(by_co) > 1:
        snd = _hay(sender)
        in_sender = [c for c in by_co if any(_term_in(t, snd) for t in company_terms(c))]
        keep = in_sender or [max(by_co, key=lambda c: max(len(t) for t in company_terms(c)))]
        by_co = {c: by_co[c] for c in keep[:1]}
    cands = next(iter(by_co.values()))
    if len(cands) == 1:
        return cands, True
    words = set(_norm(f"{subject} {body[:4000]}").split())
    scored = sorted(((len(_title_words(j["title"]) & words) / max(1, len(_title_words(j["title"]))), j) for j in cands),
                    key=lambda x: -x[0])
    if scored[0][0] >= 0.6 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return [scored[0][1]], True
    return cands, False


def _parse_mail_date(s: str) -> datetime | None:
    s = (s or "").replace(" ", " ").replace("\xa0", " ").strip()
    for fmt in ("%a, %b %d, %Y, %I:%M %p", "%a, %b %d, %Y at %I:%M %p", "%b %d, %Y, %I:%M %p"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=db.LOCAL_TZ)
        except ValueError:
            continue
    return None


def _applied_dt(j: dict) -> datetime | None:
    ts = j.get("applied_at") or j.get("updated_at")
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


# --- Gmail (headless, same profile) ---------------------------------------------------------------------------
ROWS_JS = """() => [...document.querySelectorAll('div[role=main] tr.zA')].filter(r => r.offsetParent).map(r => {
  const q = s => r.querySelector(s);
  const snd = q('span.yP[email], span.zF[email], span[email]');
  const tid = q('[data-legacy-thread-id]') || q('[data-thread-id]');
  return {key: tid ? (tid.getAttribute('data-legacy-thread-id') || tid.getAttribute('data-thread-id')) : '',
          sender: snd ? (snd.getAttribute('name') || '') + ' ' + (snd.getAttribute('email') || '') : '',
          subject: (q('span.bog') || {}).innerText || '',
          snippet: ((q('span.y2') || {}).innerText || '').replace(/^\\s*[-–]\\s*/, ''),
          date: (q('td.xW span[title]') || {title: ''}).title,
          unread: r.classList.contains('zE')};
})"""


async def _search(tab, query: str) -> list[dict]:
    await tab.goto(GMAIL_URL + "#search/" + quote(query, safe=""), wait_until="domcontentloaded")
    await tab.wait_for_timeout(2500)
    if "mail.google.com" not in tab.url or await tab.locator("input[type=email]:visible, input[type=password]:visible").count():
        raise Blocked(SESSION_EXPIRED)
    rows: list[dict] = []
    for _ in range(20):                       # results render a moment after the hash changes
        rows = await tab.evaluate(ROWS_JS)
        empty = await tab.locator("div[role=main] td.TC:visible").count()   # "No messages matched your search"
        if rows or empty:
            break
        await tab.wait_for_timeout(750)
    for r in rows:
        # thread id + date of its newest message: a reply in the same thread (receipt -> rejection) is re-read
        r["tid"] = r["key"]
        r["key"] = f"{r['key'] or r['sender'] + '|' + r['subject']}|{r['date']}"
    return rows


async def _read(tab, query: str, row: dict) -> str:
    """Open the thread, return the newest message's text, restore 'unread' if it was unread."""
    want = re.sub(r"\s+", " ", row["subject"]).strip()[:30].lower()

    async def opened() -> bool:
        """The thread view shows THIS email (not the previous one still on screen)."""
        try:
            await tab.wait_for_function(
                """w => [...document.querySelectorAll('h2.hP')].some(h => h.offsetParent &&
                       h.innerText.replace(/\\s+/g, ' ').trim().toLowerCase().startsWith(w))
                       && document.querySelector('div.a3s') !== null""", arg=want, timeout=12_000)
            await tab.wait_for_timeout(600)
            return True
        except Exception:
            return False

    ok = False
    if row["tid"]:
        await tab.goto(GMAIL_URL + "#search/" + quote(query, safe="") + "/" + row["tid"], wait_until="domcontentloaded")
        ok = await opened()
    if not ok:   # fallback: click the row in the result list
        await _search(tab, query)
        rr = tab.locator("div[role=main] tr.zA:visible", has_text=row["subject"][:40] or row["snippet"][:40])
        if not await rr.count():
            return row["snippet"]
        await rr.first.click()
        if not await opened():
            return row["snippet"]
    # the newest message of the thread whose header is visible
    text = await tab.evaluate("""() => { const b = [...document.querySelectorAll('div.a3s')].filter(e => e.offsetParent);
                                         return b.length ? b[b.length - 1].innerText : ''; }""")
    text = text or row["snippet"]
    if row.get("unread"):
        btn = tab.locator("div[role=button][aria-label='Mark as unread']:visible, div[data-tooltip='Mark as unread']:visible")
        try:
            if await btn.count():
                await btn.first.click()
            else:
                await tab.keyboard.press("Shift+U")
            await tab.wait_for_timeout(800)
        except Exception:
            pass
    return text


def build_queries(jobs: list[dict], days: int) -> list[str]:
    companies = {j["company"] for j in jobs if j.get("company")}
    aliases = _company_alias_owners(companies)
    terms = {t for j in jobs for t in company_terms(j["company"])}
    terms.update(alias for alias, matches in aliases.items() if len(matches) == 1)
    terms = sorted(terms)
    base = f"newer_than:{days}d -from:me -in:sent -in:spam -in:trash"  # (-in:chats makes Gmail return nothing)
    qs = [f"{base} {{{' '.join('from:' + d for d in ATS_DOMAINS)}}}"]
    for i in range(0, len(terms), 10):
        chunk = " ".join(f'"{t}"' for t in terms[i:i + 10])
        qs.append(f"{base} {{{chunk}}} {{application applying applied candidate interview assessment position role internship intern \"next steps\" availability schedule}}")
    return qs


def _note(outcome: str, subject: str, date: str, snippet: str, role_known: bool, n_roles: int, company: str) -> str:
    snip = re.sub(r"\s+", " ", snippet).strip()[:220]
    s = f"{subject.strip()[:140]} · {date} — {snip}"
    if not role_known and n_roles > 1:
        s += f" (email didn't name the role — one of your {n_roles} {company} applications)"
    return s


def apply_outcome(job: dict, outcome: str, note: str, role_known: bool, mail_dt: datetime | None, dry: bool, log) -> bool:
    cur = job.get("outcome") or "waiting"
    if not role_known and RANK[outcome] <= RANK[cur]:
        return False      # company-level email: only ever upgrade, never touch a role that already moved
    if role_known and cur == "interview" and outcome != "interview" and outcome != "rejected":
        return False
    if cur == outcome:
        return False
    if job.get("outcome_updated_at") and mail_dt:
        try:
            prev = datetime.fromisoformat(job["outcome_updated_at"])
            prev = prev if prev.tzinfo else prev.replace(tzinfo=timezone.utc)
            if (job.get("outcome_note") or "").startswith("set by you") and prev > mail_dt:
                return False   # your manual setting is newer than this email
        except ValueError:
            pass
    log(f"[mail] #{job['id']} {job['company']} – {job['title'][:50]}: {cur} -> {outcome.upper()}")
    if not dry:
        with db.connect() as c:
            c.execute("UPDATE jobs SET outcome=?, outcome_note=?, outcome_updated_at=? WHERE id=?",
                      (outcome, note, db.now(), job["id"]))
    job["outcome"] = outcome
    return True


async def sync(ctx, days: int = 3, dry: bool = False, log=print) -> dict:
    db.init_db()
    jobs = applied_jobs()
    stats = {"emails": 0, "changed": 0, "receipts": 0, "unmatched": 0, "untracked": 0, "self": 0}
    if not jobs:
        log("[mail] no submitted applications to track")
        return stats
    with db.connect() as c:
        # threads skipped earlier as unrelated whose subject reads like an invite are looked at again (one time)
        done = {k for k, ids, o, subj in c.execute("SELECT msg_key, job_ids, outcome, subject FROM email_outcomes")
                if not (o == "ignored" and ids in (None, "", "[]") and looks_like_invite(subj or "", ""))}
    tab = await ctx.new_page()
    try:
        seen: dict[str, tuple[str, dict]] = {}
        for q in build_queries(jobs, days):
            for r in await _search(tab, q):
                if r["key"] not in done and r["key"] not in seen:
                    seen[r["key"]] = (q, r)
        log(f"[mail] {len(seen)} new email thread(s) from the last {days} days to check against {len(jobs)} applications")
        # oldest first, so the newest email about a job wins
        items = sorted(seen.values(), key=lambda qr: _parse_mail_date(qr[1]["date"]) or datetime.max.replace(tzinfo=db.LOCAL_TZ))
        own = own_addresses()
        for q, r in items:
            why = self_or_digest(r["sender"], r["subject"], own)
            if why:        # Gmail's -from:me misses mail you send yourself (the digest): never matched to a job or listed
                stats["self"] += 1
                _remember(r, [], "ignored", dry)
                continue
            head = f"{r['sender']} {r['subject']} {r['snippet']}"
            pre, _ = match_jobs(r["sender"], r["subject"], r["snippet"], jobs)
            ats_mail = any(d.split(".")[0] in r["sender"].lower() for d in ATS_DOMAINS)
            if not pre and not ats_mail and not looks_like_invite(r["subject"], r["snippet"]):
                stats["unmatched"] += 1
                _remember(r, [], "ignored", dry)
                continue
            body = await _read(tab, q, r)
            stats["emails"] += 1
            hits, role_known = match_jobs(r["sender"], r["subject"], body, jobs)
            mail_dt = _parse_mail_date(r["date"])
            hits = [j for j in hits if not mail_dt or not _applied_dt(j) or mail_dt >= _applied_dt(j) - timedelta(hours=12)]
            outcome = classify(r["subject"], body)
            if not hits and outcome in ("interview", "assessment"):
                # an invite for something no tracked application matches (applied elsewhere / company name differs):
                # never dropped — recorded without a job and shown on the dashboard + in the digest
                stats["untracked"] += 1
                rule = ignored_by({"subject": r["subject"], "sender": r["sender"], "company": guess_company(r["subject"])},
                                  ignore_rules())
                why = f" (hidden: you ignore {rule['kind']} “{rule['value']}”)" if rule else ""
                log(f"[mail] {outcome} email not linked to a tracked application: “{r['subject'][:90]}”{why}")
                _remember(r, [], outcome, dry)
                continue
            if not hits:
                outcome = None
                stats["unmatched"] += 1
            elif outcome is None:
                stats["receipts"] += 1
                log(f"[mail] keep waiting: “{r['subject'][:70]}” ({hits[0]['company']}) — receipt / no status change")
            elif len(hits) > 1 and not role_known:
                stats["untracked"] += 1
                log(f"[mail] {outcome} email matched {hits[0]['company']} but not a specific role — no application status changed")
                _remember(r, [], outcome, dry)
                continue
            else:
                note = _note(outcome, r["subject"], r["date"], r["snippet"] or body[:220], role_known, len(hits), hits[0]["company"])
                for j in hits:
                    stats["changed"] += apply_outcome(j, outcome, note, role_known, mail_dt, dry, log)
            _remember(r, hits, outcome or "ignored", dry)
    finally:
        await tab.close()
    log(f"[mail] done: {stats['emails']} opened, {stats['changed']} status change(s), {stats['receipts']} receipts kept "
        f"as waiting, {stats['untracked']} invite(s) not linked to an application, {stats['unmatched']} unrelated, "
        f"{stats['self']} of your own (digest / sent by you) skipped")
    return stats


def _remember(r: dict, hits: list[dict], outcome: str, dry: bool):
    if dry:
        return
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO email_outcomes VALUES (?,?,?,?,?,?)",
                  (r["key"], json.dumps([j["id"] for j in hits]), outcome, r["subject"][:200], r["date"], db.now()))
        if (r.get("sender") or "").strip():
            c.execute("INSERT OR REPLACE INTO email_senders (msg_key, sender) VALUES (?,?)",
                      (r["key"], r["sender"].strip()[:200]))


async def sync_standalone(days: int | None = None, dry: bool = False, log=print, pw=None, trigger: str = "after-run",
                          wait: float = 0) -> dict:
    """One recorded email check in the dedicated email-check profile (never the shared application profile)."""
    import mail_check
    return await mail_check.run_check(trigger, days=days, dry=dry, log=log, wait=wait, pw=pw)


def first_run_days(default: int = 3) -> int:
    """14 days the very first time (backfill), then the routine window."""
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) FROM email_outcomes").fetchone()[0]
    return 14 if n == 0 else default


def print_status():
    import mail_check
    rows = mail_check.recent_checks(5)
    print("email-check profile:", "signed in" if mail_check.mail_profile_ready() else
          "not signed in yet (signs in automatically when the application browser is idle, or use --login)")
    print("check running now:", "yes" if mail_check.check_running() else "no")
    if not rows:
        print("no email checks recorded yet")
    for r in rows:
        when = datetime.fromisoformat(r["started_at"]).astimezone(db.LOCAL_TZ)
        counts = f"{r['emails']} read, {r['changed']} change(s)" if r["status"] == "ok" else (r["note"] or "")
        print(f"  {when:%a %b %-d %-I:%M %p}  {r['trigger']:<9} {r['status']:<11} {counts}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, help="look back this many days (default: covers the gap since the last check)")
    ap.add_argument("--dry", action="store_true", help="print what would change, write nothing")
    ap.add_argument("--trigger", default="cli", help=argparse.SUPPRESS)      # dashboard passes 'dashboard'
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--status", action="store_true", help="show recent checks")
    g.add_argument("--login", action="store_true", help="sign the email-check profile in to Gmail (visible window)")
    a = ap.parse_args()
    import mail_check
    mail_check.init()
    if a.status:
        print_status()
        sys.exit(0)
    try:
        if a.login:
            asyncio.run(mail_check.login())
        else:
            asyncio.run(sync_standalone(a.days, dry=a.dry, trigger=a.trigger))
    except mail_check.MailCheckBusy as e:
        print(f"[mail] {e} — results will show when it finishes")
        sys.exit(3)
    except Blocked as e:
        print(f"[mail] stopped: {e}")
        sys.exit(2)

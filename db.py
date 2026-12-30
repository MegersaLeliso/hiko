"""SQLite storage for jobs. Single table, status-driven pipeline."""
import sqlite3
from contextlib import contextmanager
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from config import DB_PATH

# Status lifecycle:
#   NEW -> (prefilter) -> FILTERED_OUT | NEW
#   NEW -> (resolve)   -> RESOLVED | NEEDS_YOU | DUPLICATE
#   RESOLVED -> (filter) -> ELIGIBLE | FILTERED_OUT | NEEDS_YOU
#   ELIGIBLE -> (apply) -> DRY_RUN_READY | APPLIED | NEEDS_YOU
#   NEEDS_YOU -> (dashboard button) -> MANUALLY_APPLIED
STATUSES = (
    "NEW", "RESOLVED", "ELIGIBLE", "FILTERED_OUT", "DUPLICATE",
    "DRY_RUN_READY", "APPLIED", "NEEDS_YOU", "MANUALLY_APPLIED", "DISMISSED",
)
LOCAL_TZ = ZoneInfo("America/New_York")


def to_local(ts: str | None, fmt: str = "%b %d, %I:%M %p") -> str:
    """UTC ISO timestamp from the DB -> 'Nov 27, 09:14 PM' in New York time."""
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ).strftime(fmt) + (" EST" if dt.astimezone(LOCAL_TZ).dst().seconds == 0 else " EDT")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_url      TEXT NOT NULL UNIQUE,   -- jobright.ai link from intern-list (dedupe key)
    category        TEXT,
    company         TEXT,
    title           TEXT,
    location        TEXT,
    work_model      TEXT,
    posted_date     TEXT,
    salary          TEXT,
    graduate_time   TEXT,                   -- intern-list hint only, not used to reject
    qualifications  TEXT,
    apply_url       TEXT,                   -- resolved employer / ATS URL
    ats             TEXT,
    status          TEXT NOT NULL DEFAULT 'NEW',
    filter_reason   TEXT,
    blocker_reason  TEXT,
    jd_text         TEXT,
    run_log         TEXT,                   -- what the applier did / would do
    applied_at      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_apply_url ON jobs(apply_url);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# What happened after an application was submitted (email_tracker.py reads Gmail; you can also set it by hand)
OUTCOMES = ("waiting", "assessment", "interview", "rejected")
OUTCOME_COLUMNS = {"outcome": "TEXT DEFAULT 'waiting'", "outcome_note": "TEXT", "outcome_updated_at": "TEXT"}
# tailored résumés (tailor.py / resume_render.py): latest file + role tags per job; resume_mode 'master' = never tailor this job
RESUME_COLUMNS = {"resume_path": "TEXT", "role_tags": "TEXT", "resume_mode": "TEXT DEFAULT 'auto'"}
# discovery source attribution (intern_list | simplify_summer2027); rank_score orders Simplify jobs for JD reading
SOURCE_COLUMNS = {"source": "TEXT DEFAULT 'intern_list'", "source_ref": "TEXT", "source_meta": "TEXT", "rank_score": "REAL"}
SOURCE_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_runs (          -- one row per fetch of an external listing source
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    fetch       TEXT,                             -- fetched | not_modified | cache | error
    etag        TEXT,
    listings    INTEGER, candidates INTEGER, inserted INTEGER, prefiltered INTEGER, duplicates INTEGER,
    note        TEXT
);
"""
RESUME_SCHEMA = """
CREATE TABLE IF NOT EXISTS resume_versions (     -- one row per generated (or failed) tailored résumé
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    mode             TEXT,                        -- shadow | on | manual
    ok               INTEGER NOT NULL,            -- 1 = built and verified
    pdf_path         TEXT,
    docx_path        TEXT,
    sha256           TEXT,
    role_tags        TEXT,                        -- JSON list
    matched_skills   TEXT,                        -- JSON list
    selected         TEXT,                        -- JSON: project/experience/leadership ids in order, coursework, trims
    missing_required TEXT,                        -- JSON list
    missing_preferred TEXT,                       -- JSON list
    escalate         TEXT,                        -- Needs Me reason from the plan ('' = none)
    verify_notes     TEXT,
    uploaded         INTEGER DEFAULT 0,           -- 1 = this file was attached in an application
    upload_verified  INTEGER,                     -- 1 = the site showed this exact file / parsed our name+email
    upload_note      TEXT
);
CREATE INDEX IF NOT EXISTS idx_resume_versions_job ON resume_versions(job_id);
"""
EMAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS email_outcomes (      -- one row per Gmail thread already classified (never re-read)
    msg_key      TEXT PRIMARY KEY,
    job_ids      TEXT,
    outcome      TEXT,                            -- waiting | assessment | interview | rejected | ignored
    subject      TEXT,
    mail_date    TEXT,
    processed_at TEXT NOT NULL
);
"""
AI_ANSWER_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_answer_cache (      -- AI profile-answer helper: one validated result per question + profile
    cache_key   TEXT PRIMARY KEY,                 -- sha256(normalized question, field kind, options, profile-facts digest[, job])
    question    TEXT NOT NULL,
    result      TEXT NOT NULL,                    -- JSON: answer, confidence, grounded_in_profile, needs_human, facts_used, reason
    model       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""

INVITE_REVIEW_SCHEMA = """
CREATE TABLE IF NOT EXISTS invite_reviews (      -- your Keep / Remove choice for an invite email not linked to an application
    msg_key    TEXT PRIMARY KEY,                  -- email_outcomes.msg_key (kept separate: email checks rewrite that table)
    decision   TEXT NOT NULL,                     -- kept | removed
    decided_at TEXT NOT NULL
);
"""
INVITE_DECISIONS = ("kept", "removed")
INVITE_IGNORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS invite_ignores (      -- your "ignore invites like this" rules (unlinked invites only)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,                     -- sender | company
    value      TEXT NOT NULL,                     -- lowercase; company rules without legal suffixes ('theinterviews')
    created_at TEXT NOT NULL,
    UNIQUE (kind, value)
);
CREATE TABLE IF NOT EXISTS email_senders (       -- sender of a classified thread (email_outcomes has a fixed column list)
    msg_key TEXT PRIMARY KEY,
    sender  TEXT NOT NULL
);
"""
INVITE_IGNORE_KINDS = ("sender", "company")
DIGEST_SCHEMA = """
CREATE TABLE IF NOT EXISTS digest_runs (         -- one row per local day: claimed before sending, so it goes out once
    day        TEXT PRIMARY KEY,                  -- YYYY-MM-DD (New York)
    status     TEXT NOT NULL,                     -- sending | sent | failed
    claimed_at TEXT NOT NULL,
    sent_at    TEXT,
    subject    TEXT,
    method     TEXT,
    note       TEXT,
    pid        INTEGER,                           -- process holding a 'sending' claim (dead pid = crashed / rebooted)
    collected_at TEXT                             -- when the sent digest's data was gathered ("new since" cutoff)
);
CREATE TABLE IF NOT EXISTS digest_reported (     -- (job, outcome) pairs already announced as new in a digest
    job_id      INTEGER NOT NULL,
    outcome     TEXT NOT NULL,
    reported_at TEXT NOT NULL,
    PRIMARY KEY (job_id, outcome)
);
"""

HANDOFF_SCHEMA = """
CREATE TABLE IF NOT EXISTS handoffs (            -- "Solve it now": you clear a CAPTCHA / sign-in, the applier resumes (handoff.py)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     INTEGER NOT NULL,
    state      TEXT NOT NULL,                     -- starting | waiting | solved | resuming | done | timed_out | cancelled | failed
    detail     TEXT,
    pid        INTEGER,                           -- the applier process (dead pid = crashed)
    submitted  INTEGER DEFAULT 0,                 -- 1 = Submit was about to be clicked: never retried on its own
    deadline   TEXT,                              -- waiting: until when
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_handoffs_active ON handoffs((1)) WHERE state IN ('starting','waiting','solved','resuming');
"""


VISA_ANSWERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS visa_answers (        -- work-authorization questions per job and YOUR answers (visa_queue.py)
  job_id INTEGER NOT NULL, qkey TEXT NOT NULL, label TEXT NOT NULL, what TEXT, kind TEXT, options TEXT,
  answer TEXT, seen_at TEXT, answered_at TEXT,
  copied_from INTEGER,                           -- job you gave this answer on, when you copied it here (NULL = given on this job)
  PRIMARY KEY (job_id, qkey)
);
"""


QUESTION_ANSWERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS question_answers (    -- other required questions per job and YOUR answers (question_queue.py)
  job_id INTEGER NOT NULL, qkey TEXT NOT NULL, label TEXT NOT NULL, kind TEXT, options TEXT, section TEXT,
  answer TEXT, seen_at TEXT, answered_at TEXT, PRIMARY KEY (job_id, qkey)
);
CREATE TABLE IF NOT EXISTS question_reuse (      -- answers you chose to reuse: same text + kind of field + option set
  id INTEGER PRIMARY KEY AUTOINCREMENT, qkey TEXT NOT NULL, family TEXT NOT NULL, optkey TEXT NOT NULL, label TEXT NOT NULL,
  kind TEXT, options TEXT, answer TEXT NOT NULL, saved_at TEXT NOT NULL, UNIQUE (qkey, family, optkey)
);
"""


def init_db():
    with connect() as c:
        c.executescript(SCHEMA)
        c.executescript(EMAIL_SCHEMA)
        c.executescript(INVITE_REVIEW_SCHEMA)
        c.executescript(INVITE_IGNORE_SCHEMA)
        c.executescript(AI_ANSWER_SCHEMA)
        c.executescript(VISA_ANSWERS_SCHEMA)
        c.executescript(QUESTION_ANSWERS_SCHEMA)
        c.executescript(DIGEST_SCHEMA)
        c.executescript(HANDOFF_SCHEMA)
        c.executescript(RESUME_SCHEMA)
        c.executescript(SOURCE_RUNS_SCHEMA)
        have_d = {r[1] for r in c.execute("PRAGMA table_info(digest_runs)")}
        for col, decl in (("pid", "INTEGER"), ("collected_at", "TEXT")):
            if col not in have_d:
                c.execute(f"ALTER TABLE digest_runs ADD COLUMN {col} {decl}")
        if "copied_from" not in {r[1] for r in c.execute("PRAGMA table_info(visa_answers)")}:
            c.execute("ALTER TABLE visa_answers ADD COLUMN copied_from INTEGER")
        have = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        for col, decl in {**OUTCOME_COLUMNS, **RESUME_COLUMNS, **SOURCE_COLUMNS}.items():
            if col not in have:
                c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
        c.execute("UPDATE jobs SET outcome='waiting' WHERE outcome IS NULL OR outcome NOT IN "
                  f"({','.join('?' * len(OUTCOMES))})", OUTCOMES)


def update_job(job_id: int, **fields):
    if "status" in fields and fields["status"] not in STATUSES:
        raise ValueError(f"bad status {fields['status']}")
    if "outcome" in fields and fields["outcome"] not in OUTCOMES:
        raise ValueError(f"bad outcome {fields['outcome']}")
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))


def jobs_with_status(status: str, limit: int | None = None):
    sql = "SELECT * FROM jobs WHERE status = ? ORDER BY posted_date DESC, id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with connect() as c:
        return [dict(r) for r in c.execute(sql, (status,))]


def live_applied_today() -> int:
    """Live submissions since local (New York) midnight."""
    today = datetime.now(LOCAL_TZ).date()
    with connect() as c:
        rows = c.execute("SELECT applied_at FROM jobs WHERE status='APPLIED' AND applied_at IS NOT NULL").fetchall()
    n = 0
    for (ts,) in rows:
        try:
            dt = datetime.fromisoformat(ts)
            dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            n += dt.astimezone(LOCAL_TZ).date() == today
        except ValueError:
            continue
    return n


_SEASON_RX = re.compile(r"\b(summer|fall|spring|winter)\b|\b20\d\d\b|\b(start|onsite|on-site|remote|hybrid)\b|"
                        r"\bjob details\b.*$|[-–—,:/|()]", re.I)


def role_key(company: str, title: str) -> str:
    """Company + normalized role title: 'Bandwidth Inc. – Software Engineer Intern - Summer 2027' ->
    'bandwidth|software engineer intern'. Used to stop applying to the same role twice."""
    co = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company)\b\.?", "", (company or "").lower())
    co = re.sub(r"[^a-z0-9]+", " ", co).strip()
    t = _SEASON_RX.sub(" ", (title or "").lower())
    t = re.sub(r"\binternship\b", "intern", t)
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return f"{co}|{t}"


SUBMITTED_RX = re.compile(r"do NOT resubmit|No confirmation after Submit|security code", re.I)


def already_applied_twin(job: dict) -> dict | None:
    """Another row for the same company + role that was submitted (or is mid-submission)."""
    key = role_key(job["company"], job["title"])
    with connect() as c:
        rows = c.execute("SELECT id, company, title, status, blocker_reason FROM jobs WHERE id != ? AND company = ? "
                         "AND status IN ('APPLIED','MANUALLY_APPLIED','NEEDS_YOU')", (job["id"], job["company"])).fetchall()
    for r in rows:
        r = dict(r)
        if role_key(r["company"], r["title"]) != key:
            continue
        if r["status"] != "NEEDS_YOU" or SUBMITTED_RX.search(r["blocker_reason"] or ""):
            return r
    return None

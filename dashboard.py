"""Local dashboard:  python dashboard.py  ->  http://127.0.0.1:8000

    python dashboard.py --install | --uninstall | --status   # LaunchAgent: start at login, restart if it dies
"""
import json
import re
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

import db
import handoff
import mail_check
import question_queue
import visa_queue
from answers import claims_unrestricted_work_auth
from applier import MAYBE_SUBMITTED_RX, approve_site, approved_sites, rerun_skip
from ats.accounts import ACCOUNT_EXISTS_REASON, NOT_SIGN_IN_RX
from ats.wizard import site_key
from exclusions import job_excluded
from config import (DAILY_LIVE_CAP, DASHBOARD_HOST, DASHBOARD_PORT, DATA_DIR, LOG_DIR, MAX_APPLY_PER_RUN, ROOT,
                    SCREENSHOT_DIR, SOURCE_LABELS)

app = FastAPI()
templates = Jinja2Templates(directory=str(ROOT / "templates"))
templates.env.filters["local"] = db.to_local
app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")

# ---------------- presentation-only helpers (read-only; no behavior or data changes)
BLOCKER_KINDS = [   # triage groups; first match wins (the ORDER of this list is the matching precedence)
    # visa / work-auth first so it is never hidden inside "questions" or "AI helper"
    ("visa", "Visa / Auth", re.compile(
        r"visa|sponsor|(?-i:\bOPT\b)(?![- ]?(out\b|in\b(?! the)))|\bCPT\b|(optional|curricular) practical training|"      # OPT, not "opt out"
        r"work[- ]authori|citizenship|U\.?S\. person|export[- ]control|export administration|"
        r"(authori[sz]ed|eligible|entitled|permitted|allowed) to (legally )?work|(legally|lawfully) work|right to (live and )?work", re.I)),
    # a submit that may or may not have gone through: never blindly retried (see applier.RERUN_SKIP)
    ("unconfirmed", "Submit unconfirmed", re.compile(r"no confirmation after submit|not confirmed|do not (blindly )?resubmit", re.I)),
    ("closed", "Closed posting", re.compile(r"posting (appears )?closed|no longer (accepting|available)|"
                                           r"opportunity is currently not available|position (has been )?filled", re.I)),
    # the question itself is fine; the AI helper (Gemini / Claude) errored: often fixed by a Retry once the API works
    ("ai", "AI helper failed", re.compile(r"\b(Gemini|Claude|Anthropic)Error\b|AI helper (unavailable|error|returned malformed)", re.I)),
    # before "access": a timed-out locator's call log quotes the sign-in button regex
    ("timeout", "Page timeout / error", re.compile(r"TimeoutError|Timeout \d+ ?ms|timed out|net::ERR_|^Applier error:", re.I)),
    # not a login or CAPTCHA problem, although the sign-in step reported it (older reasons say "Could not sign in" for these too)
    ("account", "Account exists", ACCOUNT_EXISTS_REASON),
    ("resume", "Résumé fit / upload", re.compile(r"^(Could not sign in|Application form on)\b.*(drag and drop|browse your files|drop (your )?files?|"
                                                 r"upload (a|your) (file|resume|résumé|cv))", re.I | re.S)),
    ("stall", "Step / Submit stalled", re.compile(r"^Application form on \S+ was not accepted|^Could not sign in\b.*(" + NOT_SIGN_IN_RX.pattern + ")",
                                                 re.I | re.S)),
    ("access", "Sign-in / CAPTCHA", re.compile(r"captcha|bot-check|robot|sign[- ]?in|log ?in|create an account|portal account|"
                                              r"password|\bMFA\b|multi-factor|security code|verification (code|email)", re.I)),
    ("stall", "Step / Submit stalled", re.compile(r"no Next or Submit|locate the (Submit|Next)|gave up after \d+ form pages|"
                                                 r"form never appeared|no application form found|visible browser|"
                                                 r"no application form fields|button stayed disabled|"
                                                 r"would not keep|no matching option", re.I)),
    ("question", "Questions", re.compile(r"not covered by profile|question|required (GPA|portfolio|cover letter|middle)", re.I)),
    ("resume", "Résumé fit / upload", re.compile(r"résumé|resume", re.I)),
]
KIND_ORDER = ("visa", "unconfirmed", "question", "ai", "access", "account", "timeout", "stall", "resume", "closed", "other")  # chip order
KIND_LABELS = {k: label for k, label, _ in BLOCKER_KINDS} | {"other": "Other"}
RISK_KINDS = {"visa": "Visa / Auth — your answer needed", "unconfirmed": "Submit unconfirmed — check before resubmitting"}


def blocker_kind(reason: str | None) -> tuple[str, str]:
    for key, label, rx in BLOCKER_KINDS:
        if rx.search(reason or ""):
            return key, label
    return "other", "Other"          # LinkedIn / assessments / anything else


def kind_counts(jobs: list[dict]) -> list[tuple[str, str, int]]:
    """[(key, label, n)] for the Needs Me chips, in KIND_ORDER, empty groups left out; the n's sum to len(jobs)."""
    n: dict[str, int] = {}
    for j in jobs:
        k = blocker_kind(j.get("blocker_reason"))[0]
        n[k] = n.get(k, 0) + 1
    return [(k, KIND_LABELS[k], n[k]) for k in KIND_ORDER if n.get(k)]


_DEBUG_TAIL = re.compile(r"\s*(Call log:|=+ logs =+).*$|:\s*(checkboxes|inputs|buttons|fields|selects|options):.*$", re.I | re.S)
_TIMEOUT = re.compile(r"(?:Applier error:\s*)?TimeoutError:\s*([\w.]+):\s*Timeout (\d+)\s*ms exceeded\.?", re.I)


def blocker_headline(reason: str | None) -> str:
    """Short, readable version of a blocker for the row (the full text stays under "more"): drops Playwright call logs
    and form-scan dumps and rewrites raw timeouts. Presentation only: the stored blocker_reason is never changed."""
    out = []
    for part in (reason or "").split(" | "):
        part = _DEBUG_TAIL.sub("", part.strip()).strip()
        m = _TIMEOUT.search(part)
        if m:
            part = (f"Timed out after {int(m.group(2)) // 1000} s waiting for the page ({m.group(1)}) — "
                    "slow page or the button never appeared; Retry, or open it and apply manually")
        if len(part) > 240:
            part = part[:237].rstrip() + "…"
        if part:
            out.append(part)
    return " | ".join(out)


def blocker_html(reason: str | None) -> Markup:
    """Escape, split ' | '-joined reasons into lines, bold the quoted question/field."""
    parts = [p.strip() for p in (reason or "").split(" | ") if p.strip()]
    out = []
    for p in parts:
        t = str(escape(p))
        t = re.sub(r"“([^”]{1,400})”", r"<strong>“\1”</strong>", t)
        out.append(f"<li>{t}</li>")
    return Markup(f'<ul class="blk">{"".join(out)}</ul>') if out else Markup("")


templates.env.filters["blocker_kind"] = blocker_kind
templates.env.filters["blocker_html"] = blocker_html
templates.env.filters["blocker_headline"] = blocker_headline


def momentum() -> dict:
    """Today's progress, 7-day submissions, dry-run-ready count and tab counts for the dark top band."""
    today = datetime.now(db.LOCAL_TZ).date()
    days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    per_day = {d: 0 for d in days}
    with db.connect() as c:
        for (ts,) in c.execute("SELECT applied_at FROM jobs WHERE status='APPLIED' AND applied_at IS NOT NULL"):
            try:
                dt = datetime.fromisoformat(ts)
                dt = dt if dt.tzinfo else dt.replace(tzinfo=db.timezone.utc)
                d = dt.astimezone(db.LOCAL_TZ).date()
            except ValueError:
                continue
            if d in per_day:
                per_day[d] += 1
        st = dict(c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
    top = max(per_day.values()) or 1
    week = [{"label": d.strftime("%a")[:2], "date": d.isoformat(), "n": n, "pct": round(100 * n / top),
             "today": d == today} for d, n in per_day.items()]
    return {"week": week, "week_total": sum(per_day.values()), "ready": st.get("DRY_RUN_READY", 0),
            "tabs": {"needs": st.get("NEEDS_YOU", 0), "applied": st.get("APPLIED", 0) + st.get("MANUALLY_APPLIED", 0)}}
MODE_FILE = DATA_DIR / "dashboard_mode.json"
# Needs Me rows that "Re-run Applier" must never touch: possible duplicate submissions, LinkedIn, ineligible
LOG_FILE = LOG_DIR / "pipeline.log"
_proc: subprocess.Popen | None = None

TABS = {
    "needs": ("Needs Me", "status = 'NEEDS_YOU'", "posted_date DESC"),
    "applied": ("Auto-Applied", "status IN ('APPLIED','DRY_RUN_READY','MANUALLY_APPLIED')", "updated_at DESC"),
    "filtered": ("Filtered Out", "status = 'FILTERED_OUT'", "updated_at DESC"),
}


def get_mode() -> str:
    try:
        return "dry" if json.loads(MODE_FILE.read_text()).get("mode") == "dry" else "live"
    except Exception:
        return "live"   # default: real submissions (flip to Dry-Run to test a new site)


def _start(cmd: list[str], capture_stdout: bool = False, banner: str = "=== re-run applier on Needs Me ===",
           env: dict | None = None) -> bool:
    """pipeline.py writes its own log; applier.py prints, so its stdout becomes the log shown on the dashboard."""
    global _proc
    if running():
        return False
    LOG_DIR.mkdir(exist_ok=True)
    out = subprocess.DEVNULL
    if capture_stdout:
        LOG_FILE.write_text(banner + "\n")
        out = LOG_FILE.open("a")
    # own session / process group: launchd kills the dashboard job's whole process group when the dashboard stops or
    # restarts, which would otherwise kill a live run mid-application (email checks already start this way)
    _proc = subprocess.Popen([sys.executable, "-u", *cmd], cwd=str(ROOT), stdout=out,
                             stderr=open(LOG_DIR / "pipeline.stderr", "w"), env={**os.environ, **(env or {})},
                             start_new_session=True)
    return True


def running() -> bool:
    """True if ANY pipeline/applier/digest is running (also ones started from the terminal): they share one Chrome
    profile. Email checks use their own profile (mail_check.py), so they neither count here nor wait on this."""
    if _proc is not None and _proc.poll() is None:
        return True
    r = subprocess.run(["pgrep", "-f", mail_check.MAIN_PROFILE_PROCS], capture_output=True, text=True)
    return bool(r.stdout.strip())


def stats() -> dict:
    with db.connect() as c:
        rows = dict(c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
        have = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        src = dict(c.execute("SELECT COALESCE(source,'intern_list'), COUNT(*) FROM jobs GROUP BY 1").fetchall()) \
            if "source" in have else {"intern_list": sum(rows.values())}
        src_ok = dict(c.execute("SELECT COALESCE(source,'intern_list'), COUNT(*) FROM jobs WHERE status IN "
                                "('APPLIED','MANUALLY_APPLIED') GROUP BY 1").fetchall()) if "source" in have else {}
    return {
        "sources": {k: (v, src_ok.get(k, 0)) for k, v in src.items()},
        "total": sum(rows.values()),
        "filtered": rows.get("FILTERED_OUT", 0),
        "applied": rows.get("APPLIED", 0),
        "dry": rows.get("DRY_RUN_READY", 0),
        "manual": rows.get("MANUALLY_APPLIED", 0),
        "needs": rows.get("NEEDS_YOU", 0),
        "pending": rows.get("NEW", 0) + rows.get("RESOLVED", 0) + rows.get("ELIGIBLE", 0),
    }


# ---------------- auto-run: scout intern-list.com + apply every N hours while the dashboard is up
AUTORUN_FILE = DATA_DIR / "autorun.json"
AUTORUN_DEFAULT = {"enabled": False, "interval_hours": 3, "defer_ats": ["oracle"], "apply_limit": 40, "resolve_limit": 80,
                   "last_start": None, "last_note": ""}


def autorun_cfg() -> dict:
    try:
        return {**AUTORUN_DEFAULT, **json.loads(AUTORUN_FILE.read_text())}
    except Exception:
        return dict(AUTORUN_DEFAULT)


def _save_autorun(cfg: dict):
    AUTORUN_FILE.write_text(json.dumps(cfg, indent=2))


def autorun_next(cfg: dict) -> datetime | None:
    if not cfg["enabled"]:
        return None
    if not cfg["last_start"]:
        return datetime.now()
    return datetime.fromisoformat(cfg["last_start"]) + timedelta(hours=cfg["interval_hours"])


_DIGEST_SEEN: dict[str, float] = {}      # day -> when the dashboard first saw that day's digest due + unsent
_DIGEST_SPAWNED = [0.0]


def digest_hold(now: datetime, cfg: dict, state: str | None, first_seen: float | None, now_ts: float) -> bool:
    """Hold new pipeline runs (shared browser) from 30 min before the send time until that day's digest is out —
    including a late first wake/login (e.g. 8:00) — but never longer than 45 min past the moment it became pending,
    so an offline / failing digest can't block runs all day."""
    send_at = now.replace(hour=int(cfg["hour"]), minute=int(cfg["minute"]), second=0, microsecond=0)
    if not cfg.get("enabled", True) or state == "sent":
        return False
    if send_at - timedelta(minutes=30) <= now < send_at:
        return True
    import digest
    if not digest.is_due(now, cfg) or state == "failed":
        return False
    return first_seen is None or now_ts - first_seen < 45 * 60


def digest_tick() -> bool:
    """Backup trigger for the daily digest (the LaunchAgent is the main one): start `digest.py --scheduled` when it is
    due and not sent yet (at most every 10 minutes; the digest itself guarantees one email per day). Returns True
    while new pipeline runs should wait for the digest (see digest_hold)."""
    import digest
    cfg = digest.load_config()
    now = datetime.now(db.LOCAL_TZ)
    day = now.date().isoformat()
    state = digest.today_state(day)
    if digest.is_due(now, cfg) and state != "sent":
        _DIGEST_SEEN.setdefault(day, time.time())
        if not running() and time.time() - _DIGEST_SPAWNED[0] > 600:
            _DIGEST_SPAWNED[0] = time.time()
            subprocess.Popen([sys.executable, str(ROOT / "digest.py"), "--scheduled"], cwd=str(ROOT),
                             stdout=subprocess.DEVNULL, stderr=open(LOG_DIR / "digest.stderr", "w"), start_new_session=True)
    return digest_hold(now, cfg, state, _DIGEST_SEEN.get(day), time.time())


def autorun_tick():
    """Start one scheduled pipeline run if it is due. Never overlaps another bot process (shared Chrome profile)."""
    try:
        if digest_tick():
            return               # today's digest is due/pending: let it use the browser first
    except Exception as e:
        print("digest tick error:", e, flush=True)
    cfg = autorun_cfg()
    nxt = autorun_next(cfg)
    if not nxt or datetime.now() < nxt or running():
        return
    cfg["last_start"] = datetime.now().isoformat(timespec="seconds")
    mode = get_mode()
    if mode == "live" and db.live_applied_today() >= DAILY_LIVE_CAP:
        cfg["last_note"] = f"skipped: daily cap {DAILY_LIVE_CAP} reached"
    else:
        ok = _start([str(ROOT / "pipeline.py"), "--live" if mode == "live" else "--dry-run",
                     "--limit", str(cfg["apply_limit"]), "--resolve-limit", str(cfg["resolve_limit"])],
                    env={"BOT_DEFER_ATS": ",".join(cfg["defer_ats"])})
        cfg["last_note"] = f"started ({mode}; skipping {', '.join(cfg['defer_ats']) or 'nothing'})" if ok else "skipped: bot busy"
    _save_autorun(cfg)


def _autorun_loop():
    while True:
        try:
            autorun_tick()
        except Exception as e:   # never let the scheduler thread die
            print("autorun error:", e, flush=True)
        time.sleep(60)


@app.on_event("startup")
def _start_autorun_thread():
    threading.Thread(target=_autorun_loop, daemon=True, name="autorun").start()


@app.post("/autorun", response_class=HTMLResponse)
def toggle_autorun(request: Request):
    cfg = autorun_cfg()
    cfg["enabled"] = not cfg["enabled"]
    if cfg["enabled"]:
        cfg["last_start"] = None if not running() else datetime.now().isoformat(timespec="seconds")   # run now unless busy
    _save_autorun(cfg)
    return partial_header(request)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {
        "tabs": TABS, "m": momentum(), "s": stats(), "source_labels": SOURCE_LABELS,
    })


@app.get("/partials/header", response_class=HTMLResponse)
def partial_header(request: Request):
    return templates.TemplateResponse(request, "_header.html", {
        "mode": get_mode(), "today": db.live_applied_today(), "cap": DAILY_LIVE_CAP, "running": running(),
        "auto": autorun_cfg(), "auto_next": autorun_next(autorun_cfg())})


@app.post("/mode", response_class=HTMLResponse)
def set_mode(request: Request, mode: str = Form(...)):
    MODE_FILE.write_text(json.dumps({"mode": "live" if mode == "live" else "dry"}))
    return partial_header(request)


@app.get("/partials/stats", response_class=HTMLResponse)
def partial_stats(request: Request):
    tail = ""
    if LOG_FILE.exists():
        tail = "\n".join(LOG_FILE.read_text().splitlines()[-14:])
    return templates.TemplateResponse(request, "_stats.html", {"s": stats(), "m": momentum(), "running": running(), "tail": tail,
                                                              "today": db.live_applied_today(), "cap": DAILY_LIVE_CAP,
                                                              "auto": autorun_cfg(), "mode": get_mode()})


SUBMITTED = "status IN ('APPLIED','MANUALLY_APPLIED')"
OUTCOME_ORDER = ("CASE WHEN status NOT IN ('APPLIED','MANUALLY_APPLIED') THEN 4 WHEN outcome='interview' THEN 0 "
                 "WHEN outcome='assessment' THEN 1 WHEN outcome='rejected' THEN 3 ELSE 2 END, ")


def outcome_counts() -> dict:
    with db.connect() as c:
        rows = dict(c.execute(f"SELECT COALESCE(outcome,'waiting'), COUNT(*) FROM jobs WHERE {SUBMITTED} GROUP BY 1").fetchall())
    return {"all": sum(rows.values()), **{o: rows.get(o, 0) for o in db.OUTCOMES}}


TAB_LIMIT = 500          # rows rendered per tab (Needs Me group counts always cover the whole queue)


@app.get("/partials/tab/{name}", response_class=HTMLResponse)
def partial_tab(request: Request, name: str, q: str = "", outcome: str = "", source: str = "", kind: str = ""):
    title, where, order = TABS[name]
    sql = f"SELECT * FROM jobs WHERE {where}"
    args: list = []
    if q:
        sql += " AND (company LIKE ? OR title LIKE ? OR filter_reason LIKE ? OR blocker_reason LIKE ? OR outcome_note LIKE ?)"
        args = [f"%{q}%"] * 5
    if source in SOURCE_LABELS:
        with db.connect() as c:
            has_src = any(r[1] == "source" for r in c.execute("PRAGMA table_info(jobs)"))
        if has_src:
            sql += " AND COALESCE(source,'intern_list') = ?"
            args.append(source)
        elif source != "intern_list":
            sql += " AND 0"                              # nothing ingested from Simplify yet
    if name == "applied" and outcome in db.OUTCOMES:
        sql += f" AND {SUBMITTED} AND COALESCE(outcome,'waiting') = ?"
        args.append(outcome)
    if name == "applied":
        order = OUTCOME_ORDER + order     # interviews first, then assessments, waiting, rejected, dry-runs
    sql += f" ORDER BY {order}" + ("" if name == "needs" else f" LIMIT {TAB_LIMIT}")
    with db.connect() as c:
        jobs = [dict(r) for r in c.execute(sql, args)]
    kinds, total, kind = [], len(jobs), kind if kind in KIND_LABELS else ""
    if name == "needs":      # group counts over EVERY matching row; the group filter runs before the row limit
        kinds = kind_counts(jobs)
        if kind:
            jobs = [j for j in jobs if blocker_kind(j.get("blocker_reason"))[0] == kind]
    shown_of = len(jobs)
    jobs = jobs[:TAB_LIMIT]
    if kind == "visa":
        waiting = visa_queue.pending()
        for j in jobs:
            j["visa"] = _visa_ctx(j, waiting)
    if kind in QUESTION_KINDS:
        saved = question_queue.answers_for(0)            # reusable answers, read once for the whole list
        for j in jobs:
            j["ask"] = _question_ctx(j, saved)
    if name == "needs":
        _add_handoffs(jobs)
    approved = approved_sites()
    rvs = _latest_resumes([j["id"] for j in jobs]) if name in ("needs", "applied") else {}
    links = _email_links([j["id"] for j in jobs]) if name == "applied" else {}
    for j in jobs:
        j["email_url"] = links.get(j["id"], {}).get(j.get("outcome") or "")
        j["rv"] = rvs.get(j["id"])
        j["site_key"] = site_key(j.get("ats") or "unknown", j.get("apply_url") or "")
        j["site_approved"] = j["site_key"] in approved
        shot = SCREENSHOT_DIR / f"job{j['id']}_dry.png"
        j["shot"] = shot.name if shot.exists() else None
    return templates.TemplateResponse(request, "_table.html", {
        "jobs": jobs, "tab": name, "outcome": outcome, "oc": outcome_counts() if name == "applied" else {},
        "outcomes": db.OUTCOMES, "tailor_mode": _tailor_mode(), "kinds": kinds,
        "kind": kind, "total": total, "shown_of": shown_of, "risk_kinds": RISK_KINDS,
        "reusable": question_queue.reusable() if name == "needs" and kind == "question" else [],
        **(_invites_ctx(q, outcome, source) if name == "applied" else {"untracked": [], "ignore_rules": []})})


@app.post("/jobs/{job_id}/outcome", response_class=HTMLResponse)
def set_outcome(request: Request, job_id: int, outcome: str = Form(...)):
    """Manual override from the row dropdown; sticks until a newer email about this job arrives."""
    if outcome not in db.OUTCOMES:
        return HTMLResponse("bad outcome", status_code=400)
    with db.connect() as c:
        c.execute("UPDATE jobs SET outcome=?, outcome_note=?, outcome_updated_at=? WHERE id=?",
                  (outcome, f"set by you on {db.to_local(db.now())}", db.now(), job_id))
        j = dict(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    j["email_url"] = _email_links([job_id]).get(job_id, {}).get(outcome)
    return templates.TemplateResponse(request, "_outcome.html", {"j": j, "outcomes": db.OUTCOMES})


def _email_links(ids: list[int]) -> dict[int, dict[str, str]]:
    """Gmail links for interview / assessment outcomes; never fails the page (no link instead)."""
    try:
        import email_tracker
        return email_tracker.outcome_email_links(ids)
    except Exception:
        return {}


MAIL_LOG = LOG_DIR / "mail_check.log"


@app.post("/invites/review", response_class=HTMLResponse)
def review_invite(request: Request, key: str = Form(...), decision: str = Form(...)):
    """Remove (or keep) an "interview from others" row: an invite email not linked to a tracked application. Only
    invite_reviews changes: no job row (and so no Interviews / Waiting / Rejected count) is touched. A removed row is
    swapped out with the empty response; a kept one is re-rendered."""
    import email_tracker
    if decision not in db.INVITE_DECISIONS:
        return HTMLResponse("bad decision", status_code=400)
    if not email_tracker.review_invite(key, decision):
        return HTMLResponse("unknown invite", status_code=404)
    if decision == "removed":
        return HTMLResponse("")
    u = next((u for u in email_tracker.untracked_invites(14) if u["key"] == key), None)
    return templates.TemplateResponse(request, "_invite_row.html", {"u": u}) if u else HTMLResponse("")


@app.post("/invites/ignore", response_class=HTMLResponse)
def ignore_invites(request: Request, kind: str = Form(...), value: str = Form(...), q: str = Form(""),
                   outcome: str = Form(""), source: str = Form("")):
    """Ignore unlinked invites from a sender / naming a company (now and in later email checks), then re-render the
    Applied table. Only invite_ignores changes: tracked applications, their outcomes and linked emails are never touched."""
    import email_tracker
    if kind not in db.INVITE_IGNORE_KINDS:
        return HTMLResponse("bad kind", status_code=400)
    if not email_tracker.add_ignore_rule(kind, value):
        return HTMLResponse("nothing to ignore (too short or unknown)", status_code=400)
    return partial_tab(request, "applied", q=q, outcome=outcome, source=source)


@app.post("/invites/unignore", response_class=HTMLResponse)
def unignore_invites(request: Request, rule_id: int = Form(...), q: str = Form(""), outcome: str = Form(""),
                     source: str = Form("")):
    import email_tracker
    if not email_tracker.remove_ignore_rule(rule_id):
        return HTMLResponse("unknown rule", status_code=404)
    return partial_tab(request, "applied", q=q, outcome=outcome, source=source)


def _invites_ctx(q: str = "", outcome: str = "", source: str = "") -> dict:
    """"Interview from others" rows for the Applied table (unlinked invites matching the current search / outcome
    filter; none when filtering by source or by Waiting / Rejected), plus your ignore rules and what each one hides."""
    import email_tracker
    try:
        try:
            items = email_tracker.untracked_invites(14, include_ignored=True)
        except TypeError:                  # older untracked_invites(days) without ignore rules
            items = email_tracker.untracked_invites(14)
    except Exception:
        return {"untracked": [], "ignore_rules": []}
    try:
        rules = email_tracker.ignore_rules()
    except Exception:
        rules = []
    for r in rules:
        r["hidden"] = sum(1 for u in items if (u.get("ignored") or {}).get("id") == r["id"])
    shown = [u for u in items if not u.get("ignored") and not source and outcome in ("", u.get("outcome"))
             and (not q or q.lower() in f"{u.get('company', '')} {u.get('subject', '')} {u.get('sender', '')}".lower())]
    return {"untracked": shown, "ignore_rules": rules}


def mail_status_ctx() -> dict:
    last = mail_check.last_check()
    ok = mail_check.last_success()
    running = mail_check.check_running()
    note = (last or {}).get("note") or ""
    relogin = bool(last) and last.get("status") == "failed" and bool(mail_check.SIGNIN_PROBLEM_RX.search(note))
    return {"running": running, "last": last, "ok": ok, "ready": mail_check.mail_profile_ready(),
            "relogin": relogin, "relogin_cmd": mail_check.RELOGIN_CMD,
            "last_when": db.to_local(last["finished_at"] or last["started_at"]) if last else "",
            "ok_when": db.to_local(ok["finished_at"]) if ok else ""}


@app.get("/partials/mail-status", response_class=HTMLResponse)
def mail_status(request: Request):
    return templates.TemplateResponse(request, "_mail_status.html", mail_status_ctx())


@app.post("/sync-email", response_class=HTMLResponse)
def sync_email(request: Request):
    """On-demand email/status check. Runs in its own process and its own browser profile, so it starts even while an
    application run or the digest holds the main browser, and it never delays them."""
    if not mail_check.check_running():
        LOG_DIR.mkdir(exist_ok=True)
        with MAIL_LOG.open("a") as out:
            out.write(f"=== email check from the dashboard, {datetime.now():%Y-%m-%d %H:%M} ===\n")
            out.flush()
            subprocess.Popen([sys.executable, "-u", str(ROOT / "email_tracker.py"), "--trigger", "dashboard"], cwd=str(ROOT),
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(20):                 # let it take the lock so the status shows "checking…" immediately
            if mail_check.check_running():
                break
            time.sleep(0.1)
    return templates.TemplateResponse(request, "_mail_status.html", {**mail_status_ctx(), "running": True})


# ------------------------------------------------------------------ tailored résumés
def _latest_resumes(ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    with db.connect() as c:
        rows = c.execute(f"SELECT * FROM resume_versions WHERE id IN (SELECT MAX(id) FROM resume_versions WHERE job_id IN "
                         f"({','.join('?' * len(ids))}) GROUP BY job_id)", ids).fetchall()
    out = {}
    for r in rows:
        r = dict(r)
        for k in ("role_tags", "matched_skills", "missing_required", "missing_preferred"):
            try:
                r[k] = json.loads(r[k] or "[]")
            except ValueError:
                r[k] = []
        out[r["job_id"]] = r
    return out


def _resume_block(request: Request, job_id: int, msg: str = ""):
    with db.connect() as c:
        j = dict(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    j["rv"] = _latest_resumes([job_id]).get(job_id)
    return templates.TemplateResponse(request, "_resume.html", {"j": j, "msg": msg, "tailor_mode": _tailor_mode()})


def _tailor_mode() -> str:
    from config import TAILOR_MODE
    return TAILOR_MODE


@app.get("/jobs/{job_id}/resume")
def resume_file(job_id: int, fmt: str = "pdf"):
    from config import GENERATED_RESUME_DIR
    rv = _latest_resumes([job_id]).get(job_id)
    p = rv and (rv["docx_path"] if fmt == "docx" else rv["pdf_path"])
    if not p:
        return HTMLResponse("no tailored résumé yet", status_code=404)
    path = Path(p).resolve()
    if GENERATED_RESUME_DIR.resolve() not in path.parents or not path.exists():
        return HTMLResponse("not found", status_code=404)
    return FileResponse(path, filename=path.name)


@app.post("/jobs/{job_id}/resume/regenerate", response_class=HTMLResponse)
async def resume_regenerate(request: Request, job_id: int):
    import resume_render, resumes_db, tailor
    with db.connect() as c:
        job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    plan = None
    try:
        cand = tailor.load_candidate()
        plan = tailor.plan_for(job, cand)
        r = await resume_render.render(plan, cand, job_id)
        resumes_db.record(job_id, plan, r, mode="manual")
        msg = "Regenerated and verified."
    except Exception as e:
        resumes_db.record_failure(job_id, plan, f"{type(e).__name__}: {e}", mode="manual")
        msg = f"Failed: {str(e)[:160]}"
    return _resume_block(request, job_id, msg)


@app.post("/jobs/{job_id}/resume/mode", response_class=HTMLResponse)
def resume_mode(request: Request, job_id: int, mode: str = Form(...)):
    if mode not in ("auto", "master"):
        return HTMLResponse("bad mode", status_code=400)
    db.update_job(job_id, resume_mode=mode)
    return _resume_block(request, job_id, "This job will use the master résumé." if mode == "master" else "This job will use a tailored résumé.")


@app.get("/screenshots/{name}")
def screenshot(name: str):
    path = (SCREENSHOT_DIR / name).resolve()
    if path.parent != SCREENSHOT_DIR.resolve() or not path.exists():
        return HTMLResponse("not found", status_code=404)
    return FileResponse(path)


@app.post("/approve", response_class=HTMLResponse)
def approve(site: str = Form(...)):
    """'Review once, then auto': allow --live to submit this site type from now on."""
    approve_site(site)
    return HTMLResponse(f'<span class="text-emerald-600 font-medium">“{site}” approved for live ✓</span>')


def _in_handoff(job_id: int) -> bool:
    """A "Solve it now" window is working on this job: its result would overwrite any status set here meanwhile."""
    active = lambda: (handoff.latest([job_id]).get(job_id) or {}).get("state") in handoff.ACTIVE
    if not active():
        return False
    handoff.reap()                  # a dead one doesn't hold the job
    return active()


def _refuse_in_handoff(job_id: int):
    return HTMLResponse('<span class="text-amber-600">“Solve it now” is working on this job. Cancel it or let it finish first.</span>') if _in_handoff(job_id) else None


@app.post("/jobs/{job_id}/mark-applied", response_class=HTMLResponse)
def mark_applied(job_id: int):
    if (no := _refuse_in_handoff(job_id)):
        return no
    db.update_job(job_id, status="MANUALLY_APPLIED", applied_at=db.now())
    return HTMLResponse('<span class="text-emerald-600 font-medium">Marked applied ✓</span>')


def _refuse_excluded(job_id: int):
    with db.connect() as c:
        why = job_excluded(c.execute("SELECT company, apply_url, source_url FROM jobs WHERE id=?", (job_id,)).fetchone())
    return HTMLResponse(f'<span class="text-amber-600">{escape(why)}. Change EXCLUDED_COMPANIES in config.py to allow it.</span>') if why else None


@app.post("/jobs/{job_id}/retry", response_class=HTMLResponse)
def retry(job_id: int):
    """After you fixed the blocker (verified an email, stored the Keychain password, ...): queue it for the applier again."""
    if (no := _refuse_excluded(job_id) or _refuse_in_handoff(job_id)):
        return no
    db.update_job(job_id, status="ELIGIBLE", blocker_reason=None)
    return HTMLResponse('<span class="text-sky-600 font-medium">Queued for next run ✓</span>')


@app.post("/jobs/{job_id}/restore", response_class=HTMLResponse)
def restore(job_id: int):
    """Override a filter decision: send the job back through the applier."""
    if (no := _refuse_excluded(job_id)):
        return no
    with db.connect() as c:
        has_url = c.execute("SELECT apply_url FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
    db.update_job(job_id, status="ELIGIBLE" if has_url else "NEW",
                  filter_reason="(overridden by you) ")
    return HTMLResponse('<span class="text-sky-600 font-medium">Re-queued ✓</span>')


@app.post("/jobs/{job_id}/dismiss", response_class=HTMLResponse)
def dismiss(job_id: int):
    """Not worth applying / not eligible: hide it from Needs Me (kept in the DB)."""
    if (no := _refuse_in_handoff(job_id)):
        return no
    db.update_job(job_id, status="DISMISSED")
    return HTMLResponse('<span class="text-slate-500 font-medium">Dismissed</span>')


def _visa_ctx(j: dict, waiting: dict | None = None) -> dict:
    """The answer form of one Visa / Auth job: its questions, what else blocks it, and why it can't be queued (if so).
    `waiting` (visa_queue.pending()): also which other pending jobs ask each question in the identical way."""
    qs = visa_queue.questions(j["id"], j.get("blocker_reason") or "")
    names = {}
    if any(q["copied_from"] for q in qs):
        with db.connect() as c:
            names = {q["copied_from"]: (c.execute("SELECT company FROM jobs WHERE id=?", (q["copied_from"],)).fetchone() or [None])[0]
                     for q in qs if q["copied_from"]}
    for q in qs:
        q["copied_name"] = (names.get(q["copied_from"]) or "another job") if q["copied_from"] else ""
        same = [t for t in (waiting or {}).get(visa_queue.signature(q), []) if t["job_id"] != j["id"]]
        q["same"] = [t["company"] for t in same if not t["own"]]
        q["same_own"] = sum(t["own"] for t in same)
        q["choices"] = [o for o in q["options"] if not claims_unrestricted_work_auth(o)]
        q["hidden"] = [o for o in q["options"] if claims_unrestricted_work_auth(o)]
        if q["kind"] == "checkbox":
            q["choices"] = ["Yes"]
    other = [r for r in (j.get("blocker_reason") or "").split(" | ") if r.strip() and not visa_queue.parse(r)] if qs else []
    return {"qs": qs, "other": other,
            "stop": "at an excluded company" if job_excluded(j) else rerun_skip(j.get("blocker_reason"), j.get("run_log"))}


@app.post("/jobs/{job_id}/visa-answers", response_class=HTMLResponse)
async def visa_answers(request: Request, job_id: int):
    """Save YOUR work-authorization answers for this job. 'queue' also hands it back to the applier. Only for the questions you
    ticked (copy:<key>), the answer is also saved on the other pending jobs that ask the identical question; 'queue_all'
    queues those too, each only if nothing else blocks it."""
    form = await request.form()
    with db.connect() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row["status"] != "NEEDS_YOU":
        return HTMLResponse('<span class="text-amber-600">This job is no longer in Needs Me — reload the page.</span>')
    j = dict(row)
    given = {k[2:]: str(v) for k, v in form.items() if k.startswith("q:")}
    err = visa_queue.save(job_id, j["blocker_reason"] or "", given)
    then, ticked = form.get("then"), {k[5:] for k in form if k.startswith("copy:")}
    msg, others = err or "Saved for this job only.", ""
    if not err and ticked:
        res = visa_queue.copy_to_pending(job_id, j["blocker_reason"] or "", ticked)
        msg = "Saved."
        others = _visa_copied_text(res, _queue_visa_jobs(res["copied"]) if then == "queue_all" else None)
    elif not err and then == "queue_all":
        others = "Nothing was copied: tick the questions to copy first."
    j["visa"] = _visa_ctx(j, visa_queue.pending())
    if _in_handoff(job_id):
        j["visa"]["stop"] = "open in “Solve it now”"
    if not err and then in ("queue", "queue_all"):
        if j["visa"]["stop"]:
            err = msg = f"Saved, but not queued: this job is {j['visa']['stop']}. Check it yourself."
        elif not j["visa"]["qs"] or any(not q["answer"] for q in j["visa"]["qs"]):
            err = msg = "Saved, but not queued: answer every question first."
        else:
            db.update_job(job_id, status="ELIGIBLE", blocker_reason=None)
            return HTMLResponse('<span class="text-sky-600 font-medium">Saved and queued: Hiko fills in the rest on the next run ✓</span>'
                                + (f'<div class="meta">{escape(others)}</div>' if others else ""))
    return templates.TemplateResponse(request, "_visa_form.html", {"j": j, "msg": f"{msg} {others}".strip(), "err": bool(err)})


def _queue_visa_jobs(ids: set[int]) -> dict[str, int]:
    """Queue the jobs that just received a copied answer, each only when nothing else holds it. {"queued" or why not: count}"""
    out: dict[str, int] = {}
    for i in sorted(ids):
        with db.connect() as c:
            row = c.execute("SELECT * FROM jobs WHERE id=? AND status='NEEDS_YOU'", (i,)).fetchone()
        v = _visa_ctx(dict(row)) if row else None
        if v is None:
            why = "no longer in Needs Me"
        elif v["stop"]:
            why = v["stop"]
        elif v["other"]:
            why = "also blocked by something else"
        elif not v["qs"] or any(not q["answer"] for q in v["qs"]):
            why = "other questions unanswered"
        else:
            with db.connect() as c:          # only if it is still exactly the job that was checked
                n = c.execute("UPDATE jobs SET status='ELIGIBLE', blocker_reason=NULL, updated_at=? WHERE id=? AND status='NEEDS_YOU' "
                              "AND blocker_reason IS ?", (db.now(), i, row["blocker_reason"])).rowcount
            why = "queued" if n else "no longer in Needs Me"
        out[why] = out.get(why, 0) + 1
    return out


def _visa_copied_text(res: dict, queued: dict[str, int] | None) -> str:
    jobs = lambda n: f"{n} other pending job{'' if n == 1 else 's'}"
    out = f"Copied to {jobs(len(res['copied']))}." if res["copied"] else "Nothing was copied to other jobs."
    if res["kept"]:
        out += f" {len(res['kept'])} kept the answer you gave there."
    if queued is not None and res["copied"]:
        out += f" Queued {queued.pop('queued', 0)} of them."
        if queued:
            out += " Not queued: " + ", ".join(f"{n} {why}" for why, n in queued.items()) + "."
    return out


QUESTION_KINDS = ("question", "ai", "visa")      # groups whose jobs can also hold ordinary questions


def _question_ctx(j: dict, saved: dict | None = None) -> dict:
    """The answer form of one job's ordinary questions: what else blocks it, and why it can't be queued (if so)."""
    blocker = j.get("blocker_reason") or ""
    qs = question_queue.questions(j["id"], blocker, saved)
    return {"qs": qs, "visa": sum(not q["answer"] for q in visa_queue.questions(j["id"], blocker)),
            "other": sum(1 for r in blocker.split(" | ") if r.strip() and not visa_queue.parse(r) and not question_queue.parse(r)) if qs else 0,
            "stop": "at an excluded company" if job_excluded(j) else rerun_skip(blocker, j.get("run_log"))}


@app.post("/jobs/{job_id}/question-answers", response_class=HTMLResponse)
async def question_answers(request: Request, job_id: int):
    """Save YOUR answers to this job's questions ('all' = also reuse them); 'queue' also hands the job back to the applier."""
    form = await request.form()
    with db.connect() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row["status"] != "NEEDS_YOU":
        return HTMLResponse('<span class="text-amber-600">This job is no longer in Needs Me — reload the page.</span>')
    j = dict(row)
    # every shown question is named in "k": one whose choices are all unticked sends nothing else
    keys = dict.fromkeys([str(k) for k in form.getlist("k")] + [k[2:] for k in form if k.startswith("q:")])
    given = {k: "\n".join(str(v) for v in form.getlist(f"q:{k}")) for k in keys}
    everywhere = {str(k) for k in form.getlist("all")}
    err = question_queue.save(job_id, j["blocker_reason"] or "", given, everywhere)
    a = j["ask"] = _question_ctx(j)
    if _in_handoff(job_id):
        a["stop"] = "open in “Solve it now”"
    msg = err or ("Saved. Reused wherever this exact question comes up." if any(given.get(k) for k in everywhere) else "Saved for this job only.")
    if not err and form.get("then") == "queue":
        if a["stop"]:
            err = msg = f"Saved, but not queued: this job is {a['stop']}. Check it yourself."
        elif a["visa"]:
            err = msg = "Saved, but not queued: its Visa / Auth questions still need your answers."
        elif any(q["refused"] for q in a["qs"]):
            err = msg = "Saved, but not queued: one question can't be answered from here. Finish this application yourself."
        elif not a["qs"] or any(not (q["answer"] or q["reused"]) for q in a["qs"]):
            err = msg = "Saved, but not queued: answer every question first."
        elif any(q["family"] == question_queue.BOX and (q["answer"] or q["reused"]) == question_queue.NO for q in a["qs"]):
            err = msg = "Saved, but not queued: the form requires a box you left unticked."
        else:
            db.update_job(job_id, status="ELIGIBLE", blocker_reason=None)
            return HTMLResponse('<span class="text-sky-600 font-medium">Saved and queued: Hiko fills in the rest on the next run ✓</span>')
    return templates.TemplateResponse(request, "_question_form.html", {"j": j, "ask_msg": msg, "ask_err": bool(err)})


@app.post("/questions/forget", response_class=HTMLResponse)
def forget_answer(request: Request, reuse_id: int = Form(...), q: str = Form(""), source: str = Form("")):
    """Delete one reusable answer, then show the Questions group again."""
    question_queue.forget(reuse_id)
    return partial_tab(request, "needs", q=q, source=source, kind="question")


@app.post("/needs/rerun", response_class=HTMLResponse)
def rerun_needs():
    """Re-queue Needs Me jobs (after you added an answer / password / address) and run only the applier."""
    if running():
        return HTMLResponse('<span class="text-amber-600">Another run is already using the browser — wait for it to finish.</span>')
    with db.connect() as c:
        rows = c.execute("SELECT id, company, apply_url, source_url, blocker_reason, run_log FROM jobs WHERE status='NEEDS_YOU'").fetchall()
    ids, kept = [], {}
    for r in rows:
        why = "excluded company" if job_excluded(r) else rerun_skip(r["blocker_reason"], r["run_log"])
        if why:
            kept[why] = kept.get(why, 0) + 1
        else:
            ids.append(r["id"])
    if not ids:
        return HTMLResponse('<span class="text-amber-600">Nothing to re-run: every Needs Me job is closed, possibly submitted, '
                            'locked, waiting on an existing account, behind a CAPTCHA, on LinkedIn or not eligible.</span>')
    # rows stay in Needs Me (with their reasons) until the applier actually re-processes them
    mode = get_mode()
    _start([str(ROOT / "applier.py"), "--live" if mode == "live" else "--dry-run", "--ids", ",".join(map(str, ids))],
           capture_stdout=True)
    skipped = ", ".join(f"{n} {why}" for why, n in kept.items())
    return HTMLResponse(f'<span class="text-emerald-600">Re-running {len(ids)} job(s) in {"LIVE" if mode == "live" else "dry-run"} mode'
                        f'{f" (left alone: {skipped})" if skipped else ""} — runs headless.</span>')


def _handoff_refusal(j: dict) -> str | None:
    """Why this job gets no "Solve it now", or None. Only sign-in / CAPTCHA jobs, and never one that may have been submitted."""
    if j["status"] != "NEEDS_YOU" or blocker_kind(j.get("blocker_reason"))[0] != "access" or not j.get("apply_url"):
        return "This job is not waiting on a sign-in or CAPTCHA."
    if MAYBE_SUBMITTED_RX.search(f"{j.get('blocker_reason') or ''}\n{j.get('run_log') or ''}"):
        return "This application may already have been submitted: check the site yourself."
    return job_excluded(j)


def _add_handoffs(jobs: list[dict]):
    """Jobs in Needs Me: the "Solve it now" button, or the live status of a hand-off that is under way."""
    handoff.reap()
    last = handoff.latest()
    for j in jobs:
        h = last.get(j["id"])
        active = h if h and h["state"] in handoff.ACTIVE else None
        if active or not _handoff_refusal(j):
            j["handoff"] = _handoff_ctx(active)


def _handoff_ctx(h: dict | None) -> dict:
    """What the templates show. `v` changes whenever there is something new to show, so an unchanged poll is answered with 204."""
    live = get_mode() == "live"
    if not h:
        return {"h": None, "live": live}
    on = h["state"] in handoff.ACTIVE
    if on and (mode := handoff.started_live(h)) is not None:
        live = mode
    start = datetime.fromisoformat(h["started_at"])
    secs = max(0, int(((datetime.now(timezone.utc) if on else datetime.fromisoformat(h["updated_at"])) - start).total_seconds()))
    return {"h": h, "live": live, "on": on, "stage": handoff.stage(h), "since": int(start.timestamp()), "elapsed": f"{secs // 60}:{secs % 60:02d}",
            "v": f"{h['id']}.{h['state']}.{h['submitted'] or 0}.{h['updated_at']}"}


def _handoff_view(request: Request, job_id: int, msg: str = "", v: str = ""):
    with db.connect() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return HTMLResponse("not found", status_code=404)
    j, h = dict(row), handoff.latest([job_id]).get(job_id)
    j["handoff"] = {**_handoff_ctx(h), "again": not _handoff_refusal(j)}
    if v and v == j["handoff"].get("v"):
        return Response(status_code=204)                 # nothing new: the card (and the focus on its buttons) stays as it is
    r = templates.TemplateResponse(request, "_handoff.html", {"j": j, "msg": msg})
    if request.method == "POST":
        r.headers["HX-Trigger-After-Settle"] = "handoff-changed"      # the bar at the top of the page looks at once
    return r


@app.get("/partials/handoff", response_class=HTMLResponse)
def handoff_bar(request: Request, hid: int = 0, v: str = ""):
    """The bar above the lists: the hand-off under way, on every tab. `hid`: the one this page was following, so its result is
    shown once it ends; the event tells the page to come back and reload its list."""
    handoff.reap()
    h = next((x for x in handoff.latest().values() if x["state"] in handoff.ACTIVE), None) or (handoff.get(hid) if hid else None)
    ctx, j = _handoff_ctx(h), None
    if h:
        if v and v == ctx["v"]:
            return Response(status_code=204)
        with db.connect() as c:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (h["job_id"],)).fetchone()
        j = dict(row) if row else None
    r = templates.TemplateResponse(request, "_handoff_bar.html", {"j": j, "ho": ctx})
    if j and not ctx["on"]:
        r.headers["HX-Trigger-After-Settle"] = "handoff-finished"
    return r


@app.get("/jobs/{job_id}/handoff", response_class=HTMLResponse)
def handoff_status(request: Request, job_id: int, v: str = ""):
    handoff.reap()
    return _handoff_view(request, job_id, v=v)


@app.post("/jobs/{job_id}/handoff", response_class=HTMLResponse)
def handoff_start(request: Request, job_id: int, mode: str = Form("")):
    """You asked for it: ONE visible window for this job. You clear the CAPTCHA / sign-in, the applier does the rest.
    One click starts it. `mode` is the mode the button showed: a page that still said Dry-run (or an old page, which says nothing)
    can never start a Live hand-off."""
    with db.connect() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return HTMLResponse("not found", status_code=404)
    if (no := _handoff_refusal(dict(row))):
        return _handoff_view(request, job_id, no)
    live = get_mode() == "live"
    if live and db.live_applied_today() >= DAILY_LIVE_CAP:
        return _handoff_view(request, job_id, f"Today's limit of {DAILY_LIVE_CAP} live applications is reached.")
    busy = "Another run is already using the browser. Wait for it to finish, then try again."
    if running():
        return _handoff_view(request, job_id, busy)
    if live and mode != "live":
        return _handoff_view(request, job_id, "Hiko is in Live mode now, so this submits the application. Nothing was started: press “Solve it now” again to go ahead.")
    if (hid := handoff.begin(job_id)) is None:
        return _handoff_view(request, job_id, busy)
    if _start([str(ROOT / "applier.py"), "--handoff", str(job_id), "--live" if live else "--dry-run"], capture_stdout=True,
              banner="=== solve it now: one job, visible window ==="):
        handoff.set_pid(hid, _proc.pid)
        return _handoff_view(request, job_id)
    handoff.move(hid, "failed", "Another run is already using the browser.")
    return _handoff_view(request, job_id, busy)


@app.post("/jobs/{job_id}/handoff/cancel", response_class=HTMLResponse)
def handoff_cancel(request: Request, job_id: int):
    handoff.cancel(job_id)
    return _handoff_view(request, job_id)


@app.post("/jobs/{job_id}/handoff/resume", response_class=HTMLResponse)
def handoff_resume(request: Request, job_id: int):
    handoff.resume(job_id)
    return _handoff_view(request, job_id)


@app.post("/run", response_class=HTMLResponse)
def run_now():
    mode = get_mode()
    if not _start([str(ROOT / "pipeline.py"), "--live" if mode == "live" else "--dry-run"],
                  env={"BOT_DEFER_ATS": ",".join(autorun_cfg()["defer_ats"])}):
        return HTMLResponse('<span class="text-amber-600">Already running…</span>')
    return HTMLResponse(f'<span class="text-emerald-600">Started ({"LIVE" if mode == "live" else "dry-run"}) — runs headless; '
                        'a Chrome window opens at the end only if a job needs you (CAPTCHA / Workday).</span>')


# ---------------------------------------------------------------- launchd (start at login, restart if it dies)
LABEL = "com.hiko.dashboard"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
# launchd opens stdout/stderr itself, and macOS privacy protection blocks it from creating files under
# ~/Desktop / ~/Documents (spawn fails with EX_CONFIG), so the agent's console log lives in ~/Library/Logs.
AGENT_LOG = Path.home() / "Library" / "Logs" / "hiko" / "dashboard.log"


def plist_xml() -> str:
    """Generated at install time from this checkout's location, so no machine paths live in git."""
    py = ROOT / ".venv" / "bin" / "python"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{LABEL}</string>
    <key>ProgramArguments</key>
    <array><string>{py}</string><string>{ROOT / 'dashboard.py'}</string></array>
    <key>WorkingDirectory</key><string>{ROOT}</string>
    <key>EnvironmentVariables</key>
    <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>10</integer>
    <key>StandardOutPath</key><string>{AGENT_LOG}</string>
    <key>StandardErrorPath</key><string>{AGENT_LOG}</string>
</dict>
</plist>
"""


def _port_holder() -> str:
    r = subprocess.run(["lsof", "-nP", "-t", f"-iTCP:{DASHBOARD_PORT}", "-sTCP:LISTEN"], capture_output=True, text=True)
    return r.stdout.strip()


def install():
    AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(plist_xml())
    dom = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{dom}/{LABEL}"], capture_output=True)
    if pids := _port_holder():
        print(f"port {DASHBOARD_PORT} is held by pid {pids.replace(chr(10), ', ')} (a manually started dashboard?) — "
              "stop it first, or launchd will keep retrying until it is free")
    r = subprocess.run(["launchctl", "bootstrap", dom, str(PLIST_PATH)], capture_output=True, text=True)
    print("installed" if r.returncode == 0 else f"launchctl bootstrap failed: {r.stderr.strip()}", PLIST_PATH)


def uninstall():
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST_PATH.unlink(missing_ok=True)
    print("uninstalled")


def status():
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True)
    print("LaunchAgent:", "loaded" if r.returncode == 0 else "NOT loaded (python dashboard.py --install)", "· log:", AGENT_LOG)
    pids = _port_holder()
    print(f"http://{DASHBOARD_HOST}:{DASHBOARD_PORT}:", f"listening (pid {pids})" if pids else "not listening")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Hiko dashboard (no flag = serve)")
    g = ap.add_mutually_exclusive_group()
    for flag in ("--install", "--uninstall", "--status"):
        g.add_argument(flag, action="store_true")
    a = ap.parse_args()
    if a.install:
        install()
    elif a.uninstall:
        uninstall()
    elif a.status:
        status()
    else:
        db.init_db()
        print(f"Dashboard: http://{DASHBOARD_HOST}:{DASHBOARD_PORT}")
        uvicorn.run(app, host=DASHBOARD_HOST, port=DASHBOARD_PORT, log_level="warning")

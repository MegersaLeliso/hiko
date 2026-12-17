"""Hiko daily digest: one status email every morning (default 6:00 AM New York time), even when nothing changed.

    python digest.py --preview      # sync nothing, send nothing, mark nothing: print today's subject + body
    python digest.py --send         # sync Gmail outcomes, then send today's digest now (still only once per day)
    python digest.py --scheduled    # what launchd / the dashboard run: sends only at/after the send time, once per day
    python digest.py --install      # install the macOS LaunchAgent (runs with the dashboard and terminal closed)
    python digest.py --uninstall | --status

Subject (first match wins):
    new interview request(s)  -> "Good News: Job application and N interview request(s) here"
    new assessment request(s) -> "Internship status: Some Assessment been requested"
    otherwise                 -> "Just Normal Internship status of the day"

"New" means not announced in an earlier digest: every (job, outcome) that a digest reports is stored in
digest_reported, and email threads are only counted once (email_outcomes.processed_at after the previous digest).
Outcomes you set yourself on the dashboard ("set by you") are never announced as new.

When it sends: the first moment on each calendar day (New York time) that is at/after 6:00 AM AND the Mac is on,
logged in and online — 6:00 sharp if it is awake then, otherwise at login / wake / power-on (7:00, 8:00, 11 PM ...).
The LaunchAgent fires at login (RunAtLoad), at 6:00 (a 6:00 missed during sleep fires on wake), and every
5 minutes; each run exits in well under a second unless today's digest is due and unsent.
Once per day: digest_runs has one row per day; a run must claim it (atomic insert / compare-and-swap) before
sending. A claim whose process died (crash, reboot) is taken over; a live one is never doubled. Before sending
through Gmail the Sent folder is checked for any digest already sent today, so even a crash between "sent" and
"recorded" cannot produce a second email.

Config: data/digest.json (git-ignored), all keys optional:
    {"enabled": true, "hour": 6, "minute": 0, "to": "", "method": "auto", "sync_first": true,
     "wait_busy_minutes": 45, "latest_hour": 24, "poll_minutes": 5, "retry_failed_minutes": 30}
  "latest_hour" 24 = no evening cutoff (a Mac first turned on at 11 PM still gets that day's digest).
  "to" empty = the e-mail address in data/profile.json.
  "method": "gmail_web" = send from the logged-in Gmail in the bot's browser profile (no password stored anywhere);
            "smtp" = smtp.gmail.com with an App Password kept in the macOS Keychain:
                     security add-generic-password -U -s hiko-digest-smtp -a <your Gmail address> -w
            "auto" (default) = smtp when that Keychain item exists, else gmail_web.
Nothing personal is logged: logs/digest.log gets the subject, counts and method only.
"""
import argparse
import asyncio
import json
import os
import re
import smtplib
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import db
from config import DATA_DIR, DASHBOARD_HOST, DASHBOARD_PORT, LOG_DIR, PROFILE_PATH, ROOT

CONFIG_PATH = DATA_DIR / "digest.json"
DEFAULTS = {"enabled": True, "hour": 6, "minute": 0, "to": "", "method": "auto", "sync_first": True,
            "wait_busy_minutes": 45, "latest_hour": 24, "poll_minutes": 5, "retry_failed_minutes": 30}
KEYCHAIN_SERVICE = "hiko-digest-smtp"
LABEL = "com.hiko.digest"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
DIGEST_SUBJECT_RX = re.compile(r"^(Good News: Job application and \d+ interview requests? here|"
                               r"Internship status: Some Assessment been requested|Just Normal Internship status of the day)")
HEARTBEAT_STALE_MIN = 15        # a 'sending' claim whose holder stopped updating it for this long is abandoned
BOT_PROCS = r"(pipeline|applier|scraper|filter)\.py"   # users of the shared profile (email checks have their own)
NEWS = ("interview", "assessment", "rejected")
MAX_LIST = 15


def log(msg: str):
    line = f"{datetime.now(db.LOCAL_TZ):%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(exist_ok=True)
        with (LOG_DIR / "digest.log").open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_config() -> dict:
    try:
        return {**DEFAULTS, **json.loads(CONFIG_PATH.read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def recipient(cfg: dict) -> str:
    if cfg.get("to"):
        return cfg["to"]
    return json.loads(PROFILE_PATH.read_text())["personal"]["email"]


# ---------------------------------------------------------------- subject + body (pure: unit-tested)
def select_subject(n_interviews: int, n_assessments: int) -> str:
    if n_interviews > 0:
        return f"Good News: Job application and {n_interviews} interview request{'' if n_interviews == 1 else 's'} here"
    if n_assessments > 0:
        return "Internship status: Some Assessment been requested"
    return "Just Normal Internship status of the day"


def _when(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return f"{dt.astimezone(db.LOCAL_TZ):%b %-d, %-I:%M %p}"


def _item_lines(items: list[dict]) -> list[str]:
    out = []
    for it in items[:MAX_LIST]:
        out.append(f"  • {it['company']} — {it['title']}")
        detail = " · ".join(x for x in (f"“{it['subject']}”" if it.get("subject") else "", it.get("when") or "") if x)
        if detail:
            out.append(f"    {detail}")
    if len(items) > MAX_LIST:
        out.append(f"  … and {len(items) - MAX_LIST} more (see the dashboard)")
    return out


LISTED_REJECTION_RX = re.compile(r"microsoft", re.I)     # the only company whose rejections are named in the digest


def is_listed_rejection(item: dict) -> bool:
    return bool(LISTED_REJECTION_RX.search(item.get("company") or ""))


def format_body(d: dict, now: datetime) -> str:
    """d: new = {interview|assessment|rejected: [item]}, active = {interview|assessment: [item]}, totals = {...}, sync = str."""
    new, active, t = d["new"], d["active"], d["totals"]
    lines = ["Hiko — daily internship status", f"{now:%A, %B %-d, %Y} · {now:%-I:%M %p}", ""]
    if not any(new[k] for k in NEWS):
        lines += ["No new interview requests, assessments or rejections since the last update.", ""]
    for key, head in (("interview", "NEW INTERVIEW REQUESTS"), ("assessment", "NEW ASSESSMENT REQUESTS"),
                      ("rejected", "NEW REJECTIONS")):
        items = new[key]
        lines.append(f"{head} ({len(items)})" + ("" if items else " — none"))
        if key == "rejected":
            # only Microsoft rejections are named; the rest are counted, never listed (no company, role or email subject)
            shown = [i for i in items if is_listed_rejection(i)]
            lines += _item_lines(shown)
            hidden = len(items) - len(shown)
            if hidden:
                lines.append(f"  • {hidden} {'other ' if shown else ''}rejection{'' if hidden == 1 else 's'} (companies not listed)")
        else:
            lines += _item_lines(items)
        lines.append("")
    if active["interview"] or active["assessment"]:
        lines.append("STILL IN PROGRESS (reported earlier)")
        for key, label in (("interview", "Interviews"), ("assessment", "Assessments")):
            if active[key]:
                names = ", ".join(sorted({i["company"] for i in active[key]}))
                lines.append(f"  • {label}: {len(active[key])} — {names}")
        lines.append("")
    lines += ["TOTALS",
              f"  Applications submitted: {t['submitted']} ({t['submitted_24h']} in the last 24 hours)",
              f"  Waiting to hear back: {t['waiting']} · Assessments: {t['assessment']} · Interviews: {t['interview']} · "
              f"Rejected: {t['rejected']}",
              f"  Needs Me (waiting on you): {t['needs_me']}", "",
              f"Email check: {d['sync']}",
              f"Dashboard (on your Mac): http://{DASHBOARD_HOST}:{DASHBOARD_PORT}"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- what is new since the last digest
def _last_sent_cutoff(c) -> str | None:
    r = c.execute("SELECT MAX(COALESCE(collected_at, claimed_at)) FROM digest_runs WHERE status='sent'").fetchone()
    return r[0] if r and r[0] else None


def baseline_if_first(c, now_utc: datetime):
    """First digest ever: outcomes older than 24 h were already visible on the dashboard -> don't announce them as new."""
    # (today's own 'sending' claim row is written before this runs, so only a previously SENT digest counts)
    if c.execute("SELECT 1 FROM digest_runs WHERE status='sent' LIMIT 1").fetchone() or \
            c.execute("SELECT 1 FROM digest_reported LIMIT 1").fetchone():
        return
    cutoff = (now_utc - timedelta(hours=24)).isoformat(timespec="seconds")
    c.execute("INSERT OR IGNORE INTO digest_reported SELECT id, outcome, ? FROM jobs WHERE status IN ('APPLIED','MANUALLY_APPLIED') "
              "AND outcome IN ('interview','assessment','rejected') AND COALESCE(outcome_updated_at,'') < ?", (db.now(), cutoff))


def collect(c, now_utc: datetime) -> dict:
    jobs = {r["id"]: dict(r) for r in c.execute(
        "SELECT id, company, title, outcome, outcome_note, outcome_updated_at, applied_at, status FROM jobs "
        "WHERE status IN ('APPLIED','MANUALLY_APPLIED')")}
    reported = {(r[0], r[1]) for r in c.execute("SELECT job_id, outcome FROM digest_reported")}
    cutoff = _last_sent_cutoff(c) or (now_utc - timedelta(hours=24)).isoformat(timespec="seconds")
    new: dict[str, list[dict]] = {k: [] for k in NEWS}
    announce: set[tuple[int, str]] = set()
    covered: set[tuple[int, str]] = set()      # (job, outcome) listed as new in this digest

    # 1) e-mail threads classified since the previous digest (a 2nd interview invite for the same job counts again)
    from email_tracker import guess_company, ignore_rules, ignored_by, own_addresses, self_or_digest
    own = own_addresses()
    removed = {k for (k,) in c.execute("SELECT msg_key FROM invite_reviews WHERE decision='removed'")}
    rules = ignore_rules(c)
    senders = dict(c.execute("SELECT msg_key, sender FROM email_senders"))
    for key, ids, outcome, subject, mail_date in c.execute(
            "SELECT msg_key, job_ids, outcome, subject, mail_date FROM email_outcomes WHERE outcome IN ('interview','assessment','rejected') "
            "AND processed_at > ? ORDER BY processed_at", (cutoff,)).fetchall():
        if self_or_digest(senders.get(key, ""), subject or "", own):
            continue                    # an earlier digest / your own email: never news (no digest-counts-itself loop)
        linked = json.loads(ids or "[]")
        if not linked and outcome in ("interview", "assessment"):
            if key in removed:          # you removed it on the dashboard: not news
                continue
            if rules and ignored_by({"subject": subject or "", "sender": senders.get(key, ""),
                                     "company": guess_company(subject or "")}, rules):
                continue                # matches a sender / company / subject you chose to ignore
            # an invite no tracked application matched (applied elsewhere / different company name): still news
            new[outcome].append({"company": guess_company(subject or ""), "title": "not linked to a tracked application",
                                 "subject": (subject or "")[:120], "when": mail_date or ""})
            continue
        hit = [jobs[i] for i in linked if i in jobs]
        hit = [j for j in hit if not (j.get("outcome_note") or "").startswith("set by you")]
        if not hit:
            continue
        # an email that couldn't name the role (several applications at one company): one item, not one per role
        title = hit[0]["title"] if len(hit) == 1 else f"one of your {len(hit)} applications (email didn't name the role)"
        if all(j["outcome"] != outcome for j in hit):
            continue    # a later email moved the job on (e.g. interview invite, then rejection): don't report stale news
        new[outcome].append({"company": hit[0]["company"], "title": title, "subject": (subject or "")[:120], "when": mail_date or ""})
        for j in hit:
            covered.add((j["id"], outcome))
            announce.add((j["id"], outcome))

    # 2) jobs whose current outcome was never announced (e.g. set by an older sync), minus the threads above
    for j in jobs.values():
        o = j["outcome"]
        if o in NEWS and (j["id"], o) not in reported and (j["id"], o) not in covered:
            announce.add((j["id"], o))      # mark manual ones too, so they never pop up later
            if (j.get("outcome_note") or "").startswith("set by you"):
                continue
            covered.add((j["id"], o))
            subj = (j.get("outcome_note") or "").split(" · ")[0][:120]
            new[o].append({"company": j["company"], "title": j["title"], "subject": subj, "when": _when(j["outcome_updated_at"])})

    fresh_ids = {k: {i for (i, o) in covered if o == k} for k in NEWS}
    active = {k: [j for j in jobs.values() if j["outcome"] == k and j["id"] not in fresh_ids[k]] for k in ("interview", "assessment")}
    day_ago = (now_utc - timedelta(hours=24)).isoformat(timespec="seconds")
    cnt = lambda o: sum(1 for j in jobs.values() if j["outcome"] == o)
    totals = {"submitted": len(jobs), "submitted_24h": sum(1 for j in jobs.values() if (j["applied_at"] or "") > day_ago),
              "waiting": cnt("waiting"), "assessment": cnt("assessment"), "interview": cnt("interview"), "rejected": cnt("rejected"),
              "needs_me": c.execute("SELECT COUNT(*) FROM jobs WHERE status='NEEDS_YOU'").fetchone()[0]}
    return {"new": new, "active": active, "totals": totals, "announce": sorted(announce)}


def mark_reported(c, announce):
    c.executemany("INSERT OR IGNORE INTO digest_reported VALUES (?,?,?)", [(i, o, db.now()) for i, o in announce])


# ---------------------------------------------------------------- once-per-day claim
def today() -> str:
    return datetime.now(db.LOCAL_TZ).date().isoformat()


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claim(c, day: str, pid: int | None = None, stale_min: int = HEARTBEAT_STALE_MIN, retry_failed_min: int = 30) -> bool:
    """Atomically take `day`'s slot for process `pid`. Never when that day is already sent; never while another live
    process holds a fresh claim; a crashed/rebooted holder (dead pid or stale heartbeat) is taken over; a failed day
    is retried after `retry_failed_min` minutes. Takeovers are compare-and-swap on the old row, so two runs that
    start together (6:00 calendar event + 5-minute tick + dashboard) can never both win."""
    pid = pid or os.getpid()
    now = db.now()
    if c.in_transaction:
        c.commit()
    c.execute("BEGIN IMMEDIATE")          # serialise claimers across processes
    if c.execute("INSERT OR IGNORE INTO digest_runs (day, status, claimed_at, pid) VALUES (?, 'sending', ?, ?)",
                 (day, now, pid)).rowcount:
        c.commit()
        return True
    row = c.execute("SELECT status, claimed_at, pid FROM digest_runs WHERE day=?", (day,)).fetchone()
    st, at, holder = row[0], row[1], row[2]
    age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds() / 60 if at else 1e9
    take = (st == "failed" and age_min >= retry_failed_min) or \
           (st == "sending" and (not pid_alive(holder) or age_min >= stale_min) and holder != pid)
    ok = take and bool(c.execute("UPDATE digest_runs SET status='sending', claimed_at=?, pid=?, note=NULL "
                                 "WHERE day=? AND status=? AND claimed_at IS ?", (now, pid, day, st, at)).rowcount)
    c.commit()
    return ok


def heartbeat(c, day: str, pid: int | None = None):
    """Keep our 'sending' claim fresh while we wait for the browser / sync / send."""
    c.execute("UPDATE digest_runs SET claimed_at=? WHERE day=? AND status='sending' AND pid=?", (db.now(), day, pid or os.getpid()))


def finish(c, day: str, status: str, subject: str = "", method: str = "", note: str = "", collected_at: str | None = None):
    c.execute("UPDATE digest_runs SET status=?, sent_at=?, subject=?, method=?, note=?, collected_at=COALESCE(?, collected_at) "
              "WHERE day=?", (status, db.now() if status == "sent" else None, subject, method, note[:300], collected_at, day))


def sent_today(c, day: str) -> bool:
    r = c.execute("SELECT status FROM digest_runs WHERE day=?", (day,)).fetchone()
    return bool(r and r[0] == "sent")


def is_due(now_local: datetime, cfg: dict) -> bool:
    """At/after today's send time (default 06:00), any time later the same day (no evening cutoff by default)."""
    start = now_local.replace(hour=int(cfg["hour"]), minute=int(cfg["minute"]), second=0, microsecond=0)
    return bool(cfg.get("enabled", True)) and start <= now_local and now_local.hour < int(cfg.get("latest_hour", 24))


def scheduled_gate(now_local: datetime, cfg: dict, state: str | None, online: bool, busy: bool, method: str) -> str | None:
    """Why a scheduled run should NOT try right now (None = go). `state` = today's digest_runs status or None.
    Quiet reasons: the run just exits and the next 5-minute tick / wake / login tries again."""
    if not is_due(now_local, cfg):
        return "not due"
    if state == "sent":
        return "already sent today"
    if not online:
        return "offline (just woke / no network yet)"
    if busy and method != "smtp":
        return "browser busy with another Hiko run"
    return None


def today_state(day: str) -> str | None:
    """Read-only look at today's row (no schema writes on the 5-minute fast path)."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True, timeout=10)
        try:
            r = con.execute("SELECT status FROM digest_runs WHERE day=?", (day,)).fetchone()
        finally:
            con.close()
        return r[0] if r else None
    except sqlite3.Error:
        return None


def online(host: str = "mail.google.com", timeout: float = 3.0) -> bool:
    import socket
    try:
        socket.create_connection((host, 443), timeout=timeout).close()
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- sending
def bot_busy() -> bool:
    r = subprocess.run(["pgrep", "-f", BOT_PROCS], capture_output=True, text=True)
    return bool(r.stdout.strip())


def smtp_password(account: str) -> str | None:
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.rstrip("\n") if r.returncode == 0 and r.stdout.strip() else None


def pick_method(cfg: dict, to: str) -> str:
    m = cfg.get("method", "auto")
    if m == "auto":
        return "smtp" if smtp_password(to) else "gmail_web"
    return m


def send_smtp(to: str, subject: str, body: str):
    pw = smtp_password(to)
    if not pw:
        raise RuntimeError(f"no App Password in the Keychain (service {KEYCHAIN_SERVICE})")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = to, to, subject
    msg.set_content(body)
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
        s.starttls()
        s.login(to, pw)
        s.send_message(msg)


async def _sent_since(tab, subject: str, since_epoch: int) -> bool:
    from email_tracker import _search
    rows = await _search(tab, f'in:sent after:{since_epoch} subject:"{subject}"')
    return any(subject.lower()[:40] in (r.get("subject") or "").lower() for r in rows)


async def _digest_sent_today(tab, midnight_epoch: int) -> str | None:
    from email_tracker import _search
    q = ('in:sent after:%d {subject:"Good News: Job application and" subject:"Internship status: Some Assessment been requested" '
         'subject:"Just Normal Internship status of the day"}' % midnight_epoch)
    for r in await _search(tab, q):
        if DIGEST_SUBJECT_RX.match((r.get("subject") or "").strip()):
            return r["subject"]
    return None


async def _discard_draft(tab):
    """Remove the compose draft Gmail auto-saved for a send that failed, so failed attempts don't pile up in Drafts."""
    try:
        btn = tab.locator("div[role=button][aria-label^='Discard draft']:visible, div[role=button][data-tooltip^='Discard draft']:visible").first
        if await btn.count():
            await btn.click()
            await tab.wait_for_timeout(1_500)
    except Exception:
        pass


async def send_gmail_web(to: str, subject: str, body: str, since_epoch: int, midnight_epoch: int | None = None) -> str:
    """Compose + send from the logged-in Gmail (headless, the bot's own browser profile); confirmed in Sent."""
    from playwright.async_api import async_playwright
    from ats.core import Blocked
    from ats.email_verify import GMAIL_URL, SESSION_EXPIRED
    from browser import open_context
    async with async_playwright() as p:
        ctx = await open_context(p, headless=True)
        try:
            tab = await ctx.new_page()
            earlier = await _digest_sent_today(tab, midnight_epoch) if midnight_epoch else None
            if earlier or await _sent_since(tab, subject, since_epoch):
                return "ALREADY_SENT"          # an earlier attempt today went through: record it, send nothing
            await tab.goto(f"{GMAIL_URL}?view=cm&fs=1&tf=1&to={quote(to)}&su={quote(subject)}&body={quote(body)}",
                           wait_until="domcontentloaded")
            if "mail.google.com" not in tab.url:
                raise Blocked(SESSION_EXPIRED)
            send = tab.locator("div[role=button][data-tooltip^='Send']:visible, div[role=button][aria-label^='Send']:visible").first
            await send.wait_for(state="visible", timeout=45_000)
            subj = tab.locator("input[name=subjectbox]:visible").first
            if await subj.count() and (await subj.input_value()).strip() != subject:
                raise RuntimeError("compose window did not take the subject")
            # the recipient must have turned into a chip before Send does anything (clicking too early is a silent no-op)
            try:
                await tab.locator("[data-hovercard-id]:visible").first.wait_for(state="visible", timeout=15_000)
            except Exception:
                pass
            await tab.wait_for_timeout(2_000)
            sent_toast = tab.get_by_text(re.compile(r"^\s*Message sent", re.I)).first
            toast = False
            for attempt in range(2):          # 2nd click only if the 1st visibly did nothing (compose still open, no toast)
                if attempt and not await send.is_visible():
                    break
                await send.click()
                try:
                    await sent_toast.wait_for(state="visible", timeout=15_000)
                    toast = True
                    break
                except Exception:
                    continue
            if not toast and await send.is_visible():
                await _discard_draft(tab)
                raise RuntimeError("Send did nothing in Gmail (draft discarded)")
            for _ in range(4):
                await tab.wait_for_timeout(3_000)
                if await _sent_since(tab, subject, since_epoch):
                    return "confirmed in Sent"
            if toast:
                return "Gmail showed “Message sent” (not yet visible in Sent search)"
            raise RuntimeError("Gmail never confirmed the send")
        finally:
            await ctx.close()


async def sync_outcomes(cfg: dict) -> str:
    """Refresh interview / assessment / rejection outcomes from Gmail first (window covers any days the Mac was off).
    Uses the email-check profile, so an application run holding the main browser doesn't stop it; if an on-demand
    check is in progress it waits for that one (up to 5 minutes) and then checks again."""
    if not cfg.get("sync_first", True):
        return "Gmail sync turned off (data/digest.json)"
    import email_tracker, mail_check
    try:
        st = await email_tracker.sync_standalone(log=lambda m: log(m if not m.startswith("[mail] #") else "[mail] status change"),
                                                 trigger="digest", wait=300)
        return (f"Gmail synced at {datetime.now(db.LOCAL_TZ):%-I:%M %p} ({st['emails']} application emails read, "
                f"{st['changed']} status change(s))")
    except mail_check.MailCheckBusy:
        return "Gmail sync skipped — an email check was still running (statuses as of its result)"
    except Exception as e:
        return f"Gmail sync failed ({type(e).__name__}: {str(e)[:120]}) — statuses as of the last successful sync"


async def run(mode: str, cfg: dict) -> int:
    now_local = datetime.now(db.LOCAL_TZ)
    day = now_local.date().isoformat()
    if mode == "scheduled":
        # fast path (every 5 minutes, at login, on wake): read-only checks first, quiet exit unless due + unsent
        if not is_due(now_local, cfg) or today_state(day) == "sent":
            return 0
        to = recipient(cfg)
        method = pick_method(cfg, to)
        why = scheduled_gate(now_local, cfg, today_state(day), online(), bot_busy(), method)
        if why:
            return 0
    db.init_db()
    if mode == "preview":
        sync_note = "(preview: Gmail not synced)"
    else:
        with db.connect() as c:
            if not claim(c, day, retry_failed_min=0 if mode == "send" else int(cfg["retry_failed_minutes"])):
                log("digest: already sent today (or another digest is sending)")
                return 0
        try:
            # manual --send waits for a running pipeline / applier to release the shared browser profile
            deadline = time.time() + (60 * int(cfg["wait_busy_minutes"]) if mode == "send" else 0)
            while bot_busy() and time.time() < deadline:
                with db.connect() as c:
                    heartbeat(c, day)
                await asyncio.sleep(30)
            sync_note = await sync_outcomes(cfg)
            with db.connect() as c:
                heartbeat(c, day)
        except BaseException:
            with db.connect() as c:
                finish(c, day, "failed", note="interrupted before sending")
            raise
    now_utc = datetime.now(timezone.utc)
    collected_at = now_utc.isoformat(timespec="seconds")
    with db.connect() as c:
        baseline_if_first(c, now_utc)
        data = collect(c, now_utc)
        if mode == "preview":
            c.rollback()               # preview writes nothing (not even the first-run baseline)
    data["sync"] = sync_note
    subject = select_subject(len(data["new"]["interview"]), len(data["new"]["assessment"]))
    sent_local = datetime.now(db.LOCAL_TZ)
    body = format_body(data, sent_local)
    if mode == "scheduled" and sent_local >= now_local.replace(hour=int(cfg["hour"]), minute=int(cfg["minute"]),
                                                               second=0, microsecond=0) + timedelta(minutes=30):
        body += (f"(Sent at {sent_local:%-I:%M %p}: the first time the Mac was on and online after "
                 f"{int(cfg['hour'])}:{int(cfg['minute']):02d} AM today.)\n")
    if mode == "preview":
        print(f"Subject: {subject}\n\n{body}")
        return 0
    to = recipient(cfg)
    method = pick_method(cfg, to)
    midnight = int(sent_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    if method == "gmail_web" and bot_busy():
        with db.connect() as c:
            finish(c, day, "failed", subject, method, "browser busy with another Hiko run; retrying later")
        log("digest: browser busy — will retry")
        return 3
    counts = {k: len(v) for k, v in data["new"].items()}
    try:
        if method == "smtp":
            send_smtp(to, subject, body)
            how = "smtp"
        else:
            how = await send_gmail_web(to, subject, body, int(now_utc.timestamp()) - 120, midnight)
    except BaseException as e:
        with db.connect() as c:
            finish(c, day, "failed", subject, method, f"{type(e).__name__}: {str(e)[:200]}")
        log(f"digest: SEND FAILED via {method}: {type(e).__name__}: {str(e)[:200]}")
        if not isinstance(e, Exception):
            raise
        return 2
    if how == "ALREADY_SENT":
        with db.connect() as c:
            mark_reported(c, data["announce"])      # that earlier email already carried this news
            finish(c, day, "sent", "(sent earlier today)", method, "found today's digest already in Sent; nothing re-sent",
                   collected_at=collected_at)
        log("digest: today's digest was already in Sent — recorded, not re-sent")
        return 0
    with db.connect() as c:
        mark_reported(c, data["announce"])
        finish(c, day, "sent", subject, method, how, collected_at=collected_at)
    log(f"digest: sent “{subject}” via {method} ({how}); new {counts}")
    return 0


# ---------------------------------------------------------------- launchd
def plist_xml(cfg: dict) -> str:
    """6:00 calendar event (fires on wake if the Mac slept through it) + RunAtLoad (login / power-on) + a 5-minute
    interval (wake, network back, browser free). Every run is idempotent: only the first due+unsent one sends."""
    cal = (f"        <dict><key>Hour</key><integer>{int(cfg['hour'])}</integer>"
           f"<key>Minute</key><integer>{int(cfg['minute'])}</integer></dict>")
    poll = max(60, int(cfg.get("poll_minutes", 5)) * 60)
    py = ROOT / ".venv" / "bin" / "python"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{LABEL}</string>
    <key>ProgramArguments</key>
    <array><string>{py}</string><string>{ROOT / 'digest.py'}</string><string>--scheduled</string></array>
    <key>WorkingDirectory</key><string>{ROOT}</string>
    <key>RunAtLoad</key><true/>
    <key>StartInterval</key><integer>{poll}</integer>
    <key>StartCalendarInterval</key>
    <array>
{cal}
    </array>
    <key>StandardOutPath</key><string>{LOG_DIR / 'digest.launchd.log'}</string>
    <key>StandardErrorPath</key><string>{LOG_DIR / 'digest.launchd.log'}</string>
    <key>ProcessType</key><string>Background</string>
</dict>
</plist>
"""


def install(cfg: dict):
    LOG_DIR.mkdir(exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(plist_xml(cfg))
    dom = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{dom}/{LABEL}"], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", dom, str(PLIST_PATH)], capture_output=True, text=True)
    print("installed" if r.returncode == 0 else f"launchctl bootstrap failed: {r.stderr.strip()}", PLIST_PATH)


def uninstall():
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST_PATH.unlink(missing_ok=True)
    print("uninstalled")


def status(cfg: dict):
    db.init_db()
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True)
    print("LaunchAgent:", "loaded" if r.returncode == 0 else "NOT loaded (python digest.py --install)")
    print(f"Send time: {int(cfg['hour']):02d}:{int(cfg['minute']):02d} New York · enabled: {cfg['enabled']} · "
          f"method: {cfg['method']}")
    with db.connect() as c:
        for row in c.execute("SELECT day, status, method, subject, note FROM digest_runs ORDER BY day DESC LIMIT 5"):  # no recipient
            print("  ", " | ".join(str(x or "") for x in row))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    for flag in ("--preview", "--send", "--scheduled", "--install", "--uninstall", "--status"):
        g.add_argument(flag, action="store_true")
    a = ap.parse_args()
    cfg = load_config()
    if a.install:
        install(cfg)
    elif a.uninstall:
        uninstall()
    elif a.status:
        status(cfg)
    else:
        sys.exit(asyncio.run(run("preview" if a.preview else "send" if a.send else "scheduled", cfg)))

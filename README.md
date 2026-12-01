# Hiko

**Stateful Application & Routing Engine** — a local, human-in-the-loop internship application pipeline
built with Python, Playwright and SQLite.

Hiko scouts new internship listings, rejects roles the candidate is not eligible for, fills and submits
applications on common applicant-tracking systems, and **escalates anything it cannot answer safely to a
"Needs Me" queue instead of guessing**. Every listing is one row in a SQLite database, so runs can stop and
resume at any point and every decision is auditable.

```
Job listings ──► Eligibility & constraint filters ──► Playwright state machine ──┬──► Confirmed submission
 (scout)          (filter.py)                          (applier.py + ats/)         └──► Needs Me (human review)
      └───────────────────────── all state in data/jobs.db (SQLite) ─────────────────────────┘
```

## How it works

| Stage | Module | What happens | Resulting status |
|---|---|---|---|
| Scout | `scraper.py` | Pulls recent listings from the configured source and resolves aggregator links to the employer's real apply page | `NEW` → `RESOLVED` / `DUPLICATE` |
| Filter | `filter.py` | Reads the full job description and applies eligibility constraints (graduation year, class standing, citizenship / export control, sponsorship, unpaid roles). Negation-aware, and every rejection quotes the sentence that caused it | `ELIGIBLE` / `FILTERED_OUT` |
| Apply | `applier.py`, `ats/`, `answers.py` | Routes by ATS, signs in or creates an account, then per page: scan every field → resolve an answer → fill → re-scan and verify → next page → submit → detect the confirmation page | `APPLIED` / `NEEDS_YOU` / `DRY_RUN_READY` |
| Track | `email_tracker.py` | Reads application emails and updates outcomes | `waiting` / `assessment` / `interview` / `rejected` |
| Review | `dashboard.py` | Local FastAPI + htmx dashboard: daily count, Needs Me queue, retry, approve, mark as applied | — |

### Answer resolution (`answers.py`)
Each form field is resolved in this order:
1. **Profile rules**: deterministic mappings from `data/profile.json` (contact details, education, work authorization, availability, …).
2. **User-approved answers**: `approved_answers` in the profile, which are regex-matched question → answer rules, optionally scoped to one employer (`company`) or applied only when a matching option exists (`only_if_option`).
3. **Guarded prediction**: a small set of low-risk generalizations (e.g. "have you worked for this company before?"). It never predicts answers to criminal-history, clearance, salary, essay or open-ended questions, and it only answers when a matching option exists.

If none of these produce a safe answer for a **required** field, the job stops on that page and goes to
**Needs Me** with the exact question (and the available options). The page is never half-filled with a
guess. Once you answer it, save the answer as an approved rule and press **Retry**.

### Guardrails
* Runs headless by default (`APPLY_HEADLESS = True`, `VISIBLE_PASS = False`), so no browser windows steal focus.
* CAPTCHAs are never solved. They go straight to Needs Me, and a CAPTCHA after Submit is reported as "not confirmed — do not resubmit".
* A job is marked `APPLIED` only after a confirmation page is detected.
* There's a daily live-submission cap (`DAILY_LIVE_CAP`) and duplicate-role detection.
* New site types submit live only after you approve them from a dry-run screenshot (`applier.py --approve <site>`).
* Stale values in saved portal drafts are detected and replaced (`override_prefill`).
* Portal passwords live in the macOS Keychain, never in files or logs.

### Supported sites
Greenhouse, Lever and Ashby (single page); Workday, iCIMS, Oracle Recruiting Cloud and generic multi-page
career portals (`ats/wizard.py`); "Continue with Google" SSO; emailed verification codes via a Gmail tab in the
same browser profile (`ats/email_verify.py`). LinkedIn Easy Apply is intentionally not automated.

## Setup

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv -r requirements.txt
.venv/bin/playwright install chromium          # fallback; by default the installed Google Chrome is used

cp data/profile.example.json data/profile.json  # then replace every REPLACE_ME / example value with your own
mkdir -p resumes && cp /path/to/your_resume.pdf resumes/master_resume.pdf

./run.sh login    # opens Chrome once: sign in to the job aggregator, Google and Gmail, then close the window
```

Store the shared portal password (used for Workday / iCIMS / other portal accounts) in the macOS Keychain:
```bash
security add-generic-password -U -s freshman-intern-bot-portal -a your-email@example.com -w
.venv/bin/python secrets_store.py   # prints FOUND / MISSING
```

`data/profile.json`, `resumes/`, `data/jobs.db`, `browser_session/` and `logs/` are git-ignored. They hold
your personal data, sessions and application history, and must never be committed.

## Usage

```bash
./run.sh              # live run: scout → filter → apply (approved site types only, capped per day)
./run.sh dry-run      # fill forms but never submit
./run.sh dashboard    # http://127.0.0.1:8000
./run.sh test         # filter edge-case tests

.venv/bin/python applier.py --job 42 [--dry-run]   # (re)try one job
.venv/bin/python applier.py --ids 12,34 --live     # retry several jobs
.venv/bin/python applier.py --approve workday      # allow live submits on a site type
.venv/bin/python email_tracker.py                  # sync outcomes from email
```

Only one process can use the browser profile at a time, so don't run two pipelines at once. The dashboard
can also start a run automatically every few hours.

## Configuration
* `config.py`: source categories, time window, per-run limits, daily cap, headless/visible behavior, approved site types.
* `filter.py`: eligibility rules; edge cases live in `tests/test_filter.py`.
* `answers.py`: question → profile mapping, approved-answer engine and guarded prediction.
* `data/profile.json` (from `profile.example.json`): the candidate's facts, preferences, essay templates and approved answers.

## Project layout
```
pipeline.py        scout → resolve → filter → apply → email sync
scraper.py         listing source + link resolution
filter.py          eligibility / constraint filter
applier.py         job routing, live/dry-run, confirmation detection
answers.py         field → answer resolution
ats/               per-ATS adapters (core form engine, wizard, workday, icims, oracle, sso, captcha, email codes)
dashboard.py       FastAPI dashboard (templates/)
email_tracker.py   outcome tracking from the inbox
db.py, config.py   SQLite schema and settings
```

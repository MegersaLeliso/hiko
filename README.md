<p align="center">
  <img src="assets/banner.png" alt="Hiko — Student Internship Application &amp; Tracking Copilot" width="100%">
</p>

# Hiko

**Find · Apply · Grow.** A local, human-in-the-loop internship application pipeline for college students, built
with Python, Playwright, FastAPI and SQLite.

## Overview

Hiko finds new internship listings, drops the ones the student is not eligible for, builds a **tailored one-page
résumé for each application**, fills and submits forms on common applicant-tracking systems, and tracks what
happens next from the student's email. Its goal is fewer, correct applications rather than volume: anything it
cannot answer safely goes to a **Needs Me** queue instead of being guessed.

Hiko is built around an early-career student's real constraints:

* **Class year.** The filter reads each job description for graduation-year and class-standing requirements
  ("junior or senior standing", "rising seniors", "class of 2027") and keeps roles open to freshmen, underclassmen
  or all years. Freshman-targeted programs rank higher. Today's rules are tuned for a freshman profile.
* **Domestic or international.** The profile records citizenship and work authorization. For an `F-1` student it
  answers "have you used CPT/OPT before?" only from `prior_cpt_opt_used` in the profile, and the filter rejects listings that require citizenship or
  clearance or say they do not accept CPT/OPT/F-1. Right-to-work, permanent-authorization and
  sponsorship questions always go to Needs Me. The Visa / Auth group there lets the student answer them job by job.
  An answer is used only for that question on that job, unless the student ticks the box to copy it to other jobs pending
  right then with the identical question (same wording and options; never permanent-authorization or job-dependent
  questions, never over an answer given on that job). Later jobs always ask again, and no option claiming permanent or unrestricted authorization is
  ever picked.
* **Answer provenance.** Every form answer comes from the profile, a rule the student approved, or a small set of
  guarded low-risk predictions, and the applier logs where each answer came from. The résumé tailor only
  selects and reorders approved bullets; it never writes new text.
* **Needs Me vs. Applied.** The dashboard has two main tabs. **Needs Me** holds every job waiting on the student,
  with the exact blocking question. **Applied** holds confirmed submissions and their outcomes (waiting,
  assessment, interview, rejected).

```
intern-list ───┐                                  ┌─► tailored résumé (PDF + DOCX, verified)
Simplify ──────┤                                  │
               ├─► dedupe ─► eligibility filter ──┤
Underclassmen ─┤   + rank    (job description)    │
Shelf ─────────┘                                  └─► Playwright form engine ──┬─► confirmed submission ─► Applied
                                                                               └─► Needs Me (human review)
            all state in data/jobs.db (SQLite) · dashboard at http://127.0.0.1:8000
```

## Key features

* **Student profile.** `data/profile.json` (personal details, education and class standing, work authorization,
  EEO choices, form preferences) and `data/candidate.json` (verified skills, projects and approved bullets) are
  made from the `*.example.json` templates. All form answers and résumés come from these two files.
* **Four job sources**: intern-list.com, the SimplifyJobs Summer 2027 list, the Underclassmen Opportunities list, and
  public Greenhouse / Lever / Ashby / SmartRecruiters job boards from the Shelf company registry. Every source is
  deduplicated against the others and ranked, and each can be switched off in `SOURCES`.
* **Eligibility filter** that quotes the sentence behind every rejection, with a dashboard override.
* **Tailored, verified résumés**: one page, truth-checked against `candidate.json`, never uploaded if verification fails.
* **Needs Me queue** with filter chips (Questions, Sign-in/CAPTCHA, Visa/Auth, Other), Retry, ✓ Applied and Dismiss.
* **Application tracking**: Gmail is read for interview, assessment and rejection emails; a 6:00 AM daily digest
  summarizes them.
* **Dry-run vs. Live**: a dashboard switch, live submits only on approved site types, a daily cap, and duplicate-role detection.
* **Supported sites**: Greenhouse, Lever, Ashby, Workday, iCIMS, UKG, Oracle Recruiting Cloud, SuccessFactors and
  generic multi-page portals. LinkedIn Easy Apply is intentionally not automated.

## How it works

### Job discovery & filtering

| Stage | Module | What happens | Status |
|---|---|---|---|
| Scout: intern-list | `scraper.py` | Reads intern-list.com's category views, keeps listings from the last `DAYS_WINDOW` days, and resolves aggregator links to the employer's apply page | `NEW` → `RESOLVED` / `DUPLICATE` |
| Scout: Simplify | `simplify_source.py` | Ingests [SimplifyJobs/Summer2027-Internships](https://github.com/SimplifyJobs/Summer2027-Internships) (`listings.json`, ETag-cached) | `RESOLVED` / `FILTERED_OUT` |
| Scout: Underclassmen | `underclassmen_source.py` | Ingests [cjxsez/underclassmen-opportunities](https://github.com/cjxsez/underclassmen-opportunities) (`listings.json`, ETag-cached; inactive or hidden entries skipped) | `RESOLVED` / `FILTERED_OUT` |
| Scout: Shelf | `shelf_source.py` | Reads the [ggambhirdev/shelf](https://github.com/ggambhirdev/shelf) company registry (`companies.yaml`, ETag-cached) and polls each company's public Greenhouse / Lever / Ashby / SmartRecruiters board API | `RESOLVED` / `FILTERED_OUT` |
| Filter | `filter.py` | Reads the full job description and applies the candidate's constraints | `ELIGIBLE` / `FILTERED_OUT` |

**Simplify ingest** (enabled with `SOURCES["simplify_summer2027"]`):
* **Keeps** only listings that are active, Summer 2027 (or term "N/A", where the description decides the season), posted within `SIMPLIFY_DAYS_WINDOW` days, and in `SIMPLIFY_CATEGORIES` (Software and AI/ML/Data by default).
* **Deduplicates** on the Simplify id, then the cleaned apply URL (tracking parameters stripped; Lever/Ashby form links mapped to the posting page so the filter reads the real description), then company + title. A role already found elsewhere gets a Simplify attribution instead of a second row.
* **Turns Simplify's flags into rejection reasons:** 🛂 no sponsorship, 🇺🇸 citizenship required, and 🎓 advanced degree only (unless `SIMPLIFY_ALLOW_ADVANCED`). Each one can be overridden from the dashboard.
* **Ranks** what's left, favoring fresh postings, freshman/underclass titles, core software titles, skill matches and reliable ATS hosts. Only the top `SIMPLIFY_FILTER_LIMIT` descriptions are read per run, and each rank is updated with the tailoring match once the description is known.
* **Logs** each fetch in the `source_runs` table.

**Shelf ingest** (enabled with `SOURCES["shelf"]`):
* Shelf publishes a company → job-board registry rather than a list of postings, so Hiko polls the boards itself.
  Workday, Gem and other non-documented APIs are not polled (`SHELF_ATS`).
* **Bounded load:** at most `SHELF_MAX_COMPANIES_PER_RUN` boards per run (stalest first), none re-polled within
  `SHELF_REFRESH_HOURS`, at most `SHELF_CONCURRENCY_PER_ATS` requests in flight per ATS, and a pause after each request.
  Boards Shelf marks `unresponsive` are skipped; failing boards are logged and retried on a later run.
* **Keeps** only intern / co-op / apprentice titles in the software and data lane (freshman programs always), posted
  within `SHELF_DAYS_WINDOW` days.
* **Deduplicates** by the posting's ATS identity (Greenhouse job id, Lever/Ashby posting id, SmartRecruiters id), so
  the same job matches across custom career domains and `/apply` links; then by company + title.
* **Ranks** with the Simplify ranking; only the top `SHELF_FILTER_LIMIT` descriptions are read per run.

**Eligibility filter**, applied to every source:
* **What it checks:** graduation year and class standing, citizenship / U.S.-person / clearance, visa sponsorship, location (U.S. only), season, unpaid roles, and role fit.
* **How it decides:** rules are negation-aware, and every rejection quotes the sentence that caused it.
* **Duplicates:** the applier also refuses to apply to the same company + role twice.

### Tailored résumé generation

Modules: `tailor.py` (plan), `resume_render.py` (render + verify), `resumes_db.py` (history). The source of truth
is `data/candidate.json`, made from `data/candidate.example.json` and git-ignored. It holds verified skills
(each citing evidence), projects, experience, leadership and coursework, with bullets written verbatim and
marked approved.

**Building the plan (`tailor.py`)** is deterministic: it selects and reorders, and never writes new text.
1. Splits the description into required / preferred / other sections, then matches canonical skills and role tags (backend, data, ML, IT, …).
2. Orders skills by relevance, breaking ties by their order in `candidate.json`. This never depends on hash or set order, so the same job always produces the same résumé, and a test checks this across separate processes.
3. Orders projects and entries with a stable sort: by relevance, ties in `candidate.json` order. Sections listed in the optional `"fixed_order"` (e.g. `["projects", "leadership"]`) always keep their `candidate.json` order.
4. Uses only approved bullets. Planned courses go on their own line labeled with their term (e.g. "Spring 2027 Coursework"), or are left out with `"show_planned_coursework": false` in `education`; visa details are never printed. Set `"gpa": "4.0/4.0"` in `education` to print your GPA on its own line above the coursework (leave it empty to omit it). Application forms use `education.gpa` in `data/profile.json`, so set the same GPA in both files (forms get "4.0/4.0" in a plain text box, and "4.0" where only a number fits or the form states the scale): if the résumé would show a GPA the profile doesn't have, required GPA questions go to Needs Me.
5. Escalates to Needs Me instead of tailoring when there's no usable description, a hard requirement isn't met (years of experience, "must have" a missing skill), or required skills are missing with none of the candidate's named.

**Rendering (`resume_render.py`):**
* **PDF:** HTML printed by Chrome, ATS-friendly, Times New Roman, one column, real "•" bullets in the text layer.
* **Dates** are copied exactly from `candidate.json`, which uses the format `Month YYYY - Present` (e.g. `September 2026 - Present`).
* **Links:** full URLs are printed as plain text, so they can be copy-pasted, and are clickable: header links on their own line, project links next to the project name.
* **Exactly one page:** it uses the roomiest layout that fits, tightening size and spacing within readable limits, then trims non-metric bullets before metric ones.
* **DOCX:** a matching file built with python-docx (same font, real Word hyperlinks).

**Verification** runs before any upload. A file that fails is never used.
* **Layout and integrity:** 1 page; every skill, bullet and date matches `candidate.json` exactly (truth check); no invented skills or text.
* **Text extraction:** pypdf, pdfminer and poppler's `pdftotext` (if installed) each find every bullet with a "• " marker, intact dates, and no backslashes or hidden characters.
* **Links and fonts:** all header and project URLs are printed unbroken in the PDF, and clickable in the PDF and the DOCX; only the intended font is embedded.

**Modes** (`TAILOR_MODE` in `config.py`):

| Mode | Behavior |
|---|---|
| `off` | Always uploads `resumes/master_resume.pdf`. |
| `shadow` | Builds and records the tailored files, but uploads the master. |
| `on` | Uploads the tailored PDF. A build failure, verification failure or escalation sends the job to **Needs Me**. There is **no silent fallback** to the master. |

**Upload check:** the page must show the uploaded file name, which is strict for tailored files. A file
already attached for the job is kept rather than re-uploaded, because some portals re-parse an upload and wipe
fields.

**History:** each build is stored in `resume_versions` (mode, sha256, matched skills, missing skills,
escalation, upload verified) and as `resumes/generated/<job id>/` (PDF, DOCX, `plan.json`).

**Fallbacks are explicit, never automatic:**
* **Use master:** a per-job choice that uploads `resumes/master_resume.pdf` instead (or set `TAILOR_MODE = "off"` for all jobs).
* **Regenerate:** rebuilds and re-verifies the tailored files on demand, for example after you edit `candidate.json`; then press Retry.
* **Use tailored:** returns a job to the tailored résumé.

All three, plus PDF/DOCX download and the match details (matched and missing skills, escalation), are in each job's
résumé "⋯" menu on the dashboard.

```bash
.venv/bin/python resume_render.py --job 42 57     # build + verify for specific jobs
```

### Execution, triage & the dashboard

**Dry-run vs. Live:**
* **Dry-run** fills every form but never submits. The job becomes `DRY_RUN_READY` with a screenshot.
* **Live** submits clean forms, but only on approved site types. Greenhouse, Lever and Ashby are approved by default; others are approved from a dry-run screenshot (`applier.py --approve <site>`).
* A job is `APPLIED` only after a confirmation page or dialog is detected.

**Answer resolution (`answers.py`)**, in this order:
1. Profile rules from `data/profile.json`.
2. User-approved answers (`approved_answers`: regex rules, optionally scoped by company or present option).
3. A guarded prediction for a few low-risk questions.

If none of these gives a required field a safe answer, the job stops and goes to Needs Me with the exact
question. Answer it there (Needs Me → Questions) and press **Save and queue**, or save it as an approved rule and press **Retry**.

**Your saved answers (`question_queue.py`)** come after the rules and predictions and before the AI helper:
* Required checkboxes and consents show their full text; Hiko ticks one only after you choose "Tick this box".
* An answer belongs to that job unless you choose "Reuse this answer for this exact question everywhere". It is then used only where
  the text, the kind of field and the options are all the same. An answer saved on the job itself wins.
* The Questions group lists your reusable answers, with a Delete button for each.
* Work-authorization, visa, citizenship and export-control questions are refused here, and so are ID numbers and passwords.

**↻ Re-run all** leaves alone jobs that are closed, possibly submitted, behind a CAPTCHA, on a locked or already existing account, on
LinkedIn or not eligible, and says how many of each it skipped.

**Excluded companies** (`EXCLUDED_COMPANIES` in `config.py`) are never applied to: new listings go straight to Filtered
out, and Retry and Override refuse them. After adding a company, `python exclusions.py` lists its queued jobs and `--yes` moves them.

**Goes to Needs Me (never guessed):**
* Unanswered questions.
* Right-to-work, permanent-authorization, sponsorship and OPT-extension questions (unless the profile says U.S. citizen / permanent resident), even if a saved draft already filled them in.
* Weekly hours and earliest start date, unless the job is clearly a U.S. summer internship.
* CAPTCHAs and unknown sign-in pages.
* Required fields that won't stay filled.
* Unknown dialogs at Submit.
* Résumé tailoring escalations.
* "No confirmation after Submit", flagged *do not resubmit*.

**Limits:** `DAILY_LIVE_CAP` live submissions per day (New York time), `MAX_APPLY_PER_RUN` per run, and
duplicate-role detection. The dashboard can start a run every few hours (`data/autorun.json`), and it never
overlaps another bot process.

**Tracking:** statuses live in `jobs.db`. `email_tracker.py` reads application emails and sets the outcome
(waiting, assessment, interview, rejected); you can also set it by hand.

**Daily digest** (`digest.py`): one email to you every morning at **6:00 AM** (New York), even on quiet days.
* Subject: new interview request(s) → "Good News: Job application and N interview request(s) here"; else a new
  assessment → "Internship status: Some Assessment been requested"; else "Just Normal Internship status of the day".
* Body: new interviews / assessments / rejections since the previous digest, items still in progress, and totals
  (submitted, waiting, rejected, Needs Me). Rejections are named only for Microsoft; all others appear as a count
  (e.g. "3 other rejections"). Each (job, outcome) is announced once (`digest_reported`); outcomes you
  set by hand are never announced as new. It syncs Gmail first, over a window that covers days the Mac was off.
* Sending: from your logged-in Gmail in the bot's headless browser (no password stored), or SMTP with a Gmail App
  Password in the Keychain (`security add-generic-password -U -s hiko-digest-smtp -a <your Gmail> -w`).
  Settings: `data/digest.json` (git-ignored; send time, recipient, method). Exactly one email per day (`digest_runs`).
* Schedule: sends the **first time each calendar day (New York time) that it is at/after 6:00 AM and the Mac is on,
  logged in and online**: 6:00 sharp when awake, otherwise right after login / wake / power-on (7:00, 8:00, even
  11 PM; no evening cutoff). The LaunchAgent (`python digest.py --install`) fires at login (`RunAtLoad`), at 6:00
  (a 6:00 slept through fires on wake), and every 5 minutes; a run that isn't due exits in a fraction of a second.
  The dashboard is a backup trigger and holds new pipeline runs (max 45 min) until the day's digest is out.
* Once per day: each day has one `digest_runs` row that a run must claim first (atomic; a crashed or rebooted
  holder is taken over, a live one never doubled; a failed send is retried after 30 min). Before a Gmail send it
  checks Sent for a digest already sent today, so a crash between sending and recording can't send twice.
  Nothing sends while the Mac is fully off; to have it wake itself: `sudo pmset repeat wakeorpoweron MTWRFSU 05:55:00`.

**Dashboard** (`dashboard.py`, FastAPI + htmx, `templates/`, `static/hiko.css`):
* **Dark top band:** the all-caps **HIKO** wordmark (tracked bold caps with a small orange diamond mark), the Dry-run/Live control (it doubles as the "nothing submits" warning), the next auto-run, Run now, today's progress toward the cap with a small 7-day chart, "N ready · switch to Live" in dry mode, the last-run log, and the **Needs Me** / **Applied** tabs (Filtered out is a text link).
* **Light body:** search; Needs Me filter chips (Questions, Sign-in/CAPTCHA, Visa/Auth, Other); rows with a 2-line blocker preview ("more" shows the full text and applier log) and actions **Open ↗**, Retry, ✓ Applied, ⋯ Dismiss; Applied outcome filters, color-coded outcome selectors and Sync email; and an Override button on filtered jobs.

**Guardrails:**
* Headless by default (`APPLY_HEADLESS`), with no visible windows (`VISIBLE_PASS = False`).
* CAPTCHAs are never solved by Hiko. **Solve it now** on a Sign-in / CAPTCHA job opens one visible Chrome window for that job:
  you clear the CAPTCHA, login or MFA step, Hiko notices and fills in the rest in the current Dry-run / Live mode (`handoff.py`).
  It waits `HANDOFF_TIMEOUT_S` (10 minutes) per step, can be cancelled, and is never offered for a possibly submitted job.
  No other run opens a window.
  * **On the dashboard:** one click starts it. The button says whether it is Live ("Live: submits") or Dry-run; a page that still showed
    Dry-run can't start a Live hand-off. The card, and a bar above the lists on every tab, show the step, the elapsed time and Cancel.
    "I've finished it: resume" is for when Hiko doesn't notice by itself; a CAPTCHA that is still there is not skipped.
  * **Filled first, then you:** on an application form Hiko fills everything it can (profile, résumé, saved answers, voluntary self-ID) and
    only then scrolls to the CAPTCHA and waits. It never clicks anything in the CAPTCHA. If the form has a question only you can answer, it
    stops before the CAPTCHA and says so. If you press the site's Submit yourself, Hiko doesn't press it again. Dry-run stops at the filled form.
  * **Voluntary self-ID:** `eeo_demographics` in `data/profile.json`. "Decline to answer" picks the form's decline option; an empty value
    leaves the question blank (a required one goes to Needs Me).
  * **Chrome is not kept open between jobs.** It starts in about a second; an open one would lock the profile, and the next scheduled run
    needs it. Sign-ins and cookies are kept in the profile. The page loads while the résumé is being built.
  * **Separate window:** the job opens as a tab in Hiko's own Chrome (Playwright `launch_persistent_context` on `browser_session`), never in
    the window that shows the dashboard. That one belongs to another Chrome process and profile, which Playwright can't join: Chrome
    refuses remote debugging (CDP) on your everyday profile. The dashboard isn't opened inside Hiko's window either, because the
    sign-in detection reads every tab there. Your dashboard tab stays open and is never navigated.
  * **Coming back:** Hiko's window closes when the job ends. The dashboard reloads its counters and list by itself (not over answers you
    are typing), says so in the tab title and tries to take the focus. Browsers usually block that last part, so the bar keeps the
    result with a "Back to dashboard" button, and the page checks for news whenever you return to it.
* Portal passwords live in the macOS Keychain.
* The Gemini key for the AI helper is read from `GEMINI_API_KEY`, else the Keychain
  (`security add-generic-password -U -s hiko-gemini-api-key -a hiko -w`). The dashboard runs under launchd, which
  never reads `~/.zshrc`, so it and the runs it starts need the Keychain entry.
* Only one process uses the browser profile at a time.

**Supported sites:** Greenhouse, Lever, Ashby; Workday, iCIMS, UKG, Oracle Recruiting Cloud, SuccessFactors and
generic multi-page portals (`ats/wizard.py`); "Continue with Google" SSO; emailed verification codes. LinkedIn
Easy Apply is intentionally not automated.

## Data privacy & local storage

Hiko runs entirely on the student's Mac. The dashboard listens only on `127.0.0.1`, and there is no hosted
server or account system. Hiko currently serves **one student per checkout**.

Personal data stays out of Git because `.gitignore` is an **allowlist**: it ignores everything at the top level
and re-includes only source code, templates, tests, docs and the two `*.example.json` templates. A denylist then
applies everywhere on top of that. Never committed:

| Path | Contents |
|---|---|
| `data/profile.json`, `data/candidate.json` | the student's profile and verified résumé content |
| `data/jobs.db`, any `*.db` / `*.sqlite*` | the SQLite application database |
| `data/*.json`, `data/cache/` | dashboard mode, approved sites, digest settings, source cache |
| `resumes/` | master résumé and every generated PDF/DOCX |
| `browser_session/`, `browser_session_mail/` | Chrome profiles with the student's logins |
| `logs/`, screenshots | run logs and form screenshots |
| `.env*`, `credentials*.json`, `token*.json`, `cookies*.json`, `*.pem`, `*.key` | secrets |

Portal and SMTP passwords and the Gemini API key are stored in the macOS Keychain, never in files. Before pushing, `git status` should
list only source files.

## Getting started

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv -r requirements.txt
.venv/bin/playwright install chromium            # fallback; the installed Google Chrome is used by default
brew install poppler                             # optional: adds pdftotext/pdffonts checks to résumé verification

cp data/profile.example.json data/profile.json       # replace every REPLACE_ME / example value
cp data/candidate.example.json data/candidate.json   # verified skills, projects, bullets (tailoring source)
mkdir -p resumes && cp /path/to/your_resume.pdf resumes/master_resume.pdf

./run.sh login    # opens Chrome once: sign in to the job aggregator, Google and Gmail, then close the window
security add-generic-password -U -s freshman-intern-bot-portal -a your-email@example.com -w   # portal password
```

**Never commit** `data/profile.json`, `data/candidate.json`, `data/jobs.db`, `data/cache/`, `resumes/`,
`browser_session/` or `logs/`. They hold personal data and are git-ignored (the `.gitignore` is an allowlist).

## Running Hiko & the tests

```bash
./run.sh              # live run: scout → filter → apply (approved sites only, capped per day)
./run.sh dry-run      # fill forms but never submit
./run.sh dashboard    # http://127.0.0.1:8000
./run.sh test         # full test suite (filter, tailoring, sources, form answers, digest, email checks, dashboard)

.venv/bin/python simplify_source.py --dry-run      # Simplify counts + top-ranked roles, writes nothing
.venv/bin/python shelf_source.py --dry-run         # poll due Shelf boards + top roles, writes nothing to jobs.db
.venv/bin/python applier.py --ids 12,34 --live     # retry specific jobs
.venv/bin/python applier.py --approve workday      # allow live submits on a site type
.venv/bin/python email_tracker.py                  # check email/statuses now (own browser profile: works mid-run)
.venv/bin/python email_tracker.py --status         # when the last email checks ran and what they found
.venv/bin/python email_tracker.py --login          # sign the email-check profile in to Gmail (only if auto sign-in fails)
.venv/bin/python digest.py --preview               # today's digest subject + body (sends nothing)
.venv/bin/python digest.py --install | --status    # 6:00 AM LaunchAgent / last sends
.venv/bin/python dashboard.py --install | --status # dashboard LaunchAgent: starts at login, restarts if it dies
```

`./run.sh test` runs every file in `tests/` with the project's virtualenv. Database tests use a temporary SQLite
file and Gmail is stubbed, so the suite never touches `data/jobs.db`, your mailbox or any job site. Run them before every commit.

## Project layout
```
pipeline.py          scout (intern-list, Simplify, Underclassmen, Shelf) → resolve → filter → apply → email sync
scraper.py           intern-list source + link resolution
simplify_source.py   SimplifyJobs Summer 2027 source: fetch, normalize, dedupe, flag, rank
underclassmen_source.py  Underclassmen Opportunities source: fetch, normalize, dedupe
shelf_source.py      Shelf registry → public ATS board polling: fetch, poll, normalize, dedupe, rank
filter.py            eligibility / constraint filter
tailor.py            deterministic per-job résumé plan from candidate.json
resume_render.py     PDF + DOCX rendering and verification
applier.py           routing, live/dry-run, résumé preparation, Submit + confirmation
answers.py           field → answer resolution
email_tracker.py     Gmail → interview / assessment / rejection outcomes
digest.py            6:00 AM daily status email (LaunchAgent)
mail_check.py        on-demand email/status checks: own Chrome profile + lock, recorded in mail_checks
ats/                 form engine and per-ATS adapters (wizard, workday, icims, oracle, sso, captcha, email codes)
dashboard.py         FastAPI dashboard (templates/, static/)
db.py, resumes_db.py SQLite schema, résumé history
config.py            settings (sources, windows, caps, TAILOR_MODE, headless, approved sites)
tests/               filter, tailor, sources (simplify, underclassmen, shelf), dashboard, form, digest, email tests
```

"""Central configuration. Edit values here; every module imports from this file."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "jobs.db"
PROFILE_PATH = DATA_DIR / "profile.json"
RESUME_PATH = ROOT / "resumes" / "master_resume.pdf"
CANDIDATE_PATH = DATA_DIR / "candidate.json"          # verified skills / projects / coursework (tailoring source of truth)
GENERATED_RESUME_DIR = ROOT / "resumes" / "generated"   # one folder per job: <id>/<Name>_Resume.pdf (+ .docx)
# Per-application résumé tailoring:
#   "off"    = always upload the master résumé (no tailoring)
#   "shadow" = build + verify + record a tailored résumé for every job, but still upload the master (review mode)
#   "on"     = upload the tailored résumé; if it cannot be built/verified or the upload is not confirmed -> Needs Me
TAILOR_MODE = "on"
TAILOR_MIN_SCORE = 1.0       # below this (and no matched skill) the fit is "ambiguous" -> Needs Me when TAILOR_MODE = "on"
LOG_DIR = ROOT / "logs"
SCREENSHOT_DIR = LOG_DIR / "screenshots"
BROWSER_PROFILE_DIR = ROOT / "browser_session"  # persistent Chrome profile (jobright / Google / LinkedIn logins live here)
MAIL_PROFILE_DIR = ROOT / "browser_session_mail"  # separate Chrome profile used only by email/status checks (Gmail login)
BROWSER_CHANNEL = "chrome"   # use installed Google Chrome (Google blocks sign-in from bundled Chromium); "" = bundled Chromium

# --- Source -----------------------------------------------------------------
SOURCE_URL = "https://www.intern-list.com/"
# intern-list.com category path -> fallback Airtable "app/shr" share id.
# The scraper re-discovers the live share ids from the page on every run; these are only used
# if discovery fails. intern-list.com is the ONLY source (newgrad-jobs.com is full-time roles).
CATEGORIES = {
    "/us/swe": "app17F0kkWQZhC6HB/shrOTtndhc6HSgnYb",          # every SWE internship is ingested
}
# Scanned too, but a listing is kept ONLY if it explicitly targets freshmen / underclassmen.
FRESHMAN_ONLY_CATEGORIES = {
    "/us/ml_ai": "appjSXAWiVF4d1HoZ/shrf04yGbrK3IebAl",
    "/us/data_analysis": "appbsiP1flCoaXCSm/shreRS1cFLbduwBaU",
}
# Title keywords (case-sensitive for STEP/Explore so ordinary words like "step" don't match).
FRESHMAN_TITLE_RX = r"(?i:freshm[ae]n|first[- ]year|underclass\w*|1st[- ]year|sophomore)|\bSTEP\b|\bExplore\b"
# Qualification text phrases that count as explicitly targeting freshmen.
FRESHMAN_TEXT_RX = r"(?i)freshm[ae]n|underclass\w*|first[- ]year (undergrad\w*|students?|college)"

# --- Extra discovery sources ------------------------------------------------
# SimplifyJobs/Summer2027-Internships (public GitHub list). Listings link straight to the employer, so they enter as
# RESOLVED and go through the normal JD filter -> tailoring -> applier -> Needs Me pipeline.
SOURCES = {"intern_list": True, "simplify_summer2027": True, "underclassmen_opportunities": True, "shelf": True}
SOURCE_LABELS = {
    "intern_list": "Intern-list",
    "simplify_summer2027": "Simplify",
    "underclassmen_opportunities": "Underclassmen Opportunities",
    "shelf": "Shelf",
}
SIMPLIFY_LISTINGS_URL = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json"
SIMPLIFY_CACHE = DATA_DIR / "cache" / "simplify_listings.json"      # git-ignored (data/*)
SIMPLIFY_DAYS_WINDOW = 30            # only listings posted within this many days
SIMPLIFY_TERM = "Summer 2027"        # listings with term "N/A" are kept; the JD filter decides the season
SIMPLIFY_CATEGORIES = {"Software", "Software Engineering", "AI/ML/Data", "Data Science, AI & Machine Learning"}
# add any of: "Hardware", "Product", "Product Management", "Quant", "Quantitative Finance"
SIMPLIFY_ALLOW_ADVANCED = False      # True = keep 🎓 advanced-degree-only roles
SIMPLIFY_FILTER_LIMIT = 60           # Simplify jobs whose JD is read per run (highest rank first)
UNDERCLASSMEN_LISTINGS_URL = (
    "https://raw.githubusercontent.com/cjxsez/underclassmen-opportunities/main/.github/scripts/listings.json"
)
UNDERCLASSMEN_CACHE = DATA_DIR / "cache" / "underclassmen_listings.json"  # git-ignored (data/*)
# ggambhirdev/shelf (Apache-2.0): a company -> ATS-board registry. Hiko polls the public board APIs it lists.
SHELF_REGISTRY_URL = "https://raw.githubusercontent.com/ggambhirdev/shelf/main/companies.yaml"
SHELF_CACHE = DATA_DIR / "cache" / "shelf_companies.yaml"   # git-ignored (data/*); poll state sits next to it
SHELF_ATS = {"greenhouse", "lever", "ashby", "smartrecruiters"}   # documented public APIs; Workday/Gem/etc. not polled
SHELF_MAX_COMPANIES_PER_RUN = 150    # boards polled per run (stalest first) -> the whole registry cycles in a few runs
SHELF_REFRESH_HOURS = 12             # don't re-poll a board sooner than this
SHELF_CONCURRENCY_PER_ATS = 3        # max in-flight requests per ATS host (Shelf's own default)
SHELF_REQUEST_PAUSE = 0.5            # seconds slept after each request
SHELF_DAYS_WINDOW = 45               # skip postings older than this (undated postings are kept)
SHELF_FILTER_LIMIT = 40              # Shelf jobs whose JD is read per run (highest rank first)

# --- Volume / pacing --------------------------------------------------------
DAYS_WINDOW = 14             # only ingest listings posted within this many days
MAX_RESOLVE_PER_RUN = 40     # jobright -> employer URL resolutions per run (newest first)
MAX_APPLY_PER_RUN = 10       # applications attempted per run (dry-run or live)
DAILY_LIVE_CAP = 50          # hard cap on live submissions per day (New York time)
ACTION_DELAY_RANGE = (0.4, 1.2)   # seconds between form actions (randomised)
PAGE_TIMEOUT_MS = 30_000

# --- Browser ----------------------------------------------------------------
HEADLESS_RESOLVE = True      # resolve + filter in headless Chrome (no windows, never steals focus)
DRY_RUN_PAUSE_SECONDS = 600  # dry-run: how long to hold each filled form open (close the tab to continue sooner)
LIVE_CONFIRM_TIMEOUT_S = 25  # live: how long to wait for a confirmation page after Submit

# --- Dashboard --------------------------------------------------------------
DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = 8000

# ---- multi-page portals (Workday, iCIMS, company career sites)
WIZARD_MAX_STEPS = 14        # max form pages to step through per application
# Site types allowed to submit in --live mode. Others are filled and stopped before Submit (DRY_RUN_READY)
# until you approve them after reviewing screenshots:  python applier.py --approve workday
LIVE_APPROVED_DEFAULT = {"greenhouse", "lever", "ashby"}
APPROVED_SITES_PATH = DATA_DIR / "approved_sites.json"
# Companies never applied to: name -> regex for the company name (whole words) and for the host of a job link
EXCLUDED_COMPANIES = {"TikTok": r"tiktok(?:usds)?|lifeattiktok", "ByteDance": r"bytedance|joinbytedance"}
SKIP_SITES = {"linkedin": "LinkedIn Easy Apply is not automated (your choice) — apply on LinkedIn manually"}
CAPTCHA_ASSIST_SECONDS = 60  # visible CAPTCHA -> alert + wait this long for YOU to solve it in the browser, else NEEDS_YOU
HANDOFF_TIMEOUT_S = 600       # "Solve it now" on the dashboard: how long the window waits for you at each CAPTCHA / sign-in
APPLY_HEADLESS = True        # fill forms in headless Chrome; jobs that need you go to ONE visible window at the end
VISIBLE_PASS = False         # never open a visible window: CAPTCHA / bot-check jobs go straight to Needs Me
VISIBLE_PASS_DELAY_S = 10    # warning (terminal + bell) before that window opens
VISIBLE_ONLY_SITES: set[str] = set()  # Workday renders headless once the UA has no "HeadlessChrome" token (browser.py)

# --- AI profile-answer helper (answers.py fallback; see ai_answers.py) --------------------------------
# Last resort for REQUIRED short questions no rule or approved answer covers. Answers only from a whitelisted slice of
# profile.json / candidate.json; visa / work-authorization / legal / EEO / GPA / salary / essay questions never reach it.
AI_ANSWERS_ENABLED = True            # True = call the model; False = the old behaviour (Needs Me)
# "gemini" (Google Gemini API, key from GEMINI_API_KEY) | "anthropic" (Claude API) | "mock" (no network, never answers).
# `./run.sh test` forces "mock" via HIKO_AI_ANSWERS_PROVIDER.
AI_ANSWERS_PROVIDER = os.environ.get("HIKO_AI_ANSWERS_PROVIDER", "gemini")
AI_ANSWERS_GEMINI_MODEL = "gemini-3.8-flash"   # free-tier eligible; "gemini-4-hydrogen" also works with the same key
AI_ANSWERS_ANTHROPIC_MODEL = "claude-opus-5-5"     # used only when AI_ANSWERS_PROVIDER = "anthropic"
AI_ANSWERS_EFFORT = "medium"         # Claude only: low | medium | high
AI_ANSWERS_MIN_CONFIDENCE = 0.85     # below this the question goes to Needs Me
AI_ANSWERS_MAX_CHARS = 160           # longer answers are treated as essays -> Needs Me
AI_ANSWERS_TIMEOUT = 60              # seconds per API request

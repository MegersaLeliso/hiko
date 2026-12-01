"""Central configuration. Edit values here; every module imports from this file."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "jobs.db"
PROFILE_PATH = DATA_DIR / "profile.json"
RESUME_PATH = ROOT / "resumes" / "master_resume.pdf"
LOG_DIR = ROOT / "logs"
SCREENSHOT_DIR = LOG_DIR / "screenshots"
BROWSER_PROFILE_DIR = ROOT / "browser_session"  # persistent Chrome profile (jobright / Google / LinkedIn logins live here)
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
SKIP_SITES = {"linkedin": "LinkedIn Easy Apply is not automated (your choice) — apply on LinkedIn manually"}
CAPTCHA_ASSIST_SECONDS = 60  # visible CAPTCHA -> alert + wait this long for YOU to solve it in the browser, else NEEDS_YOU
APPLY_HEADLESS = True        # fill forms in headless Chrome; jobs that need you go to ONE visible window at the end
VISIBLE_PASS = False         # never open a visible window: CAPTCHA / bot-check jobs go straight to Needs Me
VISIBLE_PASS_DELAY_S = 10    # warning (terminal + bell) before that window opens
VISIBLE_ONLY_SITES: set[str] = set()  # Workday renders headless once the UA has no "HeadlessChrome" token (browser.py)

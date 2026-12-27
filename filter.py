"""ELIGIBILITY FILTER.

Two layers:
  * `check_text(...)` – pure rule engine (used on intern-list data as a cheap pre-filter, and on
    the full job description). Returns a reason string quoting the offending sentence, or None.
  * `run_filter(ctx)`  – visits each RESOLVED job's employer page, extracts the description text,
    and marks it ELIGIBLE / FILTERED_OUT / NEEDS_YOU.

Rules are phrase-in-context, not bare keywords, so "BS, MS or PhD" or EEO boilerplate mentioning
"U.S. citizens" does not cause false rejections.
"""
import asyncio
import re

import db

US_STATES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR"
).split()
NON_US = re.compile(
    r"\b(canada|mexico|united kingdom|\buk\b|england|london|ireland|germany|france|spain|netherlands|"
    r"india|china|singapore|japan|korea|taiwan|australia|brazil|israel|poland|philippines|vietnam|"
    r"toronto|vancouver|montreal|bangalore|bengaluru|hyderabad|berlin|paris|dublin|europe|emea|\beu\b|"
    r"amsterdam|rotterdam|eindhoven|utrecht|belgium|brussels|sweden|stockholm|switzerland|zurich|italy|milan|"
    r"portugal|lisbon|denmark|copenhagen|norway|finland|austria|vienna|czech|prague|romania|hungary|scotland)\b", re.I)
NON_US_TLD = re.compile(r"\.(nl|de|fr|uk|eu|es|it|be|se|ch|dk|no|fi|at|pl|pt|ie|cz|in|cn|jp|kr|sg|au|ca|mx|br|il)$", re.I)
US_LOC = re.compile(r"united states|\busa?\b|u\.s\.|us[- ]remote|remote[^,]*\b(us|usa|united states)\b", re.I)
NON_US_TEXT = re.compile(
    r"(position|role|internship|job|office) is (based|located) in (the )?(netherlands|europe|uk|united kingdom|germany|canada|india|"
    r"amsterdam|london|berlin|toronto)|(must|need to|required to) (be )?(reside|live|be located|be based) in (the )?"
    r"(eu|european union|europe|netherlands|uk|united kingdom|canada)|(eu|uk|dutch|european) (work permit|right to work)|"
    r"right to work in the (eu|uk|netherlands)|eligible to work in (the )?(eu|european union|uk|netherlands)", re.I)

INTERN_TITLE = re.compile(r"intern|co-?op|apprentic|summer|explore|\bstep\b|fellow|student|university|campus", re.I)

# ---------------------------------------------------------------------------------------------
# Sentence-level rules. Each: (reason label, compiled regex). A match inside a sentence rejects.
# ---------------------------------------------------------------------------------------------
_R = lambda p: re.compile(p, re.I)

CITIZENSHIP_RULES = [
    ("Requires US Citizenship", _R(
        r"\b(must|required to|need to|requires?|only)\b[^.;]{0,80}\b(u\.?\s?s\.?|united states|american)\s+citizen(ship|s)?\b")),
    ("Requires US Citizenship", _R(
        r"\b(u\.?\s?s\.?|united states)\s+citizenship\s+(is\s+)?(required|needed|mandatory|a requirement)")),
    ("Requires US Citizenship", _R(r"\b(u\.?\s?s\.?|united states)\s+citizens?\s+only\b")),
    ("Requires US Citizenship", _R(r"\bonly\s+(u\.?\s?s\.?|united states)\s+citizens\s+(are|will be)\s+(eligible|considered)")),
    ("Requires US Citizenship", _R(r"\bmust\s+be\s+an?\s+(u\.?\s?s\.?|united states)\s+citizen\b")),
    ("Requires US Citizenship or Permanent Residency", _R(
        r"\b(must|required to|requires?|only)\b[^.;]{0,80}\b(permanent residen(t|cy)|green card)")),
    ("Requires U.S. Person status (export control)", _R(
        r"\b(must|required|requires?|eligible|only)\b[^.;]{0,80}\bu\.?\s?s\.?\s+persons?\b")),
    ("Requires U.S. Person status (export control)", _R(
        r"\bu\.?\s?s\.?\s+persons?\s*(status\s+)?(only|required|requirement|is required)\b")),
    ("Requires US Citizenship", _R(
        r"\b(u\.?\s?s\.?|united states)\s+citizen(ship|s)?\s*(only|required|is required)\b")),
    ("Requires Security Clearance", _R(
        r"\b(active|current|existing|ability to obtain|able to obtain|eligib\w* (for|to obtain)|must (have|hold|obtain|possess)|requires?)\b"
        r"[^.;]{0,60}\b(security\s+)?clearance\b")),
    ("Requires Security Clearance", _R(r"\b(ts/sci|top secret|secret clearance|public trust)\b")),
]

SPONSORSHIP_RULES = [
    ("No visa sponsorship", _R(
        r"\b(will not|won't|do not|does not|don't|cannot|can't|unable to|not able to|are not|is not|not)\s+"
        r"(be\s+able\s+to\s+|currently\s+)?(provide|offer|support|sponsor)\w*\s*[^.;]{0,40}?\b(visa|immigration|employment|work)?\s*sponsor")),
    ("No visa sponsorship", _R(
        r"\b(will not|won't|do not|does not|don't|cannot|can't|unable to|not able to)\s+(currently\s+)?sponsor\b")),
    ("No visa sponsorship", _R(
        r"\bwithout\s+(the\s+)?(need\s+for\s+|requiring\s+|requirement\s+(of|for)\s+)?(current\s+or\s+future\s+|future\s+)?"
        r"(visa\s+|employer\s+|immigration\s+|company\s+|h-?1b\s+)?sponsorship")),
    ("No visa sponsorship", _R(r"\bno\s+(visa\s+|h-?1b\s+|immigration\s+)?sponsorship\b")),
    ("No visa sponsorship", _R(r"\bsponsorship\s+(is\s+)?(not\s+(available|provided|offered)|unavailable)")),
    ("No visa sponsorship", _R(r"\bnot\s+eligible\s+for\s+(visa\s+|immigration\s+)?sponsorship")),
    ("Does not accept CPT/OPT/F-1", _R(
        r"\b(not|unable to|cannot|can't|do not|does not)\s+(accept|consider|support)\w*\s+[^.;]{0,40}\b(cpt|opt|f-?1)\b")),
    ("Does not accept CPT/OPT/F-1", _R(r"\b(cpt|opt|f-?1)\b[^.;]{0,40}\b(not\s+(eligible|accepted|considered|supported))")),
]

STANDING_CTX = _R(r"student|standing|undergrad|college|university|enrolled|graduat|class|degree|school|year")
STANDING_RULES = [
    ("Requires Junior/Senior standing", _R(r"\b(junior|senior)[- ](level\s+)?standing\b")),
    ("Requires Junior/Senior standing", _R(r"\brising\s+(sophomore|junior|senior)s?\b")),
    ("Requires Junior/Senior standing", _R(
        r"\b(current(ly)?\s+(a\s+)?|must\s+be\s+(a\s+)?)(sophomore|junior|senior)s?\b")),
    ("Requires Junior/Senior standing", _R(r"\b(sophomores?|juniors?)\s*(,|/|or|and)\s*(juniors?|seniors?)\b")),
    ("Requires Junior/Senior standing", _R(r"\b(junior|senior)\s+year\b")),
    ("Requires 2+ completed years of study", _R(
        r"\bcompleted\s+(at\s+least\s+)?(two|three|four|2|3|4)\s+(full\s+)?(academic\s+)?years\b")),
    ("Requires final/penultimate-year students", _R(
        r"\b(penultimate|final|last)\s+year\s+(of|in)\s+(your|their|a|an|the)?\s*(undergrad\w*|bachelor\w*|degree|university|college|studies|program)")),
]
FRESHMAN_OK = _R(r"freshm[ae]n|first[- ]year|underclass|all (class )?years|any (class )?year|1st[- ]year")

GRAD_CTX = _R(r"\bgraduat(es|ing|ion)\b|\bgraduate\s+(in|by|between|before|after|no later)|class of|grad(uation)? date|"
             r"degree completion|complete (your|their) degree|\bgrads\b")
PREFERENCE = _R(r"\b(priority|prefer\w*|a plus|bonus|ideal\w*|nice to have|especially|encouraged)\b")
YEAR = re.compile(r"\b(20[2-3]\d)\b")
OR_LATER = _R(r"or\s+(later|after|beyond)|and\s+(later|after|beyond)|\bafter\b|\bbeyond\b|\+")

GRAD_DEGREE_RULE = _R(
    r"\b(currently\s+)?(pursuing|enrolled\s+in|working\s+towards?)\s+(a\s+|an\s+)?(master['’]?s|m\.?s\.?\b|ph\.?\s?d|doctoral|graduate\s+degree|mba)")
UNDERGRAD_ALLOWED = _R(r"bachelor|undergrad|\bb\.?s\.?\b|\bb\.?a\.?\b|\bbs/|\bbs\b|\bba\b")

GRAD_TITLE = _R(r"\(\s*(ph\.?\s?d|masters?|master['’]?s|mba)[^)]*\)|\b(ph\.?\s?d|master['’]?s|mba)\s*[:\-–]|"
                r"[\-–:]\s*(ph\.?\s?d|master['’]?s|mba)\b|\bmaster['’]?s\s*,|\bph\.?\s?d\.?\s+(intern|research)|\bph\.?d\b.*\bintern")

# Specialized tracks that don't fit a freshman CS/Math profile (Java, JS/Node, Express, HTML/CSS, OOP).
SPECIALIZED_TITLE = _R(
    r"quantitative research|\bquant(itative)?\s+research(er)?|research scientist|"
    r"\b(ai|ml|machine learning|deep learning|llm)\s+research\b|\bkernel\b|\bfpga\b|\basic\b|embedded|firmware")

# Prior-experience requirements. "0-2 years", coursework/project equivalents and "preferred" don't count.
EXPERIENCE_RULE = _R(
    r"\b(?:(\d)\s*(?:-|–|to)\s*)?([1-9]|one|two|three|four|five)\s*\+?\s*(or more\s+|plus\s+)?(years?|yrs?)'?\s+(of\s+)?"
    r"([\w/&.,-]+\s+){0,5}?(experience|internships?)\b")
PRIOR_INTERNSHIP_RULE = _R(
    r"(prior|previous|past|at least (one|1|a))\s+(\w+\s+){0,2}internships?\s+(experience\s+)?(is\s+)?(required|needed|mandatory)|"
    r"must have (completed|had)\s+(at least\s+)?(one|1|a|an)\s+(\w+\s+){0,2}internship|"
    r"(completed|having completed)\s+(at least\s+)?(one|1|a|an|two|2)\s+(previous\s+|prior\s+)?(\w+\s+)?internships?")
# Not a hard experience requirement: "0-2 years", "less than 1 year", experience gained through coursework/projects,
# "or equivalent", alternative paths ("OR a graduate of..."), and graduation-timing sentences.
EXPERIENCE_EXEMPT = _R(
    r"\b0\s*(-|–|to)\s*\d|less than|fewer than|under\s+(one|1|a)\b|up to|no more than|"
    r"(through|via|including|from|or)\s+(\w+\s+){0,2}(course\s*work|projects?|school|class(es|room)?|academic)|"
    r"or equivalent|^\W*or\b|graduat|academic experience|projects?\s+(also\s+)?count|counts? (toward|as)")
# Negated requirements ("No prior internship needed", "no experience required", "not required") are not requirements
NEGATED_REQUIREMENT = _R(
    r"\b(no|without|zero)\s+(\w+\s+){0,3}(internships?|experience)\s+(is\s+|are\s+)?(needed|required|necessary|expected)|"
    r"\b(internships?|experience)\s+(\w+\s+){0,2}(is|are)\s+not\s+(needed|required|necessary|expected)|"
    r"\bnot\s+(required|needed|necessary)\s+to\s+have\s+(\w+\s+){0,3}(internships?|experience)|"
    r"\bno\s+(prior|previous)\s+(\w+\s+){0,2}(internships?|experience)\b")
YEARS_OF_STUDY = _R(r"years? of (school|study|studies|college|university|undergrad\w*|coursework|academic)")

MY_GRAD_YEAR = 2030
ACCEPT_GRAD_FROM = 2029   # roles open to Class of 2029+ are kept (your call)
UNDERCLASS_RX = re.compile(r"under ?class|freshm[ae]n|first[- ]year|sophomore|all (class )?years|any (class )?year", re.I)


_ABBREV = [(re.compile(p, re.I), r) for p, r in [
    (r"\bU\.\s?S\.(?=\s|$|,)", "US"), (r"\bU\.\s?S\.(?=\w)", "US "), (r"\bPh\.\s?D\.?", "PhD"),
    (r"\be\.g\.", "eg"), (r"\bi\.e\.", "ie"), (r"\bB\.S\.", "BS"), (r"\bM\.S\.", "MS"),
    (r"\bB\.A\.", "BA"), (r"\bM\.A\.", "MA"), (r"\bD\.C\.", "DC"), (r"\bInc\.", "Inc"), (r"\bvs\.", "vs"),
]]


def _sentences(text: str):
    text = text or ""
    for rx, rep in _ABBREV:
        text = rx.sub(rep, text)
    for s in re.split(r"(?<=[.!?;])\s+(?=[A-Z0-9(\"“*-])|\n+|•|·", text):
        s = s.strip()
        if 8 <= len(s) <= 600:
            yield s


def _quote(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= 220 else s[:217] + "..."


FOREIGN_CAREERS_PATH = re.compile(r"/(werken-bij|vacature|vacatures|karriere|stellenangebot\w*|emplois?|carrieres|lavora-con-noi|empleo)\b", re.I)
US_IN_TEXT = re.compile(r"united states|\busa\b|\bu\.s\.(a\.)?|us[- ]remote|remote[^.\n]{0,20}\b(us|usa)\b|"
                        r",\s*(" + "|".join(US_STATES) + r")\b", re.I)


def check_location(location: str, work_model: str = "", url: str = "", text: str = "") -> str | None:
    loc = location or ""
    host = re.sub(r"^https?://([^/:?#]+).*$", r"\1", url or "")
    if url and re.search(r"volunteer", host + (re.sub(r"^https?://[^/]+", "", url) or ""), re.I):
        return f"Unpaid / volunteer listing (site: {host})"
    foreign = (host and NON_US_TLD.search(host)) or FOREIGN_CAREERS_PATH.search(url or "")
    if foreign:
        # intern-list's location field can be wrong for foreign employers: the posting itself must say US
        if text and US_IN_TEXT.search(text):
            return None
        if not text and (US_LOC.search(loc) or any(re.search(rf",\s*{st}\b", loc) for st in US_STATES)):
            return None
        return f"Non-US employer site ({host}) and the posting doesn't mention a US location (listed: “{loc or 'not given'}”)"
    if US_LOC.search(loc):
        return None
    if any(re.search(rf",\s*{st}\b", loc) for st in US_STATES):
        return None
    if NON_US.search(loc):
        return f"Not US-based: “{loc}”"
    return None  # unknown/blank/"Remote" -> let JD decide


# Season: you are available Summer 2027 only (in classes Fall/Winter/Spring)
OFF_SEASON_TITLE = _R(r"\b(winter|spring|fall|autumn)\b|\b(jan|feb|mar)\w*\.?\s*(20\d\d\s*)?(-|–|to|through)\s*(may|jun|june)\b")
SUMMER = _R(r"\bsummer\b|\b(may|jun|june)\s*(-|–|to|through)\s*(aug|august|sep)")
OFF_SEASON_TEXT = _R(r"\b(this|the) (is an? )?(internship|co-?op|program|role)? ?(is |runs |takes place )?(only )?(during|in|for) the "
                     r"(winter|spring|fall|autumn) (semester|term|session)\b(?![^.]*summer)")
NO_SWE_CONTENT = _R(r"no (software|programming|coding) (development )?(content|work|component)")


NON_SWE_TITLE = _R(r"\bsenior staff\b|high school (intern|student)|\b(it|ot)\s*/\s*(ot|it)\b|creative (developer|technologist)|\bunpaid\b|\bvolunteer\b|"
                   r"\bcivil\b(?!.*software)|\b(civil|mechanical|structural)\s*/\s*(civil|mechanical|structural|electrical)\b")
UNPAID_TEXT = _R(r"\bunpaid (internship|position|role|opportunity|volunteer)|(internship|position|role|opportunity) is unpaid|"
                 r"this is an? unpaid|volunteer (position|role|internship|opportunity)|\bno (monetary )?compensation\b|"
                 r"(will )?not (be )?(paid|compensated)\b")


def check_text(text: str, title: str = "") -> str | None:
    """Return a FILTERED_OUT reason (with quoted evidence) or None if nothing disqualifies."""
    if title and (m := NON_SWE_TITLE.search(title)):
        return f"Not a paid SWE internship ({m.group(0)}): “{title}”"
    if title and (m := NO_SWE_CONTENT.search(title)) or (m := NO_SWE_CONTENT.search(text or "")):
        return f"No software development content: “{_quote(m.string[max(0, m.start() - 60):m.end() + 40])}”"
    if title and OFF_SEASON_TITLE.search(title) and not SUMMER.search(title):
        return f"Not a Summer 2027 role (Winter/Spring/Fall only): “{title}”"
    for sent in _sentences(text or ""):
        if OFF_SEASON_TEXT.search(sent):
            return f"Not a Summer 2027 role: “{_quote(sent)}”"
        if UNPAID_TEXT.search(sent) and not re.search(r"\bpaid (and|or) unpaid|unpaid (leave|time off|holiday)", sent, re.I):
            return f"Unpaid / volunteer role: “{_quote(sent)}”"
        if NON_US_TEXT.search(sent) and not re.search(r"united states|\bu\.?s\.?\b|\busa\b", sent, re.I):
            return f"Not US-based: “{_quote(sent)}”"
    if title and not INTERN_TITLE.search(title):
        return f"Not an internship title: “{title}”"
    if title and GRAD_TITLE.search(title) and not UNDERGRAD_ALLOWED.search(title):
        return f"Graduate-students-only role (title): “{title}”"
    if title and (m := SPECIALIZED_TITLE.search(title)):
        return f"Specialized track outside your profile ({m.group(0)}): “{title}”"
    freshman_anywhere = bool(FRESHMAN_OK.search(text or ""))
    for sent in _sentences(text):
        for label, rx in CITIZENSHIP_RULES + SPONSORSHIP_RULES:
            if rx.search(sent):
                return f"{label}: “{_quote(sent)}”"

        if not freshman_anywhere and STANDING_CTX.search(sent):
            for label, rx in STANDING_RULES:
                if rx.search(sent) and not PREFERENCE.search(sent) and not re.search(r"\bsenior\s+(engineer|developer|leader|staff|manager)", sent, re.I):
                    return f"{label}: “{_quote(sent)}”"

        if GRAD_CTX.search(sent) and not UNDERCLASS_RX.search(sent) and not re.search(r"\b(not|in)eligible\b|not eligible|are not\b", sent, re.I):
            years = sorted({int(y) for y in YEAR.findall(sent)})
            # reject only when eligibility is limited to 2028-or-earlier grads (2029/2030 or "all class years" -> keep)
            if years and not any(y >= ACCEPT_GRAD_FROM for y in years) and not OR_LATER.search(sent):
                # Only grad years that are plausible graduation targets (ignore e.g. "Summer 2027 start")
                grad_years = [y for y in years if 2025 <= y < ACCEPT_GRAD_FROM]
                if grad_years:
                    return f"Requires Class of {'/'.join(map(str, grad_years))}: “{_quote(sent)}”"

        if GRAD_DEGREE_RULE.search(sent) and not UNDERGRAD_ALLOWED.search(sent) and not re.match(r"^\W*or\b", sent, re.I):
            return f"Requires graduate (Master's/PhD) enrollment: “{_quote(sent)}”"

        if not PREFERENCE.search(sent) and not EXPERIENCE_EXEMPT.search(sent) and not NEGATED_REQUIREMENT.search(sent):
            if (m := EXPERIENCE_RULE.search(sent)) and YEARS_OF_STUDY.search(sent):
                if not FRESHMAN_OK.search(sent):
                    return f"Requires 2+ completed years of study: “{_quote(sent)}”"
            elif m:
                n = m.group(1) or m.group(2)  # lower bound of a "1 - 5 years" range
                n = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5"}.get(n.lower(), n)
                return f"Requires {n}+ years of prior experience: “{_quote(sent)}”"
            if PRIOR_INTERNSHIP_RULE.search(sent):
                return f"Requires prior internship experience: “{_quote(sent)}”"
    return None


# ---------------------------------------------------------------------------------------------
# Stage runner: fetch JD from employer page
# ---------------------------------------------------------------------------------------------
JD_FRAME_RX = re.compile(r"greenhouse|lever|ashby|workday|smartrecruiters|icims\.com|jobvite|eightfold|paycor|ultipro|ukg\.net|"
                         r"bamboohr|workable|rippling", re.I)
# a dead posting: the employer's page says the job is gone (only trusted when no real job description came with it)
GONE_RX = re.compile(r"page (you are|you're) looking for (doesn.?t|does not|no longer) exist|"
                     r"(job|position|posting|requisition|opportunity) (you (are|were|'re) looking for )?(is|has been) "
                     r"(no longer (available|open|active)|closed|filled|removed|expired)|"
                     r"no longer accepting applications|this job (has )?expired|job not found|position (has been )?filled", re.I)


async def extract_jd_text(page, url: str) -> str:
    await page.goto(url, wait_until="domcontentloaded")
    try:
        await page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    texts = [await page.inner_text("body")]
    # ATS postings are often embedded in a company site via iframe (iCIMS always puts the JD in icims_content_iframe)
    for fr in page.frames[1:]:
        if JD_FRAME_RX.search(fr.url) or fr.name == "icims_content_iframe":
            try:
                texts.append(await fr.inner_text("body"))
            except Exception:
                pass
    return "\n".join(texts)




def posting_gone(text: str) -> str | None:
    """'Posting closed: “The page you are looking for doesn't exist”' when the page is a dead-job notice, not a JD."""
    import tailor
    m = GONE_RX.search(text or "")
    if m and not tailor.jd_usable(text):
        return f"Posting closed: “{m.group(0)[:100]}”"
    return None


def check_grad_tag(graduate_time: str | None, text: str = "") -> str | None:
    """intern-list's 'grad:' tag. Reject when it only lists 2027/2028 (or earlier) graduates, unless 2029/2030
    or underclassmen appear in the tag or the job description."""
    tag = graduate_time or ""
    years = [int(y) for y in re.findall(r"\b(20\d\d)\b", tag)]
    if not years or max(years) >= 2029:
        return None
    if UNDERCLASS_RX.search(tag) or UNDERCLASS_RX.search(text or "") or re.search(r"\b(2029|2030)\b", text or ""):
        return None
    return f"Graduation tag is only for {'/'.join(sorted({str(y) for y in years}))} graduates (you graduate 2030): “grad: {tag}”"


def _rerank(job: dict, text: str) -> float | None:
    """Simplify jobs: after the JD is known, add the tailoring match (and penalize hard-requirement escalations)."""
    if job.get("source") not in ("simplify_summer2027", "shelf"):
        return None
    try:
        import tailor
        plan = tailor.plan_for({**job, "jd_text": text})
        return round((job.get("rank_score") or 0) + min(plan.score, 10) / 2 - (3 if plan.escalate else 0), 2)
    except Exception:
        return job.get("rank_score")


async def run_filter(ctx, log=print):
    from exclusions import sweep
    for h in sweep():                 # also catches a company only recognisable by its resolved apply link
        log(f"[filter] OUT  {h['company']} – {h['title']}: {h['reason']}")
    from config import SHELF_FILTER_LIMIT, SIMPLIFY_FILTER_LIMIT
    resolved = db.jobs_with_status("RESOLVED")
    caps = {"simplify_summer2027": ("Simplify", SIMPLIFY_FILTER_LIMIT), "shelf": ("Shelf", SHELF_FILTER_LIMIT)}
    jobs = [j for j in resolved if j.get("source") not in caps]
    notes = []
    for src, (label, cap) in caps.items():           # bulk sources: highest-ranked roles first, capped per run
        mine = sorted([j for j in resolved if j.get("source") == src], key=lambda j: -(j.get("rank_score") or 0))
        jobs += mine[:cap]
        if mine:
            notes.append(f"{len(mine)} from {label}; reading the top {min(len(mine), cap)}")
    log(f"[filter] {len(jobs)} resolved jobs to check" + (f" ({'; '.join(notes)})" if notes else ""))
    page = await ctx.new_page()
    for job in jobs:
        try:
            text = await extract_jd_text(page, job["apply_url"])
        except Exception as e:
            text = ""
            log(f"[filter] could not load {job['apply_url']}: {type(e).__name__}")
        if len((text or "").strip()) < 200:
            # fall back to the jobright description captured during resolve
            text = job.get("jd_text") or ""
        if len(text.strip()) < 200:
            db.update_job(job["id"], status="NEEDS_YOU",
                          blocker_reason="Could not load the job description to verify eligibility")
            continue
        overridden = (job.get("filter_reason") or "").startswith("(overridden")
        gone = posting_gone(text)
        if gone and not overridden:
            db.update_job(job["id"], status="FILTERED_OUT", filter_reason=gone, jd_text=text[:50_000])
            log(f"[filter] OUT  {job['company']} – {job['title']}: {gone[:90]}")
            continue
        eligibility_text = f"{text}\n{job.get('qualifications') or ''}"
        reason = None if overridden else (check_location(job["location"], job["work_model"], job.get("apply_url") or "", eligibility_text)
                                          or check_grad_tag(job.get("graduate_time"), text)
                                          or check_text(f"{job['title']}.\n{eligibility_text}", job["title"]))
        if reason:
            db.update_job(job["id"], status="FILTERED_OUT", filter_reason=reason, jd_text=text[:50_000])
            log(f"[filter] OUT  {job['company']} – {job['title']}: {reason[:90]}")
        else:
            rr = _rerank(job, text)
            db.update_job(job["id"], status="ELIGIBLE", jd_text=text[:50_000], **({"rank_score": rr} if rr is not None else {}))
            log(f"[filter] OK   {job['company']} – {job['title']}")
    await page.close()


if __name__ == "__main__":
    from playwright.async_api import async_playwright
    from browser import open_context
    from config import HEADLESS_RESOLVE

    async def _main():
        db.init_db()
        async with async_playwright() as pw:
            ctx = await open_context(pw, headless=HEADLESS_RESOLVE)
            await run_filter(ctx)
            await ctx.close()
    asyncio.run(_main())

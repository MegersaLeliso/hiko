"""Map an application-form question to an answer from profile.json — or a blocker.

`resolve(field, profile)` returns one of:
    Answer("text",   value)            fill a text box / textarea
    Answer("choice", [regex, ...], q)  pick the first option matching a regex (q = text to type into comboboxes)
    Answer("upload", path)
    Answer("check",  True)
    Answer("skip",   why)              optional field we leave blank
    Answer("block",  why)              cannot answer with certainty -> NEEDS_YOU
Everything here is deliberately conservative: unknown + required => block.
"""
import json
import re
from dataclasses import dataclass, field as dc_field

from config import CANDIDATE_PATH, PROFILE_PATH, RESUME_PATH

CHOICE_KINDS = {"select", "radio", "combobox", "yesno", "checkbox_group"}


@dataclass
class Answer:
    action: str
    value: object = None
    query: str = ""          # text to type into a searchable combobox
    note: str = ""
    extra: dict = dc_field(default_factory=dict)


def resume_for(p: dict) -> str:
    """The résumé to upload for the current job: the tailored PDF when TAILOR_MODE = "on" set one, else the master."""
    return (p.get("_job") or {}).get("resume_path") or str(RESUME_PATH)


def _resume_upload(p: dict, note: str = "") -> "Answer":
    a = Answer("upload", resume_for(p), note=note)
    if (p.get("_job") or {}).get("resume_path"):
        a.extra["strict_upload"] = True      # tailored file: the upload must be confirmed, else Needs Me
    return a


def load_profile() -> dict:
    p = json.loads(PROFILE_PATH.read_text())
    try:                                    # the GPA the résumé prints, so a form never says something else
        p["_resume_gpa"] = json.loads(CANDIDATE_PATH.read_text())["education"].get("gpa")
    except (OSError, ValueError, KeyError, AttributeError):
        p["_resume_gpa"] = None
    return p


def parse_gpa(value) -> tuple[float, float | None] | None:
    """(GPA, scale or None) for "3.9" or "3.9/4.0"; None when nothing real is stored (empty, 0.0, N/A, REPLACE_ME).
    Raises ValueError for anything else: it may be a real GPA, so it must not be reported as "no GPA"."""
    s = re.sub(r"\s+", "", str(value if value is not None else "")).lower()
    if s in ("", "n/a", "na", "none", "null", "tbd", "-", "replace_me") or re.fullmatch(r"0+(\.0+)?(/\d+(\.\d+)?)?", s):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:/(\d+(?:\.\d+)?))?", s)
    if not m or float(m[1]) > float(m[2] or 5):
        raise ValueError("not a GPA")
    return float(m[1]), float(m[2]) if m[2] else None


def gpa_problem(p: dict) -> str | None:
    """Why the stored GPA can't be used on a form, or None. An empty GPA in candidate.json only leaves it off the résumé."""
    try:
        mine, resume = parse_gpa(p["education"].get("gpa")), parse_gpa(p.get("_resume_gpa"))
    except ValueError:
        return "the GPA in profile.json or candidate.json is not a number like 3.9 or 3.9/4.0"
    if resume and (not mine or mine[0] != resume[0] or (mine[1] and resume[1] and mine[1] != resume[1])):
        return "profile.json and candidate.json have different GPAs"
    return None


def gpa_text(f: dict, p: dict) -> str:
    """How to write the GPA in this box: "4.0" where only a number fits or the form states the scale, else "4.0/4.0"."""
    num, _, scale = re.sub(r"\s+", "", str(p["education"]["gpa"])).partition("/")
    scale = scale or re.sub(r"\s+", "", str(p.get("_resume_gpa") or "")).partition("/")[2]
    number_only = f.get("inputType") == "number" or f.get("numeric") or f.get("gpaScale") or \
        re.search(r"scale|out of|/\s*\d|\d\.\d|numbers? only|numeric|decimal|overall result", f.get("label") or "", re.I)   # last: Workday
    return num if number_only or not scale else f"{num}/{scale}"


def _same_gpa(value, p: dict) -> bool:
    try:
        have = parse_gpa(value)
    except ValueError:
        return False
    return bool(have) and have[0] == parse_gpa(p["education"]["gpa"])[0]


# wordings that still ask for the student's own current GPA, removed before looking for signs of some other GPA
_OWN_GPA = (r"\bunder[- ]?graduate\b|\bif you have (one|a gpa)\b|"
            r"\bif you are (currently )?(enrolled|a student|attending)\b( in)?( or have (recently )?graduated from\b)?")
_OTHER_GPA = (r"high school|secondary|major|transfer|previous|prior|\b(post-?)?graduate\b|master|minimum|at least|above|below|"
              r"\bif (you|your|below|under|less)\b|\bwhy\b|explain|describe|discuss|weighted|percent|%|\bcomments?\b|options above|or (higher|greater|better|more)|\bact\b|\bsat\b")


SMS_RX = (r"\bsms\b|\bmms\b|text (me|message|alert|notification|update|reminder)s?|text(ing)? (updates|alerts|notifications)|"
          r"\btexts (about|from|regarding|related)|\btext(ing)? you\b|(send|get) (you )?texts?\b|(via|by|through|over) text\b|"
          r"receive (a |automated |recurring |recruiting )?(texts?|sms)\b|"
          r"(phone|mobile|cell)[^?.]{0,25}(text|messag)[^?.]{0,15}(opt.?in|consent|updates|alerts|notifications)|message.?opt.?in|"
          r"(mobile|phone|cell) (alerts|notifications)|whatsapp|\btxt\b|msg (and|&) data rates|message (and|&) data rates|reply stop")
SMS_NO = [r"^\s*no\b", r"\b(i )?do not (consent|agree|wish|want)\b|\bdon'?t (consent|agree|want)\b|\bi decline\b", r"^\s*(opt[- ]?out|do not|don'?t|decline|i decline|no,? thank|not (now|interested))", r"\bopt[- ]?out\b",
          r"\bdo not (text|send|contact)", r"\be-?mail only\b", r"^\s*e-?mail\s*$"]


def is_sms_question(L: str) -> bool:
    """Questions / consent boxes about receiving text messages (not a plain phone-number field)."""
    return bool(re.search(SMS_RX, L, re.I))


def _has(rx: str, s: str) -> bool:
    return re.search(rx, s, re.I) is not None


YES = [r"^\s*yes\b"]
# For office/relocation questions: prefer "Yes, ... relocate"; never a "Yes" that claims you already live nearby.
# never matches a negative option such as "No. I do not live locally nor do I plan to relocate"
_NOT_NEG = r"^(?!\s*no\b)(?!.*\b(not|nor|unable|cannot|can'?t|won'?t|don'?t|do not)\b)"
YES_RELOCATING = [r"^\s*yes\b.*relocat", _NOT_NEG + r".*\b(will|would|willing to|plan to|can|happy to) relocat",
                  r"^\s*yes\b(?!.*\b(live|living|reside|residing|located|local(ly)?|nearby|already)\b)"]
NO = [r"^\s*no\b", r"^\s*i (have|am|do) not\b|^\s*i have never|^\s*never\b"]
DECLINE = [r"decline", r"prefer not", r"don'?t wish", r"do not wish", r"choose not"]

WHY_INTERESTED = (
    r"^\s*why (are|were) you interested|why do you want to (work|join|intern)|why (do you want|are you applying)|"
    r"why (this|our|the) (company|role|position|team|internship)|why .{1,40}\?$|what (interests|excites|attracts) you about"
)


# ---------------------------------------------------------------- work authorization: always the student's own answer
# (user 2026-12-25) Unless the profile says U.S. citizen / permanent resident, right-to-work and sponsorship questions go
# to Needs Me before any other rule, saved answer or prediction can say "Yes".
_PERMANENT = r"permanent(ly)?\b(?! (resident|residen|address))|unrestricted|indefinite|\bany (u\.?s\.? )?employer|(\bno|without( any)?) restriction"
_AUTH_WORD = r"authori[sz]|eligib|entitled|permitted|\blegal|right to work"
_RIGHT_TO_WORK = (
    r"(authori[sz]ed|eligible|eligibility|entitled|permitted|allowed|legally able|legal (right|authority|ability)) to (legally |lawfully )?"
    r"(live and )?(work|be employed)\b|right to (live and )?work\b|(legally|lawfully) (live and )?work\b|"
    r"(authori[sz]ed|eligible|entitled|permitted) for employment|legally (authori[sz]ed|eligible|entitled|permitted)|"
    r"\b(work|employment) (authori[sz]ation|permit)|authori[sz]ation (to work|for employment)|"
    r"(authori[sz]ed|eligib\w+|entitled|permitted)\b[^?]{0,80}\b(to work|employment) in (the )?(u\.?s|united states|country)|"
    r"\bable to work in (the )?(u\.?s\b|united states|country)")
_SPONSORSHIP = (
    r"sponsor[^?]*(visa|immigra|work|employ|require|need|status|authori|h-?1b)|(visa|immigra|work|employ|require|need|status|authori|h-?1b|"
    r"type of|kind of)[^?]*sponsor|^\W*sponsorship\W*$|file a petition|employment.{0,3}based immigration|immigration (petition|support)|"
    r"\bh-?1b\b|(require|need)\w*[^?]{0,60}\bvisa\b|employer support[^?]{0,60}(authori|visa)")
_PRIOR_CPT_OPT = (r"(have you|did you|\bever\b|previous(ly)?|\bprior\b|in the past)[^?]{0,60}\b(cpt|opt|curricular practical training|"
                  r"optional practical training)\b(?![- ]?(out\b|in\b(?! the)))")      # not "opt in / opt out"

_OPT_EXTENSION = (r"\b(opt|practical training)\b[^?]{0,80}\bextension|\bextension\b[^?]{0,60}\b(stem opt|opt|practical training)\b(?![- ]?out)|"
                  r"24[- ]month[^?]{0,40}\bextension")


def claims_unrestricted_work_auth(option: str) -> bool:
    """An answer option that asserts permanent / unrestricted work authorization ("Yes, authorized to work in the US on a
    permanent basis for any employer with no restrictions"). Never picked automatically, whatever the question says."""
    o = option or ""
    if _has(r"^\W*(no|none)\b|\bnot (currently |legally |yet )?(authori|eligib|permitted|entitled|able)", o):
        return False
    claim = _PERMANENT + r"|without[^.]{0,30}sponsor"
    return _has(_AUTH_WORD, o) and _has(claim, o)


def _work_auth_guard(f, p, label, L, choice):
    """Answer for a work-authorization question (a block, or the confirmed "no prior CPT/OPT"), or None if it isn't one."""
    wa = p.get("work_authorization") or {}
    if wa.get("is_us_citizen_or_pr"):
        return None
    if _has(_PRIOR_CPT_OPT, L) and wa.get("prior_cpt_opt_used") is False and \
            not _has(r"sponsor|authori[sz]ed to work|permanent|\b(will|would|require|need|plan|intend|how (many|long)|when|if (yes|so)|explain|describe|list)\b", L):
        note = "never used CPT/OPT (confirmed in profile)"
        return Answer("choice", NO, note=note, extra={"override_prefill": True}) if choice else \
            Answer("text", "No", note=note, extra={"override_prefill": True})
    if _has(_PERMANENT, L) and _has(_AUTH_WORD, L) and _has(r"\bwork|employ", L):
        what = "Permanent / unrestricted work-authorization question"
    elif _has(_SPONSORSHIP, L) and not _has(r"how did you (hear|learn|find)", L):
        what = "Visa sponsorship question"
    elif _has(_OPT_EXTENSION, L):
        what = "OPT-extension (work-authorization) question"
    elif _has(_RIGHT_TO_WORK, L):
        what = "Work-authorization question"
    else:
        return None
    opts = f" (options: {', '.join(f['options'][:8])})" if f.get("options") else ""
    hit = Answer("block", f"{what} — needs your answer: “{label}”{opts}",
                 extra={"guard": True, "ask": {"label": label, "what": what.removesuffix(" question"), "kind": f.get("kind") or "",
                                               "options": list(f.get("options") or [])}})
    return _your_answer(f, p, label, what, opts, choice, hit)


def _your_answer(f, p, label, what, opts, choice, hit):
    """The answer YOU saved on the dashboard for exactly this question on exactly this job (visa_queue.py), else `hit`
    (Needs Me). An option claiming permanent / unrestricted authorization is still never picked."""
    from visa_queue import question_key, same_option
    mine = ((p.get("_job") or {}).get("own_answers") or {}).get(question_key(label))
    if not mine or claims_unrestricted_work_auth(mine):
        return hit
    extra = {"override_prefill": True, "own": mine, "ask": hit.extra["ask"]}
    note = "your answer for this job"
    if f.get("kind") == "checkbox":
        return Answer("check", True, note=note, extra=extra) if same_option(mine, "yes") else hit
    if not choice:
        return Answer("text", mine, note=note, extra=extra)
    if f.get("options") and not any(same_option(mine, o) for o in f["options"]):
        return Answer("block", f"{what} — your saved answer “{mine}” is not one of the options; needs your answer: “{label}”{opts}",
                      extra=hit.extra)
    return Answer("choice", [rf"^\s*{re.escape(mine)}\s*$"], query=mine if len(mine) <= 40 else "", note=note, extra=extra)


# ---------------------------------------------------------------- weekly hours / earliest start: U.S. summer internships only
_START = (r"availab\w* to start|when (can|could|would) you (start|begin)|\bearliest\b[^?]{0,40}\b(start|begin)|"
          r"(available|desired|preferred|anticipated|internship|target|ideal|expected) (internship )?start\b|start availability|availability (date|to start)|^date available$|^available (start )?date$")
_HOURS = r"\bhours?\b[^?]{0,60}\bweek|\bfull[- ]time hours"
_HOW_MANY_HOURS = r"(how many|number of|what|maximum|total) [^?]{0,30}hours\b"
_NOT_THIS_SCHEDULE = r"semester|school|academic|\bfall\b|\bspring\b|\bwinter\b|graduat|degree|class(es)?\b|current(ly)? (work|job|employ)|previous|coursework|credit|study"
_US_STATE_NAMES = (r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|hawaii|idaho|illinois|indiana|iowa|"
                   r"kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|"
                   r"new (hampshire|jersey|mexico|york)|north (carolina|dakota)|ohio|oklahoma|oregon|pennsylvania|rhode island|"
                   r"south (carolina|dakota)|tennessee|texas|utah|vermont|virginia|washington|wisconsin|wyoming")


def us_summer_internship(p: dict) -> bool:
    """True only when the job is clearly a U.S. internship that isn't for another season; anything unclear is False."""
    from filter import NON_US, OFF_SEASON_TITLE, SUMMER, US_LOC, US_STATES
    j = p.get("_job") or {}
    title, loc = j.get("title") or "", j.get("location") or ""
    where = re.sub(r"new mexico", "", f"{loc} {title}", flags=re.I)
    if NON_US.search(where) or _has(NON_US_OPT, where):
        return False
    codes = "|".join(s for s in US_STATES if s not in ("IN", "DE"))         # ", IN" / ", DE" can also be India / Germany
    in_us = US_LOC.search(loc) or _has(rf"\b({_US_STATE_NAMES})\b|\bnyc\b|san francisco|^sf$", loc) or re.search(rf",\s*({codes})\b", loc)
    summer = SUMMER.search(title) or not (OFF_SEASON_TITLE.search(title) or _has(r"\bco-?op\b", title))
    return bool(in_us and summer and _has(r"\bintern(ship)?s?\b", title))


def _schedule_guard(f, p, label, L, req, choice):
    """Weekly hours and earliest start: the approved values for U.S. summer internships, Needs Me for everything else."""
    hours = _has(_HOURS, L) and not _has(_NOT_THIS_SCHEDULE, L)
    start = _has(_START, L) and not _has(_NOT_THIS_SCHEDULE, L)
    if not (hours or start):
        return None
    if not us_summer_internship(p):
        return Answer("block", f"Start date / weekly hours for a role not confirmed as a U.S. summer internship: “{label}”",
                      extra={"guard": True}) if req else Answer("skip", "schedule question, not a confirmed U.S. summer internship")
    n = (p.get("availability") or {}).get("hours_per_week")
    if hours and n and _has(_HOW_MANY_HOURS, L):       # yes/no wordings are left to the usual rules
        note = "approved weekly hours (U.S. summer internship)"
        return Answer("choice", [rf"^\s*{n}\b", rf"^(?!.*\b(less|under|fewer|below)\b).*\b{n}\b", r"^\s*full[- ]time"], query=str(n), note=note) \
            if choice else Answer("text", str(n), note=note)
    return None


# ---------------------------------------------------------------- common HR questions + short generated answers
NON_US_OPT = (r"london|toronto|canada|\bu\.?k\.?\b|united kingdom|england|india|bangalore|bengaluru|hyderabad|pune|dublin|"
              r"ireland|berlin|munich|germany|paris|france|tokyo|japan|singapore|sydney|melbourne|australia|mexico|brazil|"
              r"s[aã]o paulo|amsterdam|netherlands|poland|warsaw|krak[oó]w|israel|tel aviv|china|beijing|shanghai|shenzhen|"
              r"hong kong|taiwan|taipei|korea|seoul|vancouver|montr[eé]al|zurich|z[uü]rich|switzerland|spain|madrid|barcelona|"
              r"sweden|stockholm|denmark|copenhagen|emea|apac|europe|latam|philippines|manila|vietnam|portugal|lisbon|italy|milan")
US_LOCATION_ANY = rf"^(?!.*({NON_US_OPT}))(?!\s*(other|none|n/?a|not applicable|prefer not)\b).+"
NO_ARTIFACT = r"youtube|video|loom|\burl\b|\blink\b|upload|attach|portfolio|github|code sample|writing sample|transcript"
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]


def _uni(edu):
    """(full-name regex, short-name regex, search query) for the profile's school, e.g. ("example college", "example", "Example")."""
    full = edu["university"].strip()
    short = full.split()[0]
    return _rx(full), _rx(short), short


EEO_DECLINE = [r"decline", r"prefer not", r"(don'?t|do not|not) (wish|want) to", r"choose not", r"not to (say|share|disclose|answer|identify)"]


def _eeo(p, key):
    """The profile's voluntary self-ID answer: ("decline" | "" (not configured) | "set", its text)."""
    v = str((p.get("eeo_demographics") or {}).get(key) or "").strip()
    return ("" if not v else "decline" if _has("|".join(EEO_DECLINE), v) else "set"), v


def _gender_prefs(p):
    g = (p.get("eeo_demographics") or {}).get("gender", "").strip().lower()
    alias = {"male": "male|man", "female": "female|woman"}.get(g, re.escape(g))
    return [rf"^\s*({alias})\b"]


def _rx(s):       return re.escape(s.strip().lower()).replace("\\ ", " ")
def _city(per):  return _rx(per["address"]["city"])
def _st(per):    return _rx(per["address"]["state"])
def _stf(per):   return _rx(per["address"]["state_full"])


def _job(p):
    j = p.get("_job") or {}
    return (j.get("company") or "").strip(), (j.get("title") or "").strip()


def _compose(p, which: str) -> str:
    """Short answers built only from facts in profile.json (no invented experience)."""
    co, title = _job(p)
    at = f" at {co}" if co else ""
    role = f"the {title}" if title else "this internship"
    proj = p["skills_and_projects"]["projects_summary"]
    if which in ("why", "learn", "fit"):
        # wording lives in profile.json "essay_templates" (placeholders: {role} {at} {at_co}); generic fallback otherwise
        tpl = (p.get("essay_templates") or {}).get(which)
        if tpl:
            return tpl.format(role=role, at=at, at_co=(" at " + co) if co else "")
        edu = p["education"]
        return (f"I'm excited about {role} role{at} because it lets me apply what I'm learning as a {edu['major']} student "
                f"at {edu['university']} to real engineering work, building on projects like: {proj[0]}")
    if which == "bullets":
        lead = p["skills_and_projects"]["leadership_summary"][1]
        return "\n".join(f"- {x}" for x in (proj[0], proj[1], lead))
    if which == "apps":
        return "Yes. " + p["standard_answers"]["proud_project"]
    if which in ("ai", "courses"):
        tpl = (p.get("essay_templates") or {}).get(which)
        if tpl:
            return tpl
        if which == "ai":
            return "Yes. I use AI coding assistants on personal projects and review and test everything they suggest before keeping it."
        cw = p["education"].get("relevant_coursework") or []
        return f"My favorite courses so far: {', '.join(cw[:2])}." if cw else "N/A"
    raise ValueError(which)


def _hear_ok(p):
    """User-approved extra 'How did you hear' answers (profile standard_answers.how_did_you_hear_also_ok), matched exactly."""
    return [rf"^\s*{re.escape(x)}\s*$" for x in p.get("standard_answers", {}).get("how_did_you_hear_also_ok", [])]


def _hear_source(p):
    """(free-text answer, option regexes) for 'How did you hear', from where the bot actually found this job:
    profile standard_answers.how_did_you_hear_by_source[<job source>] = {"text": ..., "options": [...]}; else the generic answer."""
    sa = p.get("standard_answers", {})
    src = (sa.get("how_did_you_hear_by_source") or {}).get((p.get("_job") or {}).get("source") or "") or {}
    return src.get("text") or sa["how_did_you_hear"], list(src.get("options") or [])


HEAR_RX = (r"how did you (first |initially |originally )?(connect|learn|hear|find|come to know)|(first|initially|originally) (learn|hear)\w* (about|of)|"
           r"where did you (first |initially |originally )?(hear|learn|find)")
_NOT_INTERNAL = r"^(?!.*\b(internal|employee|intranet|grow|alumni|staff|workday jobs hub)\b)"
HEAR_PREFS = [_NOT_INTERNAL + r".*job board", _NOT_INTERNAL + r".*online job", _NOT_INTERNAL + r".*job (site|posting|portal)"]
# marketing / talent-community / newsletter opt-ins (not SMS: those have their own rule; not "consider me for other roles")
MARKETING_RX = (r"keep you up to date|talent (community|communities|network|pool)|job alerts?|career opportunities that match|"
                r"join our (talent|mailing)|mailing list|newsletter|marketing (e-?mails?|communications?|messages?|updates?)|"
                r"company news|news (and|&) updates|promotional (e-?mails?|communications?)|subscribe")


def _month_year(s):
    m = re.search(r"\b(" + "|".join(MONTHS) + r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\w*\.?\s*(\d{1,2}(st|nd|rd|th)?,?\s*)?(20\d\d)", s, re.I)
    if not m:
        return None
    mon = next(i for i, n in enumerate(MONTHS, 1) if n.startswith(m.group(1).lower()[:3]))
    return int(m.group(4)) * 12 + mon


def common_rules(f, p, label, L, kind, req, choice):
    """Answers for frequent Greenhouse / Lever / Ashby / Workday screening questions. None = not handled here."""
    if _has(r"^errors? found\b", L):
        return Answer("block", "Workday rejected the page: " + label[:220])      # error summary banner, not a question
    # part-time / continued work during the school year (fall, spring, semester): Summer 2027 search only -> No
    # (user 2026-11-30: don't over-commit semester availability)
    if _has(r"\b(part[- ]time|continu\w*|extend\w*|work\w*|available|availability)\b[^?]{0,80}"
            r"(\bfall\b|\bspring\b|\bwinter\b|semester|school year|academic year|during (the )?(school|classes|term))", L) and \
            not _has(r"graduat|enrolled|summer 2027 only|\bgpa\b|class (standing|year)|year (in|of) school", L):
        if kind in ("text", "textarea"):
            return Answer("text", "No", note="not available during the school year (Summer 2027 only)")
        return Answer("choice", [r"^\s*no\b", r"not available", r"summer only"], query="No",
                      note="not available during the school year (Summer 2027 only)")
    # full-time availability AFTER graduation (not the internship start date): expected graduation from profile
    if _has(r"(post[- ]?graduation|after (you )?graduat\w*|full[- ]time (role|position|opportunity|employment)[^?]{0,60}graduat)", L) and \
            _has(r"\b(available|availability|start|begin)\b", L):
        e = p["education"]
        mon, yr = e["expected_graduation_month"], e["expected_graduation_year"]
        mnum = MONTHS.index(mon.lower()) + 1
        if kind in ("text", "textarea"):
            txt = f"{mnum:02d}/{yr}" if _has(r"mm ?/ ?yyyy", L) else yr if _has(r"\byear\b", L) and not _has(r"\bmonth\b", L) \
                else mon if _has(r"\bmonth\b", L) and not _has(r"\byear\b", L) else f"{mon} {yr}"
            return Answer("text", txt, note="post-graduation availability = expected graduation (profile)",
                          extra={"override_prefill": True})   # earlier drafts typed the internship date here ("182027")
        return Answer("choice", [rf"{mon}\s*{yr}", rf"^\s*{mon}\b", rf"^\s*{yr}\b", r"after graduation|upon graduation"],
                      query=mon, note="post-graduation availability = expected graduation (profile)")
    # follow-up box for an "Other" choice ("If you selected other, please specify"): the bot never picks "Other",
    # so leave it empty; a portal that still marks it required gets "N/A" (user approved 2026-11-30)
    if _has(r"^\(?if (you )?(selected|chose|choose|answered|picked|checked) ['\"]?other\b", L):
        if not req:
            return Answer("skip", "follow-up to an “Other” choice (not selected)")
        return Answer("text", "N/A", note="follow-up to an “Other” choice (not selected)") if kind in ("text", "textarea") \
            else Answer("block", f"Required follow-up to “Other” is not a text box: “{label[:120]}”")
    if choice and _has(r"selective service", L) and not p["work_authorization"].get("is_us_citizen_or_pr"):
        # nonimmigrant visa holders are not required to register with Selective Service
        return Answer("choice", [r"not required|exempt|does not apply|not applicable|\bn/?a\b", r"^\s*no\b"],
                      note="profile: nonimmigrant, not required to register")
    # Workday Languages section ("Proficiency", "Reading", "Overall") / "English proficiency level": highest English level
    if choice and _has(r"^(overall |language |english )?proficiency( level)?\s*$|^(language|english) (level|proficiency)|"
                       r"level of (english|language) proficiency|how (well|fluently) do you speak english", L):
        return Answer("choice", [r"\bnative\b|bilingual|mother tongue", r"\bfluent", r"full professional", r"\bexpert\b",
                                 r"advanced", r"proficient"], note="English: fluent")
    if _has(r"^(preferred )?language\s*$|^form language$", L):
        return Answer("choice", [r"^english\b"], query="English") if choice else Answer("text", "English")
    skip_phone = not req and p.get("form_preferences", {}).get("skip_optional_phone", True)
    if skip_phone and _has(r"^phone (device )?type$|^type of phone$|^(home |phone |mobile |cell )?(/ ?)?area code\b|\barea code$|"
                           r"country phone code|phone (country|country code)|^phone extension$|^extension$", L):
        return Answer("skip", "optional phone field left blank")
    if choice and _has(r"^phone (device )?type$|^type of phone$", L):
        return Answer("choice", [r"pers\w*\.? mobile", r"^mobile", r"\bmobile\b", r"^cell", r"cellular|\bcell\b"], query="Mobile")
    if _has(r"^salutation$|^(name )?prefix$|^title \(mr|^honorific", L) and p["personal"].get("salutation"):
        if kind in ("text", "textarea"):      # Oracle renders "Prefix" as a plain text box on some sites
            return Answer("text", p["personal"]["salutation"], note="user approved salutation (profile)")
        return Answer("choice", [r"^\s*mr\.?\s*$", r"^\s*undeclared\s*$", r"^\s*mx\.?\s*$"], query="Mr",
                      note="user approved: Mr (else Undeclared / Mx)")
    if _has(r"date of birth|birth ?date|^dob$", L) and p["personal"].get("date_of_birth") and kind in ("text", "date"):
        return Answer("text", p["personal"]["date_of_birth"], note="user-provided date of birth")
    if _has(r"^(type of status|date obtained) [2-9]$", L):
        return Answer("skip", "single citizenship (profile)")
    if choice and _has(r"^type of status( 1)?$|citizenship status type", L):
        return Answer("choice", [r"^\s*nationality\s*$"], query="Nationality",
                      note="user approved: Nationality (profile citizenship; not US citizen / permanent resident)")
    if _has(r"^date obtained( 1)?$", L) and kind in ("text", "date") and p["personal"].get("date_of_birth"):
        return Answer("text", p["personal"]["date_of_birth"], note="user approved: nationality obtained at birth")
    fbp = p.get("employment", {}).get("fallback_work_experience") or {}
    co = (p.get("_job") or {}).get("company", "")
    if fbp and any(c.lower() in co.lower() for c in fbp.get("approved_companies", [])):
        p["_wd_fallback_exp"] = True       # user approved the fallback job for this company
    fb = fbp if p.get("_wd_fallback_exp") else None
    if fb and re.search(r"employment|work experience|experience", f.get("section") or "", re.I) and \
            re.search(r"^(country|city|state ?/ ?province|state|province)\s*$", L):
        # the fallback job's own location (from the profile) — never the home address
        city, _, country = [x.strip() for x in fb["location"].rpartition(",")]
        if re.search(r"^country", L):
            return (Answer("choice", [rf"^\s*{re.escape(country)}\s*$"], query=country, note="approved fallback work experience")
                    if choice else Answer("text", country, note="approved fallback work experience"))
        if re.search(r"^city", L):
            return Answer("text", city, note="approved fallback work experience") if not choice else Answer("skip", "fallback job city")
        return Answer("skip", "fallback job: no US state")
    if fb and kind in ("text", "textarea", "date"):     # SuccessFactors 'Previous Employment' block
        for rx, val in ((r"^title\s*$", fb["job_title"]), (r"^company name\s*$", fb["company"]),
                        (r"^key responsibilities\s*$", fb["description"]),
                        (r"^start date\s*$", f'{fb["from_month"]}/01/{fb["from_year"]}')):
            if re.search(rx, L):
                return Answer("text", val, note="approved fallback work experience")
    if fb:      # set by ats/workday.before_fill only on a page with a required, undeletable Work Experience entry
        for rx, val in ((r"^job title\s*$", fb["job_title"]), (r"^company\s*$", fb["company"]), (r"^location\s*$", fb["location"]),
                        (r"^role description\s*$", fb["description"])):
            if re.search(rx, L) and kind in ("text", "textarea"):
                return Answer("text", val, note="approved fallback work experience")
        if re.search(r"^i currently work here", L) and kind == "checkbox":
            return Answer("check", True, note="approved fallback work experience") if fb.get("currently_work_here") else Answer("skip", "ended")
    # Greenhouse / Lever / Ashby REQUIRED "Employment" block (Company name, Title, Start/End date, Current role):
    # user approved 2026-11-29 to use the fallback job universally on these one-page forms, only when the block is required
    ats_now = ((p.get("_job") or {}).get("ats") or "").lower()
    sec = f"{f.get('section') or ''} {f.get('ctx') or ''}"
    if _has(r"^(school|degree|discipline|university|college)\b", L):
        p.pop("_gh_emp_block", None)                 # the Education block starts: its dates are education dates
    # the scan gives no section for Greenhouse's Employment block: a required "Company name" opens it, "School" closes it
    in_emp = re.search(r"\bemployment\b|work experience|\bexperience\b", sec, re.I) or _has(r"^company name\s*$", L) or \
        (p.get("_gh_emp_block") and _has(r"^(job )?title\s*$|^(start|end) date (month|year)\s*$|^current role\s*$", L))
    if fbp and ats_now in ("greenhouse", "lever", "ashby") and in_emp and req and _has(r"^(company|employer)( name)?\s*$", L):
        p["_gh_emp_block"] = True
    if fbp and ats_now in ("greenhouse", "lever", "ashby") and in_emp \
            and not re.search(r"\beducation\b|school", L):
        months = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        mname = fbp.get("from_month_name") or months[int(fbp["from_month"]) - 1]
        cur = bool(fbp.get("currently_work_here"))
        if _has(r"^(company|employer)( name)?\s*$", L) and req:
            return Answer("text", fbp["company"], note="approved fallback work experience (required Employment block)")
        if _has(r"^(job )?title\s*$", L) and req:
            return Answer("text", fbp["job_title"], note="approved fallback work experience (required Employment block)")
        if _has(r"^start date month\s*$", L) and req:
            return Answer("choice", [rf"^\s*{mname}\b", rf"^\s*0?{int(fbp['from_month'])}\s*$"], query=mname, note="approved fallback work experience")
        if _has(r"^start date year\s*$", L) and req:
            return (Answer("choice", [rf"^\s*{fbp['from_year']}\s*$"], query=fbp["from_year"]) if choice
                    else Answer("text", fbp["from_year"], note="approved fallback work experience"))
        if _has(r"^current role\s*$|^i currently work here", L) and kind == "checkbox" and p.get("_gh_emp_block"):
            return Answer("check", True, note="approved fallback work experience (current)") if cur else Answer("skip", "ended")
        if _has(r"^end date (month|year)\s*$", L) and cur and p.get("_gh_emp_block"):
            return Answer("skip", "fallback job is current (Current role ticked)")
    tc = lambda text, prefs, query="", note="": (Answer("choice", prefs, query=query or (text if len(text) <= 20 else ""), note=note)
                                                 if choice else Answer("text", text, note=note))
    if _has(r"(us|u\.s\.)? ?licensed physician|licensed (medical doctor|md)\b", L):
        return tc("No", NO, note="user approved: not a licensed physician") if req else Answer("skip", "optional (not a physician)")
    av, edu, per = p.get("availability", {}), p["education"], p["personal"]
    free = kind in ("text", "textarea")
    # split date boxes the portal pre-fills with today's date (UKG signature date): keep them
    if _has(r"^(month|day|year)$", L) and str(f.get("value") or "").strip():
        return Answer("skip", "pre-filled date")
    # on-site acknowledgement box ("I understand that this position requires me to work on-site — Yes"): you will relocate
    if kind == "checkbox" and _has(r"requires? (me )?(to )?(work(ing)?|be) (on-?site|in (the )?office|in person)|on-?site (presence|work) is required", L) \
            and p["personal"]["address"].get("willing_to_relocate"):
        return Answer("check", True, note="on-site role: you are willing to relocate (profile)")
    # ---- user-approved answers kept in profile.json ("approved_answers")
    for r in p.get("approved_answers", []):
        if "match" in r and re.search(r["match"], L, re.I):
            if r.get("company") and not re.search(r["company"], _job(p)[0], re.I):
                continue                      # rule approved for one employer only
            if r.get("not_match") and re.search(r["not_match"], L, re.I):
                continue                      # legal / visa / company-specific edge case -> leave to the other rules (or block)
            if kind == "checkbox" and "check" in r:
                return Answer("check", bool(r["check"]), note="user-approved answer")
            if not choice and r.get("choice_only"):
                continue
            if not choice:
                return Answer("text", r.get("text_free", r["text"]) if kind in ("text", "textarea") else r["text"],
                              note="user-approved answer")
            opts = [o for o in (f.get("options") or []) if not any(re.search(a, o, re.I) for a in r.get("avoid", []))]
            if r.get("only_if_option") and (not f.get("options") or not pick_option(opts, r["choice"])):
                continue                      # preferred answer only where that option exists; else the usual rules
            if f.get("options") and not pick_option(opts, r["choice"]):
                return Answer("block", f"No approved option for “{label[:150]}” (options: {', '.join(f['options'][:8])})")
            return Answer("choice", r["choice"], query=r.get("text", "")[:20], note="user-approved answer",
                          extra={"multi": True} if r.get("multi") else {})
    # ---- answers the user approved on 2026-11-28
    if choice and _has(r"artificial intelligence|automated (assessment|employment decision)|\bai\b.{0,40}(match|screen|assess)", L) and \
            not _has(r"(have you|do you).{0,30}(used|experience)", L):
        return Answer("choice", [r"^\s*(yes|i )?\s*(agree|accept|consent|allow)", r"^\s*yes\b", r"\bopt[- ]?in\b",
                                 r"recruiter and (the |an )?(automated|ai)\b",
                                 r"^\s*(use|proceed with|continue with|evaluate .{0,30}using).{0,40}(tool|ai|artificial|automated)"],
                      note="user approved: agree to AI / automated-tool screening")
    if _has(r"current (base )?(salary|pay|compensation)|current (hourly )?(rate|wage)|base salary ?/ ?hourly rate", L):
        if f.get("inputType") == "number":
            return Answer("text", "0", note="student: no current salary")
        return Answer("text", "N/A, student", note="student: no current salary") if free else Answer("block", f"Salary choice question: “{label[:120]}”")
    if _has(r"^what is your availability (for|to) work|^(when are you|what is your) availab\w*\??$|^availability\??$", L):
        return tc("Summer 2027 (May–August 2027)", [r"summer 2027", r"^summer\b", r"may 2027", r"intern", r"^\s*temporary\b"],
                  note="user approved: Summer 2027 (internship = temporary)")
    if _has(r"perform the essential functions|perform the (job|position|duties)\b.{0,40}with or without (a )?reasonable accommodation", L):
        return tc("Yes", YES, note="user approved (essential functions with or without accommodation)")
    if free and _has(r"^(home |phone |mobile |cell )?(/ ?)?area code\b|\barea code$", L):
        digits = re.sub(r"\D", "", per.get("phone", ""))[-10:]
        if len(digits) == 10:
            return Answer("text", digits[:3], note="area code from profile phone")
    if _has(r"restrictive covenant|non-?compete|non-?solicitation agreement", L):
        return tc("No", NO, note="user approved: no restrictive covenant")
    if _has(r"currently eligible for full[- ]?time employment", L):
        return tc("No", NO, note="user approved: student visa, not eligible for full-time employment")
    if choice and _has(r"areas? of interest", L) and _has(r"select (1|one)\s*(-|to|–)\s*3|up to (3|three)", L):
        return Answer("choice", [r"systems? software", r"compiler", r"deep learning|\bai\b|artificial intelligence", r"software engineering"],
                      extra={"multi": True, "max": 3}, note="user approved interest areas")
    if choice and _has(r"currently in (a )?period of optional practical training|currently (on|using) opt\b", L):
        return Answer("choice", NO, note="student visa: using CPT, not on OPT")

    # junk labels from Workday's "* Indicates a required field" legend / punctuation-only labels
    if _has(r"^\W*indicates a required field\W*$", L) or not re.search(r"[a-z]", L):
        return Answer("skip", "not a question")
    if _has(r"country phone code|phone (country|country code)|country code", L) and free:
        return Answer("text", "1", note="US country calling code")
    if _has(r"country phone code|phone (country|country code)|country code", L):
        # never a bare "+1": Anguilla, Canada, Jamaica … share it (SuccessFactors lists "AIA (+1)" first)
        return Answer("choice", [r"united states.*\+1|\+1.*united states", r"^united states( of america)?\b",
                                 r"^\s*usa?\b.*\+1|\+1.*\busa?\b", r"^\s*usa?\s*$", r"^\s*\+1\s*$"],
                      query="United States", extra={"alt_queries": ["USA", "US"]})
    if _has(r"^county$|county of residence|what county", L) and per["address"].get("county"):
        return tc(per["address"]["county"], [_rx(per["address"]["county"].split()[0])], query=per["address"]["county"].split()[0])
    if _has(r"full legal name", L) and free:
        return Answer("text", per["full_name"])
    if _has(r"^your (current )?location$", L):
        return tc(f"{per['address']['city']}, {per['address']['state']}",
                  [_city(per), _stf(per)], query=per["address"]["city"])

    if _has(r"confirm (that )?you (have )?uploaded (a|your) (resume|cv)", L):
        return Answer("check", True) if kind == "checkbox" else tc("Yes", YES)
    # US residency, from the profile address: "Do you currently reside within the continental United States?",
    # "Will you reside in the US during the full period of the internship?"
    if _has(r"\b(based|located|living|residing|reside|live)\b (with)?in (the )?(continental |contiguous |mainland )?(united states|u\.?s\.?a?\b)", L) \
            and _has(r"^(are|do|will) you", L) and _has(r"^united states|^usa?$", per["address"].get("country", "")) \
            and not _has(r"permanent|citizen|green card|outside", L):
        if _has(r"continental|contiguous|mainland", L) and _has(r"^(ak|hi|pr|gu|vi|alaska|hawaii|puerto rico)$", per["address"].get("state", "")):
            return None
        return tc("Yes", YES, note="US address (profile)")
    # "Do you currently reside in the state of <X>?" -> Yes only when <X> is the profile's state (current = permanent)
    m = re.search(r"^(do|are) you (currently )?(reside|live|living|residing)\w* in the state of ([a-z .]+?)\s*\??$", L)
    if m and per["address"].get("state_full") and per["address"].get("permanent_state", per["address"]["state_full"]) == per["address"]["state_full"]:
        here = m.group(4).strip().rstrip(".") in (per["address"]["state_full"].lower(), per["address"]["state"].lower())
        return tc("Yes" if here else "No", YES if here else NO, note="profile state of residence")
    if _has(r"can you start immediately|start (work )?immediately\?", L):
        return tc("No", NO, note=f"available from {av.get('start_date', 'May 2027')}")
    if _has(r"(which|what) location are you (currently )?based|where are you (currently )?based", L):
        return tc(f"{per['address']['city']}, {per['address']['state']}",
                  [_city(per), _stf(per), r"united states|\busa?\b"], query=per["address"]["state_full"])
    if _has(r"^current state$|^state of residence$|which state (do )?you (currently )?(reside|live)|state (do )?you (currently )?(reside|live) in", L):
        return tc(per["address"]["state_full"], [r"^new york$", r"^ny$", r"^new york,? (united states|usa?)$"], query="New York")
    # "have you used a backend language (Python, Java, Go, Node.js ...) to build a server-side application?" -> Yes when the profile lists Java / Node.js backend projects
    if choice and _has(r"have you used a (backend|back-end|server-side) (programming )?language", L) and _has(r"\bjava\b|node", L):
        return Answer("choice", YES, note="profile: backend projects in Java / Node.js")

    # sponsorship follow-up: "If yes, what type/kind?"
    if _has(r"^if yes,? (what|which) (type|kind)|what (type|kind) of (visa )?sponsorship", L):
        return tc(f"{p['work_authorization']['visa_status']} student visa (CPT, then OPT)",
                  [r"f-?1", r"\bcpt\b", r"\bopt\b", r"student visa", r"^other"], query="F-1")

    # referral / source
    if free and _has(r"^if (yes|so),? .{0,20}referr|referred by (who|whom)|name of (the )?(person|employee) who referred", L):
        return Answer("skip", "not referred") if not req else Answer("text", "N/A", note="not referred")
    if _has(r"were you referred|are you being referred|referred (to|by|for) (this|us|\w+)|referral program|did (someone|anyone|an? employee) refer", L):
        return tc("No", NO + [r"not referred", r"^none"], note="not referred")
    if free and _has(r"(please )?specify (the |your )?(referral )?source|^source (details|specify)|if (you (selected|indicated|chose)|other)[^?]{0,40}\bsource\b", L):
        return Answer("text", _hear_source(p)[0], note="where the bot found this job")
    if _has(HEAR_RX + r"|^(applicant|application|candidate|job|referral) source\s*\??$", L):
        text, src_opts = _hear_source(p)
        return tc(text, [*src_opts, *HEAR_PREFS, *_hear_ok(p), r"^\s*linkedin\s*/\s*job portal\s*$", r"internet", r"online", r"^other"],
                  query="Job", note="where the bot found this job")

    # travel / transportation / onsite
    if _has(r"\btravel\b", L) and _has(r"%|percent|willing|able|how much|comfortable|open to", L):
        return tc("Up to 25%", [r"^\s*(up to |0\s*[-–]\s*|less than |under |<\s*)25\s*%", r"^\s*(up to |0\s*[-–]\s*)?(10|15|20)\s*%",
                                r"^\s*yes\b", r"^\s*(up to )?\d{1,2}\s*%", r"^\s*0\s*%", r"none|no travel"], note="willing to travel")
    if _has(r"reliable (means of )?transportation|able to commute|means of commuting", L):
        return tc("Yes", YES, query="Yes")

    # education level / program / term
    if _has(r"most recent(ly)? completed|completed (form|level) of education|highest (level of )?(education|degree|schooling) "
            r"(you have |you've )?(completed|attained|achieved|obtained|earned)", L):
        return tc("High School Diploma", [r"high school|secondary|\bged\b|diploma"], query="High School")
    if _has(r"(education|degree)[^?]{0,20}(completed )?once you('ve| have)? graduat|(degree|level of education) (you will|you'll) (have|obtain|complete|earn)", L):
        return tc("Bachelor's Degree", [r"^(?!.*(master|m\.?b\.?a|doctor|ph\.?d|associate)).*bachelor", r"\bb\.?a\.?\b|\bb\.?s\.?\b"], query="Bachelor")
    # "Have you completed your undergraduate (or graduate) degree?" -> No, ONLY when the profile's highest completed degree is
    # a high-school diploma (a fact you entered); "will you have completed ... by" wording is not matched here
    if _has(r"^(have|did) you (already )?(complete|completed|finish|finished|earn|earned|obtain|obtained|receive|received) "
            r"(your |a |an )?(undergraduate|bachelor'?s?|college|university|4[- ]year)( or graduate)? degree", L) and \
            _has(r"high school|secondary|\bged\b", str((p.get("standard_answers") or {}).get("highest_completed_degree") or "")):
        return tc("No", NO, note="highest completed degree is a high-school diploma (profile)")
    if choice and _has(r"type of (opportunit(y|ies)|role|position|employment|job)s?[^?]{0,30}(interested|looking|seeking)|"
                       r"(interested|looking) (in|for) (an? )?(internship|full[- ]time|co-?op)", L):
        return Answer("choice", [r"^\s*internships?\b", r"\bintern(ship)?s?\b"], query="Intern", note="seeking a Summer 2027 internship")
    if _has(r"program type|type of (degree )?program|current(ly)? (enrolled )?program|degree program|"
            r"program (are you|you are) (currently )?(in|enrolled|pursuing)|academic program", L) and not _has(r"major|name of", L):
        if choice and _has(r"are you (currently )?enrolled", L):   # Yes/No list (Workday fills options late) or a degree list
            return Answer("choice", YES + [r"undergrad", r"bachelor", r"\bb\.?a\.?\b|\bb\.?s\.?\b"], query="Yes",
                          note="enrolled full-time (profile)")
        return tc("Undergraduate (Bachelor's)", [r"undergrad", r"bachelor", r"\bb\.?a\.?\b|\bb\.?s\.?\b"], query="Undergrad")
    if _has(r"which term|work term|term\(s\)|internship (term|season|session)|(term|season|session) (are you|would you like|you('d| would) like|"
            r"you are|availability)|which (season|semester)", L) and av.get("start_season"):
        return tc(av["start_season"], [rf"summer\s*'?(20)?{av['start_year'][2:]}\b", r"^\s*summer\b", r"summer"], query="Summer")
    if _has(r"(currently )?(a )?freshman or sophomore|(first|1st) or (second|2nd)[- ]year", L) and _has(r"fresh", edu["class_standing"]):
        return tc("Yes", YES)
    if _has(r"(final|last) internship before (you )?graduat", L):
        return tc("No", NO, note="freshman: more internships before graduating")
    m = re.search(r"by (\w+ )?(20\d\d),? will you (obtain|receive|complete|earn|have)", L)
    if m and _has(r"bachelor|degree", L):
        done = int(m.group(2)) >= int(edu["expected_graduation_year"])
        return tc("Yes" if done else "No", YES if done else NO, note=f"graduating {edu['expected_graduation_month']} {edu['expected_graduation_year']}")
    if _has(r"full[- ]time immediately after|start(ing)? full[- ]time (right )?after (your|the) internship", L):
        return tc("No", NO, note="freshman returning to school")
    # protected-veteran CATEGORY boxes (Oracle: "Disabled Veteran", "Active Duty Wartime or Campaign Badge Veterans",
    # "Recently Separated Veteran", ...): not a veteran (profile) -> leave every category unticked
    if kind == "checkbox" and _has(r"veteran|campaign badge|armed forces service medal", L) and \
            _has(r"\bnot (a |an )?(protected )?veteran\b", (p.get("eeo_demographics") or {}).get("veteran_status", "")):
        return Answer("skip", "veteran category left unticked (not a veteran, profile)")
    if _has(r"transitioning service member|active[- ]duty|military spouse|served in the (u\.?s\.? )?(military|armed forces)", L):
        return tc("No", NO)
    if _has(r"offer deadlines?|competing offers?|other (pending )?offers", L):
        return tc("No", NO)
    if _has(r"(previously )?completed an? (internship, )?(academic project|personal project|project)[^?]{0,40}related", L):
        return tc("Yes — personal projects: " + "; ".join(x.split(":")[0] for x in p["skills_and_projects"]["projects_summary"]),
                  YES, note="personal projects")

    # internship start month / start window
    if av and _has(r"month you (will be able to|can|could|are able to) start|start month (for|of) (the |your )?internship", L):
        return tc(av["start_month_year"], [rf"^\s*{av['start_month']}\b", rf"{av['start_month']}\s*{av['start_year']}"], query=av["start_month"])
    m = re.search(r"start between (.+?) and (.+?)(\?|$)", L)
    if av and m and _month_year(m.group(1)) and _month_year(m.group(2)):
        mine = _month_year(f"{av['start_month']} {av['start_year']}")
        ok = _month_year(m.group(1)) <= mine <= _month_year(m.group(2))
        return tc("Yes" if ok else "No", YES if ok else NO, note=f"available from {av['start_date']}")

    # "available for the entire duration (June 1 - August 31)?" -> compare with the profile's start/end dates
    m = re.search(r"(entire|full|whole) (duration|length|period).{0,80}?\(?\b([a-z]{3,9}\.? \d{1,2})(st|nd|rd|th)?\s*(?:-|–|—|to|through|until)\s*"
                  r"([a-z]{3,9}\.? \d{1,2})", L)
    if av.get("end_date_iso") and m:
        def md(x):
            mm = re.match(r"([a-z]{3})[a-z]*\.? (\d{1,2})", x)
            mon = next((i for i, n in enumerate(MONTHS, 1) if n.startswith(mm.group(1))), None) if mm else None
            return (mon, int(mm.group(2))) if mon else None
        a, b = md(m.group(3)), md(m.group(5))
        if a and b:
            s0, e0 = av["start_date_iso"].split("-"), av["end_date_iso"].split("-")
            ok = (int(s0[1]), int(s0[2])) <= a and (int(e0[1]), int(e0[2])) >= b
            return tc("Yes" if ok else "No", YES if ok else NO, note=f"available {av['start_date']} – {av['end_date']}")
    # "available to begin a (potential) full-time role in / before <year>" -> graduation year decides
    m = re.search(r"(available|able) to (begin|start) (a )?(potential )?full[- ]time (role|position|job)[^?]{0,30}?\b(in|before|by) ([a-z]+ )?(20\d\d)", L)
    if m and edu.get("expected_graduation_year"):
        ok = int(m.group(8)) > int(edu["expected_graduation_year"]) or (int(m.group(8)) == int(edu["expected_graduation_year"]) and m.group(6) != "before")
        return tc("Yes" if ok else "No", YES if ok else NO, note=f"graduating {edu.get('expected_graduation_month','')} {edu['expected_graduation_year']}")
    # "will you include a link on your resume to samples of projects you've worked on?" -> GitHub / portfolio are on it
    if _has(r"(include|including|provide)\w* a link[^?]{0,80}(samples?|projects?|portfolio|work)", L) and (p["links"].get("github") or p["links"].get("portfolio")):
        if choice:
            return Answer("choice", YES, note="résumé links GitHub + portfolio")
        if kind in ("text", "textarea"):
            return Answer("text", p["links"].get("portfolio") or p["links"]["github"])
    # export controls: "Are you any of the following: U.S. citizen, permanent resident, asylee/refugee ...?" -> No for non-citizens (profile)
    if choice and _has(r"export control|\bear\b|\bitar\b", L) and _has(r"citizen", L) and _has(r"permanent resident|lawful permanent|green card", L) \
            and not p["work_authorization"].get("is_us_citizen_or_pr"):
        return Answer("choice", NO + [r"none of (the )?(above|these)"], note="profile: not a U.S. citizen / permanent resident / protected individual")
    # "which role / type of engineering work best aligns with your interest?" -> software engineering
    if choice and (_has(r"(role|team|type of (engineering )?work|area)[^?]{0,60}(best aligns|align|most excited|most interested|interests? you most)", L)
                   or _has(r"(what|which) type of (software )?engineering( opportunit(y|ies))? (are you|is) (primarily |most )?interest", L)):
        return Answer("choice", [r"^software engineer", r"software (engineering|development)", r"\bswe\b", r"full[- ]?stack", r"back[- ]?end",
                                 r"software"], query="Software", note="CS major: software engineering")

    # office / location preference
    if _has(r"which state[^?]{0,40}remote|state (would|will) you (plan to )?work remotely|remote(ly)? from which state", L):
        return tc(per["address"]["state_full"], [r"^new york$", r"^ny$"], query="New York")
    if _has(r"(preferred|desired|prefer(red)?) (work |office )?location|location preference|(which|what) (of the following )?(office )?locations?[^?]{0,50}"
            r"(prefer|interested|open to|considered|work (from|in|at))|locations? (are )?you (are )?(interested|open|willing)|office locations? would you prefer|"
            r"location are you applying (for|to)", L):
        if kind == "checkbox_group":
            return Answer("choice", [US_LOCATION_ANY], extra={"multi": True}, note="willing to relocate anywhere in the US: all US locations")
        return tc("New York, NY (open to any US location)", [r"new york|\bnyc\b", r"no preference|any (location|office)|open to (any|all)|flexible",
                                                            r"remote", US_LOCATION_ANY], query="New York",
                  note="willing to relocate anywhere in the US")

    # short free-text answers composed from the profile (never for questions that need an artifact or link)
    if free and not _has(NO_ARTIFACT, L):
        co_l = _job(p)[0].lower()
        Lx = L.replace(co_l, "") if co_l else L
        if _has(WHY_INTERESTED + r"|tell us why you('re| are) interested|why you('re| are) interested in|interested in (this|the)[^?]{0,60}(position|role|internship)|what (attracted|attracts|draws|drew) you to", L) \
                and not _has(r"sponsor|visa|salary|relocat|\bandroid\b|\bios\b|\bgames?\b|hardware|\brobots?\b", Lx):
            return Answer("text", _compose(p, "why"), note="generated from profile")
        if _has(r"what do you (hope|want|expect) to (learn|gain|get out of)", L):
            return Answer("text", _compose(p, "learn"), note="generated from profile")
        if _has(r"why (you('re| are)|you would be) (a )?(good|great|strong) fit|why should we (hire|consider)|what makes you (a )?(good|great|strong)", L):
            return Answer("text", _compose(p, "fit"), note="generated from profile")
        if _has(r"bullet points? (showcasing|highlighting|demonstrating)|exceptional (ability|accomplishments?)|top (two|2|three|3) [^?]{0,40}accomplishments|list (2|3|two|three) (of your )?(key |top )?accomplishments", L):
            return Answer("text", _compose(p, "bullets"), note="generated from profile")
        if _has(r"(have you )?built or (worked on|contributed to) any (apps|applications|projects)", L) and not _has(r"android|ios|mobile|kotlin|swift", L):
            return Answer("text", _compose(p, "apps"), note="from approved proud_project")
        if _has(r"used any ai tools|ai (tools|assistants?) for (software|coding|development)", L):
            return Answer("text", _compose(p, "ai"), note="generated from profile (AI-tools answer)")
        if _has(r"top (1-2|one or two|two|1 or 2) (computer science |cs )?courses", L):
            return Answer("text", _compose(p, "courses"), note="generated from profile coursework")
    return None


def resolve(f: dict, p: dict) -> Answer:
    """The rules' answer; a question they can't settle gets the answer you saved for it, if any (question_queue.py)."""
    import question_queue
    return question_queue.settle(f, p, _resolve(f, p))


def _resolve(f: dict, p: dict) -> Answer:
    label = (f.get("label") or "").strip()
    L = label.lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    kind = f["kind"]
    req = f.get("required", False)
    per, links, edu, wa, eeo = p["personal"], p["links"], p["education"], p["work_authorization"], p["eeo_demographics"]
    choice = kind in CHOICE_KINDS
    prefs = p.get("form_preferences", {})

    def text_or_choice(text, prefs, query=""):
        return Answer("choice", prefs, query=query or (text if len(text) <= 20 else "")) if choice else Answer("text", text)

    def optional_skip(why="not in profile"):
        ai_note = ""
        if req:
            guess = _predict(f, p, label, L, kind, choice)
            if guess is not None:
                return guess
            import question_queue
            mine = question_queue.answer(f, p)       # your own saved answer goes before the AI helper
            if mine is not None:
                return mine
            ai = _ai_answer(f, p, choice)
            if isinstance(ai, Answer):
                return ai
            ai_note = f" — {ai}" if ai else ""
        return Answer("block", f"Required question not covered by profile: “{label}”{ai_note}") if req else Answer("skip", why)

    if not L:
        return optional_skip("no label")

    # ---------------- files
    if kind == "file":
        if _has(r"autofill|parse|import", L):
            return Answer("skip", "resume-autofill widget")
        near = f.get("near", "") or ""
        if re.search(r"transcript|cover letter|writing sample|portfolio", near, re.I) and \
                not re.search(r"resume|résumé|\bcv\b", near.split("Drop files")[0], re.I):
            what = re.search(r"transcript|cover letter|writing sample|portfolio", near, re.I).group(0).lower()
            return Answer("block", f"Required {what} upload (not the résumé): “{near[:120]}”") if req else Answer("skip", f"{what} upload (optional)")
        if _has(r"^drop files? here|^select files?$|drop files here or select files", L) and not _has(r"cover|transcript", L):
            return _resume_upload(p, note="Workday Resume/CV upload")
        if _has(r"^supporting documents", L):
            ctx = f.get("ctx", "")
            if re.search(r"resume|résumé|\bcv\b", ctx, re.I) and not re.search(r"cover", ctx, re.I):
                return _resume_upload(p, note="Oracle résumé slot")
            if req and not re.search(r"cover|other|transcript|portfolio", ctx, re.I):
                return Answer("block", f"Required Oracle upload not recognised as résumé (box text: “{ctx[:80]}”)")
            return Answer("skip", f"Oracle supporting-documents slot that isn't the résumé (“{ctx[:50]}”)")
        if _has(r"resume|résumé|\bcv\b|curriculum", L):
            return _resume_upload(p)
        # generic button label ("Upload", "Browse", "Attach") whose surrounding block is about the résumé
        # (Teradata/gr8People "Upload Resume" page): not a transcript / cover-letter slot
        if _has(r"^(upload|browse|choose( a)? file|select( a)? file|attach|add( a)? file)$", L) and \
                re.search(r"\b(upload|attach|add) (your |a )?(resume|résumé|cv)\b|^\s*(resume|résumé|cv)\b", near, re.I | re.M) and \
                not re.search(r"transcript|cover letter|writing sample|portfolio", near, re.I):
            return _resume_upload(p, note="résumé upload (from the surrounding text)")
        # a generic drop box whose section heading is exactly "Resume" / "CV" (SmartRecruiters "Choose a file or drop it here")
        if _has(r"^(choose|select|upload|browse|attach|add|drop)\b.*\b(file|files|here)\b", L) and \
                re.fullmatch(r"\s*(resume|résumé|cv|resume ?/ ?cv|résumé ?/ ?cv)\s*\*?\s*", f.get("section", "") or "", re.I):
            return _resume_upload(p, note="upload box under the “Resume” heading")
        if _has(r"cover", L):
            return Answer("block", "Required cover letter upload") if req else Answer("skip", "cover letter optional")
        # unlabeled required upload on an application ("From Device", "Upload", "Browse", "Attach") -> résumé
        if req and _has(r"^(upload|browse|choose|select|attach|add)?\s*(a |your )?(file|files|document|attachment)?s?$|from (device|computer)|"
                         r"^upload|^browse|^attach|drag (and|&) drop|drop (files|here)", L) and not _has(r"transcript|portfolio|sample|writing", L):
            return _resume_upload(p, note="unlabeled required upload treated as résumé")
        return optional_skip()

    # ---------------- never auto-answered / tightly limited questions, before every other rule and saved answer
    hit = _work_auth_guard(f, p, label, L, choice) or _schedule_guard(f, p, label, L, req, choice)
    if hit is not None:
        return hit

    # ---------------- common HR questions + short generated answers (see common_rules)
    hit = common_rules(f, p, label, L, kind, req, choice)
    if hit is not None:
        return hit

    # ---------------- user-approved answers (profile: availability, compensation, employment, proud_project)
    av, comp, emp = p.get("availability", {}), p.get("compensation", {}), p.get("employment", {})
    # general "something you've built / proud of" prompts only; platform-specific prompts (Android, iOS, ...) still go to you
    if kind in ("textarea", "text") and p["standard_answers"].get("proud_project") and \
            _has(r"(something|a project|anything) (you(['’]ve| have)|that you(['’]ve| have)) built|built that you(['’]re| are) proud|"
                 r"project (that )?you(['’]re| are) (most )?proud|proudest project|tell us about a project|describe a (personal |recent |past )?project", L) and \
            not _has(r"android|ios|swift|kotlin|mobile|game|unity|unreal|hardware|robot|embedded|machine learning|\bml\b|model|challeng|impact|why|learn", L):
        return Answer("text", p["standard_answers"]["proud_project"], note="approved proud_project answer")
    if av and _has(r"availab\w* to start|when (can|could|would) you (start|begin)|\bearliest\b[^?]{0,40}\b(start|begin)|"
                   r"(available|desired|preferred|anticipated|internship) start|start availability|availability (date|to start)|^date available$|^available (start )?date$", L):
        if f.get("inputType") == "date":
            return Answer("text", av["start_date_iso"])
        if choice:
            return Answer("choice", [rf"^\s*{av['start_month']}\b", rf"{av['start_month']}\s*{av['start_year']}",
                                     r"summer\s*" + av["start_year"], r"^\s*summer\b"], query=av["start_month"])
        if _has(r"month\(?s?\)?", L) and not _has(r"date", L):
            return Answer("text", av["start_month_year"])
        return Answer("text", av["start_date"])
    if av.get("end_date") and _has(r"(internship|availab\w*|available) (end|until|through)|end date of (your )?(availability|internship)|"
                                   r"(last|latest) (day|date) (you are |you're )?available|availab\w* (end|until)|when (can|could|would) you (finish|end)|"
                                   r"(desired|preferred|anticipated|expected) end date", L):
        if f.get("inputType") == "date":
            return Answer("text", av["end_date_iso"])
        if choice:
            return Answer("choice", [rf"^\s*{av['end_month']}\b", rf"{av['end_month']}\s*{av['end_year']}", r"^\s*aug"], query=av["end_month"])
        if _has(r"month\(?s?\)?", L) and not _has(r"date", L):
            return Answer("text", av["end_month_year"])
        return Answer("text", av["end_date"])
    if comp and _has(r"(expected|desired|target|anticipated)[^?]{0,20}(pay|salary|compensation|rate|wage)|"
                     r"(salary|pay|compensation) (expectation|requirement|range)|minimum (hourly )?(pay|rate)|"
                     r"(wage|salary|pay|compensation|rate) (are|do|would) you (seeking|expecting|looking for|want)", L):
        if not req:
            return Answer("skip", "pay left blank (optional)")
        if f.get("inputType") == "number" or _has(r"numbers? only|numeric|\$ ?amount", L):
            return Answer("text", comp["hourly_numeric"])
        if choice and f.get("options") and _has(r"hour|/hr|rate", L + " " + " ".join(f["options"]).lower()):
            want = float(comp["hourly_numeric"])           # pick the bracket containing the user's hourly number
            for o in f["options"]:
                nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", o)]
                if (len(nums) >= 2 and nums[0] <= want <= nums[1]) or (len(nums) == 1 and "+" in o and want >= nums[0]):
                    return Answer("choice", [rf"^\s*{re.escape(o.strip())}\s*$"], note=f"bracket containing ${comp['hourly_numeric']}/hr")
        if choice and any(re.search(r"prefer not|decline|not (to )?(say|share|disclose)", o or "", re.I) for o in (f.get("options") or [])):
            return Answer("choice", [r"prefer not to (say|share|disclose)", r"decline", r"not (to )?(say|share|disclose)"],
                          note="pay is negotiable (profile): prefer not to say")
        a = text_or_choice(comp["text_answer"], [r"negotiable", r"open", r"flexible"])
        if a.action == "text":
            a.extra["numeric_fallback"] = comp["hourly_numeric"]   # a box that drops letters: hourly rate instead
        return a
    if req and _has(r"^role description\s*$", L):
        return Answer("block", "This Workday site requires a Work Experience entry (Job Title, Company, Role Description) and "
                               "your profile lists no job — add one to profile.json's employment, or apply manually")
    if _has(r"^(add )?skills\s*$", L) and kind == "text":     # UKG: text box + Add button (chips)
        langs = (p.get("skills_and_projects", {}).get("languages") or [])[:5]
        if langs:
            return Answer("add_items", langs, note="skills from profile")
    if _has(r"^type to add skills|^(add )?skills\s*$", L) and kind == "combobox":
        langs = p.get("skills_and_projects", {}).get("languages") or []
        if langs:
            return Answer("choice", [rf"^{re.escape(langs[0])}$", rf"^{re.escape(langs[0])}\b"], query=langs[0], note="first skill from profile")
    if _has(r"\bzip\b|zip ?code|postal ?code|post ?code", L):
        return Answer("text", per["address"].get("zip", "")) if per["address"].get("zip") else optional_skip()
    if emp and _has(r"(current|most recent|present|latest)[^?]{0,20}(company|employer)|^employer|^(current )?company( name)?$", L) \
            and not _has(r"sponsor|visa|authori[sz]|require|relative|family|contractor|employee", L) \
            and not _has(r"^(have|are|do|did|were|will|is|has) you\b|agreement|restrict|non-?compete|provision|obligation", L):   # yes/no questions
        if not req:
            return Answer("skip", "optional employer")
        return Answer("text", emp["company_name_if_required"] if _has(r"company name|^company$", L) else emp["current_employer"])
    if emp and kind == "text" and _has(r"(current|most recent)[^?]{0,10}(job )?title|^job title", L):
        return Answer("text", emp["current_title"]) if req else Answer("skip", "optional title")

    # ---------------- portal (Workday / iCIMS) profile fields
    if _has(r"phone (device )?type|type of phone|phone device", L):
        if not req and prefs.get("skip_optional_phone", True):
            return Answer("skip", "optional phone field left blank")
        return text_or_choice("Mobile", [r"pers\w*\.? mobile", r"^mobile", r"\bmobile\b", r"^cell", r"personal"], query="Mobile")
    if _has(r"^address( line)? ?1|street address|^address$|mailing address|home address", L) and not _has(r"e-?mail|line ?2", L):
        street = per["address"].get("street")
        if street:
            ad = per["address"]
            # address-lookup comboboxes: only accept a suggestion that is in the profile's city / ZIP
            return Answer("text", street, extra={"suggest_must": [x for x in (ad.get("city"), ad.get("zip")) if x]})
        return Answer("block", f"Street address not in profile (needed for “{label}”)") if req else Answer("skip", "no street address")
    if _has(r"address line ?2|apartment|suite|apt\b", L):
        return Answer("skip", "address line 2 optional")
    if _has(r"^(today'?s )?date$|^signature date|^date signed|^today'?s date", L) and kind in ("text", "date"):
        import datetime as _dt
        d = _dt.date.today()
        return Answer("text", d.isoformat() if f.get("inputType") == "date" else d.strftime("%m/%d/%Y"))
    if _has(r"^(i have a )?preferred name$|use (a )?preferred name", L) and kind == "checkbox":
        return Answer("skip", "no separate preferred name")

    # ---------------- portal screening questions with a fixed truthful answer
    # salary-RANGE picker (Carnival: "Are you comfortable sharing a range…" with an opt-out pill): pay is negotiable -> opt out
    if choice and _has(r"salary|compensation|pay\b", L) and _has(r"range", L) and \
            any(re.search(r"prefer not|decline|not (to )?(say|share|disclose)", o or "", re.I) for o in (f.get("options") or [])):
        return Answer("choice", [r"prefer not to (say|share|disclose)", r"decline", r"not (to )?(say|share|disclose)"],
                      note="pay is negotiable (profile): prefer not to say")
    # government employment (Carnival's conflict-of-interest questions)
    if _has(r"(government|governmental|public sector)\b[^?]{0,40}\b(entity|agency|official|employee)|employee of (a|an|any) [^?]{0,60}government", L):
        if _has(r"family|relative|spouse|parent|sibling|household", L):
            ga = p["standard_answers"].get("family_government_employee")
            if ga in ("Yes", "No"):
                return text_or_choice(ga, YES if ga == "Yes" else NO)
            return Answer("block", f"Question about your family's government employment — not in your profile: “{label[:160]}”")
        emp = p.get("employment", {})
        if not _has(r"govern", json.dumps(emp).lower()):
            return Answer("choice", NO, note="no government employment in your profile") if choice \
                else Answer("text", "No", note="no government employment in your profile")
    if choice and _has(r"are you (a |an )?(current|former)[^?]{0,60}(employee|associate|team member)|current employee of|"
                       r"currently employed (by|with|at) (us|this company|our)|are you (a )?(current|former) contractor", L):
        return Answer("choice", [r"^\s*no\b", r"not (currently )?(a |an )?(current )?\w* ?employee"], note="not an employee of this company")
    if p["standard_answers"].get("relatives_at_company") == "No" and \
            _has(r"relatives?|family members?|related to (any|an|a) (current )?(employee|associate)|spouse|household member", L) and \
            _has(r"employ|work(s|ing)? (for|at|here)|associate|team member|staff", L) and not _has(r"emergency|contact|reference", L):
        if kind in ("text", "textarea"):
            return Answer("text", "N/A" if _has(r"name|list|who|which|if yes", L) else "No") if req else Answer("skip", "no relatives at this company")
        return Answer("choice", NO + [r"^\s*none\b", r"not applicable|n/?a"], note="no relatives at this company (you confirmed)")
    if choice and _has(r"(previously|ever) (worked|interned|been) (as )?(an? )?(intern|co-?op)\b[^?]{0,20}\b(at|with|for)\b|"
                       r"(previous|prior|past) (intern|co-?op)\w* (at|with)", L):
        return Answer("choice", NO, note="never interned at this company")
    # status-style options ("I have an F1/Student Visa", "I have an OPT/Grad Visa", ...): pick the F-1 one
    f1 = [o for o in (f.get("options") or []) if re.search(r"\bf-?1\b|student visa", o, re.I)]
    if choice and f1 and _has(r"sponsor|authori[sz]|visa|eligib", L) and p["work_authorization"].get("visa_status", "").lower().startswith("f-1"):
        return Answer("choice", [rf"^\s*{re.escape(f1[0].strip())}\s*$"], note="profile visa status: picked the F-1/student-visa option")
    if choice and _has(r"(require|need)\w* (an? )?(academic )?(opt|cpt)\b|\b(opt|cpt) or (cpt|opt|similar)", L) and wa.get("cpt_eligible") and \
            not _has(_PRIOR_CPT_OPT, L):             # needing CPT is not having used it
        return Answer("choice", YES, note="profile: will use CPT")
    if choice and _has(r"non-?compet|non-?solicit|restrictive covenant|agreement\(?s?\)?[^?]{0,60}restrict|"
                       r"bound by (any|a) (contract|agreement)[^?]{0,80}restrict", L):
        return Answer("choice", NO, note="student, no employment agreements")
    # marketing / news / talent-community opt-ins: opt out (profile.form_preferences.marketing_opt_out, default on)
    if _has(MARKETING_RX, L) and not is_sms_question(L) and prefs.get("marketing_opt_out", True):
        if kind == "checkbox":
            if req:
                return Answer("block", f"Form requires opting in to marketing / talent-community emails: “{label[:140]}”")
            if f.get("value"):
                return Answer("uncheck", note="pre-ticked marketing opt-in unticked")
            return Answer("skip", "marketing opt-in left unticked")
        if choice:
            return Answer("choice", [r"^\s*no\b", r"no,? thank", r"continue to apply", r"\bnot now\b", r"\bopt[- ]?out\b",
                                     r"\b(i )?do not (wish|want|consent)\b|\bdon'?t (wish|want)\b"], note="declined marketing opt-in")
        return Answer("skip", "marketing opt-in left blank") if not req else Answer("block", f"Marketing opt-in question: “{label[:140]}”")

    # ---------------- identity / contact
    if kind in ("text", "textarea") and _has(r"signature|sign (here|with|below)|type your (full )?name", L) and not _has(r"date", L):
        return Answer("text", per["full_name"], note="electronic signature: full name")
    if _has(r"\b(first|given|preferred|chosen)( name|name)\b|^preferred name|^(preferred|first) or (chosen|preferred|nick) ?name", L):
        return Answer("text", per["first_name"])
    if _has(r"\b(last|family|sur)\s?name\b", L):
        return Answer("text", per["last_name"])
    if _has(r"^(full |legal |your )?name\b\s*$|^full legal name|^name\s*\(", L):
        return Answer("text", per["full_name"])
    if _has(r"e-?mail", L) and kind not in ("checkbox", "radio", "yesno", "checkbox_group", "select"):   # never type an address into a yes/no
        return Answer("text", per["email"])
    if _has(r"phone|mobile|cell", L) and len(L) <= 60 and "?" not in L and not _has(r"opt.?in|message|consent|sms", L):   # a phone field, not a question that mentions one
        if choice or _has(r"country( code)?|ext", L):
            if not req and prefs.get("skip_optional_phone", True):
                return Answer("skip", "optional phone field left blank")
            return Answer("choice", [r"united states", r"\+1\b", r"^us\b"], query="United States") if choice else optional_skip()
        if not req and prefs.get("skip_optional_phone", True):
            if f.get("value") and kind == "text":
                return Answer("clear", note="optional phone number cleared (prefilled)")
            return Answer("skip", "optional phone number left blank")
        return Answer("text", per["phone_formatted"], note="required phone number")

    # ---------------- links
    if _has(r"linkedin", L):
        return Answer("text", links["linkedin"])
    if _has(r"github", L):
        return Answer("text", links["github"])
    if _has(r"portfolio|personal (web)?site|^website|website url|other (website|link)|^links?$", L):
        return Answer("text", links["portfolio"])
    m = re.match(r"^(link|url|website) ?(\d)$", L)
    if m:   # Oracle "Supporting Documents and URLs": Link 1 / Link 2 / Link 3
        order = [links["linkedin"], links["github"], links["portfolio"]]
        n = int(m.group(2))
        return Answer("text", order[n - 1]) if n <= 3 and order[n - 1] else optional_skip()
    if _has(r"^supporting documents( and urls)?$", L):
        return Answer("skip", "section heading (résumé uploaded separately; links filled below)")
    if _has(r"^(legal |full )?middle (name|initial)", L):
        mid = str(per.get("middle_name") or "").strip()       # only ever what you put in profile.json personal.middle_name
        if mid:
            return Answer("text", mid[0] if _has(r"initial", L) else mid, note="middle name (profile)")
        return Answer("skip", "no middle name in profile") if not req else Answer("block", f"Required middle name (not in profile): “{label}”")
    if _has(r"twitter|x\.com|dribbble|behance|stack ?overflow|kaggle|leetcode", L):
        return optional_skip()

    # ---------------- work authorization (most specific first)
    # "require our company to file a petition ... for employment-based immigration status?" (profile: requires sponsorship -> Yes)
    if _has(r"file a petition|employment.{0,3}based immigration|immigration (petition|status) on your behalf|"
            r"(require|need)\w*[^?]{0,60}(help you )?(to )?(obtain|apply for|secure)[^?]{0,25}(employment |work )?visa", L) and \
            p["work_authorization"].get("requires_sponsorship_now_or_future"):
        return text_or_choice("Yes", YES)
    if choice and _has(r"currently (pursuing|enrolled in) (a )?bachelor'?s? or master'?s", L):
        return Answer("choice", [r"^bachelor"], note="B.A. student")
    if _has(r"sponsor", L):
        if _has(r"without\s+(the\s+)?(need|requir\w*|any)?[^?]{0,30}sponsor", L) and _has(r"authori[sz]ed|eligible|able to work", L):
            return text_or_choice("No", NO)  # "authorized to work without sponsorship?" -> No
        if _has(r"(require|need|request)\w*[^?]{0,80}sponsor|sponsor\w*[^?]{0,40}(require|need)", L) and not _has(r"\bnot\b", L):
            return text_or_choice("Yes", YES)
        return Answer("block", f"Ambiguous visa/sponsorship question: “{label}”")
    if _has(r"(legally|currently)?\s*(authori[sz]ed|eligible|permitted|able) to (legally )?(work|be employed)|(legal )?authori[sz]ation to work|right to work|work authori[sz]ation\??$", L) \
            and not _has(r"\b(status|type of|which (visa|status|type)|what (type|kind|status|visa)|explain)\b", L):
        return text_or_choice("Yes", YES)
    if _has(r"visa|immigration status|work authori[sz]ation (status|type)|citizenship status|authori[sz]ation status", L):
        return text_or_choice(f"{wa['visa_status']} (CPT eligible)", [r"f-?1", r"student visa", r"\bcpt\b", r"\bopt\b"], query="F-1") \
            if not _has(r"explain|describe", L) else Answer("text", wa["sponsorship_explanation"])
    if not wa.get("is_us_citizen_or_pr") and _has(r"only (u\.?s\.?|united states) citizens|(u\.?s\.?|united states) citizenship (is )?(required|requirement)|"
                                                   r"meet the citizenship requirement", L):
        return Answer("block", f"Not eligible: role requires U.S. citizenship (“{label[:120]}”) — dismiss it")
    if _has(r"\bu\.?s\.? citizen|united states citizen|are you a citizen", L):
        return text_or_choice("No", NO)
    cit = wa.get("citizenship_country")
    if wa.get("requires_export_license") is False and _has(r"(require|need)\w* (an |a )?(u\.?s\.? )?(government )?export (control )?licen[cs]e|"
                                                           r"export licen[cs]e (be )?(required|needed)", L):
        if cit and re.search(rf"\b{re.escape(cit)}\b", L, re.I):
            return Answer("block", f"Export-license question names {cit} — needs your judgement: “{label}”")
        return text_or_choice("No", NO)
    # export-control status list: "Are you one of the following? U.S. Citizen or National / Lawful Permanent Resident /
    # Refugee / Asylum / Special Agricultural Worker …" -> a student-visa holder is none of these
    if not wa.get("is_us_citizen_or_pr") and _has(r"are you (one|any) of the following", L) and \
            _has(r"citizen", L) and _has(r"permanent resident", L) and _has(r"refugee|asylum|asylee", L):
        return Answer("choice", NO, note="profile: not a U.S. citizen, permanent resident, refugee, asylee or SAW") \
            if choice else Answer("text", "No")
    if cit and _has(r"^country \d name$|^country of citizenship \d$", L):
        if _has(r"^country 1", L):
            return (Answer("choice", [rf"^\s*{re.escape(cit)}\s*$"], query=cit, note="citizenship (profile)")
                    if choice else Answer("text", cit, note="citizenship (profile)"))
        return Answer("skip", "single citizenship (profile)")
    if _has(r"\b(export control|itar|u\.?s\.? person)\b|countries of which you are a citizen", L):
        if choice and _has(r"are you a u\.?s\.? person", L):
            return Answer("choice", NO, note="profile: not a U.S. person")
        # "list countries of citizenship (and when obtained)" -> approved answer from the profile
        if cit and kind in ("text", "textarea") and _has(r"countr(y|ies)[^?]{0,40}citizen", L):
            return Answer("text", wa.get("citizenship_export_control_answer") or cit, note="approved export-control citizenship answer") \
                if (wa.get("citizenship_export_control_answer") or not _has(r"when|date|obtain", L)) else \
                Answer("block", f"Export-control question needs your judgement: “{label}”")
        return Answer("block", f"Export-control question needs your judgement: “{label}”")
    if _has(r"dual (citizenship|nationality)|second (citizenship|nationality)|other (citizenship|nationalit)|additional (citizenship|nationalit)", L):
        if not req:
            return Answer("skip", "single citizenship (profile)")
        return Answer("choice", [r"^\s*(none|not applicable|n/?a|no dual|no other)\b"], query="None",
                      note="single citizenship (profile)") if choice else Answer("text", "None")
    if _has(r"citizenship|country of (citizenship|nationality)|nationality", L) and not _has(r"status", L):
        if cit:
            return text_or_choice(cit, [rf"^{cit}$", cit], query=cit)
        return Answer("block", f"Citizenship/nationality question (not in profile): “{label}”") if req else Answer("skip", "not in profile")
    if _has(r"security clearance|clearance", L):
        return text_or_choice("No", NO)

    # ---------------- education
    if _has(r"\bgpa\b|grade point", L):
        wrong = gpa_problem(p)
        if wrong:
            return Answer("block", f"Required GPA field ({wrong} — fix it, then Retry): “{label}”") if req else Answer("skip", "GPA left blank")
        if parse_gpa(edu.get("gpa")):
            # only a plain "your GPA" box gets the profile value; other GPAs, other scales and choices are the student's call
            other = _has(_OTHER_GPA, re.sub(_OWN_GPA, " ", L)) or \
                (_has(r"scale|out of|/\s*\d", L) and not _has(r"(?<![\d.])4(\.0+)?(?![\d.]*\d)", L))
            if kind in ("text", "textarea") and not other:
                stale = bool(f.get("value")) and not _same_gpa(f["value"], p)      # e.g. "N/A" in a draft saved before you had one
                return Answer("text", gpa_text(f, p), note="college GPA (profile)", extra={"override_prefill": True} if stale else {})
            return Answer("block", f"Required GPA field needs your answer: “{label}”") if req else Answer("skip", "GPA left blank")
        if req and kind in ("text", "textarea") and f.get("inputType") not in ("number",):
            return Answer("text", "N/A", note="first-semester freshman, no GPA yet (profile gpa_note)")
        return Answer("block", f"Required GPA field (first-semester freshman, no GPA yet): “{label}”") if req else Answer("skip", "GPA left blank")
    if _has(r"\bsat\b", L):
        return Answer("text", edu["sat_score"]) if req and not choice else optional_skip()
    if _has(r"(which|what) (college|university|school|college/university|university/college)\w* (did|do) you (currently )?attend|"
            r"(college|university|school|institution) (you )?(are )?(currently )?attend(ing)?\b|"
            r"(which|what) (college|university|school)\w* are you (currently )?attending", L) and not _has(r"high school|year|when|how long", L):
        return text_or_choice(edu["university"], [rf"^{_uni(edu)[0]}$", _uni(edu)[1], r"^other\b"], query=_uni(edu)[2])
    if _has(r"school|university|college|institution", L) and not _has(r"high school|year|standing|level|graduat|attend|enrolled|are you", L):
        return text_or_choice(edu["university"], [rf"^{_uni(edu)[0]}$", _uni(edu)[1], r"^other\b.*(not listed|school)", r"^(school )?not listed"], query=_uni(edu)[2])
    if _has(r"^degree|degree (type|level)|highest (level of )?education|degree you", L):
        # never let "B.A." match inside "M.B.A." / pick a master's option
        return text_or_choice("Bachelor of Arts", [r"^(?!.*(master|m\.?b\.?a|mba|doctor|ph\.?d)).*bachelor'?s?\s*(of|in)?\s*arts",
                                                   r"^\s*b\.?a\.?\s*$", r"^\s*b\.a\.?\b|\(b\.?a\.?\)",
                                                   r"^(?!.*(master|m\.?b\.?a|mba)).*bachelor"], query="Bachelor")
    if _has(r"discipline|major|field of study|area of study|concentration", L) and not _has(r"disabilit|major life", L):
        return text_or_choice(edu["major"], [r"^computer science$", r"computer science", r"computer (and|&) information sciences?",
                                             r"^computer (sci|and info)", r"^computing\b"], query="Computer Science")
    if _has(r"\bminor\b", L):
        return text_or_choice(edu["minor"], [r"^math", r"mathematics"], query="Math") if req else Answer("skip", "minor optional")
    if _has(r"(year in school|class standing|current (year|standing)|academic (year|standing|level)|year of study|"
            r"grade level|school year|current level|what year are you)", L):
        return text_or_choice(f"{edu['class_standing']} (Class of {edu['expected_graduation_year']})", [r"fresh", r"first[- ]?year", r"\b1st\b", rf"\b{edu['expected_graduation_year']}\b"])
    # internship target/desired start date (user 2026-11-30: late May / early June 2027)
    if _has(r"(target|desired|preferred|ideal|anticipated|expected) (internship )?start date", L) and not _has(r"graduat|school|degree|program|college", L):
        if kind == "date" or _has(r"mm/dd|mm-dd", L):
            return Answer("text", "06/01/2027", note="internship start: June 1, 2027")
        return text_or_choice("June 1, 2027", [r"^\s*(early )?june\b", r"^\s*(late )?may\b", r"\b2027\b"], query="June")
    if _has(r"start (date )?(month|year)|start date", L) and not _has(r"availab|internship|when can|earliest", L):
        if _has(r"month", L):
            return text_or_choice(edu["start_month"], [rf"^{edu['start_month']}", r"^aug"])
        if _has(r"year", L):
            return text_or_choice(edu["start_year"], [rf"^{edu['start_year']}$"], query=edu["start_year"])
        return Answer("block", f"Ambiguous start-date field: “{label}”") if req else Answer("skip", "ambiguous start date")
    if _has(r"(end|graduation|grad|completion) (date )?(month|year)|expected grad|graduation date|graduation year|date of graduation|"
            r"when (do|will) you (expect to )?graduate|when are you graduating|anticipated graduation|class year|class of", L):
        y, m = edu["expected_graduation_year"], edu["expected_graduation_month"]
        # "May/June 2030", or a capped list: "January 2029 or later" (any earlier-or-equal year + "or later")
        later = rf"\b(20[0-2]\d|{y})\b[^0-9]{{0,4}}(or|and) (later|after|beyond)"
        if _has(r"month\s*(and|&|/)\s*year|mm/yyyy|month,? year", L):
            return text_or_choice(f"{m} {y}", [rf"{m}\s*{y}", rf"{m}\W.{{0,8}}{y}", rf"\b{y}\b", later], query=y)
        if _has(r"month", L):
            return text_or_choice(m, [rf"^{m}", r"^0?5$"])
        if _has(r"year|class", L):
            return text_or_choice(y, [rf"^{y}$", rf"\b{y}\b", later], query=y)
        if f.get("inputType") == "date":
            return Answer("text", f"{y}-05-15")
        if f.get("inputType") == "month":
            return Answer("text", f"{y}-05")
        return text_or_choice(f"{m} {y}", [rf"{m}\s*{y}", rf"{m}\W.{{0,8}}{y}", rf"\b{y}\b", later], query=y)

    # ---------------- EEO: voluntary self-ID, answered with what the profile says. "Decline…" picks the form's decline option,
    # an empty setting leaves it blank (a required one goes to Needs Me): never a guess
    def eeo_answer(key, prefs, query, **kw):
        how, text = _eeo(p, key)
        if not choice:
            return optional_skip()
        if not how:
            import question_queue
            return (question_queue.answer(f, p) or Answer("block", f"Required question not covered by profile: “{label}”")) if req else Answer("skip", "not set in the profile")
        return Answer("choice", EEO_DECLINE, query="decline", **kw) if how == "decline" else Answer("choice", prefs(text), query=query, **kw)

    if _has(r"gender|\bsex\b", L) and not _has(r"orientation|transgender|identi(ty|fy).*trans|pronoun", L):
        return eeo_answer("gender", lambda _: _gender_prefs(p), eeo.get("gender"))
    if _has(r"hispanic|latin[oax]", L) or (_has(r"ethnic origin|^ethnicity$", L) and any(re.search(r"hispanic", o, re.I) for o in f.get("options", []))
                                          and len(f.get("options", [])) <= 3):
        yes = _has(r"^\s*(yes|hispanic|latin)", _eeo(p, "hispanic_or_latino")[1])
        return eeo_answer("hispanic_or_latino", lambda _: [r"^\s*yes\b", r"^\s*(i am )?hispanic"] if yes else [r"^\s*no\b", r"not hispanic"], "Yes" if yes else "No")
    if _has(r"\brace\b|ethnicity|racial", L):
        black = _has(r"black|african", _eeo(p, "race_ethnicity")[1])
        return eeo_answer("race_ethnicity", lambda t: [re.escape(t), *([r"black"] if black else [])], "Black" if black else eeo.get("race_ethnicity"))
    if _has(r"veteran", L):
        # anchored at the start: an unanchored "not a protected veteran" also matched "I identify as a Veteran, just not
        # a Protected Veteran" / "Veteran but Not a Protected Veteran", which claim veteran status (fixed 2026-11-30)
        not_vet = [r"^\s*(no,?\s*)?i am not a veteran\b", r"^\s*not a veteran\b",      # user confirmed 2026-11-30: not a veteran
                   r"^\s*(no,?\s*)?i am not a protected veteran\b", r"^\s*not a protected veteran\b", r"^\s*no\b(?!.*\bidentify as a veteran)",
                   r"(decline|do not wish|don'?t wish|prefer not|choose not) to (self[- ]?)?(identify|answer|disclose)"]
        is_not = _has(r"^\s*no\b|\bnot\b", _eeo(p, "veteran_status")[1])
        return eeo_answer("veteran_status", lambda t: not_vet if is_not else [rf"^\s*{re.escape(t)}\s*$"], "not a protected" if is_not else eeo.get("veteran_status"),
                          extra={"override_prefill": True})
    if _has(r"disabilit|^please check one of the boxes below|^are ?you ?disabled$", L):      # OFCCP CC-305 self-ID form
        yes = _has(r"^\s*yes\b|^\s*i have\b", _eeo(p, "disability_status")[1])
        return eeo_answer("disability_status", lambda _: [r"^\s*yes\b"] if yes else
                          [r"^\s*no,? i (do not|don'?t) have a disability", r"^\s*i (do not|don'?t) have a disability", r"^\s*no\b"], "Yes" if yes else "No")
    if _has(r"sexual orientation|transgender|pronoun|lgbt", L):
        if req and choice:
            return Answer("choice", DECLINE)
        return Answer("skip", "not in profile")

    # ---------------- misc yes/no with a clear profile answer
    if _has(r"how (did )?you (hear|heard|find|found|learn|learned)|where did you (hear|find|learn)|referral source|^source\b", L):
        text, src_opts = _hear_source(p)
        return text_or_choice(text, [*src_opts, *HEAR_PREFS, *_hear_ok(p), r"internet", r"^other"], query="Job")
    if _has(r"18 years|age of 18|over 18|at least 18", L):
        return text_or_choice("Yes", YES)
    prefs = p.get("form_preferences", {})
    # "Does a (primarily) remote internship structure align with your expectations?" -> Yes when the profile lists Remote
    # among preferred locations (or form_preferences.open_to_remote is true); otherwise the question stays in Needs Me
    open_remote = prefs.get("open_to_remote")
    if open_remote is None:
        open_remote = any(_has(r"^\s*remote\b", x) for x in per["address"].get("preferred_locations") or []) or None
    if open_remote is not None and _has(r"\bremote(ly)?\b", L) and \
            _has(r"\b(align|aligns|comfortable|okay|ok with|open to|willing|interested in|able to|fine with|acceptable)\b", L) and \
            not _has(r"\bonly\b|exclusively|which state|from (which|what) (state|country)|outside (the )?(u\.?s|united states)|abroad", L):
        if open_remote:
            return text_or_choice("Yes", YES_RELOCATING if _has(r"in[- ]?office|on[- ]?site|hybrid|in[- ]person", L) else YES, query="Yes")
    # In-office / hybrid / on-site availability -> Yes (profile: willing to relocate anywhere in the US)
    if prefs.get("available_onsite_or_hybrid") and \
            _has(r"in[- ]?office|on[- ]?site|\bhybrid\b|in[- ]person|anchor days|come (in )?(in)?to (the|our|one of our)[^?]{0,40}office|"
                 r"works? (from|in|at|out of) (the|our|one of our)[^?]{0,40}(office|headquarters|\bhq\b)|days a week[^?]{0,30}office|office[^?]{0,40}days a week|commut|report to (the|our)[^?]{0,20}office", L) and \
            _has(r"\b(able|willing|available|can you|are you|comfortable|commit|open to)\b", L):
        return text_or_choice("Yes", YES_RELOCATING, query="Yes")
    # Text-message / SMS consent (updates, alerts, marketing): opt out (profile.form_preferences.sms_opt_out, default on)
    if is_sms_question(L):
        opt_out = prefs.get("sms_opt_out", True)
        if kind == "checkbox":
            if req and opt_out:
                bundled = " (bundled with other terms)" if _has(r"terms|privacy|policy|acknowledge|certify", L) else ""
                return Answer("block", f"Form requires agreeing to text messages{bundled} — you opted out of SMS: “{label[:140]}”")
            if req:
                return Answer("check", True, note="required SMS consent (sms_opt_out is off)")
            if f.get("value"):
                return Answer("uncheck", note="pre-ticked SMS consent unticked (opted out)")
            return Answer("skip", "SMS consent left unticked (opted out)")
        if choice:
            if opt_out or not req:
                return Answer("choice", SMS_NO, note="declined text messages (opted out)")
            return Answer("choice", [r"^\s*(yes|i consent|i agree|ok|agree)"], note="required SMS consent (sms_opt_out is off)")
        return Answer("skip", "SMS question left blank (opted out)") if not req else Answer("block", f"Text-message question: “{label[:140]}”")
    # "How should we contact you?" with an SMS/text option: prefer email
    if choice and _has(r"(preferred|best) (way|method|means)[^?]{0,20}(contact|reach|communicat)|how (should|would you like|can) we (contact|reach|communicate)|"
                       r"contact (method|preference)|communication (preference|method)|notification (preference|method)|how (would you like|do you want) to (be contacted|receive)", L) \
            and any(re.search(r"\btexts?\b|\bsms\b|e-?mail", o, re.I) for o in (f.get("options") or [])):
        return Answer("choice", [r"^\s*e-?mail(\s*only)?\s*$", r"\be-?mail\b(?!.{0,15}(text|sms|phone))", r"\be-?mail\b"], note="contact by email (SMS opted out)")
    if choice and _has(r"are you (currently )?(enrolled|a (current )?student|attending|pursuing)", L):
        return Answer("choice", YES)
    if _has(r"where (do|will) you (intend|plan|expect) to work|intend to work from|country (you will|you'll) work", L):
        return text_or_choice(f"{per['address']['city']}, {per['address']['state']}, United States",
                              [r"^united states( of america)?$", r"^usa?$", r"united states"], query="United States")
    if _has(r"programming languages?", L):
        return Answer("text", ", ".join(p["skills_and_projects"]["languages"])) if not choice else optional_skip()
    if _has(r"\blanguages?\b", L) and kind == "checkbox_group":
        langs = p["skills_and_projects"]["spoken_languages"] + ["Oromo"]
        return Answer("choice", [rf"^{re.escape(x)}" for x in langs], extra={"multi": True})
    if _has(r"\blanguages?\b", L) and kind in ("text", "textarea") and _has(r"speak|spoken|fluent|language skill", L):
        return Answer("text", ", ".join(p["skills_and_projects"]["spoken_languages"]))
    if kind == "checkbox" and _has(r"still (a )?student|currently (a )?student|currently enrolled|in progress", L):
        return Answer("check", True)
    if _has(r"relocat", L):
        if kind == "checkbox":
            return Answer("check", True, note="willing to relocate (profile)")
        return text_or_choice("Yes", YES_RELOCATING)
    if _has(r"(previously|ever|currently|have you) (been )?(work|employ)\w*( as an? (employee|contractor|consultant|temp\w*|intern))? (for|at|by|with)|former employee|prior (u\.?s\.? |federal )?government employment|(previously|ever) (been )?employed by (the )?(u\.?s\.? |federal )?government", L) and \
            not _has(r"python|java\b|c\+\+|language|framework|\btools?\b|software|technolog|project|\bteams?\b|\bdata\b|customers?|clients?|children|"
                     r"remote|on-?site|shift|weekend|overtime|abroad|startup|agile|environment|deadline", L):
        return text_or_choice("No", NO)
    if _has(r"^\s*(city|town|city ?/ ?town)\s*$", L) and kind in ("text", "combobox"):
        return Answer("text", per["address"]["city"])          # address block: the city alone (state has its own field)
    if _has(r"^(current |present )?location|^city|where are you (currently )?(located|based)|current city", L):
        return text_or_choice(f"{per['address']['city']}, {per['address']['state']}",
                              [rf"^\s*{_city(per)},? ({_st(per)}|{_stf(per)})", rf"{_city(per)}.*{_stf(per)}", _city(per), _stf(per),
                               # fixed lists like "In or near Durham, NC / Willing to relocate to ..." -> the relocate option
                               r"^\s*(yes,? )?(i am |i'm )?willing to relocate", _NOT_NEG + r".*\b(will|would|willing to|plan to|happy to) relocat"],
                              query=per["address"]["city"])
    if per["address"].get("permanent_state") and _has(r"state (that |where |in which )?you (permanently|legally) (reside|live)|"
                                                      r"permanent (state|residence state|home state)|state of (permanent|legal) residence|home state", L):
        st, ab = per["address"]["permanent_state"], per["address"].get("permanent_state_abbr", "")
        return text_or_choice(st, [rf"^{st}$", rf"^{ab}$", st], query=st)
    if _has(r"^state|province|what state|state (are you|do you) (currently )?(located|live|reside)|state of residence", L):
        return text_or_choice(per["address"]["state_full"], [r"^new york$", r"^ny$"], query="New York")
    if _has(r"^country|country(/| or |/ ?)region of residence|country of residence|^select a country|where do you (currently )?(live|reside)", L) \
            and not _has(r"citizenship|nationality", L):
        return text_or_choice(per["address"]["country"], [r"^united states( of america)?$", r"^usa?$", r"^united states\b(?! minor)"], query="United States")
    if _has(r"^organization", L):
        return Answer("text", edu["university"]) if req else Answer("skip", "optional")
    if kind in ("checkbox", "checkbox_group", "radio", "select", "yesno", "combobox") and \
            _has(r"acknowledge|i agree|agree to|\bi accept\b|^accept$|accept (the )?(terms|privacy|policy)|consent|certify|privacy (policy|notice|statement)|terms|attest|i understand|confirm that|"
                 r"i have read|information notice|personal data|data (protection|privacy)|\bgdpr\b|privacy|"
                 r"i confirm (that )?(all |the )?(answers|information)[^?]{0,60}(true|accurate|correct)", L) \
            and not _has(r"sms|text message|marketing|newsletter|future (jobs|opportunities)|arbitration|waive", L):
        if kind == "checkbox":
            return Answer("check", True) if req else Answer("skip", "optional consent")
        return Answer("choice", [r"^\s*(yes|i agree|agree|i accept|accept|i acknowledge|acknowledge|i understand|confirm|i have read)"]) if req else Answer("skip", "optional consent")

    return optional_skip("unrecognized optional question")


# ---------------- guarded AI fallback (ai_answers.py; off unless config.AI_ANSWERS_ENABLED): after the rules, approved
# answers and the prediction layer. Returns an Answer, or a short escalation note for the Needs Me reason, or None.
def _ai_answer(f, p, choice):
    try:
        import ai_answers
        s = ai_answers.suggest(f, p)
    except Exception as e:                       # never let the helper break form filling
        return f"AI helper error ({type(e).__name__})"
    if s is None:
        return None
    if not s.ok:
        return s.escalate
    note = f"AI from profile ({', '.join(s.facts_used[:4])}; confidence {s.confidence:.2f}{'; cached' if s.cached else ''})"
    if choice:
        return Answer("choice", [rf"^\s*{re.escape(s.answer)}\s*$"], query=s.answer if len(s.answer) <= 40 else "", note=note)
    return Answer("text", s.answer, note=note)


# ---------------- prediction layer (user approved 2026-11-30): last resort for REQUIRED routine questions that no rule
# matched. Answers only from profile facts / approved answers, logs "predicted from profile", and never guesses on
# essays, legal/criminal/medical/clearance/citizenship-list/salary/GPA questions or schedules that may not fit.
_PRED_RISKY = re.compile(
    r"convict|felony|criminal|arrest|misdemeanor|disab|medical|drug|clearance|citizen|national of|passport|asylum|refugee|"
    r"export|itar|ofac|sanction|salary|compensation|pay (rate|range|expectation)|gpa|grade point|sat\b|act score|"
    r"\bexplain|\bdescribe|tell us|\bwhy\b|what (is|are|was) your|how (do|did|would|many|much)|\bshare\b|\blink\b|\burl\b|upload|"
    r"\bco-?op\b|6[- ]month|six[- ]month|\bfall\b|\bspring\b|\bwinter\b|part[- ]time|during the (school|academic) year|relocat\w* (abroad|outside)|"
    r"security code|verification code|one[- ]time|signature|sign here|initials", re.I)
_PRED_YES_ONLY = [r"^\s*yes\b", r"^\s*(i )?(agree|acknowledge|accept|confirm|certify|understand)"]
_PRED_NO_ONLY = [r"^\s*no\b", r"^\s*(i )?(have|am|do) not\b", r"^\s*never\b", r"^\s*none\b"]


def _predict(f, p, label, L, kind, choice):
    def ans(text, prefs, why):
        if choice:
            opts = f.get("options") or []
            if opts and not pick_option(opts, prefs):
                return None
            return Answer("choice", prefs, query=text, note=f"predicted from profile: {why}")
        return Answer("text", text, note=f"predicted from profile: {why}") if kind in ("text",) and len(text) < 40 else None
    if kind in ("textarea", "file") or len(L) > 400 or _PRED_RISKY.search(L):
        return None
    edu = p["education"]
    # prior relationship with THIS employer: profile has no employment besides student roles -> No
    if re.search(r"(currently|ever|previously|in the past|before|prior)\b[^?]{0,80}\b(employed|worked|work(ing)? for|provided services|"
                 r"contract(or| worker)?|consultant|temp(orary)?( worker)?|vendor|intern(ed)?)\b[^?]{0,60}\b(for|with|by|at|to)\b|"
                 r"(have you|did you)[^?]{0,20}appl(y|ied)\b[^?]{0,60}\b(before|previously|in the past|within the (past|last))|"
                 r"(have you|did you)( ever)? (work(ed)?|been employed) (for|with|at)\b[^?]{0,60}\b(in the past|before|previously)", L) \
            and not re.search(r"internships? (experience|program)s? (in general|anywhere)|any (company|employer)", L):
        return ans("No", _PRED_NO_ONLY, "no prior employment/contract/application with this employer (approved answers #3/#4)")
    # agreements with a current/previous employer (non-compete, IP / invention assignment, restrictions): approved #4 -> No
    if re.search(r"(current|previous|former|prior|past)[ /a-z]{0,20}employer", L) and \
            re.search(r"non-?compete|restrict|assignment of (rights|inventions)|agreement|provision|obligation", L):
        return ans("No", _PRED_NO_ONLY, "no employer agreements/restrictions (approved answer #4)")
    # class year / degree / graduation date (profile education)
    if re.search(r"(class|academic|school|college) (year|standing|level|status)|year (in|of) (school|college|study)|current (year|grade) level", L):
        return ans(edu["class_standing"], [r"freshman|first[- ]year|\b1st\b|^\s*1\b"], "class standing")
    if re.search(r"(expected|anticipated|projected)?\s*graduation (date|year|month|term)|when (do|will) you graduate|graduat\w* (date|year)", L):
        return ans(f"{edu['expected_graduation_month']} {edu['expected_graduation_year']}",
                   [rf"{edu['expected_graduation_month']}\s*{edu['expected_graduation_year']}", rf"spring\s*{edu['expected_graduation_year']}",
                    rf"^\s*{edu['expected_graduation_year']}\b"], "expected graduation")
    if re.search(r"(degree|program) (type|level)|level of (degree|education|study)|degree (are you )?(currently )?(pursuing|seeking|enrolled)", L):
        return ans("Bachelor's", [r"^\s*bachelor", r"undergrad", r"\bb\.?a\.?\b|\bb\.?s\.?\b"], "B.A. student")
    if re.search(r"currently enrolled|enrolled (in|at) (a|an) (accredited|degree|college|university)|full[- ]time student", L):
        return ans("Yes", _PRED_YES_ONLY, "enrolled full-time (profile)")
    # work authorization / sponsorship from the profile -- only plain yes/no wording
    wa = p.get("work_authorization") or {}
    if re.search(r"(legally )?(authori[sz]ed|eligible|permitted) to (legally )?(work|be employed)", L) and not re.search(r"without", L):
        yes = bool(wa.get("authorized_to_work_in_us"))
        return ans("Yes" if yes else "No", _PRED_YES_ONLY if yes else _PRED_NO_ONLY, "work authorization (profile)")
    if re.search(r"(require|need)\w*[^?]{0,60}sponsor", L) and not re.search(r"\bnot\b|without", L):
        yes = bool(wa.get("requires_sponsorship_now_or_future"))
        return ans("Yes" if yes else "No", _PRED_YES_ONLY if yes else _PRED_NO_ONLY, "sponsorship requirement (profile)")
    # routine summer-internship logistics the profile supports
    if re.search(r"(able|available|willing|commit)\w*[^?]{0,40}(full[- ]time|40 hours|in[- ]person|on[- ]?site|in the office|relocate|summer 2027|"
                 r"(10|11|12|13|14) weeks)", L) and p["personal"]["address"].get("willing_to_relocate"):
        return ans("Yes", _PRED_YES_ONLY, "available full-time in person for Summer 2027, willing to relocate")
    if re.search(r"18 (years|yrs)|at least 18|over (the age of )?18|age of 18", L):
        return ans("Yes", _PRED_YES_ONLY, "age 18+ (profile)") if p.get("standard_answers", {}).get("age_16_plus") is not None else None
    # bare acknowledgement with a single affirmative option
    opts = f.get("options") or []
    if choice and len(opts) == 1 and re.search(r"acknowledg|agree|understand|confirm|certify|accept", opts[0], re.I) and \
            not re.search(r"arbitration|waive|sms|marketing", L):
        return Answer("choice", [re.escape(opts[0])], note="predicted: single acknowledgement option")
    return None


_NUM_PREFIX = re.compile(r"^\s*\d{1,2}\s*[-–.):]\s*")


_PLACEHOLDER_OPT = re.compile(r"^\s*(no selection|-+\s*select\s*-+|please (update|select)\b.*|select( one| an option)?\.*|choose( one)?\.*)\s*$", re.I)


def pick_option(options: list[str], prefs: list[str]) -> str | None:
    """First option matching the preferences; None (-> Needs Me) if it would claim permanent / unrestricted work authorization."""
    o = _first_match(options, prefs)
    return None if o is not None and claims_unrestricted_work_auth(o) else o


def _first_match(options: list[str], prefs: list[str]) -> str | None:
    options = [o for o in options if not _PLACEHOLDER_OPT.match(o or "")]    # "No Selection" is not "No"
    for rx in prefs:
        for o in options:
            if re.search(rx, o or "", re.I):
                return o
        for o in options:      # numbered options ("1 - Yes", "2 - No", "3 - Not Required")
            if _NUM_PREFIX.match(o or "") and re.search(rx, _NUM_PREFIX.sub("", o), re.I):
                return o
    return None

"""Guarded AI fallback for required form questions that no rule, approved answer or prediction covers.

answers.resolve() calls `suggest()` only as a last resort, just before a required question would go to Needs Me.
The model sees a *whitelisted* slice of profile.json / candidate.json (no contact details, date of birth, EEO data,
work-authorization / visa / citizenship data, GPA/SAT, salary or approved legal answers) and must return structured
output: answer, confidence, grounded_in_profile, needs_human, facts_used, reason.

Guardrails (code-enforced, not just prompted):
  * before any call: visa / work-authorization / sponsorship / citizenship / export-control questions, legal / medical /
    EEO / GPA / salary / reference / signature / CAPTCHA questions, essays and uploads always escalate;
  * after the call: needs_human, not grounded, confidence < AI_ANSWERS_MIN_CONFIDENCE, no or unknown cited facts,
    an over-long answer, a choice answer that isn't one of the options, or a name/number that doesn't appear in the
    cited facts all escalate (never fabricate experience, credentials or personal details).
Providers: "gemini" (default; Google Gemini API via GEMINI_API_KEY, plain HTTPS, no SDK), "anthropic", "mock".
Results are cached in jobs.db (ai_answer_cache) by normalized question + field shape + profile-facts digest + model,
so repeated questions never call the API twice and any profile edit invalidates old answers.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field

import config
import db

SYSTEM_PROMPT = """You help a college student fill in internship application forms. You are given ONE form question \
and a JSON object of verified facts about the student (and the job being applied to). Answer only when the answer \
follows directly from those facts: copying, formatting, combining or counting stated facts is fine; inferring, \
assuming, or filling gaps with plausible details is not.

Rules:
- If a fact the answer needs is not in the facts object, set needs_human=true. Absence of a fact is NOT evidence \
of "No" or "None"; a human must decide.
- Never invent experience, skills, credentials, dates, names, numbers, links or personal details.
- Self-assessments, opinions, motivations, essays and anything asking for the student's own words: needs_human=true.
- Visa, immigration, work authorization, sponsorship, citizenship, legal, medical, demographic, salary and GPA \
questions: needs_human=true.
- If options are given, the answer must be exactly one of the options, copied verbatim.
- Keep answers short: a name, a date, a place, a short list, or one option.
- facts_used lists the exact keys of the facts you relied on.
- confidence is your probability (0 to 1) that the answer is correct and fully supported by the cited facts."""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "confidence": {"type": "number"},
        "grounded_in_profile": {"type": "boolean"},
        "needs_human": {"type": "boolean"},
        "facts_used": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    },
    "required": ["answer", "confidence", "grounded_in_profile", "needs_human", "facts_used", "reason"],
    "additionalProperties": False,
}

# never sent to the model, whatever the profile says
HARD_ESCALATE_RX = re.compile(
    r"visa|sponsor|immigra|work (authori[sz]|permit|eligib)|authori[sz]ed to (work|be employed)|(entitled|eligible|permitted|"
    r"right|authority) to (legally )?work|legal(ly)? (entitled|authori[sz]ed|eligible|right)|citizen|nationality|national of|"
    r"green card|permanent resident|\bopt\b|\bcpt\b|\bf-?1\b|\bj-?1\b|h-?1b|\bead\b|\bi-?9\b|e-?verify|u\.?s\.? person|"
    r"export|\bitar\b|\bear\b|clearance|authori[sz]\w*\b[^?]{0,50}\b(work|employ)|eligib\w*\b[^?]{0,50}\bto work\b|"
    r"permanent employment|(immigration|residency|employment) status|applicants? whose status|hire applicants", re.I)
SENSITIVE_RX = re.compile(
    r"convict|felon|criminal|arrest|misdemeanou?r|offen[cs]e|background check|drug|medical|health|disab|physical(ly)?|"
    r"accommodat|pregnan|veteran|military|gender|\bsex\b|sexual|pronoun|\brace\b|ethnic|hispanic|latin[oax]|religio|"
    r"\bage\b|birth|marital|salary|compensation|pay rate|\bwages?\b|\$\s?\d|bond value|\bgpa\b|grade point|\bsat\b|"
    r"act score|transcript|references?\b|referee|political|contribution|conflicts? of interest|owner or investor|"
    r"relative|family|related to|know anyone|signature|sign here|initials|attest|certify|captcha|human verification|"
    r"\d+\s*[+\-x*×]\s*\d+|password|social security|\bssn\b|licen[cs]e|arbitration|non-?compete|agreement|"
    r"notice period|unpaid|school credit|\bbot\b|nuclear|denied access|\bi authori[sz]e\b|consent|known by any other name|"
    r"changed your name|outstanding offers|interviewing|side business|financial interest|"
    # legal / compliance: federal debarment, suspension, exclusion or sanctions (Salesforce, government contractors)
    r"debar|suspended|declared ineligible|ineligible for (the )?award|exclu\w* from (federal|government)|federal agency|"
    r"government contract|sanction|"
    # your own preferences about future roles / talent pools: only you decide
    r"future (positions|roles|jobs|openings|opportunit)|talent (community|pool|network)|other (positions|roles|openings)", re.I)
ESSAY_RX = re.compile(
    r"tell us|describe|explain|\bwhy\b|what (interests|excites|motivates|inspires|makes you|draws you)|most (proud|"
    r"impressive|exciting|interested)|proud of|hardest|challenge|\d+\s*[-–]\s*\d+ sentences|\bsentences?\b|\bwords?\b|"
    r"\bessay|share (an|a|your|one)|example of|favou?rite|what would you|if you could|how would you|walk us|elaborate|"
    r"cover letter|video|youtube|record|upload|attach|in your own words|anything else|additional information", re.I)
ALLOWED_KINDS = {"text", "textarea", "select", "radio", "combobox", "yesno"}
_STOP = {"yes", "no", "i", "a", "an", "the", "and", "or", "of", "in", "at", "to", "for", "n/a", "na", "none", "not",
         "am", "is", "my", "on", "with", "from", "by"}


@dataclass
class Suggestion:
    answer: str = ""
    confidence: float = 0.0
    facts_used: list = field(default_factory=list)
    reason: str = ""
    escalate: str = ""          # non-empty -> Needs Me, with this explanation
    cached: bool = False

    @property
    def ok(self) -> bool:
        return not self.escalate and bool(self.answer)


# ------------------------------------------------------------------ facts (whitelist)
def _load_candidate() -> dict:
    try:
        return json.loads(config.CANDIDATE_PATH.read_text())
    except (OSError, ValueError):
        return {}


def profile_facts(p: dict, cand: dict | None = None) -> dict:
    """Flat {key: value} of the facts the model may use. Anything not listed here is never sent."""
    cand = _load_candidate() if cand is None else cand
    per, addr = p.get("personal") or {}, (p.get("personal") or {}).get("address") or {}
    edu, sk = p.get("education") or {}, p.get("skills_and_projects") or {}
    av, emp, std = p.get("availability") or {}, p.get("employment") or {}, p.get("standard_answers") or {}
    facts = {
        "name.first": per.get("first_name"), "name.last": per.get("last_name"), "name.full": per.get("full_name"),
        "address.street": addr.get("street"), "address.city": addr.get("city"), "address.state": addr.get("state"),
        "address.state_full": addr.get("state_full"), "address.zip": addr.get("zip"), "address.country": addr.get("country"),
        "location.willing_to_relocate": addr.get("willing_to_relocate"),
        "location.preferred_locations": addr.get("preferred_locations"),
        "links.linkedin": (p.get("links") or {}).get("linkedin"), "links.github": (p.get("links") or {}).get("github"),
        "links.portfolio": (p.get("links") or {}).get("portfolio"),
        "education.university": edu.get("university"), "education.degree": edu.get("degree"),
        "education.major": edu.get("major"), "education.minor": edu.get("minor"),
        "education.class_standing": edu.get("class_standing"),
        "education.start": f"{edu.get('start_month', '')} {edu.get('start_year', '')}".strip(),
        "education.expected_graduation": f"{edu.get('expected_graduation_month', '')} {edu.get('expected_graduation_year', '')}".strip(),
        "education.highest_completed_degree": std.get("highest_completed_degree"),
        "education.coursework": (cand.get("education") or {}).get("coursework") or edu.get("relevant_coursework"),
        "skills.programming_languages": sk.get("languages"), "skills.frameworks_tools": sk.get("frameworks_tools"),
        "skills.all": [s.get("name") if isinstance(s, dict) else s for s in cand.get("skills") or []],
        "skills.spoken_languages": sk.get("spoken_languages"),
        "availability.start_date": av.get("start_date"), "availability.end_date": av.get("end_date"),
        "availability.season": av.get("start_season"), "availability.weekdays": std.get("weekday_availability"),
        "employment.current_employer": emp.get("current_employer"), "employment.current_title": emp.get("current_title"),
        "experience.prior_internships": std.get("prior_internship_experience"),
    }
    for i, pr in enumerate(cand.get("projects") or []):
        facts[f"project.{i + 1}"] = {k: pr.get(k) for k in ("name", "dates", "tech", "bullets") if pr.get(k)}
    for i, ex in enumerate(cand.get("experience") or []):
        facts[f"experience.{i + 1}"] = {k: ex.get(k) for k in ("org", "title", "dates", "bullets") if ex.get(k)}
    for i, ld in enumerate(cand.get("leadership") or []):
        facts[f"leadership.{i + 1}"] = {k: ld.get(k) for k in ("org", "title", "dates", "bullets") if ld.get(k)}
    return {k: v for k, v in facts.items() if v not in (None, "", [], {})}


def job_facts(p: dict) -> dict:
    job = p.get("_job") or {}
    return {k: v for k, v in {"job.company": job.get("company"), "job.title": job.get("title")}.items() if v}


def digest(facts: dict) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def normalize_question(label: str) -> str:
    q = label.lower().replace("’", "'")
    q = re.sub(r"\(required\)|\*|required", " ", q)
    return re.sub(r"\s+", " ", re.sub(r"[^\w'/&+#.,?-]+", " ", q)).strip(" .:?")


def cache_key(label: str, kind: str, options: list, pdigest: str, job: dict | None = None) -> str:
    parts = [normalize_question(label), kind, "|".join(sorted(o.strip().lower() for o in options or [])), pdigest,
             model_name(), json.dumps(job or {}, sort_keys=True)]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


# ------------------------------------------------------------------ guards
def pre_check(label: str, kind: str) -> str | None:
    """Reason to escalate without calling the model, or None."""
    if kind not in ALLOWED_KINDS:
        return f"{kind} fields are not answered by the AI helper"
    if HARD_ESCALATE_RX.search(label):
        return "visa / work-authorization / citizenship questions always need you"
    if SENSITIVE_RX.search(label):
        return "legal, personal, demographic, academic-record or pay questions always need you"
    if ESSAY_RX.search(label) or len(label) > 300:
        return "long-form / own-words answers need you"
    if len(normalize_question(label)) < 3:
        return "no readable question text"
    return None


def _haystack(label: str, options: list, facts: dict, used: list) -> str:
    vals = [json.dumps(facts[k], ensure_ascii=False) if not isinstance(facts[k], str) else facts[k] for k in used]
    return " ".join([*options, *vals]).lower()        # not the question: echoing it ("Haskell?") proves nothing


def validate(raw: dict, label: str, options: list, facts: dict) -> Suggestion:
    """Turn the model's structured output into a Suggestion, escalating on anything not provably grounded."""
    try:
        s = Suggestion(answer=str(raw["answer"]).strip(), confidence=float(raw["confidence"]),
                       facts_used=[str(k) for k in raw["facts_used"]], reason=str(raw.get("reason", ""))[:200])
        needs_human, grounded = bool(raw["needs_human"]), bool(raw["grounded_in_profile"])
    except (KeyError, TypeError, ValueError):
        return Suggestion(escalate="AI helper returned malformed output")
    if needs_human:
        s.escalate = f"AI helper: needs you ({s.reason or 'fact not in profile'})"
    elif not grounded:
        s.escalate = "AI helper: answer not grounded in your profile"
    elif s.confidence < config.AI_ANSWERS_MIN_CONFIDENCE:
        s.escalate = f"AI helper: low confidence ({s.confidence:.2f})"
    elif not s.answer or "\n" in s.answer or len(s.answer) > config.AI_ANSWERS_MAX_CHARS:
        s.escalate = "AI helper: answer empty or too long for a profile fact"
    elif not s.facts_used or any(k not in facts for k in s.facts_used):
        s.escalate = "AI helper: did not cite known profile facts"
    elif options and s.answer.casefold() not in {o.strip().casefold() for o in options}:
        s.escalate = "AI helper: answer is not one of the form's options"
    elif HARD_ESCALATE_RX.search(s.answer):
        s.escalate = "AI helper: answer touches work authorization"
    else:
        hay = _haystack(label, options, facts, s.facts_used)
        for tok in re.findall(r"[A-Za-z][A-Za-z0-9+#.'\-]*|\d+", s.answer):
            if (tok.isdigit() and len(tok) >= 2 and tok not in hay) or \
                    (tok[0].isupper() and tok.lower() not in _STOP and tok.lower().rstrip(".") not in hay):
                s.escalate = f"AI helper: “{tok}” is not in the cited profile facts"
                break
    return s


# ------------------------------------------------------------------ model call
_client = None
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_DECLINED = {"answer": "", "confidence": 0, "grounded_in_profile": False, "needs_human": True, "facts_used": [],
             "reason": "model declined"}


class GeminiError(RuntimeError):
    """Gemini API failure. Carries only a status code and a short reason: never the request headers or the key."""
    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status


def model_name() -> str:
    """The model id for the active provider (part of the cache key, so switching models never reuses old answers)."""
    if config.AI_ANSWERS_PROVIDER == "gemini":
        return config.AI_ANSWERS_GEMINI_MODEL
    if config.AI_ANSWERS_PROVIDER == "anthropic":
        return config.AI_ANSWERS_ANTHROPIC_MODEL
    return config.AI_ANSWERS_PROVIDER


def _user_payload(label: str, kind: str, options: list, facts: dict) -> str:
    return json.dumps({"question": label, "field_kind": kind, "options": options, "facts": facts}, ensure_ascii=False)


def _call_model(label: str, kind: str, options: list, facts: dict) -> dict:
    """One structured-output request. Returns the parsed JSON object (raises on transport/API errors)."""
    provider = config.AI_ANSWERS_PROVIDER
    if provider == "mock":
        return {"answer": "", "confidence": 0, "grounded_in_profile": False, "needs_human": True, "facts_used": [],
                "reason": "mock provider (offline)"}
    if provider == "gemini":
        return _call_gemini(label, kind, options, facts)
    if provider == "anthropic":
        return _call_anthropic(label, kind, options, facts)
    raise RuntimeError(f"unknown AI_ANSWERS_PROVIDER {provider!r}")


def _gemini_post(url: str, headers: dict, body: dict) -> tuple[int, dict]:
    """HTTP layer (replaced in tests). Returns (status, parsed JSON body or {})."""
    import httpx
    r = httpx.post(url, headers=headers, json=body, timeout=config.AI_ANSWERS_TIMEOUT)
    try:
        data = r.json()
    except ValueError:
        data = {}
    return r.status_code, data


def gemini_api_key() -> str:
    """GEMINI_API_KEY from the environment (terminal runs), else the macOS Keychain (the launchd dashboard and the runs
    it starts never read ~/.zshrc). Never logged or cached on disk."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    import secrets_store
    return (secrets_store.gemini_api_key() or "").strip()


def _call_gemini(label: str, kind: str, options: list, facts: dict) -> dict:
    key = gemini_api_key()
    if not key:
        raise GeminiError(None, "GEMINI_API_KEY is not set (not in the environment or the macOS Keychain)")
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": _user_payload(label, kind, options, facts)}]}],
        "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": OUTPUT_SCHEMA,
                             "temperature": 0, "maxOutputTokens": 8000},
    }
    # key goes in a header, never the URL, so it can't leak into logs or exception text
    status, data = _gemini_post(GEMINI_URL.format(model=config.AI_ANSWERS_GEMINI_MODEL),
                                {"x-goog-api-key": key, "content-type": "application/json"}, body)
    if status != 200:
        msg = str(((data or {}).get("error") or {}).get("status") or "")[:60]
        raise GeminiError(status, f"Gemini API error {status}{' ' + msg if msg else ''}")
    if (data.get("promptFeedback") or {}).get("blockReason"):
        return dict(_DECLINED)
    cand = (data.get("candidates") or [{}])[0]
    finish = cand.get("finishReason", "")
    if finish in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
        return dict(_DECLINED)
    if finish == "MAX_TOKENS":
        raise RuntimeError("AI helper response was cut off (max tokens)")
    text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [] if not p.get("thought"))
    return json.loads(text)


def _call_anthropic(label: str, kind: str, options: list, facts: dict) -> dict:
    global _client
    import anthropic
    if _client is None:
        _client = anthropic.Anthropic(timeout=config.AI_ANSWERS_TIMEOUT)
    resp = _client.beta.messages.create(
        model=config.AI_ANSWERS_ANTHROPIC_MODEL,
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",                       # a policy decline is retried server-side on the default fallback
        output_config={"effort": config.AI_ANSWERS_EFFORT,
                       "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": _user_payload(label, kind, options, facts)}],
    )
    if resp.stop_reason == "refusal":
        return dict(_DECLINED)
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("AI helper response was cut off (max_tokens)")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(text)


def _describe_error(e: Exception) -> str:
    if isinstance(e, GeminiError):
        if e.status is None:
            return "GEMINI_API_KEY is not set (environment or Keychain; see secrets_store.py)"
        if e.status in (401, 403):
            return f"Gemini API key rejected ({e.status})"
        if e.status == 429:
            return "Gemini API rate limit / free-tier quota reached"
        if e.status == 404:
            return f"Gemini model {config.AI_ANSWERS_GEMINI_MODEL!r} not found"
        return str(e)
    if isinstance(e, json.JSONDecodeError):
        return "model output was not valid JSON"
    try:
        import httpx
        if isinstance(e, httpx.HTTPError):
            return f"could not reach the Gemini API ({type(e).__name__})"
    except ImportError:
        pass
    try:
        import anthropic
    except ImportError:
        return f"{type(e).__name__}: {str(e)[:100]}"
    if isinstance(e, anthropic.AuthenticationError):
        return "not signed in to the Claude API (run `ant auth login` or set ANTHROPIC_API_KEY)"
    if isinstance(e, anthropic.RateLimitError):
        return "Claude API rate limit reached"
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude API error {e.status_code}"
    if isinstance(e, anthropic.APIConnectionError):
        return "could not reach the Claude API"
    return f"{type(e).__name__}: {str(e)[:100]}"


def _cache_get(key: str) -> dict | None:
    with db.connect() as c:
        row = c.execute("SELECT result FROM ai_answer_cache WHERE cache_key=?", (key,)).fetchone()
    return json.loads(row["result"]) if row else None


def _cache_put(key: str, label: str, result: dict):
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO ai_answer_cache (cache_key, question, result, model, created_at) VALUES (?,?,?,?,?)",
                  (key, label[:500], json.dumps(result, ensure_ascii=False), model_name(), db.now()))


def suggest(f: dict, p: dict, log=None) -> Suggestion | None:
    """None when the helper is disabled; otherwise a Suggestion (ok -> use it, else .escalate says why)."""
    if not config.AI_ANSWERS_ENABLED:
        return None
    label, kind = (f.get("label") or "").strip(), f.get("kind") or ""
    options = [o for o in (f.get("options") or []) if isinstance(o, str) and o.strip()][:60]
    why = pre_check(label, kind)
    if why:
        return Suggestion(escalate=f"AI helper skipped: {why}")
    facts, jfacts = profile_facts(p), job_facts(p)
    pd = digest(facts)
    general = cache_key(label, kind, options, pd)
    hit = _cache_get(general)
    key = cache_key(label, kind, options, pd, jfacts) if hit and hit.get("_job_specific") else general
    if key != general:
        hit = _cache_get(key)
    if hit is not None and not hit.get("_job_specific"):
        s = validate(hit, label, options, {**facts, **jfacts})
        s.cached = True
        return s
    all_facts = {**facts, **jfacts}
    try:
        raw = _call_model(label, kind, options, all_facts)
    except Exception as e:            # fail closed: any error -> Needs Me as before, and nothing is cached
        why = _describe_error(e)
        if log:
            log(f"AI helper unavailable: {why}")
        # keep the reason (quota / key rejected / timeout ...) so Needs Me shows why; _describe_error never includes the key
        return Suggestion(escalate=f"AI helper unavailable ({type(e).__name__}: {why[:80]})")
    if not isinstance(raw, dict):
        return Suggestion(escalate="AI helper returned malformed output")
    s = validate(raw, label, options, all_facts)
    if any(k.startswith("job.") for k in s.facts_used):      # depends on the job: cache per job, mark the general key
        _cache_put(general, label, {"_job_specific": True})
        _cache_put(cache_key(label, kind, options, pd, jfacts), label, raw)
    else:
        _cache_put(general, label, raw)
    return s

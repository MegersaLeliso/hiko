"""Deterministic, truthful résumé tailoring.

Reads the canonical candidate file (data/candidate.json) and one job description, and decides WHAT to show and in
WHICH ORDER. It never writes new text: every skill, course and bullet comes verbatim from candidate.json, and a skill
is only eligible if it cites evidence (a project / course / role id that exists).

    python tailor.py --job 42            # print the plan for one job (no files written)
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass, field, asdict

from config import CANDIDATE_PATH, TAILOR_MIN_SCORE

# ------------------------------------------------------------------ skill taxonomy
# React the library: not React Native (a separate skill) and not the verb ("react to", "react quickly")
REACT_RX = r"\breact(\.?js)?\b(?![ -]native\b)(?! (to|quickly)\b)"
# canonical skill name (as written in candidate.json) -> regex that finds it in a job description
SKILL_RX: dict[str, str] = {
    "Java": r"\bjava\b(?!\s*script)",
    "JavaScript": r"\bjavascript\b|\bjs\b|\becmascript\b",
    "TypeScript": r"\btypescript\b|\bts\b(?!\s*(/\s*sci|(security )?clearance))",      # not a TS/SCI clearance
    "Python": r"\bpython\b",
    "HTML": r"\bhtml5?\b",
    "CSS": r"\bcss3?\b",
    "Node.js": r"\bnode(\.?js)?\b",
    "Express.js": r"\bexpress(\.?js)?\b",
    "EJS": r"\bejs\b",
    "React": REACT_RX,
    "FastAPI": r"\bfast\s?api\b",
    "Playwright": r"\bplaywright\b",
    "SQLite": r"\bsqlite\b",
    "Git": r"\bgit\b(?!hub|lab)",
    "GitHub": r"\bgithub\b",
    "Claude Code CLI": r"\bclaude\b",
    "AI-Assisted Development": r"\b(ai[- ]assisted|copilot|ai (coding|developer) tools|llm[- ]?(based )?tools?)\b",
    "Object-Oriented Programming (OOP)": r"\b(object[- ]oriented|oop|ood)\b",
    "Software Engineering Fundamentals": r"\bsoftware (engineering|development) (fundamentals|principles|lifecycle|life cycle)\b|\bsdlc\b",
    "API Integration": r"\b(rest(ful)?( apis?)?|apis?|web services?|http)\b",
    "Hardware & Network Troubleshooting": r"\btroubleshoot\w* (of |and resolv\w+ )?(hardware|network|printers?|devices?|computers?|pcs?|end[- ]user|desktop)|"
                                          r"\bhelp ?desk\b|\b(technical|desktop|end[- ]user|it) support\b|"
                                          r"\bhardware (and|&|/) software\b|\bnetwork (support|troubleshooting|administration)\b",
}
# skills to report as gaps when the candidate does not have them (one listed in candidate.json is never a gap)
GAP_RX: dict[str, str] = {
    "C++": r"\bc\+\+|\bcpp\b", "C#": r"\bc#|\.net\b", "C": r"\bc\b(?![+#])(?=\s*(,|/|and|or|\)|programming))",
    "Go": r"\bgolang\b|\bgo\b(?= (programming|language|,))", "Rust": r"\brust\b", "Kotlin": r"\bkotlin\b",
    "Swift": r"\bswift\b", "TypeScript": r"\btypescript\b|\bts\b", "Ruby": r"\bruby\b", "PHP": r"\bphp\b",
    "Scala": r"\bscala\b", "MATLAB": r"\bmatlab\b", "R": r"\br\b(?= (programming|language|,|studio))",
    "SQL": r"\bsql\b(?!ite)|\bpostgres\w*|\bmysql\b", "NoSQL": r"\bnosql\b|\bmongo\w*",
    "React": REACT_RX, "React Native": r"\breact[ -]native\b", "Angular": r"\bangular\b", "Vue": r"\bvue(\.?js)?\b", "Django": r"\bdjango\b",
    "Flask": r"\bflask\b", "Spring": r"\bspring( boot)?\b", "AWS": r"\baws\b|amazon web services", "Azure": r"\bazure\b",
    "GCP": r"\bgcp\b|google cloud", "Docker": r"\bdocker\b", "Kubernetes": r"\bkubernetes\b|\bk8s\b",
    "Linux": r"\blinux\b|\bunix\b", "Machine Learning": r"\bmachine learning\b|\bml\b", "PyTorch": r"\bpytorch\b",
    "TensorFlow": r"\btensorflow\b", "Pandas": r"\bpandas\b", "Tableau": r"\btableau\b", "Power BI": r"\bpower ?bi\b",
    "Excel": r"\bexcel\b", "Embedded": r"\bembedded\b|\bfirmware\b|\brtos\b", "Verilog/VHDL": r"\bverilog\b|\bvhdl\b",
    "Salesforce": r"\bsalesforce\b", "ServiceNow": r"\bservicenow\b", ".NET": r"\.net\b|\basp\.net\b",
}
# a gap skill that one of the candidate's OWN evidenced skills already covers (never added to the résumé, only not
# flagged as missing): SQLite is a SQL database, so writing SQL against it is real SQL experience
GAP_COVERED_BY: dict[str, set[str]] = {"SQL": {"SQLite"}}
ROLE_RX: dict[str, str] = {
    "backend": r"\bback[- ]?end\b|\bserver[- ]side\b|\bapis?\b|\bmicroservices?\b",
    "frontend": r"\bfront[- ]?end\b|\bui\b|\buser interface\b|\breact\b|\bweb (pages?|design)\b",
    "full-stack": r"\bfull[- ]?stack\b",
    "web": r"\bweb\b|\bwebsite\b",
    "data": r"\bdata (analy|engineer|science|pipeline|visuali)\w*|\banalytics\b|\bsql\b|\bdatabase\b",
    "ml": r"\bmachine learning\b|\bml\b|\b(gen(erative)? )?ai\b|\bllms?\b|\bdeep learning\b",
    "it": r"\bit (support|intern|operations|infrastructure)\b|\bhelp ?desk\b|\btechnical support\b|\bservice desk\b",
    "automation": r"\bautomat\w+\b|\bscripting\b|\bqa\b|\btest(ing)? automation\b",
    "testing": r"\bqa\b|\bquality assurance\b|\btest (cases?|plans?)\b|\bunit tests?\b",
    "mobile": r"\b(ios|android|mobile)\b",
    "embedded": r"\bembedded\b|\bfirmware\b|\bhardware\b",
    "cloud": r"\bcloud\b|\baws\b|\bazure\b|\bgcp\b|\bdevops\b",
}
REQ_HDR = re.compile(r"^\s*(required|minimum|basic|must[- ]have|what you('ll)? need|requirements|qualifications|"
                     r"who you are|you have|what we('re)? looking for)\b.*$", re.I | re.M)
PREF_HDR = re.compile(r"^\s*(preferred|nice[- ]to[- ]have|bonus|desired|plus|additional|pluses)\b.*$", re.I | re.M)
OTHER_HDR = re.compile(r"^\s*(responsibilities|what you('ll)? do|about (us|the (team|role|company))|benefits|"
                       r"compensation|pay|salary|perks|equal opportunity|eeo|the role|your role|day to day)\b.*$", re.I | re.M)
YEARS_RX = re.compile(r"\b(\d+)\+?\s*(?:-\s*\d+\s*)?years?\s+(?:of\s+)?(?:professional |industry |relevant |hands[- ]on |full[- ]time )*"
                      r"(?:work |software |development |engineering )*experience\b", re.I)
JD_SIGNAL_RX = re.compile(r"responsibilit|qualification|requirement|what you('ll)? (do|bring|need)|about the (role|team|job)|"
                          r"you will|skills|experience with|currently (enrolled|pursuing)", re.I)
NO_JD_ESCALATION = "No usable job description was captured"


def jd_usable(text: str) -> bool:
    """Enough real posting text to tailor from / judge eligibility (not a cookie banner, login wall or careers landing page)."""
    t = _norm(text)
    return len(t) >= 300 and len(JD_SIGNAL_RX.findall(t)) >= 2


HARD_RX = re.compile(r"\b(must (have|be proficient|possess)|required:|is required|are required|mandatory)\b", re.I)


@dataclass
class Plan:
    job_id: int | None
    role_tags: list[str]
    matched_skills: list[str]                    # candidate skills the JD mentions (most relevant first)
    skills_by_category: dict[str, list[str]]     # what the résumé shows, reordered
    projects: list[dict]                         # [{id, name, dates, url, bullets:[text]}] in order
    experience: list[dict]
    leadership: list[dict]
    coursework_current: list[str]
    coursework_planned: list[str]
    planned_term: str
    section_order: list[str]
    missing_required: list[str]                  # gap skills named in REQUIRED text, with no candidate alternative
    missing_preferred: list[str]
    hard_blockers: list[str]                     # quotes that should send the job to Needs Me
    score: float
    escalate: str = ""                           # non-empty -> Needs Me reason
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


# ------------------------------------------------------------------ canonical data
def load_candidate(path=CANDIDATE_PATH) -> dict:
    c = json.loads(path.read_text())
    validate_candidate(c)
    return c


def validate_candidate(c: dict) -> None:
    """Every skill must cite evidence that exists; raises ValueError otherwise (never silently drops)."""
    ids = {x["id"] for x in c["projects"] + c["experience"] + c["leadership"]} | {x["id"] for x in c["education"]["coursework"]}
    bad = [s["name"] for s in c["skills"] if not s.get("evidence") or not set(s["evidence"]) <= ids]
    if bad:
        raise ValueError(f"candidate.json: skill(s) without valid evidence: {', '.join(bad)}")
    unknown = [s["name"] for s in c["skills"] if s["name"] not in SKILL_RX]
    if unknown:
        raise ValueError(f"candidate.json: add a matcher to tailor.SKILL_RX for: {', '.join(unknown)}")


# ------------------------------------------------------------------ JD parsing
def _norm(t: str) -> str:
    return re.sub(r"[ \t ​]+", " ", (t or "").replace("\r", ""))


def split_sections(jd: str) -> tuple[str, str, str]:
    """-> (required_text, preferred_text, other_text). Unlabelled text counts as 'other'."""
    jd = _norm(jd)
    marks = sorted([(m.start(), "req") for m in REQ_HDR.finditer(jd)] + [(m.start(), "pref") for m in PREF_HDR.finditer(jd)] +
                   [(m.start(), "other") for m in OTHER_HDR.finditer(jd)])
    parts = {"req": [], "pref": [], "other": []}
    cur, pos = "other", 0
    for start, kind in marks:
        parts[cur].append(jd[pos:start])
        cur, pos = kind, start
    parts[cur].append(jd[pos:])
    return "\n".join(parts["req"]), "\n".join(parts["pref"]), "\n".join(parts["other"])


def _hits(rx_map: dict[str, str], text: str) -> dict[str, int]:
    out = {}
    for name, rx in rx_map.items():
        n = len(re.findall(rx, text, re.I))
        if n:
            out[name] = n
    return out


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.;!?])\s+|\n+|•|·", text) if s.strip()]


def find_gaps(req: str, pref: str, have: set[str]) -> tuple[list[str], list[str]]:
    """A gap skill in a requirement sentence counts as missing only if that sentence names none of the candidate's
    skills (handles 'Python, Java, or C++' lists)."""
    def scan(text):
        miss = []
        for s in _sentences(text):
            gaps = [g for g, rx in GAP_RX.items() if re.search(rx, s, re.I)]
            gaps = [g for g in gaps if g not in have and not GAP_COVERED_BY.get(g, set()) & have]
            if gaps and not any(re.search(SKILL_RX[h], s, re.I) for h in have):
                miss += [g for g in gaps if g not in miss]
        return miss
    return scan(req), [g for g in scan(pref)]


def hard_blockers(req: str, missing_required: list[str]) -> list[str]:
    out = []
    for s in _sentences(req):
        m = YEARS_RX.search(s)
        if m and int(m.group(1)) >= 1 and not re.search(r"\b(or equivalent|coursework|academic|school|projects?)\b", s, re.I):
            out.append(s[:220])
        elif HARD_RX.search(s) and any(re.search(GAP_RX[g], s, re.I) for g in missing_required):
            out.append(s[:220])
    return out


# ------------------------------------------------------------------ planning
def _rank(items: list[dict], weights: dict[str, float]) -> list[dict]:
    """Stable sort by relevance score (ties keep candidate.json order)."""
    def score(x):
        keys = [t.lower() for t in x.get("tags", []) + x.get("tech", [])]
        return sum(weights.get(k, 0) for k in keys)
    return [x for _, x in sorted(enumerate(items), key=lambda p: (-score(p[1]), p[0]))]


def plan_for(job: dict, cand: dict | None = None) -> Plan:
    cand = cand or load_candidate()
    jd = _norm(" \n".join(filter(None, [job.get("title"), job.get("qualifications"), job.get("jd_text")])))
    req, pref, other = split_sections(jd)
    have = {s["name"] for s in cand["skills"]}
    title = (job.get("title") or "").lower()

    hits_all = _hits(SKILL_RX, jd)
    hits_req = _hits(SKILL_RX, req)
    role_hits = _hits(ROLE_RX, f"{title} {title} {jd}")       # title counts extra
    role_tags = [r for r, _ in sorted(role_hits.items(), key=lambda kv: -kv[1])][:4]
    if not role_tags:
        role_tags = ["software"]

    # weights: matched skills (required x2) + role tags
    w: dict[str, float] = {}
    for s, n in hits_all.items():
        w[s.lower()] = w.get(s.lower(), 0) + 1 + min(n, 3) * 0.3 + (1.5 if s in hits_req else 0)
    for i, r in enumerate(role_tags):
        w[r] = w.get(r, 0) + (2.0 - i * 0.4)
    w.setdefault("software", 0.5)

    order = [x["name"] for x in cand["skills"]]          # stable tie-break: candidate.json order (a set's order is hash-random)
    matched = sorted(hits_all, key=lambda s: (-(hits_req.get(s, 0) * 3 + hits_all[s]), order.index(s) if s in order else 99, s))
    matched = [s for s in matched if s in have]

    # skills: keep ALL verified skills (short lines) but put matched ones first within each category
    cats: dict[str, list[str]] = {}
    for s in cand["skills"]:
        cats.setdefault(s["category"], []).append(s["name"])
    for k, v in cats.items():
        cats[k] = sorted(v, key=lambda s: (s not in matched, matched.index(s) if s in matched else 0, v.index(s)))
    if role_tags[0] != "it":     # IT-support troubleshooting only leads for IT roles
        cc = cats.get("Core Concepts", [])
        if "Hardware & Network Troubleshooting" in cc and "Hardware & Network Troubleshooting" not in matched:
            cc.remove("Hardware & Network Troubleshooting")

    fixed = set(cand.get("fixed_order") or [])           # sections kept in candidate.json order for every posting

    def pick(section: str) -> list[dict]:
        out = []
        for x in (cand[section] if section in fixed else _rank(cand[section], w)):
            bullets = [b for b in _rank([b for b in x["bullets"] if b.get("approved")], w)]
            if not bullets:
                continue
            out.append({k: x.get(k, "") for k in ("id", "name", "org", "title", "dates", "url", "location")} |
                       {"bullets": [b["text"] for b in bullets]})
        return out

    projects, experience, leadership = pick("projects"), pick("experience"), pick("leadership")

    course_w = lambda c: -sum(w.get(t, 0) for t in c.get("tags", []))
    cw = cand["education"]["coursework"]
    current = [c["name"] for c in sorted([c for c in cw if c["status"] in ("current", "completed")], key=course_w)]
    planned_list = sorted([c for c in cw if c["status"] == "planned"], key=course_w)
    planned = [c["name"] for c in planned_list]
    planned_term = planned_list[0]["term"] if planned_list else ""

    is_it = role_tags[0] == "it" or bool(re.search(r"\b(it|help ?desk|technical support|desktop support|service desk)\b", title))
    order = ["education", "skills"] + (["experience", "projects", "leadership"] if is_it else ["projects", "experience", "leadership"])

    miss_req, miss_pref = find_gaps(req, pref, have)
    blockers = hard_blockers(req, miss_req)
    score = round(sum(w.get(s.lower(), 0) for s in matched), 2)

    plan = Plan(job_id=job.get("id"), role_tags=role_tags, matched_skills=matched, skills_by_category=cats,
                projects=projects, experience=experience, leadership=leadership, coursework_current=current,
                coursework_planned=planned, planned_term=planned_term, section_order=order,
                missing_required=miss_req, missing_preferred=miss_pref, hard_blockers=blockers, score=score)
    if not jd_usable(jd):
        plan.escalate = f"{NO_JD_ESCALATION} (login/cookie page or too short) — can't tailor safely"
    elif blockers:
        plan.escalate = f"Hard requirement you may not meet: “{blockers[0][:160]}”"
    elif len(miss_req) >= 2 and not hits_req:
        plan.escalate = (f"Required skills you don't have ({', '.join(miss_req[:4])}) and none of yours are named in the "
                         "requirements (ambiguous fit) — review before applying")
    if not matched and score < TAILOR_MIN_SCORE:
        plan.notes.append("posting names no specific skills: generic ordering used")
    if not req:
        plan.notes.append("no 'requirements' heading found: gaps checked against nothing")
    return plan


def main():
    import db
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", type=int, required=True)
    a = ap.parse_args()
    with db.connect() as c:
        job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (a.job,)).fetchone())
    p = plan_for(job)
    print(json.dumps(asdict(p), indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()

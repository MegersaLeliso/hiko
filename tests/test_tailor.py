"""Tailoring edge cases: never invent skills, OR-lists, hard requirements, determinism, truth check.
Uses data/candidate.example.json, never the real candidate file."""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json  # noqa: E402
import tailor  # noqa: E402
from resume_render import truth_check, build_html, BAD_CHARS_RX  # noqa: E402

CAND_PATH = Path(__file__).resolve().parents[1] / "data" / "candidate.example.json"
CAND = json.loads(CAND_PATH.read_text())


def job(jd, title="Software Engineering Intern"):
    return {"id": 1, "title": title, "jd_text": jd, "qualifications": ""}


BASE = ("About the role: you will build web features with a friendly team of engineers and designers. "
        "You will ship code to production, join design reviews, and learn how a modern product team works day to day.\n"
        "Responsibilities: write code, review code, test features, document what you build, and present a final project.\n"
        "Requirements:\n")


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    return cond


def main():
    ok = True
    tailor.validate_candidate(CAND)

    p = tailor.plan_for(job(BASE + "Experience with Python, Java, or C++.\nPreferred:\nFamiliarity with React."), CAND)
    ok &= check("OR-list with a known skill is not a gap", "C++" not in p.missing_required)
    ok &= check("preferred gap is logged, not required", "React" in p.missing_preferred and not p.missing_required)
    ok &= check("no escalation for a normal posting", p.escalate == "")
    ok &= check("matched only real skills", set(p.matched_skills) <= {s["name"] for s in CAND["skills"]})

    # React / TypeScript: a gap only for a candidate who doesn't list them
    web = copy.deepcopy(CAND)
    ev = [CAND["projects"][0]["id"]]
    web["skills"] += [{"name": "React", "category": "Frameworks & Libraries", "evidence": ev},
                      {"name": "TypeScript", "category": "Programming Languages", "evidence": ev}]
    tailor.validate_candidate(web)
    need = job(BASE + "Must have React experience.\nMust have TypeScript experience.")
    p, q = tailor.plan_for(need, CAND), tailor.plan_for(need, web)
    ok &= check("React/TypeScript required but not listed still escalates", {"React", "TypeScript"} <= set(p.missing_required) and p.escalate != "")
    ok &= check("listed React/TypeScript are matched, not missing",
                {"React", "TypeScript"} <= set(q.matched_skills) and not q.missing_required and q.escalate == "")
    p = tailor.plan_for(job(BASE + "Must have React Native experience."), web)
    ok &= check("React does not cover React Native", p.missing_required == ["React Native"] and p.escalate.startswith("Hard requirement"))
    p = tailor.plan_for(job(BASE + "Ability to react quickly and react to change. Active TS/SCI clearance."), web)
    ok &= check("the verb 'react' and TS/SCI are not skills", not {"React", "TypeScript"} & set(p.matched_skills))

    p = tailor.plan_for(job(BASE + "Must have strong C++ and Rust skills.\nWe value teamwork and skills."), CAND)
    ok &= check("missing required C++ detected", "C++" in p.missing_required)
    ok &= check("hard 'must have' gap escalates", p.escalate.startswith("Hard requirement"))

    p = tailor.plan_for(job(BASE + "3+ years of professional software development experience.\nskills: Java"), CAND)
    ok &= check("years-of-experience requirement escalates", bool(p.hard_blockers))

    p = tailor.plan_for(job("Cookie Policy Acknowledge Log in Email Continue " * 20), CAND)
    ok &= check("junk job description escalates", "No usable job description" in p.escalate)

    jd = BASE + "Proficiency in JavaScript and Node.js. Experience with REST APIs. Skills: HTML, CSS."
    a, b = tailor.plan_for(job(jd), CAND), tailor.plan_for(job(jd), CAND)
    ok &= check("deterministic", a.to_json() == b.to_json())
    shown = [s for v in a.skills_by_category.values() for s in v]
    ok &= check("never shows a skill outside the canonical file", set(shown) <= {s["name"] for s in CAND["skills"]})
    ok &= check("truth check passes on a real plan", truth_check(a, CAND) == [])

    evil = copy.deepcopy(a)
    evil.skills_by_category["Programming Languages"].append("Rust")
    evil.projects[0]["bullets"].append("Led a team of 40 engineers at Google.")
    probs = truth_check(evil, CAND)
    ok &= check("truth check catches an invented skill", any("Rust" in x for x in probs))
    ok &= check("truth check catches an invented bullet", any("Google" in x for x in probs))

    unapproved = {b["text"] for x in CAND["projects"] for b in x["bullets"] if not b.get("approved")}
    ok &= check("unapproved bullets never selected", not any(b in unapproved for x in a.projects for b in x["bullets"]))
    ok &= check("planned courses kept separate", all(c["status"] == "planned" for c in CAND["education"]["coursework"]
                                                     if c["name"] in a.coursework_planned))
    page = build_html(a, CAND)
    ok &= check("planned courses are labeled with their term", f"{a.planned_term} Coursework: " in page and "Planned Coursework" not in page)
    hide = copy.deepcopy(CAND)
    hide["education"]["show_planned_coursework"] = False
    hidden = build_html(a, hide)
    ok &= check("show_planned_coursework=false drops the planned line, keeps current courses",
                f"{a.planned_term} Coursework: " not in hidden and a.coursework_planned[0] not in hidden and "Relevant Coursework: " in hidden)
    gpa = copy.deepcopy(CAND)
    gpa["education"]["gpa"] = "4.0/4.0"
    ok &= check("GPA is its own bullet right above the coursework, only when set", "GPA" not in page and
                '\u2022 GPA: 4.0/4.0</div><div class="b">\u2022 Relevant Coursework: ' in build_html(a, gpa))
    urls = [l["url"] for l in CAND["contact"]["links"]] + [x["url"] for x in a.projects if x.get("url")]
    ok &= check("header and project URLs are printed in full", urls and all(f">{u}</a>" in page for u in urls))

    two = copy.deepcopy(CAND)
    two["projects"].append(copy.deepcopy(two["projects"][0]) | {"id": "second", "tech": ["Playwright"], "tags": ["automation"] * 3})
    two["projects"][0] |= {"tech": [], "tags": []}
    first, auto = two["projects"][0]["id"], job(BASE + "Playwright automation.", "Automation Intern")
    ids = lambda c: [x["id"] for x in tailor.plan_for(auto, c).projects]
    ok &= check("projects are ranked by relevance by default", ids(two) == ["second", first])
    ok &= check("fixed_order keeps candidate.json order", ids(two | {"fixed_order": ["projects"]}) == [first, "second"])

    ok &= check("HTML has no hidden characters", not BAD_CHARS_RX.search(build_html(a, CAND)))

    from resume_render import _trim_once
    t = copy.deepcopy(a)
    t.leadership = [{"id": "x", "org": "Org", "bullets": ["Grew membership by 40%.", "Helped plan meetings."]}]
    t.section_order = ["education", "skills", "projects", "experience", "leadership"]
    _trim_once(t)
    ok &= check("trimming keeps the bullet with a metric", t.leadership[0]["bullets"] == ["Grew membership by 40%."])

    bad = copy.deepcopy(CAND)
    bad["skills"].append({"name": "Python", "category": "Programming Languages", "evidence": ["nope"]})
    try:
        tailor.validate_candidate(bad)
        ok &= check("skill without evidence is rejected", False)
    except ValueError:
        ok &= check("skill without evidence is rejected", True)
    # determinism ACROSS processes (Python randomizes str hashes per process, so set order differs between runs)
    import subprocess as _sp, os as _os
    _code = ("import sys; from pathlib import Path; sys.path.insert(0, %r); import tailor; c = tailor.load_candidate(Path(%r)); "
             "j = {'id': 1, 'company': 'X', 'title': 'Software Engineer Intern', 'jd_text': %r}; "
             "p = tailor.plan_for(j, c); print(p.matched_skills, p.skills_by_category, [x[\"id\"] for x in p.projects])") % (str(Path(__file__).resolve().parents[1]), str(CAND_PATH),
             "Requirements: Python, Java, JavaScript, Git, REST APIs, HTML, CSS. Build web apps and automation. " * 4)
    _outs = {_sp.run([sys.executable, "-c", _code], capture_output=True, text=True,
                     env={**_os.environ, "PYTHONHASHSEED": str(seed)}).stdout for seed in (1, 2, 3, 4)}
    ok &= check("plan identical across processes (hash seeds 1-4)", len(_outs) == 1 and "" not in _outs)
    print("ok" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

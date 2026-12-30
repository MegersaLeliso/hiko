"""Source-aware 'How did you hear', marketing opt-out, US residency and remote-structure rules
(uses the example profile only — no personal data)."""
import copy, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import answers

BASE = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())
BASE["standard_answers"]["how_did_you_hear_by_source"] = {
    "simplify_summer2027": {"text": "Simplify (online job board)", "options": [r"\bsimplify\b"]},
    "intern_list": {"text": "intern-list.com (online job board)", "options": [r"intern-?list"]},
}
fails = 0
YN = ["Yes", "No"]


def prof(source="", **prefs):
    p = copy.deepcopy(BASE)
    p["_job"] = {"company": "Acme", "title": "Software Intern", "source": source}
    p["form_preferences"].update(prefs)
    return p


def F(label, kind="radio", req=True, value="", options=None):
    return {"label": label, "kind": kind, "required": req, "value": value, "options": YN if options is None else options}


def expect(f, p, action, pick=None, contains=None):
    global fails
    a = answers.resolve(f, p)
    got = answers.pick_option(f["options"], a.value) if a.action == "choice" else None
    ok = a.action == action and (pick is None or got == pick) and (contains is None or contains in str(a.value))
    if not ok:
        fails += 1
        print(f"FAIL {f['label'][:60]!r} -> {a.action} {got or str(a.value)[:50]!r} (want {action} {pick or contains or ''})")


# ---- How did you hear: the job's real source first, generic job-board answer otherwise
expect(F("How did you initially hear about this job?", "select", options=["LinkedIn", "Simplify", "Other"]),
       prof("simplify_summer2027"), "choice", pick="Simplify")
expect(F("How did you initially hear about this job?", "text", options=[]), prof("intern_list"), "text", contains="intern-list.com")
expect(F("How did you initially hear about this job?", "text", options=[]), prof(""), "text", contains="Job Board")
expect(F("Applicant Source", "select", options=["Employee Referral", "Internet Job Board", "Career Fair"]),
       prof("simplify_summer2027"), "choice", pick="Internet Job Board")
expect(F('For Source, if you indicated "Other" or asked to "Please Specify", please specify the source. Enter "N/A" if not applicable.',
         "text", options=[]), prof("simplify_summer2027"), "text", contains="Simplify")

# ---- marketing / talent-community opt-ins: never opted in
NEWS = ('Would you like to receive company news updates, information about our talent communities and job opportunities '
        'based on your interests via email?')
expect(F(NEWS), prof(), "choice", pick="No")                                   # was: typed the e-mail address into a radio
expect(F("Join our Talent Community to get job alerts", "checkbox", req=False, options=[]), prof(), "skip")
expect(F("Sign me up for the newsletter", "checkbox", req=False, value="on", options=[]), prof(), "uncheck")
expect(F("Sign me up for job alerts and our newsletter", "checkbox", req=True, options=[]), prof(), "block")
expect(F("I agree to the Terms of Service and Privacy Policy", "checkbox", req=True, options=[]), prof(), "check")   # plain terms unaffected
expect(F("Email", "text", options=[]), prof(), "text", contains="@")                                                # e-mail field unaffected

# ---- US residency from the profile address (example: New York, United States)
expect(F("Do you currently reside within the continental United States?"), prof(), "choice", pick="Yes")
expect(F("Will you reside in the US during the full period of the internship (June 7, 2027 - August 13, 2027)?"), prof(), "choice", pick="Yes")
expect(F("Do you currently reside in the state of New York?"), prof(), "choice", pick="Yes")
expect(F("Do you currently reside in the state of Texas?"), prof(), "choice", pick="No")
expect(F("Do you have legal authority to work permanently in the United States?"), prof(), "block")   # work-auth: stays with you

# ---- remote structure: only with a profile signal (preferred_locations lists Remote, or open_to_remote)
REMOTE = ("While interns will be invited to a 2-day in-person experience at HQ, the program is primarily remote. "
          "Does a remote internship structure align with your expectations and preferences?")
expect(F(REMOTE), prof(), "block")                                            # example profile: no signal -> Needs Me
expect(F(REMOTE), prof(open_to_remote=True), "choice", pick="Yes")
expect(F(REMOTE), prof(open_to_remote=False), "block")
p = prof(); p["personal"]["address"]["preferred_locations"] = ["Any US City", "Remote"]
expect(F(REMOTE), p, "choice", pick="Yes")

# ---- salutation: dropdown or plain text box (Oracle "Prefix")
p = prof(); p["personal"]["salutation"] = "Mr"
expect(F("Prefix", "text", req=False, options=[]), p, "text", contains="Mr")
expect(F("Prefix", "select", options=["Dr.", "Mr.", "Ms.", "Mx."]), p, "choice", pick="Mr.")

# ---- veteran: category checkboxes stay unticked (never typed into), the status dropdown still picks "not a veteran"
for lab in ("Active Duty Wartime or Campaign Badge Veterans", "Disabled Veteran", "Armed Forces Service Medal Veteran",
            "Recently Separated Veteran"):
    expect(F(lab, "checkbox", req=False, options=[]), prof(), "skip")
    expect(F(lab, "checkbox", req=True, options=[]), prof(), "skip")
expect(F("Veteran Self-Identification Status", "combobox",
         options=["Not a Protected Veteran", "Protected Veteran", "I choose not to self-identify"]), prof(), "choice", pick="Not a Protected Veteran")
expect(F("Are you a transitioning service member or on active duty?"), prof(), "choice", pick="No")   # yes/no form unchanged
p = prof(); p["eeo_demographics"]["veteran_status"] = "I am a protected veteran"
expect(F("Disabled Veteran", "checkbox", req=True, options=[]), p, "block")                          # only skipped for non-veterans

# ---- GPA: typed from the profile once there is one; other GPAs, other scales, dropdowns and yes/no stay with the student
G = lambda lab, kind="text", req=True, options=(): F(lab, kind, req=req, options=list(options))
expect(G("What is your overall GPA?"), prof(), "text", contains="N/A")                                 # no GPA in the profile
p = prof(); p["education"]["gpa"] = "4.0"
for lab in ("GPA", "What is your overall GPA?", "Undergraduate GPA", "Cumulative GPA (on a 4.0 scale)", "GPA (out of 4)", "GPA (if applicable)"):
    expect(G(lab), p, "text", contains="4.0")
    expect(G(lab, req=False), p, "text", contains="4.0")
expect(G("Current GPA") | {"inputType": "number"}, p, "text", contains="4.0")
for lab in ("High School GPA", "Major GPA", "GPA (5.0 scale)", "GPA out of 100", "If your GPA is below 3.0, please explain"):
    expect(G(lab), p, "block")
    expect(G(lab, req=False), p, "skip")
expect(G("Is your cumulative GPA 3.0 or higher?", "radio", options=YN), p, "block")
expect(G("GPA range", "select", options=["3.0-3.49", "3.5-4.0"]), p, "block")
# the student's own GPA in other words (first two seen on real forms), and look-alikes that are not
for lab in ("If you are currently enrolled in or have graduated from a university within the past 24 months, what is your current or final GPA?",
            "What is your most current GPA? (If recently graduated, provide your GPA at graduation)",
            "GPA (if you have one)", "Enter your GPA if you have one", "Under-graduate GPA", "Under graduate GPA"):
    expect(G(lab), p, "text", contains="4.0")
for lab in ("What is your GPA as a percentage?", "GPA (%)", "Unweighted GPA", "Weighted GPA", "Graduate GPA", "Post-graduate GPA", "Postgraduate GPA",
            "If you have a master's degree, GPA", "If you have a second degree, GPA", "Please specify the GPA scale:"):
    expect(G(lab), p, "block")
# a placeholder is not a GPA; something unreadable is never reported as "no GPA"
for v in (None, "", "0.0", "0", 0, "0.0/4.0", "N/A", "REPLACE_ME"):
    p = prof(); p["education"]["gpa"] = v
    expect(G("GPA"), p, "text", contains="N/A")
    expect({**G("GPA"), "required": False}, p, "skip")
for v in ("3.9 cumulative", "39", "4.5/4.0"):
    p = prof(); p["education"]["gpa"] = v
    expect(G("GPA"), p, "block")
# the résumé's GPA (candidate.json) and the form's (profile.json) must agree
for mine, resume, action in (("3.9", "3.9/4.0", "text"), ("3.90", 3.9, "text"), ("3.9", "", "text"), ("3.9", None, "text"), ("3.9", "3.8/4.0", "block"),
                             (None, "3.9/4.0", "block"), ("0.0", "3.9", "block"), ("3.9/4.0", "3.9/5.0", "block")):
    p = prof(); p["education"]["gpa"], p["_resume_gpa"] = mine, resume
    expect(G("GPA"), p, action)
    if action == "block":
        expect({**G("GPA"), "required": False}, p, "skip")
# 4.0 and 4.0/4.0, stored either way, are a real GPA: never blocked. Number-only or fixed-scale boxes get 4.0, plain text boxes 4.0/4.0
for mine, resume in (("4.0", "4.0/4.0"), ("4.0/4.0", "4.0/4.0"), ("4.0/4.0", None), ("4.0/4.0", ""), (4.0, "4.0/4.0"), ("4.0", None)):
    p = prof(); p["education"]["gpa"], p["_resume_gpa"] = mine, resume
    if answers.gpa_problem(p) or answers.parse_gpa(mine)[0] != 4:
        fails += 1; print("FAIL real GPA refused:", mine, resume)
    free = "4.0" if (mine, resume) == ("4.0", None) else "4.0/4.0"       # no scale stored anywhere: never invented
    for f, want in ([(G(l), free) for l in ("GPA", "What is your current GPA?", "Cumulative GPA:", "GPA (if you have one)")] +
                    [(G("GPA", "textarea"), free), ({**G("GPA"), "required": False}, free)] +
                    [(G(l), "4.0") for l in ("GPA (on a 4.0 scale)", "GPA (out of 4)", "GPA /4.0", "GPA (e.g. 3.5)", "GPA (numbers only)", "Overall Result (GPA)")] +
                    [(G("GPA") | x, "4.0") for x in ({"inputType": "number"}, {"numeric": True}, {"gpaScale": True})]):
        a = answers.resolve(f, p)
        if (a.action, a.value) != ("text", want):
            fails += 1; print("FAIL", mine, resume, f["label"], "->", a.action, a.value, "want", want)
    for lab in ("What is your GPA as a percentage?", "GPA (%)", "GPA (5.0 scale)", "GPA out of 100", "Do you have a cumulative GPA of 3.0 or higher?"):
        expect(G(lab), p, "block")
    expect({**G("Optional Comments on GPA", "textarea"), "required": False}, p, "skip")
    for old, fix in (("N/A", True), ("0.0", True), ("3.1", True), ("4.0", False), ("4.0/4.0", False), ("4", False)):   # saved drafts
        if bool(answers.resolve(G("GPA") | {"value": old}, p).extra.get("override_prefill")) != fix:
            fails += 1; print("FAIL prefilled", old, "should be", "corrected" if fix else "kept")
# load_profile reads the résumé's GPA, and works without a readable candidate.json
import answers as _a, tempfile as _t
from pathlib import Path as _P
_d, _keep = _P(_t.mkdtemp()), (_a.PROFILE_PATH, _a.CANDIDATE_PATH)
_a.PROFILE_PATH, _a.CANDIDATE_PATH = _d / "profile.json", _d / "candidate.json"
_a.PROFILE_PATH.write_text('{"education": {"gpa": "3.9"}}')
assert _a.load_profile()["_resume_gpa"] is None
_a.CANDIDATE_PATH.write_text("not json")
assert _a.load_profile()["_resume_gpa"] is None
_a.CANDIDATE_PATH.write_text('{"education": {"gpa": "3.8/4.0"}}')
assert "different GPAs" in _a.gpa_problem(_a.load_profile())
_a.PROFILE_PATH, _a.CANDIDATE_PATH = _keep

print("form-prefs tests:", "OK" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)

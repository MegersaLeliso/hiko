"""Work-authorization guardrails, prior CPT/OPT, U.S.-summer-only schedule answers, and the Visa / Auth label.
Placeholder profile only; the browser part runs headless on local HTML."""
import asyncio, copy, json, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import answers, dashboard
from answers import claims_unrestricted_work_auth as claims, pick_option

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


answers._ai_answer = lambda f, p, choice: None
P = json.loads((ROOT / "data" / "profile.example.json").read_text())
P["work_authorization"] |= {"is_us_citizen_or_pr": False, "visa_status": "Placeholder Visa", "authorized_to_work_in_us": True,
                            "requires_sponsorship_now_or_future": True, "cpt_eligible": True, "prior_cpt_opt_used": False}
P["availability"] = {"start_date": "May 18, 2027", "start_date_iso": "2027-05-18", "start_month": "May", "start_year": "2027",
                     "start_month_year": "May 2027", "hours_per_week": 40}
# saved answers that used to say Yes: the guard must win over them
P["approved_answers"] = [{"match": "24[- ]month (stem )?opt extension|stem opt extension", "choice": [r"^\s*yes\b"], "text": "Yes"},
                         {"match": "legally authori[sz]ed to work", "choice": [r"^\s*yes\b"], "text": "Yes"},
                         {"match": "require[^?]{0,40}sponsorship", "choice": [r"^\s*yes\b"], "text": "Yes"}]
US = {"company": "Acme", "title": "Software Engineer Intern", "location": "Austin, TX, United States"}
YN = ["Yes", "No"]


def ask(label, options=YN, job=US, kind=None, req=True, prof=P):
    p = copy.deepcopy(prof) | {"_job": job}
    return answers.resolve({"label": label, "kind": kind or ("radio" if options else "text"), "required": req, "value": "",
                            "options": options or []}, p)


UNRESTRICTED = "Yes, authorized to work in the US on a permanent basis for any employer with no restrictions"
AUTH = [
    "Do you have legal authority to work permanently in the United States?",
    "Are you authorized for permanent employment in the United States?",
    "Are you authorized to work permanently in the United States?",
    "Do you have unrestricted authorization to work in the United States?",
    "Are you authorized to work in the US for any employer?",
    "Are you legally authorized to work in the United States?",
    "Are you legally eligible to work in the United States?",
    "Do you have a legal right to live and work in the US?",
    "Are you legally entitled to work in the country in which you are applying for a role with Acme?",
    "Are you eligible, with the proper authorizations, to work in the country in which this position is located?",
    "Can you legally work in the United States?",
    "Authorized to work in US?:", "Are you legally eligible for employment in this country?",
    "Are you legally allowed to work in the United States without Acme sponsoring a work visa for you now or in the future?",
    "Are you currently authorized to work in the United States? (We are a cap-exempt nonprofit and can sponsor visas.)",
    "Will you now or in the future require sponsorship for employment visa status (e.g., H-1B)?",
    "Will you require company sponsorship now or in the future to maintain or extend your current work authorization status?",
    "Do you now, or in the future, require Acme to sponsor you for a visa to work?",
    "Will you require employer support to obtain or maintain authorization to work?",
    "Are you eligible for a 24-month OPT extension based upon a US degree in a STEM field?", "Will you be eligible for a STEM OPT extension?",
    "If you are currently participating in a period of Optional Practical Training (OPT), are you eligible for a 24-month extension?",
    "Visa Sponsorship", "If yes, what type of sponsorship?",
]
for q in AUTH:
    for opts in (YN, None):
        a = ask(q, opts)
        ok(a.action == "block" and a.extra.get("guard"), f"Needs Me ({'choice' if opts else 'text'}): {q[:75]}")
    ok(dashboard.blocker_kind(a.value)[0] == "visa", f"   …and labelled Visa / Auth: {q[:50]}")
ok(ask(AUTH[5], req=False).action == "block", "an optional work-authorization question is not answered either")
citizen = copy.deepcopy(P)
citizen["work_authorization"]["is_us_citizen_or_pr"] = True
ok(ask(AUTH[5], prof=citizen).action == "choice", "a U.S. citizen / permanent resident profile still answers from its facts")

# ---- the option itself claims permanent / unrestricted authorization
ok(claims(UNRESTRICTED) and pick_option([UNRESTRICTED, "Yes, but I need sponsorship", "No"], answers.YES) is None, "an option claiming unrestricted authorization is never picked")
ok(ask("Please pick the statement that describes you", [UNRESTRICTED, "No"]).action != "choice" or
   pick_option([UNRESTRICTED, "No"], ask("Please pick the statement that describes you", [UNRESTRICTED, "No"]).value) != UNRESTRICTED, "…also under a neutral question")
for o in ("I am authorized to work in the U.S. without sponsorship", "Unrestricted work authorization", "I do not require sponsorship; permanently authorized to work"):
    ok(claims(o), f"claim recognised: {o}")
for o in ("Yes", "No", "No, I am not authorized to work permanently", "I am not authorized to work for any employer", "I have an F1/Student Visa",
          "Yes, authorized but will require sponsorship", "Permanent address", "Permanent", "Any employer"):
    ok(not claims(o), f"not a claim: {o}")
ok(pick_option(YN, answers.YES) == "Yes" and pick_option(["1 - Yes", "2 - No"], answers.NO) == "2 - No", "ordinary options are picked as before")

# ---- prior CPT / OPT: confirmed No; anything beyond "have you used it" is not covered
for q in ("Have you previously used CPT?", "Have you ever used CPT or OPT work authorization?",
          "Have you ever participated in Optional Practical Training (OPT)?", "Did you use Curricular Practical Training in the past?"):
    a = ask(q)
    ok(a.action == "choice" and pick_option(YN, a.value) == "No" and ask(q, None).value == "No", f"No: {q}")
unknown = copy.deepcopy(P)
unknown["work_authorization"]["prior_cpt_opt_used"] = None
ok(ask("Have you previously used CPT?", prof=unknown).action == "block", "without the confirmed fact it goes to Needs Me")
for q in ("How many months of full-time CPT have you previously used?", "Have you ever used CPT, and will you require sponsorship?",
          "If you are currently participating in a period of Optional Practical Training (OPT), are you eligible for a 24-month extension?"):
    ok(ask(q).action == "block", f"Needs Me: {q[:70]}")
a = ask("Have you previously chosen to opt out of text messages?")
ok("CPT" not in (a.note or ""), "“opt out” is not OPT")

# ---- still answered from the profile (user 2026-12-25): needing CPT, and the visa type itself
a = ask("Will you require CPT?")
ok(a.action == "choice" and pick_option(YN, a.value) == "Yes", "“Will you require CPT?” is still Yes")
ok("Placeholder Visa" in str(ask("What kind of visa do you currently hold?", None).value), "visa type still comes from the profile")

# ---- hours / earliest start: U.S. summer internships only
HOURS = "Please confirm the number of hours per week you can work and be present in the office location (full-time is 40 hours per week)"
STARTS = ("When is the earliest you would want to start working with us?", "What is your earliest potential start date?", "When can you start?")
ok(ask(HOURS, None).value == "40", "U.S. summer internship: 40 hours")
ok(pick_option(["Less than 40", "20", "40"], ask(HOURS, ["Less than 40", "20", "40"]).value) == "40", "…and as a choice")
a = ask("This program is full-time, will you be able to work 40 hours a week for 12 weeks?")
ok(a.action == "choice" and pick_option(YN, a.value) == "Yes", "a yes/no hours question gets Yes, not a number")
for q in STARTS:
    ok(ask(q, None).value == "May 18, 2027", f"U.S. summer internship: May 18, 2027 — {q}")
for job, why in [({"title": "Applied AI Intern - Warsaw 2027", "location": "PL-Warsaw"}, "Warsaw"),
                 ({"title": "Software Intern", "location": "Bangalore, IN"}, "India"), ({"title": "Software Intern", "location": "Chennai, IN"}, "“, IN” alone is unclear"),
                 ({"title": "Software Intern", "location": "Toronto, ON, Canada"}, "Canada"), ({"title": "Software Intern"}, "no location"),
                 ({"title": "Software Intern - Fall 2027", "location": "Austin, TX"}, "fall role"), ({"title": "AI Co-op", "location": "Lima, OH"}, "co-op"),
                 ({"title": "Software Engineer", "location": "Austin, TX"}, "not an internship")]:
    ok(all(ask(q, None, job).action == "block" for q in (HOURS, *STARTS)), f"Needs Me: {why}")
    ok(ask("Are you able to work 40 hours per week on-site?", YN, job).action == "block", f"…also as a yes/no question: {why}")
for loc in ("Carmel, IN, United States", "NYC", "Remote in USA", "North Carolina", "Palo Alto, CA", "Albuquerque, New Mexico"):
    ok(answers.us_summer_internship({"_job": {"title": "Data Intern - Summer 2027", "location": loc}}), f"U.S. location: {loc}")
ok(ask("Start date?", None).action == "block", "a bare “Start date?” stays ambiguous")

# ---- Visa / Auth label
kind = lambda r: dashboard.blocker_kind(r)[0]
for r in ("“Would you like to receive communications via SMS and/or WhatsApp? You can always reply STOP to opt out.” would not keep the typed text",
          "Form requires agreeing to text messages: “I agree to candidacy updates by SMS/WhatsApp, unless I opt out.”",
          "Unrecognized sign-in page on atoz.amazon (“Notice of Right to Opt-Out Sharing”)", "Required question: “OPT OUT of texts?”"):
    ok(kind(r) != "visa", f"not Visa / Auth: {r[:60]}")
for r in ("Required question not covered by profile: “Can you legally work in the United States?” — AI helper unavailable (GeminiError)",
          "Export-control question needs your judgement: “ASM may work with technologies subject to U.S. export control regulations.”",
          "Required question not covered by profile: “Do you reside in…” | Export-control question needs your judgement: “… Export Control Laws …”",
          "Required question: “Are you on OPT?”", "Required question: “participating in a period of Optional Practical Training”"):
    ok(kind(r) == "visa", f"Visa / Auth: {r[:70]}")


# ---- a real page: nothing is filled, and a prefilled draft answer is not accepted
async def browser_checks():
    from playwright.async_api import async_playwright
    from ats import core
    prof = copy.deepcopy(P) | {"_job": US}
    async with async_playwright() as pw:
        try:
            b = await pw.chromium.launch(headless=True, channel="chrome")
        except Exception:
            b = await pw.chromium.launch(headless=True)
        page = await b.new_page()

        async def result(html):
            await page.set_content(html)
            try:
                await core.fill_form(page, prof, [])
                return "filled"
            except core.Blocked as e:
                return str(e)
        q = "Are you legally authorized to work in the United States on a regular, full-time basis?"
        r = await result(f'<label for=a>{q}</label><select id=a required><option value="">Select</option><option>{UNRESTRICTED}</option><option>No</option></select>')
        ok("needs your answer" in r and await page.eval_on_selector("#a", "e => e.value") == "", "dropdown with the permanent option: Needs Me, nothing selected")
        r = await result(f'<label for=a>{q}</label><input id=a required value="Yes, permanently">')
        ok("needs your answer" in r, "a prefilled answer from a saved draft is not submitted")
        await b.close()


asyncio.run(browser_checks())
print("\nall work-auth guard tests passed" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)

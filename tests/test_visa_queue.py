"""Visa answer view: your own answer is used only for the same question on the same job; nothing is suggested, carried over,
or allowed to claim permanent / unrestricted authorization. Example profile, local pages, throwaway DB; no network, no AI."""
import asyncio, copy, json, re, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import answers, applier, dashboard, visa_queue
from ats import core
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


PROFILE = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())
PROFILE["work_authorization"]["is_us_citizen_or_pr"] = False
AUTH = "Are you legally authorized to work in the United States?"
SPON = "Will you now or in the future require visa sponsorship?"
ANYEMP = "Are you authorized to work for any employer in the United States?"
CLAIM = "Yes, authorized to work permanently for any employer"


def field(label, options=("Yes", "No"), kind="radio", **k):
    return {"label": label, "kind": kind, "required": True, "options": list(options), "value": "", **k}


def resolve(f, own=None):
    return answers.resolve(f, {**copy.deepcopy(PROFILE), "_job": {"company": "Acme", "title": "Intern", "own_answers": own or {}}})


K = visa_queue.question_key
# ------------------------------------------------------------------ when an answer may be used
ok(resolve(field(AUTH)).action == "block", "no answer from you: Needs Me")
a = resolve(field(AUTH + " *"), {K(AUTH): "Yes"})
ok(a.action == "choice" and answers.pick_option(["Yes", "No"], a.value) == "Yes" and "your answer" in a.note, "your answer is used for that question")
ok(resolve(field(SPON), {K(AUTH): "Yes"}).action == "block", "…but not for a different question")
ok(resolve(field("Are you legally authorized to work in the United States for Acme?"), {K(AUTH): "Yes"}).action == "block", "…or a reworded one")
a = resolve(field(AUTH, ("Yes, I am", "No, I am not")), {K(AUTH): "Yes"})
ok(a.action == "block" and "not one of the options" in a.value and a.extra.get("guard") and visa_queue.parse(a.value)[0]["label"] == AUTH,
   "an answer that is not an exact option goes back to you, with the question")
ok(resolve(field(ANYEMP, (CLAIM, "No")), {K(ANYEMP): CLAIM}).action == "block", "an unrestricted-authorization claim is never used, even if stored")
ok(resolve(field(AUTH, (), "text"), {K(AUTH): "No"}).value == "No", "text question: typed as you wrote it")
ok(resolve(field(AUTH, (), "checkbox"), {K(AUTH): "Yes"}).action == "check" and resolve(field(AUTH, (), "checkbox"), {K(AUTH): "No"}).action == "block",
   "attestation box: ticked only on your yes")
ok(resolve(field("How many hours per week can you work?", (), "text"), {K("How many hours per week can you work?"): "40"}).action == "block",
   "the view does not unlock other guarded questions")

# ------------------------------------------------------------------ questions from old Needs Me reasons
old = (f"Work-authorization question — needs your answer: “{AUTH}” (options: Yes, No) | Required question not covered by profile: “GPA” | "
       f"Visa sponsorship question — needs your answer: “{SPON}”")
qs = visa_queue.parse(old)
ok([(q["label"], q["options"]) for q in qs] == [(AUTH, ["Yes", "No"]), (SPON, [])], "old reasons: both questions found, the other blocker is not one")
ok(visa_queue.split_options("Yes - Citizen, Yes - visa (e.g. F-1, H-1B), No - not authorized") == ["Yes - Citizen", "Yes - visa (e.g. F-1, H-1B)", "No - not authorized"],
   "options with commas in brackets are kept whole")
for t in ("Yes, I am authorized, No, I am not", "Yes, but later, No", "A1, B, C, D, E, F, G, H", ""):
    ok(visa_queue.split_options(t) == [], f"ambiguous or cut-off options are not guessed: {t[:30]!r}")

# ------------------------------------------------------------------ dashboard
db.init_db()
REASONS = {1: old, 2: old, 3: f"Permanent / unrestricted work-authorization question — needs your answer: “{ANYEMP}”",
           4: f"Work-authorization question — needs your answer: “{AUTH}” (options: Yes, No)"}
with db.connect() as c:
    for i, b in REASONS.items():
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, blocker_reason, run_log, apply_url, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (i, f"s{i}", f"Co{i}", "Intern", "NEEDS_YOU", b, "clicked Submit" if i == 4 else "", f"https://x.example/{i}", db.now(), db.now()))
visa_queue.record(3, [{"label": ANYEMP, "what": "Permanent / unrestricted work-authorization", "kind": "radio", "options": [CLAIM, "No"]}])
client = TestClient(dashboard.app, raise_server_exceptions=False)


def status(i):
    with db.connect() as c:
        return c.execute("SELECT status FROM jobs WHERE id=?", (i,)).fetchone()[0]


page = client.get("/partials/tab/needs?kind=visa").text
ok(AUTH in page and page.count('class="visa"') == 4, "the Visa / Auth group shows an answer form per job")
ok(" checked" not in page and " selected" not in page, "nothing is pre-selected or suggested")
ok(f'value="{CLAIM}"' not in page and "Not offered" in page, "an unrestricted claim is shown but can't be picked")
ok('class="visa"' not in client.get("/partials/tab/needs").text, "other groups look as before")
post = lambda i, **d: client.post(f"/jobs/{i}/visa-answers", data=d).text
r = post(1, **{f"q:{K(AUTH)}": "Yes", "then": "queue"})
ok("answer every question first" in r and status(1) == "NEEDS_YOU", "half-answered: saved, not queued")
ok(visa_queue.answers_for(1) == {K(AUTH): "Yes"} and visa_queue.answers_for(2) == {}, "an answer belongs to one job only")
ok("not one of the form" in post(1, **{f"q:{K(AUTH)}": "Maybe"}), "an answer outside the options is refused")
ok("never submits" in post(3, **{f"q:{K(ANYEMP)}": CLAIM}) and visa_queue.answers_for(3) == {}, "an unrestricted claim is refused by the server too")
ok("no longer on this job" in post(1, **{"q:made up": "Yes"}), "unknown question refused")
ok("queued" in post(1, **{f"q:{K(AUTH)}": "Yes", f"q:{K(SPON)}": "Yes", "then": "queue"}) and status(1) == "ELIGIBLE", "all answered: queued")
ok("possibly submitted" in post(4, **{f"q:{K(AUTH)}": "Yes", "then": "queue"}) and status(4) == "NEEDS_YOU", "a possibly submitted job is never queued")
visa_queue.record(1, [{"label": AUTH, "what": "Work-authorization", "kind": "radio", "options": ["Yes", "No"]}])
ok(visa_queue.answers_for(1)[K(AUTH)] == "Yes", "seeing the question again keeps your answer")

# ------------------------------------------------------------------ a real form, end to end
FORM = """<form><div class="field"><label for="n">First Name *</label><input id="n" required></div>
<fieldset><legend>%s *</legend><label><input type="radio" name="a" value="1" required>Yes</label><label><input type="radio" name="a" value="0">No</label></fieldset>
<div class="field"><label for="s">%s *</label><input id="s" required value="No"></div></form>""" % (AUTH, SPON)


async def end_to_end():
    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)

        async def run(own):
            page, prof, log = await b.new_page(), copy.deepcopy(PROFILE), []
            prof["_job"] = {"company": "Acme", "title": "Intern", "own_answers": own}
            await page.set_content(FORM)
            try:
                await core.fill_form(page, prof, log)
                why = ""
            except core.Blocked as e:
                why = str(e)
            state = await page.evaluate("() => [document.querySelector('#n').value, (document.querySelector('[name=a]:checked') || {}).value || '', document.querySelector('#s').value]")
            return why, state, prof["_job"].get("asked"), log

        (why, state, asked, _), (why2, state2, asked2, log2) = await asyncio.gather(run({}), run({K(AUTH): "Yes", K(SPON): "Yes"}))
        ok("Work-authorization" in why and "Visa sponsorship" in why and state == ["", "", "No"], "unanswered: stops with nothing filled")
        ok([(q["label"], q["options"]) for q in asked] == [(AUTH, ["Yes", "No"]), (SPON, [])], "…and records the exact questions and options")
        ok(not why2 and state2[1:] == ["1", "Yes"] and state2[0], "answered: Hiko fills in the rest, and your answer replaces a prefilled one")
        ok(not asked2 and sum(x.startswith("fill") and "your answer for this job" in x for x in log2) == 2, "…and the run log says which answers were yours")
        # a drop-down whose real options don't include your text: back to you, with the options, even if it's optional
        for need in ("aria-required=true", ""):
            page, prof = await b.new_page(), copy.deepcopy(PROFILE)
            prof["_job"] = {"company": "Acme", "title": "Intern", "own_answers": {K(AUTH): "Yes"}}
            await page.set_content(f"""<div class="field"><label for="c">{AUTH}</label><input id="c" role="combobox" aria-controls="l" {need}
              onclick="l.style.display='block'" onfocus="l.style.display='block'"></div><ul id="l" role="listbox" style="display:none">
              <li role="option">Yes, with sponsorship</li><li role="option">No, not yet</li></ul>""")
            try:
                await core.fill_form(page, prof, [])
                why = "filled"
            except core.Blocked as e:
                why = str(e)
            ok("not one of the options" in why and prof["_job"]["asked"][0]["options"] == ["Yes, with sponsorship", "No, not yet"]
               and dashboard.blocker_kind(why)[0] == "visa", f"drop-down ({'required' if need else 'optional'}) without your exact answer: back to the visa queue")
            await page.close()
        visa_queue.record(2, [{"label": AUTH, "what": "Work-authorization", "kind": "combobox", "options": []}])
        visa_queue.save(2, "", {K(AUTH): "Yes"})
        visa_queue.record(2, [{"label": AUTH, "what": "Work-authorization", "kind": "combobox", "options": ["Yes, with sponsorship", "No, not yet"]}])
        ok(visa_queue.questions(2, "")[0]["answer"] is None, "…and the old answer counts as unanswered")
        await b.close()

asyncio.run(end_to_end())
print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

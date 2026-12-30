"""Questions queue: your own answers to required questions and consent boxes, for one job or reused for the exact same question,
and never for work authorization. Example profile, local pages, throwaway DB; no network, no AI."""
import asyncio, copy, json, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import ai_answers, answers, applier, dashboard, question_queue as qq, visa_queue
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
BOX = "Allow us to process your personal information."
FUTURE = "Would you like to be considered for other positions now or in the future?"
TEAM = "Which team are you most excited about?"
AUTH = "Are you legally authorized to work in the United States?"
SPON = "Will you now or in the future require visa sponsorship?"
K = qq.question_key
ai_calls = []
ai_answers.suggest = lambda f, p: ai_calls.append(f["label"])     # records the call, never answers


def field(label, options=(), kind="text", **k):
    return {"label": label, "kind": kind, "required": True, "options": list(options), "value": "", **k}


def resolve(f, saved=None):
    return answers.resolve(f, {**copy.deepcopy(PROFILE), "_job": {"company": "Acme", "title": "Intern", "saved_answers": saved or {}}})


def job(i, blocker, run_log="", company=None):
    with db.connect() as c:
        c.execute("INSERT INTO jobs (id, source_url, company, title, status, blocker_reason, run_log, apply_url, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (i, f"s{i}", company or f"Co{i}", "Intern", "NEEDS_YOU", blocker, run_log, f"https://x.example/{i}", db.now(), db.now()))


def status(i):
    with db.connect() as c:
        return c.execute("SELECT status FROM jobs WHERE id=?", (i,)).fetchone()[0]


db.init_db()
# ------------------------------------------------------------------ same question?
ok(K("  Allow us to  process your personal information. *") == K(BOX.upper()), "text: case, spacing and end marks are ignored")
ok(K(TEAM) != K("Which team are you excited about?"), "text: any other wording is a different question")
ok(qq.option_key(["No", " yes "]) == qq.option_key(["Yes", "No"]) != qq.option_key(["Yes", "No", "Maybe"]), "options: order and case ignored, a different set is different")

# ------------------------------------------------------------------ what a form does with them
a = resolve(field(BOX, kind="checkbox"))
ok(a.action == "block" and a.extra["ask"]["label"] == BOX and a.extra["ask"]["kind"] == "checkbox", "unanswered box: Needs Me, question recorded")
ok(resolve(field(BOX, kind="checkbox"), {"job": {K(BOX): "Yes"}}).action == "check", "your yes ticks it")
a = resolve(field(BOX, kind="checkbox"), {"job": {K(BOX): "No"}})
ok(a.action == "block" and "leave this box unticked" in a.value and dashboard.blocker_kind(a.value)[0] == "question", "your no keeps the job in Needs Me")
ok(resolve(field(BOX, kind="checkbox", required=False)).action != "block", "an optional box is never a blocker")

ai_calls.clear()
a = resolve(field(TEAM), {"job": {K(TEAM): "Platform"}})
ok(a.action == "text" and a.value == "Platform" and "your saved answer" in a.note and not ai_calls, "a saved answer is used before the AI helper is asked")
ok(resolve(field(TEAM)).action == "block" and ai_calls == [TEAM], "…which is still asked when there is none")
reuse = {"reuse": {(K(FUTURE), "choice", qq.option_key(["Yes", "No"])): "Yes"}}
ok(resolve(field(FUTURE, ("No", "Yes"), "radio"), reuse).action == "choice", "reused: same text and options")
ok(resolve(field(FUTURE, ("Yes", "No", "Not sure"), "radio"), reuse).action == "block", "not reused: other options")
ok(resolve(field(FUTURE.replace("now or ", ""), ("Yes", "No"), "radio"), reuse).action == "block", "not reused: other wording")
ok(resolve(field(FUTURE, (), "checkbox"), reuse).action == "block", "not reused: another kind of field")
ok(resolve(field(FUTURE, ("Yes", "No"), "radio"), {**reuse, "job": {K(FUTURE): "No"}}).extra["own"] == "No", "the job's own answer beats the reusable one")
unknown = {"reuse": {(K(FUTURE), "choice", ""): "Yes"}}
ok(resolve(field(FUTURE, ("Yes", "No"), "radio"), unknown).action == "choice" and resolve(field(FUTURE, ("Sure", "No"), "radio"), unknown).action == "block",
   "saved before the options were known: used only if it is one of them")
a = resolve(field(FUTURE, ("Sure", "No"), "radio"), {"job": {K(FUTURE): "Yes"}})
ok("not one of the options" in a.value and qq.parse(a.value)[0]["label"] == FUTURE, "an answer the form doesn't offer goes back to you")
consent = "I authorize {} to consider me for other job opportunities"
ok(resolve(field(consent.format("Acme"), (), "checkbox"), {"reuse": {(K(consent.format("Globex")), "box", ""): "Yes"}}).action == "block",
   "a consent naming one company is not a consent for another")
gpa = field("What is your cumulative GPA?", ("3.5+", "Below 3.5"), "radio")
ok("ask" in resolve(gpa).extra and resolve(gpa, {"job": {K(gpa["label"]): "3.5+"}}).action == "choice", "a required GPA choice can be answered too")
ok(resolve(field("Email"), {"job": {"email": "other@x.example"}}).value == PROFILE["personal"]["email"], "a question the profile answers keeps the profile's answer")
ok(resolve(field("Would you like text message updates?", kind="checkbox"), {"job": {K("Would you like text message updates?"): "Yes"}}).action == "block", "SMS consent keeps its own rule")

# ------------------------------------------------------------------ never work authorization
for q in (AUTH, SPON, "Are you a U.S. person under export control rules?", "Country of citizenship", "Are you eligible for CPT?", "What is your immigration status?",
          "Are you authorized to work for any employer?", "Do you need an OPT extension?"):
    f = field(q, ("Yes", "No"), "radio")
    saved = {"job": {K(q): "Yes"}, "reuse": {(K(q), "choice", qq.option_key(["Yes", "No"])): "Yes"}}
    x, y = resolve(f), resolve(f, saved)
    ok(qq.restricted(q) and (x.action, x.value) == (y.action, y.value) and not y.extra.get("own") and y.extra.get("ask", {}).get("queue") != "question",
       f"a stored answer changes nothing: {q[:45]}")
ok(qq.restricted("Please choose one", ["Yes, authorized to work permanently for any employer", "No"]), "…nor when only an option says it")
ok(not any(qq.restricted(q) for q in (BOX, FUTURE, TEAM, "I opt out of AI screening", "Position Title", "Permanent Legal Address")), "ordinary questions are not refused")
HOURS = "How many hours per week can you work?"
ok(resolve(field(HOURS), {"job": {K(HOURS): "40"}}).action == "block", "hours / start date outside a U.S. summer internship stay guarded")

# ------------------------------------------------------------------ dashboard
nc = "Required question not covered by profile: “{}”"
job(1, nc.format(BOX) + " — AI helper skipped: checkbox fields are not answered by the AI helper | " + nc.format(FUTURE))
job(2, nc.format(BOX))
job(3, nc.format(TEAM) + " — AI helper unavailable (GeminiError: 503)")
job(4, nc.format(TEAM), "clicked Submit")
job(5, f"Work-authorization question — needs your answer: “{AUTH}” (options: Yes, No) | " + nc.format(TEAM))
job(6, nc.format(TEAM), company="TikTok")
job(7, nc.format("Reviewed"))
job(8, nc.format(BOX))
box = {"label": BOX, "kind": "checkbox", "options": [], "section": "Privacy"}
fut = {"label": FUTURE, "kind": "radio", "options": ["Yes", "No"], "section": ""}
ok([(q["label"], q["kind"]) for q in qq.questions(1, dict(db.jobs_with_status("NEEDS_YOU")[-1])["blocker_reason"])] == [(BOX, "checkbox"), (FUTURE, "")],
   "old reasons: both questions found, a checkbox recognised")
for i in (1, 2, 8):
    qq.record(i, [box] + ([fut] if i == 1 else []))
team = {"label": TEAM, "kind": "text", "options": [], "section": ""}
for i in (3, 4, 5, 6):
    qq.record(i, [team])
qq.record(7, [{"label": "Reviewed", "kind": "checkbox", "options": [], "section": "Policy A"}, {"label": "Reviewed", "kind": "checkbox", "options": [], "section": "Policy B"}])
client = TestClient(dashboard.app, raise_server_exceptions=False)
post = lambda i, **d: client.post(f"/jobs/{i}/question-answers", data={k.replace("__", ":"): v for k, v in d.items()}).text
page = client.get("/partials/tab/needs?kind=question").text
ok(page.count('class="visa qform"') == 6 and BOX in page and "Tick this box" in page and "Policy A; Policy B" in page, "the Questions group shows a form per job, with the full consent text")
ok(" checked" not in page and " selected" not in page, "nothing is pre-selected")
ok("qform" in client.get("/partials/tab/needs?kind=ai").text and "qform" in client.get("/partials/tab/needs?kind=visa").text, "AI-helper failures and visa jobs show their ordinary questions too")
kb, kf, kt = K(BOX), K(FUTURE), K(TEAM)
ok("answer every question first" in post(1, k=[kb, kf], **{f"q:{kb}": "Yes", "then": "queue"}) and status(1) == "NEEDS_YOU", "half-answered: saved, not queued")
ok(qq.answers_for(1)["job"] == {kb: "Yes"} and qq.answers_for(2) == {"job": {}, "reuse": {}}, "by default an answer belongs to one job")
ok("not one of the form" in post(1, **{f"q:{kf}": "Maybe"}), "an answer outside the options is refused")
ok("no longer on this job" in post(1, **{"q:made up": "Yes"}), "unknown question refused")
ok("Saved and queued" in post(1, k=[kb, kf], all=[kb, kf], **{f"q:{kb}": "Yes", f"q:{kf}": "No", "then": "queue"}) and status(1) == "ELIGIBLE", "all answered: queued")
qq.record(1, [box])
ok(qq.answers_for(1)["job"] == {kb: "Yes", kf: "No"}, "the answers are still there after a retry asks again")
ok(resolve(field(BOX, kind="checkbox"), qq.answers_for(2)).action == "check", "reuse everywhere: the same box on another job is ticked")
ok("your reusable answer" in client.get("/partials/tab/needs?kind=question").text and "Saved and queued" in post(2, k=[kb], then="queue"), "…and that job can be queued as it is")
ok("left unticked" in post(8, k=[kb], **{f"q:{kb}": "No", "then": "queue"}) and status(8) == "NEEDS_YOU", "“leave it unticked” on a required box is saved, not queued")
ok(resolve(field(BOX, kind="checkbox"), qq.answers_for(8)).action == "block", "…and beats the reusable yes")
ok("possibly submitted" in post(4, **{f"q:{kt}": "Infra", "then": "queue"}) and status(4) == "NEEDS_YOU", "a possibly submitted job is never queued")
ok("Visa / Auth questions still need" in post(5, **{f"q:{kt}": "Infra", "then": "queue"}) and status(5) == "NEEDS_YOU", "open visa questions keep the job here")
ok("excluded company" in post(6, **{f"q:{kt}": "Infra", "then": "queue"}) and status(6) == "NEEDS_YOU", "an excluded company is never queued")
ok("stays with this job" in post(7, all=["reviewed"], **{"q:reviewed": "Yes"}) and not qq.answers_for(7)["job"], "a bare “Reviewed” can't be reused everywhere")
r = post(5, all=[K(AUTH)], **{f"q:{K(AUTH)}": "Yes"})
ok("never answered from here" in r and K(AUTH) not in qq.answers_for(5)["job"] and not visa_queue.answers_for(5), "the server refuses a work-authorization answer")
qq.record(5, [{"label": AUTH, "kind": "radio", "options": ["Yes", "No"], "section": ""}, team])
ok(all(q["label"] != AUTH for q in qq.questions(5, "")), "…and such a question is never recorded")
job(9, nc.format(SPON))
ok("never answered from here" in client.get("/partials/tab/needs?kind=visa").text and "never answered from here" in post(9, **{f"q:{K(SPON)}": "No"}), "…even when an old reason lists it as an ordinary question")
page = client.get("/partials/tab/needs?kind=question").text
ids = {r["label"]: r["id"] for r in qq.reusable()}
ok("Answers you reuse everywhere (2)" in page and set(ids) == {BOX, FUTURE}, "reusable answers are listed")
r = client.post("/questions/forget", data={"reuse_id": ids[BOX]}).text
ok("Answers you reuse everywhere (1)" in r and resolve(field(BOX, kind="checkbox"), qq.answers_for(99)).action == "block" and qq.answers_for(1)["job"][kb] == "Yes",
   "deleting one stops the reuse; the job's own answer stays")
qq.record(3, [])
ok(not [q for q in qq.questions(3, "") if q["label"] == TEAM], "an unanswered question the form no longer asks is dropped")

# ------------------------------------------------------------------ a real form, end to end
FORM = f"""<form><div class="field"><label for="n">First Name *</label><input id="n" required></div>
<div class="field"><label for="t">{TEAM} *</label><input id="t" required value="old draft"></div>
<fieldset><legend>{FUTURE} *</legend><label><input type="radio" name="a" value="1" required>Yes</label><label><input type="radio" name="a" value="0">No</label></fieldset>
<div class="field"><input id="b" type="checkbox" required><label for="b">{BOX} *</label></div></form>"""
STATE = "() => [document.querySelector('#n').value, document.querySelector('#t').value, (document.querySelector('[name=a]:checked') || {}).value || '', document.querySelector('#b').checked]"


async def end_to_end():
    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)

        async def run(html, saved, state=STATE):
            page, prof, log = await b.new_page(), copy.deepcopy(PROFILE), []
            prof["_job"] = {"company": "Acme", "title": "Intern", "saved_answers": saved}
            await page.set_content(html)
            try:
                await core.fill_form(page, prof, log)
                why = ""
            except core.Blocked as e:
                why = str(e)
            return why, await page.evaluate(state), prof["_job"], log

        mine = {"job": {kt: "Platform", kf: "No"}, "reuse": {(kb, "box", ""): "Yes"}}
        combo = f"""<div class="field"><label for="c">{FUTURE}</label><input id="c" role="combobox" aria-controls="l" aria-required=true
              onclick="l.style.display='block'" onfocus="l.style.display='block'"></div><ul id="l" role="listbox" style="display:none">
              <li role="option">Infra</li><li role="option">Data</li></ul>"""
        (w1, s1, j1, _), (w2, s2, j2, log), (w3, s3, _, _), (w4, _, j4, _) = await asyncio.gather(
            run(FORM, {}), run(FORM, mine), run(FORM, {**mine, "job": {**mine["job"], kb: "No"}}), run(combo, {"job": {kf: "Yes"}}, "() => 0"))
        ok(BOX in w1 and FUTURE in w1 and s1 == ["", "old draft", "", False], "unanswered: stops with nothing filled or ticked")
        ok([(q["label"], q["kind"], q["options"]) for q in j1["asked_questions"]] == [(FUTURE, "radio", ["Yes", "No"]), (BOX, "checkbox", [])] and not j1.get("asked"),
           "…and records the exact questions, apart from the visa ones")
        ok(not w2 and s2[0] and s2[2:] == ["0", True] and not j2.get("asked_questions"), "answered: Hiko fills in the rest and ticks the consent")
        ok(sum(x.startswith("fill") and "your saved answer" in x for x in log) == 3 and s2[1] == "Platform" and any("saved answer, reused" in x for x in log), "…and the run log says which answers were yours")
        ok("leave this box unticked" in w3 and s3 == ["", "old draft", "", False], "a saved no: nothing is ticked or filled")
        ok("not one of the options" in w4 and j4["asked_questions"][0]["options"] == ["Infra", "Data"] and dashboard.blocker_kind(w4)[0] == "question",
           "drop-down without your exact answer: back to Questions, with its real options")
        await b.close()

asyncio.run(end_to_end())
print("ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

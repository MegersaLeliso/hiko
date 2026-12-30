"""Fixes for two Needs Me groups:
  * "Could not locate the Submit button" on Greenhouse: closed jobs (Greenhouse redirects to ?error=true, "no longer
    open"), Cloudflare "Performing security verification" pages, and company ?gh_jid= pages without an embedded form
    (opened on the job's own Greenhouse form only after the public job API confirms the board has that job id).
  * "City would not keep the typed text" on SmartRecruiters: web-component dropdown options whose text sits in a <slot>,
    the résumé drop box under a "Resume" heading in shadow DOM, the uploaded file name shown in shadow DOM, and the
    <spl-button> "Next" whose inner shadow <button> ignores clicks.
Local pages (page.set_content) in headless Chromium, example profile only: no network, no AI calls, no data/jobs.db."""
import asyncio, copy, json, re, sys, tempfile, warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")
import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "test_jobs.db"          # never touch data/jobs.db
import answers, applier
from ats import core, wizard
from playwright.async_api import async_playwright

fails = 0


def ok(cond, name):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


BASE = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())


def resolve(label, kind="file", section="", req=True, near=""):
    return answers.resolve({"label": label, "kind": kind, "required": req, "value": "", "options": [], "section": section,
                            "near": near, "ctx": ""}, copy.deepcopy(BASE))


# ------------------------------------------------------------------ Greenhouse (pure functions)
ok(applier.greenhouse_closed("https://job-boards.greenhouse.io/mercury?error=true"), "closed: board ?error=true")
ok(applier.greenhouse_closed("https://job-boards.greenhouse.io/embed/job_board?for=knowbe4&error=true"), "closed: embed board ?error=true")
ok(not applier.greenhouse_closed("https://job-boards.greenhouse.io/mercury/jobs/6284031004"), "open job is not closed")
ok(not applier.greenhouse_closed("https://example.com/careers?error=true"), "?error=true off Greenhouse is not a closed job")
ok(applier.greenhouse_board_guesses("https://careers.nintendo.com/?gh_jid=4473550009") == ["nintendo"], "board guess: careers.nintendo.com")
ok(applier.greenhouse_board_guesses("https://stripe.com/jobs/search?gh_jid=8128745") == ["stripe"], "board guess: stripe.com")


class FakeResp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def json(self):
        return self._body


class FakeRequest:
    def __init__(self, table):
        self.table, self.urls = table, []

    async def get(self, url, timeout=None):
        self.urls.append(url)
        return self.table.get(url, FakeResp(404, {}))


class FakePage:
    def __init__(self, table):
        self.request = FakeRequest(table)


API = "https://boards-api.greenhouse.io/v1/boards/{}/jobs/{}"
pg = FakePage({API.format("nintendo", "4473550009"): FakeResp(200, {"id": 4473550009})})
got = asyncio.run(applier.greenhouse_embed_url(pg, "https://careers.nintendo.com/?gh_jid=4473550009"))
ok(got == "https://job-boards.greenhouse.io/embed/job_app?for=nintendo&token=4473550009", f"embed form after API confirms the job: {got}")
pg = FakePage({API.format("nintendo", "4473550009"): FakeResp(200, {"id": 999})})
ok(asyncio.run(applier.greenhouse_embed_url(pg, "https://careers.nintendo.com/?gh_jid=4473550009")) is None,
   "API answer for a different job id -> no guessed form")
pg = FakePage({})
ok(asyncio.run(applier.greenhouse_embed_url(pg, "https://careers.acme.com/?gh_jid=1")) is None, "unknown board -> None")
ok(asyncio.run(applier.greenhouse_embed_url(FakePage({}), "https://careers.acme.com/jobs/1")) is None,
   "no gh_jid -> None")


# ------------------------------------------------------------------ answers: résumé box under a "Resume" heading
a = resolve("Choose a file or drop it here", section="Resume")
ok(a.action == "upload", f"drop box under “Resume” -> résumé upload ({a.action})")
a = resolve("Choose a file or drop it here", section="Resume", req=False)
ok(a.action == "upload", "…also when the box isn't marked required")
for sec in ("Cover letter", "Easy Apply", "Transcript", ""):
    a = resolve("Choose a file or drop it here", section=sec, req=False)
    ok(a.action != "upload", f"drop box under “{sec}” is not taken for the résumé ({a.action})")


# ------------------------------------------------------------------ browser: shadow DOM / slotted widgets
COMPONENTS = r"""
<script>
customElements.define('spl-button', class extends HTMLElement { constructor() { super();
  this.attachShadow({mode: 'open'}).innerHTML = '<button type="button"><slot></slot></button>';
  // like SmartRecruiters: the inner <button> swallows its own clicks; a click on the slotted label goes through
  this.shadowRoot.querySelector('button').addEventListener('click', e => { if (e.target.tagName === 'BUTTON') e.stopImmediatePropagation(); }, true);
  this.addEventListener('click', e => { if (e.target !== this) window.__next = (window.__next || 0) + 1; }); } });
customElements.define('spl-dropdown-item', class extends HTMLElement { constructor() { super();
  this.attachShadow({mode: 'open'}).innerHTML = '<div role="option" class="c-spl-dropdown-item"><slot></slot></div>'; } });
customElements.define('oc-resume', class extends HTMLElement { constructor() { super();
  this.attachShadow({mode: 'open'}).innerHTML = '<spl-typography-title>Resume</spl-typography-title>' +
    '<div><label for="f">Choose a file or drop it here</label><input id="f" type="file"><span class="name">Megersa_Leliso_Resume.pdf</span></div>'; } });
</script>"""


async def browser_checks():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True)
        page = await b.new_page()
        await page.set_content(COMPONENTS + """
          <spl-dropdown-item>Poughkeepsie, NY, US</spl-dropdown-item>
          <spl-dropdown-item>Cannot find your city? Click here</spl-dropdown-item>
          <div role="option">Plain option</div>
          <div role="option" aria-label="Labelled only"></div>""")
        texts = [t.strip() for t in await page.locator("[role=option]").evaluate_all(core.OPTION_TEXTS_JS)]
        ok(sorted(texts) == sorted(["Poughkeepsie, NY, US", "Cannot find your city? Click here", "Plain option", "Labelled only"]),
           f"option text read from <slot> / innerText / aria-label: {texts}")
        ok(answers.pick_option(texts, [re.escape("Poughkeepsie")]) == "Poughkeepsie, NY, US", "City suggestion now matches the profile city")

        await page.set_content(COMPONENTS + "<h2>Your Profiles</h2><section><oc-resume></oc-resume></section>")
        fields = await core.scan(page)
        f = next((x for x in fields if x["kind"] == "file"), None)
        ok(f is not None and f["section"] == "Resume", f"file input in shadow DOM gets the “Resume” section ({f and f['section']!r})")
        ok(f is not None and resolve(f["label"], section=f["section"]).action == "upload", "…and is answered with the résumé")
        seen = await page.evaluate(core.UPLOAD_SEEN_JS, [None, "Megersa_Leliso_Resume.pdf", "Megersa_Leliso_Resume"])
        ok(seen.startswith("page shows"), f"uploaded file name found inside shadow DOM ({seen!r})")
        seen = await page.evaluate(core.UPLOAD_SEEN_JS, [None, "Other_File.pdf", "Other_File"])
        ok(not seen.startswith("page shows"), "a different file name is still not confirmed")

        await page.set_content(COMPONENTS + "<spl-button><span>Back</span></spl-button><spl-button><span>Next</span></spl-button>")
        nxt = await wizard._visible_button(page, wizard.NEXT_RX)
        ok(nxt is not None and (await nxt.inner_text()).strip() == "Next", "Next found on an <spl-button>")
        ok(nxt is not None and await nxt.evaluate("e => e.tagName") == "SPAN", "…as its slotted label, not the inner shadow <button>")
        await nxt.click()
        ok(await page.evaluate("window.__next || 0") == 1, "clicking it reaches the page's handler")

        await page.set_content("<button>Next</button>")
        nxt = await wizard._visible_button(page, wizard.NEXT_RX)
        ok(nxt is not None and await nxt.evaluate("e => e.tagName") == "BUTTON", "ordinary buttons are returned unchanged")

        await page.set_content("<h1>Jobs at Mercury</h1><p>The job you are looking for is no longer open.</p><input placeholder=Search>")
        ok(await core.hard_blockers(page) == "Posting appears closed", "Greenhouse “no longer open” page -> closed")
        await page.set_content("<p>www.coinbase.com</p><p>Performing security verification</p>")
        ok((await core.hard_blockers(page) or "").startswith("Bot-check"), "Cloudflare “Performing security verification” -> bot check")

        # ---- GPA boxes: the form decides between 4.0 and 4.0/4.0, and an old saved N/A is replaced
        p = copy.deepcopy(BASE)
        p["education"]["gpa"], p["_resume_gpa"], p["_job"] = "4.0", "4.0/4.0", {"company": "Acme", "title": "Intern", "source": ""}
        box = lambda attrs="", label="GPA": f'<form><div class="field"><label for="g">{label} *</label><input id="g" required {attrs}></div>%s</form>'
        scale = '<div class="field"><label for="s">GPA scale</label><select id="s"><option value="">Select</option><option>4.0</option><option>5.0</option></select></div>'
        rating = '<div class="field"><label for="r">Your Python skill on a scale of 1-5</label><input id="r"></div>'
        for name, html, want in (("plain text box", box() % "", "4.0/4.0"), ("number box", box('type="number" step="0.01"') % "", "4.0"),
                                 ("decimal keypad", box('inputmode="decimal"') % "", "4.0"), ("5 characters at most", box('maxlength="5"') % "", "4.0"),
                                 ("sample answer 3.50", box('placeholder="3.50"') % "", "4.0"), ("separate scale list", box() % scale, "4.0"),
                                 ("an unrelated rating scale", box() % rating, "4.0/4.0"), ("saved N/A", box('value="N/A"') % "", "4.0/4.0"),
                                 ("Workday, saved N/A", box('value="N/A"', "Overall Result (GPA)") % "", "4.0"), ("already 4.0", box('value="4.0"') % "", "4.0")):
            await page.set_content(html)
            log = []
            await core.fill_form(page, copy.deepcopy(p), log)
            got = await page.input_value("#g")
            ok(got == want, f"GPA, {name}: {got!r}")
        await b.close()


asyncio.run(browser_checks())
print("all portal-widget tests passed" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

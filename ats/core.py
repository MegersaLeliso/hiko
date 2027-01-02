"""Shared form-filling engine used by every ATS adapter.

`page` may be a Playwright Page or Frame (iCIMS and some portals put the form inside an iframe).
"""
import re
from pathlib import Path

from playwright.async_api import Page

from answers import Answer, pick_option, resolve
from browser import human_pause
from config import LIVE_CONFIRM_TIMEOUT_S

FORMSCAN_JS = (Path(__file__).parent / "formscan.js").read_text()
GPA_SCALE_RX = re.compile(r"\b(gpa|grade point average|grading)\b.{0,20}\bscale\b(?!\s*\))|\bscale\b.{0,20}\b(gpa|grade point|grading)\b|\bmax(imum)? (possible )?gpa\b", re.I)
CONFIRM_RX = re.compile(
    r"thank(s| you)[^.]{0,30}for (applying|your (application|interest))|application (has been |was )?(submitted|received)|"
    r"we('ve| have) received your application|successfully (submitted|applied)", re.I)


class Blocked(Exception):
    pass


class NeedsVisible(Blocked):
    """Only a human in a visible browser can continue (CAPTCHA, bot-check). Headless runs defer these."""


async def hard_blockers(page: Page, allow_login: bool = False) -> str | None:
    body = (await page.inner_text("body"))[:5000]
    if re.search(r"just a moment|verify you are human|checking your browser|access denied|security check\s+support id|"
                 r"performing security verification", body, re.I):
        return "Bot-check / CAPTCHA page shown"
    if not allow_login and await page.locator("input[type=password]:visible").count():
        return "Account login required"
    # visible CAPTCHAs are not a blocker any more: ats/captcha.py asks you to solve them
    if re.search(r"no longer (accepting|available|open)|position (has been )?(filled|closed)|job (is )?(closed|not found)", body, re.I):
        return "Posting appears closed"
    return None


# ------------------------------------------------------------------------- fill
async def scan(page: Page) -> list[dict]:
    fields = await page.evaluate(FORMSCAN_JS)
    if any(GPA_SCALE_RX.search(f["label"]) for f in fields):      # the scale is its own question: the GPA box takes the number only
        for f in fields:
            f["gpaScale"] = True
    return fields


async def _combobox_options(page: Page, el):
    """Options belonging to THIS combobox only (never radio/checkbox labels elsewhere on the page)."""
    for attr in ("aria-controls", "aria-owns"):
        lid = await el.get_attribute(attr)
        if lid:
            lst = page.locator(f'[id="{lid}"]')
            if await lst.count():
                for sub in ("[role=option]:visible", "[role=row]:visible:not(:has([role=columnheader]))",   # Oracle grid popups
                            "[class*='option']:visible:not(:has([class*='option']))"):
                    if await lst.locator(sub).count():
                        return lst.locator(sub)
    # react-select (Greenhouse job-boards): the open menu sits next to this input; never another widget's list
    menu = el.locator("xpath=ancestor::*[contains(@class,'select__control') or contains(@class,'select-shell') or "
                      "contains(@class,'select__container')][1]/..").locator("[class*='select__menu'] [class*='option']:visible")
    if await menu.count():
        return menu
    for sel in ("[role=listbox]:visible [role=option]:visible", "[role=option]:visible"):
        loc = page.locator(sel)
        if await loc.count():
            return loc
    # react-select style menus without ARIA roles; exclude anything that wraps a form input
    return page.locator("[class*='menu'] [class*='option']:visible:not(:has(input)):not(label)")


WD_SEARCH_JS = "e => e.getAttribute('data-automation-id') === 'searchBox' || e.getAttribute('data-uxi-widget-type') === 'selectinput'"
WD_PILLS_JS = r"""e => { let c = e; for (let i = 0; i < 4 && c; i++, c = c.parentElement) {
    const ps = c.querySelectorAll ? c.querySelectorAll("[data-automation-id='selectedItem']") : [];
    if (ps.length) return [...ps].map(p => (p.getAttribute('aria-label') || p.innerText || '').replace(/, press delete to clear value\.?$/i, '').trim()); }
    return []; }"""
WD_PILL_JS = """e => { let c = e; for (let i = 0; i < 4 && c; i++, c = c.parentElement)
    if (c.querySelector && c.querySelector("[data-automation-id='selectedItem'], [data-uxi-widget-type='selectedItem'], "
        + "[data-automation-id='multiselectInputContainer'] [role=button][aria-label], [data-uxi-widget-type='pill'], [role=listitem][data-uxi-element-id]"))
        return true; return false; }"""


async def _check(page, loc):
    """Tick a checkbox/radio. Styled controls (Workday radios) can ignore Playwright's check(): fall back to a DOM
    click, then to clicking the control's <label>; raise if it is still not ticked."""
    try:
        await loc.check(force=True, timeout=5_000)
        return
    except Exception:
        pass
    try:
        await loc.evaluate("e => e.click()")
    except Exception:
        pass
    async def _ticked():
        # the click can make the page re-render (Workday): if the element is gone, let the rescan + verify pass decide
        if not await loc.count():
            return True
        try:
            return await loc.is_checked(timeout=5_000)
        except Exception:
            return not await loc.count()
    if not await _ticked():
        lid = await loc.get_attribute("id", timeout=5_000)
        lab = page.locator(f'label[for="{lid}"]') if lid else None
        if lab is not None and await lab.count():
            await lab.first.click(force=True)
    if not await _ticked():
        raise Blocked("Could not tick an option on this form (styled radio/checkbox) — finish this application manually")


async def _clear_wd_pills(page, el):
    """Remove the selected pill(s) of a Workday multiselect (DELETE charm next to each pill)."""
    for _ in range(4):
        charm = el.locator("xpath=ancestor::*[.//*[@data-automation-id='selectedItem']][1]").locator(
            "[data-automation-id='selectedItem'] [data-automation-id='DELETE_charm']")
        if not await charm.count():
            break
        await charm.first.click(force=True)
        await page.wait_for_timeout(400)


def _load_hear_ok() -> tuple:
    try:
        import json
        from config import PROFILE_PATH
        return tuple(json.loads(PROFILE_PATH.read_text())["standard_answers"].get("how_did_you_hear_also_ok", []))
    except Exception:
        return ()


HEAR_OK = _load_hear_ok()     # user-approved neutral sources ("Career Websites", "Website"), tried before Other/Internet


def _neutral_rx(q: str) -> list:
    # approved answers match the whole option ("Website", never "Company Website"); Other/Internet/Online may lead it
    return [rf"^\s*{re.escape(q)}\s*$"] if q in HEAR_OK else [rf"^{q}\b"]


async def _is_source_picker(el) -> bool:
    """Workday 'How Did You Hear About Us?' (source) picker — the only place a neutral 'Other' is an acceptable answer."""
    try:
        return await el.evaluate("""e => { const c = e.closest("[data-automation-id^='formField']");
            return /source|hear/i.test(e.id + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (c ? c.innerText.slice(0, 80) : '')); }""")
    except Exception:
        return False


async def _is_wd_search(el) -> bool:
    """Workday multiselect 'Search' prompt (old UI data-automation-id=searchBox, new UI data-uxi-widget-type=selectinput)."""
    try:
        return await el.evaluate(WD_SEARCH_JS)
    except Exception:
        return False


MENU_PLACEHOLDER_RX = re.compile(r"^\s*(no options?( available)?|no results( found)?|loading\W*|searching\W*|type to search\W*)\s*$", re.I)


UPLOAD_SEEN_JS = """([el, name, stem]) => {
    // page text plus open shadow roots (SmartRecruiters shows the uploaded file name inside its web components)
    const parts = [document.body.innerText || ''];
    const walk = (root) => { for (const h of root.querySelectorAll('*')) if (h.shadowRoot) {
        parts.push(h.shadowRoot.textContent || ''); walk(h.shadowRoot); } };
    walk(document);
    const t = parts.join(' ').toLowerCase();
    if (t.includes(name.toLowerCase())) return 'page shows ' + name;
    if (stem.length > 6 && t.includes(stem.toLowerCase().replace(/_/g, ' '))) return 'page shows ' + stem;
    if (stem.length > 6 && t.includes(stem.toLowerCase())) return 'page shows ' + stem;
    try { if (el && el.files && el.files.length && el.files[0].name === name) return 'input only: ' + name; } catch (e) {}
    return ''; }"""


async def _verify_upload(page: Page, el, ans: Answer) -> str:
    """Confirm the site received THIS file (input.files or the file name shown on the page). Tailored résumés
    (ans.extra['strict_upload']) must be confirmed, otherwise the job stops (no silent fallback)."""
    name = Path(ans.value).name
    stem = Path(ans.value).stem
    seen = ""
    for _ in range(8):
        try:
            seen = await page.evaluate(UPLOAD_SEEN_JS, [await el.element_handle(timeout=1000) if await el.count() else None, name, stem])
        except Exception:
            try:
                seen = await page.evaluate(UPLOAD_SEEN_JS, [None, name, stem])
            except Exception:
                seen = ""
        if seen.startswith("page shows"):
            return f" (upload verified: {seen})"
        await page.wait_for_timeout(750)
    if ans.extra.get("strict_upload"):
        raise Blocked(f"Tailored résumé upload could not be confirmed (the site never showed “{name}”) — check the upload, then Retry")
    return f" (upload not confirmed: {seen or 'file name not shown'})"


# An option's visible text. Web-component dropdowns (SmartRecruiters' spl-dropdown-item) render the label through a
# <slot>, so the option's own innerText is "" while the page shows "Example City, NY, US": read the slotted nodes too.
OPTION_TEXTS_JS = r"""els => els.map(e => {
    let t = (e.innerText || '').trim();
    if (t) return t;
    const parts = [];
    for (const root of [e, e.shadowRoot].filter(Boolean))
        for (const s of root.querySelectorAll('slot'))
            for (const n of s.assignedNodes({flatten: true})) parts.push(n.innerText ?? n.textContent ?? '');
    t = parts.join(' ').replace(/\s+/g, ' ').trim();
    return t || (e.getAttribute('aria-label') || '').trim(); })"""


async def _choose_combobox(page: Page, el, ans: Answer) -> str | None:
    is_button = await el.evaluate("e => e.tagName === 'BUTTON' || (e.tagName === 'DIV' && e.getAttribute('role') === 'combobox')")
    try:
        await el.click(timeout=6_000)
    except Exception:
        # its own placeholder / value layer sits on top of the input (Paylocity "Select a state"): click through it,
        # then open from the keyboard if that still showed nothing
        try:
            await el.click(force=True, timeout=4_000)
        except Exception:
            await el.focus()
        await page.wait_for_timeout(300)
        try:
            if not await (await _combobox_options(page, el)).count():
                await el.press("ArrowDown")
        except Exception:
            pass
    await page.wait_for_timeout(400)

    async def visible_options():
        loc = await _combobox_options(page, el)
        # one round-trip for all option texts (Workday's country list has ~250 entries; the US is near the end)
        texts = [t.strip() for t in await loc.evaluate_all(OPTION_TEXTS_JS)]
        # react-select / Greenhouse menus show "No options" / "Loading..." while the real options load: not options
        return loc, [t for t in texts if not MENU_PLACEHOLDER_RX.match(t)]

    loc, opts = await visible_options()
    for _ in range(12):       # lazily loaded lists (SuccessFactors, Greenhouse async selects) open empty for a moment
        if opts:
            break
        await page.wait_for_timeout(500)
        loc, opts = await visible_options()
    if not opts and not is_button:
        # the click didn't open it (the previous dropdown still held focus): close, reopen by click, then by keyboard
        for how in ("click", "Alt+ArrowDown", "ArrowDown"):
            try:
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(250)
                if how == "click":
                    await el.click()
                else:
                    await el.focus()
                    await el.press(how)
            except Exception:
                continue
            for _ in range(4):
                await page.wait_for_timeout(400)
                loc, opts = await visible_options()
                if opts:
                    break
            if opts:
                break
    first_opts = [o.split("\n")[0] for o in opts if o][:12]   # the unfiltered list, for the blocker message
    choice = pick_option(opts, ans.value)
    if not choice and ans.query and not is_button:
        await el.fill(ans.query)
        if await _is_wd_search(el):
            await el.press("Enter")  # Workday prompts search on Enter
        for _ in range(10):  # async suggestion lists (e.g. Greenhouse location search) can take a few seconds
            await page.wait_for_timeout(500)
            loc, opts = await visible_options()
            choice = pick_option(opts, ans.value)
            if choice:
                break
    if not choice and ans.query and not is_button and not await _is_wd_search(el):
        # type-ahead lists that filter only on real keystrokes (SuccessFactors), and lists that name the country
        # differently ("USA (+1)" vs "United States"): type each search term key by key
        for q in [ans.query, *ans.extra.get("alt_queries", [])]:
            try:
                await el.fill("")
                await el.press_sequentially(q, delay=60)
            except Exception:
                break
            for _ in range(8):
                await page.wait_for_timeout(400)
                loc, opts = await visible_options()
                choice = pick_option(opts, ans.value)
                if choice:
                    break
            if choice:
                break
    for attempt in range(2):
        if choice or not (is_button and ans.query):
            break
        # long virtualized lists (Workday Country / State) only render the first rows: type to jump, like a person would.
        # The list must have keyboard focus first; on the retry, reopen it.
        if attempt:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
            await el.click()
        await page.wait_for_timeout(900)
        await page.keyboard.type(ans.query, delay=80)
        for _ in range(6):
            await page.wait_for_timeout(400)
            loc, opts = await visible_options()
            choice = pick_option(opts, ans.value)
            if choice:
                break
    if not choice and await _is_wd_search(el) and await _is_source_picker(el):
        for q in (*HEAR_OK, "Other", "Internet", "Online"):            # no honest named source: a neutral answer
            await el.fill("")
            await el.fill(q)
            await el.press("Enter")
            await page.wait_for_timeout(1200)
            loc, opts = await visible_options()
            choice = pick_option([o for o in opts if "press delete" not in o.lower()], _neutral_rx(q))
            if choice:
                break
    if not choice:
        # typing the query can filter the menu down to nothing: report the options as first opened instead
        ans.extra["seen_options"] = [o.split("\n")[0] for o in opts if o][:40] or first_opts
        await el.press("Escape")
        return None
    # click by position: option text can be multi-line (e.g. "Example College\nUnited States\nexample.edu")
    await loc.nth(opts.index(choice)).click()
    if not await _is_wd_search(el):
        return choice.split("\n")[0]
    # Workday hierarchical prompts: some options are categories ("Job Board ›") that open a sub-list. Pick an honest
    # sub-option; if the category has none, go back and try the next acceptable top-level option.
    tried, seen_sub = set(), []
    for _ in range(4):
        await page.wait_for_timeout(900)
        pills = await el.evaluate(WD_PILLS_JS)
        top = choice.split("\n")[0]
        if pick_option(pills, [re.escape(top[:40])]):
            return top                                       # a leaf option: selected
        loc2, sub = await visible_options()
        sub_only = [o for o in sub if o not in opts and "press delete" not in o.lower()]
        pick = pick_option(sub_only, ans.value) or pick_option(sub_only, [r"^other\b", r"not specified|unspecified|^none\b|^general\b",
                                                                          r"internet|online"])
        if pick:
            await loc2.nth(sub.index(pick)).click()
            await page.wait_for_timeout(600)
            return f"{top} › {pick.split(chr(10))[0]}"
        tried.add(top.lower())
        seen_sub += [f"{top} › {o}" for o in sub_only[:6]]
        if not await _is_source_picker(el):
            break
        # leave the category: search the whole list for a neutral answer instead (Workday search spans all levels)
        choice = None
        for q in (*HEAR_OK, "Other", "Internet", "Online"):
            if q.lower() in tried:
                continue
            try:
                await el.click(timeout=3_000)
            except Exception:
                await el.focus()                 # an open sub-list can cover the input
            await el.fill("")
            await el.fill(q)
            await el.press("Enter")
            await page.wait_for_timeout(1200)
            loc, opts = await visible_options()
            rest = [o for o in opts if o.split("\n")[0].lower() not in tried and "press delete" not in o.lower()]
            choice = pick_option(rest, _neutral_rx(q))
            if choice:
                break
            tried.add(q.lower())
        if not choice:
            break
        await loc.nth(opts.index(choice)).click()
    ans.extra["seen_options"] = ([o.split("\n")[0] for o in opts if "press delete" not in o.lower()][:14] + seen_sub[:6]) or first_opts
    await el.press("Escape")
    return None


async def fill_field(page: Page, f: dict, ans: Answer) -> str:
    el = page.locator(f'[data-bot-id="{f["bid"]}"]')
    kind = f["kind"]
    if ans.action == "add_items":       # a text box + "Add" button that turns each entry into a chip (UKG Skills)
        added = []
        box = el.locator("xpath=ancestor::*[.//button][2]")
        have = (await box.inner_text()) if await box.count() else ""
        for item in ans.value:
            if re.search(rf"(^|\n)\s*{re.escape(item)}\s*(×|\n|$)", have):
                continue                     # chip already there (a re-render or an earlier draft)
            try:
                await el.click(timeout=3_000)
            except Exception:
                await el.focus()
            await el.fill(item, timeout=5_000)
            add = el.locator("xpath=ancestor::*[.//button][1]").get_by_role("button", name=re.compile(r"^\s*add\s*$", re.I))
            try:
                if not (await add.count() and await add.first.is_visible()):
                    raise LookupError
                await add.first.click(timeout=4_000)
            except Exception:
                await el.press("Enter", timeout=4_000)
            await page.wait_for_timeout(500)
            added.append(item)
        f["_picked"] = True              # the box empties after each Add: the chips are the value
        if not added:
            return "kept existing chips"
        return "added " + ", ".join(f"“{x}”" for x in added)
    if ans.action == "upload":
        # already uploaded THIS file for this job and the page still shows it attached: keep it. Re-uploading makes
        # parsing portals (UKG) re-read the résumé and wipe fields filled since (Address 1 / Zip)
        ctx_obj = page.context if hasattr(page, "context") else page.page.context
        done = ctx_obj.__dict__.setdefault("_bot_uploaded", set())
        name = Path(ans.value).name
        if str(ans.value) in done:
            seen = await page.evaluate(UPLOAD_SEEN_JS, [None, name, Path(ans.value).stem])
            if seen.startswith("page shows"):
                f["_picked"] = True
                return f"kept {name} (already uploaded for this job; {seen})"
        done.add(str(ans.value))
        if not await el.is_visible():
            # hidden input behind a visible 'From Device' / 'Upload' control: use the real file chooser
            picker = page.get_by_text(f["label"], exact=True) if f["label"] else page.locator("#__none__")
            if not (await picker.count() and await picker.first.is_visible()):
                picker = page.get_by_role("button", name=re.compile(
                    r"upload (your |a )?(resume|résumé|cv)|attach (your )?(resume|cv)|choose (a )?file|select (a )?file|browse", re.I))
            if await picker.count() and await picker.first.is_visible():
                try:
                    async with page.page.expect_file_chooser(timeout=4_000) if hasattr(page, "page") else \
                            page.expect_file_chooser(timeout=4_000) as fc:
                        await picker.first.click()
                    await (await fc.value).set_files(ans.value)
                    return f"uploaded {Path(ans.value).name} (via “{f['label'][:30]}”)" + await _verify_upload(page, el, ans)
                except Blocked:
                    raise
                except Exception:
                    pass
        await el.set_input_files(ans.value)
        return f"uploaded {Path(ans.value).name}" + await _verify_upload(page, el, ans)
    if ans.action == "uncheck":            # a pre-ticked box we must not agree to (SMS opt-in)
        try:
            await el.uncheck(timeout=2_000)
        except Exception:
            if await el.is_checked():
                await el.click(timeout=2_000)
        if await el.is_checked():
            raise Blocked(f"Could not untick “{f['label'][:100]}”")
        return "unticked"
    if ans.action == "clear":              # a prefilled optional field we leave empty (phone)
        await _clear_quiet(el)
        return "cleared"
    if ans.action == "check":
        try:
            await el.check(timeout=2_000)          # real click: some sites' JS ignores programmatic checks
        except Exception:
            await _check(page, el)
        return "checked"
    if ans.action == "text" and kind == "text" and await _is_wd_search(el):
        ans = Answer("choice", [rf"^{re.escape(str(ans.value))}$", re.escape(str(ans.value))], query=str(ans.value))  # a picker, not a text box
    if ans.action == "text":
        if kind in ("checkbox", "radio", "checkbox_group", "yesno"):
            raise Blocked(f"Unexpected question format: “{f['label']}”")
        if kind == "combobox" and await _is_wd_search(el):
            ans = Answer("choice", [rf"^{re.escape(str(ans.value))}$", re.escape(str(ans.value))], query=str(ans.value))
        elif kind == "combobox" and not await el.evaluate("e => ['INPUT', 'TEXTAREA'].includes(e.tagName)"):
            # button-style dropdown (Workday "Select One" button) given a text answer: nothing can be typed into it,
            # so pick the option that matches the text (input_value() on a <button> used to crash the run)
            text = str(ans.value)
            pick = Answer("choice", [rf"^\s*{re.escape(text)}\s*$", re.escape(text)])
            got = await _choose_combobox(page, el, pick)
            if not got:
                seen = pick.extra.get("seen_options")
                raise Blocked(f"No option matching “{text[:40]}” for “{f['label'][:120]}”" + (f" (options: {', '.join(seen)})" if seen else ""))
            f["_picked"] = True
            return f"picked “{got}”"
        elif kind == "combobox":
            # free-text box with optional suggestions (e.g. Oracle address lookup): take a matching suggestion,
            # otherwise keep exactly the text we typed
            text = str(ans.value)
            must = ans.extra.get("suggest_must") or []
            alts = [f"{text} {m}" for m in must]
            pref = (rf"{re.escape(text)}.*\b({'|'.join(re.escape(m) for m in must)})\b" if must else re.escape(text))
            got = await _choose_combobox(page, el, Answer("choice", [pref], query=text, extra={"alt_queries": alts} if alts else {}))
            if got:
                return f"picked “{got}”"
            if (await el.input_value()).strip() != text:
                await el.fill(text)
            await el.press("Tab")
            if (await el.input_value()).strip() != text:
                raise Blocked(f"“{f['label']}” would not keep the typed text (it only accepts a listed suggestion)")
            await page.wait_for_timeout(1500)
            if (await el.input_value()).strip() != text or await el.get_attribute("aria-invalid") == "true":
                raise Blocked(f"“{f['label']}” dropped the typed “{text[:40]}” (it only accepts a listed suggestion)")
            f["_picked"] = True
            return f"typed “{text[:60]}” (no suggestion matched)"
        elif kind == "select":
            ans = Answer("choice", [rf"^{re.escape(str(ans.value))}$", re.escape(str(ans.value))])
        else:
            if await el.evaluate("e => e.getRootNode() !== document"):
                # inside a web component (ADP sdf-input, SmartRecruiters): only real keystrokes update its state
                await el.click()
                await el.fill("")
                await el.press_sequentially(str(ans.value), delay=25)
                await el.press("Tab")
                return f"typed “{str(ans.value)[:60]}”"
            await el.fill(str(ans.value))
            # frameworks that validate on keyboard / blur events (SmartRecruiters, ADP, Paycom) ignore a bare fill()
            await el.evaluate("""e => { for (const t of ['input', 'change']) e.dispatchEvent(new Event(t, {bubbles: true}));
                                        e.dispatchEvent(new FocusEvent('blur', {bubbles: true})); }""")
            if (await el.input_value()) != str(ans.value):
                await el.fill("")
                await el.press_sequentially(str(ans.value), delay=25)
            nf = ans.extra.get("numeric_fallback")
            rejected = False
            if nf and (await el.input_value()).strip() == str(ans.value):
                # the text stuck, but the portal may flag it after blur ("Invalid number." on SuccessFactors)
                await el.press("Tab")
                await page.wait_for_timeout(600)
                rejected = await el.evaluate("""e => { if (e.getAttribute('aria-invalid') === 'true') return true;
                    let c = e; for (let i = 0; i < 4 && c; i++, c = c.parentElement)
                        if (/invalid number|must be (a )?(valid )?number|numbers? only|numeric value|enter a number/i.test(c.innerText || '')) return true;
                    return false; }""")
            if nf and (rejected or (await el.input_value()).strip() != str(ans.value)):
                await el.fill("")
                await el.press_sequentially(str(nf), delay=25)
                await el.press("Tab")
                return f"typed “{nf}” (box only accepts numbers)"
            return f"typed “{str(ans.value)[:60]}”"
    if ans.action == "choice":
        if kind == "select" and not f["options"] and "tomselected" in (await el.get_attribute("class") or ""):
            # Tom Select (careers.withwaymo.com): hidden <select> whose options load only after typing into its
            # visible ".ts-control input"; pick from ".ts-dropdown .option"
            sid = await el.get_attribute("id") or ""
            box = page.locator(f'[id="{sid}-ts-control"]')
            wrap = box.locator("xpath=ancestor::div[contains(@class,'ts-wrapper')][1]")
            try:
                await box.click(timeout=4_000)
            except Exception:
                await box.focus()        # a cookie banner / sticky header can sit on top of the control
            seen = []
            for q in [ans.query or "", *ans.extra.get("alt_queries", [])]:
                if not q:
                    continue
                await box.fill("")
                await box.press_sequentially(q, delay=80)
                for _ in range(10):
                    await page.wait_for_timeout(500)
                    opts = page.locator(".ts-dropdown:visible .option, .selectize-dropdown:visible .option")   # may sit on <body>
                    seen = [t.strip() for t in await opts.all_inner_texts()]
                    choice = pick_option(seen, ans.value)
                    if choice:
                        await opts.nth(seen.index(choice)).click()
                        return f"picked “{choice}”"
            raise Blocked(f"No matching option for “{f['label']}” (options: {', '.join(seen[:8])})")
        if kind == "select":
            opt = pick_option(f["options"], ans.value)
            if not opt:
                raise Blocked(f"No matching option for “{f['label']}” (options: {', '.join(f['options'][:8])})")
            await el.select_option(label=opt)
            return f"selected “{opt}”"
        if kind == "checkbox_group" and ans.extra.get("multi"):
            hits = [o for o in f["options"] if pick_option([o], ans.value)]
            if ans.extra.get("max"):       # keep the best-ranked matches (preference order), at most `max`
                rank = lambda o: next(i for i, rx in enumerate(ans.value) if re.search(rx, o, re.I))
                hits = sorted(hits, key=rank)[: ans.extra["max"]]
            if not hits:
                raise Blocked(f"No matching option for “{f['label']}” (options: {', '.join(f['options'][:8])})")
            for o in hits:
                await _check(page, page.locator(f'[data-bot-id="{f["optionBids"][f["options"].index(o)]}"]'))
            return "checked " + ", ".join(f"“{o}”" for o in hits)
        if kind in ("radio", "checkbox_group", "yesno"):
            opt = pick_option(f["options"], ans.value)
            if not opt:
                raise Blocked(f"No matching option for “{f['label']}” (options: {', '.join(f['options'][:8])})")
            target = page.locator(f'[data-bot-id="{f["optionBids"][f["options"].index(opt)]}"]')
            if kind == "yesno":
                # toggle pills (Oracle cx-select-pills): clicking a selected pill deselects it
                if await target.get_attribute("aria-checked") == "true" or await target.get_attribute("aria-pressed") == "true" or \
                        re.search(r"selected|active|checked", await target.get_attribute("class") or "", re.I):
                    return f"already selected “{opt}”"
                await target.click()
            else:
                await _check(page, target)
            return f"chose “{opt}”"
        if kind == "combobox":
            wd = await _is_wd_search(el)
            if wd and await el.evaluate(WD_PILL_JS):
                pills = await el.evaluate(WD_PILLS_JS)
                if not pills or pick_option(pills, ans.value):
                    f["_picked"] = True
                    return "already selected" + (f" “{pills[0]}”" if pills else "")
                await _clear_wd_pills(page, el)       # a different choice from an earlier draft: replace it
            got = await _choose_combobox(page, el, ans)
            if got and wd:
                f["_picked"] = True
            if not got and not f.get("required"):
                try:
                    await el.fill("")
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
                f["_picked"] = True
                return "left blank (optional; no matching option)"
            if not got:
                seen = ans.extra.get("seen_options")
                raise Blocked(f"No matching option for “{f['label']}”" + (f" (options: {', '.join(seen)})" if seen else " (no options listed)"))
            return f"picked “{got}”"
        if kind == "text" and await _is_wd_search(el):
            # Workday multiselect search (e.g. Country Phone Code): already has a pill -> leave it
            if await el.evaluate(WD_PILL_JS):
                pills = await el.evaluate(WD_PILLS_JS)
                if not pills or pick_option(pills, ans.value):
                    f["_picked"] = True
                    return "already selected" + (f" “{pills[0]}”" if pills else "")
                await _clear_wd_pills(page, el)       # a different choice from an earlier draft: replace it
            got = await _choose_combobox(page, el, ans)
            if not got:
                seen = ans.extra.get("seen_options")
                raise Blocked(f"No matching option for “{f['label']}”" + (f" (options: {', '.join(seen)})" if seen else " (no options listed)"))
            f["_picked"] = True
            return f"picked “{got}”"
        if kind in ("text", "textarea"):
            raise Blocked(f"Expected a choice but found a text box: “{f['label']}”")
    raise Blocked(f"Don't know how to fill “{f['label']}” ({kind})")


async def _ukg_clean_parsed_experience(page, log) -> None:
    """UKG parses the uploaded résumé into Work Experience entries. Remove entries it created without a job title
    (a project mis-read as a job) and clear end dates it set to the current month for 'Present' jobs
    (UKG: 'Leave this blank if you currently work here')."""
    if not re.search(r"ukg\.net|ultipro\.com", page.url):
        return
    from datetime import date
    await page.wait_for_timeout(1500)                    # parsing finishes after the upload
    fields = await scan(page)
    titles = [f for f in fields if f["label"] == "Job Title"]
    for i in reversed([i for i, f in enumerate(titles) if not (f.get("value") or "").strip()]):
        btn = page.get_by_role("button", name=f"Delete Work Experience {i + 1}", exact=True)
        if not await btn.count():
            continue
        await btn.first.click()
        await page.wait_for_timeout(800)
        ok = page.get_by_role("button", name=re.compile(r"^\s*(delete|yes|confirm|ok|remove)\s*$", re.I))
        for j in range(await ok.count()):
            if await ok.nth(j).is_visible():
                await ok.nth(j).click()
                break
        await page.wait_for_timeout(800)
        log.append(f"fill  UKG: removed parsed Work Experience {i + 1} (no job title — a project, not a job)")
    fields = await scan(page)
    mon, yr = date.today().strftime("%b"), str(date.today().year)
    tm = [f for f in fields if f["label"] == "To month"]
    ty = [f for f in fields if f["label"] == "To year"]
    for m, y in zip(tm, ty):
        if (m.get("value") or "").startswith(mon) and (y.get("value") or "").strip() == yr:
            await page.locator(f'[data-bot-id="{m["bid"]}"]').select_option(index=0)
            await page.locator(f'[data-bot-id="{y["bid"]}"]').fill("")
            log.append(f"fill  UKG: cleared parsed end date {mon} {yr} (job is current)")


async def _clear_quiet(loc):
    try:
        await loc.fill("", timeout=3000)
    except Exception:
        pass


def _addr_mismatch(label: str, value: str, profile: dict) -> bool:
    """A prefilled home-address field that contradicts the profile (e.g. an earlier wrong lookup saved to the portal)."""
    ad = (profile.get("personal") or {}).get("address") or {}
    v, L = (value or "").strip().lower(), label.lower()
    if not v:
        return False
    if re.search(r"\b(zip|postal)", L) and ad.get("zip"):
        return not v.startswith(ad["zip"][:5])
    if re.search(r"^(home )?city$|^town", L) and ad.get("city"):
        return ad["city"].lower() not in v
    if re.search(r"^(home )?(state|province|state/province)$", L) and ad.get("state"):
        return v not in (ad["state"].lower(), (ad.get("state_full") or "").lower()) and ad["state"].lower() not in v.split()
    if re.search(r"^county$", L) and ad.get("county"):
        return ad["county"].lower().replace(" county", "") not in v
    return False


def _note_question(profile: dict, ans: Answer) -> None:
    """Keep a blocked question (exact text and options) for the dashboard's answer views: visa_queue.py or question_queue.py."""
    if ask := ans.extra.get("ask"):
        profile.setdefault("_job", {}).setdefault("asked_questions" if ask.get("queue") == "question" else "asked", []).append(ask)


async def _fill(page: Page, profile: dict, f: dict, ans: Answer) -> str:
    """fill_field; if YOUR own answer isn't an option of the form (a drop-down shows its options only once
    opened), the question goes back to you with the real options, whether or not the form requires it."""
    if not ans.extra.get("own") or (ans.extra["ask"].get("queue") == "question" and ans.action != "choice"):
        return await fill_field(page, f, ans)
    try:
        what = await fill_field(page, f, ans)
        if not what.startswith("left blank"):
            return what
    except Blocked:
        pass
    ask = ans.extra["ask"]
    options = list(ans.extra.get("seen_options") or ask["options"])
    _note_question(profile, Answer("block", extra={"ask": {**ask, "options": options}}))
    raise Blocked(f"{ask['what']} question — your saved answer “{ans.extra['own']}” is not one of the options; needs your answer: "
                  f"“{ask['label']}”" + (f" (options: {', '.join(options[:8])})" if options else ""))


async def fill_form(page: Page, profile: dict, log: list, allow_empty: bool = False) -> None:
    fields = await scan(page)
    if not fields:
        if allow_empty:
            return
        raise Blocked("No application form fields found on page")
    plan, blockers = [], []
    for f in fields:
        ans = resolve(f, profile)
        if ans.action == "block" and f.get("value") and f["kind"] in ("text", "textarea", "combobox") and \
                not ans.extra.get("guard"):      # a saved draft / prefilled work-authorization answer is never accepted
            log.append(f"keep  [{f['kind']}] {f['label'][:70]} = {f['value'][:40]} (already filled; no rule)")
            continue
        if ans.action == "block":
            _note_question(profile, ans)
            blockers.append(ans.value)
        elif ans.action != "skip":
            plan.append((f, ans))
        else:
            log.append(f"skip  [{f['kind']}] {f['label'][:70]} ({ans.value})")
    if blockers:
        raise Blocked(" | ".join(dict.fromkeys(blockers)))  # stop before touching anything
    if not any(a.action == "upload" for _, a in plan):
        if any(f["kind"] == "file" and f["required"] for f in fields):
            raise Blocked("Required file upload not recognised as resume")

    # "Still a student?" checkboxes go first: ticking one can remove the education end-date fields (Ashby)
    still = lambda fa: fa[0]["kind"] == "checkbox" and re.search(r"still (a )?student|currently (a )?student|in progress", fa[0]["label"], re.I)
    plan.sort(key=lambda fa: 0 if still(fa) else 1)
    addr_bad = any(_addr_mismatch(f["label"], f.get("value") or "", profile) for f in fields)
    chosen = {}  # bid -> (label, option we picked); re-verified before Submit
    gone = set()  # labels whose element vanished: answer removed them, or the form re-rendered (UKG after résumé upload)
    for f, ans in plan:
        loc = page.locator(f'[data-bot-id="{f["bid"]}"]')
        if not await loc.count() or (f["kind"] in ("select", "text", "textarea", "combobox") and
                                     (not await loc.is_visible() or not await loc.is_enabled())):
            log.append(f"gone  [{f['kind']}] {f['label'][:70]} (removed by an earlier answer)")
            gone.add(f["label"])
            continue
        if f.get("value") and ans.action not in ("upload", "uncheck", "clear") and f["kind"] not in ("select", "radio", "checkbox_group", "yesno"):
            live = f["value"]
            if f["kind"] in ("text", "combobox"):
                try:     # a combobox can be a <div>/<button> (role=combobox), which has no input value
                    live = await loc.input_value(timeout=2000)
                except Exception:
                    pass
            if addr_bad and re.search(r"address( line)? ?1|street", f["label"], re.I) and ans.action == "text":
                log.append(f"fix   [{f['kind']}] {f['label'][:70]}: prefilled address “{live[:40]}” is in the wrong city/ZIP; re-entering it")
                await _clear_quiet(loc)
            elif ans.action == "text" and ans.extra.get("override_prefill") and live.strip() != str(ans.value):
                log.append(f"fix   [{f['kind']}] {f['label'][:70]}: prefilled “{live[:40]}” is wrong ({ans.note}); re-entering it")
                await _clear_quiet(loc)
            elif ans.action == "choice" and ans.extra.get("override_prefill") and not pick_option([live], ans.value):
                log.append(f"fix   [{f['kind']}] {f['label'][:70]}: saved draft answer “{live[:40]}” is wrong; re-picking it")
            elif _addr_mismatch(f["label"], live, profile):
                log.append(f"fix   [{f['kind']}] {f['label'][:70]}: prefilled “{live[:40]}” contradicts your profile; re-entering it")
                await _clear_quiet(loc)
            else:
                log.append(f"keep  [{f['kind']}] {f['label'][:70]} = {live[:40]}")
                continue
        try:
            what = await _fill(page, profile, f, ans)
        except Blocked:
            raise
        except Exception as e:
            if f["required"]:
                raise Blocked(f"Could not fill required field “{f['label']}” ({type(e).__name__})")
            log.append(f"FAIL  [{f['kind']}] {f['label'][:70]}: {type(e).__name__}")
            continue
        log.append(f"fill  [{f['kind']}] {f['label'][:70]} -> {what}{' (' + ans.note + ')' if ans.note else ''}")
        m = re.search(r"“(.*)”", what or "", re.S)
        if m and f["kind"] in ("radio", "select"):
            chosen[f["bid"]] = (f["label"], m.group(1))
        await human_pause()

    await _ukg_clean_parsed_experience(page, log)
    # Forms can reveal new conditional questions after answers; resolve those too. Questions that "vanished" but are
    # back (empty) were re-rendered, not removed: fill them now. Up to 3 passes while new empty questions keep appearing.
    seen = {f["label"] for f in fields}
    was_optional = {f["label"] for f in fields if not f["required"]}
    done = set()
    for _ in range(3):
        await page.wait_for_timeout(800)
        again = await scan(page)
        new = [f for f in again if f["label"] not in done and (
               f["label"] not in seen
               or (f["required"] and f["label"] in was_optional and not f["value"])     # turned required (consent box)
               or (f["label"] in gone and not f["value"]))]                           # re-rendered, still empty
        if not new:
            break
        for f in new:
            done.add(f["label"])
            if f.get("value") and f["kind"] in ("text", "textarea", "combobox"):
                pre = resolve(f, profile)
                if pre.extra.get("guard"):
                    _note_question(profile, pre)
                    raise Blocked(pre.value)
                if pre.extra.get("own"):       # your own answer replaces whatever the portal prefilled
                    await _clear_quiet(page.locator(f'[data-bot-id="{f["bid"]}"]'))
                    plan.append((f, pre))
                    log.append(f"fill  [{f['kind']}] {f['label'][:70]} -> {await _fill(page, profile, f, pre)} ({pre.note})")
                    continue
                if pre.action == "clear":      # optional phone number prefilled by the portal
                    log.append(f"fill  [{f['kind']}] {f['label'][:70]} -> {await fill_field(page, f, Answer('clear'))} (optional phone)")
                    continue
                if _addr_mismatch(f["label"], f["value"], profile):
                    raise Blocked(f"“{f['label']}” still shows “{f['value'][:40]}”, which contradicts your profile address — not submitting")
                log.append(f"keep  [{f['kind']}] {f['label'][:70]} = {f['value'][:40]}")
                continue
            ans = resolve(f, profile)
            if ans.action == "block":
                _note_question(profile, ans)
                raise Blocked(ans.value)
            if ans.action != "skip":
                plan.append((f, ans))
                tag = "re-rendered" if f["label"] in gone else "conditional"
                log.append(f"fill  [{f['kind']}] {f['label'][:70]} -> {await _fill(page, profile, f, ans)} ({tag}{'; ' + ans.note if ans.extra.get('own') else ''})")

    # an optional phone number we cleared can come back when the portal re-parses the résumé (UKG): clear it again
    for f in await scan(page):
        if f.get("value") and f["kind"] == "text" and not f["required"] and resolve(f, profile).action == "clear":
            log.append(f"fill  [text] {f['label'][:70]} -> {await fill_field(page, f, Answer('clear'))} (optional phone refilled by the portal)")

    # verify required fields are non-empty
    final = await scan(page)
    picked = {f["label"] for f, _ in plan if f.get("_picked")}   # Workday search boxes show the choice as a pill, not a value
    missing = [f["label"] for f in final if f["required"] and not f["value"] and f["kind"] != "combobox" and f["label"] not in picked
               and re.search(r"[a-z]", f["label"], re.I) and not re.match(r"\s*\*?\s*indicates (a )?required", f["label"], re.I)]  # legends
    if missing:   # a tick that didn't register (seen on Workday self-ID in live runs): answer those once more
        # text too: UKG re-parses an uploaded résumé a few seconds later and blanks Address 1 / Zip after we filled them
        retry = [f for f in final if f["label"] in missing and f["kind"] in ("checkbox_group", "radio", "checkbox", "text", "textarea")]
        for f in retry:
            ans = resolve(f, profile)
            if ans.action not in ("skip", "block"):
                await page.wait_for_timeout(600)
                log.append(f"fill  [{f['kind']}] {f['label'][:70]} -> {await _fill(page, profile, f, ans)} (retry: was still empty{'; ' + ans.note if ans.extra.get('own') else ''})")
        if retry:
            await page.wait_for_timeout(800)
            final = await scan(page)
            missing = [f["label"] for f in final if f["required"] and not f["value"] and f["label"] in missing]
    if missing:
        raise Blocked("Required field(s) still empty after fill: " + "; ".join(f"“{m}”" for m in missing[:5]))
    # comboboxes are skipped above (Workday shows a pick as a pill), but an empty required Oracle combobox is a real gap
    if "oraclecloud" in page.url:
        empty_cb = [f["label"] for f in final if f["kind"] == "combobox" and f["required"] and not f["value"] and f["label"] not in picked]
        if empty_cb:
            raise Blocked("Required field(s) still empty after fill: " + "; ".join(f"“{m}”" for m in empty_cb[:5]))
    wrong = [f for f in final if _addr_mismatch(f["label"], f.get("value") or "", profile)]
    if wrong:   # e.g. the address lookup filled a neighboring ZIP code: pick the profile value once
        for f in wrong:
            ans = resolve(f, profile)
            if ans.action in ("text", "choice"):
                loc = page.locator(f'[data-bot-id="{f["bid"]}"]')
                if f["kind"] in ("text", "combobox"):
                    await _clear_quiet(loc)
                try:
                    log.append(f"fix   [{f['kind']}] {f['label'][:70]}: “{f['value'][:30]}” contradicts your profile -> {await fill_field(page, f, ans)}")
                except Blocked as e:
                    log.append(f"fix   [{f['kind']}] {f['label'][:70]}: could not correct ({e})")
        await page.wait_for_timeout(1200)
        final = await scan(page)
    bad_addr = [f"“{f['label']}” = “{f['value']}”" for f in final if _addr_mismatch(f["label"], f.get("value") or "", profile)]
    if bad_addr:
        raise Blocked("Address field(s) contradict your profile after fill: " + "; ".join(bad_addr[:4]) + " — not submitting")
    # the portal's own validation messages ("The ZIP Code field is required.", red aria-invalid boxes)
    errs = [] if not re.search(r"oraclecloud|successfactors|sapsf", page.url) else await page.evaluate("""() => {
        const vis = (e) => { const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
                             return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
        const out = new Set();
        document.querySelectorAll('input[aria-invalid=true], select[aria-invalid=true], textarea[aria-invalid=true]').forEach((e) => {
            if (vis(e)) out.add((e.labels && e.labels[0] && e.labels[0].innerText.trim()) || e.name || e.id || 'field'); });
        document.querySelectorAll('[id$=-error], [role=alert], .input-row__error, [class*=error-message i], [class*=errorMessage i]').forEach((e) => {
            const t = (e.innerText || '').trim();
            if (t && vis(e) && /required|invalid|please (enter|select)|must be/i.test(t) && t.length < 200) out.add(t); });
        return [...out].slice(0, 6); }""")
    if errs:
        raise Blocked("The form still shows validation errors after fill: " + "; ".join(f"“{e[:80]}”" for e in errs))
    # an answer we chose must not have been changed by a later click (e.g. a stray dropdown option)
    now = {f["bid"]: f["value"] for f in final}
    changed = [f"“{lab}” is “{now[b]}” (expected “{want}”)" for b, (lab, want) in chosen.items()
               if b in now and now[b] and now[b].strip() != want.strip()]
    if changed:
        raise Blocked("Answer changed after filling — not submitting: " + "; ".join(changed[:3]))


async def confirm_submission(page: Page, log: list, company: str = "") -> str:
    import time
    submitted_at, code_tried = time.time() - 30, False
    for _ in range(LIVE_CONFIRM_TIMEOUT_S * 2):
        await page.wait_for_timeout(500)
        try:
            body = await page.inner_text("body")
        except Exception:
            continue
        if CONFIRM_RX.search(body) or re.search(r"confirmation|thank", page.url, re.I):
            log.append("confirmation detected")
            return "APPLIED"
        if re.search(r"(security|verification) code", body, re.I):
            from ats import email_verify   # local import: email_verify imports core
            top = getattr(page, "page", page)
            if not code_tried and await email_verify.code_inputs(page):
                code_tried = True
                try:
                    code = await email_verify.fetch(top.context, submitted_at, company, top.url, "code", log)
                    email_verify._save_used(code)                  # never type this code again (same-company jobs share a thread)
                    await email_verify.enter_code(page, code, log)   # clicks Submit again
                    continue                                        # keep waiting for the confirmation
                except Blocked as e:
                    log.append(f"Submitted form asks for an emailed security code — {e} (do NOT resubmit)")
                    return "NEEDS_YOU"
            if code_tried:
                continue        # code entered: give the page time to confirm (falls through to 'No confirmation')
            log.append("Submitted form asks for an emailed security code — finish it manually (do NOT resubmit)")
            return "NEEDS_YOU"
        from ats.captcha import assist  # local import: captcha imports core
        top = getattr(page, "page", page)  # Frame -> its Page (captcha frames are searched page-wide)
        try:
            if await assist(top, log, where="after Submit"):
                continue  # solved -> keep waiting for the confirmation page
        except Blocked:
            log.append("CAPTCHA after Submit — application NOT confirmed (check manually, do NOT blindly resubmit)")
            return "NEEDS_YOU"
    errs = await page.locator("[aria-invalid=true]:visible, .error:visible, [class*='error']:visible").all_inner_texts()
    errs = [e.strip() for e in errs if e.strip()][:3]
    log.append("No confirmation after Submit — check manually before resubmitting" + (f" (page errors: {errs})" if errs else ""))
    return "NEEDS_YOU"

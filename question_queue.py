"""Your own answers to required questions no rule covers (Needs Me -> Questions), including consent checkboxes.

When a form stops on such a question, the exact text, field kind and options are recorded here. You answer it on the dashboard
and the applier uses the answer when it tries the job again. An answer belongs to that job, unless you choose to reuse it: then
it is used wherever the same question (same text, same kind of field, same options) comes up.

Work-authorization, visa, citizenship and export-control questions never enter this queue (visa_queue.py has those), and
answers stored here are never consulted for them.
"""
import json
import re

import db
from visa_queue import _CUT_LABEL

BOX, CHOICE, MULTI, TEXT = "box", "choice", "multi", "text"
_FAMILY = {"checkbox": BOX, "select": CHOICE, "radio": CHOICE, "combobox": CHOICE, "yesno": CHOICE, "checkbox_group": MULTI,
           "text": TEXT, "textarea": TEXT}
YES, NO = "Yes", "No"           # stored answer of a single checkbox: tick it / leave it unticked
MAX_ANSWER = 4000

# a blocker raised by answers.py that one answer from you can settle
_ASKABLE = re.compile(r"^(Required question not covered by profile|Required GPA field|No approved option for|Salary choice question|"
                      r"Marketing opt-in question|Form requires opting in to marketing|Ambiguous start-date field|Required middle name|"
                      r"Question about your family's government employment|Required follow-up to)\b")
# the same questions in a Needs Me reason from before they were recorded (only wordings that hold the full question text)
_OLD = re.compile(r"(?:^|(?<= \| ))(?:Required question not covered by profile|Required GPA field[^:“|]*|Ambiguous start-date field|"
                  r"Required middle name \(not in profile\)): “(?P<label>.*?)”(?P<note> — .*?)?(?= \| |$)", re.S)
_MISMATCH = re.compile(r"(?:^|(?<= \| ))Required question — your saved answer “.*?” is not one of the options; needs your answer: "
                       r"“(?P<label>.*?)”(?: \(options: .*?\))?(?= \| |$)", re.S)

_RESTRICTED = re.compile(
    r"\bvisas?\b|sponsor|immigra|citizen|nationality|national of|green card|permanent resident|lawful(ly)? (present|admitted)|asylum|asylee|refugee|"
    r"practical training|\bcpt\b|(?-i:\bOPT\b)(?![- ]?(out\b|in\b(?! the)))|\bopt (extension|status)|\bstem opt\b|\bf-?1\b|\bj-?1\b|\bh-?1b\b|\bead\b|"
    r"\bi-?9\b|e-?verify|\bu\.?s\.? person|export[- ]?(control|licen|administration|compliance|regulation|restrict)|\bitar\b|(?-i:\bEAR\b)|"
    r"(work|employment)[- ](authori[sz]|permit|eligib)|authori[sz]ation (to work|for employment)|"
    r"(authori[sz]ed|eligible|eligibility|entitled|permitted|allowed|legally able|right|authority) (to|for) (\w+ )?(live and )?(work|be employed|employment)|"
    r"(legally|lawfully) (live and )?(work|employ|authori|accept|remain|reside)|country of (birth|origin)|"
    r"\b(legal|residency|residence|resident|work) status\b|\b(u\.?s\.?|united states|american|dual|foreign) nationals?\b|protected individual|"
    r"green[- ]card|work(ing)? papers|\bpetition|\b(e-3|o-1|l-1|h-4)\b|international student|paperwork\b.*\bwork\b|work for any\b.*\bemployer|"
    r"(remain|stay) in the (u\.?s|united states|country)|accept employment in|\biran\b.*\b(north korea|syria|cuba)|\bcuba\b.*\biran\b", re.I)
_SECRET = re.compile(r"social security|\bssn\b|password|passport (no|num)|bank account|routing number|credit card|driver'?s licen[cs]e (no|num)", re.I)
# only means something next to another question, or on its own form: never reused elsewhere
_NO_REUSE = re.compile(r"\b(above|below|previous (question|answer|response))\b|^\W*if (yes|no|so|not|other|applicable|you)\b|"
                       r"^(please )?(specify|explain|describe|elaborate|details?|response|answer|reviewed|other|comments?|(start|end) date|date granted|"
                       r"additional information)\b\W*$", re.I)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')).strip()


def question_key(label: str) -> str:
    """Same question, ignoring only case, spacing, quote style and marks at the ends."""
    return _norm(label).strip(" *:.").lower()


def option_key(options: list[str] | None) -> str:
    """The option set, in any order. "" = the options are unknown (a drop-down that hasn't been opened) or there are none."""
    return json.dumps(sorted({_norm(o).lower() for o in options or [] if _norm(o)}), ensure_ascii=False) if options else ""


def family(kind: str | None) -> str:
    return _FAMILY.get(kind or "", "")


def restricted(label: str, options: list[str] | None = None) -> str | None:
    """Why this question may never be answered from this queue, or None."""
    from answers import _OPT_EXTENSION, _PERMANENT, _AUTH_WORD, _PRIOR_CPT_OPT, _RIGHT_TO_WORK, _SPONSORSHIP, claims_unrestricted_work_auth, is_sms_question
    text = _norm(label)
    if _RESTRICTED.search(text) or any(re.search(rx, text, re.I) for rx in (_RIGHT_TO_WORK, _SPONSORSHIP, _OPT_EXTENSION, _PRIOR_CPT_OPT)) \
            or (re.search(_PERMANENT, text, re.I) and re.search(_AUTH_WORD, text, re.I) and re.search(r"\bwork|employ", text, re.I)) \
            or any(claims_unrestricted_work_auth(o) or _RESTRICTED.search(_norm(o)) for o in options or []):
        return "Work-authorization, visa, citizenship and export-control questions are never answered from here."
    if _SECRET.search(text):
        return "Hiko doesn't store ID numbers or passwords. Fill this one in yourself."
    if is_sms_question(text.lower()):
        return "Text-message consent follows your SMS setting in the profile."
    return None


def reuse_refused(label: str, kind: str, options: list[str] | None = None) -> str | None:
    """Why an answer can't be reused on other jobs, or None."""
    if not family(kind):
        return "Hiko hasn't seen this field's type yet, so the answer stays with this job."
    if len(_norm(label)) >= 290:             # formscan.js cuts long labels: two different texts could look the same
        return "The text is too long to be sure another form says the same, so the answer stays with this job."
    if _NO_REUSE.search(_norm(label)) or len(question_key(label).split()) < 2:
        return "This wording depends on its form, so the answer stays with this job."
    return None


# ------------------------------------------------------------------ on a form (called by answers.resolve; no database access)
def _valid(answer: str, fam: str, options: list[str]) -> bool:
    if fam == BOX:
        return answer in (YES, NO)
    if fam in (CHOICE, MULTI) and options:
        have = {_norm(o).lower() for o in options}
        return all(_norm(a).lower() in have for a in (answer.split("\n") if fam == MULTI else [answer]))
    return True


def _find(saved: dict, label: str, kind: str, options: list[str]) -> tuple[str, str] | None:
    """(answer, where it comes from) for this field: this job's answer first, else a reusable one for the same question."""
    key, fam = question_key(label), family(kind)
    mine = (saved.get("job") or {}).get(key)
    if mine:
        return mine, "your saved answer for this job"
    if reuse_refused(label, kind, options):
        return None
    opts = option_key(options) if fam in (CHOICE, MULTI) else ""
    reuse = saved.get("reuse") or {}
    hit = reuse.get((key, fam, opts))
    if hit is None and opts:                 # saved before the options were known: only if it is one of them
        hit = reuse.get((key, fam, ""))
        hit = hit if hit and _valid(hit, fam, options) else None
    return (hit, "your saved answer, reused") if hit else None


def _exact(option: str) -> str:
    return r"^\s*" + r"\s+".join(re.escape(w) for w in option.split()) + r"\s*$"


def answer(f: dict, p: dict):
    """The answer YOU saved for this field as an answers.Answer (a block when it can't be used), or None if there is none."""
    from answers import Answer, claims_unrestricted_work_auth
    label, kind, options = (f.get("label") or "").strip(), f.get("kind") or "", list(f.get("options") or [])
    fam = family(kind)
    if not label or not fam or restricted(label, options):
        return None
    found = _find((p.get("_job") or {}).get("saved_answers") or {}, label, kind, options)
    if not found or claims_unrestricted_work_auth(found[0]):
        return None
    mine, note = found
    extra = {"override_prefill": True, "own": mine, "ask": ask(f)}
    if fam == BOX:
        if mine == YES:
            return Answer("check", True, note=note, extra=extra)
        why = "you chose to leave this box unticked" if mine == NO else f"your saved answer “{mine[:60]}” doesn't fit a checkbox"
        return Answer("block", f"Required question not covered by profile: “{label}” — {why}", extra={"ask": ask(f)})
    if not _valid(mine, fam, options):
        opts = f" (options: {', '.join(options[:8])})"
        return Answer("block", f"Required question — your saved answer “{mine[:60]}” is not one of the options; needs your answer: “{label}”{opts}",
                      extra={"ask": ask(f)})
    if fam == TEXT:
        return Answer("text", mine, note=note, extra=extra)
    if fam == MULTI:
        return Answer("choice", [_exact(a) for a in mine.split("\n")], note=note, extra={**extra, "multi": True})
    return Answer("choice", [_exact(mine)], query=mine if len(mine) <= 40 else "", note=note, extra=extra)


def ask(f: dict) -> dict:
    """What to record about a question the form asked."""
    return {"queue": "question", "what": "Required", "label": (f.get("label") or "").strip(), "kind": f.get("kind") or "",
            "options": list(f.get("options") or []), "section": (f.get("section") or "")[:120]}


def settle(f: dict, p: dict, ans):
    """Last step of answers.resolve: a question that would go to Needs Me gets your saved answer, or is noted for the dashboard.
    Guarded questions (work authorization, start date / hours outside a U.S. summer internship) are returned untouched."""
    if ans.action != "block" or ans.extra or f.get("kind") == "file" or not _ASKABLE.search(str(ans.value)) \
            or not family(f.get("kind")) or not (f.get("label") or "").strip() or restricted(f["label"], f.get("options")):
        return ans
    mine = answer(f, p)
    if mine is not None:
        return mine
    ans.extra["ask"] = ask(f)
    return ans


# ------------------------------------------------------------------ storage
def record(job_id: int, asked: list[dict] | None):
    """The questions this attempt stopped on. Answers you gave are kept; unanswered questions it no longer asks are dropped."""
    rows = {}
    for q in asked or []:
        if not restricted(q["label"], q["options"]):
            old = rows.get(question_key(q["label"]))         # the same text twice on one form: show both places
            where = dict.fromkeys(s for s in ((old or {}).get("section"), q.get("section")) if s)
            rows[question_key(q["label"])] = {**q, "section": "; ".join(where)}
    with db.connect() as c:
        for r in c.execute("SELECT qkey FROM question_answers WHERE job_id=? AND answer IS NULL", (job_id,)).fetchall():
            if r["qkey"] not in rows:
                c.execute("DELETE FROM question_answers WHERE job_id=? AND qkey=?", (job_id, r["qkey"]))
        for key, q in rows.items():
            c.execute("INSERT INTO question_answers (job_id, qkey, label, kind, options, section, seen_at) VALUES (?,?,?,?,?,?,?) "
                      "ON CONFLICT(job_id, qkey) DO UPDATE SET label=excluded.label, kind=excluded.kind, options=excluded.options, "
                      "section=excluded.section, seen_at=excluded.seen_at",
                      (job_id, key, q["label"], q["kind"], json.dumps(q["options"], ensure_ascii=False), q.get("section") or "", db.now()))


def parse(blocker: str | None) -> list[dict]:
    """Questions named in a Needs Me reason from before they were recorded. The field's type is usually unknown there."""
    out = {}
    for rx in (_OLD, _MISMATCH):
        for m in rx.finditer(blocker or ""):
            box = "checkbox fields are not answered" in (m.groupdict().get("note") or "") or "leave this box unticked" in (m.groupdict().get("note") or "")
            out.setdefault(question_key(m["label"]), {"label": m["label"], "kind": "checkbox" if box else "", "options": [], "section": "", "answer": None})
    return [q for q in out.values() if q["label"].strip()]


def cut(label: str) -> bool:
    """The label is exactly as long as ats/formscan.js keeps: the form's own text probably goes on."""
    return len(label or "") in _CUT_LABEL


def questions(job_id: int, blocker: str | None, saved: dict | None = None) -> list[dict]:
    """This job's questions, each with `answer` (yours for this job), `reused` (a reusable answer that applies), `refused`
    (why it can't be answered here), `no_reuse` (why its answer can't be reused) and `cut` (the text shown may be incomplete)."""
    found = {question_key(q["label"]): q for q in parse(blocker)}
    with db.connect() as c:
        for r in c.execute("SELECT * FROM question_answers WHERE job_id=? ORDER BY rowid", (job_id,)):
            found[r["qkey"]] = {"label": r["label"], "kind": r["kind"] or "", "options": json.loads(r["options"] or "[]"),
                                "section": r["section"] or "", "answer": r["answer"]}
    reuse = {"reuse": (saved or {"reuse": _reusable()})["reuse"]}
    out = []
    for key, q in found.items():
        q["refused"] = restricted(q["label"], q["options"])
        if q["answer"] and (q["refused"] or not _valid(q["answer"], family(q["kind"]), q["options"])):
            q["answer"] = None                       # the form's real options turned out not to include it: it needs a new one
        hit = None if q["answer"] or q["refused"] else _find(reuse, q["label"], q["kind"], q["options"])
        out.append({**q, "key": key, "family": family(q["kind"]), "reused": hit[0] if hit else None, "cut": cut(q["label"]),
                    "no_reuse": reuse_refused(q["label"], q["kind"], q["options"])})
    return out


def save(job_id: int, blocker: str | None, given: dict[str, str], everywhere: set[str] = frozenset()) -> str | None:
    """Store your answers ({question key: answer}; empty = remove this job's answer). Keys in `everywhere` are also saved for
    reuse. Nothing is stored unless every answer is acceptable. Returns an error text, or None when saved."""
    from answers import claims_unrestricted_work_auth
    qs = {q["key"]: q for q in questions(job_id, blocker)}
    rows, shared = [], []
    for key, text in given.items():
        if (why := restricted(key)):
            return why
        q, text = qs.get(key), (text or "").replace("\r\n", "\n").strip()
        if q is None:
            return "That question is no longer on this job — reload the page."
        if q["refused"]:
            return q["refused"]
        if text and claims_unrestricted_work_auth(text):
            return "Hiko never submits an answer that claims permanent or unrestricted work authorization."
        if text and not _valid(text, q["family"], q["options"]):
            return f"“{text[:60]}” is not one of the form's options."
        if len(text) > MAX_ANSWER:
            return f"That answer is too long ({MAX_ANSWER} characters at most)."
        if key in everywhere and text:
            if q["no_reuse"]:
                return q["no_reuse"]
            shared.append((key, q["family"], option_key(q["options"]) if q["family"] in (CHOICE, MULTI) else "", q["label"], q["kind"],
                           json.dumps(q["options"], ensure_ascii=False), text, db.now()))
        rows.append((job_id, key, q["label"], q["kind"], json.dumps(q["options"], ensure_ascii=False), q["section"], text or None, db.now(),
                     db.now() if text else None))
    with db.connect() as c:
        c.executemany("INSERT INTO question_answers (job_id, qkey, label, kind, options, section, answer, seen_at, answered_at) VALUES (?,?,?,?,?,?,?,?,?) "
                      "ON CONFLICT(job_id, qkey) DO UPDATE SET answer=excluded.answer, answered_at=excluded.answered_at", rows)
        c.executemany("INSERT INTO question_reuse (qkey, family, optkey, label, kind, options, answer, saved_at) VALUES (?,?,?,?,?,?,?,?) "
                      "ON CONFLICT(qkey, family, optkey) DO UPDATE SET answer=excluded.answer, label=excluded.label, kind=excluded.kind, "
                      "options=excluded.options, saved_at=excluded.saved_at", shared)
    return None


def reusable() -> list[dict]:
    """Every reusable answer, newest first (for the list on the dashboard)."""
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT id, label, kind, answer, saved_at FROM question_reuse ORDER BY saved_at DESC, id DESC")]


def forget(reuse_id: int):
    """Stop reusing an answer. Answers saved for single jobs stay."""
    with db.connect() as c:
        c.execute("DELETE FROM question_reuse WHERE id=?", (reuse_id,))


def _reusable() -> dict:
    with db.connect() as c:
        return {(r["qkey"], r["family"], r["optkey"]): r["answer"] for r in c.execute("SELECT qkey, family, optkey, answer FROM question_reuse")}


def answers_for(job_id: int) -> dict:
    """Your saved answers for the applier: {"job": {question key: answer}, "reuse": {(key, field family, option set): answer}}."""
    with db.connect() as c:
        mine = {r["qkey"]: r["answer"] for r in c.execute("SELECT qkey, answer FROM question_answers WHERE job_id=? AND answer IS NOT NULL", (job_id,))}
    return {"job": mine, "reuse": _reusable()}

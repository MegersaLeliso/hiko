"""Your own answers to work-authorization questions.

Hiko never answers these itself (answers._work_auth_guard). When a form asks one, the exact question and its options are
recorded here; you answer it on the dashboard (Needs Me -> Visa / Auth) and the applier uses that answer only for the same
question on the same job. Nothing is suggested or pre-selected.

When you save, you can also copy an answer to the other jobs waiting in Needs Me right then that ask the identical question
(same_question: same wording, same options). You choose that question by question, each time. There are no standing answers: a job
that shows up later always asks you, and an answer you gave on a job itself is never replaced by a copy.
"""
import json
import re

import db

_Q = re.compile(r"(?P<what>Permanent / unrestricted work-authorization|Visa sponsorship|OPT-extension \(work-authorization\)|"
                r"Work-authorization) question — (?:your saved answer “[^”]*” is not one of the options; )?needs your answer: "
                r"“(?P<label>.*?)”(?: \(options: (?P<opts>.*?)\))?(?= \| |$)", re.S)


def question_key(label: str) -> str:
    """Same question, ignoring only case, spacing and marks at the ends."""
    return re.sub(r"\s+", " ", label or "").strip(" *:.").lower()


def same_option(a: str, b: str) -> bool:
    return re.sub(r"\s+", " ", a or "").strip().lower() == re.sub(r"\s+", " ", b or "").strip().lower()


def split_options(text: str) -> list[str]:
    """Options out of an old blocker text ("Yes, No"). [] when the commas are ambiguous: then you type the answer."""
    parts, buf = [], ""
    for piece in (text or "").split(", "):
        buf = f"{buf}, {piece}" if buf else piece
        if buf.count("(") <= buf.count(")"):
            parts.append(buf.strip())
            buf = ""
    if buf or len(parts) < 2 or len(parts) >= 8:             # 8 = the text may have been cut there
        return []
    bare = [bool(re.fullmatch(r"yes|no|n/?a|not sure|unsure|other", p, re.I)) for p in parts]
    if all(bare) or (not any(bare) and all(re.match(r"[A-Z0-9]", p) for p in parts)):
        return parts
    return []


def parse(blocker: str) -> list[dict]:
    """Work-authorization questions named in a Needs Me reason (jobs blocked before questions were recorded)."""
    out = {}
    for m in _Q.finditer(blocker or ""):
        out.setdefault(question_key(m["label"]), {"label": m["label"], "what": m["what"], "kind": "", "options": split_options(m["opts"] or ""),
                                                  "options_text": m["opts"] or "", "answer": None, "copied_from": None})
    return list(out.values())


def record(job_id: int, asked: list[dict]):
    """Remember the exact questions a form asked. An answer you already gave is kept."""
    with db.connect() as c:
        for q in asked or []:
            c.execute("INSERT INTO visa_answers (job_id, qkey, label, what, kind, options, seen_at) VALUES (?,?,?,?,?,?,?) "
                      "ON CONFLICT(job_id, qkey) DO UPDATE SET label=excluded.label, what=excluded.what, kind=excluded.kind, "
                      "options=excluded.options, seen_at=excluded.seen_at",
                      (job_id, question_key(q["label"]), q["label"], q["what"], q["kind"], json.dumps(q["options"]), db.now()))


def questions(job_id: int, blocker: str) -> list[dict]:
    """This job's questions: the recorded ones, plus any that only the Needs Me reason names."""
    found = {question_key(q["label"]): q for q in parse(blocker)}
    with db.connect() as c:
        for r in c.execute("SELECT * FROM visa_answers WHERE job_id=? ORDER BY rowid", (job_id,)):
            old = found.get(r["qkey"], {})
            opts = json.loads(r["options"] or "[]")
            found[r["qkey"]] = {"label": r["label"], "what": r["what"], "kind": r["kind"], "options": opts or old.get("options", []),
                                "options_text": "" if opts else old.get("options_text", ""), "answer": r["answer"], "copied_from": r["copied_from"]}
    for q in found.values():         # the form's real options turned out not to include your answer: it needs a new one
        if q["answer"] and q["options"] and not any(same_option(q["answer"], o) for o in q["options"]):
            q["answer"] = q["copied_from"] = None
    return [{**q, "key": k} for k, q in found.items()]


def save(job_id: int, blocker: str, given: dict[str, str]) -> str | None:
    """Store your answers ({question key: answer}; empty = remove it). Returns an error text, or None when saved."""
    from answers import claims_unrestricted_work_auth
    qs = {q["key"]: q for q in questions(job_id, blocker)}
    rows = []
    for key, answer in given.items():
        q, answer = qs.get(key), (answer or "").strip()
        if q is None:
            return "That question is no longer on this job — reload the page."
        if answer and claims_unrestricted_work_auth(answer):
            return "Hiko never submits an answer that claims permanent or unrestricted work authorization. Apply to this one yourself."
        if answer and q["options"] and not any(same_option(answer, o) for o in q["options"]):
            return f"“{answer[:60]}” is not one of the form's options."
        if len(answer) > 500:
            return "That answer is too long (500 characters at most)."
        rows.append((job_id, key, q["label"], q["what"], q["kind"], json.dumps(q["options"]), answer or None, db.now(), db.now() if answer else None))
    with db.connect() as c:
        c.executemany("INSERT INTO visa_answers (job_id, qkey, label, what, kind, options, answer, seen_at, answered_at) VALUES (?,?,?,?,?,?,?,?,?) "
                      "ON CONFLICT(job_id, qkey) DO UPDATE SET answer=excluded.answer, answered_at=excluded.answered_at, "
                      # changing a copied answer makes it this job's own; saving the form without touching it doesn't
                      "copied_from=CASE WHEN excluded.answer IS visa_answers.answer THEN visa_answers.copied_from END", rows)
    return None


def answers_for(job_id: int) -> dict[str, str]:
    """{question key: your answer} for this job only."""
    with db.connect() as c:
        return {r["qkey"]: r["answer"] for r in c.execute("SELECT qkey, answer FROM visa_answers WHERE job_id=? AND answer IS NOT NULL", (job_id,))}


# ------------------------------------------------------------------ the identical question on other pending jobs
_PLACE = r"(country|location|jurisdiction|region|state|province|city|site|office|job|position|role|opening|internship|vacancy|opportunity|posting)"
_JOB_DEPENDENT = re.compile(        # "the country of the job", "this position": the same words mean something else on another job
    rf"\b(this|the|that|these|those|such|our|your|which|whichever|what) (\w+ ){{0,2}}{_PLACE}\b|"
    rf"\b(job|position|role|internship|work|office)('s|’s)? (location|country|site|state|city|posting|description)\b|"
    rf"\b(country|location|jurisdiction|region|state|province|city|place) (of|in|where|to|for|you)\b|"
    r"\bwhere (is|are|this|the|you|we|it)\b|\bappl(y|ying|ied) (for|to|in)\b|"
    r"\b(above|below|listed|selected|mentioned|specified|previous (question|answer|response))\b|\bif (yes|no|so|not|you answered)\b", re.I)
_CUT_LABEL = (299, 300, 399, 400)       # ats/formscan.js cuts some labels at 300 / 400 characters: the rest is unknown
_CUT_OPTIONS = 14                       # ats/core.py keeps the first 14 (+ sub-lists) or 40 options of a drop-down


def _family(kind: str) -> str:
    """Kinds that ask the same thing in the same way. '' = unknown (known only from an old Needs Me reason)."""
    if kind in ("select", "radio", "combobox", "yesno"):
        return "choice"
    return {"text": "text", "textarea": "text", "checkbox": "checkbox", "checkbox_group": "checkbox_group"}.get(kind, "")


def signature(q: dict) -> tuple | None:
    """Equal for two jobs only when they ask the identical question: same wording, same kind of field, same set of options.
    None when an answer must stay on its own job: permanent / unrestricted questions, wording that depends on the job, or
    a question whose full text or options aren't known."""
    label, family = q.get("label") or "", _family(q.get("kind") or "")
    if not family or not question_key(label) or len(label) in _CUT_LABEL:
        return None
    if re.match(r"permanent", q.get("what") or "", re.I) or _JOB_DEPENDENT.search(re.sub(r"\s+", " ", label)):
        return None
    options = frozenset(re.sub(r"\s+", " ", o or "").strip().lower() for o in q.get("options") or [])
    if family in ("choice", "checkbox_group") and not options:
        return None                     # a drop-down that was never opened: its options can't be compared
    if q.get("kind") == "combobox" and len(q["options"]) >= _CUT_OPTIONS:
        return None
    return question_key(label), family, options


def pending() -> dict[tuple, list[dict]]:
    """{signature: [{job_id, company, own}]} over every job waiting in Needs Me now. own = answered on that job itself."""
    out: dict[tuple, list[dict]] = {}
    with db.connect() as c:
        for r in c.execute("SELECT v.*, j.company FROM visa_answers v JOIN jobs j ON j.id = v.job_id WHERE j.status = 'NEEDS_YOU' ORDER BY v.job_id"):
            sig = signature({**dict(r), "options": json.loads(r["options"] or "[]")})
            if sig:
                out.setdefault(sig, []).append({"job_id": r["job_id"], "company": r["company"] or "Unknown company",
                                                "own": r["answer"] is not None and r["copied_from"] is None})
    return out


def copy_to_pending(job_id: int, blocker: str, keys: set[str]) -> dict:
    """Copy this job's saved answers to `keys` to every other pending job that asks the identical question.
    Returns {"copied": {job ids}, "kept": {job ids that keep the answer you gave there}}. Queues nothing."""
    from answers import claims_unrestricted_work_auth
    copied, kept = set(), set()
    waiting = pending()
    with db.connect() as c:
        for q in questions(job_id, blocker):
            sig = signature(q)
            if q["key"] not in keys or not q["answer"] or sig is None or claims_unrestricted_work_auth(q["answer"]):
                continue
            for t in waiting.get(sig, []):
                if t["job_id"] == job_id:
                    continue
                row = c.execute("SELECT options FROM visa_answers WHERE job_id=? AND qkey=?", (t["job_id"], q["key"])).fetchone()
                # written the way that form writes it ("YES")
                answer = next((o for o in json.loads(row["options"] or "[]") if same_option(o, q["answer"])), q["answer"])
                n = c.execute("UPDATE visa_answers SET answer=?, answered_at=?, copied_from=? WHERE job_id=? AND qkey=? "
                              "AND (answer IS NULL OR copied_from IS NOT NULL) "
                              "AND EXISTS (SELECT 1 FROM jobs WHERE id=visa_answers.job_id AND status='NEEDS_YOU')",
                              (answer, db.now(), job_id, t["job_id"], q["key"])).rowcount
                (copied if n else kept).add(t["job_id"])
    return {"copied": copied, "kept": kept}

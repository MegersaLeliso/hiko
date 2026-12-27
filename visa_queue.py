"""Your own answers to work-authorization questions, one job at a time.

Hiko never answers these itself (answers._work_auth_guard). When a form asks one, the exact question and its options are
recorded here; you answer it on the dashboard (Needs Me -> Visa / Auth) and the applier uses that answer only for the same
question on the same job. Nothing is suggested, pre-selected, or carried over to another job.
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
                                                  "options_text": m["opts"] or "", "answer": None})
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
                                "options_text": "" if opts else old.get("options_text", ""), "answer": r["answer"]}
    for q in found.values():         # the form's real options turned out not to include your answer: it needs a new one
        if q["answer"] and q["options"] and not any(same_option(q["answer"], o) for o in q["options"]):
            q["answer"] = None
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
                      "ON CONFLICT(job_id, qkey) DO UPDATE SET answer=excluded.answer, answered_at=excluded.answered_at", rows)
    return None


def answers_for(job_id: int) -> dict[str, str]:
    """{question key: your answer} for this job only."""
    with db.connect() as c:
        return {r["qkey"]: r["answer"] for r in c.execute("SELECT qkey, answer FROM visa_answers WHERE job_id=? AND answer IS NOT NULL", (job_id,))}

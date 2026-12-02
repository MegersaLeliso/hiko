"""jobs.db records for tailored résumés (table resume_versions + jobs.resume_path / role_tags)."""
import json

import db


def _selected(plan, trimmed=()) -> str:
    return json.dumps({"projects": [x["id"] for x in plan.projects], "experience": [x["id"] for x in plan.experience],
                       "leadership": [x["id"] for x in plan.leadership], "section_order": plan.section_order,
                       "coursework": plan.coursework_current, "planned": plan.coursework_planned,
                       "skills": plan.skills_by_category, "trimmed": list(trimmed), "score": plan.score}, ensure_ascii=False)


def record(job_id: int, plan, rendered, mode: str) -> int:
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO resume_versions (job_id, created_at, mode, ok, pdf_path, docx_path, sha256, role_tags, matched_skills,"
            " selected, missing_required, missing_preferred, escalate, verify_notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, db.now(), mode, 1, str(rendered.pdf), str(rendered.docx or ""), rendered.sha256, json.dumps(plan.role_tags),
             json.dumps(plan.matched_skills), _selected(plan, rendered.trimmed), json.dumps(plan.missing_required),
             json.dumps(plan.missing_preferred), plan.escalate, "; ".join(rendered.checks)))
        c.execute("UPDATE jobs SET resume_path=?, role_tags=? WHERE id=?", (str(rendered.pdf), ", ".join(plan.role_tags), job_id))
        return cur.lastrowid


def record_failure(job_id: int, plan, error: str, mode: str) -> int:
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO resume_versions (job_id, created_at, mode, ok, role_tags, matched_skills, selected, missing_required,"
            " missing_preferred, escalate, verify_notes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, db.now(), mode, 0, json.dumps(getattr(plan, "role_tags", [])), json.dumps(getattr(plan, "matched_skills", [])),
             _selected(plan) if plan else "{}", json.dumps(getattr(plan, "missing_required", [])),
             json.dumps(getattr(plan, "missing_preferred", [])), getattr(plan, "escalate", ""), error[:1000]))
        return cur.lastrowid


def mark_upload(version_id: int, verified: bool | None, note: str) -> None:
    with db.connect() as c:
        c.execute("UPDATE resume_versions SET uploaded=1, upload_verified=?, upload_note=? WHERE id=?",
                  (None if verified is None else int(verified), note[:500], version_id))


def latest(job_id: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM resume_versions WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
        return dict(r) if r else None

"""Render a tailored résumé (tailor.Plan + candidate.json) to an ATS-friendly PDF (+ DOCX) and VERIFY it.

PDF: plain one-column HTML printed by headless Chrome (real text layer, standard headings, no tables/icons/images).
Verification (all must pass, otherwise RenderError — callers never fall back silently):
  * exactly 1 page; text extracts with BOTH pypdf and poppler's pdftotext
  * name, email and the section headings are present; no zero-width / private-use characters
  * every skill and bullet printed is verbatim from candidate.json (approved bullets only)
DOCX: same content via python-docx, read back and checked the same way.

    python resume_render.py --job 42        # build + verify, print paths and summary
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from config import BROWSER_CHANNEL, GENERATED_RESUME_DIR
import tailor

BAD_CHARS_RX = re.compile(r"[​-‏ - ⁠-⁯﻿-]")
HEADINGS = {"education": "EDUCATION", "skills": "TECHNICAL SKILLS", "projects": "PROJECTS",
            "experience": "EXPERIENCE", "leadership": "LEADERSHIP & INVOLVEMENT"}


class RenderError(Exception):
    pass


@dataclass
class Rendered:
    pdf: Path
    docx: Path | None
    sha256: str
    pages: int
    trimmed: list[str]
    checks: list[str]


# ------------------------------------------------------------------ HTML
LINK_COLOR = "#1155CC"           # classic document link blue (same in PDF and DOCX)
FONT = "Times New Roman"          # macOS system font: identical in Chrome and Word (Calibri is Word-private -> Chrome falls back)
# density levels tried in order until the page fits; content is trimmed only after the densest level still overflows
LEVELS = [  # (body pt, line-height, page margin in, section gap px)
    (10.5, 1.22, 0.55, 8), (10.25, 1.2, 0.5, 7), (10.0, 1.16, 0.45, 9),      # wide section gaps
    (10.0, 1.18, 0.5, 6), (10.0, 1.14, 0.45, 5), (9.8, 1.12, 0.42, 4)]


def css(level: int = 0) -> str:
    pt, lh, m, gap = LEVELS[min(level, len(LEVELS) - 1)]
    return f"""
@page {{ size: Letter; margin: {m}in {m + 0.05:.2f}in; }}
* {{ margin: 0; padding: 0; box-sizing: border-box; }}
body {{ font-family: "{FONT}", serif; font-size: {pt}pt; line-height: {lh}; color: #000; }}
h1 {{ font-size: {pt * 1.7:.1f}pt; text-align: center; font-weight: bold; }}
.contact {{ text-align: center; font-size: {pt * 0.95:.1f}pt; margin-top: 1px; white-space: nowrap; }}
h2 {{ font-size: {pt * 1.12:.1f}pt; font-weight: bold; border-bottom: 0.8px solid #000; margin: {gap}px 0 2px; padding-bottom: 1px;
      letter-spacing: .5px; }}
.row {{ display: flex; justify-content: space-between; align-items: baseline; gap: 10px; }}
.row .l {{ flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }}
.row .r {{ flex: 0 0 auto; white-space: nowrap; text-align: right; }}
.entry {{ margin-top: {max(gap - 3, 2)}px; }}
.org {{ font-weight: bold; }}
.sub {{ font-style: italic; }}
.url {{ font-weight: normal; }}
.b {{ padding-left: 1.5em; text-indent: -0.85em; }}
.skills div {{ margin: 0.5px 0; }}
a {{ color: {LINK_COLOR}; text-decoration: none; }}
"""


def _e(s: str) -> str:
    return html.escape(s or "", quote=True)


def _a(url: str) -> str:
    """The full URL as plain text (readers can copy-paste it), also clickable."""
    return f'<a href="{_e(url)}">{_e(url)}</a>'


def _li(text: str) -> str:
    return f'<div class="b">\u2022 {_e(text)}</div>'


def _degree(ed: dict) -> str:
    """Degree line; the optional GPA ("4.0/4.0") shares it, so it costs no extra line on the page."""
    return ed["degree"] + (f" | GPA: {ed['gpa']}" if ed.get("gpa") else "")


def build_html(plan: tailor.Plan, cand: dict, level: int = 0) -> str:
    c, ed = cand["contact"], cand["education"]
    contact = [c["location"]]
    if c.get("show_phone") and c.get("phone"):
        contact.append(c["phone"])
    contact.append(c["email"])
    parts = [f"<h1>{_e(c['name'])}</h1>",
             '<div class="contact">' + " | ".join(_e(x) for x in contact) + "</div>"]
    if c.get("links"):
        parts.append('<div class="contact">' + " | ".join(_a(l["url"]) for l in c["links"]) + "</div>")

    def section(key: str) -> str:
        h = f"<h2>{HEADINGS[key]}</h2>"
        if key == "education":
            lines = [f'<div class="row"><span class="l org">{_e(ed["school"])}</span><span class="r">{_e(ed["location"])}</span></div>',
                     f'<div class="row"><span class="l sub">{_e(_degree(ed))}</span><span class="r">{_e(ed["graduation"])}</span></div>',
                     ""]
            if ed.get("show_sat") and ed.get("sat"):
                lines.append(_li(ed["sat"]))
            if plan.coursework_current:
                lines.append(_li("Relevant Coursework: " + ", ".join(plan.coursework_current)))
            if plan.coursework_planned and ed.get("show_planned_coursework", True):
                lines.append(_li(f"{plan.planned_term} Coursework: " + ", ".join(plan.coursework_planned)))
            return h + "".join(lines)
        if key == "skills":
            rows = [f"<div><b>{_e(cat)}:</b> {_e(', '.join(v))}</div>" for cat, v in plan.skills_by_category.items() if v]
            if cand.get("spoken_languages"):
                rows.append(f"<div><b>Languages:</b> {_e(', '.join(cand['spoken_languages']))}</div>")
            return h + '<div class="skills">' + "".join(rows) + "</div>"
        items = {"projects": plan.projects, "experience": plan.experience, "leadership": plan.leadership}[key]
        if not items:
            return ""
        out = [h]
        for x in items:
            if key == "projects":
                name = _e(x["name"]) + (f' <span class="url">| {_a(x["url"])}</span>' if x.get("url") else "")
                out.append(f'<div class="entry"><div class="row"><span class="l org">{name}</span><span class="r">{_e(x.get("dates"))}</span></div>')
            else:
                out.append(f'<div class="entry"><div class="row"><span class="l org">{_e(x["org"])}</span><span class="r">{_e(x.get("location"))}</span></div>'
                           f'<div class="row"><span class="l sub">{_e(x["title"])}</span><span class="r">{_e(x.get("dates"))}</span></div>')
            out.append("".join(_li(b) for b in x["bullets"]) + "</div>")
        return "".join(out)

    body = "".join(parts + [section(k) for k in plan.section_order])
    return f'<!doctype html><html><head><meta charset="utf-8"><title>{_e(c["name"])} Resume</title><style>{css(level)}</style></head><body>{body}</body></html>'


# ------------------------------------------------------------------ one-page fitting
METRIC_RX = re.compile(r"\d|\$|%")


def _trim_once(plan: tailor.Plan) -> str | None:
    """Remove the least valuable line (deterministic), only after the densest layout still overflows:
    1) a bullet WITHOUT numbers from the lowest-priority section / lowest-ranked entry (never an entry's last bullet),
    2) then a bullet with numbers, 3) then a whole lowest-ranked entry. The lead section (first after skills) goes last."""
    order = [k for k in reversed(plan.section_order) if k in ("projects", "experience", "leadership")]
    for want_metric in (False, True):
        for key in order:
            for x in reversed(getattr(plan, key)):
                if len(x["bullets"]) > 1:
                    for i in range(len(x["bullets"]) - 1, -1, -1):
                        if bool(METRIC_RX.search(x["bullets"][i])) == want_metric:
                            b = x["bullets"].pop(i)
                            return f"{key}: {x.get('name') or x.get('org')} — “{b[:60]}…”"
    for key in order:
        items = getattr(plan, key)
        if len(items) > 1:
            x = items.pop()
            return f"{key}: dropped {x.get('name') or x.get('org')}"
    return None


# ------------------------------------------------------------------ verification
def _norm(t: str) -> str:
    t = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "-", t.replace("­", ""))     # a line wrapped right after a hyphen
    return re.sub(r"\s+", " ", t).strip().lower()


def _pdf_text(pdf: Path) -> tuple[int, str, str]:
    from pypdf import PdfReader
    r = PdfReader(str(pdf))
    t1 = "\n".join(p.extract_text() or "" for p in r.pages)
    t2 = ""
    if shutil.which("pdftotext"):
        t2 = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, timeout=30).stdout
    return len(r.pages), t1, t2


def _pdfminer_text(pdf: Path) -> str:
    try:
        from pdfminer.high_level import extract_text
    except ImportError:
        return ""
    return extract_text(str(pdf))


def _pdf_fonts(pdf: Path) -> list[str]:
    if not shutil.which("pdffonts"):
        return []
    out = subprocess.run(["pdffonts", str(pdf)], capture_output=True, text=True, timeout=30).stdout.splitlines()[2:]
    return [re.sub(r"^[A-Z]{6}\+", "", l.split()[0]) for l in out if l.strip()]


def verify_text(text: str, plan: tailor.Plan, cand: dict, where: str) -> list[str]:
    """Problems found in extracted text (empty list = OK)."""
    probs = []
    if BAD_CHARS_RX.search(text):
        probs.append(f"{where}: contains zero-width / hidden characters")
    n = _norm(text)
    must = [cand["contact"]["name"], cand["contact"]["email"]] + [HEADINGS[k] for k in plan.section_order
                                                                   if k in ("education", "skills") or getattr(plan, k, None)]
    if cand["education"].get("gpa"):
        must.append(f"GPA: {cand['education']['gpa']}")
    probs += [f"{where}: missing “{m}”" for m in must if _norm(m) not in n]
    shown_skills = [s for v in plan.skills_by_category.values() for s in v]
    probs += [f"{where}: skill “{s}” not found in text" for s in shown_skills if _norm(s) not in n]
    for key in ("projects", "experience", "leadership"):
        for x in getattr(plan, key):
            for b in x["bullets"]:
                if _norm(b)[:60] not in n:
                    probs.append(f"{where}: bullet not found “{b[:50]}…”")
    return probs


def truth_check(plan: tailor.Plan, cand: dict) -> list[str]:
    """Everything the plan shows must exist verbatim in candidate.json (approved)."""
    probs = []
    skills = {s["name"] for s in cand["skills"]}
    probs += [f"skill “{s}” is not in candidate.json" for v in plan.skills_by_category.values() for s in v if s not in skills]
    approved = {b["text"] for blk in ("projects", "experience", "leadership") for x in cand[blk] for b in x["bullets"] if b.get("approved")}
    probs += [f"bullet not approved in candidate.json: “{b[:60]}”" for k in ("projects", "experience", "leadership")
              for x in getattr(plan, k) for b in x["bullets"] if b not in approved]
    courses = {c["name"] for c in cand["education"]["coursework"]}
    probs += [f"course “{c}” not in candidate.json" for c in plan.coursework_current + plan.coursework_planned if c not in courses]
    return probs


# ------------------------------------------------------------------ DOCX
def build_docx(plan: tailor.Plan, cand: dict, path: Path) -> None:
    from docx import Document
    from docx.shared import Pt, Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    d = Document()
    for s in d.sections:
        s.top_margin = s.bottom_margin = Inches(0.5)
        s.left_margin = s.right_margin = Inches(0.6)
    from docx.oxml.ns import qn
    for name in ("Normal", "List Bullet"):
        st = d.styles[name]
        st.font.name, st.font.size = FONT, Pt(10)
        st.element.rPr.rFonts.set(qn("w:eastAsia"), FONT)       # make Word use it for every script, no fallback
    c, ed = cand["contact"], cand["education"]

    def para(text="", bold=False, italic=False, center=False, size=None, space=0):
        p = d.add_paragraph()
        p.paragraph_format.space_after = Pt(space)
        p.paragraph_format.space_before = Pt(0)
        if center:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(text)
        r.bold, r.italic = bold, italic
        if size:
            r.font.size = Pt(size)
        return p

    def bullet(text):
        p = d.add_paragraph(text, style="List Bullet")
        p.paragraph_format.space_after = Pt(0)

    para(c["name"], bold=True, center=True, size=17)
    p = para(" | ".join([c["location"]] + ([c["phone"]] if c.get("show_phone") else []) + [c["email"]]), center=True, size=9.5, space=4)
    if c.get("links"):
        p.paragraph_format.space_after = Pt(0)
        p = para(center=True, space=4)
        for i, l in enumerate(c["links"]):
            if i:
                p.add_run(" | ").font.size = Pt(9.5)
            _docx_link(p, l["url"], l["url"], size_pt=9.5)
    for key in plan.section_order:
        items = None if key in ("education", "skills") else getattr(plan, key)
        if items == []:
            continue
        para(HEADINGS[key], bold=True, size=11.5, space=2)
        if key == "education":
            para(f"{ed['school']} — {ed['location']}", bold=True)
            para(f"{_degree(ed)} — {ed['graduation']}", italic=True)
            if ed.get("show_sat"):
                bullet(ed["sat"])
            if plan.coursework_current:
                bullet("Relevant Coursework: " + ", ".join(plan.coursework_current))
            if plan.coursework_planned and ed.get("show_planned_coursework", True):
                bullet(f"{plan.planned_term} Coursework: " + ", ".join(plan.coursework_planned))
        elif key == "skills":
            for cat, v in plan.skills_by_category.items():
                if v:
                    p = para()
                    p.add_run(cat + ": ").bold = True
                    p.add_run(", ".join(v))
            if cand.get("spoken_languages"):
                p = para()
                p.add_run("Languages: ").bold = True
                p.add_run(", ".join(cand["spoken_languages"]))
        else:
            for x in items:
                if key == "projects":
                    p = para()
                    p.add_run(x["name"]).bold = True
                    if x.get("url"):
                        p.add_run(" | ")
                        _docx_link(p, x["url"], x["url"])
                    if x.get("dates"):
                        p.add_run(f" — {x['dates']}")
                else:
                    para(f"{x['org']} — {x.get('location', '')}", bold=True)
                    para(f"{x['title']} — {x.get('dates', '')}", italic=True)
                for b in x["bullets"]:
                    bullet(b)
    d.save(str(path))


def _docx_link(paragraph, text: str, url: str, bold: bool = False, size_pt: float | None = None) -> None:
    """A real Word hyperlink (w:hyperlink + relationship), styled like the surrounding text."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    rid = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rid)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    if bold:
        rpr.append(OxmlElement("w:b"))
    color = OxmlElement("w:color")
    color.set(qn("w:val"), LINK_COLOR.lstrip("#"))
    rpr.append(color)
    if size_pt:
        sz = OxmlElement("w:sz")
        sz.set(qn("w:val"), str(int(size_pt * 2)))
        rpr.append(sz)
    run.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    run.append(t)
    link.append(run)
    paragraph._p.append(link)


def _docx_links(path: Path) -> set[str]:
    from docx import Document
    d = Document(str(path))
    return {r.target_ref for r in d.part.rels.values() if r.reltype.endswith("/hyperlink")}


def _pdf_links(pdf: Path) -> set[str]:
    from pypdf import PdfReader
    out = set()
    for pg in PdfReader(str(pdf)).pages:
        for a in pg.get("/Annots") or []:
            uri = a.get_object().get("/A", {}).get("/URI")
            if uri:
                out.add(str(uri).rstrip("/"))
    return out


def _docx_text(path: Path) -> str:
    from docx import Document
    return "\n".join(p.text for p in Document(str(path)).paragraphs)


# ------------------------------------------------------------------ main entry
def file_stem(cand: dict) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", cand["contact"]["name"]).strip("_") + "_Resume"


async def render(plan: tailor.Plan, cand: dict, job_id: int | str, page=None, docx: bool = True) -> Rendered:
    """Build + verify. `page`: an existing Playwright page (headless Chrome) to print with; else launches one."""
    probs = truth_check(plan, cand)
    if probs:
        raise RenderError("truth check failed: " + "; ".join(probs[:3]))
    out = GENERATED_RESUME_DIR / str(job_id)
    out.mkdir(parents=True, exist_ok=True)
    pdf = out / f"{file_stem(cand)}.pdf"
    trimmed: list[str] = []

    used = {"level": 0}

    async def _print(pg) -> int:
        async def once(level):
            await pg.set_content(build_html(plan, cand, level), wait_until="load")
            await pg.emulate_media(media="print")
            await pg.pdf(path=str(pdf), format="Letter", print_background=False, prefer_css_page_size=True)
            return _pdf_text(pdf)[0]
        for level in range(len(LEVELS)):            # 1) tighten spacing / size within readable limits
            used["level"] = level
            if await once(level) == 1:
                return 1
        for _ in range(12):                         # 2) only then trim, least valuable first
            what = _trim_once(plan)
            if not what:
                break
            trimmed.append(what)
            for level in range(len(LEVELS)):       # after each trim, use the most generous layout that fits
                used["level"] = level
                if await once(level) == 1:
                    return 1
        return _pdf_text(pdf)[0]

    if page is not None:
        pg = await page.context.new_page()
        try:
            pages = await _print(pg)
        finally:
            await pg.close()
    else:
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            try:
                b = await pw.chromium.launch(headless=True, channel=BROWSER_CHANNEL or None)
            except Exception:
                b = await pw.chromium.launch(headless=True)
            pg = await b.new_page()
            pages = await _print(pg)
            await b.close()

    n, t1, t2 = _pdf_text(pdf)
    checks = [f"pages={n}", f"pypdf chars={len(t1)}", f"pdftotext chars={len(t2)}" if t2 else "pdftotext unavailable"]
    probs = ([] if n == 1 else [f"résumé is {n} pages even after trimming"]) + verify_text(t1, plan, cand, "pypdf") + \
            (verify_text(t2, plan, cand, "pdftotext") if t2 else [])
    t3 = _pdfminer_text(pdf)
    probs += verify_text(t3, plan, cand, "pdfminer") if t3 else []
    want_links = {x["url"].rstrip("/") for x in plan.projects if x.get("url")}
    head_links = {l["url"].rstrip("/") for l in cand["contact"].get("links", [])}
    missing = (want_links | head_links) - _pdf_links(pdf)
    if missing:
        probs.append(f"link(s) not clickable in PDF: {', '.join(sorted(missing))}")
    bullets = [b for k in ("projects", "experience", "leadership") for x in getattr(plan, k) for b in x["bullets"]]
    for name, t in (("pypdf", t1), ("pdftotext", t2), ("pdfminer", t3)):
        if not t:
            continue
        n = _norm(t)
        if "\\" in t:
            probs.append(f"{name}: stray backslash in the text layer")
        for x in plan.projects + plan.experience + plan.leadership:
            if x.get("dates") and _norm(x["dates"]) not in n:
                probs.append(f"{name}: date text changed: “{x['dates']}”")
        lost = [b for b in bullets if "\u2022 " + _norm(b)[:40] not in n]
        if lost:
            probs.append(f"{name}: {len(lost)} bullet(s) without a “•” marker, e.g. “{lost[0][:40]}”")
        if re.search(r"^\s*[\uf0b7\u25cf\u25aa\u2023\u2043\uf0a7]", t, re.M):
            probs.append(f"{name}: non-standard bullet glyph in text layer")
    # every URL is printed in full and unbroken, so it survives copy-paste; the header URLs share one line
    urls = [l["url"] for l in cand["contact"].get("links", [])] + [x["url"] for x in plan.projects if x.get("url")]
    for name, t in (("pypdf", t1), ("pdftotext", t2), ("pdfminer", t3)):
        broken = [u for u in urls if t and u not in t]
        if broken:
            probs.append(f"{name}: URL not printed in full on one line: {', '.join(broken)}")
    if t2 and cand["contact"].get("links"):
        if not any(all(l["url"] in line for l in cand["contact"]["links"]) for line in t2.splitlines()):
            probs.append("header URLs wrap onto a second line")
    fonts = _pdf_fonts(pdf)
    if fonts and any("timesnewroman" not in f.lower().replace(" ", "") for f in fonts):
        probs.append(f"unexpected/fallback font embedded: {', '.join(fonts)}")
    n_bullets = sum(len(x["bullets"]) for k in ("projects", "experience", "leadership") for x in getattr(plan, k))
    if t1.count("\u2022") < n_bullets:
        probs.append(f"bullet markers missing in text layer ({t1.count(chr(0x2022))} • for {n_bullets} bullets)")
    if probs:
        raise RenderError("PDF verification failed: " + "; ".join(probs[:4]))
    pt = LEVELS[used["level"]][0]
    checks.append(f"font {FONT} {pt}pt (layout level {used['level']}); fonts embedded: {', '.join(sorted(set(fonts)))}")
    checks.append(f"PDF text OK (name, email, headings, every skill/bullet/date; • bullets; no hidden chars or backslashes); {len(want_links)} project + {len(head_links)} header links printed in full and clickable; checked with pypdf, pdftotext, pdfminer")

    dpath = None
    if docx:
        dpath = out / f"{file_stem(cand)}.docx"
        build_docx(plan, cand, dpath)
        dp = verify_text(_docx_text(dpath), plan, cand, "docx")
        dmiss = (want_links | head_links) - {u.rstrip("/") for u in _docx_links(dpath)}
        if dmiss:
            dp.append(f"project link(s) missing in DOCX: {', '.join(sorted(dmiss))}")
        if dp:
            raise RenderError("DOCX verification failed: " + "; ".join(dp[:3]))
        checks.append("DOCX text + project links OK")
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    (out / "plan.json").write_text(json.dumps(json.loads(plan.to_json()) | {"trimmed": trimmed, "sha256": sha}, indent=1, ensure_ascii=False))
    return Rendered(pdf=pdf, docx=dpath, sha256=sha, pages=n, trimmed=trimmed, checks=checks)


def main():
    import db
    import resumes_db
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", type=int, nargs="+", required=True)
    a = ap.parse_args()
    cand = tailor.load_candidate()
    for jid in a.job:
        with db.connect() as c:
            job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
        plan = tailor.plan_for(job, cand)
        try:
            r = asyncio.run(render(plan, cand, jid))
            resumes_db.record(jid, plan, r, mode="manual")
            print(f"[{jid}] {job['company']} – {job['title']}\n  {r.pdf}\n  " + "\n  ".join(r.checks + [f'trimmed: {t}' for t in r.trimmed]))
        except RenderError as e:
            resumes_db.record_failure(jid, plan, str(e), mode="manual")
            print(f"[{jid}] FAILED: {e}")


if __name__ == "__main__":
    main()

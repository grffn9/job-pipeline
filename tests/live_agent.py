"""Shared setup for the opt-in live-agent tests (test_live_profile_*.py): never a test module.

Each live test builds a survey packet with `job-pipeline apply` and the real claude CLI (your
login, so every run spends some of your AI usage) in tmp_path. This module holds the fixture
data (a posting, experiences with names no one could guess, uploads in their own layout) and
the build itself, so the resume and cover letter tests set up the same applicant.
"""

from __future__ import annotations

import os
import re
import shutil
import zipfile
from collections.abc import Sequence
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from job_pipeline import accounts, apply, cli, pages, posting
from job_pipeline.db import JobDB
from job_pipeline.forms import Field
from job_pipeline.models import Job
from job_pipeline.onboarding import Onboarding
from job_pipeline.posting import Posting

# pytestmark for a live test module: skipped unless asked for, and without the claude CLI.
LIVE = [
    pytest.mark.skipif(
        not os.environ.get("JOB_PIPELINE_LIVE_AGENT"),
        reason="runs a real agent: set JOB_PIPELINE_LIVE_AGENT=1",
    ),
    pytest.mark.skipif(shutil.which("claude") is None, reason="the claude CLI isn't installed"),
]

ACCOUNT_EMAIL = "dana.whitfield@example.com"
NAME = "Dana Whitfield"
FONT = "Cambria"
SKIP = "skip"  # an upload the survey skipped ("use a standard style"), not one never answered
RESUME_FIELD = Field("Resume/CV", "file", True, "resume")
LETTER_FIELD = Field("Cover Letter", "file", True, "cover_letter")
RESUME_FILE = "Dana_Whitfield_Resume.docx"
LETTER_FILE = "Dana_Whitfield_Cover_Letter.docx"

POSTING = """# ML Engineer, Agents at Acme

Acme builds LLM agents for enterprise support teams. As an early-career ML Engineer you will
design, train and evaluate models and agent workflows in Python and PyTorch, ship them behind
FastAPI services, and measure their quality with labeled evaluation sets.

## Requirements
- Python and PyTorch experience from internships, research or substantial projects
- Hands-on work with LLMs, retrieval or agent workflows
- A habit of measuring results: evaluation sets, benchmarks, error analysis
- A bachelor's degree in computer science or a related field

## Nice to have
- Computer vision or robotics exposure
- Writing that explains technical results to non-specialists
"""

# What each source says, with names no one could guess, so the documents show where they got them.
EXPERIENCES = [
    {
        "title": "Machine learning intern, Orion Robotics",
        "description": (
            "Built a grasp-success classifier in PyTorch for a warehouse picking arm and "
            "evaluated it on the team's benchmark. The attached report has the final numbers."
        ),
        "report": [
            "Orion Robotics grasp classifier: final report",
            "On the Kestrel-7 benchmark the classifier cut false grasp rejections from 9.1% "
            "to 3.4%, evaluated over 12,000 labeled grasp attempts.",
        ],
    },
    {
        "title": "Capstone project: Tidewater, a retrieval-augmented support assistant",
        "description": (
            "Built a support assistant that retrieves help-center articles and answers with an "
            "LLM, served with FastAPI in Python. Measured it on 120 hand-labeled questions "
            "and fixed the retrieval misses the error analysis found."
        ),
    },
    {
        "title": "Undergraduate research assistant, Cascade Vision Lab",
        "description": (
            "Fine-tuned object detection models in PyTorch for a campus wildlife-camera study "
            "and wrote the lab's weekly results summaries for non-specialist collaborators."
        ),
    },
    {
        "title": "Volunteer tutor, Eastside Library",
        "description": "Tutored middle schoolers in math on Saturdays.",
    },
]
CHOSEN = ("Orion", "Tidewater", "Cascade")
FACT = "3.4%"  # in the attached PDF only
OWN_ENTRIES = ("Brightwater", "Zephyr", "Lakeside")  # in the uploaded resume only

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    '<Override PartName="/word/numbering.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
    "</Types>"
)
PKG_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Target="word/document.xml" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/officeDocument"/></Relationships>'
)
DOC_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Target="styles.xml" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/styles"/>'
    '<Relationship Id="rId2" Target="numbering.xml" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/numbering"/>'
    "</Relationships>"
)


def _styles_xml(font: str) -> str:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><w:styles xmlns:w="{W_NS}">'
        "<w:docDefaults><w:rPrDefault><w:rPr>"
        f'<w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:cs="{font}" w:eastAsia="{font}"/>'
        '<w:sz w:val="21"/><w:szCs w:val="21"/>'
        "</w:rPr></w:rPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListBullet">'
        '<w:name w:val="List Bullet"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        "</w:style></w:styles>"
    )


NUMBERING_XML = (
    f'<?xml version="1.0" encoding="UTF-8"?><w:numbering xmlns:w="{W_NS}">'
    '<w:abstractNum w:abstractNumId="0">'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/>'
    '<w:lvlText w:val="&#x2022;"/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="360" w:hanging="180"/></w:pPr>'
    '<w:rPr><w:rFonts w:ascii="Symbol" w:hAnsi="Symbol" w:hint="default"/></w:rPr>'
    "</w:lvl></w:abstractNum>"
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>'
)


def para(
    text: str,
    *,
    bold: bool = False,
    size_pt: int | None = None,
    center: bool = False,
    bullet: bool = False,
) -> str:
    """One paragraph's WordprocessingML, with the w: prefix any .docx uses."""
    ppr = ['<w:spacing w:after="40"/>']
    if bullet:
        ppr.append('<w:pStyle w:val="ListBullet"/>')
    if center:
        ppr.append('<w:jc w:val="center"/>')
    rpr = []
    if bold:
        rpr.append("<w:b/>")
    if size_pt is not None:
        half_pts = size_pt * 2
        rpr.append(f'<w:sz w:val="{half_pts}"/><w:szCs w:val="{half_pts}"/>')
    rpr_xml = f"<w:rPr>{''.join(rpr)}</w:rPr>" if rpr else ""
    return (
        f"<w:p><w:pPr>{''.join(ppr)}</w:pPr>"
        f'<w:r>{rpr_xml}<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'
    )


def write_docx(path: Path, body_paras: list[str], *, font: str = FONT) -> Path:
    """Write a readable .docx with Styles, Numbering, US Letter size and 0.8"/0.7" margins."""
    sect = (
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1008" w:right="1152" w:bottom="1008" w:left="1152"/></w:sectPr>'
    )
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}">'
        f"<w:body>{''.join(body_paras)}{sect}</w:body></w:document>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", PKG_RELS)
        z.writestr("word/_rels/document.xml.rels", DOC_RELS)
        z.writestr("word/styles.xml", _styles_xml(font))
        z.writestr("word/numbering.xml", NUMBERING_XML)
        z.writestr("word/document.xml", doc_xml)
    return path


def append_paras(path: Path, body_paras: list[str]) -> None:
    """Add paragraphs to the end of an existing .docx's body, before its section settings."""
    with zipfile.ZipFile(path) as z:
        parts = {info: z.read(info) for info in z.infolist()}
    doc = next(info for info in parts if info.filename == "word/document.xml")
    xml = parts[doc].decode("utf-8")
    at = xml.rfind("<w:sectPr")
    if at == -1:
        at = xml.rfind("</w:body>")
    parts[doc] = (xml[:at] + "".join(body_paras) + xml[at:]).encode("utf-8")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for info, data in parts.items():
            z.writestr(info, data)


def make_upload(path: Path) -> Path:
    """A one-page resume in its own layout: Cambria, centered name, bold caps headings in the
    order education, experience, skills, and two experiences of its own."""
    paras = [
        para(NAME, bold=True, size_pt=16, center=True),
        para(f"Seattle, WA | {ACCOUNT_EMAIL} | (206) 555-0142", center=True),
        para("EDUCATION", bold=True),
        para("University of Washington, B.S. Computer Science, June 2025"),
        para("EXPERIENCE", bold=True),
        para("Brightwater Analytics, Data Analyst Intern (June 2023 - August 2023)", bold=True),
        para("Maintained the Zephyr reporting suite for 40 regional managers", bullet=True),
        para("Cut weekly report prep from four hours to one with SQL views", bullet=True),
        para("Lakeside Cafe, Barista (2021 - 2023)", bold=True),
        para("Trained six new hires on the espresso line", bullet=True),
        para("SKILLS", bold=True),
        para("Python, SQL, Excel, Tableau"),
    ]
    return write_docx(path, paras)


def make_pdf(source: Path, path: Path) -> Path:
    pages.render(source, path)
    return path


def make_report(path: Path, lines: list[str]) -> Path:
    source = path.with_suffix(".docx")
    write_docx(source, [para(text) for text in lines])
    return make_pdf(source, path)


def use_real_exporters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore the PDF exporters conftest.no_real_exporters clears for unit tests, or skip."""
    real = {"LibreOffice": pages.libreoffice, "Word": pages.word}
    monkeypatch.setattr(pages, "EXPORTERS", real)
    if not pages.available():
        pytest.skip("no PDF exporter: install Word or LibreOffice")


Upload = tuple[str, bytes] | str | None  # (name, bytes), SKIP, or None: never answered


def build_via_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    resume: Upload,
    letter: Upload = None,
    experiences: Sequence[dict] = EXPERIENCES,
    fields: Sequence[Field] = (RESUME_FIELD,),
    args: Sequence[str] = (),
) -> tuple[int, Path]:
    """Build job 1's packet via `job-pipeline apply 1 --account ...` with the real claude agent:
    the survey answered with the resume and letter uploads given (or skipped), the experiences,
    and a posting whose application form has the fields given."""
    profiles = tmp_path / "profiles"
    monkeypatch.setenv("JOB_PIPELINE_PROFILES", str(profiles))
    user = accounts.own_paths(profiles, {"email": ACCOUNT_EMAIL})
    user.prepare()

    survey = Onboarding(user.onboarding)
    survey.answer(
        "personal",
        {"name": NAME, "email": ACCOUNT_EMAIL, "city": "Seattle", "state": "WA"},
    )
    survey.answer(
        "education",
        {
            "college": "University of Washington",
            "majors": "Computer Science",
            "degree": "B.S.",
            "graduation": "June 2025",
        },
    )
    survey.answer("titles", ["ML Engineer"])
    for step_id, upload in (("resume", resume), ("cover_letter", letter)):
        if upload == SKIP:
            survey.skip(step_id)
        elif upload is not None:
            survey.save_file(step_id, *upload)
    if experiences:
        saved = []
        for item in experiences:
            files = []
            if "report" in item:
                report = make_report(tmp_path / "report.pdf", item["report"])
                files = [survey.save_attachment("Orion final report.pdf", report.read_bytes())]
            saved.append(
                {"title": item["title"], "description": item["description"], "files": files}
            )
        survey.answer("experiences", saved)

    with JobDB(user.db) as db:
        db.add(
            [
                Job(
                    "Acme",
                    "ML Engineer, Agents",
                    "https://acme.example/jobs/1",
                    category="ML Engineer",
                    source="greenhouse",
                    job_id="gh:1",
                    materials=["Resume"],
                )
            ],
            "2026-11-14",
        )
    sources = tmp_path / "sources.yaml"
    sources.write_text("Acme:\n  source: greenhouse\n  board: acme\n", encoding="utf-8")
    form = list(fields)
    monkeypatch.setattr(posting, "read", lambda row, entry: Posting(POSTING, form, "describe"))
    code = cli.main(
        [
            "apply",
            "1",
            "--account",
            ACCOUNT_EMAIL,
            "--sources",
            str(sources),
            "--timeout",
            "20",
            *args,
        ]
    )
    with JobDB(user.db, create=False) as db:
        packet = db.get(1)["packet"]
    return code, user.applications / packet


def document_text(folder: Path, name: str) -> str:
    """A saved document's text, printed when pytest runs with -s."""
    path = folder / name
    assert path.is_file(), f"expected {name} in {[p.name for p in folder.iterdir()]}"
    text = apply.docx_text(path)
    print(f"\n=== {path} ===\n{text}")
    return text


def notes_text(folder: Path) -> str:
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    print(f"\n=== notes.md ===\n{notes}")
    return notes


def resume_text(folder: Path) -> tuple[str, str]:
    """The saved resume's text and notes.md, printed when pytest runs with -s."""
    return document_text(folder, RESUME_FILE), notes_text(folder)


def ats_safe(path: Path) -> bool:
    """Whether a .docx body has no table, image or text box an ATS could trip on."""
    with zipfile.ZipFile(path) as z:
        body = z.read("word/document.xml").decode("utf-8", "replace")
    return not re.search(r"<w:(tbl|drawing|txbxContent)\b", body)

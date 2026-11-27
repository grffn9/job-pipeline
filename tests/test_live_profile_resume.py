"""The bundled profile-resume prompt run by a real agent: opt-in, never part of a normal run.

The other tests give apply.build a fake agent, so they show which prompt runs and what it is told,
not whether a real agent writes a good resume from the experiences. These build a survey packet
with `job-pipeline apply` and the real claude CLI (your login, so each run spends some of your
AI usage) in tmp_path and check the resume the agent saves. Run them with:

    JOB_PIPELINE_LIVE_AGENT=1 uv run python -m pytest tests/test_live_profile_resume.py -s

Word or LibreOffice must be installed: the build's one-page check needs one, and the PDF
fixtures are rendered with it. The checks cover what can be checked mechanically (whose facts
the resume holds, the template's fonts and section order, the page count); read the resume the
agent saved (its path is printed with -s) for how it reads.
"""

from __future__ import annotations

import os
import re
import shutil
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from job_pipeline import accounts, apply, cli, docx_page, pages, posting
from job_pipeline.db import JobDB
from job_pipeline.forms import Field
from job_pipeline.models import Job
from job_pipeline.onboarding import Onboarding
from job_pipeline.posting import Posting

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("JOB_PIPELINE_LIVE_AGENT"),
        reason="runs a real agent: set JOB_PIPELINE_LIVE_AGENT=1",
    ),
    pytest.mark.skipif(shutil.which("claude") is None, reason="the claude CLI isn't installed"),
]

ACCOUNT_EMAIL = "dana.whitfield@example.com"
FONT = "Cambria"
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

# What each source says, with names no one could guess, so the resume shows where it got them.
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


def _para(
    text: str,
    *,
    bold: bool = False,
    size_pt: int | None = None,
    center: bool = False,
    bullet: bool = False,
) -> str:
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


def _write_docx(path: Path, body_paras: list[str], *, font: str = FONT) -> Path:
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


def make_upload(path: Path) -> Path:
    """A one-page resume in its own layout: Cambria, centered name, bold caps headings in the
    order education, experience, skills, and two experiences of its own."""
    paras = [
        _para("Dana Whitfield", bold=True, size_pt=16, center=True),
        _para("Seattle, WA | dana.whitfield@example.com | (206) 555-0142", center=True),
        _para("EDUCATION", bold=True),
        _para("University of Washington, B.S. Computer Science, June 2025"),
        _para("EXPERIENCE", bold=True),
        _para("Brightwater Analytics, Data Analyst Intern (June 2023 - August 2023)", bold=True),
        _para("Maintained the Zephyr reporting suite for 40 regional managers", bullet=True),
        _para("Cut weekly report prep from four hours to one with SQL views", bullet=True),
        _para("Lakeside Cafe, Barista (2021 - 2023)", bold=True),
        _para("Trained six new hires on the espresso line", bullet=True),
        _para("SKILLS", bold=True),
        _para("Python, SQL, Excel, Tableau"),
    ]
    return _write_docx(path, paras)


def make_pdf(source: Path, path: Path) -> Path:
    pages.render(source, path)
    return path


def make_report(path: Path, lines: list[str]) -> Path:
    source = path.with_suffix(".docx")
    _write_docx(source, [_para(text) for text in lines])
    return make_pdf(source, path)


@pytest.fixture(autouse=True)
def renderer(monkeypatch):
    # conftest.no_real_exporters clears pages.EXPORTERS for unit tests; restore the real ones.
    real = {"LibreOffice": pages.libreoffice, "Word": pages.word}
    monkeypatch.setattr(pages, "EXPORTERS", real)
    if not pages.available():
        pytest.skip("no PDF exporter: install Word or LibreOffice")


def build_via_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upload: tuple[str, bytes],
    with_experiences=True,
) -> tuple[int, Path]:
    """Build job 1's packet via `job-pipeline apply 1 --account ...` with the real claude agent."""
    profiles = tmp_path / "profiles"
    monkeypatch.setenv("JOB_PIPELINE_PROFILES", str(profiles))
    user = accounts.own_paths(profiles, {"email": ACCOUNT_EMAIL})
    user.prepare()

    survey = Onboarding(user.onboarding)
    survey.answer(
        "personal",
        {"name": "Dana Whitfield", "email": ACCOUNT_EMAIL, "city": "Seattle", "state": "WA"},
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
    survey.save_file("resume", *upload)
    if with_experiences:
        saved = []
        for item in EXPERIENCES:
            files = []
            if "report" in item:
                report = make_report(tmp_path / "report.pdf", item["report"])
                files = [survey.save_attachment("Orion final report.pdf", report.read_bytes())]
            saved.append(
                {
                    "title": item["title"],
                    "description": item["description"],
                    "files": files,
                }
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
    monkeypatch.setattr(
        posting,
        "read",
        lambda row, entry: Posting(
            POSTING, [Field("Resume/CV", "file", True, "resume")], "describe"
        ),
    )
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
        ]
    )
    with JobDB(user.db, create=False) as db:
        packet = db.get(1)["packet"]
    return code, user.applications / packet


def resume_text(folder: Path) -> tuple[str, str]:
    """The saved resume's text and notes.md, printed when pytest runs with -s."""
    path = folder / "Dana_Whitfield_Resume.docx"
    assert path.is_file(), f"expected {path.name} in {[p.name for p in folder.iterdir()]}"
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    text = apply.docx_text(path)
    print(f"\n=== {path} ===\n{text}\n=== notes.md ===\n{notes}")
    return text, notes


def test_a_docx_upload_is_the_layout_and_the_experiences_are_the_content(tmp_path, monkeypatch):
    upload = make_upload(tmp_path / "CV.docx")
    code, folder = build_via_cli(tmp_path, monkeypatch, ("CV.docx", upload.read_bytes()))
    assert code == 0
    text, notes = resume_text(folder)

    used = [name for name in CHOSEN if name in text]
    assert len(used) >= 2, f"the resume should be written from the experiences:\n{text}"
    assert [name for name in OWN_ENTRIES if name in text] == [], (
        f"the upload's own experience entries were carried over:\n{text}"
    )
    assert FACT in text, f"a fact from the attached PDF should show up:\n{text}"
    assert "Dana Whitfield" in text and ACCOUNT_EMAIL in text
    assert "University of Washington" in text

    headings = [text.upper().find(h) for h in ("EDUCATION", "EXPERIENCE", "SKILLS")]
    assert -1 not in headings and headings == sorted(headings), f"section order:\n{text}"
    saved = folder / "Dana_Whitfield_Resume.docx"
    fonts = {
        run.get("font")
        for block in docx_page.read(saved)["blocks"]
        for run in block.get("runs", [])
    }
    assert FONT in fonts, f"the template's font ({FONT}) should carry over; got {fonts}"
    assert "One-page check: resume 1 page" in notes
    assert pages.count(saved).pages == 1


def test_a_pdf_upload_gives_a_standard_layout_styled_after_it(tmp_path, monkeypatch):
    upload = make_pdf(make_upload(tmp_path / "CV.docx"), tmp_path / "CV.pdf")
    code, folder = build_via_cli(tmp_path, monkeypatch, ("CV.pdf", upload.read_bytes()))
    assert code == 0
    text, notes = resume_text(folder)

    assert len([name for name in CHOSEN if name in text]) >= 2, text
    assert [name for name in OWN_ENTRIES if name in text] == [], text
    assert FACT in text, f"a fact from the attached PDF should show up:\n{text}"
    assert "Dana Whitfield" in text
    assert "University of Washington" in text
    saved = folder / "Dana_Whitfield_Resume.docx"
    with zipfile.ZipFile(saved) as z:
        body = z.read("word/document.xml").decode("utf-8", "replace")
    assert not re.search(r"<w:(tbl|drawing|txbxContent)\b", body), "ATS-safe: no table or image"
    assert "One-page check: resume 1 page" in notes
    assert pages.count(saved).pages == 1


def test_a_survey_without_experiences_tailors_the_uploads_own_content(tmp_path, monkeypatch):
    upload = make_upload(tmp_path / "CV.docx")
    code, folder = build_via_cli(
        tmp_path, monkeypatch, ("CV.docx", upload.read_bytes()), with_experiences=False
    )
    assert code == 0
    text, notes = resume_text(folder)

    assert any(name in text for name in OWN_ENTRIES), f"the upload's content is the source:\n{text}"
    assert not any(name in text for name in CHOSEN), text
    assert "Dana Whitfield" in text
    assert "One-page check: resume 1 page" in notes
    assert pages.count(folder / "Dana_Whitfield_Resume.docx").pages == 1

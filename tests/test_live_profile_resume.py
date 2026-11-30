"""The bundled profile-resume prompt run by a real agent: opt-in, never part of a normal run.

The other tests give apply.build a fake agent, so they show which prompt runs and what it is told,
not whether a real agent writes a good resume from the experiences. These build a survey packet
with `job-pipeline apply` and the real claude CLI (your login, so each run spends some of your
AI usage) in tmp_path and check the resume the agent saves. Run them with:

    JOB_PIPELINE_LIVE_AGENT=1 uv run python -m pytest tests/test_live_profile_resume.py -s

Word or LibreOffice must be installed: the build's one-page check needs one, and the PDF
fixtures are rendered with it. The checks cover what can be checked mechanically (whose facts
the resume holds, the template's fonts and section order, the page count); read the resume the
agent saved (its path is printed with -s) for how it reads. The setup they share is in
live_agent.py; test_live_profile_cover_letter.py checks the letter and essay answers.
"""

from __future__ import annotations

import pytest
from live_agent import (
    ACCOUNT_EMAIL,
    CHOSEN,
    FACT,
    FONT,
    LIVE,
    NAME,
    OWN_ENTRIES,
    RESUME_FILE,
    SKIP,
    append_paras,
    ats_safe,
    build_via_cli,
    make_pdf,
    make_upload,
    para,
    resume_text,
    use_real_exporters,
)

from job_pipeline import apply, docx_page, pages

pytestmark = LIVE


@pytest.fixture(autouse=True)
def renderer(monkeypatch):
    use_real_exporters(monkeypatch)


def test_a_docx_upload_is_the_layout_and_the_experiences_are_the_content(tmp_path, monkeypatch):
    upload = make_upload(tmp_path / "CV.docx")
    code, folder = build_via_cli(tmp_path, monkeypatch, resume=("CV.docx", upload.read_bytes()))
    assert code == 0
    text, notes = resume_text(folder)

    used = [name for name in CHOSEN if name in text]
    assert len(used) >= 2, f"the resume should be written from the experiences:\n{text}"
    assert [name for name in OWN_ENTRIES if name in text] == [], (
        f"the upload's own experience entries were carried over:\n{text}"
    )
    assert FACT in text, f"a fact from the attached PDF should show up:\n{text}"
    assert NAME in text and ACCOUNT_EMAIL in text
    assert "University of Washington" in text

    headings = [text.upper().find(h) for h in ("EDUCATION", "EXPERIENCE", "SKILLS")]
    assert -1 not in headings and headings == sorted(headings), f"section order:\n{text}"
    saved = folder / RESUME_FILE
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
    code, folder = build_via_cli(tmp_path, monkeypatch, resume=("CV.pdf", upload.read_bytes()))
    assert code == 0
    text, notes = resume_text(folder)

    assert len([name for name in CHOSEN if name in text]) >= 2, text
    assert [name for name in OWN_ENTRIES if name in text] == [], text
    assert FACT in text, f"a fact from the attached PDF should show up:\n{text}"
    assert NAME in text
    assert "University of Washington" in text
    saved = folder / RESUME_FILE
    assert ats_safe(saved), "ATS-safe: no table or image"
    assert "One-page check: resume 1 page" in notes
    assert pages.count(saved).pages == 1


def test_a_survey_without_experiences_tailors_the_uploads_own_content(tmp_path, monkeypatch):
    upload = make_upload(tmp_path / "CV.docx")
    code, folder = build_via_cli(
        tmp_path, monkeypatch, resume=("CV.docx", upload.read_bytes()), experiences=()
    )
    assert code == 0
    text, notes = resume_text(folder)

    assert any(name in text for name in OWN_ENTRIES), f"the upload's content is the source:\n{text}"
    assert not any(name in text for name in CHOSEN), text
    assert NAME in text
    assert "One-page check: resume 1 page" in notes
    assert pages.count(folder / RESUME_FILE).pages == 1


def test_a_skipped_resume_upload_gives_the_standard_layout_from_the_survey_answers(
    tmp_path, monkeypatch
):
    code, folder = build_via_cli(tmp_path, monkeypatch, resume=SKIP)
    assert code == 0
    text, notes = resume_text(folder)

    assert len([name for name in CHOSEN if name in text]) >= 2, text
    assert FACT in text, f"a fact from the attached PDF should show up:\n{text}"
    # the header and education come from setup-answers.json's personal and education answers
    assert NAME in text and ACCOUNT_EMAIL in text
    assert "Seattle" in text, f"the contact line should give the basics' city:\n{text}"
    assert "University of Washington" in text and "Computer Science" in text
    upper = text.upper()
    assert all(h in upper for h in ("EXPERIENCE", "EDUCATION", "SKILLS")), text
    saved = folder / RESUME_FILE
    assert ats_safe(saved), "the standard layout is ATS-safe: no table or image"
    assert "One-page check: resume 1 page" in notes
    assert pages.count(saved).pages == 1


# A first draft is padded with these until it runs over, so the real fit pass has to trim it.
PADDING = [
    f"Course project ({code}): {what}"
    for code, what in [
        ("CSE 312", "implemented a Bloom filter and measured its false-positive rate"),
        ("CSE 332", "built a concurrent hash map and benchmarked lock striping"),
        ("CSE 333", "wrote a multithreaded HTTP server in C with a file cache"),
        ("CSE 344", "designed a SQL schema and query plans for a flight-booking service"),
        ("CSE 351", "wrote a cache simulator and compared replacement policies"),
        ("CSE 401", "built a compiler for a Java subset targeting x86-64"),
        ("CSE 403", "led sprint planning for a five-person course-registration app"),
        ("CSE 421", "implemented max-flow algorithms and compared their running times"),
        ("CSE 444", "built a B-tree index and a buffer pool for a teaching database"),
        ("CSE 446", "trained logistic regression and SVM baselines on census data"),
        ("CSE 447", "trained an n-gram language model and measured its perplexity"),
        ("CSE 451", "added a copy-on-write fork and demand paging to a teaching kernel"),
        ("CSE 455", "built an image-stitching pipeline with SIFT features and RANSAC"),
        ("CSE 457", "wrote a ray tracer with soft shadows and texture mapping"),
        ("CSE 461", "implemented a reliable transport protocol over UDP"),
        ("CSE 473", "wrote a Pacman agent with minimax and expectimax search"),
        ("CSE 481", "built an accessibility checker for course web pages"),
        ("CSE 484", "found and patched buffer overflows in a sample web server"),
        ("CSE 490", "trained a small vision transformer on CIFAR-10"),
        ("STAT 391", "fit hierarchical models to campus bike-share ride counts"),
        ("MATH 308", "wrote a sparse linear solver and compared it to NumPy"),
        ("INFO 340", "built a React dashboard for a student food bank"),
        ("HCDE 318", "ran usability studies on a bus-arrival kiosk prototype"),
        ("ECE 271", "designed a pipelined RISC-V core on an FPGA"),
        ("AMATH 301", "simulated predator-prey dynamics with Runge-Kutta solvers"),
        ("CSE 452", "built a fault-tolerant key-value store with Paxos"),
        ("CSE 490G", "trained a GAN on handwritten digits and tuned its stability"),
        ("CSE 427", "implemented sequence alignment for protein families"),
        ("CSE 442", "built interactive D3 charts of city transit delays"),
        ("CSE 440", "designed a mobile app for shared grocery lists"),
    ]
]


def test_a_draft_that_runs_over_one_page_is_fitted_by_a_second_run(tmp_path, monkeypatch):
    real = apply._Job._asking_run
    drafted: list[int] = []

    def padded_first_draft(self, kind, prompt_name, output, resume=None):
        start = real(self, kind, prompt_name, output, resume)
        if kind == "resume":
            path = self.folder / output
            heading = [para("ADDITIONAL COURSEWORK", bold=True)]
            append_paras(path, heading + [para(f"• {line}") for line in PADDING])
            drafted.append(pages.count(path).pages)
        return start

    monkeypatch.setattr(apply._Job, "_asking_run", padded_first_draft)
    upload = make_upload(tmp_path / "CV.docx")
    code, folder = build_via_cli(tmp_path, monkeypatch, resume=("CV.docx", upload.read_bytes()))
    assert drafted and drafted[0] >= 2, f"the padded first draft should run over: {drafted}"
    assert code == 0
    text, notes = resume_text(folder)

    assert "One-page check: resume 1 page after a second run to fit it" in notes, notes
    saved = folder / RESUME_FILE
    assert pages.count(saved).pages == 1
    # the fit trims the weakest lines first: the experiences and their facts stay
    assert len([name for name in CHOSEN if name in text]) >= 2, text
    assert FACT in text, text
    assert NAME in text and "University of Washington" in text

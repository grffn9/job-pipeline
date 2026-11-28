"""The bundled profile-cover-letter prompt run by a real agent: opt-in, never part of a normal run.

Like test_live_profile_resume.py (whose applicant, posting and experiences they share, from
live_agent.py), these build a survey packet with `job-pipeline apply` and the real claude CLI
(your login, so each run spends some of your AI usage) in tmp_path, then check the cover letter
or the essay answers (`--essays`) the agent saves. Run them with:

    JOB_PIPELINE_LIVE_AGENT=1 uv run python -m pytest tests/test_live_profile_cover_letter.py -s

Word or LibreOffice must be installed for the one-page check. The checks cover what can be
checked mechanically (whose stories the letter tells, its greeting and sign-off, the page count,
each answer's length); read what the agent saved (printed with -s) for how it reads.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from live_agent import (
    CHOSEN,
    FACT,
    LETTER_FIELD,
    LETTER_FILE,
    LIVE,
    NAME,
    RESUME_FIELD,
    SKIP,
    ats_safe,
    build_via_cli,
    document_text,
    make_upload,
    notes_text,
    para,
    use_real_exporters,
    write_docx,
)

from job_pipeline import forms, pages

pytestmark = LIVE

# What only the uploaded letter says, so a letter that copies its content shows it.
OWN_STORIES = ("Fernwood", "Quillon", "empty truck miles")
GREETING, SIGN_OFF = "Hello", "Warm regards"  # the upload's, where the standard style differs
STOCK = ("I am writing to apply", "thrilled to apply", "passionate about", "\u2014")


@pytest.fixture(autouse=True)
def renderer(monkeypatch):
    use_real_exporters(monkeypatch)


def make_letter_upload(path: Path) -> Path:
    """A one-page letter in its own voice: an informal greeting and sign-off, short paragraphs,
    and stories (Fernwood, Quillon) that appear nowhere else."""
    paras = [
        para(NAME, bold=True),
        para("Seattle, WA | dana.whitfield@example.com"),
        para(""),
        para("March 3, 2025"),
        para(""),
        para(f"{GREETING} Fernwood team,"),
        para(""),
        para(
            "Your route-planning team's push to cut empty truck miles is why I'm applying for "
            "the Data Analyst role at Fernwood Logistics."
        ),
        para(""),
        para(
            "Last summer I rebuilt the Quillon dashboard that 40 regional managers open every "
            "Monday. I replaced its hand-built spreadsheets with SQL views, and the weekly "
            "refresh went from four hours to one."
        ),
        para(""),
        para(
            "I'd like to bring that same habit of measuring first to your planning work. Thanks "
            "for reading, and I'd be glad to talk."
        ),
        para(""),
        para(f"{SIGN_OFF},"),
        para(NAME),
    ]
    return write_docx(path, paras)


def letter_build(tmp_path, monkeypatch, *, letter, **kwargs):
    upload = make_upload(tmp_path / "CV.docx")
    return build_via_cli(
        tmp_path,
        monkeypatch,
        resume=("CV.docx", upload.read_bytes()),
        letter=letter,
        **kwargs,
    )


def test_a_letter_upload_is_the_style_and_the_experiences_are_the_content(tmp_path, monkeypatch):
    upload = make_letter_upload(tmp_path / "Letter.docx")
    code, folder = letter_build(
        tmp_path,
        monkeypatch,
        letter=("Letter.docx", upload.read_bytes()),
        fields=(RESUME_FIELD, LETTER_FIELD),
    )
    assert code == 0
    text = document_text(folder, LETTER_FILE)
    notes = notes_text(folder)

    assert any(name in text for name in CHOSEN), f"the letter tells the experiences:\n{text}"
    assert [s for s in OWN_STORIES if s in text] == [], f"the upload's content was copied:\n{text}"
    assert "Acme" in text and NAME in text
    assert SIGN_OFF in text, f"the upload's sign-off should carry over:\n{text}"
    assert "Sincerely" not in text, f"the standard sign-off replaced the upload's:\n{text}"
    assert [s for s in STOCK if s in text] == [], f"stock phrasing:\n{text}"
    assert "cover letter 1 page" in notes
    assert pages.count(folder / LETTER_FILE).pages == 1


def test_a_skipped_letter_upload_gets_the_standard_style(tmp_path, monkeypatch):
    code, folder = letter_build(
        tmp_path, monkeypatch, letter=SKIP, fields=(RESUME_FIELD, LETTER_FIELD)
    )
    assert code == 0
    text = document_text(folder, LETTER_FILE)
    notes = notes_text(folder)

    assert any(name in text for name in CHOSEN), f"the letter tells the experiences:\n{text}"
    assert "Acme" in text and NAME in text
    assert "Dear Hiring Manager" in text, f"the standard greeting:\n{text}"
    assert "Sincerely" in text, f"the standard sign-off:\n{text}"
    assert [s for s in STOCK if s in text] == [], f"stock phrasing:\n{text}"
    assert ats_safe(folder / LETTER_FILE), "the standard style has no table or image"
    assert "cover letter 1 page" in notes
    assert pages.count(folder / LETTER_FILE).pages == 1


WHY = forms.Field("Why do you want to work at Acme?", "long", True, "question_1", "150 words max.")
STORY = forms.Field(
    "Tell us about a time an evaluation result changed how you built something.",
    "long",
    True,
    "question_2",
)
SPONSOR = forms.Field(  # a required form question that isn't an essay: never drafted
    "Will you now or in the future require visa sponsorship?", "short", True, "question_3"
)
_DRAFT_RE = re.compile(r"^(`{3,})text\n(.*?)\n\1$", re.S | re.M)


def test_essays_are_drafted_from_the_experiences_in_questions_mode(tmp_path, monkeypatch):
    fields = (RESUME_FIELD, WHY, STORY, SPONSOR)
    assert [f for f in fields if forms.is_essay(f)] == [WHY, STORY]
    assert forms.answer_limit(WHY) == (150, "words")
    upload = make_letter_upload(tmp_path / "Letter.docx")
    code, folder = letter_build(
        tmp_path,
        monkeypatch,
        letter=("Letter.docx", upload.read_bytes()),
        fields=fields,
        args=["--essays"],
    )
    assert code == 0
    answers = (folder / "answers.md").read_text(encoding="utf-8")
    print(f"\n=== {folder / 'answers.md'} ===\n{answers}")

    assert not (folder / LETTER_FILE).exists(), "the form asks for no letter, so none is written"
    drafts = [m[2].strip() for m in _DRAFT_RE.finditer(answers)]
    assert len(drafts) == 2 and all(drafts), f"a draft for each essay question:\n{answers}"
    why, story = drafts
    assert len(why.split()) <= 150, f"the first answer runs over its limit:\n{why}"
    assert "Acme" in why
    assert any(name in story for name in CHOSEN) or FACT in story, (
        f"the story should come from the experiences:\n{story}"
    )
    assert [s for s in OWN_STORIES if s in answers] == [], "the upload is for tone only"
    assert "sponsorship" not in answers.lower(), "only the essay questions are drafted"

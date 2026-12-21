"""The one-page check with the real LibreOffice, which production relies on.

Skipped where soffice isn't installed. The Image workflow runs this file inside the image it just
built with JOB_PIPELINE_REQUIRE_LIBREOFFICE=1, where a missing soffice fails instead.
"""

import os

import pytest
import test_apply_build
from test_apply_build import FakeRunner, Run, notes_of, write_docx

from job_pipeline import pages

pytestmark = pytest.mark.skipif(
    not pages.INSTALLED[pages.libreoffice]()
    and not os.environ.get("JOB_PIPELINE_REQUIRE_LIBREOFFICE"),
    reason="LibreOffice isn't installed",
)

env = test_apply_build.env  # its job, resume sources and canned posting
PAGE_BREAK = '</w:t><w:br w:type="page"/><w:t>'
TWO_PAGES = ("Jane Doe", f"Built agents{PAGE_BREAK}at Acme.")


@pytest.fixture(autouse=True)
def no_real_exporters(monkeypatch):
    """Opts out of conftest's fixture of this name: the real LibreOffice, and never Word."""
    monkeypatch.setattr(pages, "EXPORTERS", {"LibreOffice": pages.libreoffice})


@pytest.mark.parametrize("paragraphs, count", [(("Jane Doe",), 1), (TWO_PAGES, 2)])
def test_libreoffice_renders_a_docx_whose_pages_are_counted(tmp_path, paragraphs, count):
    src = write_docx(tmp_path / "document.docx", paragraphs)
    out = tmp_path / "out"
    out.mkdir()
    pdf = pages.libreoffice(src, out)
    assert pdf == out / "document.pdf"
    assert pages.pdf_pages(pdf) == count


def test_apply_notes_the_page_count_libreoffice_gives(env):
    """Everything in Apply's check but the agent: a resume over a page is sent back to be
    fitted, then notes.md gives the fitted one's count."""
    out, runner = env.build(FakeRunner([Run(paragraphs=TWO_PAGES), Run()]))
    assert out.status == "built", out.message
    assert "- One-page check: resume 1 page after a second run to fit it (LibreOffice)" in (
        notes_of(env)
    )
    assert "runs to 2 pages" in runner.prompts[1]

"""The one-page check with the real LibreOffice, which production relies on.

Skipped where soffice isn't installed. The Image workflow runs this file inside the image it just
built with JOB_PIPELINE_REQUIRE_LIBREOFFICE=1, where a missing soffice fails instead.
"""

import os
import re
import zipfile

import pytest
import test_apply_build
from pypdf import PdfReader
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


@pytest.fixture
def full_page(tmp_path) -> tuple[str, ...]:
    """The paragraphs that fill one page as LibreOffice lays it out here."""
    src = write_docx(tmp_path / "long.docx", [f"Line {n}" for n in range(1, 201)])
    out = tmp_path / "long"
    out.mkdir()
    first = PdfReader(pages.libreoffice(src, out)).pages[0].extract_text()
    last = max(int(n) for n in re.findall(r"Line (\d+)", first))
    return tuple(f"Line {n}" for n in range(1, last + 1))


def test_apply_notes_the_page_count_libreoffice_gives(env, full_page):
    """Everything in Apply's check but the agent: a resume over a page is sent back to be
    fitted, then notes.md gives the fitted one's count."""
    out, runner = env.build(FakeRunner([Run(paragraphs=TWO_PAGES), Run(paragraphs=full_page)]))
    assert out.status == "built", out.message
    assert "- One-page check: resume 1 page after a second run to fit it (LibreOffice)" in (
        notes_of(env)
    )
    assert "runs to 2 pages" in runner.prompts[1]


def test_a_short_resume_is_measured_and_filled(env, full_page):
    out, runner = env.build(FakeRunner([Run(), Run(paragraphs=full_page)]))
    assert out.status == "built", out.message
    assert len(runner.calls) == 2 and "inches empty at the bottom" in runner.prompts[1]
    assert "resume 1 page after a second run to fill it (LibreOffice)" in notes_of(env)
    assert not any("empty" in f for f in out.flags)


def test_google_docs_bullets_take_the_line_height_word_gives_them(tmp_path):
    """A Google Docs bullet names Noto Sans Symbols, which has no such character: Word draws it in
    Times New Roman, so it must take exactly the room a bullet that names that font does."""
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'

    def lowest(font: str) -> float:
        src = write_docx(tmp_path / "plain.docx", ["Built agents at Acme."] * 20)
        made = tmp_path / f"{font}.docx"
        with zipfile.ZipFile(src) as z, zipfile.ZipFile(made, "w") as out:
            for name in z.namelist():
                data = z.read(name).decode()
                if name == "[Content_Types].xml":
                    data = data.replace(
                        "</Types>",
                        '<Override PartName="/word/numbering.xml" ContentType="application/vnd.'
                        'openxmlformats-officedocument.wordprocessingml.numbering+xml"/></Types>',
                    )
                numbered = '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/>'
                out.writestr(name, data.replace("<w:p>", f"{numbered}</w:numPr></w:pPr>"))
            out.writestr(
                "word/_rels/document.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
                'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships/numbering" Target="numbering.xml"/>'
                "</Relationships>",
            )
            out.writestr(
                "word/numbering.xml",
                f'<w:numbering {w}><w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0">'
                '<w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="●"/><w:rPr>'
                f'<w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:cs="{font}"/></w:rPr></w:lvl>'
                '</w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
                "</w:numbering>",
            )
        rendered = pages.count(made)
        assert rendered.lines == 20
        return rendered.space

    assert lowest("Noto Sans Symbols") == pytest.approx(lowest("Times New Roman"), abs=0.01)


# ---------------------------------------------------------------- the image's stand-in fonts

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
TEXT = (
    "Built a Python service that reads 1,250 inspection reports a week, and cut the time to file "
    "each one from 40 minutes to 6 (measured over 8 weeks)",
    "Led a four-person team; wrote the C#/.NET prototype, its tests & the “how-to” guide",
    "Presented the results to about 50 engineers at Example University’s spring symposium, then "
    "trained two staff members to run it — KQL, SQL, JavaScript, Docker, AWS",
)


def resume_in(path, font: str):
    """A page of fictional bullets in font, plain, bold and italic, as Word saves its own."""

    def para(text: str, style: str) -> str:
        rpr = (
            f'<w:rPr><w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:cs="{font}"/>{style}'
            '<w:sz w:val="22"/></w:rPr>'
        )
        return (
            '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:spacing '
            f'w:before="0" w:after="0" w:line="252" w:lineRule="auto"/>{rpr}</w:pPr>'
            f"<w:r>{rpr}<w:t>{text.replace('&', '&amp;')}</w:t></w:r></w:p>"
        )

    body = "".join(para(t, style) for style in ("", "<w:b/>", "<w:i/>") for t in TEXT * 2)
    ns = "http://schemas.openxmlformats.org"
    kind = "application/vnd.openxmlformats-officedocument.wordprocessingml"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            f'<Types xmlns="{ns}/package/2006/content-types"><Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Override PartName="/word/document.xml" ContentType="{kind}.document.main+xml"/>'
            f'<Override PartName="/word/numbering.xml" ContentType="{kind}.numbering+xml"/>'
            "</Types>",
        )
        for part, rel, target in (
            ("_rels/.rels", "officeDocument", "word/document.xml"),
            ("word/_rels/document.xml.rels", "numbering", "numbering.xml"),
        ):
            z.writestr(
                part,
                f'<Relationships xmlns="{ns}/package/2006/relationships"><Relationship Id="rId1" '
                f'Type="{ns}/officeDocument/2006/relationships/{rel}" Target="{target}"/>'
                "</Relationships>",
            )
        z.writestr(
            "word/document.xml",
            f'<w:document {W}><w:body>{body}<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar '
            'w:top="720" w:right="720" w:bottom="720" w:left="720" w:header="0" w:footer="0" '
            'w:gutter="0"/></w:sectPr></w:body></w:document>',
        )
        z.writestr(
            "word/numbering.xml",
            f'<w:numbering {W}><w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start '
            'w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="\uf0b7"/><w:pPr><w:ind '
            'w:left="720" w:hanging="360"/></w:pPr><w:rPr><w:rFonts w:ascii="Symbol" '
            'w:hAnsi="Symbol"/></w:rPr></w:lvl></w:abstractNum><w:num w:numId="1">'
            '<w:abstractNumId w:val="0"/></w:num></w:numbering>',
        )
    return path


@pytest.fixture
def stand_ins():
    if not pages._has_symbol():
        if os.environ.get("JOB_PIPELINE_REQUIRE_LIBREOFFICE"):
            pytest.fail("the image has no stand-in fonts")
        pytest.skip("only the image has the stand-in fonts")


# What Word gives for resume_in, on Windows with Microsoft's own fonts: lines, inches left empty.
IN_WORD = {
    "Garamond": (30, 4.24),
    "Cambria": (30, 4.25),
    "Georgia": (30, 4.33),
    "Calibri": (30, 4.03),
    "Arial": (30, 4.32),
    "Times New Roman": (30, 4.31),
}


@pytest.mark.parametrize("font", IN_WORD)
def test_a_resume_measures_as_word_measures_it(tmp_path, stand_ins, font):
    lines, space = IN_WORD[font]
    found = pages.count(resume_in(tmp_path / "resume.docx", font))
    assert (found.pages, found.lines, found.unmatched) == (1, lines, ())
    assert found.space == pytest.approx(space, abs=0.04)


def test_a_font_with_no_match_is_named(tmp_path, stand_ins):
    found = pages.count(resume_in(tmp_path / "resume.docx", "No Such Serif"))
    assert found.unmatched == ("No Such Serif",)

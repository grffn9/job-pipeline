"""Field conventions: CV vs. resume, section order and page handling for the artist, electrician
and computer scientist personas, checked on documents standing in for the AI's output."""

import zipfile
from xml.sax.saxutils import escape

import pytest

from job_pipeline import apply, field_conventions

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
TYPES = (
    '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
    'content-types"><Default Extension="xml" ContentType="application/xml"/><Override '
    'PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
    'wordprocessingml.document.main+xml"/></Types>'
)

ARTIST = {
    "fields": ["Creative, Arts & Media"],
    "links": {"portfolio": "https://ada.art", "exhibitions": "https://gallery.com/show"},
}
ELECTRICIAN = {
    "fields": ["Skilled Trades & Construction"],
    "education": {
        "licenses": "Journeyman Electrician #4821, OSHA-30",
        "apprenticeships": "5-year IBEW inside wireman apprenticeship",
    },
}
SCIENTIST = {"fields": ["Research"], "education": {"majors": "Computer Science"}}


def mocked_ai_docx(tmp_path, headings, pages=1, name="out.docx"):
    """What the AI would save: each heading then a line, spread over `pages` pages."""
    paras = []
    per_page = max(1, len(headings) // pages)
    for i, heading in enumerate(headings):
        brk = "<w:pageBreakBefore/>" if i and i % per_page == 0 and i // per_page < pages else ""
        paras.append(f"<w:p><w:pPr>{brk}</w:pPr><w:r><w:t>{escape(heading)}</w:t></w:r></w:p>")
        paras.append("<w:p><w:r><w:t>An entry for this section, one line long.</w:t></w:r></w:p>")
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", TYPES)
        z.writestr(
            "word/document.xml", f"<w:document {W}><w:body>{''.join(paras)}</w:body></w:document>"
        )
    return path


def test_artist_gets_portfolio_led_resume():
    conv = field_conventions.for_answers(ARTIST)
    assert (conv.layout, conv.document) == ("portfolio-led", "resume")
    assert conv.sections[:3] == ("Portfolio", "Exhibitions", "Experience")


def test_electrician_gets_licenses_first_one_page_resume():
    conv = field_conventions.for_answers(ELECTRICIAN)
    assert (conv.layout, conv.document, conv.max_pages) == ("licenses-first", "resume", 1)
    assert conv.sections[0] == "Licenses"
    assert conv.sections.index("Apprenticeships") < conv.sections.index("Experience")


def test_computer_scientist_gets_multipage_cv():
    conv = field_conventions.for_answers(SCIENTIST)
    assert (conv.layout, conv.document) == ("academic", "CV")
    assert conv.multipage and conv.max_pages is None


@pytest.mark.parametrize(
    "field",
    ["Software Engineering", "Data Science & Analytics", "Hardware & Electrical Engineering"],
)
def test_other_fields_keep_the_one_page_resume(field):
    conv = field_conventions.for_answers({"fields": [field]})
    assert (conv.layout, conv.document, conv.max_pages) == ("standard", "resume", 1)


def test_artist_document_leads_with_portfolio(tmp_path):
    conv = field_conventions.for_answers(ARTIST)
    good = mocked_ai_docx(tmp_path, ["Portfolio", "Exhibitions", "Experience", "Education"])
    assert field_conventions.check_document(good, conv)["ok"]
    bad = mocked_ai_docx(tmp_path, ["Experience", "Portfolio", "Exhibitions"], name="bad.docx")
    checked = field_conventions.check_document(bad, conv)
    assert not checked["ok"] and "out of order" in checked["violations"][0]


def test_electrician_document_leads_with_licenses_and_stays_one_page(tmp_path):
    conv = field_conventions.for_answers(ELECTRICIAN)
    good = mocked_ai_docx(tmp_path, ["Licenses", "Apprenticeships", "Experience", "Education"])
    assert field_conventions.check_document(good, conv)["ok"]
    wrong = mocked_ai_docx(tmp_path, ["Experience", "Licenses"], name="wrong.docx")
    assert not field_conventions.check_document(wrong, conv)["ok"]
    long = mocked_ai_docx(tmp_path, ["Licenses", "Experience"], pages=2, name="long.docx")
    checked = field_conventions.check_document(long, conv)
    assert checked["pages"] == 2 and "page count 2 exceeds limit of 1" in checked["violations"]


def test_computer_scientist_cv_may_run_many_pages(tmp_path):
    conv = field_conventions.for_answers(SCIENTIST)
    cv = mocked_ai_docx(
        tmp_path,
        ["Education", "Research Experience", "Publications", "Teaching", "Skills"],
        pages=3,
    )
    checked = field_conventions.check_document(cv, conv)
    assert checked["ok"] and checked["pages"] == 3
    assert checked["sections"] == [
        "Education",
        "Research Experience",
        "Publications",
        "Teaching",
        "Skills",
    ]


def test_run_note_gives_the_prompt_the_field_and_survey_fields():
    for answers, words in (
        (ARTIST, ("Creative, Arts & Media", "https://ada.art", "Portfolio > Exhibitions")),
        (ELECTRICIAN, ("Skilled Trades", "Journeyman Electrician #4821", "Licenses >", "IBEW")),
        (SCIENTIST, ("Research", "a CV, not a resume", "no page limit")),
    ):
        conv = field_conventions.for_answers(answers)
        note = apply.run_note(
            "resume",
            output="Acme_Resume.docx",
            conventions=field_conventions.guidance(conv, answers),
            page_limit=conv.max_pages,
        )
        for word in words:
            assert word in note


def test_run_note_one_page_rule_follows_the_limit():
    plain = apply.run_note("resume", output="r.docx")
    assert "over one page" in plain and "Field conventions" not in plain
    cv = apply.run_note("resume", output="r.docx", page_limit=None)
    assert "over one page" not in cv
    two = apply.run_note("resume", output="r.docx", pages=3, page_limit=2)
    assert "fit on 2 pages" in two


@pytest.mark.parametrize(
    "field", ["Trading & Markets", "Artificial Intelligence", "Software Architecture"]
)
def test_a_field_only_matches_on_whole_words(field):
    assert field_conventions.for_answers({"fields": [field]}).layout == "standard"


def test_a_portfolio_link_does_not_override_a_listed_non_creative_field():
    answers = {"fields": ["Software Engineering"], "links": {"portfolio": "https://x.dev"}}
    conv = field_conventions.for_answers(answers)
    assert (conv.layout, conv.document, conv.max_pages) == ("standard", "resume", 1)
    assert conv.sections[0] != "Portfolio"
    licensed = {"fields": ["Finance & Banking"], "education": {"licenses": "Series 7"}}
    assert field_conventions.for_answers(licensed).layout == "standard"


def test_links_decide_when_no_field_or_an_unlisted_one_was_given():
    links = {"portfolio": "https://x.dev"}
    for fields in ([], ["Ceramics"]):
        conv = field_conventions.for_answers({"fields": fields, "links": links})
        assert conv.layout == "portfolio-led"
    trade = {"fields": [], "education": {"apprenticeships": "IBEW"}}
    assert field_conventions.for_answers(trade).layout == "licenses-first"


def test_both_paths_to_the_creative_layout_share_one_real_page_policy():
    by_field = field_conventions.for_answers(ARTIST)
    by_links = field_conventions.for_answers(
        {"fields": [], "links": {"portfolio": "https://x.dev"}}
    )
    assert by_field.docx_convention == by_links.docx_convention == "creative"
    policy = by_field.page_policy
    assert policy["convention"] == "creative" and policy["allow_multipage"] is True
    assert policy["allow_nonstandard"] is True  # docx_page defines "creative"; a typo wouldn't

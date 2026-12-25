"""Field conventions: CV vs. resume, section order and page limit for the artist, electrician
and computer scientist personas, and what the run note says of them."""

import pytest

from job_pipeline import apply, field_conventions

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


def test_a_fitting_note_names_the_documents_own_limit_throughout():
    two = apply.run_note("resume", output="r.docx", pages=4, page_limit=2)
    assert "only fits the saved document to 2 pages" in two
    assert "one page" not in two
    one = apply.run_note("resume", output="r.docx", pages=2)
    assert "only fits the saved document to one page" in one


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
        assert (conv.layout, conv.max_pages) == ("portfolio-led", 2)  # as the field gives
    trade = {"fields": [], "education": {"apprenticeships": "IBEW"}}
    assert field_conventions.for_answers(trade).layout == "licenses-first"

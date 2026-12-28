import pytest

from job_pipeline import edits, manual
from job_pipeline.edits import EditError, read
from job_pipeline.models import CATEGORIES


def test_tracking_and_scanned_fields_are_editable_but_identity_and_derived_ones_are_not():
    for key in ("status", "notes", "title", "company", "url", "pay", "materials", "deadline",
                "locations", "workplace", "culture", "essays"):  # fmt: skip
        assert key in edits.FIELDS
    for key in ("id", "rank", "job_id", "source", "scan_date", "effort", "where",
                "similar_to", "filtered", "packet", "ai_rule", "form_read", "variants",
                "reason"):  # fmt: skip
        assert key not in edits.FIELDS


@pytest.mark.parametrize("key", ["title", "company"])
def test_title_and_company_are_trimmed_and_never_blank(key):
    assert read(key, "  Applied AI Engineer ") == "Applied AI Engineer"
    with pytest.raises(EditError):
        read(key, "  ")


def test_a_date_is_stored_as_iso_and_blank_clears_it():
    assert read("deadline", "12/01/2026") == "2026-12-01"
    for text in ("Sept 30, 2026", "Sept. 30, 2026", "September 30th, 2026", "sep 30 2026"):
        assert read("deadline", text) == "2026-09-30"
    assert read("deadline", "") is None
    for text in ("September 31st, 2026", "Septic 30, 2026", "Sept 30"):
        with pytest.raises(EditError, match="Not a date for deadline"):
            read("deadline", text)
    with pytest.raises(EditError, match="Not a date for deadline"):
        read("deadline", "soon")


def test_a_link_must_be_a_web_address_or_blank():
    assert read("url", " https://boards.example.com/jobs/1 ") == "https://boards.example.com/jobs/1"
    assert read("url", "") == ""
    for bad in (
        "javascript:alert(1)",
        "boards.example.com",
        "https://a b",
        "http:///x",
        "https://[bad",
    ):
        with pytest.raises(EditError, match="Not a web link for url"):
            read("url", bad)


@pytest.mark.parametrize(
    "link",
    [
        "https://www.linkedin.com/jobs/view/123",
        "https://uk.indeed.com/viewjob?jk=999",
        "https://www.glassdoor.com/job-listing/ml-engineer-acme-JV_IC1154532.htm",
    ],
)
def test_a_job_board_link_is_refused_with_add_jobs_wording(link):
    with pytest.raises(manual.EntryError) as adding:
        manual.clean_link(link)
    with pytest.raises(EditError) as editing:
        read("url", link)
    assert "aggregator" in str(editing.value)
    assert str(editing.value) == str(adding.value)


@pytest.mark.parametrize(
    "link",
    [
        "https://careers.acme.example/jobs/42",
        "https://boards.greenhouse.io/acme/jobs/42",
        "https://jobs.lever.co/acme/42?source=linkedin.com",
    ],
)
def test_a_company_or_ats_link_is_accepted(link):
    assert read("url", link) == link


def test_pay_is_read_from_the_way_people_write_it():
    pay = read("pay", "$120,000–$150,000 USD/year + equity")
    assert (pay["min"], pay["max"], pay["currency"], pay["interval"]) == (
        120000.0, 150000.0, "USD", "year",
    )  # fmt: skip
    assert pay["has_equity"] is True and pay["basis"] == "manual"
    assert read("pay", "$45/hour")["interval"] == "hour"
    for typed in ("$3,850/week", "$3,850 USD/week", "3,850 USD weekly", "$3850 per week"):
        weekly = read("pay", typed)
        assert (weekly["min"], weekly["interval"]) == (3850, "week"), typed
    assert read("pay", "") is None  # unknown
    with pytest.raises(EditError, match="pay range"):
        read("pay", "competitive")


@pytest.mark.parametrize(
    "text, low, high",
    [
        ("$14/hour", 14, 14),
        ("$7.25 per hour", 7.25, 7.25),
        ("$0.50/hour", 0.5, 0.5),
        ("$2.13 - $5/hr", 2.13, 5),
        ("$1,200/hour", 1200, 1200),
    ],
)
def test_any_positive_hourly_pay_can_be_typed(text, low, high):
    pay = read("pay", text)
    assert (pay["min"], pay["max"], pay["interval"]) == (low, high, "hour")


@pytest.mark.parametrize(
    "text", ["$0/hour", "$20 - $15/hour", "$12,000/year", f"${'9' * 400}/hour"]
)
def test_typed_pay_that_is_not_a_usable_amount_is_refused(text):
    with pytest.raises(EditError, match="pay range"):
        read("pay", text)


@pytest.mark.parametrize(
    "key, text, stored",
    [("benefits", "3", 3), ("growth", " 2 ", 2), ("mission", "5", 5), ("balance", "+2", 2),
     ("balance", "-1", -1), ("essays", "4", 4), ("benefits", "", 0), ("mission", "", 0)],
)  # fmt: skip
def test_scores_are_whole_numbers_and_blank_means_no_signal(key, text, stored):
    assert read(key, text) == stored


@pytest.mark.parametrize(
    "key, text", [("benefits", "9"), ("mission", "6"), ("growth", "-1"), ("essays", "two"),
                  ("balance", "1.5")],
)  # fmt: skip
def test_a_score_off_its_scale_is_refused(key, text):
    with pytest.raises(EditError, match=f"(?i){key}"):
        read(key, text)


def test_choices_are_picked_from_their_options():
    assert read("culture", "good signs") == 3
    assert read("culture", "") == 0
    assert read("stability", "Temporary") == -1
    assert read("stability", "") == 0
    assert read("workplace", "Remote") == "remote"
    assert read("clearance", "obtainable") == "obtainable"
    assert read("category", "FDE") == "FDE"
    for key, bad in (("culture", "great"), ("workplace", "moon"), ("category", "Chef")):
        with pytest.raises(EditError, match=f"(?i){key}"):
            read(key, bad)


def test_every_choice_field_offers_blank_and_its_options():
    spec = edits.spec("culture")
    assert spec["kind"] == "choice"
    assert spec["options"] == ["", "warning signs", "ordinary", "good signs"]
    assert edits.spec("materials") == {"kind": "multi", "options": list(edits.MATERIALS)}
    assert edits.spec("notes") == {"kind": "text"}
    assert edits.spec("id") is None


def test_locations_and_countries_are_lists():
    assert read("locations", "Boston, MA; Remote - US;; ") == ["Boston, MA", "Remote - US"]
    assert read("countries", "us, ca; GB") == ["US", "CA", "GB"]
    assert read("locations", ["New York, NY"]) == ["New York, NY"]
    with pytest.raises(EditError, match="countries"):
        read("countries", "United States")


def test_materials_are_picked_with_an_optional_flag_and_stored_as_text():
    picked = ["Resume", "cover letter (optional)", "Transcript"]
    assert read("materials", picked) == "Resume, Cover Letter (optional), Transcript"
    # One mention each: a required pick wins over an optional one.
    assert read("materials", ["Portfolio (optional)", "Portfolio"]) == "Portfolio"
    assert read("materials", []) == ""
    assert read("materials", "Resume, References") == "Resume, References"
    # A document an application form named is kept as it was written.
    assert read("materials", ["Resume", "Design Exercise (optional)"]) == (
        "Resume, Design Exercise (optional)"
    )
    for bad in ([5], ["  "], ["a, b"], "x" * 300):
        with pytest.raises(EditError, match="materials"):
            read("materials", bad)


def test_values_other_than_text_are_refused_except_lists():
    with pytest.raises(EditError):
        read("notes", 5)
    with pytest.raises(EditError):
        read("title", ["a"])


def test_status_must_not_be_blank():
    assert read("status", " offer ") == "offer"
    with pytest.raises(EditError):
        read("status", " ")


def test_an_unknown_field_is_refused():
    with pytest.raises(EditError, match="Can't edit"):
        read("job_id", "123")


def test_category_offers_the_survey_titles_first_then_the_ai_categories():
    titles = ("Financial Analyst", " accountant ", "ML engineer", "Financial analyst", "")
    spec = edits.spec("category", titles)
    # Each once, as the survey first spells it; an AI category the survey names isn't repeated.
    assert spec["options"] == [
        "", "Financial Analyst", "accountant", "ML engineer",
        "FDE", "Applied AI/ML", "AI Engineer", "AI Automation", "Similar",
    ]  # fmt: skip
    assert read("category", "ACCOUNTANT", titles) == "accountant"
    assert read("category", "Applied AI/ML", titles) == "Applied AI/ML"
    with pytest.raises(EditError, match="Financial Analyst"):
        read("category", "Chef", titles)


def test_with_no_survey_titles_the_category_choices_are_unchanged():
    assert edits.category_field(()) is edits.FIELDS["category"]
    assert edits.spec("category", ()) == edits.spec("category")
    assert edits.spec("category")["options"] == ["", *CATEGORIES]
    with pytest.raises(EditError, match="category"):
        read("category", "Financial Analyst")
    assert edits.spec("culture", ("Accountant",)) == edits.spec("culture")


def test_the_apply_link_is_checked_as_the_jobs_own_link_is():
    link = "https://airtable.com/app1/pag1/form"
    assert read("apply_url", f" {link} ") == link
    assert read("apply_url", "") == ""
    with pytest.raises(EditError, match="Not a web link for the apply link"):
        read("apply_url", "airtable.com/form")
    with pytest.raises(EditError, match="aggregator"):
        read("apply_url", "https://www.linkedin.com/jobs/view/123")
    with pytest.raises(EditError, match="public site"):
        read("apply_url", "http://127.0.0.1:8000/form")
    assert "apply_url" in edits.TRACKING  # yours, never a correction to a scanned field

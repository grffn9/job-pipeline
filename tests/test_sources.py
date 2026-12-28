"""Source parsers, fed payloads that copy each API's real field names (checked live)."""

import html
import json

import pytest

from job_pipeline import posting, qualify, scan
from job_pipeline.comp import Pay
from job_pipeline.forms import Field
from job_pipeline.http import FetchError
from job_pipeline.location import judge
from job_pipeline.match import clearance_status
from job_pipeline.models import Job
from job_pipeline.prefs import Prefs
from job_pipeline.qualify import NEEDS_YEARS, unmet
from job_pipeline.sources import (
    amazon,
    apple,
    ashby,
    eightfold,
    google,
    greenhouse,
    ibm,
    lever,
    microsoft,
    oracle_hcm,
    parse_board,
    parse_link,
    phenom,
    smartrecruiters,
    workable,
    workday,
)


class FakeHTTP:
    """Stands in for get_json/post_json: returns canned payloads and records each call."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, url, params=None, headers=None):
        self.calls.append((url, params))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


# ---------------------------------------------------------------- ashby

ASHBY_COMP = {
    "compensationTierSummary": "$207K – $285K • Offers Equity",
    "compensationTiers": [
        {
            "title": None,
            "components": [
                {
                    "compensationType": "Salary",
                    "interval": "1 YEAR",
                    "currencyCode": "USD",
                    "minValue": 207000,
                    "maxValue": 285000,
                },
                {
                    "compensationType": "EquityCashValue",
                    "interval": "1 YEAR",
                    "currencyCode": "USD",
                    "minValue": None,
                    "maxValue": None,
                },
            ],
        }
    ],
    "summaryComponents": [],
}


def ashby_job(**kw):
    j = {
        "id": "abc",
        "title": "Forward Deployed Engineer ",
        "jobUrl": "https://jobs.ashbyhq.com/openai/abc",
        "location": "San Francisco",
        "isListed": True,
        "isRemote": True,
        "workplaceType": "Hybrid",
        "descriptionPlain": "Build things.",
        "address": {
            "postalAddress": {
                "addressRegion": "California",
                "addressCountry": "United States",
                "addressLocality": "San Francisco",
            }
        },
        "secondaryLocations": [
            {
                "location": "London, UK",
                "address": {
                    "postalAddress": {
                        "addressRegion": "Greater London",
                        "addressCountry": "United Kingdom",
                        "addressLocality": "London",
                    }
                },
            }
        ],
        "compensation": ASHBY_COMP,
    }
    j.update(kw)
    return j


def test_ashby_requests_compensation_and_reads_structured_fields(monkeypatch):
    fake = FakeHTTP({"jobs": [ashby_job()]})
    monkeypatch.setattr(ashby, "get_json", fake)
    [job] = ashby.fetch({"org": "openai"}, [])
    assert fake.calls[0][1] == {"includeCompensation": "true"}
    assert job.title == "Forward Deployed Engineer"
    assert job.location == "San Francisco"  # Hybrid + isRemote: no "(Remote)" suffix
    assert job.workplace == "hybrid"
    assert job.countries == ["US", "GB"]
    assert job.extra_locations == ["London, UK"]
    assert job.pays == [Pay(207000, 285000, basis="structured", has_equity=True)]


@pytest.mark.parametrize(
    ("workplace_type", "is_remote", "location", "workplace"),
    [
        (None, True, "New York (Remote)", ""),
        ("Remote", True, "New York", "remote"),
        ("OnSite", False, "New York", "onsite"),
        (None, False, "New York", ""),
    ],
)
def test_ashby_remote_suffix_only_when_workplace_type_missing(
    monkeypatch, workplace_type, is_remote, location, workplace
):
    raw = ashby_job(location="New York", workplaceType=workplace_type, isRemote=is_remote)
    monkeypatch.setattr(ashby, "get_json", FakeHTTP({"jobs": [raw]}))
    [job] = ashby.fetch({"org": "openai"}, [])
    assert (job.location, job.workplace) == (location, workplace)


def test_ashby_tolerates_missing_address_compensation_and_unknown_countries(monkeypatch):
    raw = ashby_job(
        address={"postalAddress": {"addressCountry": "Atlantis"}},
        secondaryLocations=None,
        compensation=None,
    )
    raw.pop("workplaceType")
    monkeypatch.setattr(ashby, "get_json", FakeHTTP({"jobs": [raw, ashby_job(isListed=False)]}))
    [job] = ashby.fetch({"org": "openai"}, [])
    assert (job.countries, job.extra_locations, job.pays) == ([], [], [])


@pytest.mark.parametrize(
    ("country", "code"),
    [("Belgium", "BE"), ("Ukraine", "UA"), ("Austria", "AT"), ("Saudi Arabia", "SA"),
     ("Taiwan", "TW"), ("European Union", ""), (None, "")],
)  # fmt: skip
def test_ashby_country_names_seen_on_live_boards(monkeypatch, country, code):
    # Values seen live on the mistral.ai, cohere, shield and snowflake boards.
    raw = ashby_job(address={"postalAddress": {"addressCountry": country}}, secondaryLocations=None)
    monkeypatch.setattr(ashby, "get_json", FakeHTTP({"jobs": [raw]}))
    [job] = ashby.fetch({"org": "mistral.ai"}, [])
    assert job.countries == ([code] if code else [])


# ---------------------------------------------------------------- greenhouse

GH_DETAIL = {
    "id": 5456619008,
    "questions": [
        {
            "label": "First Name",
            "required": True,
            "fields": [{"name": "first_name", "type": "input_text"}],
        },
        {
            "label": "Resume/CV",
            "required": True,
            "fields": [
                {"name": "resume", "type": "input_file"},
                {"name": "resume_text", "type": "textarea"},
            ],
        },
        {
            "label": "Cover Letter",
            "required": False,
            "fields": [
                {"name": "cover_letter", "type": "input_file"},
                {"name": "cover_letter_text", "type": "textarea"},
            ],
        },
        {
            "label": "LinkedIn Profile",
            "required": False,
            "fields": [{"name": "question_18658823008", "type": "input_text"}],
        },
    ],
    "pay_input_ranges": [
        {
            "min_cents": 19000000,
            "max_cents": 23000000,
            "currency_type": "USD",
            "title": "Annual Salary:",
            "blurb": "<p>The annual compensation range for this role is listed below.</p>",
        }
    ],
}


def gh_job():
    return Job("Anthropic", "FDE", "u", source="greenhouse", job_id="gh:anthropic:5456619008")


def test_greenhouse_details_reads_form_and_pay_in_one_request(monkeypatch):
    fake = FakeHTTP(GH_DETAIL)
    monkeypatch.setattr(greenhouse, "get_json", fake)
    job = gh_job()
    assert greenhouse.details(job, {"board": "anthropic"}) is None
    [(url, params)] = fake.calls
    assert url == "https://boards-api.greenhouse.io/v1/boards/anthropic/jobs/5456619008"
    assert params == {"questions": "true", "pay_transparency": "true"}
    assert job.materials == ["Resume", "Cover Letter (optional)"]
    assert (job.form_read, job.essays) == (True, 0)
    assert job.pays == [Pay(190000, 230000, basis="structured")]


def gh_question(label, required, *fields):
    return {
        "label": label,
        "required": required,
        "fields": [{"name": n, "type": t} for n, t in fields],
    }


def test_greenhouse_details_counts_required_essays(monkeypatch):
    questions = [
        gh_question("Resume/CV", False, ("resume", "input_file"), ("resume_text", "textarea")),
        gh_question("Website", False, ("question_18658814008", "input_text")),
        gh_question("Why Anthropic?", True, ("question_18658819008", "textarea")),
        gh_question("Additional Information", False, ("question_18658822008", "textarea")),
        gh_question(
            "Do you require visa sponsorship?",
            True,
            ("question_18658820008", "multi_value_single_select"),
        ),
        gh_question(
            "Tell us about a system you built end to end.", True, ("question_1", "input_text")
        ),
        gh_question("LinkedIn Profile", True, ("question_18658823008", "input_text")),
    ]
    monkeypatch.setattr(greenhouse, "get_json", FakeHTTP({"id": 1, "questions": questions}))
    job = gh_job()
    greenhouse.details(job, {"board": "anthropic"})
    assert (job.materials, job.form_read, job.essays) == (["Resume"], True, 2)


def test_greenhouse_details_without_form_or_pay_leaves_job_alone(monkeypatch):
    monkeypatch.setattr(greenhouse, "get_json", FakeHTTP({"id": 1, "questions": []}))
    job = gh_job()
    job.materials = ["Resume"]
    greenhouse.details(job, {"board": "anthropic"})
    assert (job.materials, job.pays, job.form_read) == (["Resume"], [], False)


def test_greenhouse_details_failure_leaves_job_alone(monkeypatch):
    monkeypatch.setattr(greenhouse, "get_json", FakeHTTP(FetchError("HTTP 404")))
    job = gh_job()
    job.materials = ["Resume"]
    assert greenhouse.details(job, {"board": "anthropic"}) is None
    assert (job.materials, job.pays, job.form_read) == (["Resume"], [], False)


def test_greenhouse_source_uses_details_hook_not_materials():
    assert greenhouse.SOURCE.details is greenhouse.details
    assert greenhouse.SOURCE.materials is None


def test_greenhouse_form_returns_the_fields_with_their_help_text(monkeypatch):
    why = gh_question("Why Anthropic?", True, ("question_1", "textarea"))
    why["description"] = "&lt;p&gt;A few sentences &amp;amp; no more.&lt;/p&gt;"
    fake = FakeHTTP({**GH_DETAIL, "questions": [*GH_DETAIL["questions"], why]})
    monkeypatch.setattr(greenhouse, "get_json", fake)
    fields = greenhouse.form(gh_job(), {"board": "anthropic"})
    assert fake.calls == [
        (
            "https://boards-api.greenhouse.io/v1/boards/anthropic/jobs/5456619008",
            {"questions": "true", "pay_transparency": "true"},
        )
    ]
    assert fields[1] == Field("Resume/CV", "file", True, "resume")
    assert [f.key for f in fields] == [
        "first_name",
        "resume",
        "cover_letter",
        "question_18658823008",
        "question_1",
    ]
    assert fields[-1] == Field(
        "Why Anthropic?", "long", True, "question_1", "A few sentences & no more."
    )


@pytest.mark.parametrize("reply", [FetchError("HTTP 404"), {"id": 1, "questions": []}, {"id": 1}])
def test_greenhouse_form_is_none_without_a_form(monkeypatch, reply):
    monkeypatch.setattr(greenhouse, "get_json", FakeHTTP(reply))
    assert greenhouse.form(gh_job(), {"board": "anthropic"}) is None


def test_greenhouse_source_reads_the_form():
    assert greenhouse.SOURCE.form is greenhouse.form


GH_POSTING = {
    **GH_DETAIL,
    "title": "Forward Deployed Engineer ",
    "absolute_url": "https://job-boards.greenhouse.io/anthropic/jobs/5456619008",
    "location": {"name": "New York, NY"},
    "content": "&lt;p&gt;Deploy &amp;amp; ship.&lt;/p&gt;",
    "metadata": [{"name": "Location Type", "value": "Hybrid"}],
}


def test_greenhouse_reads_one_posting_and_its_form_in_one_request(monkeypatch):
    fake = FakeHTTP(GH_POSTING)
    monkeypatch.setattr(greenhouse, "get_json", fake)
    found, fields = greenhouse.read_one(gh_job(), {"board": "anthropic"}, True)
    assert fake.calls == [
        (
            "https://boards-api.greenhouse.io/v1/boards/anthropic/jobs/5456619008",
            {"questions": "true", "pay_transparency": "true"},
        )
    ]  # the form's own request: the board's listing (several MB) isn't downloaded
    assert found == Job(
        "",
        "Forward Deployed Engineer",
        "https://job-boards.greenhouse.io/anthropic/jobs/5456619008",
        location="New York, NY",
        description="Deploy & ship.",
        source="greenhouse",
        job_id="gh:anthropic:5456619008",
        workplace="hybrid",
    )
    assert fields == greenhouse.form(gh_job(), {"board": "anthropic"})


def test_greenhouse_reads_one_posting_without_its_form_when_not_asked(monkeypatch):
    monkeypatch.setattr(greenhouse, "get_json", FakeHTTP(GH_POSTING))
    found, fields = greenhouse.read_one(gh_job(), {"board": "anthropic"}, False)
    assert (found.title, fields) == ("Forward Deployed Engineer", None)


def test_greenhouse_one_posting_that_is_gone_is_none(monkeypatch):
    monkeypatch.setattr(greenhouse, "get_json", FakeHTTP(FetchError("HTTP 404", 404)))
    assert greenhouse.read_one(gh_job(), {"board": "anthropic"}, True) == (None, None)


@pytest.mark.parametrize("source", [greenhouse.SOURCE, lever.SOURCE, ashby.SOURCE])
def test_one_posting_reads_are_for_apply_only_so_scans_make_no_extra_requests(source):
    # scan describes only through describe(): a board that lists its text needs none.
    assert source.read_one is not None
    assert source.describe is None


@pytest.mark.parametrize(
    ("value", "workplace"),
    [("On-Site", "onsite"), ("Remote", "remote"), ("Hybrid (Travel-Required)", "hybrid"),
     (None, "")],
)  # fmt: skip
def test_greenhouse_workplace_from_location_type_metadata(monkeypatch, value, workplace):
    raw = {
        "id": 1,
        "title": "FDE",
        "absolute_url": "https://job-boards.greenhouse.io/anthropic/jobs/1",
        "location": {"name": "San Francisco, CA | Seattle, WA"},
        "content": "&lt;p&gt;Hi&lt;/p&gt;",
        "metadata": [
            {"id": 9, "name": "Employment Type", "value": "Full-time"},
            {"id": 4036944008, "name": "Location Type", "value": value},
        ],
    }
    monkeypatch.setattr(greenhouse, "get_json", FakeHTTP({"jobs": [raw]}))
    [job] = greenhouse.fetch({"board": "anthropic"}, [])
    assert job.workplace == workplace
    assert job.description == "Hi"


# ---------------------------------------------------------------- lever


def lever_posting(**kw):
    p = {
        "id": "p1",
        "text": "Forward Deployed Engineer",
        "hostedUrl": "https://jobs.lever.co/palantir/p1",
        "categories": {
            "commitment": "Full-time",
            "location": "New York, NY",
            "team": "Dev",
            "allLocations": ["New York, NY", "Washington, D.C.", "New York, NY"],
        },
        "country": "US",
        "workplaceType": "hybrid",
        "descriptionPlain": "Deploy.",
        "lists": [],
        "salaryRange": {"interval": "per-year-salary", "min": 90000, "max": 120000,
                        "currency": "USD"},
    }  # fmt: skip
    p.update(kw)
    return p


def test_lever_reads_workplace_country_locations_and_salary(monkeypatch):
    monkeypatch.setattr(lever, "get_json", FakeHTTP([lever_posting()]))
    [job] = lever.fetch({"site": "palantir"}, [])
    assert job.location == "New York, NY"
    assert job.workplace == "hybrid"
    assert job.countries == ["US"]
    assert job.extra_locations == ["Washington, D.C."]
    assert job.pays == [Pay(90000, 120000, basis="structured")]


def test_lever_unspecified_fields_stay_empty(monkeypatch):
    raw = lever_posting(workplaceType="unspecified", country=None, salaryRange=None)
    monkeypatch.setattr(lever, "get_json", FakeHTTP([raw]))
    [job] = lever.fetch({"site": "palantir"}, [])
    assert (job.workplace, job.countries, job.pays) == ("", [], [])


def test_lever_lists_become_plain_text_with_an_item_per_line(monkeypatch):
    items = (
        "<li>Python &amp; SQL</li>"
        "<li>Must have an active&nbsp;<b>TS/SCI</b> clearance</li>"
    )  # fmt: skip
    lists = [{"text": "Requirements", "content": items}, {"text": "Benefits", "content": None}]
    monkeypatch.setattr(lever, "get_json", FakeHTTP([lever_posting(lists=lists)]))
    [job] = lever.fetch({"site": "palantir"}, [])
    assert job.description.replace("\xa0", " ").splitlines() == [
        "Deploy.",
        "Requirements",
        "Python & SQL",
        "Must have an active TS/SCI clearance",
        "Benefits",
    ]
    assert clearance_status(job.description) == "active"


def lever_job():
    return Job("Palantir", "FDE", "u", source="lever", job_id="lever:palantir:p1")


def test_lever_reads_one_posting_from_its_own_endpoint(monkeypatch):
    fake = FakeHTTP(lever_posting())
    monkeypatch.setattr(lever, "get_json", fake)
    found, fields = lever.read_one(lever_job(), {"site": "palantir"}, False)
    assert fake.calls == [("https://api.lever.co/v0/postings/palantir/p1", {"mode": "json"})]
    monkeypatch.setattr(lever, "get_json", FakeHTTP([lever_posting()]))
    assert (found, fields) == (lever.fetch({"site": "palantir"}, [])[0], None)


def test_lever_reads_one_posting_on_the_eu_host(monkeypatch):
    fake = FakeHTTP(lever_posting())
    monkeypatch.setattr(lever, "get_json", fake)
    lever.read_one(Job("X", "FDE", "u", job_id="lever:x:p1"), {"site": "x", "region": "eu"}, False)
    assert fake.calls[0][0] == "https://api.eu.lever.co/v0/postings/x/p1"


def test_lever_reads_one_posting_and_its_form_from_the_apply_page(monkeypatch):
    monkeypatch.setattr(lever, "get_json", FakeHTTP(lever_posting()))
    pages = FakeHTTP(lever_page())
    monkeypatch.setattr(lever, "get_text", pages)
    found, fields = lever.read_one(lever_job(), {"site": "palantir"}, True)
    assert found.title == "Forward Deployed Engineer"
    assert fields == [Field("Resume", "file", True, "resume")]
    assert pages.calls == [("https://jobs.lever.co/palantir/p1/apply", None)]


@pytest.mark.parametrize("reply", [FetchError("HTTP 404", 404), {"ok": False}, []])
def test_lever_one_posting_that_is_gone_is_none(monkeypatch, reply):
    monkeypatch.setattr(lever, "get_json", FakeHTTP(reply))
    assert lever.read_one(lever_job(), {"site": "palantir"}, False) == (None, None)


# ---------------------------------------------------------------- workday

US = {"descriptor": "United States of America", "id": "bc33"}


def wd_info(**kw):
    info = {
        "title": "AI Engineer",
        "jobDescription": "<p>Build <b>AI</b>.</p>",
        "location": "Quincy, Massachusetts",
        "additionalLocations": ["Princeton, New Jersey", "Quincy, Massachusetts", "Austin, Texas"],
        "country": US,
        "jobRequisitionLocation": {
            "descriptor": "Quincy, Massachusetts",
            "country": {**US, "alpha2Code": "US"},
        },
    }
    info.update(kw)
    return {"jobPostingInfo": info}


WD_PARAMS = {"host": "statestreet.wd1.myworkdayjobs.com", "tenant": "statestreet", "site": "Global"}


class WorkdayBoard:
    """Answers workday.post_json from {search: number of postings}, refusing from refuse_at on."""

    def __init__(self, monkeypatch, totals, refuse_at=None):
        self.totals, self.refuse_at, self.asked = totals, refuse_at, []
        monkeypatch.setattr(workday, "post_json", self)

    def __call__(self, url, body):
        q, offset = body["searchText"], body["offset"]
        if self.refuse_at == len(self.asked):
            raise FetchError("HTTP 429", 429)
        self.asked.append((q, offset))
        numbers = range(offset, min(offset + body["limit"], self.totals[q]))
        found = [{"title": f"{q} {n}", "externalPath": f"/job/{q}_{n}"} for n in numbers]
        return {"total": self.totals[q] if not offset else 0, "jobPostings": found}


def test_workday_lists_a_small_board_once_instead_of_searching_it(monkeypatch):
    board = WorkdayBoard(monkeypatch, {"": 45})
    jobs = workday.fetch(WD_PARAMS, ["AI", "ML"])
    assert len(jobs) == 45
    assert not getattr(jobs, "partial", "")
    assert board.asked == [("", 0), ("", 20), ("", 40)]


@pytest.mark.parametrize("total", [0, 201, 2000])
def test_workday_searches_a_board_too_large_to_list(monkeypatch, total):
    board = WorkdayBoard(monkeypatch, {"": total, "AI": 25, "ML": 1})
    jobs = workday.fetch(WD_PARAMS, ["AI", "ML"])
    assert len(jobs) == 26  # none from the listing it gave up on
    assert board.asked == [("", 0), ("AI", 0), ("AI", 20), ("ML", 0)]


def test_workday_keeps_what_it_listed_when_the_site_stops_answering(monkeypatch):
    WorkdayBoard(monkeypatch, {"": 2000, "AI": 25, "ML": 1}, refuse_at=2)
    jobs = workday.fetch(WD_PARAMS, ["AI", "ML"])
    assert len(jobs) == 20
    assert "HTTP 429" in jobs.partial


def test_workday_that_never_lists_a_posting_fails(monkeypatch):
    WorkdayBoard(monkeypatch, {"": 2000, "AI": 25}, refuse_at=1)
    with pytest.raises(FetchError):
        workday.fetch(WD_PARAMS, ["AI", "ML"])


def wd_job():
    return Job(
        "State Street",
        "AI Engineer",
        "u",
        location="3 Locations",
        source="workday",
        job_id="wd:statestreet:/job/Quincy/AI-Engineer_R1",
        extra_locations=["2 Locations", "Boston, Massachusetts"],
    )


def test_workday_describe_resolves_n_locations_and_reads_country(monkeypatch):
    fake = FakeHTTP(wd_info())
    monkeypatch.setattr(workday, "get_json", fake)
    job = wd_job()
    assert workday.describe(job, WD_PARAMS) == "Build AI."
    assert fake.calls[0][0] == (
        "https://statestreet.wd1.myworkdayjobs.com/wday/cxs/statestreet/Global"
        "/job/Quincy/AI-Engineer_R1"
    )
    assert job.location == "Quincy, Massachusetts"
    assert job.extra_locations == [
        "Boston, Massachusetts",
        "Princeton, New Jersey",
        "Austin, Texas",
    ]
    assert job.countries == ["US"]
    assert job.workplace == ""  # most tenants leave remoteType out


@pytest.mark.parametrize(
    ("remote_type", "workplace"),
    [
        ("Onsite Required", "onsite"),
        ("Hybrid Available", "hybrid"),
        ("Remote Available", "remote"),
        ("Hybrid", "hybrid"),
        ("Office - Flexible", "hybrid"),
        ("Office Tech-Flexible", "hybrid"),
        ("Office - Based", "onsite"),
        ("Remote Home-Based", "remote"),
        ("Fully Remote", "remote"),
        ("On-site", "onsite"),
        ("Non-Remote", ""),
        ("Not Remote - Onsite", "onsite"),
        ("No Remote / Hybrid", "hybrid"),
        (None, ""),
    ],
)
def test_workday_workplace_from_remote_type(monkeypatch, remote_type, workplace):
    monkeypatch.setattr(workday, "get_json", FakeHTTP(wd_info(remoteType=remote_type)))
    job = wd_job()
    workday.describe(job, WD_PARAMS)
    assert job.workplace == workplace


def test_workday_country_falls_back_to_descriptor(monkeypatch):
    info = wd_info(
        location="Toronto, Canada",
        additionalLocations=None,
        country={"descriptor": "Canada", "id": "a30a"},
        jobRequisitionLocation={"descriptor": "Toronto, CAN"},
    )
    monkeypatch.setattr(workday, "get_json", FakeHTTP(info))
    job = wd_job()
    workday.describe(job, WD_PARAMS)
    assert (job.location, job.countries) == ("Toronto, Canada", ["CA"])
    assert job.extra_locations == ["Boston, Massachusetts"]


def test_workday_country_descriptor_beyond_common_names(monkeypatch):
    info = wd_info(
        location="Brussels",
        country={"descriptor": "Belgium", "id": "x"},
        jobRequisitionLocation={"descriptor": "Brussels"},
    )
    monkeypatch.setattr(workday, "get_json", FakeHTTP(info))
    job = wd_job()
    workday.describe(job, WD_PARAMS)
    assert job.countries == ["BE"]


def test_workday_describe_failure_leaves_job_alone(monkeypatch):
    monkeypatch.setattr(workday, "get_json", FakeHTTP(FetchError("HTTP 500", 500)))
    job = wd_job()
    with pytest.raises(FetchError):
        workday.describe(job, WD_PARAMS)
    assert (job.location, job.countries) == ("3 Locations", [])


# ---------------------------------------------------------------- amazon


def amazon_loc(kind, location, iso2, iso3):
    return json.dumps(
        {"type": kind, "location": location, "countryIso2a": iso2, "countryIso3a": iso3}
    )


def amazon_job(**kw):
    j = {
        "id_icims": "10595562",
        "title": "Machine Learning Engineer",
        "job_path": "/en/jobs/10595562/machine-learning-engineer",
        "location": "US, WA, Seattle",
        "normalized_location": "Seattle, Washington, USA",
        "country_code": "USA",
        "description": "<p>Ads ML.</p>",
        "basic_qualifications": "- 3+ years",
        "preferred_qualifications": (
            "<p>Our compensation reflects the cost of labor across several US geographic markets."
            "</p><br/><br/>USA, NY, New York - 158,100.00 - 213,800.00 USD annually<br/>"
            "USA, WA, SEATTLE - 143,700.00 - 194,400.00 USD annually"
        ),
        "locations": [
            amazon_loc("ONSITE", "US, WA, Seattle", "US", "USA"),
            amazon_loc("ONSITE", "US, NY, New York", "US", "USA"),
            amazon_loc("ONSITE", "US, WA, SEATTLE", "US", "USA"),
        ],
    }
    j.update(kw)
    return j


def test_amazon_reads_locations_country_workplace_and_pay(monkeypatch):
    monkeypatch.setattr(amazon, "get_json", FakeHTTP({"jobs": [amazon_job()]}))
    [job] = amazon.fetch({}, ["machine learning"])
    assert job.location == "Seattle, Washington, USA"
    assert job.extra_locations == ["US, NY, New York"]
    assert job.countries == ["US"]
    assert job.workplace == "onsite"
    assert [(p.min, p.max, p.location) for p in job.pays] == [
        (158100, 213800, "USA, NY, New York"),
        (143700, 194400, "USA, WA, SEATTLE"),
    ]
    assert amazon.SOURCE.details is None  # search.json already carries the pay text


def test_amazon_keeps_a_clearance_in_qualifications_that_end_with_an_ampersand(monkeypatch):
    needs = "Active Secret clearance required, and experience with P&L"
    reply = {"jobs": [amazon_job(basic_qualifications=needs)]}
    monkeypatch.setattr(amazon, "get_json", FakeHTTP(reply))
    [job] = amazon.fetch({}, ["machine learning"])
    assert needs in job.description
    assert clearance_status(job.description) == "active"


@pytest.mark.parametrize(
    ("kinds", "workplace"),
    [(("VIRTUAL",), "remote"), (("VIRTUAL", "ONSITE"), ""), ((), "")],
)
def test_amazon_workplace_only_when_every_location_agrees(monkeypatch, kinds, workplace):
    locs = [amazon_loc(k, f"CZ, Place {i}", "CZ", "CZE") for i, k in enumerate(kinds)]
    raw = amazon_job(location="CZ, Virtual", country_code="CZE", locations=locs)
    monkeypatch.setattr(amazon, "get_json", FakeHTTP({"jobs": [raw]}))
    [job] = amazon.fetch({}, ["ml"])
    assert job.workplace == workplace
    assert job.countries == ["CZ"]


# ---------------------------------------------------------------- apple


def apple_page(part, data):
    """A page as the site serves it: its data as JSON text inside a script."""
    text = json.dumps(json.dumps({"loaderData": {"root": {}, part: data}}))
    return f"<script>window.__staticRouterHydrationData = JSON.parse({text});</script>"


def apple_row(number=700077, place="Austin", suffix="0157", **kw):
    return {
        "id": f"{number}-{suffix}",
        "positionId": str(number),
        "postingTitle": "AI Engineer ",
        "transformedPostingTitle": "ai-engineer",
        "jobSummary": "Short.",
        "homeOffice": False,
        "locations": [apple_place(place, "", countryName="United States of America", city="")],
        **kw,
    }


def apple_place(name, state, **kw):
    return {
        "id": f"postLocation-{name}",
        "name": name,
        "city": name,
        "stateProvince": state,
        "countryName": "United States",
        "countryID": "iso-country-USA",
        **kw,
    }


def apple_results(*rows):
    return apple_page("search", {"searchResults": list(rows), "totalRecords": len(rows)})


def apple_posting(**kw):
    def pay(place, low, high):
        text = f"The base pay range for this role is between ${low} and ${high}, and more."
        parts = [{"name": "Pay & Benefits", "content": text}, {"name": "EEO", "content": "Equal."}]
        return {"postLocationId": f"postLocation-{place}", "localizations": {"en_US": parts}}

    data = {
        "positionId": "700077",
        "postingTitle": "AI Engineer",
        "jobSummary": "Join us.",
        "description": "Build models.",
        "minimumQualifications": "Bachelor's degree.\n2+ years of experience with Python.",
        "preferredQualifications": "PhD in Computer Science.\n8+ years of experience.",
        "homeOffice": False,
        "locations": [apple_place("Austin", "Texas"), apple_place("Seattle", "Washington")],
        "postingFooters": [
            pay("Austin", "120,000", "180,000"),
            pay("Seattle", "130,000", "190,000"),
        ],
        **kw,
    }
    return apple_page("jobDetails", {"jobsData": data})


def apple_job(url="", title="AI Engineer"):
    return Job("Apple", title, url, source="apple", job_id="apple:700077")


def test_apple_pages_until_a_short_one_and_merges_a_positions_places(monkeypatch):
    first = [apple_row(n) for n in range(1, 21)]
    fake = FakeHTTP(apple_results(*first), apple_results(apple_row(1, "Seattle", "3337")))
    monkeypatch.setattr(apple, "get_text", fake)
    jobs = apple.fetch({}, ["ai"])
    assert [j.job_id for j in jobs] == [f"apple:{n}" for n in range(1, 21)]
    assert [asked["page"] for _, asked in fake.calls] == [1, 2]
    assert fake.calls[0][1]["location"] == "united-states-USA"
    job = jobs[0]
    assert (job.title, job.url) == (
        "AI Engineer",
        "https://jobs.apple.com/en-us/details/1-0157/ai-engineer",
    )
    assert (job.location, job.extra_locations) == (
        "Austin, United States",
        ["Seattle, United States"],
    )
    assert job.countries == ["US"] and not job.description and not job.workplace


def test_apple_stops_at_its_page_limit(monkeypatch):
    pages = [
        apple_results(*(apple_row(100 * p + n) for n in range(20)))
        for p in range(apple.MAX_PAGES + 1)
    ]
    fake = FakeHTTP(*pages)
    monkeypatch.setattr(apple, "get_text", fake)
    assert len(apple.fetch({}, ["ai"])) == 20 * apple.MAX_PAGES
    assert len(fake.calls) == apple.MAX_PAGES


@pytest.mark.parametrize(("place", "asked"), [("ireland-IRL", "ireland-IRL"), ("", None)])
def test_apple_searches_the_place_its_entry_names(monkeypatch, place, asked):
    fake = FakeHTTP(apple_results())
    monkeypatch.setattr(apple, "get_text", fake)
    assert apple.fetch({"location": place}, ["ai"]) == []
    assert fake.calls[0][1].get("location") == asked


def test_apple_names_an_area_by_its_city_and_reads_home_office(monkeypatch):
    row = apple_row(place="San Diego Metro Area", homeOffice=True)
    monkeypatch.setattr(apple, "get_text", FakeHTTP(apple_results(row)))
    [job] = apple.fetch({}, ["ai"])
    assert (job.location, job.workplace) == ("San Diego, United States", "remote")


def test_apple_describe_fills_places_and_pay_and_keeps_preferences_apart(monkeypatch):
    fake = FakeHTTP(apple_posting())
    monkeypatch.setattr(apple, "get_text", fake)
    job = apple_job("https://jobs.apple.com/en-us/details/700077-0157/ai-engineer", title="")
    job.location = "Austin, United States"
    text = apple.describe(job, {})
    assert fake.calls[0][0] == job.url
    assert "Build models." in text and "8+ years" in text and "Equal." not in text
    assert qualify.unmet(text, "entry", "BS") == ""  # the PhD and 8 years are only preferred
    assert job.title == "AI Engineer"
    assert job.location == "Austin, Texas, United States"
    assert job.extra_locations == ["Seattle, Washington, United States"]
    assert [(p.min, p.location) for p in job.pays] == [
        (120000, "Austin, Texas, United States"),
        (130000, "Seattle, Washington, United States"),
    ]


def test_apple_minimum_qualifications_count(monkeypatch):
    page = apple_posting(minimumQualifications="8+ years of experience with Python.")
    monkeypatch.setattr(apple, "get_text", FakeHTTP(page))
    assert qualify.unmet(apple.describe(apple_job(), {}), "entry", "BS") == qualify.NEEDS_YEARS


def test_apple_tells_a_closed_posting_from_a_changed_site(monkeypatch):
    monkeypatch.setattr(apple, "get_text", FakeHTTP(FetchError("HTTP 404", 404)))
    assert apple.describe(apple_job(), {}) == ""
    for page in (
        "<html>Something else</html>",
        apple_results(),  # the search page in the posting's place
        apple_posting(positionId="1"),
        apple_page("jobDetails", {}),
        FetchError("HTTP 503", 503),
    ):
        monkeypatch.setattr(apple, "get_text", FakeHTTP(page))
        with pytest.raises(FetchError):
            apple.describe(apple_job(), {})


@pytest.mark.parametrize(
    "page",
    [
        "<html>Something else</html>",
        apple_page("search", {"results": []}),
        apple_results({"title": "AI Engineer"}),
    ],
)
def test_apple_search_that_changed_is_an_error_not_no_jobs(monkeypatch, page):
    monkeypatch.setattr(apple, "get_text", FakeHTTP(page))
    with pytest.raises(FetchError):
        apple.fetch({}, ["ai"])


@pytest.mark.parametrize(
    ("url", "job_id"),
    [
        ("https://jobs.apple.com/en-us/details/700077-0157/ai-engineer", "apple:700077"),
        ("https://jobs.apple.com/en-us/details/700077", "apple:700077"),
        ("https://jobs.apple.com/en-us/details/700077x", None),
        ("https://jobs.apple.com/en-us/search?search=ai", None),
        ("https://jobs.apple.com.evil.example/en-us/details/700077", None),
    ],
)
def test_apple_links(url, job_id):
    found = parse_link(url)
    assert (found and (found.source, found.job_id)) == (job_id and ("apple", job_id))


def test_apple_board_link_keeps_the_place_searched():
    site = "https://jobs.apple.com/en-us/search?search=ai"
    assert parse_board(site).params == {}
    assert parse_board(site + "&location=united-states-USA").params == {}
    assert parse_board(site + "&location=ireland-IRL").params == {"location": "ireland-IRL"}


# ---------------------------------------------------------------- google

GOOGLE_LINK = "https://www.google.com/about/careers/applications/jobs/results/"


def google_row(number=700077, **kw):
    """A posting's row; a field given as text goes in as the [null, html] the site uses."""
    row = [None] * 20
    fields = {
        0: str(number),
        1: "ML Engineer,  Maps",
        3: "<ul><li>Build models.</li></ul>",
        4: "<h3>Minimum qualifications:</h3><ul><li>2 years of experience.</li></ul>"
        "<h3>Preferred qualifications:</h3><ul><li>PhD, and 9 years of experience.</li></ul>",
        9: [
            ["Ashford, ME, USA", ["1 Main St"], "Ashford", "04000", "ME", "US"],
            ["Tokyo, Japan", [], "Tokyo", None, None, "JP"],
        ],
        10: "<p>About us.</p>The US base salary range is below.<br>"
        "US: $100000 - $150000 (USD) + bonus",
    }
    for i, v in (fields | {int(k[1:]): v for k, v in kw.items()}).items():
        row[i] = [None, v] if isinstance(v, str) and i > 1 else v
    return row


def google_page(rows=(), total=None, posting=()):
    """A page of the site: a posting's own (posting) also carries a list of others."""
    listed = [list(rows) or None, None, len(rows) if total is None else total, 20]
    hrefs = "".join(f'<a href="jobs/results/{r[0]}-ml-engineer-maps?q=x">' for r in rows)
    return hrefs + "".join(
        f"<script>AF_initDataCallback({{key: '{key}', hash: '1', data:{json.dumps(data)}, "
        "sideChannel: {}});</script>"
        for key, data in (("ds:0", list(posting)), ("ds:1", listed))
    )


def google_site(monkeypatch, answer):
    """Stands in for the site: answer(search) gives each page. Returns the searches made."""
    asked = []

    def get_text(url, params=None):
        assert url == GOOGLE_LINK and "page" not in params  # robots.txt rules those pages out
        asked.append(params)
        return answer(params)

    monkeypatch.setattr(google, "get_text", get_text)
    return asked


def test_google_reads_a_posting_from_the_search_page(monkeypatch):
    asked = google_site(monkeypatch, lambda s: google_page([google_row()]))
    [job] = google.fetch({}, ["ml engineer"])
    assert asked == [{"location": "United States", "q": "ml engineer"}]  # one page had it all
    assert (job.title, job.job_id) == ("ML Engineer, Maps", "google:700077")
    assert job.url == GOOGLE_LINK + "700077-ml-engineer-maps"
    assert (job.location, job.extra_locations) == ("Ashford, ME, USA", ["Tokyo, Japan"])
    assert job.countries == ["US", "JP"]
    assert job.pays == [Pay(100000, 150000, "USD", "year", location="US")]
    assert "Responsibilities:\nBuild models." in job.description
    # Only the minimum counts against the person, never the preferred PhD and 9 years.
    assert unmet(job.description, "entry", "BS") == ""
    strict = google_row(_4="<h3>Minimum qualifications:</h3>8 years of experience.")
    google_site(monkeypatch, lambda s: google_page([strict]))
    [job] = google.fetch({}, ["x"])
    assert unmet(job.description, "entry", "BS") == NEEDS_YEARS


def test_google_asks_a_broad_search_again_by_level_and_date(monkeypatch):
    def answer(s):
        level = s.get("target_level", "")
        number = {"": 1, "MID": 2, "EARLY": 3, "ADVANCED": 4}[level] + 10 * ("sort_by" in s)
        return google_page([google_row(number)], total=1 if level == "EARLY" else 50)

    asked = google_site(monkeypatch, answer)
    jobs = google.fetch({"location": ""}, ["ml"])
    assert not any("location" in s for s in asked)  # blank: anywhere
    # By level, then by date where a level had more than its page showed (EARLY hadn't).
    assert sorted(j.job_id for j in jobs) == sorted(f"google:{n}" for n in (1, 2, 3, 4, 11, 12, 14))
    assert len(asked) == 7


def test_google_stops_at_its_limit_with_every_query_asked_once_first(monkeypatch):
    asked = google_site(monkeypatch, lambda s: google_page([google_row()], total=50))
    google.fetch({}, [f"q{n}" for n in range(25)])
    assert len(asked) == google.MAX_REQUESTS
    assert {s["q"] for s in asked[:25]} == {f"q{n}" for n in range(25)}


@pytest.mark.parametrize(
    "page",
    [
        "<title>Something else</title>",
        google_page([["no id"]]),
        google_page([], total=7),
        google_page([google_row(_9=None)]),
        google_page([google_row(_3=None, _4=None, _10=None)]),
    ],
)
def test_google_reports_a_changed_page_rather_than_no_jobs(monkeypatch, page):
    google_site(monkeypatch, lambda s: page)
    with pytest.raises(FetchError):
        google.fetch({}, ["ml"])


def test_google_finding_nothing_is_no_error(monkeypatch):
    google_site(monkeypatch, lambda s: google_page())
    assert google.fetch({}, ["ml"]) == []


def test_google_tells_a_closed_posting_from_a_changed_page(monkeypatch):
    job = Job("Google", "", "", source="google", job_id="google:700077")
    others = [google_row(5)]
    fake = FakeHTTP(google_page(others, posting=[google_row()]))
    monkeypatch.setattr(google, "get_text", fake)
    found, fields = google.read_one(job, {}, True)
    assert (found.job_id, found.title, fields) == ("google:700077", "ML Engineer, Maps", None)
    assert fake.calls == [(GOOGLE_LINK + "700077", None)]
    # A closed posting's page is a 200 with the search in it.
    for gone in (google_page(others), FetchError("HTTP 404", 404)):
        monkeypatch.setattr(google, "get_text", FakeHTTP(gone))
        assert google.read_one(job, {}, False) == (None, None)
    for odd in ("<html>", google_page(posting=[google_row(5)]), FetchError("HTTP 503", 503)):
        monkeypatch.setattr(google, "get_text", FakeHTTP(odd))
        with pytest.raises(FetchError):
            google.read_one(job, {}, False)


@pytest.mark.parametrize(
    "url, job_id",
    [
        (GOOGLE_LINK + "700077-ml-engineer-maps?q=ml", "google:700077"),
        (GOOGLE_LINK + "700077", "google:700077"),
        ("https://www.google.com/about/careers/jobs/results/700077-x", "google:700077"),
        ("https://careers.google.com/jobs/results/700077-x/", "google:700077"),
        (GOOGLE_LINK + "?q=ml", None),
        (GOOGLE_LINK + "x700077", None),
        ("https://www.google.com/jobs/results/700077", None),
        ("https://careers.google.com.evil.example/jobs/results/700077", None),
    ],
)
def test_google_links(url, job_id):
    found = parse_link(url)
    assert (found and (found.source, found.job_id)) == (job_id and ("google", job_id))


def test_only_googles_careers_pages_are_its_board():
    assert parse_board(GOOGLE_LINK + "?q=ml").source == "google"
    assert parse_board("https://www.google.com/search?q=careers") is None


# ---------------------------------------------------------------- ibm


def ibm_row(number=700077, **kw):
    return {
        "title": "AI Engineer",
        "url": f"https://careers.ibm.com/careers/JobDetail?jobId={number}",
        "field_text_01": number,
        "field_keyword_05": "United States",
        "field_keyword_08": "Research",
        "field_keyword_17": "Hybrid",
        "field_keyword_18": "Professional",
        "field_keyword_19": "Dallas, US",
        "field_keyword_21": ["Dallas"],
        **kw,
    }


def ibm_reply(*rows):
    return {"hits": {"total": {"value": len(rows)}, "hits": [{"_source": r} for r in rows]}}


def test_ibm_lists_every_page_in_a_fixed_order(monkeypatch):
    fake = FakeHTTP(ibm_reply(*map(ibm_row, range(1, 101))), ibm_reply(ibm_row(100), ibm_row(101)))
    monkeypatch.setattr(ibm, "post_json", fake)
    jobs = ibm.fetch({}, ["ignored"])
    assert [j.job_id for j in jobs] == [f"ibm:{n}" for n in range(1, 102)]
    assert [body["from"] for _, body in fake.calls] == [0, 100]
    assert all(body["sort"] == [{"_id": "asc"}] for _, body in fake.calls)
    assert (jobs[0].location, jobs[0].countries) == ("Dallas, United States", ["US"])
    assert jobs[0].workplace == "hybrid" and not jobs[0].description


@pytest.mark.parametrize(
    ("place", "cities", "places"),
    [
        ("Multiple Cities", ["Durham", "NEW YORK"], ["Durham, United States",
                                                     "New York, United States"]),
        ("No City, US", ["No City"], ["United States"]),
        ("Multiple Cities", None, ["United States"]),
        ("Austin, US", None, ["Austin, United States"]),
    ],
)  # fmt: skip
def test_ibm_places(monkeypatch, place, cities, places):
    row = ibm_row(field_keyword_19=place, field_keyword_21=cities)
    monkeypatch.setattr(ibm, "post_json", FakeHTTP(ibm_reply(row)))
    [job] = ibm.fetch({}, [])
    assert [job.location, *job.extra_locations] == places


def test_ibm_describe_reads_one_posting_without_the_index_tags(monkeypatch):
    tail = " United States Research Hybrid Professional Dallas, US Dallas (0147) IBM Python"
    fake = FakeHTTP(ibm_reply(ibm_row(body="Build models. Needs 2 years." + tail)))
    monkeypatch.setattr(ibm, "post_json", fake)
    job = Job("IBM", "", "", source="ibm", job_id="ibm:700077")
    assert ibm.describe(job, {}) == "Build models. Needs 2 years."
    assert (job.title, job.location) == ("AI Engineer", "Dallas, United States")
    assert fake.calls[0][1]["query"]["bool"]["must"] == [{"term": {"field_text_01": 700077}}]


def test_ibm_tells_a_closed_posting_from_a_changed_api(monkeypatch):
    job = Job("IBM", "AI Engineer", "", source="ibm", job_id="ibm:700077")
    monkeypatch.setattr(ibm, "post_json", FakeHTTP(ibm_reply()))
    assert ibm.describe(job, {}) == ""
    monkeypatch.setattr(ibm, "post_json", FakeHTTP({"errors": ["Invalid value"]}))
    with pytest.raises(FetchError):
        ibm.describe(job, {})
    with pytest.raises(FetchError):
        ibm.fetch({}, [])


@pytest.mark.parametrize(
    ("url", "job_id"),
    [
        ("https://careers.ibm.com/careers/JobDetail?jobId=149655", "ibm:149655"),
        ("https://careers.ibm.com/en_US/careers/JobDetail?jobId=149655", "ibm:149655"),
        ("https://careers.ibm.com/en_US/careers/JobDetail/Data-Scientist/73577", "ibm:73577"),
        ("https://careers.ibm.com/careers/JobDetail?jobId=x", None),
        ("https://careers.ibm.com/careers/SearchJobs", None),
        ("https://careers.ibm.com.evil.example/careers/JobDetail?jobId=1", None),
    ],
)
def test_ibm_links(url, job_id):
    found = parse_link(url)
    assert (found and (found.source, found.job_id)) == (job_id and ("ibm", job_id))


# ---------------------------------------------------------------- phenom

PHENOM = {"host": "careers.acme.example", "path": "us/en"}


def phenom_row(number="R100", **kw):
    return {
        "jobId": number,
        "title": "AI Engineer",
        "location": "Springfield, Ohio, United States of America",
        "multi_location": ["Springfield, Ohio, United States of America"],
        "applyUrl": f"https://acme.wd5.myworkdayjobs.com/Acme/job/{number}/apply",
        **kw,
    }


def phenom_reply(total, *rows):
    return {"refineSearch": {"status": 200, "totalHits": total, "data": {"jobs": list(rows)}}}


def phenom_page(**kw):
    record = phenom_row(description="<p>Build models.</p><p>Needs 2 years.</p>", **kw)
    data = json.dumps({"jobDetail": {"data": {"job": record}}})
    return f"<script>var phApp = phApp || {{}}; phApp.ddo = {data}; phApp.x = {{}};</script>"


def test_phenom_lists_again_until_it_has_every_posting(monkeypatch):
    monkeypatch.setattr(phenom, "PAGE", 2)
    r1, r2, r3 = map(phenom_row, ("R1", "R2", "R3"))
    fake = FakeHTTP(phenom_reply(3, r1, r2), phenom_reply(3, r2),  # R3 slipped between pages
                    phenom_reply(3, r3, r1), phenom_reply(3, r2))  # fmt: skip
    monkeypatch.setattr(phenom, "post_json", fake)
    jobs = phenom.fetch(PHENOM, ["ignored"])
    assert [j.job_id for j in jobs] == [f"phenom:careers.acme.example:R{n}" for n in (1, 2, 3)]
    assert [body["from"] for _, body in fake.calls] == [0, 2, 0, 2]
    assert (fake.calls[0][1]["lang"], fake.calls[0][1]["country"]) == ("en_us", "us")
    assert jobs[0].url == "https://careers.acme.example/us/en/job/R1"  # never the apply link
    assert jobs[0].countries == ["US"] and not jobs[0].description


def test_phenom_never_passes_off_part_of_a_listing_as_all_of_it(monkeypatch):
    short = [phenom_reply(40, phenom_row())] * phenom.MAX_PASSES
    monkeypatch.setattr(phenom, "post_json", FakeHTTP(*short))
    with pytest.raises(FetchError, match="only 1 of its 40"):
        phenom.fetch(PHENOM, [])


@pytest.mark.parametrize(
    "reply",
    [{}, [], {"refineSearch": {"status": 500}}, {"refineSearch": {"totalHits": 1, "data": None}},
     {"refineSearch": {"totalHits": None, "data": {"jobs": []}}}],
)  # fmt: skip
def test_phenom_a_changed_search_is_an_error_not_no_jobs(monkeypatch, reply):
    monkeypatch.setattr(phenom, "post_json", FakeHTTP(reply))
    with pytest.raises(FetchError):
        phenom.fetch(PHENOM, [])


def test_phenom_a_site_with_no_openings_lists_none(monkeypatch):
    monkeypatch.setattr(phenom, "post_json", FakeHTTP(phenom_reply(0)))
    assert phenom.fetch(PHENOM, []) == []


def test_phenom_keeps_every_place_and_states_countries_only_when_all_are_known(monkeypatch):
    abroad = phenom_row("R1", multi_location=["Austin, Texas, United States", "Berlin, Germany"])
    unknown = phenom_row("R2", multi_location=["Austin, Texas, United States", "Client site"])
    monkeypatch.setattr(phenom, "post_json", FakeHTTP(phenom_reply(2, abroad, unknown)))
    first, second = phenom.fetch(PHENOM, [])
    assert (first.location, first.extra_locations) == (
        "Austin, Texas, United States", ["Berlin, Germany"])  # fmt: skip
    assert first.countries == ["US", "DE"] and second.countries == []


@pytest.mark.parametrize(
    ("fields", "workplace"),
    [
        ({"workLocationType": "Onsite"}, "onsite"),
        ({"physicalLocation": "Full-time onsite"}, "onsite"),
        ({"physicalLocation": "Hybrid"}, "hybrid"),
        ({"physicalLocation": "Hybrid or remote"}, ""),
        ({}, ""),
    ],
)
def test_phenom_describe_reads_the_posting_from_its_page(monkeypatch, fields, workplace):
    places = [{"location": "Austin, Texas, United States"}, {"location": "Akron, Ohio"}]
    page = phenom_page(multi_location=places, recruitingCoordinatorEmail="pat@acme.example",
                       **fields)  # fmt: skip
    asked = []
    monkeypatch.setattr(phenom, "get_text", lambda url: asked.append(url) or page)
    job = Job("Acme", "", "", source="phenom", job_id="phenom:careers.acme.example:R100")
    text = phenom.describe(job, PHENOM)
    assert "Build models." in text and "Needs 2 years." in text
    assert asked == ["https://careers.acme.example/us/en/job/R100"]
    assert (job.title, job.workplace) == ("AI Engineer", workplace)
    assert [job.location, *job.extra_locations] == ["Austin, Texas, United States", "Akron, Ohio"]
    assert "pat@" not in repr(job) and "myworkdayjobs" not in repr(job)


def test_phenom_tells_a_closed_posting_from_a_changed_site(monkeypatch):
    job = Job("Acme", "AI Engineer", "", source="phenom", job_id="phenom:careers.acme.example:R100")

    def answers(status):
        def get(url):
            raise FetchError(f"HTTP {status}", status)

        monkeypatch.setattr(phenom, "get_text", get)

    answers(410)
    assert phenom.describe(job, PHENOM) == ""
    answers(503)
    with pytest.raises(FetchError):
        phenom.describe(job, PHENOM)
    for page in ("<h1>Welcome</h1>", "phApp.ddo = {}", "phApp.ddo = {broken"):
        monkeypatch.setattr(phenom, "get_text", lambda url, page=page: page)
        with pytest.raises(FetchError):
            phenom.describe(job, PHENOM)


@pytest.mark.parametrize(
    ("url", "path", "number"),
    [
        ("https://careers.acme.example/us/en/job/R100/AI-Engineer", "us/en", "R100"),
        ("https://careers.acme.example/global/en/job/130BR", "global/en", "130BR"),
        ("https://careers.acme.example/us/en/job", None, None),
        ("https://careers.acme.example/us/en/jobs/R100", None, None),
        ("https://careers.acme.example/careers/en/job/R100", None, None),
        ("https://careers.acme.example/us/en/job/..%2Fx", None, None),
    ],
)
def test_phenom_links(url, path, number):
    found = parse_link(url)
    if number is None:
        assert found is None
    else:
        assert found.params == {"host": "careers.acme.example", "path": path}
        assert found.job_id == f"phenom:careers.acme.example:{number}"


def test_phenom_board_link_is_the_companys_own_site_only():
    url = "https://careers.acme.example/us/en/search-results?keywords=ai"
    assert parse_board(url).params == PHENOM
    assert parse_board("https://careers.acme.example/us/en") is None
    link = "https://careers.acme.com/us/en/job/R100"
    assert posting.ats_matches_company(link, "Acme")
    assert not posting.ats_matches_company(link, "Globex")


# ---------------------------------------------------------------- microsoft


def ms_sitemap(*slugs):
    urls = ["https://apply.careers.microsoft.com/careers?domain=microsoft.com"]
    jobs = "https://apply.careers.microsoft.com/careers/job/"
    urls += [f"{jobs}{n}-{slug}?domain=microsoft.com" for n, slug in enumerate(slugs, 700001)]
    return "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"


def ms_job(**kw):
    fields = {"title": "ml engineer ii", "location": "United States", "countries": ["US"]} | kw
    return Job("Microsoft", url="", source="microsoft", job_id="microsoft:700001", **fields)


def ms_detail(**kw):
    return {"data": {
        "name": "ML Engineer II (R&D)",
        "locations": ["United States, Multiple Locations, Multiple Locations",
                      "United States, Georgia, Atlanta"],
        "workLocationOption": "onsite",
        "jobDescription": "<b>Qualifications</b><br><p>2+ years of Python</p>",
    } | kw}  # fmt: skip


def ms_page(description, *addresses, title="ML Engineer II (R&D)"):
    places = [{"@type": "Place", "address": a} for a in addresses]
    places = places[0] if len(places) == 1 else places
    posting = {"@type": "JobPosting", "title": title, "description": description,
               "jobLocation": places}  # fmt: skip
    return f'<script type="application/ld+json">\n{json.dumps(posting)}</script>'


@pytest.mark.parametrize(
    ("slug", "title", "place", "countries"),
    [
        ("ml-engineer-ii-united-states-washington-redmond", "ml engineer ii",
         "Redmond, Washington, United States", ["US"]),
        ("ai-lead--united-states-new-mexico-las-cruces", "ai lead",
         "Las Cruces, New Mexico, United States", ["US"]),
        ("engineer-united-states-georgia-atlanta", "engineer",
         "Atlanta, Georgia, United States", ["US"]),
        ("engineer-united-states-multiple-locations-multiple-locations", "engineer",
         "United States", ["US"]),
        ("engineer-united-states", "engineer", "United States", ["US"]),
        ("ai-engineer-hong-kong-multiple-locations", "ai engineer", "Hong Kong", ["HK"]),
        ("united-states-sales-lead-india-karnataka-bangalore", "united states sales lead",
         "India", ["IN"]),
        ("ing%C3%A9nieur-canada-qu%C3%A9bec-quebec-city", "ing\u00e9nieur", "Canada", ["CA"]),
        ("ai-engineer-singapore-singapore-singapore", "ai engineer", "Singapore", ["SG"]),
        ("ai-engineer-australia-new-south-wales-sydney", "ai engineer", "Australia", ["AU"]),
        ("ai-engineer-freedonia-freedonia", "ai engineer freedonia freedonia", "", []),
    ],
)  # fmt: skip
def test_microsoft_reads_title_and_place_from_the_sitemap(
    monkeypatch, slug, title, place, countries
):
    fake = FakeHTTP(ms_sitemap(slug, slug))
    monkeypatch.setattr(microsoft, "get_text", fake)
    job, other = microsoft.fetch({}, ["ignored"])
    assert (job.title, job.location, job.countries) == (title, place, countries)
    assert (job.job_id, other.job_id) == ("microsoft:700001", "microsoft:700002")
    assert job.url == "https://apply.careers.microsoft.com/careers/job/700001"
    assert not job.description and len(fake.calls) == 1


def test_microsoft_without_a_sitemap_is_an_error_not_an_empty_board(monkeypatch):
    monkeypatch.setattr(microsoft, "get_text", FakeHTTP("<html>Moved</html>"))
    with pytest.raises(FetchError):
        microsoft.fetch({}, [])


def test_microsoft_describe_fills_the_real_title_places_and_text(monkeypatch):
    fake = FakeHTTP(ms_detail())
    monkeypatch.setattr(microsoft, "get_json", fake)
    job = ms_job()
    assert microsoft.describe(job, {}) == "Qualifications\n2+ years of Python"
    assert fake.calls[0][1]["position_id"] == "700001"
    assert job.title == "ML Engineer II (R&D)"
    assert (job.location, job.extra_locations) == (
        "United States", ["Atlanta, Georgia, United States"])  # fmt: skip
    assert (job.countries, job.workplace) == (["US"], "onsite")


def test_microsoft_place_that_names_its_city_first_is_left_alone(monkeypatch):
    fake = FakeHTTP(ms_detail(locations=["Mexico City, M\u00e9xico"]))
    monkeypatch.setattr(microsoft, "get_json", fake)
    job = ms_job()
    microsoft.describe(job, {})
    assert (job.location, job.countries) == ("Mexico City, M\u00e9xico", ["MX"])


def test_microsoft_describe_keeps_a_title_the_person_corrected(monkeypatch):
    monkeypatch.setattr(microsoft, "get_json", FakeHTTP(ms_detail()))
    job = ms_job(title="My ML Job")
    microsoft.describe(job, {})
    assert job.title == "My ML Job"


@pytest.mark.parametrize(
    ("site", "workplace"),
    [
        (["0 days / week in-office \u2013 remote"], "remote"),
        (["3 days / week in-office"], "hybrid"),
        (["Fully on-site"], "onsite"),
        (None, "onsite"),
    ],
)
def test_microsoft_workplace_is_the_days_in_the_office(monkeypatch, site, workplace):
    monkeypatch.setattr(microsoft, "get_json", FakeHTTP(ms_detail(efcustomTextWorkSite=site)))
    job = ms_job()
    microsoft.describe(job, {})
    assert job.workplace == workplace


REDMOND = {"addressLocality": "Redmond", "addressRegion": "WA,US",
           "addressCountry": {"@type": "Country", "name": "US"}}  # fmt: skip
VANCOUVER = {"addressLocality": "Vancouver", "addressRegion": "BC,CA",
             "addressCountry": {"@type": "Country", "name": "CA"}}  # fmt: skip


def ms_page_only(monkeypatch, page, error=None):
    error = error or FetchError("HTTP 429", 429)
    monkeypatch.setattr(microsoft, "get_json", FakeHTTP(error))
    monkeypatch.setattr(microsoft, "get_text", FakeHTTP(page))


@pytest.mark.parametrize(
    ("asked", "why"),
    [("2+ years", ""), ("8+ years", qualify.NEEDS_YEARS)],
)
def test_microsoft_busy_api_falls_back_to_the_page_whose_first_minimum_counts(
    monkeypatch, asked, why
):
    text = (
        f"Build models. Ship them. Bachelor's Degree in Computer Science AND {asked} technical "
        "experience. OR Master's Degree in Computer Science AND 1+ year(s) technical experience "
        "OR equivalent experience. Bachelor's Degree in Computer Science AND 9+ years technical "
        "experience. 7+ years experience with Python."
    ).replace("AND 1+ year(s)", f"AND {asked}")
    ms_page_only(monkeypatch, ms_page(text, REDMOND))
    job = ms_job()
    described = microsoft.describe(job, {})
    assert "9+ years" in described and described.startswith("Build models. Ship them.\n")
    assert qualify.unmet(described, "entry", "BS") == why
    assert (job.title, job.location) == ("ML Engineer II (R&D)", "Redmond, WA, United States")


def test_microsoft_page_places_outside_the_us_leave_the_listed_place(monkeypatch):
    ms_page_only(monkeypatch, ms_page("Build models.", VANCOUVER, REDMOND))
    job = ms_job(location="Canada", countries=["CA"])
    assert microsoft.describe(job, {}) == "Build models."
    assert (job.location, job.countries) == ("Canada", ["CA"])


@pytest.mark.parametrize(
    ("source", "text", "listed"),
    [("microsoft", "", False), ("microsoft", "Build models.", True), ("ibm", "", True)],
)
def test_a_microsoft_posting_with_no_text_may_be_closed_so_its_page_must_name_it(
    monkeypatch, source, text, listed
):
    asked = []
    monkeypatch.setattr(scan.link_check, "problem", lambda job, *, listed: asked.append(listed))
    scan._link_problem(Job("Acme", "ML Engineer", "", source=source, description=text))
    assert asked == [listed]


def test_microsoft_tells_a_closed_posting_from_one_it_couldnt_read(monkeypatch):
    ms_page_only(monkeypatch, "<title>Careers</title>", FetchError("HTTP 404", 404))
    assert microsoft.describe(ms_job(), {}) == ""
    for reply in (FetchError("HTTP 429", 429), {"data": None}, {"data": {"name": "ML Engineer"}}):
        monkeypatch.setattr(microsoft, "get_json", FakeHTTP(reply))
        with pytest.raises(FetchError):
            microsoft.describe(ms_job(), {})


@pytest.mark.parametrize(
    ("url", "job_id"),
    [
        ("https://apply.careers.microsoft.com/careers/job/1970", "microsoft:1970"),
        ("https://apply.careers.microsoft.com/careers/job/1970-ai-engineer?domain=microsoft.com",
         "microsoft:1970"),
        ("https://apply.careers.microsoft.com/careers?pid=1970&domain=microsoft.com",
         "microsoft:1970"),
        ("https://apply.careers.microsoft.com/careers/job/x", None),
        ("https://apply.careers.microsoft.com/careers?query=ai", None),
        ("https://apply.careers.microsoft.com.evil.example/careers/job/1970", None),
    ],
)  # fmt: skip
def test_microsoft_links(url, job_id):
    found = parse_link(url)
    assert (found and (found.source, found.job_id)) == (job_id and ("microsoft", job_id))


# ---------------------------------------------------------------- oracle hcm


def ohcm_req(**kw):
    r = {
        "Id": "210784638",
        "Title": "Applied AI Engineer",
        "PrimaryLocation": "Plano, TX, United States",
        "PrimaryLocationCountry": "US",
        "ShortDescriptionStr": "Short.",
        "WorkplaceType": "",
        "WorkplaceTypeCode": None,
        "secondaryLocations": [
            {"Name": "Columbus, OH, United States", "CountryCode": "US"},
            {"Name": "London, United Kingdom", "CountryCode": "GB"},
            {"Name": "Plano, TX, United States", "CountryCode": "US"},
        ],
    }
    r.update(kw)
    return r


OHCM = {"host": "jpmc.fa.oraclecloud.com", "site": "CX_1001"}


def test_oracle_reads_secondary_locations_and_countries(monkeypatch):
    fake = FakeHTTP({"items": [{"requisitionList": [ohcm_req()]}]})
    monkeypatch.setattr(oracle_hcm, "get_json", fake)
    [job] = oracle_hcm.fetch(OHCM, ["ai"])
    assert job.location == "Plano, TX, United States"
    assert job.extra_locations == ["Columbus, OH, United States", "London, United Kingdom"]
    assert job.countries == ["US", "GB"]
    assert job.workplace == ""


@pytest.mark.parametrize(
    ("text", "code", "workplace"),
    [
        ("On-site", "ORA_ON_SITE", "onsite"),
        ("Field", "ORA_REMOTE", ""),  # Dell: at customers' sites, not remote
        ("Hybrid", "ORA_HYBRID", "hybrid"),
        ("Hybrid", None, "hybrid"),
        ("", None, ""),
    ],
)
def test_oracle_workplace_from_workplace_type(monkeypatch, text, code, workplace):
    raw = ohcm_req(WorkplaceType=text, WorkplaceTypeCode=code)
    monkeypatch.setattr(oracle_hcm, "get_json", FakeHTTP({"items": [{"requisitionList": [raw]}]}))
    [job] = oracle_hcm.fetch(OHCM, ["ai"])
    assert job.workplace == workplace


def ohcm_job():
    return Job("JPMC", "AI", "u", description="Short.", source="oracle_hcm",
               job_id="ohcm:CX_1001:210784638", summary_only=True)  # fmt: skip


def test_oracle_details_replaces_short_description_with_full_one(monkeypatch):
    full = {
        "items": [
            {
                "ExternalDescriptionStr": "<p>Pay range $150,000 - $190,000.</p>",
                "ExternalQualificationsStr": "<p>Active TS/SCI clearance.</p>",
                "ExternalResponsibilitiesStr": None,
            }
        ]
    }
    fake = FakeHTTP(full)
    monkeypatch.setattr(oracle_hcm, "get_json", fake)
    job = ohcm_job()
    assert oracle_hcm.details(job, OHCM) is None
    assert len(fake.calls) == 1
    assert "recruitingCEJobRequisitionDetails" in fake.calls[0][0]
    assert "$150,000 - $190,000" in job.description
    assert "TS/SCI" in job.description
    assert not job.summary_only
    assert oracle_hcm.SOURCE.details is oracle_hcm.details


def test_oracle_details_failure_keeps_short_description(monkeypatch):
    monkeypatch.setattr(oracle_hcm, "get_json", FakeHTTP(FetchError("HTTP 404")))
    job = ohcm_job()
    oracle_hcm.details(job, OHCM)
    assert job.description == "Short." and job.summary_only


def test_oracles_list_gives_only_a_summary(monkeypatch):
    raw = {"Id": 1, "Title": "AI Engineer", "ShortDescriptionStr": "Short."}
    monkeypatch.setattr(oracle_hcm, "get_json", FakeHTTP({"items": [{"requisitionList": [raw]}]}))
    [job] = oracle_hcm.fetch(OHCM, ["ai"])
    assert job.summary_only


# ---------------------------------------------------------------- eightfold

EIGHTFOLD = {"base": "https://careers.acme.example", "domain": "acme.example"}


def eightfold_job(monkeypatch, **kw):
    p = {
        "id": 700077,
        "name": "ML Engineer",
        "location": "Bangalore, India",
        "locations": ["Bangalore, India", "Boston, MA, United States"],
        "canonicalPositionUrl": "https://careers.acme.example/careers/job/700077",
    }
    monkeypatch.setattr(
        eightfold, "get_json", FakeHTTP({"count": 1, "positions": [p | kw]}, {"positions": []})
    )
    [job] = eightfold.fetch(EIGHTFOLD, ["ml"])
    return job


def test_eightfold_keeps_a_job_whose_other_location_suits(monkeypatch):
    job = eightfold_job(monkeypatch)
    assert job.location == "Bangalore, India"
    assert job.extra_locations == ["Boston, MA, United States"]
    us_only = Prefs(filter_countries=frozenset({"US"}))
    verdict = judge([job.location, *job.extra_locations], us_only, job.workplace, job.countries)
    assert verdict.keep and verdict.best == "Boston, MA, United States"


@pytest.mark.parametrize(
    ("location", "locations", "expected"),
    [
        # More than three, the primary not first, one listed twice and an empty one.
        ("Pune", ["Austin", "Pune", "Boston", "Austin", "", None, "Rome"],
         ("Pune", ["Austin", "Boston", "Rome"])),
        ("Pune", ["Boston"], ("Pune", ["Boston"])),  # the primary missing from the list
        ("Pune", ["Pune"], ("Pune", [])),
        ("Pune", None, ("Pune", [])),
        (None, ["Pune", "Austin", "Rome", "Boston"], ("Pune", ["Austin", "Rome", "Boston"])),
        ("", [], ("", [])),
    ],
)  # fmt: skip
def test_eightfold_reads_every_location_once(monkeypatch, location, locations, expected):
    job = eightfold_job(monkeypatch, location=location, locations=locations)
    assert (job.location, job.extra_locations) == expected


@pytest.mark.parametrize(
    ("option", "workplace"),
    [("onsite", "onsite"), ("hybrid", "hybrid"), ("remote", "remote"), ("other", ""), (None, "")],
)
def test_eightfold_workplace_from_work_location_option(monkeypatch, option, workplace):
    assert eightfold_job(monkeypatch, work_location_option=option).workplace == workplace


# ---------------------------------------------------------------- smartrecruiters


def sr_location(**flags):
    return {"city": "Boston", "country": "us", "fullLocation": "Boston, MA, United States"} | flags


SR_WORKPLACES = pytest.mark.parametrize(
    ("flags", "workplace"),
    [
        ({"remote": True, "hybrid": False}, "remote"),
        ({"remote": False, "hybrid": True}, "hybrid"),
        ({"remote": True, "hybrid": True}, "hybrid"),
        ({"remote": False, "hybrid": False}, ""),  # no flag says onsite, so it stays unknown
        ({}, ""),
    ],
)


@SR_WORKPLACES
def test_smartrecruiters_list_flags_set_the_workplace(monkeypatch, flags, workplace):
    posting = {"id": "744", "name": "ML Engineer", "location": sr_location(**flags)}
    listing = {"totalFound": 1, "content": [posting]}
    monkeypatch.setattr(smartrecruiters, "get_json", FakeHTTP(listing))
    [job] = smartrecruiters.fetch({"company": "acme"}, ["ml"])
    assert (job.location, job.workplace) == ("Boston, MA, United States", workplace)


@SR_WORKPLACES
def test_smartrecruiters_describe_sets_the_workplace(monkeypatch, flags, workplace):
    detail = {
        "location": sr_location(**flags),
        "jobAd": {"sections": {"jobDescription": {"text": "<p>Build models.</p>"}}},
    }
    monkeypatch.setattr(smartrecruiters, "get_json", FakeHTTP(detail))
    job = Job(company="Acme", title="ML Engineer", url="", location="", source="smartrecruiters",
              job_id="sr:acme:744")  # fmt: skip
    assert smartrecruiters.describe(job, {"company": "acme"}).strip() == "Build models."
    assert job.workplace == workplace


def test_smartrecruiters_describe_without_flags_keeps_the_listed_workplace(monkeypatch):
    monkeypatch.setattr(smartrecruiters, "get_json", FakeHTTP({"jobAd": {"sections": {}}}))
    job = Job(company="Acme", title="ML Engineer", url="", location="", source="smartrecruiters",
              job_id="sr:acme:744", workplace="remote")  # fmt: skip
    smartrecruiters.describe(job, {"company": "acme"})
    assert job.workplace == "remote"


# ---------------------------------------------------------------- workable


def workable_result(**kw):
    r = {
        "shortcode": "DB4D7C0EC8",
        "title": "ML Engineer",
        "remote": True,
        "location": {"city": "Paris", "country": "France", "countryCode": "FR", "region": None},
        "locations": [{"city": "Paris", "country": "France", "countryCode": "FR"}],
        "workplace": "hybrid",
    }
    r.update(kw)
    return r


@pytest.mark.parametrize(
    ("workplace", "remote", "location", "expected"),
    [
        ("hybrid", True, "Paris, France", "hybrid"),
        ("remote", True, "Paris, France", "remote"),
        ("on_site", False, "Paris, France", "onsite"),
        (None, True, "Paris, France (Remote)", ""),
    ],
)
def test_workable_workplace_and_country(monkeypatch, workplace, remote, location, expected):
    raw = workable_result(workplace=workplace, remote=remote)
    monkeypatch.setattr(workable, "post_json", FakeHTTP({"results": [raw]}))
    [job] = workable.fetch({"account": "huggingface"}, [])
    assert (job.location, job.workplace, job.countries) == (location, expected, ["FR"])


BOSTON = {"city": "Boston", "country": "United States", "countryCode": "US"}


def test_workable_secondary_locations_become_extra_locations(monkeypatch):
    raw = workable_result(locations=[workable_result()["location"], BOSTON])
    monkeypatch.setattr(workable, "post_json", FakeHTTP({"results": [raw]}))
    [job] = workable.fetch({"account": "huggingface"}, [])
    assert (job.location, job.extra_locations) == ("Paris, France", ["Boston, United States"])
    assert job.countries == ["FR", "US"]
    us_only = Prefs(filter_countries=frozenset({"US"}))
    verdict = judge([job.location, *job.extra_locations], us_only, job.workplace, job.countries)
    assert verdict.keep and verdict.best == "Boston, United States"


def test_workable_secondary_locations_keep_the_remote_fallback(monkeypatch):
    raw = workable_result(workplace=None, remote=True, locations=[BOSTON])
    monkeypatch.setattr(workable, "post_json", FakeHTTP({"results": [raw]}))
    [job] = workable.fetch({"account": "huggingface"}, [])
    assert job.location == "Paris, France (Remote)"
    assert job.extra_locations == ["Boston, United States (Remote)"]


def workable_field(id_, label, required, type_, **kw):
    return {"id": id_, "label": label, "required": required, "type": type_, **kw}


WORKABLE_FORM = [
    {
        "name": "Personal information",
        "fields": [
            workable_field("firstname", "First name", True, "text", maxLength=127),
            workable_field("email", "Email", True, "email"),
        ],
    },
    {
        "name": "Profile",
        "fields": [
            workable_field(
                "experience", "Experience", False, "group",
                fields=[workable_field("summary", "Summary", True, "paragraph")],
            ),
            workable_field("resume", "Resume", True, "file", maxFileSize=12000000),
            workable_field("CA_47143", "Github profile", True, "paragraph"),
        ],
    },
    {
        "name": "Details",
        "fields": [
            workable_field("cover_letter", "Cover letter", False, "paragraph", maxLength=200000),
            workable_field("CA_10629", "How did you hear about us?", False, "text"),
            workable_field("QA_11844066", "Did you start your first written answer below with "
                           "the exact phrase we asked for?", True, "boolean"),
            workable_field("QA_11844067", "Why Hugging Face, and where would you make the "
                           "biggest difference in this role? Write it yourself.", True,
                           "paragraph"),
            workable_field("QA_11857992", "Share 2-3 of your open-source contributions with "
                           "links (GitHub PRs, issues, or projects you maintain).", True,
                           "paragraph"),
        ],
    },
]  # fmt: skip


def workable_job():
    return Job("Hugging Face", "MLE", "u", source="workable", job_id="workable:huggingface:19A1")


def test_workable_details_reads_the_application_form(monkeypatch):
    fake = FakeHTTP(WORKABLE_FORM)
    monkeypatch.setattr(workable, "get_json", fake)
    job = workable_job()
    workable.details(job, {"account": "huggingface"})
    [(url, _)] = fake.calls
    assert url == "https://apply.workable.com/api/v1/jobs/19A1/form"
    # The optional Experience group's required Summary only applies once a row is added.
    assert (job.materials, job.form_read, job.essays) == (
        ["Resume", "Cover Letter (optional)"],
        True,
        2,
    )


@pytest.mark.parametrize("reply", [FetchError("HTTP 404"), {"error": "x"}, []])
def test_workable_details_without_a_form_leaves_job_alone(monkeypatch, reply):
    monkeypatch.setattr(workable, "get_json", FakeHTTP(reply))
    job = workable_job()
    workable.details(job, {"account": "huggingface"})
    assert (job.materials, job.form_read, job.essays) == ([], False, 0)


def test_workable_source_has_describe_and_details():
    assert workable.SOURCE.details is workable.details
    assert workable.SOURCE.describe is workable.describe


# ---------------------------------------------------------------- ashby application form


def ashby_entry(path, title, type_, required):
    return {
        "id": f"entry-{path}",
        "isRequired": required,
        "field": {"id": f"id-{path}", "path": path, "humanReadablePath": title, "title": title,
                  "type": type_, "isNullable": not required, "isPrivate": False,
                  "__autoSerializationID": f"{type_}Field"},
    }  # fmt: skip


def ashby_form(*entries):
    return {
        "data": {
            "jobPosting": {
                "id": "240d459b",
                "applicationForm": {"sections": [{"fieldEntries": list(entries)}]},
            }
        }
    }


ASHBY_FORM = ashby_form(
    ashby_entry("_systemfield_name", "Name", "String", True),
    ashby_entry("_systemfield_email", "Email", "Email", True),
    ashby_entry("_systemfield_resume", "Resume", "File", True),
    ashby_entry("cover_letter", "Cover Letter", "File", False),
    ashby_entry("question_10174608004", "LinkedIn Profile", "String", False),
    ashby_entry("question_10174611004",
                "Please provide an example or evidence of your exceptional ability.", "String",
                True),
    ashby_entry("question_10174618004", "When can you start a new role?", "String", True),
    ashby_entry("cbf961d9", "What are the most interesting aspects of Perplexity that you are "
                "excited to work on?", "LongText", True),
    ashby_entry("c2924ba3", "Exercise Submission (Shared URL)", "Url", True),
    ashby_entry("question_10174617004", "Are you authorized to work lawfully in the US?",
                "ValueSelect", True),
)  # fmt: skip


def ashby_listed():
    return Job("OpenAI", "FDE", "u", source="ashby", job_id="ashby:openai:240d459b")


def test_ashby_details_reads_the_application_form(monkeypatch):
    fake = FakeHTTP(ASHBY_FORM)
    monkeypatch.setattr(ashby, "post_json", fake)
    job = ashby_listed()
    ashby.details(job, {"org": "openai"})
    [(url, body)] = fake.calls
    assert url == "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"
    assert body["variables"] == {
        "organizationHostedJobsPageName": "openai",
        "jobPostingId": "240d459b",
    }
    assert "applicationForm" in body["query"] and "isRequired" in body["query"]
    assert (job.materials, job.form_read, job.essays) == (
        ["Resume", "Cover Letter (optional)"],
        True,
        3,
    )


@pytest.mark.parametrize(
    "reply",
    [
        FetchError("HTTP 500"),
        {"errors": [{"message": "Unknown field"}]},
        {"data": {"jobPosting": None}},
        {"data": {"jobPosting": {"applicationForm": None}}},
        {"data": {"jobPosting": {"applicationForm": {"sections": "?"}}}},
        "not json object",
    ],
)
def test_ashby_details_fails_soft(monkeypatch, reply):
    monkeypatch.setattr(ashby, "post_json", FakeHTTP(reply))
    job = ashby_listed()
    ashby.details(job, {"org": "openai"})
    assert (job.materials, job.form_read, job.essays) == ([], False, 0)


def test_ashby_source_has_details():
    assert ashby.SOURCE.details is ashby.details


def ashby_posting(**kw):
    """ApiJobPosting's reply for one posting, with the fields seen live on the openai and
    snowflake boards (2026-11-27)."""
    p = {
        **ASHBY_FORM["data"]["jobPosting"],
        "title": "Forward Deployed Engineer ",
        "locationName": "San Francisco",
        "secondaryLocationNames": ["New York City", "San Francisco", "New York City"],
        "workplaceType": "Hybrid",
        "descriptionHtml": "<p>Deploy &amp; ship.</p>",
    }
    p.update(kw)
    return {"data": {"jobPosting": p}}


ASHBY_FOUND = Job(
    "",
    "Forward Deployed Engineer",
    "https://jobs.ashbyhq.com/openai/240d459b",
    location="San Francisco",
    description="Deploy & ship.",
    source="ashby",
    job_id="ashby:openai:240d459b",
    extra_locations=["New York City"],
    workplace="hybrid",
)


def test_ashby_reads_one_posting_and_its_form_in_one_request(monkeypatch):
    fake = FakeHTTP(ashby_posting())
    monkeypatch.setattr(ashby, "post_json", fake)
    monkeypatch.setattr(ashby, "get_json", FakeHTTP(AssertionError("listing downloaded")))
    found, fields = ashby.read_one(ashby_listed(), {"org": "openai"}, True)
    [(url, body)] = fake.calls  # the board's listing (14 MB on openai's) isn't downloaded
    assert url == ashby.GRAPHQL
    assert body["variables"] == {
        "organizationHostedJobsPageName": "openai",
        "jobPostingId": "240d459b",
    }
    for name in ("title", "locationName", "descriptionHtml", "applicationForm"):
        assert name in body["query"]
    assert found == ASHBY_FOUND
    monkeypatch.setattr(ashby, "post_json", FakeHTTP(ASHBY_FORM))
    assert fields == ashby.form(ashby_listed(), {"org": "openai"})


def test_ashby_reads_one_posting_without_its_form_when_not_asked(monkeypatch):
    fake = FakeHTTP(ashby_posting(applicationForm=None))
    monkeypatch.setattr(ashby, "post_json", fake)
    found, fields = ashby.read_one(ashby_listed(), {"org": "openai"}, False)
    assert (found, fields) == (ASHBY_FOUND, None)
    assert "applicationForm" not in fake.calls[0][1]["query"]


def test_ashby_one_posting_asks_for_the_plain_org_name_and_keeps_its_link(monkeypatch):
    fake = FakeHTTP(ashby_posting())
    monkeypatch.setattr(ashby, "post_json", fake)
    job = Job("Acme", "FDE", "u", source="ashby", job_id="ashby:Acme%20AI:240d459b")
    found, _ = ashby.read_one(job, {"org": "Acme%20AI"}, False)
    assert fake.calls[0][1]["variables"]["organizationHostedJobsPageName"] == "Acme AI"
    assert (found.url, found.job_id) == (
        "https://jobs.ashbyhq.com/Acme%20AI/240d459b",
        "ashby:Acme%20AI:240d459b",
    )


def test_ashby_one_posting_reads_the_workplace_and_tolerates_missing_fields(monkeypatch):
    reply = ashby_posting(
        workplaceType="Remote", secondaryLocationNames=None, locationName=None, title=None
    )
    monkeypatch.setattr(ashby, "post_json", FakeHTTP(reply))
    found, _ = ashby.read_one(ashby_listed(), {"org": "openai"}, False)
    assert (found.title, found.location, found.extra_locations, found.workplace) == (
        "",
        "",
        [],
        "remote",
    )


def test_ashby_one_posting_that_is_gone_is_none(monkeypatch):
    fake = FakeHTTP({"data": {"jobPosting": None}})
    monkeypatch.setattr(ashby, "post_json", fake)
    monkeypatch.setattr(ashby, "get_json", FakeHTTP(AssertionError("listing downloaded")))
    assert ashby.read_one(ashby_listed(), {"org": "openai"}, True) == (None, None)
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    "reply",
    [
        FetchError("HTTP 500"),
        {"errors": [{"message": 'Cannot query field "locationName"'}]},
        {"data": {"jobPosting": {"id": "240d459b"}}},  # no text: not the shape we know
        "not json object",
    ],
)
def test_ashby_one_posting_falls_back_to_the_listing_and_form_when_the_query_fails(
    monkeypatch, reply
):
    # The GraphQL API is undocumented: if it changes, apply reads what it read before.
    posts = FakeHTTP(reply, ASHBY_FORM)
    listing = FakeHTTP({"jobs": [ashby_job(id="240d459b")]})
    monkeypatch.setattr(ashby, "post_json", posts)
    monkeypatch.setattr(ashby, "get_json", listing)
    found, fields = ashby.read_one(ashby_listed(), {"org": "openai"}, True)
    assert found.job_id == "ashby:openai:240d459b"
    assert found.title == ashby_job()["title"].strip()
    assert [f.label for f in fields][:3] == ["Name", "Email", "Resume"]
    assert [c[0] for c in listing.calls] == ["https://api.ashbyhq.com/posting-api/job-board/openai"]
    assert "title" not in posts.calls[1][1]["query"]  # the form on its own, as form() asks


# A board whose hosted pages are off: its postings open on the company's own site.
OWN_SITE = {"org": "acme", "job_link": "https://acme.example/careers/roles?ashby_jid={id}"}


def test_ashby_links_jobs_to_the_companys_own_site_when_told_how(monkeypatch):
    monkeypatch.setattr(ashby, "get_json", FakeHTTP({"jobs": [ashby_job(id="240d459b")]}))
    [job] = ashby.fetch(OWN_SITE, [])
    assert job.url == "https://acme.example/careers/roles?ashby_jid=240d459b"
    assert job.job_id == "ashby:acme:240d459b"


def test_ashby_one_posting_links_to_the_companys_own_site_too(monkeypatch):
    monkeypatch.setattr(ashby, "post_json", FakeHTTP(ashby_posting()))
    found, _ = ashby.read_one(ashby_listed(), OWN_SITE, False)
    assert found.url == "https://acme.example/careers/roles?ashby_jid=240d459b"


@pytest.mark.parametrize("link", ["https://acme.example/careers", "", None, 7])
def test_ashby_refuses_a_job_link_with_no_place_for_the_id(monkeypatch, link):
    """Every job would get the same link, so the company fails instead."""
    monkeypatch.setattr(ashby, "get_json", FakeHTTP({"jobs": [ashby_job()]}))
    with pytest.raises(ValueError, match=r"job_link .*\{id\}"):
        ashby.fetch({"org": "acme", "job_link": link}, [])


@pytest.mark.parametrize("listing", [FetchError("HTTP 500", 500), {"jobs": []}])
def test_ashby_one_posting_isnt_called_gone_when_the_query_fails(monkeypatch, listing):
    """The listing leaves out unlisted postings, so it can't say that one is gone."""
    monkeypatch.setattr(ashby, "post_json", FakeHTTP(FetchError("HTTP 500", 500)))
    monkeypatch.setattr(ashby, "get_json", FakeHTTP(listing))
    with pytest.raises(FetchError):
        ashby.read_one(ashby_listed(), {"org": "openai"}, True)


# ---------------------------------------------------------------- lever application form


def lever_card(text, *fields):
    """fields: (type, text, required) or (type, text, required, description) each."""
    template = {
        "text": text,
        "fields": [
            {
                "type": t,
                "text": label,
                "description": (desc or [""])[0],
                "required": req,
                "id": f"f{n}",
            }
            for n, (t, label, req, *desc) in enumerate(fields)
        ],  # fmt: skip
        "id": "a69a985a",
    }
    value = html.escape(json.dumps(template), quote=True)
    return f'<input type="hidden" value="{value}" name="cards[a69a985a][baseTemplate]"><ul></ul>'


def lever_page(*cards):
    return (
        '<form><input class="application-file-input" data-qa="input-resume" '
        'id="resume-upload-input" name="resume" type="file">'
        + "".join(cards)
        + '<button data-qa="btn-submit">Submit</button></form>'
    )


def test_lever_details_reads_custom_question_cards(monkeypatch):
    page = lever_page(
        lever_card(
            "Additional Questions",
            ("textarea", "Why do you want to work at Palantir?", True),
            ("textarea", "What has been your favorite project? Why?", False),
            ("text", "Preferred Name | What would you like us to call you?", True),
        ),
        lever_card(
            "Work Authorization",
            ("multiple-choice", "Are you legally authorized to work here?", True),
        ),
    )
    fake = FakeHTTP(page)
    monkeypatch.setattr(lever, "get_text", fake)
    job = Job("Palantir", "FDE", "u", source="lever", job_id="lever:palantir:6940fc9a")
    lever.details(job, {"site": "palantir"})
    assert fake.calls[0][0] == "https://jobs.lever.co/palantir/6940fc9a/apply"
    assert (job.materials, job.form_read, job.essays) == (["Resume"], True, 1)


def test_lever_details_uses_the_eu_host(monkeypatch):
    fake = FakeHTTP(lever_page())
    monkeypatch.setattr(lever, "get_text", fake)
    job = Job("X", "FDE", "u", source="lever", job_id="lever:x:1")
    lever.details(job, {"site": "x", "region": "eu"})
    assert fake.calls[0][0] == "https://jobs.eu.lever.co/x/1/apply"
    assert (job.form_read, job.essays) == (True, 0)


@pytest.mark.parametrize("reply", [FetchError("HTTP 404"), "<html>Page not found</html>"])
def test_lever_details_without_a_form_leaves_job_alone(monkeypatch, reply):
    monkeypatch.setattr(lever, "get_text", FakeHTTP(reply))
    job = Job("Palantir", "FDE", "u", source="lever", job_id="lever:palantir:1")
    lever.details(job, {"site": "palantir"})
    assert (job.materials, job.form_read) == ([], False)


def test_lever_details_leaves_job_alone_when_a_card_does_not_decode(monkeypatch):
    broken = '<input type="hidden" value="{not json" name="cards[x][baseTemplate]">'
    page = lever_page(lever_card("Questions", ("textarea", "Why Palantir?", True)), broken)
    monkeypatch.setattr(lever, "get_text", FakeHTTP(page))
    job = Job("Palantir", "FDE", "u", source="lever", job_id="lever:palantir:1")
    lever.details(job, {"site": "palantir"})
    assert (job.materials, job.form_read, job.essays) == ([], False, 0)


def test_lever_form_returns_the_resume_and_each_card_field(monkeypatch):
    page = lever_page(
        lever_card(
            "Additional Questions",
            ("textarea", "Why Palantir?", True, "  Keep it under 300 words.  "),
            ("multiple-choice", "Are you legally authorized to work here?", False),
        )
    )
    fake = FakeHTTP(page)
    monkeypatch.setattr(lever, "get_text", fake)
    job = Job("Palantir", "FDE", "u", source="lever", job_id="lever:palantir:6940fc9a")
    assert lever.form(job, {"site": "palantir"}) == [
        Field("Resume", "file", True, "resume"),
        # A card's field is keyed by its input's name on the form, for `apply --fill`.
        Field("Why Palantir?", "long", True, "cards[a69a985a][field0]", "Keep it under 300 words."),
        Field(
            "Are you legally authorized to work here?", "choice", False, "cards[a69a985a][field1]"
        ),
    ]
    assert fake.calls[0][0] == "https://jobs.lever.co/palantir/6940fc9a/apply"
    assert lever.SOURCE.form is lever.form


@pytest.mark.parametrize("reply", [FetchError("HTTP 404"), "<html>Page not found</html>"])
def test_lever_form_is_none_without_a_form(monkeypatch, reply):
    monkeypatch.setattr(lever, "get_text", FakeHTTP(reply))
    job = Job("Palantir", "FDE", "u", source="lever", job_id="lever:palantir:1")
    assert lever.form(job, {"site": "palantir"}) is None


def test_ashby_form_returns_every_field_in_order(monkeypatch):
    fake = FakeHTTP(ASHBY_FORM)
    monkeypatch.setattr(ashby, "post_json", fake)
    fields = ashby.form(ashby_listed(), {"org": "openai"})
    assert len(fake.calls) == 1
    assert fields[:3] == [
        Field("Name", "short", True, "_systemfield_name"),
        Field("Email", "other", True, "_systemfield_email"),
        Field("Resume", "file", True, "_systemfield_resume"),
    ]
    assert [f.key for f in fields][-2:] == ["c2924ba3", "question_10174617004"]
    assert ashby.SOURCE.form is ashby.form


@pytest.mark.parametrize(
    "reply",
    [FetchError("HTTP 500"), {"errors": [{"message": "x"}]}, {"data": {"jobPosting": None}}],
)
def test_ashby_form_is_none_without_a_form(monkeypatch, reply):
    monkeypatch.setattr(ashby, "post_json", FakeHTTP(reply))
    assert ashby.form(ashby_listed(), {"org": "openai"}) is None


def test_workable_form_flattens_groups_into_fields(monkeypatch):
    fake = FakeHTTP(WORKABLE_FORM)
    monkeypatch.setattr(workable, "get_json", fake)
    fields = workable.form(workable_job(), {"account": "huggingface"})
    assert fake.calls == [("https://apply.workable.com/api/v1/jobs/19A1/form", None)]
    assert [f.key for f in fields][:4] == ["firstname", "email", "summary", "resume"]
    assert fields[2] == Field("Summary", "long", False, "summary")  # its group is optional
    assert fields[3] == Field("Resume", "file", True, "resume")
    assert workable.SOURCE.form is workable.form


@pytest.mark.parametrize("reply", [FetchError("HTTP 404"), {"error": "x"}, []])
def test_workable_form_is_none_without_a_form(monkeypatch, reply):
    monkeypatch.setattr(workable, "get_json", FakeHTTP(reply))
    assert workable.form(workable_job(), {"account": "huggingface"}) is None


# ---------------------------------------------------------------- apply pages


@pytest.mark.parametrize(
    ("source", "params", "job_id", "page"),
    [
        (
            "greenhouse",
            {"board": "acme"},
            "gh:acme:123",
            "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=123",
        ),
        (
            "lever",
            {"site": "palantir"},
            "lever:palantir:6ed76ce8",
            "https://jobs.lever.co/palantir/6ed76ce8/apply",
        ),
        (
            "lever",
            {"site": "x", "region": "eu"},
            "lever:x:1",
            "https://jobs.eu.lever.co/x/1/apply",
        ),
        (
            "ashby",
            {"org": "Acme%20AI"},
            "ashby:Acme%20AI:8fb1615c",
            "https://jobs.ashbyhq.com/Acme%20AI/8fb1615c/application",
        ),
        (  # with hosted pages off, only the form the company's own site embeds is there
            "ashby",
            OWN_SITE,
            "ashby:acme:8fb1615c",
            "https://jobs.ashbyhq.com/acme/8fb1615c/application?embed=js",
        ),
        (
            "workable",
            {"account": "huggingface"},
            "workable:huggingface:2F83B48969",
            "https://apply.workable.com/huggingface/j/2F83B48969/apply/",
        ),
    ],
)
def test_a_boards_apply_page_is_its_hosted_form(source, params, job_id, page):
    from job_pipeline.sources import registry

    assert registry()[source].apply_page(params, job_id) == page


def test_boards_whose_form_job_pipeline_cannot_read_have_no_apply_page():
    from job_pipeline.sources import registry

    without = {name for name, src in registry().items() if src.apply_page is None}
    assert without == {
        "workday",
        "smartrecruiters",
        "eightfold",
        "oracle_hcm",
        "amazon",
        "ibm",
        "meta",
        "apple",
        "microsoft",
        "phenom",
        "google",
    }

import random

import pytest

from job_pipeline import balance
from job_pipeline.comp import Pay
from job_pipeline.db import JobDB
from job_pipeline.models import Job
from job_pipeline.prefs import Prefs
from job_pipeline.rank import effort, rank_rows, record, similar_to, sort_key, summary

COMMUTE = (("A", ("Portsmouth, NH",)), ("B", ("Boston, MA",)))


def prefs(*rank: str, **kw) -> Prefs:
    return Prefs(home="Arden, ME", commute=COMMUTE, rank=rank, **kw)


def usd(lo: float, hi: float | None = None) -> dict:
    return Pay(lo, hi or lo, basis="structured").to_dict()


def row(company: str, title: str = "AI Engineer", id: int = 1, **kw) -> dict:
    """A DB row dict as JobDB.list() returns it."""
    rec = {
        "id": id,
        "title": title,
        "company": company,
        "url": f"https://example.com/{company}/{id}",
        "category": "AI Engineer",
        "level": "",
        "materials": "Resume",
        "locations": [],
        "source": "greenhouse",
        "company_key": company.lower(),
        "title_key": title.lower(),
        "workplace": "",
        "countries": [],
        "pay": None,
        "clearance": "",
        "variants": [],
    }
    rec.update(kw)
    return rec


def order(rows: list[dict], p: Prefs) -> list[str]:
    return [r["company"] for r in rank_rows(rows, p)]


@pytest.mark.parametrize(
    "materials,expected",
    [
        ("Resume", 0),
        ("Resume, Cover Letter (optional)", 0),  # anything optional costs nothing
        ("Resume, Writing Sample (optional), Portfolio (optional)", 0),
        ("Resume, Security Clearance", 0),
        ("Resume, Headshot", 0),  # unknown names
        ("", 0),
        ("Resume, Cover Letter", 2),
        ("Writing Sample", 2),
        ("Transcript", 1),
        ("References", 1),
        ("Portfolio", 1),
        ("Resume, Cover Letter, Transcript, References (optional)", 3),
        (["Resume", "cover letter", "Portfolio"], 3),  # a list, any case
    ],
)
def test_effort_scores_materials(materials, expected):
    assert effort(materials, "greenhouse") == expected


@pytest.mark.parametrize(
    "source,expected",
    [
        ("workday", 2),
        ("oracle_hcm", 1),
        ("amazon", 1),
        ("llm", 1),  # application form unknown
        ("greenhouse", 0),
        ("ashby", 0),
        ("", 0),
    ],
)
def test_effort_counts_the_application_form(source, expected):
    assert effort("Resume", source) == expected
    assert effort("Resume, Cover Letter", source) == expected + 2


# Precedence: each pair is built so every lower key (and the company tie-breaker) disagrees.


def test_location_beats_fde():
    rows = [
        row("Acme", category="FDE", locations=["Boston, MA"], pay=usd(300_000)),
        row("Zeta", category="Similar", locations=["Portsmouth, NH"], pay=usd(50_000)),
    ]
    assert order(rows, prefs("location", "fde", "comp")) == ["Zeta", "Acme"]
    assert order(rows, prefs("fde", "location")) == ["Acme", "Zeta"]


def test_fde_beats_comp():
    rows = [
        row("Acme", category="Similar", pay=usd(250_000), materials="Resume"),
        row("Zeta", category="FDE", pay=usd(90_000), materials="Resume, Cover Letter"),
    ]
    assert order(rows, prefs("fde", "comp", "effort")) == ["Zeta", "Acme"]
    assert order(rows, prefs("comp", "fde")) == ["Acme", "Zeta"]


def test_comp_band_edge():
    rows = [row("Acme", pay=usd(129_999)), row("Zeta", pay=usd(130_000))]
    assert order(rows, prefs("comp", comp_band=10_000)) == ["Zeta", "Acme"]
    # Inside one band the pay ties and company decides.
    same = [row("Zeta", pay=usd(139_999)), row("Acme", pay=usd(130_000))]
    assert order(same, prefs("comp", comp_band=10_000)) == ["Acme", "Zeta"]


def test_comp_uses_the_range_minimum():
    rows = [row("Acme", pay=usd(120_000, 200_000)), row("Zeta", pay=usd(130_000, 140_000))]
    assert order(rows, prefs("comp")) == ["Zeta", "Acme"]


def test_hourly_pay_compares_as_annual():
    hourly = Pay(80, 90, interval="hour").to_dict()  # 166,400 a year
    rows = [row("Acme", pay=usd(150_000)), row("Zeta", pay=hourly)]
    assert order(rows, prefs("comp")) == ["Zeta", "Acme"]


def test_unknown_comp_sorts_after_known_only_within_a_location_bucket():
    rows = [
        row("Acme", locations=["Boston, MA"], pay=usd(200_000)),
        row("Beta", locations=["Portsmouth, NH"]),  # unknown pay
        row("Cora", locations=["Portsmouth, NH"], pay=usd(100_000)),
    ]
    assert order(rows, prefs("location", "comp")) == ["Cora", "Beta", "Acme"]


def test_non_usd_or_broken_pay_counts_as_unknown():
    eur = Pay(500_000, 600_000, currency="EUR").to_dict()
    rows = [row("Acme", pay=eur), row("Beta", pay={"min": "?"}), row("Zeta", pay=usd(60_000))]
    assert order(rows, prefs("comp")) == ["Zeta", "Acme", "Beta"]


def test_comp_beats_effort():
    rows = [
        row("Acme", pay=usd(100_000), materials="Resume", source="greenhouse"),
        row("Zeta", pay=usd(200_000), materials="Resume, Cover Letter", source="workday"),
    ]
    assert order(rows, prefs("comp", "effort")) == ["Zeta", "Acme"]
    assert order(rows, prefs("effort", "comp")) == ["Acme", "Zeta"]


def test_custom_rank_order():
    rows = [
        row("Acme", category="FDE", materials="Resume, Cover Letter, Transcript"),
        row("Beta", category="ML Engineer", materials="Resume"),
        row("Cora", category="FDE", materials="Resume"),
    ]
    assert order(rows, prefs("fde", "effort")) == ["Cora", "Acme", "Beta"]
    assert order(rows, prefs("effort", "fde")) == ["Cora", "Beta", "Acme"]
    assert order(rows, prefs()) == ["Acme", "Beta", "Cora"]  # no keys: company, title, id


def test_a_better_variant_location_lifts_a_row():
    acme = row("Acme", locations=["Boston, MA"])
    beta = row("Beta", locations=["Boston, MA"])
    assert order([beta, acme], prefs("location")) == ["Acme", "Beta"]
    beta["variants"] = [
        {"title": "AI Engineer", "url": "https://x/2", "location": "Portsmouth, NH"}
    ]
    assert order([acme, beta], prefs("location")) == ["Beta", "Acme"]


def test_structured_workplace_and_countries_feed_the_location_key():
    onsite = row("Acme", locations=["Austin, TX"])
    remote = row("Zeta", locations=["Austin, TX"], workplace="remote", countries=["US"])
    assert order([onsite, remote], prefs("location")) == ["Zeta", "Acme"]


def test_default_prefs_reproduce_the_job_db_list_order(tmp_path):
    jobs = [
        Job("Zeta", "ML Engineer", "https://z/1", category="ML Engineer"),
        Job("acme", "Forward Deployed Engineer", "https://a/1", category="FDE"),
        Job("Beta", "AI Engineer", "https://b/1", category="AI Engineer"),
        Job("Acme", "Applied AI Engineer", "https://a/2", category="Applied AI/ML"),
        Job("Beta", "Forward Deployed Engineer", "https://b/2", category="FDE"),
        Job("Cora", "Data Scientist", "https://c/1", category="Something new"),
        Job("Acme", "AI Engineer", "https://a/3", category="AI Engineer"),
    ]
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(jobs, "2026-11-15")
        rows = db.list()
    shuffled = rows[:]
    random.Random(7).shuffle(shuffled)
    assert [r["id"] for r in rank_rows(shuffled, Prefs())] == [r["id"] for r in rows]
    assert rows[0]["category"] == "FDE" and rows[-1]["category"] == "Something new"


def test_v1_rows_missing_new_keys_still_rank():
    old = {"title": "AI Engineer", "company": "Acme", "category": "FDE", "materials": "Resume"}
    bare = {"title": "ML Engineer", "company": "Beta"}
    ranked = rank_rows([bare, old], prefs("location", "fde", "comp", "effort"))
    assert [r["company"] for r in ranked] == ["Acme", "Beta"]


def test_max_per_company_keeps_the_best_ranked():
    rows = [
        row("Acme", "AI Engineer", id=1, category="Similar"),
        row("ACME", "ML Engineer", id=2, category="FDE"),
        row("acme", "Applied AI Engineer", id=3, category="ML Engineer"),
        row("Zeta", "AI Engineer", id=4, category="Similar"),
    ]
    p = prefs("fde")
    assert [r["id"] for r in rank_rows(rows, p, max_per_company=2)] == [2, 3, 4]
    assert [r["id"] for r in rank_rows(rows, p, max_per_company=1)] == [2, 4]
    assert [r["id"] for r in rank_rows(rows, p)] == [2, 3, 1, 4]


def test_similar_to_points_at_the_earlier_better_row():
    rows = [
        row("Acme", "Research Engineer, Post-Training Model Evaluations", id=7),
        row("Acme", "ML Engineer, Platform", id=3),
        row("ACME", "Research Engineer, Production Model Post-Training", id=2),
        row("Acme", "ML Engineer, Ads", id=9),  # same base role, different team
        row("Zeta", "Research Engineer, Production Model Post-Training", id=5),  # other company
        row("acme", "Research Engineer, Post-Training Model Evaluations", id=4),
    ]
    assert similar_to(rows) == {2: 7, 4: 7}
    assert len(rows) == 6  # marks only; nothing is hidden or dropped


def test_similar_to_follows_the_given_order():
    a = row("Acme", "Applied Scientist I, Buyer Risk Prevention (BRP)", id=1)
    b = row("Acme", "Applied Scientist II, Buyer Risk Prevention (BRP)", id=2)
    assert similar_to([a, b]) == {2: 1}
    assert similar_to([b, a]) == {1: 2}
    assert similar_to([{"title": "AI Engineer", "company": "Acme"}] * 2) == {}  # no ids


def scanned() -> Job:
    pay = Pay(150_000, 180_000, basis="structured")
    return Job(
        "Acme  AI",
        "Forward Deployed  Engineer",
        " https://acme/1 ",
        location="Portsmouth, NH",
        extra_locations=["Remote"],
        source="workday",
        job_id="R1",
        materials=["Resume", "Cover Letter"],
        category="FDE",
        level="entry",
        workplace="hybrid",
        countries=["US"],
        pays=[pay],
        pay=pay,
        clearance="none",
        variants=[{"title": "FDE II", "url": "https://acme/2", "location": "Boston, MA"}],
    )


def test_record_turns_a_job_into_a_row_dict():
    rec = record(scanned())
    assert "id" not in rec
    assert rec["title"] == "Forward Deployed  Engineer"
    assert rec["company"] == "Acme  AI"
    assert rec["company_key"] == "acme ai"
    assert rec["title_key"] == "forward deployed engineer"
    assert rec["url"] == "https://acme/1"
    assert rec["category"] == "FDE"
    assert rec["level"] == "entry"
    assert rec["materials"] == "Resume, Cover Letter"
    assert rec["locations"] == ["Portsmouth, NH", "Remote"]
    assert rec["source"] == "workday"
    assert rec["workplace"] == "hybrid"
    assert rec["countries"] == ["US"]
    assert rec["pay"] == Pay(150_000, 180_000, basis="structured").to_dict()
    assert rec["clearance"] == "none"
    assert rec["variants"] == [
        {"title": "FDE II", "url": "https://acme/2", "location": "Boston, MA"}
    ]
    bare = record(Job("Acme", "AI Engineer", "https://acme/3"))
    assert bare["materials"] == "Resume"  # what JobDB.add stores for no materials
    assert bare["locations"] == [] and bare["pay"] is None and bare["variants"] == []


def test_record_ranks_like_the_stored_row(tmp_path):
    job = scanned()
    job.workplace = ""  # keep to fields every schema version stores
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([job], "2026-11-15")
        (stored,) = db.list()
    for p in (Prefs(), prefs("location", "fde", "effort")):
        assert sort_key(record(job), p)[:-1] == sort_key(stored, p)[:-1]


@pytest.mark.parametrize(
    "fields,where",
    [
        ({"locations": ["Portsmouth, NH"]}, "Portsmouth, NH (A)"),
        ({"locations": ["Remote"]}, "remote"),
        ({"locations": ["Austin, TX"], "workplace": "remote", "countries": ["US"]}, "remote (TX)"),
        ({"locations": []}, "unknown"),
        ({"locations": ["Tokyo, JPN"]}, "other"),
        (
            {"locations": ["Boston, MA"], "variants": [{"location": "Portsmouth, NH"}]},
            "Portsmouth, NH (A)",
        ),
    ],
)
def test_summary_where(fields, where):
    assert summary(row("Acme", **fields), prefs("location"))["where"] == where


def test_summary_pay_and_effort():
    rec = row("Acme", pay=usd(149_600, 200_000), materials="Resume, Cover Letter", source="amazon")
    assert summary(rec, Prefs()) == {
        "where": "unknown", "pay": "$150K", "effort": 3, "title_fit": "", "size": "",
    }  # fmt: skip
    hourly = row("Acme", pay=Pay(50, 60, interval="hour").to_dict())
    assert summary(hourly, Prefs())["pay"] == "$104K"
    assert summary(row("Acme"), Prefs())["pay"] == ""
    assert summary({"title": "AI Engineer", "company": "Acme"}, Prefs()) == {
        "where": "unknown",
        "pay": "",
        "effort": 0,
        "title_fit": "",
        "size": "",
    }


def test_summary_names_the_employers_kind_of_company_in_short_and_blank_when_unknown():
    kinds = (("Acme", "large"), ("Beta", "midsize"), ("Cora", "growth"),
             ("Dune", "startup"), ("Echo", "small"), ("Fox", "public"))  # fmt: skip
    p = Prefs(employer_types=kinds)
    labels = [summary(row(c), p)["size"] for c in ("Acme", "Beta", "Cora", "Dune", "Echo", "Fox")]
    assert labels == ["Large", "Mid-size", "Scale-up", "Startup", "Small", "Public"]
    assert summary(row("acme"), p)["size"] == "Large"  # any case, as type_of matches
    assert summary(row("Gale"), p)["size"] == ""
    assert summary({"title": "AI Engineer"}, p)["size"] == ""  # no company at all


# Odd stored values (a JSON column holding the wrong shape) rank as best they can, never crash.


def test_odd_variant_entries_are_ignored():
    rec = row("Acme", locations=["Boston, MA"], variants=["Portsmouth, NH", None, 5])
    assert summary(rec, prefs("location"))["where"] == "Boston, MA (B)"
    as_dict = row("Acme", variants={"location": "Portsmouth, NH"})
    assert summary(as_dict, prefs("location"))["where"] == "unknown"
    assert rank_rows([rec, as_dict], prefs("location")) == [rec, as_dict]


def test_a_single_string_location_or_country_counts_as_one():
    rec = row("Acme", locations="Portsmouth, NH")
    assert summary(rec, prefs("location"))["where"] == "Portsmouth, NH (A)"
    remote = row("Acme", locations=["Remote"], countries="US")
    assert summary(remote, prefs("location", filter_countries=frozenset({"US"})))["where"] == (
        "remote (US)"
    )


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), float("-inf")])
def test_non_finite_pay_counts_as_unknown(bad):
    rows = [row("Acme", pay={"min": bad, "max": bad}), row("Zeta", pay=usd(60_000))]
    assert order(rows, prefs("comp")) == ["Zeta", "Acme"]
    assert summary(rows[0], Prefs())["pay"] == ""


def test_currency_code_case_does_not_matter():
    lower = Pay(150_000, 160_000, currency="usd").to_dict()
    rows = [row("Acme", pay=usd(100_000)), row("Zeta", pay=lower)]
    assert order(rows, prefs("comp")) == ["Zeta", "Acme"]


def test_hand_entered_materials_split_on_semicolons_and_lines():
    assert effort("Resume; Cover Letter", "greenhouse") == 2
    assert effort("Resume\nTranscript\nReferences (optional)", "greenhouse") == 1


def test_full_ties_fall_back_to_title_then_id():
    rows = [
        row("Acme", "ML Engineer", id=9),
        row("Acme", "AI Engineer", id=5),
        row("Acme", "ML Engineer", id=2),
        {"title": "ML Engineer", "company": "Acme", "category": "AI Engineer"},  # scanned, no id
    ]
    ranked = rank_rows(rows, prefs("location", "fde", "comp", "effort"))
    assert [r.get("id") for r in ranked] == [5, None, 2, 9]


def test_max_per_company_never_spends_a_slot_on_a_dropped_row():
    p = prefs("location", "fde", filter_countries=frozenset({"US"}))
    rows = [
        row("Acme", id=1, category="FDE", locations=["London, United Kingdom"]),  # dropped
        row("Acme", id=2, category="Similar", locations=["Austin, TX"]),
    ]
    assert [r["id"] for r in rank_rows(rows, p, max_per_company=1)] == [2]


def test_each_variant_is_judged_with_its_own_countries_and_workplace():
    p = prefs("location", remote_from=frozenset({"US"}))
    # The row's own "Remote" is not read as remote in the folded London posting's country.
    london = {
        "title": "AI Engineer",
        "url": "https://x/2",
        "location": "London, UK",
        "countries": ["GB"],
    }
    rec = row("Acme", locations=["Remote", "London, UK"], variants=[london])
    assert summary(rec, p)["where"] == "remote"
    assert sort_key(rec, p)[0] == 0
    # A folded US-remote posting is not read with the row's own single country.
    us_remote = {
        "title": "AI Engineer",
        "url": "https://x/3",
        "location": "Remote",
        "countries": ["US"],
    }
    rec = row("Acme", locations=["London, UK"], countries=["GB"], variants=[us_remote])
    assert summary(rec, p)["where"] == "remote (US)"
    # A variant's own structured workplace counts for that variant only.
    remote_tx = {
        "title": "AI Engineer",
        "url": "https://x/4",
        "location": "Austin, TX",
        "workplace": "remote",
    }
    rec = row("Acme", locations=["Tokyo, JPN"], variants=[remote_tx])
    assert summary(rec, p)["where"] == "remote (TX)"


def test_a_variants_extra_locations_are_judged_with_its_own_fields():
    p = prefs("location", remote_from=frozenset({"US"}))
    nyc = {
        "title": "AI Engineer",
        "url": "https://x/2",
        "location": "New York, NY",
        "extra_locations": ["Portsmouth, NH"],
        "countries": ["US"],
    }
    rec = row("Acme", locations=["Austin, TX", "New York, NY"], variants=[nyc])
    assert summary(rec, p)["where"] == "Portsmouth, NH (A)"
    # Judged with the variant's own country, not the row's.
    london = nyc | {"location": "London, UK", "extra_locations": ["Remote"], "countries": ["GB"]}
    rec = row("Acme", locations=["Austin, TX"], countries=["US"], variants=[london])
    assert summary(rec, p)["where"] == "other"


def test_a_variants_extra_locations_in_the_rows_locations_stay_with_the_variant():
    # db._merge adds a repost's own extra locations to the row's locations too.
    p = prefs("location", remote_from=frozenset({"US"}))
    london = {
        "title": "AI Engineer",
        "url": "https://x/2",
        "location": "London, UK",
        "extra_locations": ["Remote"],
        "countries": ["GB"],
    }
    rec = row(
        "Acme",
        locations=["Austin, TX", "London, UK", "Remote"],
        countries=["US"],
        variants=[london],
    )
    assert summary(rec, p)["where"] == "other"


# Required essays from a read application form: +1 each, at most +4 in all.


@pytest.mark.parametrize(("essays", "extra"), [(0, 0), (1, 1), (3, 3), (4, 4), (9, 4), (-2, 0)])
def test_effort_adds_one_per_required_essay_capped_at_four(essays, extra):
    assert effort("Resume", "ashby", essays) == extra
    assert effort("Resume, Cover Letter", "workday", essays) == 4 + extra


def test_record_carries_the_form_fields():
    job = Job("Acme", "AI Engineer", "u", source="ashby", form_read=True, essays=2)
    rec = record(job)
    assert (rec["form_read"], rec["essays"]) == (True, 2)


def test_essays_rank_and_show_in_summary():
    easy = row("Acme", id=1, essays=0)
    essays = row("Acme", id=2, essays=3, form_read=True)
    assert [r["id"] for r in rank_rows([essays, easy], prefs("effort"))] == [1, 2]
    assert summary(essays, Prefs())["effort"] == 3
    assert summary(row("Acme", essays="2"), Prefs())["effort"] == 2  # hand-typed text
    assert summary(row("Acme", essays="lots"), Prefs())["effort"] == 0


def test_a_manual_job_counts_as_a_form_nobody_has_seen():
    assert effort("Resume", "manual") == effort("Resume", "llm") == 1


def test_a_stored_job_with_an_unwanted_workplace_ranks_last_as_filtered():
    remote_only = prefs("location", workplace=frozenset({"remote"}))
    rows = [
        row("Onsite", locations=["Portsmouth, NH"], workplace="onsite"),
        row("Unknown", locations=["Austin, TX"]),
        row("Remote", locations=["Remote - US"]),
    ]
    assert order(rows, remote_only) == ["Remote", "Unknown", "Onsite"]
    assert summary(rows[0], remote_only)["where"] == "onsite, not remote"


def test_more_listed_benefits_rank_first():
    rows = [row("Acme", benefits=1), row("Beta", benefits=3), row("Cora", benefits=2)]
    assert order(rows, prefs("benefits")) == ["Beta", "Cora", "Acme"]


def test_a_job_with_no_benefits_signal_ranks_neutral_not_last():
    rows = [row("Acme", benefits=0), row("Beta", benefits=1), row("Cora", benefits=3)]
    assert order(rows, prefs("benefits")) == ["Cora", "Acme", "Beta"]
    old = row("Dora")  # a row from before benefits were stored: no benefits key
    assert order([old, row("Beta", benefits=1)], prefs("benefits")) == ["Dora", "Beta"]


def test_a_job_with_no_benefits_signal_ties_with_the_two_point_postings():
    # Midway between the scores a posting can earn (1 to 3) is 2, so the next rank key decides.
    rows = [
        row("Acme", benefits=2, category="ML Engineer"),
        row("Beta", benefits=0, category="FDE"),
    ]
    assert order(rows, prefs("benefits", "fde")) == ["Beta", "Acme"]
    rows = [
        row("Acme", benefits=2, category="FDE"),
        row("Beta", benefits=0, category="ML Engineer"),
    ]
    assert order(rows, prefs("benefits", "fde")) == ["Acme", "Beta"]


@pytest.mark.parametrize("odd", ["lots", None, -2, 9, True])
def test_odd_stored_benefits_count_as_no_signal_or_the_cap(odd):
    rows = [row("Acme", benefits=odd), row("Beta", benefits=3)]
    assert order(rows, prefs("benefits"))[0] == ("Acme" if odd == 9 else "Beta")


def test_benefits_ranks_after_the_keys_before_it():
    rows = [
        row("Acme", benefits=3, category="ML Engineer"),
        row("Beta", benefits=0, category="FDE"),
    ]
    assert order(rows, prefs("fde", "benefits")) == ["Beta", "Acme"]
    assert order(rows, prefs("benefits", "fde")) == ["Acme", "Beta"]


def test_record_carries_the_benefits_score():
    assert record(Job("Acme", "AI Engineer", "u", benefits=2))["benefits"] == 2
    assert record(Job("Acme", "AI Engineer", "u"))["benefits"] == 0


def test_a_better_culture_ranks_first_and_no_signal_ranks_as_ordinary():
    rows = [
        row("Acme", culture=1),
        row("Beta", culture=0),
        row("Cora", culture=3),
        row("Dora", culture=2),
        row("Eve"),  # a row from before culture was stored: no culture key
    ]
    assert order(rows, prefs("culture")) == ["Cora", "Beta", "Dora", "Eve", "Acme"]


@pytest.mark.parametrize("odd", ["lots", None, -2, 9, True, 2.5])
def test_odd_stored_culture_counts_as_no_signal(odd):
    rows = [row("Acme", culture=1), row("Beta", culture=odd), row("Cora", culture=3)]
    assert order(rows, prefs("culture")) == ["Cora", "Beta", "Acme"]


def test_culture_ranks_after_the_keys_before_it():
    rows = [
        row("Acme", culture=3, category="ML Engineer"),
        row("Beta", culture=1, category="FDE"),
    ]
    assert order(rows, prefs("fde", "culture")) == ["Beta", "Acme"]
    assert order(rows, prefs("culture", "fde")) == ["Acme", "Beta"]


def test_record_carries_the_culture_score():
    assert record(Job("Acme", "AI Engineer", "u", culture=3))["culture"] == 3
    assert record(Job("Acme", "AI Engineer", "u"))["culture"] == 0


# --- title: how well the job title fits the survey's job titles, in the person's order ---

TITLES = ("Machine Learning Engineer", "AI Engineer", "Research Scientist")


def test_jobs_matching_a_higher_priority_title_rank_first_and_unmatched_last():
    rows = [
        row("Acme", "Senior Research Scientist", category=""),
        row("Beta", "Data Analyst", category=""),
        row("Cora", "AI Engineer, Agents", category=""),
        row("Dora", "Engineer, Machine Learning", category=""),  # any word order
    ]
    assert order(rows, prefs("title", titles=TITLES)) == ["Dora", "Cora", "Acme", "Beta"]


def test_the_title_the_ai_classified_the_job_as_counts_as_its_fit():
    # The classifier names the survey title a posting fits, even when the words differ.
    rows = [
        row("Acme", "Member of Technical Staff", category="Research Scientist"),
        row("Beta", "Applied ML Developer", category="machine learning engineer"),
        row("Cora", "Platform Engineer", category="Similar"),
    ]
    assert order(rows, prefs("title", titles=TITLES)) == ["Beta", "Acme", "Cora"]


def test_the_best_of_the_classified_title_and_the_posting_title_counts():
    rows = [
        row("Acme", "AI Engineer", category="Research Scientist"),
        row("Beta", "Research Scientist", category="Research Scientist"),
    ]
    assert order(rows, prefs("title", titles=TITLES)) == ["Acme", "Beta"]


def test_without_titles_the_title_key_leaves_the_order_to_the_next_key():
    rows = [row("Beta", "Data Analyst", pay=usd(90_000)), row("Acme", pay=usd(150_000))]
    assert order(rows, prefs("title", "comp")) == ["Acme", "Beta"]


def test_title_fit_then_the_next_key_breaks_ties():
    rows = [
        row("Acme", "AI Engineer", pay=usd(120_000)),
        row("Beta", "ML Engineer", pay=usd(200_000), category=""),
        row("Cora", "AI Engineer", pay=usd(180_000)),
    ]
    assert order(rows, prefs("title", "comp", titles=("AI Engineer",))) == ["Cora", "Acme", "Beta"]


def test_summary_names_the_title_a_job_fits():
    p = prefs("title", titles=TITLES)
    assert summary(row("Acme", "Staff AI Engineer", category=""), p)["title_fit"] == "AI Engineer"
    assert summary(row("Beta", "Data Analyst", category=""), p)["title_fit"] == ""


def test_more_growth_signals_rank_first():
    rows = [row("Acme", growth=1), row("Beta", growth=4), row("Cora", growth=3)]
    assert order(rows, prefs("growth")) == ["Beta", "Cora", "Acme"]


def test_a_job_with_no_growth_signal_ranks_neutral_not_last():
    rows = [row("Acme", growth=0), row("Beta", growth=2), row("Cora", growth=3)]
    assert order(rows, prefs("growth")) == ["Cora", "Acme", "Beta"]
    old = row("Dora")  # a row from before growth was stored: no growth key
    assert order([old, row("Beta", growth=1)], prefs("growth")) == ["Dora", "Beta"]
    assert order([old, row("Cora", growth=3)], prefs("growth")) == ["Cora", "Dora"]


@pytest.mark.parametrize("odd", ["lots", None, -2, 9, True])
def test_odd_stored_growth_counts_as_no_signal_or_the_cap(odd):
    rows = [row("Acme", growth=odd), row("Beta", growth=4)]
    assert order(rows, prefs("growth"))[0] == ("Acme" if odd == 9 else "Beta")


def test_growth_ranks_after_the_keys_before_it():
    rows = [
        row("Acme", growth=4, benefits=1),
        row("Beta", growth=1, benefits=3),
    ]
    assert order(rows, prefs("benefits", "growth")) == ["Beta", "Acme"]
    assert order(rows, prefs("growth", "benefits")) == ["Acme", "Beta"]


def test_record_carries_the_growth_score():
    assert record(Job("Acme", "AI Engineer", "u", growth=2))["growth"] == 2
    assert record(Job("Acme", "AI Engineer", "u"))["growth"] == 0


def test_a_better_mission_fit_ranks_first():
    rows = [row("Acme", mission=2), row("Beta", mission=5), row("Cora", mission=4)]
    assert order(rows, prefs("mission")) == ["Beta", "Cora", "Acme"]


def test_a_job_with_no_mission_signal_ranks_neutral_not_last():
    rows = [row("Acme", mission=0), row("Beta", mission=2), row("Cora", mission=4)]
    assert order(rows, prefs("mission")) == ["Cora", "Acme", "Beta"]
    even = [row("Dora"), row("Acme", mission=3)]  # no mission key at all: an older row
    assert order(even, prefs("mission")) == ["Acme", "Dora"]  # a tie: company order
    assert order([row("Dora"), row("Beta", mission=2)], prefs("mission")) == ["Dora", "Beta"]


@pytest.mark.parametrize("odd", ["lots", None, -2, 9, True])
def test_odd_stored_mission_counts_as_no_signal_or_the_cap(odd):
    rows = [row("Acme", mission=odd), row("Beta", mission=4)]
    assert order(rows, prefs("mission"))[0] == ("Acme" if odd == 9 else "Beta")


def test_mission_ranks_after_the_keys_before_it():
    rows = [row("Acme", mission=5, category="ML Engineer"), row("Beta", mission=1, category="FDE")]
    assert order(rows, prefs("fde", "mission")) == ["Beta", "Acme"]
    assert order(rows, prefs("mission", "fde")) == ["Acme", "Beta"]


def test_record_carries_the_mission_score():
    assert record(Job("Acme", "AI Engineer", "u", mission=4))["mission"] == 4
    assert record(Job("Acme", "AI Engineer", "u"))["mission"] == 0


def test_jobs_leaning_toward_balance_rank_first():
    rows = [row("Acme", balance=1), row("Beta", balance=3), row("Cora", balance=-2)]
    assert order(rows, prefs("balance")) == ["Beta", "Acme", "Cora"]


def test_a_job_with_no_balance_signal_ranks_neutral_not_last():
    rows = [row("Acme", balance=-1), row("Beta", balance=0), row("Cora", balance=1)]
    assert order(rows, prefs("balance")) == ["Cora", "Beta", "Acme"]
    old = row("Dora")  # a row from before balance was stored: no balance key
    assert order([row("Acme", balance=-1), old], prefs("balance")) == ["Dora", "Acme"]


@pytest.mark.parametrize("odd", ["lots", None, True, 2.5])
def test_odd_stored_balance_counts_as_no_signal(odd):
    rows = [row("Acme", balance=odd), row("Beta", balance=1), row("Cora", balance=-1)]
    assert order(rows, prefs("balance")) == ["Beta", "Acme", "Cora"]


def test_stored_balance_past_the_limits_reads_as_the_limit():
    top = [row("Zeta", balance=9), row("Beta", balance=balance.MAX_SCORE)]
    assert order(top, prefs("balance")) == ["Beta", "Zeta"]  # level, so by company
    bottom = [row("Acme", balance=-9), row("Beta", balance=balance.MIN_SCORE)]
    assert order(bottom, prefs("balance")) == ["Acme", "Beta"]


def test_balance_ranks_after_the_keys_before_it():
    rows = [
        row("Acme", balance=3, category="ML Engineer"),
        row("Beta", balance=-1, category="FDE"),
    ]
    assert order(rows, prefs("fde", "balance")) == ["Beta", "Acme"]
    assert order(rows, prefs("balance", "fde")) == ["Acme", "Beta"]


def test_record_carries_the_balance_score():
    assert record(Job("Acme", "AI Engineer", "u", balance=-2))["balance"] == -2
    assert record(Job("Acme", "AI Engineer", "u"))["balance"] == 0


def test_stable_jobs_rank_first_and_temporary_ones_last():
    rows = [row("Acme", stability=-1), row("Beta", stability=1), row("Cora", stability=0)]
    assert order(rows, prefs("stability")) == ["Beta", "Cora", "Acme"]


def test_a_job_with_no_stability_signal_ranks_neutral_not_last():
    old = row("Dora")  # a row from before stability was stored: no stability key
    rows = [old, row("Beta", stability=1), row("Acme", stability=-1)]
    assert order(rows, prefs("stability")) == ["Beta", "Dora", "Acme"]


@pytest.mark.parametrize("odd", ["lots", None, True, 5, -9])
def test_odd_stored_stability_reads_as_no_signal_or_its_sign(odd):
    rows = [row("Acme", stability=odd), row("Beta", stability=0), row("Cora", stability=1)]
    got = order(rows, prefs("stability"))
    if odd == 5:
        assert got[0] in {"Acme", "Cora"} and got[2] == "Beta"
    elif odd == -9:
        assert got == ["Cora", "Beta", "Acme"]
    else:
        assert got == ["Cora", "Acme", "Beta"]  # no signal: ties with Beta, company order


def test_stability_ranks_after_the_keys_before_it():
    rows = [
        row("Acme", stability=1, category="ML Engineer"),
        row("Beta", stability=-1, category="FDE"),
    ]
    assert order(rows, prefs("fde", "stability")) == ["Beta", "Acme"]
    assert order(rows, prefs("stability", "fde")) == ["Acme", "Beta"]


def test_record_carries_the_stability_signal():
    assert record(Job("Acme", "AI Engineer", "u", stability=-1))["stability"] == -1
    assert record(Job("Acme", "AI Engineer", "u"))["stability"] == 0


# --- size: the kind of company, in the order the survey's company types put them ---

KINDS = ("startup", "midsize", "large")  # the person's company types, most wanted first
EMPLOYERS = (("Acme", "large"), ("Beta", "startup"), ("Cora", "midsize"))


def test_jobs_at_a_more_wanted_kind_of_company_rank_first():
    rows = [row("Acme", id=1), row("Beta", id=2), row("Cora", id=3)]
    p = prefs("size", company_types=KINDS, employer_types=EMPLOYERS)
    assert order(rows, p) == ["Beta", "Cora", "Acme"]


def test_a_company_of_unknown_kind_ranks_in_the_middle_and_a_kind_switched_off_last():
    employers = (*EMPLOYERS, ("Dora", "public"))  # public isn't among the kinds wanted
    rows = [row("Acme"), row("Beta"), row("Dora"), row("Eve")]  # Eve: no kind on file
    p = prefs("size", company_types=KINDS, employer_types=employers)
    assert order(rows, p) == ["Beta", "Eve", "Acme", "Dora"]


def test_the_company_name_matches_in_any_case_and_spacing():
    rows = [row("ACME  Corp"), row("beta")]
    employers = (("Acme Corp", "startup"), ("Beta", "large"))
    p = prefs("size", company_types=KINDS, employer_types=employers)
    assert order(rows, p) == ["ACME  Corp", "beta"]


def test_without_company_types_the_size_key_leaves_the_order_to_the_next_key():
    rows = [row("Beta", pay=usd(90_000)), row("Acme", pay=usd(150_000))]
    assert order(rows, prefs("size", "comp", employer_types=EMPLOYERS)) == ["Acme", "Beta"]


# --- in_your_order: the order the person dragged jobs into (position, 1 first; 0 = unplaced) ---


def test_in_your_order_puts_unplaced_in_rank_order_then_placed_by_position():
    from job_pipeline.rank import in_your_order

    ranked = [
        {"id": 10, "position": 2},
        {"id": 20, "position": 0},
        {"id": 30, "position": 1},
        {"id": 40, "position": -1},
        {"id": 50},  # missing position reads as unplaced
    ]
    assert [r["id"] for r in in_your_order(ranked)] == [20, 40, 50, 30, 10]


def test_in_your_order_with_no_placed_jobs_stays_in_rank_order():
    from job_pipeline.rank import in_your_order

    ranked = [{"id": 5, "position": 0}, {"id": 3, "position": 0}, {"id": 9, "position": 0}]
    assert in_your_order(ranked) == ranked
    assert in_your_order(ranked) is not ranked


def test_fde_key_ranks_survey_titles_in_their_order_ahead_of_similar():
    rows = [
        row("Sim", category="Similar"),
        row("Ops", category="Operations Analyst"),
        row("Fin", category="financial analyst"),  # any case
        row("Odd", category="Something new"),
        row("Fde", category="FDE"),
    ]
    p = prefs("fde", titles=("Financial Analyst", "Operations Analyst"))
    assert order(rows, p) == ["Fin", "Ops", "Fde", "Sim", "Odd"]


def test_fde_key_keeps_the_ai_categories_order_without_survey_titles():
    rows = [
        row("Sim", category="Similar"),
        row("Ml", category="ML Engineer"),
        row("Fin", category="Financial Analyst"),
        row("Fde", category="FDE"),
    ]
    assert order(rows, prefs("fde")) == ["Fde", "Ml", "Sim", "Fin"]


def test_level_fit_never_overrides_the_users_rank_order():
    p = prefs("title", "location", titles=("Electrician",), experience_level="senior")
    local = row("Acme", title="Electrician", locations=["Portsmouth, NH"], id=1)
    far = row("Acme", title="Electrician", locations=["Austin, TX"], level="senior", id=2)
    assert [r["id"] for r in rank_rows([far, local], p)] == [1, 2]
    tied = row("Acme", title="Electrician", locations=["Portsmouth, NH"], level="senior", id=3)
    assert [r["id"] for r in rank_rows([local, tied], p)] == [3, 1]

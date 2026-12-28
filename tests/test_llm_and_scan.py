import json
import re

import pytest

from job_pipeline import http, link_check, llm, match, rank, scan
from job_pipeline.comp import Pay
from job_pipeline.company_book import CompanyBook
from job_pipeline.http import FetchError, html_to_text
from job_pipeline.models import Company, Job
from job_pipeline.prefs import Prefs, parse_prefs
from job_pipeline.sources import Source


class FakeBackend:
    """Stands in for a CLI: answers classify/enrich prompts with canned JSON."""

    def __init__(self, verdicts, enrich=None):
        self.verdicts, self.enrich_reply, self.prompts = verdicts, enrich or [], []

    def run(self, prompt, web=False, task=None):
        self.prompts.append(prompt)
        if "extract" in prompt.lower():
            return "```json\n" + json.dumps(self.enrich_reply) + "\n```"
        return "Here you go:\n" + json.dumps(self.verdicts)


def test_extract_json_tolerates_prose_and_fences():
    assert llm.extract_json('Sure! ```json\n[{"a": 1}]\n``` done') == [{"a": 1}]
    assert llm.extract_json('result: {"x": [1, 2]} trailing') == {"x": [1, 2]}
    code = {"answer": 'Run:\n```json\n{"a": 1}\n```\nor ```{}``` inline.'}  # fences in a value
    for reply in ("%s", "\n%s\n", "```json\n%s\n```", "Sure! ```\n%s\n``` done"):
        assert llm.extract_json(reply % json.dumps(code)) == code
    with pytest.raises(llm.LLMError):
        llm.extract_json("no json here")


@pytest.mark.parametrize(
    "reply",
    [
        "From the careers site [1], these are open: %s",
        "[1] Acme's careers page lists: %s",
        "Per the board [[2]](https://acme.example/jobs) [1, 3]: %s",
        "From [Acme careers](https://acme.example/jobs), these are open: %s",
        "[Acme careers](https://acme.example/jobs) lists: %s",
        "From [2026](https://acme.example/a[1]) and [](https://acme.example): %s",
        "[Note: see [1] and [the board]] %s",
        "From [Acme](https://acme.example) [1]:\n```json\n%s\n```",
        "[Acme](https://acme.example) lists:\n```json\n%s\n```\nSource: [1]",
        "%s\n\nSources: [1] [Acme](https://acme.example)",
        "```json\n%s\n```\n[1]: https://acme.example",
    ],
)
@pytest.mark.parametrize(
    "answer",
    [[{"title": "AI Engineer", "note": "see [1] or [a](b)"}], {"a": [1]}, ["AI Engineer"], []],
)
def test_extract_json_skips_citations_and_links(reply, answer):
    assert llm.extract_json(reply % json.dumps(answer)) == answer


def test_extract_json_reads_a_fence_inside_a_string_after_prose():
    code = {"answer": 'Run:\n```json\n{"a": 1}\n```'}
    assert llm.extract_json("Per Acme [1]: " + json.dumps(code)) == code


@pytest.mark.parametrize(
    "reply", ["[1]", " [1, 2]\n", "```json\n[1, 2]\n```", "Sure:\n```\n[1]\n```"]
)
def test_extract_json_keeps_a_list_of_numbers_that_is_the_whole_answer(reply):
    assert llm.extract_json(reply) in ([1], [1, 2])


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "No openings were found [1].",
        "See [Acme careers](https://acme.example/jobs).",
        # cut off or malformed: a part of the answer must not pass for all of it
        '[{"id": 0}, {"id": 1',
        'Here [1]: [{"id": 0}, {"id": 1',
        'Here: [{"id": 0, "tags": ["a"]}, {id: 1}]',
        'Here: {"jobs": [{"id": 0}], "more',
    ],
)
def test_extract_json_raises_without_a_whole_answer(reply):
    with pytest.raises(llm.LLMError):
        llm.extract_json(reply)


def test_classify_keeps_matching_early_career_roles():
    jobs = [
        Job("A", "Forward Deployed Engineer", "u1"),
        Job("A", "ML Engineer", "u2"),
        Job("A", "Recruiter, AI", "u3"),
    ]
    backend = FakeBackend(
        [
            {"id": 0, "match": True, "level": "entry", "category": "FDE", "reason": "fde"},
            {
                "id": 1,
                "match": True,
                "level": "senior",
                "category": "ML Engineer",
                "reason": "5+ yrs",
            },
            {
                "id": 2,
                "match": False,
                "level": "mid",
                "category": "Similar",
                "reason": "recruiting",
            },
        ]
    )
    kept = llm.classify(jobs, backend)
    assert [j.title for j in kept] == ["Forward Deployed Engineer"]
    assert kept[0].category == "FDE"


def test_html_to_text_handles_escaped_html():
    assert (
        html_to_text("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;&lt;li&gt;Python&lt;/li&gt;")
        == "Hello & welcome\nPython"
    )


def test_html_to_text_separates_table_cells_and_keeps_a_row_on_one_line():
    table = "<tr><th>Role</th><th>City</th></tr><tr><td>Welder</td><td>Springfield</td></tr>"
    assert html_to_text(f"<table>{table}</table>") == "Role City\nWelder Springfield"


@pytest.mark.parametrize(
    "text",
    [
        "We build tools for R&D",
        "Tools for R&D.",
        "Active Secret clearance required, and experience with P&L",
    ],
)
def test_html_to_text_keeps_an_ampersand_after_the_last_tag(text):
    assert html_to_text(text) == text
    assert html_to_text(f"<p>About us</p>{text}") == f"About us\n{text}"


@pytest.mark.parametrize(
    ("html", "text"),
    [
        (
            "earn <a lot of money. Secret clearance required",
            "earn <a lot of money. Secret clearance required",
        ),
        (
            "<p>earn <a lot of money. Secret clearance required</p><p>Apply</p>",
            "earn <a lot of money. Secret clearance required\nApply",
        ),
        ("earn &lt;a lot of R&amp;D money", "earn <a lot of R&D money"),
        ('<a href="/jobs>Apply</a> Secret required', '<a href="/jobs>Apply Secret required'),
        ("under </b pressure", "under </b pressure"),
        ("<5 years & up", "<5 years & up"),
    ],
)
def test_html_to_text_keeps_the_text_after_a_stray_less_than_sign(html, text):
    assert html_to_text(html) == text


@pytest.mark.parametrize(
    "tag",
    [
        '<b title="a <i>b</i> > c">',
        "<b title='a < b'>",
        '<b title = "it\'s <b">',
        "<b title=it's>",
        "<b\nhidden\n>",
        "<!-- a <b > c -->",
        "<script>if (a <b && c) d();</script>",
    ],
)
def test_html_to_text_still_drops_whole_tags(tag):
    assert html_to_text(f"Weld {tag}steel") == "Weld steel"


def fake_registry(jobs):
    def fetch(params, queries):
        return [
            Job("", t, f"https://x/{i}", location=loc, description=d)
            for i, (t, loc, d) in enumerate(jobs)
        ]

    return {"fake": Source("fake", fetch, ("board",))}


def test_scan_company_rule_mode_filters_collapses_and_orders(monkeypatch):
    monkeypatch.setattr(
        scan,
        "registry",
        lambda: fake_registry(
            [
                ("Machine Learning Engineer", "Boston", "Send a cover letter."),
                ("Machine Learning Engineer", "NYC", ""),
                ("Senior Machine Learning Engineer", "Boston", ""),
                ("Forward Deployed Engineer", "SF", ""),
                ("Office Manager", "SF", ""),
            ]
        ),
    )
    res = scan.scan_company(Company("Acme", source="fake", params={"board": "acme"}), None)
    assert res.error == ""
    assert res.fetched == 5
    assert [j.title for j in res.matches] == [
        "Forward Deployed Engineer",
        "Machine Learning Engineer",
    ]
    mle = res.matches[1]
    assert mle.company == "Acme"
    assert mle.extra_locations == ["NYC"]
    assert mle.materials == ["Resume", "Cover Letter"]


def test_scan_company_with_llm_uses_verdicts_and_enrichment(monkeypatch):
    monkeypatch.setattr(
        scan,
        "registry",
        lambda: fake_registry(
            [
                ("AI Engineer", "Remote", "Build agents. Apply by 2027-02-01. 1+ years of Python."),
            ]
        ),
    )
    backend = FakeBackend(
        [{"id": 0, "match": True, "level": "entry", "category": "AI Engineer", "reason": "ok"}],
        enrich=[{"id": 0, "deadline": "2027-02-01", "materials": ["Resume", "References"]}],
    )
    res = scan.scan_company(Company("Acme", source="fake", params={"board": "a"}), backend)
    assert res.error == ""
    (j,) = res.matches
    assert j.deadline == "2027-02-01"
    assert j.materials == ["Resume", "References"]
    assert "1+ years" in backend.prompts[0]  # level evidence reaches the classifier


def test_scan_company_reports_config_errors(monkeypatch):
    monkeypatch.setattr(scan, "registry", lambda: fake_registry([]))
    res = scan.scan_company(Company("Acme", source="fake", params={}), None)
    assert "missing ['board']" in res.error
    res = scan.scan_company(Company("Acme", source="llm", params={"careers_url": "x"}), None)
    assert "needs an LLM" in res.error


def test_a_posting_whose_reply_is_not_json_keeps_the_companys_others(monkeypatch):
    postings = {"1": "Associate AI Engineer", "2": "Junior Machine Learning Engineer"}

    def reply(url, *args, **kwargs):
        pid = url.rsplit("/", 1)[-1]
        if pid == "1":
            return b"<html>Down for maintenance</html>"
        if pid == "2":
            return json.dumps({"jobAd": {"sections": {"job": {"text": "Build models"}}}}).encode()
        content = [{"id": i, "name": title} for i, title in postings.items()]
        return json.dumps({"totalFound": len(content), "content": content}).encode()

    monkeypatch.setattr(http, "_request", reply)

    res = scan.scan_company(
        Company("Acme", source="smartrecruiters", params={"company": "acme"}), backend=None
    )

    assert not res.error
    assert {j.title: j.description for j in res.matches} == {
        "Associate AI Engineer": "",
        "Junior Machine Learning Engineer": "Build models",
    }


class Stub:
    def __init__(self, name, reply=None, error=None, web=True):
        self.name, self.reply, self.error, self.supports_web = name, reply, error, web
        self.calls = 0

    def run(self, prompt, web=False, task=None):
        self.calls += 1
        if self.error:
            raise llm.LLMError(self.error)
        return self.reply


def test_chain_falls_back_in_order_and_skips_claude_when_earlier_succeed():
    copilot = Stub("copilot", error="copilot exited 1: quota")
    gemini = Stub("gemini", reply='[{"id": 0}]', web=False)
    claude = Stub("claude", reply='[{"id": 9}]')
    chain = llm.Chain([copilot, gemini, claude])
    assert chain.run("p") == '[{"id": 0}]'
    assert (copilot.calls, gemini.calls, claude.calls) == (1, 1, 0)
    assert chain.usage() == "copilot 1 calls (1 failed), gemini 1 calls, claude 0 calls"


def test_chain_rejects_non_json_answers_and_skips_non_browsing_backends_for_web():
    copilot = Stub("copilot", reply="Sorry, I can't help with that.")
    gemini = Stub("gemini", reply="[]", web=False)
    claude = Stub("claude", reply="[]")
    chain = llm.Chain([copilot, gemini, claude])
    assert chain.run("p", web=True) == "[]"
    assert (copilot.calls, gemini.calls, claude.calls) == (1, 0, 1)


def test_chain_drops_missing_cli_for_the_rest_of_the_run():
    missing = Stub("copilot", error="'copilot' CLI not found on PATH")
    gemini = Stub("gemini", reply="[]", web=False)
    chain = llm.Chain([missing, gemini])
    chain.run("a")
    chain.run("b")
    assert missing.calls == 1


def test_chain_parse_reads_order_and_models():
    chain = llm.Chain.parse("copilot,gemini:gemini-4-hydrogen-high,claude", model="auto")
    assert [(b.name, b.model) for b in chain.backends] == [
        ("copilot", "auto"),
        ("gemini", "gemini-4-hydrogen-high"),
        ("claude", None),
    ]
    with pytest.raises(llm.LLMError, match="unknown LLM"):
        llm.Chain.parse("gpt")


# --- prefs: location filters, near-duplicates, details, clearance and rank order ---

ACME = Company("Acme", source="fake", params={"board": "acme"})
NEAR_HOME = {"commute": {"A": ["Portsmouth, NH"]}, "rank": ["location", "fde"]}
US_ONLY = {"filters": {"countries": ["US"]}}


def posting(title, location="", description="", **kw):
    return dict(title=title, location=location, description=description, **kw)


def fake_source(postings, describe=None, details=None, materials=None, calls=None):
    """A registry with one "fake" source listing postings (dicts from posting())."""

    def fetch(params, queries):
        jobs = []
        for i, p in enumerate(postings):
            extra = {k: v for k, v in p.items() if k != "title"}
            jobs.append(Job("", p["title"], f"https://x/{i}", source="fake", **extra))
        return jobs

    def counted(name, fn):
        if fn is None:
            return None

        def wrapper(job, params):
            if calls is not None:
                calls.setdefault(name, []).append(job.title)
            return fn(job, params)

        return wrapper

    src = Source(
        "fake",
        fetch,
        ("board",),
        describe=counted("describe", describe),
        materials=counted("materials", materials),
        details=counted("details", details),
    )
    return lambda: {"fake": src}


def titles(jobs):
    return [j.title for j in jobs]


def test_no_prefs_keeps_every_job_in_todays_order(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Toronto, ON"),
        posting("AI Engineer", "Remote - UK"),
        posting("Forward Deployed Engineer", "Boston, MA", "Active TS/SCI clearance required."),
        posting("Applied AI Engineer", "Austin, TX"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    for prefs in (None, Prefs(), parse_prefs(None)):
        res = scan.scan_company(ACME, None, prefs=prefs)
        assert res.error == ""
        assert res.filtered == []
        assert titles(res.matches) == [
            "Forward Deployed Engineer",
            "Applied AI Engineer",
            "AI Engineer",
            "Machine Learning Engineer",
        ]
        assert res.matches[0].clearance == "active"


def test_location_filter_drops_with_reason_before_collapse(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Toronto, ON"),
        posting("Machine Learning Engineer", "Boston, MA"),
        posting("AI Engineer", "Remote - UK"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(US_ONLY))
    (mle,) = res.matches
    assert (mle.location, mle.url, mle.extra_locations) == ("Boston, MA", "https://x/1", [])
    assert [(j.location, why) for j, why in res.filtered] == [
        ("Toronto, ON", "no location in US"),
        ("Remote - UK", "no location in US"),
    ]
    assert all(j not in res.candidates for j, _ in res.filtered)


def workday_like(place, countries):
    def describe(job, params):
        job.location, job.countries = place, countries
        return "Build ML systems."

    return describe


def test_n_locations_resolved_abroad_by_describe_is_filtered_after_describe(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        scan,
        "registry",
        fake_source(
            [posting("Machine Learning Engineer", "2 Locations")],
            describe=workday_like("Bangalore, India", ["IN"]),
            calls=calls,
        ),
    )
    res = scan.scan_company(ACME, None, prefs=parse_prefs(US_ONLY))
    assert calls["describe"] == ["Machine Learning Engineer"]  # pass 1 kept it
    assert res.matches == [] and res.candidates == []
    assert [(j.location, why) for j, why in res.filtered] == [
        ("Bangalore, India", "no location in US")
    ]


def test_n_locations_resolved_near_home_ranks_in_tier_a(monkeypatch):
    monkeypatch.setattr(
        scan,
        "registry",
        fake_source(
            [posting("Machine Learning Engineer", "2 Locations")],
            describe=workday_like("Portsmouth, NH", ["US"]),
        ),
    )
    prefs = parse_prefs(NEAR_HOME | US_ONLY)
    (job,) = scan.scan_company(ACME, None, prefs=prefs).matches
    assert rank.summary(rank.record(job), prefs)["where"] == "Portsmouth, NH (A)"


def test_collapse_records_folded_postings_as_variants_with_their_own_countries(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Boston", "Send a cover letter.", countries=["US"]),
        posting("Machine Learning Engineer", "NYC", countries=["US", "CA"], workplace="hybrid"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    (mle,) = scan.scan_company(ACME, None).matches
    assert mle.extra_locations == ["NYC"]
    assert mle.variants == [
        {
            "title": "Machine Learning Engineer",
            "url": "https://x/1",
            "location": "NYC",
            "countries": ["US", "CA"],
            "workplace": "hybrid",
        }
    ]
    # Countries are not unioned: one posting's country never places another's "Remote".
    assert (mle.countries, mle.workplace) == (["US"], "")


def test_near_duplicates_keep_the_best_located_member(monkeypatch):
    postings = [
        posting("Machine Learning Engineer - New York", "New York, NY"),
        posting("Machine Learning Engineer - Portsmouth", "Portsmouth, NH"),
        posting("Forward Deployed Engineer", "Austin, TX"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME))
    assert titles(res.matches) == [
        "Machine Learning Engineer - Portsmouth",
        "Forward Deployed Engineer",
    ]
    new_york = {
        "title": "Machine Learning Engineer - New York",
        "url": "https://x/0",
        "location": "New York, NY",
    }
    assert res.matches[0].variants == [new_york]
    assert sorted(titles(res.candidates)) == sorted(titles(res.matches))  # representatives only

    # Without prefs both places are equal: the first fetched stays the representative.
    res = scan.scan_company(ACME, None)
    assert titles(res.matches)[1] == "Machine Learning Engineer - New York"


def test_near_duplicates_tie_on_place_prefer_the_lowest_level(monkeypatch):
    postings = [
        posting("Machine Learning Engineer II", "Boston, MA"),
        posting("Machine Learning Engineer", "Austin, TX"),
        posting("Machine Learning Engineer I", "Denver, CO"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    (job,) = scan.scan_company(ACME, None).matches
    assert job.title == "Machine Learning Engineer"
    assert [v["title"] for v in job.variants] == [
        "Machine Learning Engineer II",
        "Machine Learning Engineer I",
    ]


def test_details_runs_for_matches_only_and_fills_pay(monkeypatch):
    calls = {}

    def details(job, params):
        if "Broken" in job.title:
            raise RuntimeError("form endpoint down")
        job.materials = ["Resume", "Transcript"]
        job.pays = [
            Pay(120_000, 140_000, location="New York, NY"),
            Pay(150_000, 170_000, location="Portsmouth, NH"),
        ]

    postings = [
        posting("AI Engineer", "Portsmouth, NH"),
        posting("AI Engineer - New York", "New York, NY"),  # folded into the first
        posting("ML Engineer, Recruiting Tools", "Boston, MA"),  # the LLM says no
        posting(
            "Broken AI Engineer",
            "Boston, MA",
            "Cover letter required. The base pay range is $90,000 - $100,000 per year.",
        ),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details, calls=calls))
    backend = FakeBackend(
        [
            {"id": 0, "match": True, "level": "entry", "category": "AI Engineer"},
            {"id": 1, "match": False, "level": "mid", "category": "Similar"},
            {"id": 2, "match": True, "level": "entry", "category": "AI Engineer"},
        ]
    )
    res = scan.scan_company(ACME, backend, prefs=parse_prefs(NEAR_HOME))
    assert res.error == ""
    assert sorted(calls["details"]) == ["AI Engineer", "Broken AI Engineer"]
    ai, broken = res.matches
    assert ai.materials == ["Resume", "Transcript"]
    assert ai.pay.min == 150_000  # the range for the best place
    assert broken.materials == ["Resume", "Cover Letter"]  # from the description
    assert (broken.pay.min, broken.pay.basis) == (90_000, "text")


def test_scan_reads_each_matches_job_security_signal(monkeypatch):
    def details(job, params):
        if "Detailed" in job.title:  # the fuller description from the board's detail call
            job.description += " This is a temporary position."

    postings = [
        posting("AI Engineer (Contract)", "Boston, MA", "Build agents."),
        posting("ML Engineer", "Boston, MA", "A permanent, full-time position."),
        posting("FDE", "Boston, MA", "Build agents."),
        posting("Detailed AI Engineer", "Boston, MA", "Build agents."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None)
    assert {j.title: j.stability for j in res.matches} == {
        "AI Engineer (Contract)": -1,
        "ML Engineer": 1,
        "FDE": 0,  # says neither: no signal
        "Detailed AI Engineer": -1,
    }


def test_scan_scores_the_benefits_each_match_lists(monkeypatch):
    def details(job, params):
        if "Detailed" in job.title:  # the fuller description from the board's detail call
            job.description += " We offer medical and dental insurance and a 401(k) match."

    postings = [
        posting("AI Engineer", "Boston, MA", "Generous PTO."),
        posting("ML Engineer", "Boston, MA", "We build healthcare software."),
        posting("Detailed AI Engineer", "Boston, MA", "Paid parental leave."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None)
    assert {j.title: j.benefits for j in res.matches} == {
        "AI Engineer": 1,
        "ML Engineer": 0,  # lists none: no signal
        "Detailed AI Engineer": 3,
    }


def test_scan_reads_each_matchs_culture_through_the_ai_and_ranks_by_it(monkeypatch):
    postings = [
        posting("AI Engineer", "Boston, MA", "Ship fast, wear many hats."),
        posting("ML Engineer", "Boston, MA", "Pair with a mentor from day one."),
        posting("Applied AI Engineer", "Boston, MA", "Build agents."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    verdicts = [{"id": i, "match": True, "level": "entry", "category": "Similar"} for i in range(3)]
    enrich = [{"id": 0, "culture": 1}, {"id": 1, "culture": 3}, {"id": 2, "culture": 0}]
    backend = FakeBackend(verdicts, enrich=enrich)
    res = scan.scan_company(ACME, backend, prefs=parse_prefs({"rank": ["culture"]}))
    assert [(j.title, j.culture) for j in res.matches] == [
        ("ML Engineer", 3),
        ("Applied AI Engineer", 0),  # says nothing: ranks with the ordinary ones
        ("AI Engineer", 1),
    ]


def test_scan_without_the_ai_records_no_culture_signal(monkeypatch):
    postings = [posting("AI Engineer", "Boston, MA", "Pair with a mentor from day one.")]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    (j,) = scan.scan_company(ACME, None).matches
    assert j.culture == 0


def test_scan_scores_the_growth_signals_each_match_lists(monkeypatch):
    def details(job, params):
        if "Detailed" in job.title:  # the fuller description from the board's detail call
            job.description += " Every hire gets a dedicated mentor and a learning stipend."

    postings = [
        posting("AI Engineer", "Boston, MA", "Part of our New Grad Program."),
        posting("ML Engineer", "Boston, MA", "A growth-stage company."),
        posting("Detailed AI Engineer", "Boston, MA", "A published career ladder."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None)
    assert {j.title: j.growth for j in res.matches} == {
        "AI Engineer": 1,
        "ML Engineer": 0,  # lists none: no signal
        "Detailed AI Engineer": 3,
    }


def test_scan_scores_how_each_match_leans_on_balance(monkeypatch):
    def details(job, params):
        if "Detailed" in job.title:  # the fuller description from the board's detail call
            job.description += " Expect an on-call rotation and travel up to 50%."

    postings = [
        posting("AI Engineer", "Boston, MA", "Flexible hours and a four-day week."),
        posting("ML Engineer", "Boston, MA", "We build agents."),
        posting("Detailed AI Engineer", "Boston, MA", "A fast-paced team."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None)
    assert {j.title: j.balance for j in res.matches} == {
        "AI Engineer": 2,
        "ML Engineer": 0,  # says nothing either way: no signal
        "Detailed AI Engineer": -3,
    }


def test_materials_hook_still_used_without_details(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        scan,
        "registry",
        fake_source(
            [posting("AI Engineer", "Boston, MA")],
            materials=lambda job, params: ["Resume", "Portfolio"],
            calls=calls,
        ),
    )
    (job,) = scan.scan_company(ACME, None).matches
    assert job.materials == ["Resume", "Portfolio"] and calls["materials"] == ["AI Engineer"]


CLEARANCE_POSTINGS = [
    posting("AI Engineer", "Boston, MA", "An active TS/SCI clearance is required at start."),
    posting("Applied AI Engineer", "Boston, MA", "Must be able to obtain a Secret clearance."),
    posting("Forward Deployed Engineer", "Boston, MA", "This role involves clearance work."),
]
DROP_ACTIVE = {"filters": {"active_clearance": True}}


def test_active_clearance_is_dropped_only_when_the_filter_is_on(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source(CLEARANCE_POSTINGS))
    res = scan.scan_company(ACME, None, prefs=parse_prefs({}))
    assert {j.title: j.clearance for j in res.matches} == {
        "AI Engineer": "active",
        "Applied AI Engineer": "obtainable",
        "Forward Deployed Engineer": "unclear",
    }
    assert res.filtered == []

    res = scan.scan_company(ACME, None, prefs=parse_prefs(DROP_ACTIVE))
    # With --llm none an unclear requirement is never dropped.
    assert titles(res.matches) == ["Forward Deployed Engineer", "Applied AI Engineer"]
    assert [(j.title, why) for j, why in res.filtered] == [
        ("AI Engineer", "active clearance required")
    ]


def test_llm_resolves_unclear_clearance_but_never_overrides_rules(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source(CLEARANCE_POSTINGS))
    verdicts = [{"id": i, "match": True, "level": "entry", "category": "Similar"} for i in range(3)]
    enrich = [
        {"id": i, "deadline": "", "materials": ["Resume"], "clearance": "active"} for i in range(3)
    ]
    backend = FakeBackend(verdicts, enrich=enrich)
    res = scan.scan_company(ACME, backend, prefs=parse_prefs(DROP_ACTIVE))
    assert titles(res.matches) == ["Applied AI Engineer"]  # the rules said obtainable
    assert sorted(j.title for j, _ in res.filtered) == ["AI Engineer", "Forward Deployed Engineer"]


def test_matches_sort_by_the_prefs_rank_order(monkeypatch):
    postings = [
        posting("Forward Deployed Engineer", "Austin, TX"),
        posting("Applied AI Engineer", "Portsmouth, NH"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME))
    assert titles(res.matches) == ["Applied AI Engineer", "Forward Deployed Engineer"]
    res = scan.scan_company(ACME, None)
    assert titles(res.matches) == ["Forward Deployed Engineer", "Applied AI Engineer"]


# --- review fixes: folding never decides a posting's location for it ---


def describe_by_url(places):
    """A Workday-like describe() that resolves each posting (by URL) to its own place."""

    def describe(job, params):
        job.location, job.countries = places[job.url]
        return "Build ML systems."

    return describe


def test_a_folded_posting_survives_when_its_representative_is_dropped(monkeypatch):
    calls = {}
    postings = [
        posting("Machine Learning Engineer", "2 Locations"),
        posting("Machine Learning Engineer", "3 Locations"),
    ]
    places = {"https://x/0": ("Bangalore, India", ["IN"]), "https://x/1": ("Boston, MA", ["US"])}
    monkeypatch.setattr(
        scan, "registry", fake_source(postings, describe=describe_by_url(places), calls=calls)
    )
    res = scan.scan_company(ACME, None, prefs=parse_prefs(US_ONLY))
    assert [(j.url, j.location) for j in res.matches] == [("https://x/1", "Boston, MA")]
    assert [(j.url, why) for j, why in res.filtered] == [("https://x/0", "no location in US")]
    assert len(calls["describe"]) == 2


def test_a_described_posting_is_not_judged_by_a_folded_postings_country(monkeypatch):
    calls = {}
    postings = [
        posting("Machine Learning Engineer", "2 Locations"),
        posting("Machine Learning Engineer", "Remote", "Remote role in the US."),
    ]
    places = {"https://x/0": ("Bangalore, India", ["IN"])}
    monkeypatch.setattr(
        scan, "registry", fake_source(postings, describe=describe_by_url(places), calls=calls)
    )
    prefs = parse_prefs(US_ONLY | {"remote_from": ["US"]})
    res = scan.scan_company(ACME, None, prefs=prefs)
    assert [(j.url, j.location, j.countries) for j in res.matches] == [
        ("https://x/1", "Remote", [])
    ]
    # The placeholder is resolved on its own (and dropped on its own), never by the other.
    assert calls["describe"] == ["Machine Learning Engineer"]
    assert [(j.url, why) for j, why in res.filtered] == [("https://x/0", "no location in US")]


REMOTE_US = {"remote_from": ["US"], "rank": ["location", "fde"]}


@pytest.mark.parametrize("london_title", ["AI Engineer - London", "AI Engineer"])
def test_folding_keeps_each_postings_countries_its_own(monkeypatch, london_title):
    postings = [
        posting("AI Engineer", "Remote"),
        posting(london_title, "London, UK", countries=["GB"]),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    prefs = parse_prefs(REMOTE_US)
    (job,) = scan.scan_company(ACME, None, prefs=prefs).matches
    assert (job.url, job.location, job.countries) == ("https://x/0", "Remote", [])
    assert job.variants == [
        {"title": london_title, "url": "https://x/1", "location": "London, UK", "countries": ["GB"]}
    ]
    rec = rank.record(job)
    assert rank.summary(rec, prefs)["where"] == "remote"
    assert rank.sort_key(rec, prefs)[0] == 0


def test_exact_title_duplicates_keep_the_best_located_posting(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "New York, NY", pays=[Pay(120_000, 130_000)]),
        posting("Machine Learning Engineer", "Portsmouth, NH", pays=[Pay(150_000, 160_000)]),
        posting("Machine Learning Engineer", "Austin, TX"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    prefs = parse_prefs(NEAR_HOME)
    (job,) = scan.scan_company(ACME, None, prefs=prefs).matches
    assert (job.url, job.location) == ("https://x/1", "Portsmouth, NH")
    assert job.extra_locations == ["New York, NY", "Austin, TX"]
    assert [v["url"] for v in job.variants] == ["https://x/0", "https://x/2"]
    assert job.pay.min == 150_000  # the kept posting's own pay
    assert rank.summary(rank.record(job), prefs)["where"] == "Portsmouth, NH (A)"

    # Without prefs every place ties: the first fetched stays the row.
    (job,) = scan.scan_company(ACME, None).matches
    assert (job.url, job.extra_locations) == ("https://x/0", ["Portsmouth, NH", "Austin, TX"])


def test_a_placeholder_structured_range_falls_back_to_the_posted_text(monkeypatch):
    from job_pipeline import comp

    def details(job, params):
        job.pays = comp.from_greenhouse(
            [{"min_cents": 100, "max_cents": 200, "currency_type": "USD", "title": "Annual"}]
        )

    text = "The annual base salary range is $180,000 - $250,000."
    monkeypatch.setattr(
        scan, "registry", fake_source([posting("AI Engineer", "Boston, MA", text)], details=details)
    )
    (job,) = scan.scan_company(ACME, None).matches
    assert (job.pay.min, job.pay.basis) == (180_000, "text")


# --- review fixes: every folded posting keeps all of its places ---


@pytest.mark.parametrize("nyc_title", ["Machine Learning Engineer", "Machine Learning Engineer II"])
def test_a_folded_postings_extra_locations_are_kept(monkeypatch, tmp_path, nyc_title):
    from job_pipeline.db import JobDB

    postings = [
        posting("Machine Learning Engineer", "Austin, TX"),
        posting(nyc_title, "New York, NY", extra_locations=["Portsmouth, NH"], countries=["US"]),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    (job,) = scan.scan_company(ACME, None).matches  # no prefs: the first fetched stays the row
    assert job.url == "https://x/0"
    (nyc,) = job.variants
    assert (nyc["location"], nyc["extra_locations"]) == ("New York, NY", ["Portsmouth, NH"])

    prefs = parse_prefs(NEAR_HOME)  # a later prefs change still sees Portsmouth
    assert rank.summary(rank.record(job), prefs)["where"] == "Portsmouth, NH (A)"
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([job], "2026-11-15")
        (row,) = db.list()
    assert rank.summary(row, prefs)["where"] == "Portsmouth, NH (A)"


# --- review fixes: describe() settles the posting the row will keep ---


def describe_some(places):
    """describe() resolving the postings in places (by URL) and leaving the rest as listed."""

    def describe(job, params):
        if job.url in places:
            job.location, job.countries = places[job.url]
        return "Build ML systems."

    return describe


def test_a_posting_that_cant_be_described_doesnt_stop_the_scan(monkeypatch):
    def describe(job, params):
        if job.url == "https://x/0":
            raise FetchError("HTTP 503", 503)
        return "Build ML systems."

    postings = [
        posting("Machine Learning Engineer", "Austin, TX"),
        posting("AI Engineer", "Austin, TX"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings, describe=describe))
    res = scan.scan_company(ACME, None)
    assert res.error == ""
    assert {j.title: j.description for j in res.matches} == {
        "Machine Learning Engineer": "",
        "AI Engineer": "Build ML systems.",
    }


def test_the_best_located_posting_is_described_and_kept(monkeypatch):
    calls = {}
    postings = [
        posting("Machine Learning Engineer", "Austin, TX"),
        posting("Machine Learning Engineer", "Portsmouth, NH"),
    ]
    monkeypatch.setattr(
        scan, "registry", fake_source(postings, describe=describe_some({}), calls=calls)
    )
    (job,) = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME)).matches
    assert (job.url, job.location, job.description) == (
        "https://x/1",
        "Portsmouth, NH",
        "Build ML systems.",
    )
    assert len(calls["describe"]) == 1


def test_placeholder_locations_are_resolved_before_folding(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH"),
        posting("Machine Learning Engineer", "2 Locations"),
    ]
    places = {"https://x/1": ("Boston, MA", ["US"])}
    monkeypatch.setattr(scan, "registry", fake_source(postings, describe=describe_some(places)))
    (job,) = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME)).matches
    assert job.url == "https://x/0"
    assert job.extra_locations == ["Boston, MA"]
    assert [(v["location"], v.get("countries")) for v in job.variants] == [("Boston, MA", ["US"])]


def test_a_lookup_that_moves_the_best_posting_is_reassessed(monkeypatch):
    calls = {}
    postings = [
        posting("Machine Learning Engineer", "Denver, CO", "Build ML systems in Denver."),
        posting("Machine Learning Engineer", "Portsmouth, NH"),  # really Austin
        posting("Machine Learning Engineer", "Portsmouth, NH"),
    ]
    places = {"https://x/1": ("Austin, TX", ["US"])}
    monkeypatch.setattr(
        scan, "registry", fake_source(postings, describe=describe_some(places), calls=calls)
    )
    (job,) = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME)).matches
    assert (job.url, job.location) == ("https://x/2", "Portsmouth, NH")
    assert len(calls["describe"]) == 2


# --- review fixes: clearance is judged per posting, before folding ---

ACTIVE_TS = "An active TS/SCI clearance is required at start."


def test_an_active_clearance_posting_never_takes_its_alternatives_with_it(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", ACTIVE_TS),
        posting("Machine Learning Engineer", "Boston, MA", "Build ML systems."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    (job,) = res.matches
    assert (job.url, job.extra_locations, job.variants) == ("https://x/1", [], [])
    assert [(j.url, why) for j, why in res.filtered] == [
        ("https://x/0", "active clearance required")
    ]


def test_an_active_clearance_posting_is_not_kept_as_a_variant(monkeypatch):
    postings = [
        posting("Machine Learning Engineer - Portsmouth", "Portsmouth, NH", "Build ML systems."),
        posting("Machine Learning Engineer - Boston", "Boston, MA", ACTIVE_TS),
        posting("Machine Learning Engineer - Austin", "Austin, TX", ACTIVE_TS),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    (job,) = res.matches
    assert (job.url, job.variants) == ("https://x/0", [])
    assert [(j.url, why) for j, why in res.filtered] == [
        ("https://x/1", "active clearance required"),
        ("https://x/2", "active clearance required"),
    ]
    # Without the filter every posting is kept.
    (job,) = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME)).matches
    assert [v["url"] for v in job.variants] == ["https://x/1", "https://x/2"]


def test_a_read_form_wins_over_the_description(monkeypatch):
    def details(job, params):
        if job.title == "AI Engineer":
            job.materials, job.form_read, job.essays = ["Resume"], True, 2

    postings = [
        posting("AI Engineer", "Boston, MA", "Send a cover letter and transcript."),
        posting("ML Engineer", "Boston, MA", "Send a cover letter."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None)
    by_title = {j.title: j for j in res.matches}
    read, guessed = by_title["AI Engineer"], by_title["ML Engineer"]
    assert (read.materials, read.form_read, read.essays) == (["Resume"], True, 2)
    assert (guessed.materials, guessed.form_read) == (["Resume", "Cover Letter"], False)


def test_a_read_form_without_documents_still_lists_a_resume(monkeypatch):
    def details(job, params):
        job.materials, job.form_read = [], True

    postings = [posting("AI Engineer", "Boston, MA", "Send a cover letter.")]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    (j,) = scan.scan_company(ACME, None).matches
    assert j.materials == ["Resume"]


def test_essays_push_a_match_down_the_effort_rank(monkeypatch):
    def details(job, params):
        job.form_read, job.materials = True, ["Resume"]
        job.essays = 3 if job.title == "AI Engineer" else 0

    postings = [posting("AI Engineer", "Boston, MA"), posting("ML Engineer", "Boston, MA")]
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None, prefs=parse_prefs({"rank": ["effort"]}))
    assert titles(res.matches) == ["ML Engineer", "AI Engineer"]


# --- PR #5 review: a clearance found only after details() must not drop the whole group ---


def reveal_active(*urls):
    """A details() hook that swaps in the full description, which needs an active clearance
    for the given postings (like Oracle's short list description vs. its full one)."""

    def details(job, params):
        job.description = ACTIVE_TS if job.url in urls else job.description + " Full text."

    return details


def test_a_clearance_found_by_details_promotes_the_next_posting(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", "Short."),
        posting("Machine Learning Engineer", "Austin, TX", "Short."),
    ]
    calls = {}
    details = reveal_active("https://x/0")
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details, calls=calls))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    (job,) = res.matches
    assert (job.url, job.clearance, job.category) == ("https://x/1", "none", "ML Engineer")
    assert job.description == "Short. Full text."
    assert job.extra_locations == ["Austin, TX"]  # the dropped posting's place is gone
    assert [v["url"] for v in job.variants] == ["https://x/2"]
    assert [(j.url, why) for j, why in res.filtered] == [
        ("https://x/0", "active clearance required")
    ]
    assert calls["details"] == ["Machine Learning Engineer"] * 2  # the next posting only


def test_a_near_duplicate_group_promotes_its_next_posting_too(monkeypatch):
    postings = [
        posting("Machine Learning Engineer - Portsmouth", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer - Boston", "Boston, MA", "Short."),
    ]
    details = reveal_active("https://x/0")
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    (job,) = res.matches
    assert (job.url, job.title, job.variants) == (
        "https://x/1",
        "Machine Learning Engineer - Boston",
        [],
    )


def test_a_group_whose_every_posting_needs_active_clearance_is_dropped(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", "Short."),
    ]
    details = reveal_active("https://x/0", "https://x/1")
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    assert res.matches == []
    assert [(j.url, why) for j, why in res.filtered] == [
        ("https://x/0", "active clearance required"),
        ("https://x/1", "active clearance required"),
    ]


def test_without_the_filter_details_clearance_keeps_the_group(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", "Short."),
    ]
    monkeypatch.setattr(
        scan, "registry", fake_source(postings, details=reveal_active("https://x/0"))
    )
    (job,) = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME)).matches
    assert (job.url, job.clearance, [v["url"] for v in job.variants]) == (
        "https://x/0",
        "active",
        ["https://x/1"],
    )


def test_the_llm_settles_an_unclear_alternative_before_it_is_promoted(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", "Short."),
    ]

    def details(job, params):
        job.description = ACTIVE_TS if job.url == "https://x/0" else "Some clearance work."

    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    backend = FakeBackend(
        [{"id": 0, "match": True, "level": "entry", "category": "ML Engineer"}],
        enrich=[{"id": 0, "materials": ["Resume"], "clearance": "active"}],
    )
    res = scan.scan_company(ACME, backend, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    assert res.matches == []  # the LLM found the Boston posting needs one too
    assert [j.url for j, _ in res.filtered] == ["https://x/0", "https://x/1"]


def test_a_promoted_posting_is_described_first_when_its_source_needs_it(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH"),
        posting("Machine Learning Engineer", "Boston, MA"),
    ]
    calls = {}
    texts = {"https://x/0": ACTIVE_TS, "https://x/1": "Build ML systems."}
    monkeypatch.setattr(
        scan, "registry",
        fake_source(postings, describe=lambda job, params: texts[job.url], calls=calls),
    )  # fmt: skip
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    # The list filter already sees Portsmouth's described text, so it never becomes the row.
    (job,) = res.matches
    assert (job.url, job.description) == ("https://x/1", "Build ML systems.")


def test_a_promoted_undescribed_posting_gets_its_description(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH"),
        posting("Machine Learning Engineer", "Boston, MA"),
    ]
    calls = {}

    def describe(job, params):
        return "Short."

    monkeypatch.setattr(
        scan, "registry",
        fake_source(postings, describe=describe, details=reveal_active("https://x/0"),
                    calls=calls),
    )  # fmt: skip
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    (job,) = res.matches
    assert (job.url, job.description, job.clearance) == ("https://x/1", "Short. Full text.", "none")
    assert calls["describe"] == ["Machine Learning Engineer"] * 2


def test_a_promoted_posting_brings_its_own_application_form(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", "Short. Send a cover letter."),
    ]

    def details(job, params):
        if job.url == "https://x/0":
            job.description = ACTIVE_TS
            job.materials, job.form_read, job.essays = ["Resume"], True, 4
        else:
            job.materials, job.form_read, job.essays = ["Resume"], True, 1

    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    (job,) = res.matches
    assert (job.url, job.materials, job.form_read, job.essays) == (
        "https://x/1",
        ["Resume"],
        True,
        1,
    )


def test_workplace_filter_drops_known_unwanted_postings_and_keeps_unknown(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Boston, MA", workplace="onsite"),
        posting("AI Engineer", "Boston, MA", workplace="hybrid"),
        posting("Applied AI Engineer", "Austin, TX"),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    res = scan.scan_company(ACME, None, prefs=parse_prefs({"filters": {"workplace": ["hybrid"]}}))
    assert sorted(titles(res.matches)) == ["AI Engineer", "Applied AI Engineer"]
    assert [(j.title, why) for j, why in res.filtered] == [
        ("Machine Learning Engineer", "onsite, not hybrid")
    ]


# --- the setup survey's titles and level instead of the AI/ML roles ---

FINANCE = match.Target(("Financial Analyst", "Budget Analyst"), "mid")


def test_classify_judges_against_the_survey_titles_and_level():
    jobs = [Job("A", "Financial Analyst II", "u1"), Job("A", "Financial Analyst", "u2"),
            Job("A", "Budget Analyst", "u3")]  # fmt: skip
    backend = FakeBackend([
        {"id": 0, "match": True, "level": "mid", "category": "financial analyst", "reason": "ok"},
        {"id": 1, "match": True, "level": "entry", "category": "Financial Analyst", "reason": "x"},
        {"id": 2, "match": True, "level": "mid", "category": "Data Scientist", "reason": "ok"},
    ])  # fmt: skip
    kept = llm.classify(jobs, backend, target=FINANCE)
    assert [(j.title, j.category) for j in kept] == [
        ("Financial Analyst II", "Financial Analyst"),  # the survey's own spelling
        ("Budget Analyst", "Similar"),  # not one of the survey's titles
    ]  # a mid-level search leaves the entry-level job out
    (prompt,) = backend.prompts
    assert "Financial Analyst; Budget Analyst" in prompt and "2-5 years" in prompt
    assert "AI/ML" not in prompt and "Forward-deployed" not in prompt


def test_scan_site_looks_for_the_survey_titles():
    backend = FakeBackend([])
    llm.scan_site("Acme", "https://acme.example/careers", backend, target=FINANCE)
    (prompt,) = backend.prompts
    assert "Financial Analyst; Budget Analyst" in prompt and "2-5 years" in prompt
    assert "machine learning" not in prompt.lower()


FINANCE_BOARD = [
    posting("Financial Analyst II", "Boston, MA", "3 years of FP&A experience."),
    posting("Senior Financial Analyst", "Boston, MA"),
    posting("Machine Learning Engineer", "Boston, MA"),
    posting("Budget Analyst", "Remote"),
    posting("Office Manager", "Boston, MA"),
]


def test_a_survey_scan_filters_by_its_titles_and_classifies_at_its_level(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source(FINANCE_BOARD))
    backend = FakeBackend([
        {"id": 0, "match": True, "level": "mid", "category": "Financial Analyst", "reason": "ok"},
        {"id": 1, "match": True, "level": "entry", "category": "Budget Analyst", "reason": "ok"},
    ])  # fmt: skip
    res = scan.scan_company(ACME, backend, target=FINANCE)
    assert res.error == ""
    assert titles(res.candidates) == ["Financial Analyst II", "Budget Analyst"]  # no AI/ML regex
    assert [(j.title, j.category, j.level) for j in res.matches] == [
        ("Financial Analyst II", "Financial Analyst", "mid")
    ]  # the entry-level Budget Analyst is below a mid-level search
    classify = [p for p in backend.prompts if p.startswith("You screen")]
    assert len(classify) == 1  # one batched classify call for the company
    assert "Financial Analyst; Budget Analyst" in classify[0] and "2-5 years" in classify[0]


def test_a_survey_scan_without_an_llm_matches_its_titles(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source(FINANCE_BOARD))
    res = scan.scan_company(ACME, None, target=FINANCE)
    assert [(j.title, j.category) for j in res.matches] == [
        ("Budget Analyst", "Budget Analyst"),
        ("Financial Analyst II", "Financial Analyst"),
    ]


def test_without_survey_titles_the_scan_keeps_the_ai_ml_filter(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source(FINANCE_BOARD))
    res = scan.scan_company(ACME, None, target=None)
    assert titles(res.matches) == ["Machine Learning Engineer"]


def test_a_large_board_is_searched_for_the_survey_titles(monkeypatch):
    asked = []

    def fetch(params, queries):
        asked.append(list(queries))
        return []

    src = Source("fake", fetch, ("board",), searchable=True)
    monkeypatch.setattr(scan, "registry", lambda: {"fake": src})
    scan.scan_company(ACME, None, target=FINANCE)
    scan.scan_company(ACME, None)
    assert asked[0] == ["Financial Analyst", "Budget Analyst"]
    assert asked[1] == scan.SEARCH_QUERIES


def test_a_large_board_is_searched_for_the_titles_variants_and_a_variant_posting_is_kept(
    monkeypatch,
):
    asked = []

    def fetch(params, queries):
        asked.append(list(queries))
        return [Job("", "Analyst, Financial Planning & Analysis", "https://acme.example/1")]

    src = Source("fake", fetch, ("board",), searchable=True)
    monkeypatch.setattr(scan, "registry", lambda: {"fake": src})
    target = match.Target(
        ("FP&A Analyst",), "mid", (("FP&A Analyst", ("Financial Planning & Analysis Analyst",)),)
    )
    res = scan.scan_company(ACME, None, target=target)
    assert asked == [["FP&A Analyst", "Financial Planning & Analysis Analyst"]]
    assert [(j.title, j.category) for j in res.matches] == [
        ("Analyst, Financial Planning & Analysis", "FP&A Analyst")
    ]


def test_a_careers_site_scan_looks_for_the_survey_titles_at_its_level(monkeypatch):
    found = [{"title": "Senior Budget Analyst", "url": "https://acme.example/1"},
             {"title": "Budget Analyst", "url": "https://acme.example/2"}]  # fmt: skip
    backend = FakeBackend([])
    monkeypatch.setattr(llm, "scan_site", lambda *a, **kw: (
        backend.prompts.append(kw.get("target")) or [Job("", f["title"], f["url"], source="llm")
                                                     for f in found]))  # fmt: skip
    site = Company("Acme", source="llm", params={"careers_url": "https://acme.example"})
    res = scan.scan_company(site, backend, target=FINANCE)
    assert backend.prompts[0] == FINANCE
    assert titles(res.candidates) == ["Budget Analyst"]  # senior is above a mid-level search


class TaskBackend:
    """Answers each routed task with its own canned reply, recording the tasks asked."""

    def __init__(self, replies):
        self.replies, self.tasks, self.prompts = replies, [], []

    def run(self, prompt, web=False, task=None):
        self.tasks.append(task)
        self.prompts.append(prompt)
        return json.dumps(self.replies.get(task, []))


MATCH = {"id": 0, "match": True, "level": "entry", "category": "AI Engineer", "reason": "ok"}


def test_scan_rates_each_match_against_the_causes_in_prefs(monkeypatch):
    monkeypatch.setattr(
        scan, "registry", fake_source([posting("AI Engineer", "Boston, MA", "Grid batteries.")])
    )
    backend = TaskBackend({"classify": [MATCH], "mission": [{"id": 0, "mission": 5}]})
    res = scan.scan_company(ACME, backend, Prefs(mission="climate"))
    assert res.error == ""
    assert [j.mission for j in res.matches] == [5]
    assert backend.tasks.count("mission") == 1
    (prompt,) = [p for p, t in zip(backend.prompts, backend.tasks, strict=True) if t == "mission"]
    assert "climate" in prompt and "Grid batteries." in prompt


def test_scan_records_no_mission_signal_without_causes_or_an_ai(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source([posting("AI Engineer", "Boston, MA")]))
    backend = TaskBackend({"classify": [MATCH], "mission": [{"id": 0, "mission": 5}]})
    res = scan.scan_company(ACME, backend, Prefs())
    assert [j.mission for j in res.matches] == [0] and "mission" not in backend.tasks
    res = scan.scan_company(ACME, None, Prefs(mission="climate"))  # --llm none
    assert [j.mission for j in res.matches] == [0]


def test_a_rescan_after_the_causes_change_rerates_the_stored_job(monkeypatch, tmp_path):
    from job_pipeline.db import JobDB

    monkeypatch.setattr(scan, "registry", fake_source([posting("AI Engineer", "Boston, MA")]))

    def rescan(causes, score):
        backend = TaskBackend({"classify": [MATCH], "mission": [{"id": 0, "mission": score}]})
        res = scan.scan_company(ACME, backend, Prefs(mission=causes))
        with JobDB(tmp_path / "jobs.db") as db:
            db.add(res.matches, "2026-11-27")
            return [r["mission"] for r in db.list()]

    assert rescan("climate", 2) == [2]
    assert rescan("Climate ", 5) == [2]  # the same causes: the stored score stays
    assert rescan("public health", 5) == [5]  # new causes: rated again
    assert rescan("", 1) == [5]  # no causes: nothing rated, nothing replaced


def test_mission_ranks_a_companys_matches(monkeypatch):
    monkeypatch.setattr(
        scan,
        "registry",
        fake_source([posting("AI Engineer", "Boston, MA"), posting("ML Engineer", "Boston, MA")]),
    )
    second = {**MATCH, "id": 1, "category": "ML Engineer"}
    backend = TaskBackend(
        {"classify": [MATCH, second], "mission": [{"id": 0, "mission": 2}, {"id": 1, "mission": 5}]}
    )
    res = scan.scan_company(ACME, backend, Prefs(mission="climate", rank=("mission",)))
    assert [(j.title, j.mission) for j in res.matches] == [("ML Engineer", 5), ("AI Engineer", 2)]


# --- the company-level culture signal: fills a posting that says nothing about its team ---


class CultureBackend(FakeBackend):
    """Answers classify and enrich like FakeBackend, and the company culture task with company."""

    def __init__(self, verdicts, enrich=None, company=None):
        super().__init__(verdicts, enrich)
        self.company, self.tasks = company, []

    def run(self, prompt, web=False, task=None):
        self.tasks.append(task)
        if task == "company_culture":
            self.prompts.append(prompt)
            return json.dumps(self.company)
        return super().run(prompt, web, task)


def culture_scan(monkeypatch, enrich, company, n=2):
    postings = [posting(f"AI Engineer {i}", "Boston, MA", "Build agents.") for i in range(n)]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    verdicts = [{"id": i, "match": True, "level": "entry", "category": "Similar"} for i in range(n)]
    backend = CultureBackend(verdicts, enrich=enrich, company=company)
    res = scan.scan_company(ACME, backend)
    return {j.title: j.culture for j in res.matches}, backend


def test_a_posting_with_no_culture_signal_takes_its_companys(monkeypatch):
    scores, backend = culture_scan(monkeypatch, [], {"culture": 3}, n=1)
    assert scores == {"AI Engineer 0": 3}
    assert backend.tasks.count("company_culture") == 1


def test_the_postings_own_culture_score_wins_over_the_companys(monkeypatch):
    enrich = [{"id": 0, "culture": 1}, {"id": 1, "culture": 0}]
    scores, _ = culture_scan(monkeypatch, enrich, {"culture": 3})
    assert scores == {"AI Engineer 0": 1, "AI Engineer 1": 3}


def test_the_company_culture_is_asked_once_per_scan_not_once_per_job(monkeypatch):
    scores, backend = culture_scan(monkeypatch, [], {"culture": 2}, n=3)
    assert set(scores.values()) == {2}
    assert backend.tasks.count("company_culture") == 1


def test_the_company_culture_is_not_asked_when_every_posting_has_its_own(monkeypatch):
    enrich = [{"id": 0, "culture": 3}, {"id": 1, "culture": 1}]
    scores, backend = culture_scan(monkeypatch, enrich, {"culture": 2})
    assert scores == {"AI Engineer 0": 3, "AI Engineer 1": 1}
    assert "company_culture" not in backend.tasks


def test_a_company_with_no_culture_signal_leaves_the_postings_at_no_signal(monkeypatch):
    scores, _ = culture_scan(monkeypatch, [], {"culture": 0})
    assert set(scores.values()) == {0}


def test_the_company_culture_read_uses_the_careers_site_the_scan_reads(monkeypatch):
    jobs = [Job("", "AI Engineer", "https://acme.com/jobs/1", source="llm", description="x")]
    monkeypatch.setattr(llm, "scan_site", lambda *a, **kw: jobs)
    verdicts = [{"id": 0, "match": True, "level": "entry", "category": "Similar"}]
    backend = CultureBackend(verdicts, company={"culture": 3})
    company = Company("Acme", source="llm", params={"careers_url": "https://acme.com/careers"})
    (j,) = scan.scan_company(company, backend).matches
    assert j.culture == 3
    assert "https://acme.com/careers" in backend.prompts[-1]


def test_without_the_ai_no_company_culture_is_recorded(monkeypatch):
    postings = [posting("AI Engineer", "Boston, MA", "Build agents.")]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    (j,) = scan.scan_company(ACME, None).matches
    assert j.culture == 0


# --- the company culture score kept between scans (company_book's companies.json) ---

DAY = 24 * 60 * 60


class Clock:
    def __init__(self, now=1_790_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def kept_culture_scan(monkeypatch, book, company):
    """One scan of one posting that says nothing of its culture, keeping the score in book."""
    monkeypatch.setattr(scan, "registry", fake_source([posting("AI Engineer", "Boston, MA", "x")]))
    backend = CultureBackend([{**MATCH, "id": 0}], company=company)
    (j,) = scan.scan_company(ACME, backend, culture_book=book).matches
    return j.culture, backend.tasks.count("company_culture")


def test_a_kept_culture_score_is_reused_until_it_is_stale(monkeypatch, tmp_path):
    clock = Clock()
    book = CompanyBook(tmp_path, clock=clock)
    assert kept_culture_scan(monkeypatch, book, {"culture": 3}) == (3, 1)
    clock.now += 29 * DAY
    assert kept_culture_scan(monkeypatch, book, {"culture": 1}) == (3, 0)  # not asked
    clock.now += 2 * DAY  # 31 days since it was read: asked again, and the new answer kept
    assert kept_culture_scan(monkeypatch, book, {"culture": 1}) == (1, 1)
    assert kept_culture_scan(monkeypatch, book, {"culture": 3}) == (1, 0)
    assert book.culture_score("Acme") == 1


def test_a_kept_answer_of_no_signal_is_reused_too(monkeypatch, tmp_path):
    book = CompanyBook(tmp_path, clock=Clock())
    assert kept_culture_scan(monkeypatch, book, {"culture": 0}) == (0, 1)
    assert kept_culture_scan(monkeypatch, book, {"culture": 3}) == (0, 0)


@pytest.mark.parametrize("failed", [None, {"culture": "great"}, {"culture": 9}, {"notes": "?"}])
def test_a_failed_or_unusable_culture_answer_is_not_kept(monkeypatch, tmp_path, failed):
    book = CompanyBook(tmp_path, clock=Clock())
    assert kept_culture_scan(monkeypatch, book, failed) == (0, 1)
    assert book.culture_score("Acme") is None
    assert not (tmp_path / "companies.json").exists()
    assert kept_culture_scan(monkeypatch, book, {"culture": 2}) == (2, 1)  # asked again


def test_without_the_ai_no_culture_score_is_kept_or_read(monkeypatch, tmp_path):
    book = CompanyBook(tmp_path, clock=Clock())
    book.record_culture("Acme", 3)
    before = (tmp_path / "companies.json").read_text(encoding="utf-8")
    monkeypatch.setattr(scan, "registry", fake_source([posting("AI Engineer", "Boston, MA", "x")]))
    (j,) = scan.scan_company(ACME, None, culture_book=book).matches
    assert j.culture == 0
    assert (tmp_path / "companies.json").read_text(encoding="utf-8") == before
    empty = CompanyBook(tmp_path / "other", clock=Clock())
    scan.scan_company(ACME, None, culture_book=empty)
    assert not (tmp_path / "other").exists()


def test_an_unreadable_company_book_still_lets_the_ai_answer(monkeypatch, tmp_path):
    (tmp_path / "companies.json").write_text("not json", encoding="utf-8")
    book = CompanyBook(tmp_path, clock=Clock())
    assert kept_culture_scan(monkeypatch, book, {"culture": 2}) == (2, 1)
    assert (tmp_path / "companies.json").read_text(encoding="utf-8") == "not json"


# --- the company's own job security (llm.rate_company_stability) when a posting says nothing ---

SECURITY = [
    posting("AI Engineer (Contract)", "Boston, MA", "Build agents."),  # temporary itself
    posting("ML Engineer", "Boston, MA", "A permanent, full-time position."),  # stable itself
    posting("FDE", "Boston, MA", "Build agents."),  # says neither
    posting("AI Researcher", "Boston, MA", "Build agents."),  # says neither
]
ALL_MATCH = [{**MATCH, "id": n} for n in range(len(SECURITY))]


@pytest.mark.parametrize("judged, signal", [("stable", 1), ("risky", -1), ("unknown", 0)])
def test_the_companys_job_security_fills_postings_that_give_none(monkeypatch, judged, signal):
    monkeypatch.setattr(scan, "registry", fake_source(SECURITY))
    backend = TaskBackend({"classify": ALL_MATCH, "stability": {"stability": judged}})
    res = scan.scan_company(ACME, backend)
    assert res.error == ""
    assert {j.title: j.stability for j in res.matches} == {
        "AI Engineer (Contract)": -1,  # the posting's own temporary signal wins
        "ML Engineer": 1,  # and its own stable signal
        "FDE": signal,
        "AI Researcher": signal,
    }
    assert backend.tasks.count("stability") == 1  # each company judged once per scan
    (prompt,) = [p for p, t in zip(backend.prompts, backend.tasks, strict=True) if t == "stability"]
    assert "Acme" in prompt


def test_a_company_is_not_judged_when_every_posting_gives_its_own_signal(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source(SECURITY[:2]))
    backend = TaskBackend({"classify": ALL_MATCH[:2], "stability": {"stability": "risky"}})
    res = scan.scan_company(ACME, backend)
    assert {j.title: j.stability for j in res.matches} == {"AI Engineer (Contract)": -1,
                                                           "ML Engineer": 1}  # fmt: skip
    assert "stability" not in backend.tasks


def test_a_scan_without_the_ai_reads_job_security_from_the_posting_alone(monkeypatch):
    monkeypatch.setattr(scan, "registry", fake_source(SECURITY))
    res = scan.scan_company(ACME, None)  # --llm none
    assert {j.title: j.stability for j in res.matches} == {
        "AI Engineer (Contract)": -1,
        "ML Engineer": 1,
        "FDE": 0,
        "AI Researcher": 0,
    }


PUBLIC = Prefs(employer_types=(("acme", "public"),))


@pytest.mark.parametrize("ai", [True, False])
def test_a_public_companys_postings_with_no_signal_are_stable(monkeypatch, ai):
    monkeypatch.setattr(scan, "registry", fake_source(SECURITY))
    backend = TaskBackend({"classify": ALL_MATCH, "stability": {"stability": "risky"}})
    res = scan.scan_company(ACME, backend if ai else None, PUBLIC)  # None: --llm none
    assert res.error == ""
    assert {j.title: j.stability for j in res.matches} == {
        "AI Engineer (Contract)": -1,  # the posting's own signal still wins
        "ML Engineer": 1,
        "FDE": 1,
        "AI Researcher": 1,
    }
    assert "stability" not in backend.tasks  # settled without the AI


def test_a_public_kind_wins_over_a_judgement_kept_before_it_was_known(monkeypatch, tmp_path):
    book = CompanyBook(tmp_path, clock=Clock())
    book.record_stability("Acme", -1)
    monkeypatch.setattr(scan, "registry", fake_source(SECURITY[2:3]))
    (j,) = scan.scan_company(ACME, None, PUBLIC, culture_book=book).matches
    assert j.stability == 1


def test_any_other_kind_is_only_a_hint_to_the_ai(monkeypatch):
    prefs = Prefs(employer_types=(("Acme", "startup"),))
    monkeypatch.setattr(scan, "registry", fake_source(SECURITY[2:3]))
    (j,) = scan.scan_company(ACME, None, prefs).matches
    assert j.stability == 0  # a startup isn't risky without the AI
    backend = TaskBackend({"classify": [MATCH], "stability": {"stability": "stable"}})
    (j,) = scan.scan_company(ACME, backend, prefs).matches
    assert j.stability == 1
    prompt = backend.prompts[backend.tasks.index("stability")]
    assert re.search(r"<(kind-[0-9a-f]{16})>\nstartup\n</\1>", prompt)


def test_a_promoted_posting_reuses_the_companys_judgement(monkeypatch):
    postings = [
        posting("AI Engineer", "Boston, MA", "An active TS/SCI clearance is required."),
        posting("AI Engineer", "Austin, TX", "Build agents."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    backend = TaskBackend({"classify": [MATCH], "stability": {"stability": "stable"}})
    res = scan.scan_company(ACME, backend, Prefs(drop_active_clearance=True))
    assert [(j.location, j.stability) for j in res.matches] == [("Austin, TX", 1)]
    assert backend.tasks.count("stability") == 1


def kept_stability_scan(monkeypatch, book, judged):
    """One scan of one posting that gives no job security signal, keeping the judgement in
    book: its signal and how often the AI was asked."""
    monkeypatch.setattr(scan, "registry", fake_source([posting("AI Engineer", "Boston, MA", "x")]))
    backend = TaskBackend({"classify": [MATCH], "stability": judged})
    (j,) = scan.scan_company(ACME, backend, culture_book=book).matches
    return j.stability, backend.tasks.count("stability")


def test_a_kept_stability_judgement_is_reused_until_it_is_stale(monkeypatch, tmp_path):
    clock = Clock()
    book = CompanyBook(tmp_path, clock=clock)
    assert kept_stability_scan(monkeypatch, book, {"stability": "risky"}) == (-1, 1)
    clock.now += 29 * DAY
    assert kept_stability_scan(monkeypatch, book, {"stability": "stable"}) == (-1, 0)  # not asked
    clock.now += 2 * DAY  # 31 days since it was made: asked again, and the new answer kept
    assert kept_stability_scan(monkeypatch, book, {"stability": "stable"}) == (1, 1)
    assert kept_stability_scan(monkeypatch, book, {"stability": "risky"}) == (1, 0)


@pytest.mark.parametrize("answer", [{"stability": "unknown"}, {"stability": "maybe"}, []])
def test_an_unknown_or_failed_stability_judgement_is_asked_again(monkeypatch, tmp_path, answer):
    book = CompanyBook(tmp_path, clock=Clock())
    assert kept_stability_scan(monkeypatch, book, answer) == (0, 1)
    assert kept_stability_scan(monkeypatch, book, {"stability": "stable"}) == (1, 1)


def test_a_failed_stability_call_keeps_nothing(monkeypatch, tmp_path):
    book = CompanyBook(tmp_path, clock=Clock())
    kept_stability_scan(monkeypatch, book, [])
    assert not (tmp_path / "companies.json").exists()


def test_without_the_ai_no_stability_judgement_is_kept_or_read(monkeypatch, tmp_path):
    book = CompanyBook(tmp_path, clock=Clock())
    book.record_stability("Acme", 1)
    before = (tmp_path / "companies.json").read_text(encoding="utf-8")
    monkeypatch.setattr(scan, "registry", fake_source([posting("AI Engineer", "Boston, MA", "x")]))
    (j,) = scan.scan_company(ACME, None, culture_book=book).matches
    assert j.stability == 0
    assert (tmp_path / "companies.json").read_text(encoding="utf-8") == before


def test_an_unreadable_company_book_still_lets_the_ai_judge(monkeypatch, tmp_path):
    (tmp_path / "companies.json").write_text("not json", encoding="utf-8")
    book = CompanyBook(tmp_path, clock=Clock())
    assert kept_stability_scan(monkeypatch, book, {"stability": "stable"}) == (1, 1)
    assert (tmp_path / "companies.json").read_text(encoding="utf-8") == "not json"


def test_rescan_fills_or_corrects_stored_job_security_from_the_employer(tmp_path, monkeypatch):
    from job_pipeline.db import JobDB

    monkeypatch.setattr(scan, "registry", fake_source(SECURITY[2:]))
    with JobDB(tmp_path / "jobs.db") as db:
        stored = [
            Job("Acme", "FDE", "https://x/0"),
            Job("Acme", "AI Researcher", "https://x/1", stability=-1),
        ]
        db.add(stored, "2026-11-01")
        backend = TaskBackend({"classify": ALL_MATCH[:2], "stability": {"stability": "stable"}})
        db.add(scan.scan_company(ACME, backend).matches, "2026-11-27")
        assert {r["title"]: r["stability"] for r in db.list()} == {"FDE": 1, "AI Researcher": 1}


NEGATED = "No weekend work. There are no contract positions."


def rescan_row(tmp_path, monkeypatch, job, backend=None, **source):
    """The stored row after its scores were wrong (-1 each) and a rescan found job again."""
    from job_pipeline.db import JobDB

    with JobDB(tmp_path / "jobs.db") as db:
        wrong = {"balance": -1, "stability": -1, "stability_from": "posting"}
        db.add([Job("Acme", job["title"], "https://x/0", **wrong)], "2026-11-01")
        monkeypatch.setattr(scan, "registry", fake_source([job], **source))
        res = scan.scan_company(ACME, backend)
        assert res.error == "" and len(res.matches) == 1
        db.add(res.matches, "2026-11-27")
        (row,) = db.list()
        return row["balance"], row["stability"]


def test_a_rescan_clears_scores_the_postings_text_no_longer_supports(tmp_path, monkeypatch):
    job = posting("AI Engineer", "Boston, MA", NEGATED)
    assert rescan_row(tmp_path, monkeypatch, job) == (0, 0)


def test_a_rescan_uses_the_employers_judgement_in_place_of_a_cleared_signal(tmp_path, monkeypatch):
    job = posting("AI Engineer", "Boston, MA", NEGATED)
    backend = TaskBackend({"classify": [MATCH], "stability": {"stability": "stable"}})
    assert rescan_row(tmp_path, monkeypatch, job, backend) == (0, 1)


def test_a_rescan_that_cant_read_the_posting_leaves_its_scores(tmp_path, monkeypatch):
    def describe(job, params):
        raise FetchError("HTTP 503")

    job = posting("AI Engineer", "Boston, MA", "")
    assert rescan_row(tmp_path, monkeypatch, job, describe=describe) == (-1, -1)


def test_a_rescan_that_read_only_a_summary_leaves_its_scores(tmp_path, monkeypatch):
    job = posting("AI Engineer", "Boston, MA", "Build agents.", summary_only=True)
    backend = TaskBackend({"classify": [MATCH], "stability": {"stability": "stable"}})
    assert rescan_row(tmp_path, monkeypatch, job, backend) == (-1, -1)


def test_a_job_found_by_browsing_was_read_only_as_a_summary():
    found = [{"title": "AI Engineer", "url": "https://acme.test/1", "summary": "Build agents."}]
    (job,) = llm.scan_site("Acme", "https://acme.test", TaskBackend({"scan_site": found}))
    assert job.summary_only


# --- links that don't open their posting ---


def dead_links(monkeypatch, *urls, asked=None):
    """Have link_check find nothing at these addresses, noting each (url, listed) asked."""

    def problem(job, *, listed=False):
        if asked is not None:
            asked.append((job.url, listed))
        return link_check.MISSING if job.url in urls else ""

    monkeypatch.setattr(link_check, "problem", problem)


def test_a_job_whose_link_is_dead_is_left_out_with_the_reason(monkeypatch):
    postings = [posting("Machine Learning Engineer"), posting("AI Engineer")]
    calls, asked = {}, []
    source = fake_source(postings, details=lambda job, params: None, calls=calls)
    monkeypatch.setattr(scan, "registry", source)
    dead_links(monkeypatch, "https://x/0", asked=asked)
    res = scan.scan_company(ACME, None)
    assert titles(res.matches) == ["AI Engineer"]
    assert [(j.url, why) for j, why in res.filtered] == [("https://x/0", link_check.MISSING)]
    assert calls["details"] == ["AI Engineer"]  # nothing more is looked up for the dead one
    assert sorted(asked) == [("https://x/0", True), ("https://x/1", True)]  # its board lists both
    assert res.link_left_out() == [
        {"title": "Machine Learning Engineer", "url": "https://x/0", "reason": "link leads nowhere"}
    ]


def test_only_the_jobs_a_scan_would_add_have_their_links_checked(monkeypatch):
    asked = []
    postings = [posting("Office Manager"), posting("AI Engineer")]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    dead_links(monkeypatch, asked=asked)
    scan.scan_company(ACME, None)
    assert asked == [("https://x/1", True)]


def test_a_job_the_ai_found_by_browsing_is_not_taken_as_listed(monkeypatch):
    asked = []
    found = [{"title": "AI Engineer", "url": "https://acme.com/jobs/1"}]
    dead_links(monkeypatch, "https://acme.com/jobs/1", asked=asked)

    class Browser(FakeBackend):
        def run(self, prompt, web=False, task=None):
            return json.dumps(found) if task == "scan_site" else super().run(prompt, web, task)

    backend = Browser([{"id": 0, "match": True, "level": "entry", "category": "AI Engineer"}])
    company = Company("Acme", source="llm", params={"careers_url": "https://acme.com/jobs"})
    res = scan.scan_company(company, backend)
    assert (res.error, res.matches) == ("", [])
    assert asked == [("https://acme.com/jobs/1", False)]


def test_a_dead_link_gives_its_place_to_the_next_posting_of_its_group(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", "Short."),
        posting("Machine Learning Engineer", "Austin, TX", "Short."),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    dead_links(monkeypatch, "https://x/0", "https://x/1")
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME))
    (job,) = res.matches
    assert (job.url, job.category, job.extra_locations) == ("https://x/2", "ML Engineer", [])
    assert job.variants == []  # no dead link comes back as another posting of the job
    assert [j.url for j, _ in res.filtered] == ["https://x/0", "https://x/1"]
    assert res.link_left_out() == []  # the job itself is saved, from its working link


def test_only_jobs_left_out_for_their_link_are_listed_as_left_out():
    res = scan.Result(ACME)
    res.filtered = [
        (Job("Acme", "AI Engineer", "https://x/1", location="Toronto, ON"), "no location in US"),
        (Job("Acme", "FDE, Defense", "https://x/2"), scan.ACTIVE_CLEARANCE),
        (Job("Acme", "ML Engineer", "https://x/3"), link_check.UNREADABLE),
        (Job("Acme", "Old Role", "https://x/4"), link_check.CLOSED),
        (Job("Acme", "Old Role", "https://x/4"), link_check.CLOSED),
        (Job("Acme", "Moved Role", "https://x/5"), link_check.OTHER_PAGE),
    ]
    res.replaced = {"https://x/5"}
    assert res.link_left_out() == [
        {"title": "ML Engineer", "url": "https://x/3", "reason": "link couldn't be checked"},
        {"title": "Old Role", "url": "https://x/4", "reason": "posting has closed"},
    ]


def test_a_dead_link_never_turns_the_clearance_filter_on(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", ACTIVE_TS),
    ]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    dead_links(monkeypatch, "https://x/0")
    (job,) = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME)).matches
    assert (job.url, job.clearance) == ("https://x/1", "active")


def test_a_posting_promoted_for_clearance_needs_a_working_link_too(monkeypatch):
    postings = [
        posting("Machine Learning Engineer", "Portsmouth, NH", "Short."),
        posting("Machine Learning Engineer", "Boston, MA", "Short."),
        posting("Machine Learning Engineer", "Austin, TX", "Short."),
    ]
    details = reveal_active("https://x/0")
    monkeypatch.setattr(scan, "registry", fake_source(postings, details=details))
    dead_links(monkeypatch, "https://x/1")
    res = scan.scan_company(ACME, None, prefs=parse_prefs(NEAR_HOME | DROP_ACTIVE))
    assert [j.url for j in res.matches] == ["https://x/2"]
    assert [(j.url, why) for j, why in res.filtered] == [
        ("https://x/0", scan.ACTIVE_CLEARANCE),
        ("https://x/1", link_check.MISSING),
    ]
    assert res.link_left_out() == []  # its group's job is saved from https://x/2


def test_only_postings_with_the_same_title_in_any_script_are_merged():
    titles = [
        "C Developer", "C++ Developer", "C# Developer", "c++ developer", "Инженер", "Бухгалтер",
        "Инженер", "किसान", "कोसेन", "Cafe\u0301 Manager", "Caf\u00e9 Manager",
    ]  # fmt: skip
    buckets = scan._buckets([Job("Acme", t, "https://x/1") for t in titles])
    assert [[titles.index(j.title) for j in b] for b in buckets] == [
        [0], [1, 3], [2], [4, 4], [5], [7], [8], [9, 10],
    ]  # fmt: skip


def test_c_cpp_and_c_sharp_jobs_at_one_company_stay_apart(monkeypatch):
    titles = ["C Developer", "C++ Developer", "C# Developer"]
    postings = [posting(t, "Boston, MA") for t in titles]
    monkeypatch.setattr(scan, "registry", fake_source(postings))
    target = match.Target(tuple(titles))
    found = scan.scan_company(ACME, None, target=target).matches
    assert sorted((j.title, j.category) for j in found) == sorted(zip(titles, titles, strict=True))
    assert not any(j.variants or j.extra_locations for j in found)


def test_a_careers_site_the_ai_found_nothing_on_says_so(monkeypatch):
    company = Company("Acme", source="llm", params={"careers_url": "https://acme.com/careers"})
    monkeypatch.setattr(llm, "scan_site", lambda *a, **k: [])
    res = scan.scan_company(company, object())
    assert (res.error, res.notes) == ("", [scan.NOTHING_FOUND])

"""Offline unit tests for public job aggregator discovery and canonical URL resolution."""

from __future__ import annotations

import pytest

from job_pipeline import discovery, http, link_check
from job_pipeline.discovery import (
    ArbeitnowAdapter,
    CandidateHit,
    FixtureAdapter,
    FunctionAdapter,
    PublicJsonAdapter,
    PublicRssAdapter,
    RemotiveAdapter,
    SearchQuery,
    TheMuseAdapter,
    build_query,
    discover,
    resolve_hit,
)
from job_pipeline.models import Job
from job_pipeline.prefs import Prefs
from job_pipeline.sources import Source, registry

UUID = "c8e7cb17-1934-499d-8f0b-7a5976a8ffd2"


@pytest.fixture(autouse=True)
def offline_pages(monkeypatch):
    """Keep discovery tests completely offline unless a test mocks http.get_text itself."""
    registry()  # bind real http helpers in source modules before monkeypatching http.get_text

    def fail_fetch(url, params=None, headers=None):
        raise http.FetchError(f"offline test skipped fetch for {url}")

    monkeypatch.setattr(http, "get_text", fail_fetch)


# --- query building across any occupation ---


@pytest.mark.parametrize(
    ("answers", "prefs", "expected_keywords", "expected_loc", "expected_level"),
    [
        (
            {
                "personal": {
                    "name": "Sam Spark",
                    "email": "s@e.com",
                    "city": "Denver",
                    "state": "CO",
                },
                "fields": ["Electrical & HVAC Trades"],
                "titles": ["Journeyman Electrician", "HVAC Technician"],
                "workplace": ["On-site"],
                "experience": "mid",
            },
            None,
            ("Journeyman Electrician", "HVAC Technician"),
            "Denver, CO",
            "mid",
        ),
        (
            {
                "personal": {
                    "name": "Maya Painter",
                    "email": "m@e.com",
                    "city": "Austin",
                    "state": "TX",
                },
                "fields": ["Fine Arts & Illustration"],
                "experiences": [{"title": "Muralist", "description": "Large public murals"}],
            },
            None,
            ("Fine Arts & Illustration",),
            "Austin, TX",
            "",
        ),
        (
            {
                "fields": [],
                "experiences": [{"title": "Registered Nurse", "description": "ICU"}],
            },
            Prefs(
                home="Boston, MA", titles=("Critical Care Nurse",), workplace=frozenset({"onsite"})
            ),
            ("Critical Care Nurse",),
            "Boston, MA",
            "",
        ),
        (
            {
                "fields": ["Distributed Systems"],
                "titles": ["Staff Distributed Systems Engineer"],
                "workplace": ["Remote", "Hybrid"],
                "experience": "senior",
            },
            None,
            ("Staff Distributed Systems Engineer",),
            "",
            "senior",
        ),
    ],
)
def test_build_query_supports_any_occupation_and_level(
    answers, prefs, expected_keywords, expected_loc, expected_level
):
    q = build_query(prefs=prefs, answers=answers)
    assert q.keywords == expected_keywords
    assert q.location == expected_loc
    assert q.level == expected_level


def test_build_query_falls_back_to_experience_titles_and_extra_queries():
    q = build_query(
        answers={"experiences": [{"title": "Diesel Mechanic", "description": "Fleet repair"}]},
        extra_queries=("Heavy Equipment Technician",),
    )
    assert q.keywords == ("Diesel Mechanic", "Heavy Equipment Technician")


# --- canonical resolution and discarding unresolved hits ---


def test_discover_resolves_ats_and_career_sites_and_discards_aggregator_only_hits():
    hits = [
        # 1. Direct Greenhouse ATS URL via apply_url
        {
            "title": "HVAC Service Technician",
            "company": "Beacon Mechanical",
            "url": "https://www.indeed.com/viewjob?jk=111",
            "apply_url": "https://boards.greenhouse.io/beacon/jobs/987654",
            "location": "Denver, CO",
        },
        # 2. Direct Lever ATS URL in canonical_url
        CandidateHit(
            title="Museum Exhibition Designer",
            company="Civic Arts Studio",
            url="https://www.linkedin.com/jobs/view/222",
            canonical_url=f"https://jobs.lever.co/civicarts/{UUID}",
            location="Chicago, IL",
            aggregator="fixture",
        ),
        # 3. Direct company career site URL
        {
            "title": "ICU Registered Nurse",
            "company": "Valley Health",
            "url": "https://careers.valleyhealth.example/nursing/icu-rn-44",
            "location": "Portland, OR",
        },
        # 4. Redirect query wrapping an Ashby posting URL
        {
            "title": "Senior Systems Engineer",
            "company": "Orbit Systems",
            "url": (
                "https://www.ziprecruiter.com/clk?url="
                f"https%3A%2F%2Fjobs.ashbyhq.com%2Forbit%2F{UUID}"
            ),
            "location": "Remote",
        },
        # 5. Unresolved LinkedIn-only hit -> must be discarded
        {
            "title": "Electrician",
            "company": "Mystery Staffing",
            "url": "https://www.linkedin.com/jobs/view/999999",
            "location": "Denver, CO",
        },
        # 6. Unresolved Glassdoor-only hit -> must be discarded
        {
            "title": "Pastry Chef",
            "company": "Corner Bakery",
            "url": "https://www.glassdoor.com/job-listing/pastry-chef-JV_IC11.htm",
            "location": "Austin, TX",
        },
    ]

    adapter = FixtureAdapter("public-board", hits)
    res = discover(
        SearchQuery(keywords=("Technician", "Nurse", "Designer")),
        adapters=[adapter],
    )

    assert res.fetched == 6
    assert len(adapter.queries) == 1
    assert [d.canonical_url for d in res.discovered] == [
        "https://boards.greenhouse.io/beacon/jobs/987654",
        f"https://jobs.lever.co/civicarts/{UUID}",
        "https://careers.valleyhealth.example/nursing/icu-rn-44",
        f"https://jobs.ashbyhq.com/orbit/{UUID}",
    ]
    assert [d.resolution for d in res.discovered] == [
        "ats_posting",
        "ats_posting",
        "career_site",
        "ats_posting",
    ]
    assert res.discovered[0].job.source == "greenhouse"
    assert res.discovered[0].job.job_id == "gh:beacon:987654"
    assert res.discovered[1].job.source == "lever"
    assert res.discovered[2].job.source == "llm"
    assert res.discovered[3].job.source == "ashby"

    assert len(res.discarded) == 2
    assert [h.company for h, _ in res.discarded] == ["Mystery Staffing", "Corner Bakery"]
    assert all("aggregator" in reason for _, reason in res.discarded)


def test_discover_keeps_a_job_whose_link_starts_like_a_policy_page():
    def hit(company, url):
        return {"title": "Privacy Engineer", "company": company, "url": url, "location": "Boston"}

    kept = [
        hit("Acme", "https://careers.acme.example/careers/privacy-engineer"),
        hit(
            "Globex",
            "https://globex.wd1.myworkdayjobs.com/en-US/Careers/job/Boston/Privacy-Engineer_R1",
        ),
        hit("Cloudflare", "https://www.cloudflare.com/careers/jobs/123"),
        hit("Discord", "https://discord.com/jobs/123"),
        hit("Reddit", "https://www.reddit.com/careers/123"),
    ]
    dropped = [
        hit("Acme", "https://careers.acme.example/privacy"),
        hit("Acme", "https://careers.acme.example/privacy-policy"),
        hit("Acme", "https://careers.acme.example/terms-of-use"),
        hit("Discord", "https://discord.com/invite/jobs"),
        hit("Reddit", "https://www.reddit.com/r/jobs"),
        hit("LinkedIn", "https://www.linkedin.com/jobs/view/999999"),
    ]
    res = discover(
        SearchQuery(keywords=("Privacy",)), adapters=[FixtureAdapter("board", kept + dropped)]
    )
    assert [d.canonical_url for d in res.discovered] == [h["url"] for h in kept]
    assert [h.url for h, _ in res.discarded] == [h["url"] for h in dropped]


def test_discover_resolves_aggregator_hit_against_known_ats_board():
    board_jobs = [
        Job(
            company="",
            title="Journeyman Electrician",
            url="https://boards.greenhouse.io/beaconbuilders/jobs/555111",
            location="Denver, CO",
            description="Commercial electrical installation and maintenance.",
            source="greenhouse",
            job_id="gh:beaconbuilders:555111",
        ),
    ]
    fetched_calls: list[dict] = []

    def fake_fetch(params, queries):
        fetched_calls.append(dict(params))
        return list(board_jobs)

    fake_sources = {"greenhouse": Source("greenhouse", fake_fetch, ("board",))}
    company_sources = {"Beacon Builders": {"source": "greenhouse", "board": "beaconbuilders"}}

    adapter = FixtureAdapter(
        "indeed-feed",
        [
            {
                "title": "Journeyman Electrician",
                "company": "Beacon Builders",
                "url": "https://www.indeed.com/viewjob?jk=abc123",
                "location": "Denver, CO",
            },
            {
                "title": "Nonexistent Role",
                "company": "Beacon Builders",
                "url": "https://www.indeed.com/viewjob?jk=missing",
                "location": "Denver, CO",
            },
        ],
    )

    res = discover(
        SearchQuery(keywords=("Journeyman Electrician",)),
        adapters=[adapter],
        sources=company_sources,
        boards_map=fake_sources,
        fetch_boards=True,
    )

    assert len(fetched_calls) == 1  # cached per board across hits
    assert len(res.discovered) == 1
    hit = res.discovered[0]
    assert hit.resolution == "board_lookup"
    assert hit.canonical_url == "https://boards.greenhouse.io/beaconbuilders/jobs/555111"
    assert hit.job.job_id == "gh:beaconbuilders:555111"
    assert len(res.discarded) == 1
    assert res.discarded[0][0].title == "Nonexistent Role"


def test_discover_uses_public_page_links_and_stops_on_login_or_captcha_gates():
    pages = {
        "https://www.indeed.com/viewjob?jk=open": (
            '<html><body><a href="https://apply.workable.com/acmehvac/j/ABC123/">Apply</a>'
            "</body></html>"
        ),
        "https://www.linkedin.com/jobs/view/login": (
            '<html><body><h1>Sign in to view this job</h1><input type="password"></body></html>'
        ),
        "https://www.indeed.com/viewjob?jk=captcha": (
            "<html><title>Just a moment</title><p>Verify you are human</p></html>"
        ),
    }

    adapter = FixtureAdapter(
        "fixture",
        [
            {
                "title": "HVAC Installer",
                "company": "Acme HVAC",
                "url": "https://www.indeed.com/viewjob?jk=open",
            },
            {
                "title": "Painter",
                "company": "Studio",
                "url": "https://www.linkedin.com/jobs/view/login",
            },
            {
                "title": "Welder",
                "company": "MetalCo",
                "url": "https://www.indeed.com/viewjob?jk=captcha",
            },
        ],
    )

    res = discover(
        SearchQuery(keywords=("HVAC",)),
        adapters=[adapter],
        fetch_page=lambda url: pages.get(url, ""),
    )

    assert [d.canonical_url for d in res.discovered] == [
        "https://apply.workable.com/acmehvac/j/ABC123/"
    ]
    assert res.discovered[0].resolution == "page_link"
    assert len(res.discarded) == 2


def test_resolve_hit_discards_gate_stub_description_without_bypass():
    hit = CandidateHit(
        title="Software Engineer",
        company="Acme",
        url="https://www.linkedin.com/jobs/view/123",
        description="Please sign in to apply or complete the CAPTCHA.",
    )
    resolved, reason = resolve_hit(hit)
    assert resolved is None
    assert "blocked" in reason


def test_discover_deduplicates_handles_adapter_errors_and_filters_by_prefs():
    bad = FunctionAdapter("broken", lambda _q: (_ for _ in ()).throw(RuntimeError("HTTP 503")))
    good = FixtureAdapter(
        "good",
        [
            {
                "title": "Senior Machinist",
                "company": "Precision Works",
                "url": "https://careers.precisionworks.example/jobs/1",
                "location": "Denver, CO",
            },
            {
                "title": "Machinist",
                "company": "Precision Works",
                "url": "https://careers.precisionworks.example/jobs/2",
                "location": "Denver, CO",
            },
            # Duplicate canonical URL
            {
                "title": "Machinist",
                "company": "Precision Works",
                "url": "https://careers.precisionworks.example/jobs/2",
                "location": "Denver, CO",
            },
            # Excluded workplace when filter_prefs=True (remote vs onsite)
            {
                "title": "Machinist",
                "company": "Remote Co",
                "url": "https://careers.remoteco.example/jobs/3",
                "location": "Remote",
                "workplace": "remote",
            },
        ],
    )

    prefs = Prefs(
        home="Denver, CO",
        commute=(("A", ("Denver, CO",)),),
        titles=("Machinist",),
        workplace=frozenset({"onsite"}),
    )
    res = discover(
        prefs=prefs,
        answers={"experience": "entry", "workplace": ["On-site"]},
        adapters=[bad, good],
        filter_prefs=True,
    )

    assert res.errors == [("broken", "HTTP 503")]
    assert [j.title for j in res.jobs] == ["Machinist"]
    assert res.jobs[0].url == "https://careers.precisionworks.example/jobs/2"
    assert any("excluded level" in reason for _, reason in res.discarded)


# --- built-in public JSON & RSS adapters (mocked offline) ---


def test_builtin_public_adapters_are_mockable_and_parse_diverse_roles(monkeypatch):
    def fake_get_json(url, params=None, headers=None):
        if "themuse.com" in url:
            return {
                "results": [
                    {
                        "name": "Clinical Nurse Specialist",
                        "company": {"name": "Metro Hospital"},
                        "refs": {"landing_page": "https://www.themuse.com/jobs/metro/nurse"},
                        "locations": [{"name": "Boston, MA"}],
                        "contents": "<p>ICU nursing care.</p>",
                    }
                ]
            }
        if "arbeitnow.com" in url:
            return {
                "data": [
                    {
                        "title": "Nurse Educator",
                        "company_name": "Care Academy",
                        "url": "https://careers.careacademy.example/jobs/nurse-educator",
                        "location": "Boston, MA",
                        "description": "<p>Teach clinical nursing.</p>",
                        "remote": False,
                    }
                ]
            }
        if "remotive.com" in url:
            return {
                "jobs": [
                    {
                        "title": "Telenursing Coordinator",
                        "company_name": "TeleHealth",
                        "url": "https://remotive.com/remote-jobs/telenursing-1",
                        "candidate_required_location": "USA",
                        "description": "<p>Remote nurse triage.</p>",
                    }
                ]
            }
        raise AssertionError(f"unexpected URL {url}")

    def fake_get_text(url, params=None, headers=None):
        if "themuse.com/jobs/metro/nurse" in url:
            return (
                '<html><body><a href="https://careers.metrohospital.example/jobs/nurse">'
                "Apply on company site</a></body></html>"
            )
        if "remotive.com/remote-jobs/telenursing-1" in url:
            return (
                '<html><body><a href="https://example.org/privacy">Privacy Policy</a></body></html>'
            )
        raise AssertionError(f"unexpected page URL {url}")

    monkeypatch.setattr(http, "get_json", fake_get_json)
    monkeypatch.setattr(http, "get_text", fake_get_text)

    # Default discover() fetches public aggregator listing pages and resolves employer links.
    res = discover(
        SearchQuery(keywords=("Nurse",), location="Boston, MA"),
        adapters=[TheMuseAdapter(), ArbeitnowAdapter(), RemotiveAdapter()],
    )
    assert [j.url for j in res.jobs] == [
        "https://careers.metrohospital.example/jobs/nurse",
        "https://careers.careacademy.example/jobs/nurse-educator",
    ]
    assert len(res.discarded) == 1
    assert res.discarded[0][0].aggregator == "remotive"


def _remotive(monkeypatch, failing):
    def fake_get_json(url, params=None, headers=None):
        kw = params["search"]
        if kw in failing:
            raise http.FetchError(f"HTTP 503 for {kw}")
        job = {
            "title": f"{kw} Coordinator",
            "company_name": "Acme",
            "url": f"https://remotive.com/remote-jobs/{kw}",
            "description": f'<a href="https://careers.acme.example/jobs/{kw}">Apply</a>',
        }
        return {"jobs": [job]}

    monkeypatch.setattr(http, "get_json", fake_get_json)


def test_one_failed_remotive_keyword_keeps_the_others_hits(monkeypatch):
    _remotive(monkeypatch, {"nurse"})
    query = SearchQuery(keywords=("welder", "nurse", "tutor"))
    res = discover(query, adapters=[RemotiveAdapter()])
    assert [j.title for j in res.jobs] == ["welder Coordinator", "tutor Coordinator"]
    assert res.errors == [("remotive", "nurse: HTTP 503 for nurse")]


def test_a_remotive_search_whose_every_keyword_fails_is_one_error(monkeypatch):
    _remotive(monkeypatch, {"welder", "nurse"})
    res = discover(SearchQuery(keywords=("welder", "nurse")), adapters=[RemotiveAdapter()])
    assert res.jobs == []
    assert res.errors == [("remotive", "HTTP 503 for nurse")]


def test_another_employers_gh_jid_link_does_not_hide_the_companys_own(monkeypatch):
    page = (
        '<a href="https://careers.globex.example/jobs?gh_jid=7">Apply</a>'
        '<a href="https://careers.acme.example/jobs?gh_jid=42">Apply</a>'
    )
    resolved, reason = resolve_hit(
        {"title": "Welder", "company": "Acme", "url": "https://www.themuse.com/jobs/acme/welder"},
        sources={"Acme": {"source": "greenhouse", "board": "acmehq"}},
        fetch_page=lambda _u: page,
    )
    assert reason == ""
    assert resolved.canonical_url == "https://careers.acme.example/jobs?gh_jid=42"


def test_public_json_and_rss_adapters_offline(monkeypatch):
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Master Electrician</title>
        <company>GridCo</company>
        <link>https://jobs.lever.co/gridco/c8e7cb17-1934-499d-8f0b-7a5976a8ffd2</link>
        <location>Denver, CO</location>
        <description>Lead commercial wiring.</description>
      </item>
      <item>
        <title>Accountant</title>
        <company>LedgerCo</company>
        <link>https://www.indeed.com/viewjob?jk=skip</link>
        <description>Tax prep.</description>
      </item>
    </channel></rss>"""

    monkeypatch.setattr(http, "get_text", lambda url, params=None, headers=None: rss_xml)
    monkeypatch.setattr(
        http,
        "get_json",
        lambda url, params=None, headers=None: [
            {
                "title": "Solar Electrician",
                "company": "SunGrid",
                "url": "https://boards.greenhouse.io/sungrid/jobs/123",
            }
        ],
    )

    rss = PublicRssAdapter("trades-rss", "https://trades.example.com/jobs.rss")
    custom = PublicJsonAdapter(
        "trades-json",
        "https://api.trades.example.com/jobs",
        lambda payload, _q: payload,
    )
    res = discover(SearchQuery(keywords=("Electrician",)), adapters=[rss, custom])
    assert [j.url for j in res.jobs] == [
        f"https://jobs.lever.co/gridco/{UUID}",
        "https://boards.greenhouse.io/sungrid/jobs/123",
    ]
    assert discovery.default_adapters()  # default pluggable list is populated


def test_discover_resolves_board_url_in_apply_url_to_exact_posting_and_merges_extra_queries():
    board_jobs = [
        Job(
            company="",
            title="Solar Electrician",
            url="https://boards.greenhouse.io/sungrid/jobs/777",
            location="Phoenix, AZ",
            description="Install commercial solar arrays.",
            source="greenhouse",
            job_id="gh:sungrid:777",
        ),
    ]
    fake_sources = {"greenhouse": Source("greenhouse", lambda _p, _q: list(board_jobs), ("board",))}
    adapter = FixtureAdapter(
        "agg",
        [
            {
                "title": "Solar Electrician",
                "company": "SunGrid",
                "url": "https://www.indeed.com/viewjob?jk=agg1",
                "apply_url": "https://boards.greenhouse.io/sungrid",
            }
        ],
    )
    res = discover(
        SearchQuery(keywords=("Electrician",)),
        extra_queries=("Solar Installer",),
        adapters=[adapter],
        boards_map=fake_sources,
        fetch_boards=True,
    )
    assert adapter.queries[0].keywords == ("Electrician", "Solar Installer")
    assert len(res.discovered) == 1
    assert res.discovered[0].canonical_url == "https://boards.greenhouse.io/sungrid/jobs/777"
    assert res.discovered[0].resolution == "ats_posting"
    assert res.discovered[0].job.job_id == "gh:sungrid:777"


def test_discover_discards_policy_links_and_unknown_adapter_hosts(monkeypatch):
    pages = {
        "https://www.indeed.com/viewjob?jk=policy": (
            '<html><body><a href="https://example.org/privacy">Privacy Policy</a>'
            '<a href="https://acme.example/privacy-policy">Your Privacy Choices</a>'
            '<a href="https://twitter.com/indeed">Twitter</a></body></html>'
        ),
        "https://customboard.example/jobs/123": (
            '<html><body><a href="/privacy">Privacy</a></body></html>'
        ),
    }
    monkeypatch.setattr(http, "get_text", lambda url, params=None, headers=None: pages.get(url, ""))
    monkeypatch.setattr(
        http,
        "get_json",
        lambda url, params=None, headers=None: [
            {
                "title": "Plumber",
                "company": "PipeFlow",
                "url": "https://myfeed.example/jobs/55",
            },
            {
                "title": "Public Feed Role",
                "company": "MyFeed",
                "url": "https://myfeed.example/jobs/56",
            },
        ],
    )

    fixture = FixtureAdapter(
        "custom-agg",
        [
            {
                "title": "Electrician",
                "company": "Acme",
                "url": "https://www.indeed.com/viewjob?jk=policy",
            },
            {
                "title": "Redirected Policy",
                "company": "Acme",
                "url": "https://www.indeed.com/rc/clk?url=https%3A%2F%2Fexample.org%2Fprivacy",
            },
            {
                "title": "Machinist",
                "company": "Precision Works",
                "url": "https://customboard.example/jobs/123",
            },
        ],
    )
    feed = PublicJsonAdapter(
        "myfeed",
        "https://api.myfeed.example/jobs",
        lambda payload, _q: payload,
    )

    res = discover(SearchQuery(keywords=("Electrician",)), adapters=[fixture, feed])
    assert res.discovered == []
    assert len(res.discarded) == 5


def test_discover_keeps_only_the_hits_own_employer_among_a_pages_links(monkeypatch):
    pages = {
        "https://www.indeed.com/viewjob?jk=acme": (
            "<html><body>"
            '<a href="https://boards.greenhouse.io/globex/jobs/7">Related jobs</a>'
            '<a href="https://careers.acme.example/jobs/42">Apply</a>'
            "</body></html>"
        ),
        "https://www.indeed.com/viewjob?jk=related-only": (
            "<html><body>"
            '<a href="https://boards.greenhouse.io/globex/jobs/7">Related jobs</a>'
            '<a href="https://jobs.lever.co/initech/c8e7cb17-1934-499d-8f0b-7a5976a8ffd2">'
            "More jobs</a></body></html>"
        ),
    }
    monkeypatch.setattr(http, "get_text", lambda url, params=None, headers=None: pages.get(url, ""))
    adapter = FixtureAdapter(
        "board",
        [
            {"title": "Welder", "company": "Acme", "url": "https://www.indeed.com/viewjob?jk=acme"},
            {
                "title": "Welder",
                "company": "Acme",
                "url": "https://www.indeed.com/viewjob?jk=related-only",
            },
        ],
    )
    res = discover(SearchQuery(keywords=("Welder",)), adapters=[adapter])
    assert [j.url for j in res.jobs] == ["https://careers.acme.example/jobs/42"]
    assert [reason for _, reason in res.discarded] == ["unresolved aggregator-only URL"]

    # The same holds for a link the adapter itself names as the apply link.
    other = FixtureAdapter(
        "board",
        [
            {
                "title": "Welder",
                "company": "Acme",
                "url": "https://www.indeed.com/viewjob?jk=x",
                "apply_url": "https://boards.greenhouse.io/globex/jobs/7",
            },
            {
                "title": "Welder",
                "company": "Acme",
                "url": "https://www.indeed.com/viewjob?jk=y",
                "apply_url": "https://boards.greenhouse.io/acme/jobs/9",
            },
        ],
    )
    res = discover(SearchQuery(keywords=("Welder",)), adapters=[other])
    assert [j.url for j in res.jobs] == ["https://boards.greenhouse.io/acme/jobs/9"]
    assert len(res.discarded) == 1


def test_discover_discards_an_adapters_own_tenant_site_without_host_metadata():
    # A FunctionAdapter says nothing about its host, and "acme" is only a subdomain of it.
    feed = FunctionAdapter(
        "hiringfeed",
        lambda _q: [
            {
                "title": "Welder",
                "company": "Acme",
                "url": "https://acme.hiringfeed.example/jobs/42",
            },
            {
                "title": "Welder",
                "company": "Acme",
                "url": "https://careers.acme.example/jobs/43",
            },
        ],
    )
    res = discover(SearchQuery(keywords=("Welder",)), adapters=[feed])
    assert [j.url for j in res.jobs] == ["https://careers.acme.example/jobs/43"]
    assert len(res.discarded) == 1


def test_board_lookup_picks_the_same_titled_posting_in_the_hits_city():
    from job_pipeline import boards

    board_jobs = [
        Job(
            company="",
            title="Journeyman Electrician",
            url="https://boards.greenhouse.io/beaconbuilders/jobs/111",
            location="Austin, TX",
            description="Austin crew.",
            source="greenhouse",
            job_id="gh:beaconbuilders:111",
        ),
        Job(
            company="",
            title="Journeyman Electrician",
            url="https://boards.greenhouse.io/beaconbuilders/jobs/222",
            location="Denver, CO",
            description="Denver crew.",
            source="greenhouse",
            job_id="gh:beaconbuilders:222",
        ),
    ]
    fake_sources = {"greenhouse": Source("greenhouse", lambda _p, _q: list(board_jobs), ("board",))}
    company_sources = {"Beacon Builders": {"source": "greenhouse", "board": "beaconbuilders"}}

    def hit(jk: str, where: str, **extra) -> dict:
        return {
            "title": "Journeyman Electrician",
            "company": "Beacon Builders",
            "url": f"https://www.indeed.com/viewjob?jk={jk}",
            "location": where,
            **extra,
        }

    adapter = FixtureAdapter(
        "indeed-feed",
        [
            hit("den", "Denver, CO"),
            hit("bos", "Boston, MA"),
            hit("bos2", "Boston, MA", apply_url="https://boards.greenhouse.io/beaconbuilders"),
        ],
    )
    res = discover(
        SearchQuery(keywords=("Journeyman Electrician",)),
        adapters=[adapter],
        sources=company_sources,
        boards_map=fake_sources,
        fetch_boards=True,
        fetch_page=None,
    )

    # The Denver hit is the Denver posting, though the Austin one is listed first; it keeps
    # its own city, never the other posting's.
    assert [d.canonical_url for d in res.discovered] == [
        "https://boards.greenhouse.io/beaconbuilders/jobs/222"
    ]
    found = res.discovered[0]
    assert found.job.location == "Denver, CO"
    assert found.job.job_id == "gh:beaconbuilders:222"
    # A hit in a city where the board has no such posting stays unresolved and is discarded,
    # and so is one whose board link would otherwise stand in for the posting.
    assert sorted(h.url.rsplit("=", 1)[-1] for h, _why in res.discarded) == ["bos", "bos2"]

    # _match_on_board itself takes the hit's location.
    src, params = fake_sources["greenhouse"], {"board": "beaconbuilders"}
    title = "Journeyman Electrician"
    assert boards._match_on_board(src, params, title, None, "Austin, TX").job_id.endswith(":111")
    assert boards._match_on_board(src, params, title, None, "Denver, CO").job_id.endswith(":222")
    assert boards._match_on_board(src, params, title, None, "Boston, MA") is None
    # resolve_hit never swaps a wrong-city location in.
    job, why = resolve_hit(
        CandidateHit(
            title=title,
            company="Beacon Builders",
            url="https://www.indeed.com/viewjob?jk=sea",
            location="Seattle, WA",
            aggregator="indeed-feed",
        ),
        sources=company_sources,
        boards_map=fake_sources,
        fetch_boards=True,
    )
    assert job is None and why


# --- links that don't open their posting ---


def test_discover_leaves_out_a_hit_whose_link_does_not_open_its_posting(monkeypatch):
    """A careers page the hit resolved to isn't the posting, nor is a link nothing answers."""
    asked = []

    def problem(job, *, listed=False):
        asked.append((job.url, listed))
        return "" if job.url.endswith("/2") else link_check.OTHER_PAGE

    monkeypatch.setattr(link_check, "problem", problem)
    hits = [
        {
            "title": f"Electrician {n}",
            "company": "Beacon Mechanical",
            "url": f"https://www.indeed.com/viewjob?jk={n}",
            "apply_url": f"https://boards.greenhouse.io/beaconmechanical/jobs/{n}",
        }
        for n in (1, 2)
    ]
    res = discover(
        SearchQuery(keywords=("Electrician",)),
        adapters=[FixtureAdapter("fixture", hits)],
        fetch_boards=False,
    )
    assert [j.title for j in res.jobs] == ["Electrician 2"]
    assert [(h.title, why) for h, why in res.discarded] == [
        ("Electrician 1", link_check.OTHER_PAGE)
    ]
    # the aggregator named the links: no board listed them, so each must be confirmed
    assert sorted(asked) == [
        ("https://boards.greenhouse.io/beaconmechanical/jobs/1", False),
        ("https://boards.greenhouse.io/beaconmechanical/jobs/2", False),
    ]


def test_discover_trusts_the_board_that_listed_a_hit(monkeypatch):
    asked = []
    monkeypatch.setattr(
        link_check, "problem", lambda job, *, listed=False: asked.append((job.url, listed)) or ""
    )
    posted = Job("", "Electrician", "https://beacon.com/jobs/7", source="fake", job_id="fake:7")
    res = discover(
        SearchQuery(keywords=("Electrician",)),
        adapters=[
            FixtureAdapter(
                "fixture",
                [{"title": "Electrician", "company": "Beacon", "url": "https://indeed.com/x"}],
            )
        ],
        sources={"Beacon": {"source": "fake"}},
        boards_map={"fake": Source("fake", lambda params, queries: [posted], ())},
        fetch_page=None,
    )
    assert [j.url for j in res.jobs] == ["https://beacon.com/jobs/7"]
    assert asked == [("https://beacon.com/jobs/7", True)]


# --- The Muse: hits listing several cities ---


def _muse_hit(monkeypatch, *cities):
    item = {
        "name": "Clinical Nurse",
        "company": {"name": "Metro Hospital"},
        "refs": {"landing_page": "https://www.themuse.com/jobs/metro/nurse"},
        "locations": [{"name": city} for city in cities],
        "contents": "<p>ICU nursing care.</p>",
    }
    monkeypatch.setattr(
        http, "get_json", lambda url, params=None, headers=None: {"results": [item]}
    )


@pytest.mark.parametrize("city", ["New York, NY", "Chicago, IL"])
def test_muse_hit_in_two_cities_matches_the_company_posting_in_either(monkeypatch, city):
    _muse_hit(monkeypatch, "New York, NY", "Chicago, IL")
    url = "https://boards.greenhouse.io/metrohospital/jobs/555"
    postings = [
        Job(
            company="",
            title="Clinical Nurse",
            url=url,
            location=city,
            source="greenhouse",
            job_id="gh:metrohospital:555",
        )
    ]
    res = discover(
        SearchQuery(keywords=("Nurse",)),
        adapters=[TheMuseAdapter()],
        sources={"Metro Hospital": {"source": "greenhouse", "board": "metrohospital"}},
        boards_map={"greenhouse": Source("greenhouse", lambda *_: list(postings), ("board",))},
        fetch_page=None,
    )
    assert [j.url for j in res.jobs] == [url]


@pytest.mark.parametrize(
    ("cities", "kept"),
    [
        (("London, United Kingdom", "Chicago, IL"), True),
        (("Chicago, IL", "London, United Kingdom"), True),
        (("London, United Kingdom", "Paris, France"), False),
    ],
)
def test_muse_hit_in_two_cities_is_filtered_on_both(monkeypatch, cities, kept):
    _muse_hit(monkeypatch, *cities)
    res = discover(
        SearchQuery(keywords=("Nurse",)),
        prefs=Prefs(home="Chicago, IL", filter_countries=frozenset({"US"})),
        adapters=[TheMuseAdapter()],
        fetch_page=lambda _url: (
            '<a href="https://careers.metrohospital.example/jobs/nurse">Apply on company site</a>'
        ),
        filter_prefs=True,
    )
    assert bool(res.jobs) is kept


@pytest.mark.parametrize(
    "keyword, title, kept",
    [
        ("C++ Developer", "C++ Developer", True),
        ("C++ Developer", "C# Developer", False),
        ("C# Developer", "C++ Developer", False),
        ("C Developer", "C Developer", True),
        ("C Developer", "C++ Developer", False),
        ("Инженер-программист", "Инженер-программист", True),
        ("データエンジニア", "【東京】データエンジニア募集", True),
        ("データエンジニア", "看護師", False),
        ("इंजीनियर", "इंजीनियर", True),
        ("匠", "匠", True),
        ("Cafe Manager", "Cafe\u0301 Manager", True),
        ("R&D Engineer", "Research and Development Engineer", True),  # "R" and "D" say too little
        ("Electrician", "Electricians", True),
    ],
)
def test_a_feed_keeps_the_postings_that_name_a_keyword(monkeypatch, keyword, title, kept):
    link = "https://acme.example/careers/1"
    feed = f"<rss><channel><item><title>{title}</title><link>{link}</link></item></channel></rss>"
    monkeypatch.setattr(http, "get_text", lambda *a, **k: feed)
    hits = PublicRssAdapter("feed", "https://feed.example/rss").search(
        SearchQuery(keywords=(keyword,))
    )
    assert [h.title for h in hits] == ([title] if kept else [])

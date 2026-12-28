"""Meta's careers site, from fake pages shaped as its own are (checked live)."""

import json
import threading
from datetime import date, timedelta

import pytest

from job_pipeline import cli, file_lock, http, posting_cache, scan
from job_pipeline.http import FetchError
from job_pipeline.models import Company, Job
from job_pipeline.qualify import unmet
from job_pipeline.sources import Listing, Source, meta, parse_link


def items(*lines):
    return [{"item": line, "sub_items": []} for line in lines]


def posting(title="ML Engineer", places=("Springfield, IL",), country="US", **kw):
    data = {
        "id": "1",
        "title": title,
        "locations": list(places),
        "description": json.dumps({"__html": "<span>Build models &amp; tools.</span>"}),
        "responsibilities": items("Train them"),
        "minimum_qualifications": items("Bachelor's degree"),
        "preferred_qualifications": items("8+ years of experience"),
        "public_compensation": [
            {
                "has_equity": True,
                "compensation_amount_minimum": "$122,000/year",
                "compensation_amount_maximum": "$180,000/year",
                "country_code": "US",
            }
        ],
        **kw,
    }
    ld = json.dumps({"jobLocation": [{"address": {"addressCountry": country}}]})
    return f'<script>{ld}</script><script>{{"xcp_requisition_job_description":{json.dumps(data)}}}'


CLOSED = '<title>Meta Careers</title>{"xcp_requisition_job_description":null}'
LOGIN = "<title>Log in</title>"


class Site:
    """The site's sitemap and pages; asked is every posting page read, in order."""

    def __init__(self, monkeypatch, pages):
        self.pages, self.asked, self.sitemap = pages, [], None
        monkeypatch.setattr(meta, "get_text", self.get)

    def get(self, url):
        if url == meta.SITEMAP:
            if self.sitemap is not None:
                return self.sitemap
            return "".join(f"<url><loc>{meta._url(n)}</loc></url>" for n in self.pages)
        number = url.rstrip("/").rsplit("/", 1)[-1]
        self.asked.append(number)
        page = self.pages[number]
        if isinstance(page, Exception):
            raise page
        return page


def cache_file():
    return cli.postings_folder() / "meta.json"


def age(days, *numbers):
    """Make cached postings look read that many days ago."""
    data = json.loads(cache_file().read_text(encoding="utf-8"))
    for n in numbers:
        data["postings"][n]["read"] = (date.today() - timedelta(days)).isoformat()
    cache_file().write_text(json.dumps(data), encoding="utf-8")


def test_a_posting_has_its_places_pay_and_text(monkeypatch):
    Site(monkeypatch, {"1": posting(places=["Remote, US", "Springfield, IL"]), "2": CLOSED})
    jobs = meta.fetch({}, ["ignored"])
    [job] = jobs
    assert (job.job_id, job.title) == ("meta:1", "ML Engineer")
    assert job.url == "https://www.metacareers.com/profile/job_details/1/"
    assert [job.location, *job.extra_locations] == ["Remote, US", "Springfield, IL"]
    assert (job.countries, job.workplace) == (["US"], "")  # an office is a choice too
    [pay] = job.pays
    assert (pay.min, pay.max, pay.interval, pay.has_equity) == (122000, 180000, "year", True)
    assert job.description.startswith("Build models & tools.\nResponsibilities\n- Train them")
    assert jobs.partial == ""


def test_only_minimum_qualifications_count_against_a_person(monkeypatch):
    years = posting(minimum_qualifications=items("6+ years of experience"))
    Site(monkeypatch, {"1": posting(), "2": years})
    preferred, required = meta.fetch({}, [])
    assert unmet(preferred.description, "entry", "B.S.") == ""
    assert unmet(required.description, "entry", "B.S.")


def test_remote_only_and_foreign_pay(monkeypatch):
    pay = [{"compensation_amount_minimum": "$1/year", "compensation_amount_maximum": "$2/year",
            "country_code": "CA"}]  # fmt: skip
    Site(monkeypatch, {"1": posting(places=["Remote, US"], public_compensation=pay)})
    [job] = meta.fetch({}, [])
    assert (job.workplace, job.pays) == ("remote", [])


def test_a_second_scan_reads_only_new_pages_and_drops_unlisted_ones(monkeypatch):
    site = Site(monkeypatch, {"1": posting(), "2": CLOSED, "3": posting()})
    meta.fetch({}, [])
    del site.pages["3"]
    site.pages["4"] = posting("AI Engineer")
    site.asked.clear()
    assert [j.job_id for j in meta.fetch({}, [])] == ["meta:1", "meta:4"]
    assert site.asked == ["4"]
    assert set(json.loads(cache_file().read_text(encoding="utf-8"))["postings"]) == {"1", "2", "4"}


def test_old_pages_are_read_again_oldest_first_and_only_so_many(monkeypatch):
    site = Site(monkeypatch, {n: posting() for n in "1234"})
    meta.fetch({}, [])
    age(meta.REREAD_DAYS, "1", "2")
    age(meta.REREAD_DAYS + 5, "3")
    monkeypatch.setattr(meta, "MAX_REREADS", 2)
    site.asked.clear()
    site.pages["3"] = CLOSED
    site.pages["1"] = FetchError("HTTP 503", 503)  # it still has what it said before
    jobs = meta.fetch({}, [])
    assert sorted(site.asked) == ["1", "3"]
    assert [j.job_id for j in jobs] == ["meta:1", "meta:2", "meta:4"]
    assert jobs.partial == ""


@pytest.mark.parametrize("page", [LOGIN, FetchError("HTTP 403", 403), FetchError("HTTP 429", 429)])
def test_a_refusal_stops_the_scan_and_the_next_one_carries_on(monkeypatch, page):
    monkeypatch.setattr(meta, "SAVE_EVERY", 2)
    pages = {str(n): posting() for n in range(1, 9)}
    site = Site(monkeypatch, {**pages, "3": page})
    with pytest.raises(FetchError):
        meta.fetch({}, [])
    assert set(site.asked) <= {"1", "2", "3", "4"}
    site.pages, site.asked = pages, []
    assert len(meta.fetch({}, [])) == 8
    assert not {"1", "2"} & set(site.asked)


def test_a_few_unreadable_pages_make_a_partial_result_and_many_a_failure(monkeypatch):
    down = FetchError("HTTP 503", 503)
    site = Site(monkeypatch, {"1": posting(), "2": down})
    jobs = meta.fetch({}, [])
    assert len(jobs) == 1 and jobs.partial == "partial: 1 of 2 postings couldn't be read"
    site.pages |= {str(n): down for n in range(3, 20)}
    with pytest.raises(FetchError, match="carries on"):
        meta.fetch({}, [])


def test_an_empty_board_is_a_changed_site(monkeypatch):
    site = Site(monkeypatch, {"1": CLOSED})
    with pytest.raises(FetchError):
        meta.fetch({}, [])
    site.sitemap = LOGIN
    with pytest.raises(FetchError):
        meta.fetch({}, [])


def test_a_damaged_cache_is_read_again(monkeypatch):
    Site(monkeypatch, {"1": posting()})
    cache_file().parent.mkdir(parents=True)
    for text in ("{", "[]", '{"version": 1, "postings": {"1": {"read": "x", "job": null}}}'):
        cache_file().write_text(text, encoding="utf-8")
        assert len(meta.fetch({}, [])) == 1


def test_a_scan_waits_for_the_one_reading_the_board(monkeypatch):
    Site(monkeypatch, {"1": posting()})
    monkeypatch.setattr(meta, "WAIT", 0.05)
    cache_file().parent.mkdir(parents=True)
    with file_lock.locked(cache_file()), pytest.raises(FetchError, match="Another scan"):
        meta.fetch({}, [])


def test_the_cache_is_the_servers_whatever_account_a_run_is_for(monkeypatch, tmp_path):
    shared = cli._server_shared()[cli.POSTINGS_VAR]
    monkeypatch.setenv("JOB_PIPELINE_RUNS", str(tmp_path / "account" / "runs"))
    monkeypatch.setenv(cli.POSTINGS_VAR, shared)
    with posting_cache.held("meta", 1):
        pass
    assert str(cli.postings_folder()) == shared and not (tmp_path / "account").exists()


def test_read_one_tells_a_closed_posting_from_a_changed_site(monkeypatch):
    site = Site(monkeypatch, {"1": posting()})
    job = Job("Meta", "", "", source="meta", job_id="meta:1")
    assert meta.read_one(job, {}, True)[0].title == "ML Engineer"
    site.pages["1"] = CLOSED
    assert meta.read_one(job, {}, False) == (None, None)
    for page in (LOGIN, '{"xcp_requisition_job_description":{"id":"1"}}'):
        site.pages["1"] = page
        with pytest.raises(FetchError):
            meta.read_one(job, {}, False)


@pytest.mark.parametrize(
    ("url", "job_id"),
    [
        ("https://www.metacareers.com/profile/job_details/700077/", "meta:700077"),
        ("https://www.metacareers.com/jobs/700077", "meta:700077"),
        ("https://www.metacareers.com/jobs/x", None),
        ("https://www.metacareers.com/jobsearch/", None),
        ("https://www.metacareers.com.evil.example/jobs/1", None),
    ],
)
def test_links(url, job_id):
    found = parse_link(url)
    assert (found and (found.source, found.job_id)) == (job_id and ("meta", job_id))


def test_at_most_two_requests_to_the_site_are_open_at_once(monkeypatch):
    third = threading.Event()
    with http._turn("https://www.metacareers.com/a"), http._turn("https://metacareers.com/b"):

        def ask():
            with http._turn("https://www.metacareers.com/c"):
                third.set()

        thread = threading.Thread(target=ask)
        thread.start()
        assert not third.wait(0.1)
    thread.join(5)
    assert third.is_set()


def test_a_partial_board_says_so_and_is_not_ticked(monkeypatch, tmp_path):
    fetch = lambda params, queries: Listing([], "partial: 1 of 2 postings couldn't be read")  # noqa: E731
    monkeypatch.setattr(scan, "registry", lambda: {"acme": Source("acme", fetch, ())})
    assert scan.scan_company(Company("Acme", source="acme"), None).partial

    checklist = tmp_path / "companies.md"
    checklist.write_text("## Tech\n- [ ] Acme\n", encoding="utf-8")
    sources = tmp_path / "sources.yaml"
    sources.write_text("Acme:\n  source: acme\n", encoding="utf-8")
    summary = tmp_path / "summary.json"
    cli.main(["scan", "--companies", str(checklist), "--sources", str(sources), "--llm", "none",
              "--db", str(tmp_path / "jobs.db"), "--summary", str(summary)])  # fmt: skip
    assert "- [ ] Acme" in checklist.read_text(encoding="utf-8")
    [row] = json.loads(summary.read_text(encoding="utf-8"))["companies"]
    assert row["message"] == "0 jobs (partial: 1 of 2 postings couldn't be read)"

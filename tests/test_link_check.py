"""Whether a job's link opens its posting, against a real server on localhost."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from job_pipeline import http, link_check
from job_pipeline.db import ENTERED_MANUAL
from job_pipeline.link_check import CLOSED, MISSING, OTHER_PAGE, UNREADABLE, problem
from job_pipeline.models import Job
from job_pipeline.sources import ashby, registry

POSTING = """<html><head><title>{0} - Acme Careers</title></head>
<body><h1>{0}</h1><p>Build things.</p></body></html>"""
SEARCH = """<html><head><title>Jobs search - Acme Careers</title></head>
<body><h1>Open roles</h1><ul><li>ML Engineer</li><li>AI Engineer</li></ul></body></html>"""


class Site:
    """Pages by path: (status, html), or a redirect to another path."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.pages: dict[str, tuple[int, str]] = {}
        self.asked: list[str] = []


@pytest.fixture
def site(monkeypatch, localhost_is_public):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            served.asked.append(self.path)
            status, body = served.pages.get(self.path, (404, "gone"))
            self.send_response(status)
            if status in (301, 302):
                self.send_header("Location", body)
                body = ""
            data = body.encode()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args) -> None:
            pass

    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    served = Site(f"http://127.0.0.1:{server.server_port}")
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield served
    server.shutdown()
    server.server_close()


def ai_job(site, path="/jobs/1", title="ML Engineer"):
    """A job an AI found by browsing: nothing but its link says it exists."""
    return Job("Acme", title, site.url + path, source="llm", job_id="llm:1")


def board_job(site, path="/jobs/700077", title="ML Engineer"):
    """A job its board's own listing has, with the board's id for it. The id is six digits so
    that it can't also turn up in the test server's random port."""
    return Job("Acme", title, site.url + path, source="greenhouse", job_id="gh:acme:700077")


def test_a_page_that_names_the_job_passes(site):
    site.pages["/jobs/1"] = (200, POSTING.format("ML Engineer"))
    assert problem(ai_job(site)) == ""


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_page_fails_even_when_the_board_lists_the_job(site, status):
    site.pages["/jobs/1"] = site.pages["/jobs/700077"] = (status, "gone")
    assert problem(ai_job(site)) == MISSING
    assert problem(board_job(site), listed=True) == MISSING


@pytest.mark.parametrize(
    ("path", "asked"),
    [
        ("/jobs/ingénieur", "/jobs/ing%C3%A9nieur"),
        ("/jobs/ML Engineer", "/jobs/ML%20Engineer"),
        ("/jobs?title=ML Ingénieur", "/jobs?title=ML%20Ing%C3%A9nieur"),
        ("/jobs/ing%C3%A9nieur 1?a=b%20c+d", "/jobs/ing%C3%A9nieur%201?a=b%20c+d"),
    ],
)
def test_a_link_with_a_raw_accent_or_space_is_opened_as_a_browser_would(site, path, asked):
    site.pages[asked] = (200, POSTING.format("ML Engineer"))
    assert problem(ai_job(site, path)) == ""
    assert site.asked == [asked]


@pytest.mark.parametrize("path", ["/jobs/\n1", "/jobs/1\r\nX-A: é", "/jobs/\t1", "/jobs/\x7f1"])
def test_a_malformed_link_still_fails_without_being_asked_for(site, path):
    assert problem(ai_job(site, path)) == MISSING
    assert problem(board_job(site, path), listed=True) == MISSING
    assert site.asked == []


def test_a_search_page_that_only_lists_the_title_fails(site):
    """Google's dead links open its search page, whose results may name the job."""
    site.pages["/jobs/1"] = (200, SEARCH)
    assert problem(ai_job(site)) == OTHER_PAGE


def test_a_page_for_another_job_fails(site):
    site.pages["/jobs/1"] = (200, POSTING.format("Account Executive"))
    assert problem(ai_job(site)) == OTHER_PAGE


def test_a_numbered_level_is_not_mistaken_for_the_next_one(site):
    site.pages["/jobs/1"] = (200, POSTING.format("Software Engineer III"))
    assert problem(ai_job(site, title="Software Engineer II")) == OTHER_PAGE


@pytest.mark.parametrize(
    "head",
    [
        "<title>Acme</title><meta property='og:title' content='R&amp;D Engineer, Caf&eacute;'>",
        "<title>Acme</title><meta name='twitter:title' content='R&amp;D Engineer, Cafe'>",
        "<title>Cafe: R&amp;D engineer | Acme</title>",
    ],
)
def test_the_title_is_read_from_the_head_whatever_its_case_accents_or_order(site, head):
    site.pages["/jobs/1"] = (200, f"<html><head>{head}</head><body><div id=app></div></body>")
    assert problem(ai_job(site, title="R&D Engineer, Café")) == ""


def test_a_note_in_brackets_the_page_leaves_out_is_ignored(site):
    site.pages["/jobs/1"] = (200, POSTING.format("ML Engineer"))
    assert problem(ai_job(site, title="ML Engineer (Remote, US)")) == ""


def test_a_heading_with_markup_inside_is_read_whole(site):
    site.pages["/jobs/1"] = (200, "<title>Acme</title><h1><span>ML</span> <b>Engineer</b></h1>")
    assert problem(ai_job(site)) == ""


EXPIRED = (
    '<div ph-page-state="expired" class="{}"><div><p>Sorry</p></div>'
    "<p>This job is no longer available.</p></div><p>Apply now.</p>"
)


def test_a_closed_notice_the_page_keeps_hidden_doesnt_close_the_job(site):
    """Phenom's careers sites (MITRE's) hold one in every open posting's page."""
    site.pages["/jobs/1"] = (200, POSTING.format("ML Engineer") + EXPIRED.format("hide view"))
    assert problem(ai_job(site)) == ""


@pytest.mark.parametrize(
    "after", [EXPIRED.format("view"), EXPIRED.format("hide") + "<p>This job has expired.</p>"]
)
def test_a_closed_notice_the_page_shows_still_closes_it(site, after):
    site.pages["/jobs/1"] = (200, POSTING.format("ML Engineer") + "\n" + after)
    assert problem(ai_job(site)) == CLOSED


def test_a_closed_posting_fails(site):
    page = POSTING.format("ML Engineer") + "<p>This job is no longer accepting applications.</p>"
    site.pages["/jobs/1"] = (200, page)
    assert problem(ai_job(site)) == CLOSED


@pytest.mark.parametrize(
    "text",
    [
        "Applications are accepted until the position has been filled.",
        "This position will remain open until it has been filled.",
        "Applications are accepted until the position is closed.",
        "If the position has been filled, we will let you know.",
        "We accept applications until the Senior Machine Learning Engineer role has been filled.",
        "This job stays up until the position (Req 1234) has been filled.",
        "We interview until all 5 candidates are met and the position has been filled.",
        "Once this job posting has closed, we will contact every applicant.",
        "We reply as soon as the role is closed.",
        "Apply until such time as the vacancy has been filled.",
        "We will tell you when the job is no longer available.",
        "After the position has been filled, we delete your data.",
        "Unless the role has been filled, we reply within a week.",
        "Applications are accepted until\nthe position has been filled.",
        "This posting stays up until the job is closed or the position has been filled.",
        "This position is open until filled.",
    ],
)
def test_a_closing_still_to_come_does_not_close_the_job(site, text):
    site.pages["/jobs/1"] = (200, POSTING.format("ML Engineer") + f"<p>{text}</p>")
    assert problem(ai_job(site)) == ""


@pytest.mark.parametrize(
    "text",
    [
        "This position has been filled.",
        "This job has expired.",
        "This posting is closed. If you like, see our other roles.",
        "This job is no longer available when viewed from this link.",
        "Sorry if this link brought you here but the position has been filled.",
        "If you are seeing this page the job has expired.",
        "If you applied, thank you: this role has been filled.",
        "We will write when similar work comes up as this position has been filled.",
        "This job was open until 5 June and has now expired.",
        "Apply until 31 December This job has expired.",
        "Apply until December 31 This job has expired.",
        "Open until filled This job has expired.",
        "Open until filled - this job has expired.",
        "Open until filled</p><p>This job has expired.",
        "Applications are accepted until the position has been filled.</p><p>This job has expired.",
        "This position has been filled.</p><p>Applications are accepted until the job is closed.",
        "This job stays open until it has been filled, and it is now closed.",
    ],
)
def test_a_real_closed_notice_still_closes_the_job(site, text):
    site.pages["/jobs/1"] = (200, POSTING.format("ML Engineer") + f"<p>{text}</p>")
    assert problem(ai_job(site)) == CLOSED


@pytest.mark.parametrize("status", [403, 429, 503])
def test_a_page_that_cannot_be_read_fails_only_without_a_board_behind_it(site, status):
    """Workday rate-limits a scan: its own listing, read a moment ago, still vouches."""
    site.pages["/jobs/1"] = site.pages["/jobs/700077"] = (status, "no")
    assert problem(ai_job(site)) == UNREADABLE
    assert problem(board_job(site), listed=True) == ""


def test_a_robot_check_is_unreadable_not_another_page(site):
    """IBM answers a scan with one (and a 2xx), so the report shouldn't blame the link."""
    check = "<h1>JavaScript is disabled</h1><p>We need to verify that you're not a robot.</p>"
    site.pages["/jobs/1"] = site.pages["/jobs/700077"] = (200, check)
    assert problem(ai_job(site)) == UNREADABLE
    assert problem(board_job(site), listed=True) == ""


def test_a_listed_job_whose_page_needs_javascript_passes(site):
    """CoreWeave's and Amazon's pages name the job only once their scripts run."""
    site.pages["/jobs/700077"] = (200, "<title>Acme</title><div id=root></div>")
    assert problem(board_job(site), listed=True) == ""


def test_a_listed_job_whose_link_moves_but_keeps_its_id_passes(site):
    site.pages["/jobs/700077"] = (302, "/en/jobs/700077?from=board")
    site.pages["/en/jobs/700077?from=board"] = (200, "<title>Acme</title>")
    assert problem(board_job(site), listed=True) == ""


def test_a_listed_job_whose_link_falls_back_to_the_openings_page_fails(site):
    site.pages["/jobs/700077"] = (302, "/open-roles?error=true")
    site.pages["/open-roles?error=true"] = (200, SEARCH)
    assert problem(board_job(site), listed=True) == OTHER_PAGE


def test_a_listed_job_whose_link_moves_to_a_page_naming_it_passes(site):
    """Databricks sends ?gh_jid= links to an address with no id in it."""
    site.pages["/jobs/700077"] = (302, "/careers/ml-engineer")
    site.pages["/careers/ml-engineer"] = (200, POSTING.format("ML Engineer"))
    assert problem(board_job(site), listed=True) == ""


def test_an_endless_redirect_is_unreadable(site):
    """JPMorgan's site loops for a client that keeps no cookies."""
    site.pages["/jobs/700077"] = (302, "/jobs/700077")
    assert problem(board_job(site), listed=True) == ""
    assert problem(ai_job(site, "/jobs/700077")) == UNREADABLE


@pytest.mark.parametrize(
    "url", ["", "ftp://x.com/1", "http://[bad", "file:///etc/passwd", "http://127.0.0.1/jobs/1"]
)
def test_a_link_that_is_no_public_web_address_is_never_asked_for(url, monkeypatch):
    monkeypatch.setattr(link_check, "get_page", lambda url: pytest.fail(f"asked for {url}"))
    assert problem(Job("Acme", "ML Engineer", url), listed=True) == MISSING


# --- check_saved: the links of jobs already on the board, checked again on request ---


class Clock:
    """A fake clock for Pace: sleeping moves it on, and every sleep is recorded."""

    def __init__(self) -> None:
        self.now, self.slept = 100.0, []

    def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds


@pytest.fixture
def checking(monkeypatch):
    """The real link check, which conftest's links_open stands in for everywhere else."""
    monkeypatch.setattr(link_check, "problem", problem)


def no_pace() -> link_check.Pace:
    return link_check.Pace(sleep=lambda s: None)


def saved(site, id_, path, title="ML Engineer", **kw):
    """A decoded DB row as JobDB.list gives it: an AI-found job unless kw says otherwise."""
    row = {"id": id_, "company": "Acme", "title": title, "url": site.url + path, "source": "llm"}
    return row | {"job_id": f"llm:{id_}", "status": "new", "packet": "", "removed": ""} | kw


def test_pace_spaces_requests_to_each_host_and_slows_down_for_workday():
    clock = Clock()
    pace = link_check.Pace(gap=1.0, clock=lambda: clock.now, sleep=clock.sleep)
    pace.wait("https://jobs.example.com/1")
    pace.wait("https://other.example.org/1")  # another host waits for nothing
    pace.wait("https://jobs.example.com/2")
    assert clock.slept == [1.0]
    pace.wait("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1")
    pace.wait("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/2")
    assert clock.slept == [1.0, 4.0]


def test_check_saved_finds_the_dead_links_and_tells_them_apart_from_unchecked(site, checking):
    site.pages["/jobs/1"] = (200, POSTING.format("ML Engineer"))
    site.pages["/jobs/2"] = (200, SEARCH)  # Google's "Job not found" falls back to search
    site.pages["/jobs/3"] = (503, "busy")
    rows = [saved(site, 1, "/jobs/1"), saved(site, 2, "/jobs/2"), saved(site, 3, "/jobs/3"),
            saved(site, 4, "/jobs/4")]  # fmt: skip
    seen = []
    got = link_check.check_saved(rows, {}, pace=no_pace(), done=seen.append)
    assert [(c.id, c.problem) for c in got] == [
        (1, ""),
        (2, OTHER_PAGE),
        (3, UNREADABLE),
        (4, MISSING),
    ]
    assert [c.dead for c in got] == [False, True, False, True]
    assert seen == got


def test_check_saved_never_touches_a_started_removed_or_linkless_job(site, checking):
    rows = [
        saved(site, 1, "/jobs/1", status="applied"),
        saved(site, 2, "/jobs/2", packet="acme-ml-engineer"),
        saved(site, 3, "/jobs/3", removed="2026-12-01"),
        saved(site, 4, "/jobs/4") | {"url": ""},
    ]
    assert link_check.check_saved(rows, {}, pace=no_pace()) == []
    assert site.asked == []


def test_a_posting_its_board_still_lists_is_kept_though_its_page_cant_be_read(
    site, checking, monkeypatch
):
    """A saved job has no fresh listing behind it: its board is asked whether it still has it."""
    asked = []

    def still_listed(row, entry, listings=None):
        asked.append((row["id"], entry))
        return row["id"] == 1

    monkeypatch.setattr(link_check.posting, "still_listed", still_listed)
    site.pages["/jobs/700077"] = site.pages["/jobs/700078"] = (429, "slow down")
    entry = {"source": "greenhouse", "board": "acme"}
    rows = [
        saved(site, 1, "/jobs/700077", source="greenhouse", job_id="gh:acme:700077"),
        saved(site, 2, "/jobs/700078", source="greenhouse", job_id="gh:acme:700078"),
    ]
    got = link_check.check_saved(rows, {"ACME": entry}, pace=no_pace())
    assert [(c.id, c.problem) for c in got] == [(1, ""), (2, UNREADABLE)]
    assert asked == [(1, entry), (2, entry)]


def test_a_page_that_only_embeds_the_posting_is_good_only_while_the_board_has_it(
    site, checking, monkeypatch
):
    """Saronic's own page answers 200 for any id, and never names the job itself."""
    live, gone = "700077aa", "700078aa"
    page = "/careers/joblistings?ashby_jid="
    site.pages[page + live] = site.pages[page + gone] = (200, "<title>Open Roles</title>")

    def reply(url, body):
        posting_id = body["variables"]["jobPostingId"]
        found = {"id": posting_id, "title": "ML Engineer", "descriptionHtml": "<p>Build.</p>"}
        return {"data": {"jobPosting": found if posting_id == live else None}}

    monkeypatch.setattr(ashby, "post_json", reply)
    entry = {"source": "ashby", "org": "acme", "job_link": site.url + page + "{id}"}
    rows = [
        saved(site, i, page + id_, source="ashby", job_id=f"ashby:acme:{id_}")
        for i, id_ in enumerate((live, gone), 1)
    ]
    got = link_check.check_saved(rows, {"Acme": entry}, pace=no_pace())
    assert [(c.id, c.problem) for c in got] == [(1, ""), (2, OTHER_PAGE)]


def test_a_hand_added_company_site_link_is_good_only_while_ashby_lists_it(
    site, checking, monkeypatch
):
    """The person's link is all that ties the job to its board: it has no board id stored."""
    live, gone = "c8e7cb17-1934-499d-8f0b-7a5976a8ffd2", "0b6f3f5e-58a1-4c39-a2c4-9d2c7a1e5f00"
    page = "/careers/joblistings?ashby_jid="
    site.pages[page + live] = site.pages[page + gone] = (200, "<title>Open Roles</title>")

    def reply(url, body):
        assert body["variables"]["organizationHostedJobsPageName"] == "acme"
        posting_id = body["variables"]["jobPostingId"]
        found = {"id": posting_id, "title": "ML Engineer", "descriptionHtml": "<p>Build.</p>"}
        return {"data": {"jobPosting": found if posting_id == live else None}}

    monkeypatch.setattr(ashby, "post_json", reply)
    entry = {"source": "ashby", "org": "acme", "job_link": site.url + page + "{id}"}
    rows = [
        saved(site, i, page + id_, source="manual", job_id="", entered=ENTERED_MANUAL)
        for i, id_ in enumerate((live, gone), 1)
    ]
    got = link_check.check_saved(rows, {"Acme": entry}, pace=no_pace())
    assert [(c.id, c.problem) for c in got] == [(1, ""), (2, OTHER_PAGE)]


# Every board that can be asked about a saved job: its sources.yaml entry and the job's id there.
BOARDS = {
    "amazon": ({}, "amazon:700077"),
    "apple": ({}, "apple:700077"),
    "ashby": ({"org": "acme"}, "ashby:acme:700077"),
    "eightfold": ({"base": "https://acme.example", "domain": "acme.com"}, "ef:acme.com:700077"),
    "google": ({}, "google:700077"),
    "greenhouse": ({"board": "acme"}, "gh:acme:700077"),
    "ibm": ({}, "ibm:700077"),
    "lever": ({"site": "acme"}, "lever:acme:700077"),
    "microsoft": ({}, "microsoft:700077"),
    "meta": ({}, "meta:700077"),
    "oracle_hcm": ({"host": "acme.example", "site": "CX_1"}, "ohcm:acme:700077"),
    "phenom": ({"host": "acme.example", "path": "us/en"}, "phenom:acme.example:700077"),
    "smartrecruiters": ({"company": "acme"}, "sr:acme:700077"),
    "workable": ({"account": "acme"}, "workable:acme:700077"),
    "workday": (
        {"host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "careers"},
        "wd:acme:/job/700077",
    ),
}
ASKED_FOR_ONE = sorted(set(BOARDS) - {"amazon"})  # Amazon's postings are only in its search
SCRIPTED = "<title>Careers</title>"  # a page that names its job only once its scripts run


def check_on_board(site, monkeypatch, source, reply):
    """The check of one job saved from source, whose board gives every request this reply."""

    def request(url, *args, **kwargs):
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(http, "_request", request)
    params, job_id = BOARDS[source]
    row = saved(site, 1, "/jobs/700077", source=source, job_id=job_id)
    entry = {"source": source, **params}
    [checked] = link_check.check_saved([row], {"Acme": entry}, pace=no_pace())
    return checked


def test_every_source_has_a_board_to_check():
    assert set(BOARDS) == set(registry())


@pytest.mark.parametrize("source", sorted(BOARDS))
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(http.FetchError("HTTP 429", 429), id="429"),
        pytest.param(http.FetchError("HTTP 503", 503), id="503"),
        pytest.param(http.FetchError("Could not reach it"), id="no answer"),
        pytest.param(b"<html>Down for maintenance</html>", id="not JSON"),
    ],
)
def test_a_link_is_not_dead_when_its_board_couldnt_be_asked(
    site, checking, monkeypatch, source, reply
):
    site.pages["/jobs/700077"] = (200, SCRIPTED)
    checked = check_on_board(site, monkeypatch, source, reply)
    assert (checked.problem, checked.dead) == (UNREADABLE, False)


@pytest.mark.parametrize("source", ASKED_FOR_ONE)
@pytest.mark.parametrize("status", [404, 410])
def test_a_link_is_dead_when_its_board_says_the_posting_is_gone(
    site, checking, monkeypatch, source, status
):
    site.pages["/jobs/700077"] = (200, SCRIPTED)
    gone = http.FetchError(f"HTTP {status}", status)
    checked = check_on_board(site, monkeypatch, source, gone)
    assert (checked.problem, checked.dead) == (OTHER_PAGE, True)


@pytest.mark.parametrize(
    ("page", "found"),
    [
        ((200, POSTING.format("ML Engineer")), ""),
        ((200, POSTING.format("ML Engineer") + "This job is no longer available."), UNREADABLE),
        ((404, "gone"), MISSING),
        ((410, "gone"), MISSING),
    ],
)
def test_the_page_speaks_for_itself_when_the_board_couldnt_be_asked(
    site, checking, monkeypatch, page, found
):
    """Only a missing page is proof enough without the board: it knows better than a phrase."""
    site.pages["/jobs/700077"] = page
    down = http.FetchError("HTTP 503", 503)
    assert check_on_board(site, monkeypatch, "greenhouse", down).problem == found


def test_check_saved_paces_each_request_to_a_site(site, checking):
    site.pages["/jobs/1"] = site.pages["/jobs/2"] = (200, POSTING.format("ML Engineer"))
    clock = Clock()
    pace = link_check.Pace(gap=2.0, clock=lambda: clock.now, sleep=clock.sleep)
    link_check.check_saved([saved(site, 1, "/jobs/1"), saved(site, 2, "/jobs/2")], {}, pace=pace)
    assert clock.slept == [2.0]  # no board to ask: one request each, two seconds apart

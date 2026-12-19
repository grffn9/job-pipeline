"""Whether a job's link opens its posting, against a real server on localhost."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from job_pipeline import http, link_check
from job_pipeline.link_check import CLOSED, MISSING, OTHER_PAGE, UNREADABLE, problem
from job_pipeline.models import Job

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
def site(monkeypatch):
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
    monkeypatch.setattr(link_check, "is_public_url", lambda url: True)  # localhost isn't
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


def test_a_closed_posting_fails(site):
    page = POSTING.format("ML Engineer") + "<p>This job is no longer accepting applications.</p>"
    site.pages["/jobs/1"] = (200, page)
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

"""`job-scan add`: entering one job by hand, or a file of links. No test here reads the network,
runs an LLM or agent CLI, or touches the real database: everything lives in tmp_path."""

import pytest

from job_scan import manual, posting
from job_scan.http import FetchError


@pytest.mark.parametrize(
    "text",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "ftp://example.com/job",
        "https://",
        "not a link",
        "https://example.com/a b",
        "https://[bad",
    ],
)
def test_a_link_must_be_a_web_address(text):
    with pytest.raises(manual.EntryError, match="http"):
        manual.clean_link(text)


def test_a_web_address_is_kept_and_a_blank_link_is_allowed():
    assert manual.clean_link("  https://example.com/jobs/1?src=x ") == (
        "https://example.com/jobs/1?src=x"
    )
    assert manual.clean_link("HTTP://example.com/1") == "HTTP://example.com/1"
    assert manual.clean_link("   ") == ""


LONG_POSTING = " ".join(["Build and ship production machine learning systems."] * 8)


def test_a_readable_link_gives_the_posting_text(monkeypatch):
    monkeypatch.setattr(posting, "get_text", lambda url: f"<main><p>{LONG_POSTING}</p></main>")
    assert manual.read_link("https://example.com/1") == LONG_POSTING


@pytest.mark.parametrize("page", ["<p>Enable JavaScript to view this job.</p>", ""])
def test_a_page_too_short_to_be_a_posting_reads_as_nothing(monkeypatch, page):
    monkeypatch.setattr(posting, "get_text", lambda url: page)
    assert manual.read_link("https://example.com/1") == ""


def test_a_link_that_fails_reads_as_nothing(monkeypatch):
    def fail(url):
        raise FetchError("HTTP 403")

    monkeypatch.setattr(posting, "get_text", fail)
    assert manual.read_link("https://example.com/1") == ""


def test_no_link_reads_as_nothing_without_a_request(monkeypatch):
    monkeypatch.setattr(posting, "get_text", lambda url: pytest.fail("no request expected"))
    assert manual.read_link("") == ""


def test_a_links_file_skips_blanks_comments_and_repeats():
    text = (
        "\ufeff# jobs to look at\n\n"
        "https://example.com/1\r\n"
        "  https://example.com/2  \n"
        "https://example.com/1\n"
        "   # indented comment\n"
    )
    assert manual.parse_links(text) == ["https://example.com/1", "https://example.com/2"]

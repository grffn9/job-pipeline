"""`job-scan add`: entering one job by hand, or a file of links. No test here reads the network,
runs an LLM or agent CLI, or touches the real database: everything lives in tmp_path."""

import json

import pytest

from job_scan import llm, manual, posting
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


class FakeLLM:
    """Plays llm.Chain for read_posting: a canned answer, or an error to raise."""

    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply or {}, error, 0

    def run(self, prompt, web=False):
        self.calls += 1
        if self.error:
            raise llm.LLMError(self.error)
        return json.dumps(self.reply)


def test_a_draft_takes_the_ai_fields_and_the_link():
    backend = FakeLLM({"company": "Acme", "title": "ML Engineer", "location": "Boston, MA"})
    job, note = manual.draft("https://example.com/1", LONG_POSTING, backend)
    assert (job.company, job.title, job.location) == ("Acme", "ML Engineer", "Boston, MA")
    assert (job.url, note) == ("https://example.com/1", "")


def test_the_rules_win_over_the_ai_where_they_can_tell():
    text = (
        "Base salary: $120,000 - $150,000 per year. Applications close December 1, 2026. "
        "An active TS/SCI clearance is required at start. Please include a cover letter."
    )
    backend = FakeLLM(
        {
            "company": "Acme",
            "deadline": "2030-01-01",
            "clearance": "none",
            "materials": ["Resume", "Transcript"],
            "pay": {"min": 900000, "max": 950000, "currency": "USD", "interval": "year"},
        }
    )
    job, _ = manual.draft("", text, backend)
    assert (job.pay.min, job.pay.max) == (120000, 150000)
    assert job.deadline == "2026-12-01"
    assert job.clearance == "active"
    assert job.materials == ["Resume", "Cover Letter", "Transcript"]  # the AI's only adds


def test_the_rules_still_fill_a_draft_when_the_ai_fails_or_is_off():
    text = "Base salary: $120,000 - $150,000 per year. Please include a cover letter."
    failed, note = manual.draft("", text, FakeLLM(error="no CLI"))
    assert (failed.company, failed.pay.min) == ("", 120000)
    assert "no CLI" in note
    off, note = manual.draft("", text, None)
    assert (off.materials, note) == (["Resume", "Cover Letter"], "")


def test_no_text_means_no_ai_call():
    backend = FakeLLM({"company": "Acme"})
    job, _ = manual.draft("https://example.com/1", "", backend)
    assert (backend.calls, job.company, job.materials) == (0, "", ["Resume"])


def test_a_draft_passes_on_that_the_text_is_not_a_posting():
    with pytest.raises(llm.NotAPosting):
        manual.draft("", "Sign in to continue.", FakeLLM({"is_posting": False}))

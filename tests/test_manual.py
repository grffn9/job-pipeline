"""`job-scan add`: entering one job by hand, or a file of links. No test here reads the network,
runs an LLM or agent CLI, or touches the real database: everything lives in tmp_path."""

import json
from types import SimpleNamespace

import pytest

from job_scan import agent, apply, cli, llm, manual, posting
from job_scan.db import MANUAL_LABEL, JobDB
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


# --- the guided command ---

LINK = "https://example.com/jobs/1"


@pytest.fixture
def adding(tmp_path, monkeypatch):
    """A scripted terminal (answers), a fake page and AI, and apply.build faked: nothing here
    runs a CLI or reads the network."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(tmp_path / "bin" / name))
    (tmp_path / "resume").mkdir()
    monkeypatch.setenv("JOB_SCAN_RESUME_DIR", str(tmp_path / "resume"))
    monkeypatch.setenv("JOB_SCAN_APPLICATIONS", str(tmp_path / "apps"))
    (tmp_path / "sources.yaml").write_text("{}\n", encoding="utf-8")
    ns = SimpleNamespace(
        tmp=tmp_path,
        db=tmp_path / "jobs.db",
        apps=tmp_path / "apps",
        answers=[],
        prompts=[],
        pages={LINK: LONG_POSTING},
        ai=FakeLLM(
            {
                "company": "Acme",
                "title": "ML Engineer",
                "location": "Boston, MA",
                "category": "ML Engineer",
            }
        ),
        built=[],
    )

    def fake_input(prompt=""):
        ns.prompts.append(prompt)
        if not ns.answers:
            raise EOFError
        answer = ns.answers.pop(0)
        if answer is KeyboardInterrupt:
            raise KeyboardInterrupt
        return answer

    def fake_build(db, row, entry, **kw):
        ns.built.append(row["id"])
        name = apply.packet_for(row)
        return apply.Outcome(row["id"], "built", name, files=[f"{name}_Resume.docx"])

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(manual, "interactive", lambda: True)
    monkeypatch.setattr(posting, "get_text", lambda url: ns.pages.get(url, ""))
    monkeypatch.setattr(
        llm, "posting_chain", lambda spec, model=None: None if spec == "none" else ns.ai
    )
    monkeypatch.setattr(apply, "build", fake_build)
    return ns


def run_add(ns, *argv):
    return cli.main(["add", *argv, "--db", str(ns.db), "--sources", str(ns.tmp / "sources.yaml")])


def only_row(ns):
    with JobDB(ns.db, create=False) as db:
        (row,) = db.list()
    return row


def test_the_guided_flow_offers_the_draft_and_takes_corrections(adding, capsys):
    adding.answers = [LINK, "", "Staff-free ML Engineer", "", "Applied ML", "n"]
    assert run_add(adding) == 0
    row = only_row(adding)
    assert (row["company"], row["title"]) == ("Acme", "Staff-free ML Engineer")
    assert (row["locations"], row["category"]) == (["Boston, MA"], "Applied ML")
    assert (row["url"], row["status"], row["learned_via"]) == (LINK, "new", MANUAL_LABEL)
    assert any("Company [Acme]" in p for p in adding.prompts)
    assert any("Title [ML Engineer]" in p for p in adding.prompts)
    assert f"Saved as job #{row['id']}" in capsys.readouterr().out
    saved = adding.apps / apply.packet_for(row) / apply.DESCRIPTION
    assert LONG_POSTING in saved.read_text(encoding="utf-8")
    assert "job-scan: fetched" in saved.read_text(encoding="utf-8")


def test_an_unreadable_link_asks_for_the_posting_and_keeps_the_paste(adding, capsys):
    adding.pages = {}
    adding.answers = [LINK, "First paragraph.", "", LONG_POSTING, "END", "", "", "", "", "n"]
    assert run_add(adding) == 0
    assert "Paste the posting" in capsys.readouterr().out
    row = only_row(adding)
    assert row["company"] == "Acme"
    saved = (adding.apps / apply.packet_for(row) / apply.DESCRIPTION).read_text(encoding="utf-8")
    assert f"First paragraph.\n\n{LONG_POSTING}" in saved
    assert "job-scan: fetched" not in saved  # yours: apply keeps it


def test_a_paste_that_arrives_as_one_multi_line_answer_is_kept(adding):
    adding.pages = {}
    adding.answers = [LINK, f"First paragraph.\n{LONG_POSTING}\nEND", "", "", "", "", "n"]
    assert run_add(adding) == 0
    row = only_row(adding)
    saved = (adding.apps / apply.packet_for(row) / apply.DESCRIPTION).read_text(encoding="utf-8")
    assert f"First paragraph.\n{LONG_POSTING}" in saved and "END" not in saved


def test_a_paste_too_short_to_use_is_asked_for_again(adding, capsys):
    adding.pages = {}
    adding.answers = [LINK, "Too short.", "END", LONG_POSTING, "END", "", "", "", "", "n"]
    assert run_add(adding) == 0
    assert "too short" in capsys.readouterr().out
    row = only_row(adding)
    saved = (adding.apps / apply.packet_for(row) / apply.DESCRIPTION).read_text(encoding="utf-8")
    assert LONG_POSTING in saved and "Too short." not in saved


def test_the_posting_can_be_skipped_and_the_job_typed_in(adding):
    adding.pages = {}
    adding.answers = [LINK, "", "Acme", "ML Engineer", "", "", "n"]
    assert run_add(adding) == 0
    assert adding.ai.calls == 0
    row = only_row(adding)
    assert (row["company"], row["title"], row["materials"]) == ("Acme", "ML Engineer", "Resume")
    assert not (adding.apps / apply.packet_for(row) / apply.DESCRIPTION).exists()


def test_no_link_goes_straight_to_the_paste(adding):
    adding.answers = ["", LONG_POSTING, "END", "", "", "", "", "n"]
    assert run_add(adding) == 0
    assert only_row(adding)["url"] == ""


def test_a_page_that_is_not_a_posting_asks_for_the_paste(adding, capsys):
    adding.ai = FakeLLM({"is_posting": False})
    adding.answers = [LINK, LONG_POSTING, "END", "Acme", "ML Engineer", "", "", "n"]
    assert run_add(adding) == 0
    assert "doesn't look like a job posting" in capsys.readouterr().out
    row = only_row(adding)
    saved = (adding.apps / apply.packet_for(row) / apply.DESCRIPTION).read_text(encoding="utf-8")
    assert "job-scan: fetched" not in saved  # the page's text was replaced by the paste


def test_an_ai_failure_falls_back_to_typing_the_details(adding, capsys):
    adding.ai = FakeLLM(error="no CLI")
    adding.answers = [LINK, "Acme", "ML Engineer", "", "", "n"]
    assert run_add(adding) == 0
    assert "AI autofill didn't work (no CLI)" in capsys.readouterr().out
    assert only_row(adding)["company"] == "Acme"

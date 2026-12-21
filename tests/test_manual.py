"""`job-pipeline add`: entering one job by hand, or a file of links. No test here reads the network,
runs an LLM or agent CLI, or touches the real database: everything lives in tmp_path."""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from job_pipeline import agent, apply, cli, llm, manual, posting
from job_pipeline.db import ENTERED_MANUAL, JobDB
from job_pipeline.http import FetchError
from job_pipeline.models import Job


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
    assert manual.read_link("https://example.com/1").text == LONG_POSTING


@pytest.mark.parametrize("page", ["<p>Enable JavaScript to view this job.</p>", ""])
def test_a_page_too_short_to_be_a_posting_reads_as_nothing(monkeypatch, page):
    monkeypatch.setattr(posting, "get_text", lambda url: page)
    assert manual.read_link("https://example.com/1").text == ""


def test_a_link_that_fails_reads_as_nothing(monkeypatch):
    def fail(url):
        raise FetchError("HTTP 403")

    monkeypatch.setattr(posting, "get_text", fail)
    assert manual.read_link("https://example.com/1").text == ""


def test_no_link_reads_as_nothing_without_a_request(monkeypatch):
    monkeypatch.setattr(posting, "get_text", lambda url: pytest.fail("no request expected"))
    assert manual.read_link("").text == ""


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

    def run(self, prompt, web=False, task=None):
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


def test_a_draft_reads_the_postings_job_security_signal():
    assert manual.draft("", "This is a 6-month contract role.", None)[0].stability == -1
    assert manual.draft("", "A permanent, full-time position.", None)[0].stability == 1
    assert manual.draft("", "Build agents.", None)[0].stability == 0


def test_a_draft_scores_the_benefits_the_posting_lists():
    text = "Medical and dental insurance, a 401(k) match and paid time off."
    assert manual.draft("", text, None)[0].benefits == 3
    assert manual.draft("", "Build agents.", None)[0].benefits == 0


def test_a_draft_keeps_the_culture_the_ai_read_and_none_without_it():
    text = "Pair with a mentor from day one."
    assert manual.draft("", text, FakeLLM({"company": "Acme", "culture": 3}))[0].culture == 3
    assert manual.draft("", text, None)[0].culture == 0


def test_a_draft_scores_the_growth_signals_the_posting_lists():
    text = "Join our new grad program with a dedicated mentor and a learning stipend."
    assert manual.draft("", text, None)[0].growth == 3
    assert manual.draft("", "Join a growth-stage startup.", None)[0].growth == 0


def test_a_draft_scores_how_the_posting_leans_on_balance():
    assert manual.draft("", "Flexible hours, core hours 10-3.", None)[0].balance == 2
    assert manual.draft("", "Fast-paced, with an on-call rotation.", None)[0].balance == -2
    assert manual.draft("", "Build agents.", None)[0].balance == 0


def test_no_text_means_no_ai_call():
    backend = FakeLLM({"company": "Acme"})
    job, _ = manual.draft("https://example.com/1", "", backend)
    assert (backend.calls, job.company, job.materials) == (0, "", ["Resume"])


def test_a_draft_passes_on_that_the_text_is_not_a_posting():
    with pytest.raises(llm.NotAPosting):
        manual.draft("", "Sign in to continue.", FakeLLM({"is_posting": False}))


class Rater(FakeLLM):
    """Plays llm.Chain for read_posting (the canned reply) and rate_mission (score, or
    mission_error to raise), keeping each mission prompt."""

    def __init__(self, reply=None, error=None, score=4, mission_error=None):
        super().__init__(reply, error)
        self.score, self.mission_error, self.mission_prompts = score, mission_error, []

    def run(self, prompt, web=False, task=None):
        if task != "mission":
            return super().run(prompt, web, task)
        self.mission_prompts.append(prompt)
        if self.mission_error:
            raise llm.LLMError(self.mission_error)
        return json.dumps([{"id": 0, "mission": self.score}])


CAUSES = "climate and clean energy"


def test_a_job_is_rated_against_the_causes_from_its_posting():
    job, backend = Job("Acme", "ML Engineer", LINK), Rater(score=5)
    manual.rate_mission(job, "We build grid-scale batteries.", CAUSES, backend)
    assert job.mission == 5
    (prompt,) = backend.mission_prompts
    assert CAUSES in prompt and "grid-scale batteries" in prompt and "ML Engineer at Acme" in prompt


def test_a_rated_job_records_the_causes_it_was_rated_against():
    job = Job("Acme", "ML Engineer", LINK)
    manual.rate_mission(job, "We build grid-scale batteries.", CAUSES, Rater(score=5))
    assert job.mission_causes == llm.causes_key(CAUSES)  # a rescan with these causes keeps it


@pytest.mark.parametrize("causes, ai", [("", True), (CAUSES, False), ("   ", True)])
def test_no_causes_or_no_ai_leaves_mission_with_no_signal(causes, ai):
    job, backend = Job("Acme", "ML Engineer", LINK), Rater()
    manual.rate_mission(job, LONG_POSTING, causes, backend if ai else None)
    assert (job.mission, backend.mission_prompts) == (0, [])


def test_a_failed_rating_leaves_mission_with_no_signal():
    job = Job("Acme", "ML Engineer", LINK)
    manual.rate_mission(job, LONG_POSTING, CAUSES, Rater(mission_error="quota"))
    assert job.mission == 0


def test_a_rating_without_a_posting_goes_on_the_company_and_title():
    job, backend = Job("Acme", "ML Engineer", LINK, description=""), Rater(score=2)
    manual.rate_mission(job, "", CAUSES, backend)
    assert job.mission == 2 and "ML Engineer at Acme" in backend.mission_prompts[0]


# --- the guided command ---

LINK = "https://example.com/jobs/1"


@pytest.fixture
def adding(tmp_path, monkeypatch):
    """A scripted terminal (answers), a fake page and AI, and apply.build faked: nothing here
    runs a CLI or reads the network."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(tmp_path / "bin" / name))
    (tmp_path / "resume").mkdir()
    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(tmp_path / "resume"))
    monkeypatch.setenv("JOB_PIPELINE_APPLICATIONS", str(tmp_path / "apps"))
    monkeypatch.setenv("JOB_PIPELINE_RUNS", str(tmp_path / "runs"))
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
        llm,
        "posting_chain",
        lambda spec, model=None, ledger=None: None if spec == "none" else ns.ai,
    )
    monkeypatch.setattr(apply, "build", fake_build)
    return ns


def run_add(ns, *argv):
    return cli.main(["add", *argv, "--db", str(ns.db), "--sources", str(ns.tmp / "sources.yaml")])


def only_row(ns):
    with JobDB(ns.db, create=False) as db:
        (row,) = db.list()
    return row


def with_causes(ns, causes=CAUSES):
    """A prefs file naming these causes, as --prefs flags."""
    prefs = ns.tmp / "prefs.yaml"
    prefs.write_text(f"mission: {causes!r}\n" if causes else "{}\n", encoding="utf-8")
    return ["--prefs", str(prefs)]


def test_add_rates_the_new_jobs_mission_fit_against_the_causes(adding):
    adding.ai = Rater({"company": "Acme", "title": "ML Engineer"}, score=4)
    adding.answers = [LINK, "", "", "", "", "n"]
    assert run_add(adding, *with_causes(adding)) == 0
    row = only_row(adding)
    assert (row["mission"], row["mission_causes"]) == (4, llm.causes_key(CAUSES))
    (prompt,) = adding.ai.mission_prompts
    assert CAUSES in prompt and LONG_POSTING[:200] in prompt


@pytest.mark.parametrize("flags, causes", [([], ""), (["--llm", "none"], CAUSES)])
def test_add_without_causes_or_ai_saves_the_job_with_no_mission_signal(adding, flags, causes):
    adding.ai = Rater({"company": "Acme", "title": "ML Engineer"})
    adding.answers = [LINK, "Acme", "ML Engineer", "", "", "n"]
    assert run_add(adding, *flags, *with_causes(adding, causes)) == 0
    assert only_row(adding)["mission"] == 0 and adding.ai.mission_prompts == []


def test_add_saves_the_job_when_rating_its_mission_fails(adding):
    adding.ai = Rater({"company": "Acme", "title": "ML Engineer"}, mission_error="quota")
    adding.answers = [LINK, "", "", "", "", "n"]
    assert run_add(adding, *with_causes(adding)) == 0
    row = only_row(adding)
    assert (row["company"], row["mission"]) == ("Acme", 0)


class CultureAI(FakeLLM):
    """Drafts a posting (the canned reply) and scores its company's own pages with company, or
    fails that task when company is None, keeping each of its prompts."""

    def __init__(self, reply, company):
        super().__init__(reply)
        self.company, self.culture_prompts = company, []

    def run(self, prompt, web=False, task=None):
        if task != "company_culture":
            return super().run(prompt, web, task)
        assert web
        self.culture_prompts.append(prompt)
        if self.company is None:
            raise llm.LLMError("quota")
        return json.dumps({"culture": self.company})


@pytest.mark.parametrize(
    "own, company, saved, asked", [(0, 3, 3, 1), (1, 3, 1, 0), (0, None, 0, 1)]
)
def test_an_added_job_with_no_culture_signal_takes_its_companys(adding, own, company, saved, asked):
    adding.ai = CultureAI({"company": "Acme", "title": "ML Engineer", "culture": own}, company)
    adding.answers = [LINK, "Acme Robotics", "", "", "", "n"]
    assert run_add(adding) == 0
    assert only_row(adding)["culture"] == saved  # the posting's own score wins
    assert len(adding.ai.culture_prompts) == asked
    for prompt in adding.ai.culture_prompts:  # the corrected name, and never the posting
        assert "Acme Robotics" in prompt and LONG_POSTING[:40] not in prompt


def test_add_without_the_ai_asks_nothing_of_the_companys_culture(adding):
    adding.ai = CultureAI({}, 3)
    adding.answers = [LINK, "Acme", "ML Engineer", "", "", "n"]
    assert run_add(adding, "--llm", "none") == 0
    assert only_row(adding)["culture"] == 0 and adding.ai.culture_prompts == []
    assert not (adding.tmp / "runs" / "companies.json").exists()


def test_the_guided_flow_offers_the_draft_and_takes_corrections(adding, capsys):
    adding.answers = [LINK, "", "Staff-free ML Engineer", "", "Applied ML", "n"]
    assert run_add(adding) == 0
    row = only_row(adding)
    assert (row["company"], row["title"]) == ("Acme", "Staff-free ML Engineer")
    assert (row["locations"], row["category"]) == (["Boston, MA"], "Applied ML")
    assert (row["url"], row["status"], row["entered"]) == (LINK, "new", ENTERED_MANUAL)
    assert any("Company [Acme]" in p for p in adding.prompts)
    assert any("Title [ML Engineer]" in p for p in adding.prompts)
    assert f"Saved as job #{row['id']}" in capsys.readouterr().out
    saved = adding.apps / apply.packet_for(row) / apply.DESCRIPTION
    assert LONG_POSTING in saved.read_text(encoding="utf-8")
    assert "job-pipeline: fetched" in saved.read_text(encoding="utf-8")


def test_an_unreadable_link_asks_for_the_posting_and_keeps_the_paste(adding, capsys):
    adding.pages = {}
    adding.answers = [LINK, "First paragraph.", "", LONG_POSTING, "END", "", "", "", "", "n"]
    assert run_add(adding) == 0
    assert "Paste the posting" in capsys.readouterr().out
    row = only_row(adding)
    assert row["company"] == "Acme"
    saved = (adding.apps / apply.packet_for(row) / apply.DESCRIPTION).read_text(encoding="utf-8")
    assert f"First paragraph.\n\n{LONG_POSTING}" in saved
    assert "job-pipeline: fetched" not in saved  # yours: apply keeps it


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
    assert "job-pipeline: fetched" not in saved  # the page's text was replaced by the paste


def test_an_ai_failure_falls_back_to_typing_the_details(adding, capsys):
    adding.ai = FakeLLM(error="no CLI")
    adding.answers = [LINK, "Acme", "ML Engineer", "", "", "n"]
    assert run_add(adding) == 0
    assert "AI autofill didn't work (no CLI)" in capsys.readouterr().out
    assert only_row(adding)["company"] == "Acme"


def saved_job(ns, url="https://example.com/other"):
    with JobDB(ns.db) as db:
        return db.add_manual(Job("Acme", "ML Engineer", url), "2026-11-20")[0]


def test_a_link_already_saved_shows_that_job_and_asks_nothing_more(adding, capsys):
    job_id = saved_job(adding, LINK)
    adding.answers = [LINK]
    assert run_add(adding) == 0
    out = capsys.readouterr().out
    assert f"Already saved as job #{job_id}" in out and f"job-pipeline apply {job_id}" in out
    assert adding.ai.calls == 0 and len(adding.prompts) == 1 and adding.built == []


def test_the_same_company_and_title_adds_no_row_and_writes_no_posting(adding, capsys):
    job_id = saved_job(adding)
    adding.answers = [LINK, "", "", "", ""]
    assert run_add(adding) == 0
    assert f"Already saved as job #{job_id}" in capsys.readouterr().out
    assert only_row(adding)["url"] == "https://example.com/other"
    assert not adding.apps.exists() and adding.built == []


@pytest.mark.parametrize("answer, builds", [("", True), ("y", True), ("YES", True), ("n", False)])
def test_the_packet_is_offered_after_saving(adding, capsys, answer, builds):
    adding.answers = [LINK, "", "", "", "", answer]
    assert run_add(adding) == 0
    assert any("Build application packet now? [Y/n]" in p for p in adding.prompts)
    assert adding.built == ([1] if builds else [])
    if not builds:
        assert "job-pipeline apply 1" in capsys.readouterr().out


def test_the_apply_flags_skip_the_question(adding):
    adding.answers = ["", "", "", ""]
    assert run_add(adding, LINK, "--apply") == 0
    assert adding.built == [1]
    assert not any("Build application packet" in p for p in adding.prompts)
    adding.built.clear()
    adding.answers = ["Beta", "Data Engineer", "", ""]
    adding.pages["https://example.com/jobs/2"] = LONG_POSTING
    assert run_add(adding, "https://example.com/jobs/2", "--no-apply") == 0
    assert adding.built == []
    assert not any("Build application packet" in p for p in adding.prompts)


def test_a_failed_build_keeps_the_job_and_reports_it(adding, monkeypatch, capsys):
    monkeypatch.setattr(
        apply, "build", lambda db, row, entry, **kw: apply.Outcome(row["id"], "failed", "x", "bad")
    )
    adding.answers = [LINK, "", "", "", ""]
    assert run_add(adding, "--apply") == 1
    assert only_row(adding)["status"] == "new"
    assert "1 failed" in capsys.readouterr().out


def test_flags_alone_add_a_job_without_a_terminal(adding, monkeypatch):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    argv = [LINK, "--company", "Acme", "--title", "ML Engineer", "--category", "Anything"]
    assert run_add(adding, *argv, "--llm", "none") == 0
    assert adding.prompts == [] and adding.built == []
    row = only_row(adding)
    assert (row["company"], row["category"]) == ("Acme", "Anything")


def test_the_ai_draft_is_enough_without_a_terminal(adding, monkeypatch):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    assert run_add(adding, LINK) == 0
    assert adding.prompts == [] and only_row(adding)["title"] == "ML Engineer"


@pytest.mark.parametrize(
    "argv, missing",
    [
        ([LINK, "--title", "ML Engineer"], "--company"),
        ([LINK, "--company", "Acme"], "--title"),
        ([], "--company"),
    ],
)
def test_missing_details_without_a_terminal_are_an_error(
    adding, monkeypatch, capsys, argv, missing
):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    assert run_add(adding, *argv, "--llm", "none") == 2
    assert missing in capsys.readouterr().out
    assert adding.prompts == [] and not adding.db.exists()


def test_an_unsafe_link_is_refused_before_anything_is_saved(adding, capsys):
    assert run_add(adding, "file:///etc/passwd", "--company", "Acme", "--title", "X") == 2
    assert "Not a web link" in capsys.readouterr().out and not adding.db.exists()


def test_a_posting_file_is_saved_as_yours(adding, monkeypatch):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    path = adding.tmp / "posting.txt"
    path.write_text(LONG_POSTING, encoding="utf-16")
    assert run_add(adding, "--posting-file", str(path)) == 0
    row = only_row(adding)
    saved = (adding.apps / apply.packet_for(row) / apply.DESCRIPTION).read_text(encoding="utf-8")
    assert LONG_POSTING in saved and "job-pipeline: fetched" not in saved


@pytest.mark.parametrize("content", [None, "Too short."])
def test_a_bad_posting_file_is_an_error(adding, capsys, content):
    path = adding.tmp / "posting.txt"
    if content:
        path.write_text(content, encoding="utf-8")
    assert run_add(adding, "--posting-file", str(path)) == 2
    assert "posting" in capsys.readouterr().out and not adding.db.exists()


def test_ctrl_c_before_saving_writes_nothing(adding, capsys):
    adding.answers = [LINK, KeyboardInterrupt]
    assert run_add(adding) == 130
    assert "nothing saved" in capsys.readouterr().out.lower()
    assert not adding.db.exists() and not adding.apps.exists()


def test_ctrl_c_at_the_packet_question_keeps_the_job_unbuilt(adding, capsys):
    adding.answers = [LINK, "", "", "", "", KeyboardInterrupt]
    assert run_add(adding) == 0
    assert only_row(adding)["status"] == "new" and adding.built == []
    assert "job-pipeline apply 1" in capsys.readouterr().out


def test_input_ending_at_the_link_question_stops_cleanly(adding, capsys):
    adding.answers = ["not a link"]  # then end of input: this must not ask forever
    assert run_add(adding) == 2
    assert "nothing saved" in capsys.readouterr().out and not adding.db.exists()


TWO_CITY_PAY = (
    f"{LONG_POSTING}\nSalary ranges:\n"
    "Seattle, WA: $143,700 - $180,000 per year\n"
    "New York, NY: $158,100 - $198,000 per year\n"
)


def test_a_location_flag_picks_that_places_pay(adding, monkeypatch):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    adding.pages[LINK] = TWO_CITY_PAY
    adding.ai = FakeLLM({"company": "Acme", "title": "ML Engineer", "location": "Seattle, WA"})
    assert run_add(adding, LINK, "--location", "New York, NY") == 0
    row = only_row(adding)
    assert row["locations"] == ["New York, NY"] and row["pay"]["min"] == 158100


def test_a_typed_location_correction_picks_that_places_pay(adding):
    adding.pages[LINK] = TWO_CITY_PAY
    adding.ai = FakeLLM({"company": "Acme", "title": "ML Engineer", "location": "Seattle, WA"})
    adding.answers = [LINK, "", "", "New York, NY", "", "n"]
    assert run_add(adding) == 0
    assert only_row(adding)["pay"]["min"] == 158100


def test_keeping_the_drafted_location_keeps_its_pay(adding):
    adding.pages[LINK] = TWO_CITY_PAY
    adding.ai = FakeLLM({"company": "Acme", "title": "ML Engineer", "location": "Seattle, WA"})
    adding.answers = [LINK, "", "", "", "", "n"]
    assert run_add(adding) == 0
    assert only_row(adding)["pay"]["min"] == 143700


# --- a file of links ---

GOOD_1, GOOD_2 = "https://example.com/jobs/1", "https://example.com/jobs/2"
UNREADABLE = "https://example.com/jobs/gone"


class TwoJobs(FakeLLM):
    """A different job for each posting read."""

    def run(self, prompt, web=False, task=None):
        self.calls += 1
        return json.dumps({"company": "Acme", "title": f"ML Engineer {self.calls}"})


@pytest.fixture
def batch(adding, monkeypatch):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    adding.ai = TwoJobs()
    adding.pages = {GOOD_1: LONG_POSTING, GOOD_2: LONG_POSTING}
    adding.file = adding.tmp / "links.txt"
    adding.file.write_text(
        f"# to apply to\n{GOOD_1}\nfile:///etc/passwd\n{UNREADABLE}\n{GOOD_2}\n", encoding="utf-8"
    )
    return adding


def test_a_batch_saves_good_links_reports_bad_ones_and_exits_with_an_error(batch, capsys):
    assert run_add(batch, "--file", str(batch.file), "--category", "Any label") == 1
    out = capsys.readouterr().out
    assert "Not a web link" in out and UNREADABLE in out
    assert "Done: 2 added, 0 already saved, 2 failed." in out
    with JobDB(batch.db, create=False) as db:
        rows = db.list()
    assert sorted(r["url"] for r in rows) == [GOOD_1, GOOD_2]
    assert {r["category"] for r in rows} == {"Any label"}
    assert batch.prompts == [] and batch.built == []
    for row in rows:
        assert (batch.apps / apply.packet_for(row) / apply.DESCRIPTION).is_file()


class TwoRatedJobs(TwoJobs):
    """TwoJobs, each also rated 3 against the causes."""

    def run(self, prompt, web=False, task=None):
        if task == "mission":
            return json.dumps([{"id": 0, "mission": 3}])
        return super().run(prompt, web, task)


def test_a_batch_rates_each_added_jobs_mission_fit(batch):
    batch.ai = TwoRatedJobs()
    batch.file.write_text(f"{GOOD_1}\n{GOOD_2}\n", encoding="utf-8")
    assert run_add(batch, "--file", str(batch.file), *with_causes(batch)) == 0
    with JobDB(batch.db, create=False) as db:
        assert [r["mission"] for r in db.list()] == [3, 3]


def test_a_batch_reads_each_companys_culture_once(batch):
    class TwoJobsOneCompany(TwoJobs):
        asked = 0

        def run(self, prompt, web=False, task=None):
            if task == "company_culture":
                self.asked += 1
                return json.dumps({"culture": 3})
            return super().run(prompt, web, task)

    batch.ai = TwoJobsOneCompany()
    batch.file.write_text(f"{GOOD_1}\n{GOOD_2}\n", encoding="utf-8")
    assert run_add(batch, "--file", str(batch.file)) == 0
    with JobDB(batch.db, create=False) as db:
        assert [r["culture"] for r in db.list()] == [3, 3]
    assert batch.ai.asked == 1


def test_a_batch_skips_saved_links_and_builds_only_with_apply(batch, capsys):
    known = saved_job(batch, GOOD_1)
    batch.file.write_text(f"{GOOD_1}\n{GOOD_2}\n", encoding="utf-8")
    assert run_add(batch, "--file", str(batch.file), "--apply") == 0
    assert "Done: 1 added, 1 already saved, 0 failed." in capsys.readouterr().out
    assert len(batch.built) == 1 and known not in batch.built


@pytest.mark.parametrize(
    "argv",
    [
        [LINK],
        ["--company", "Acme"],
        ["--title", "ML Engineer"],
        ["--location", "Boston, MA"],
        ["--posting-file", "posting.txt"],
        ["--llm", "none"],
    ],
)
def test_a_batch_refuses_options_that_are_for_one_job(batch, capsys, argv):
    assert run_add(batch, "--file", str(batch.file), *argv) == 2
    assert "--file" in capsys.readouterr().out and not batch.db.exists()


@pytest.mark.parametrize("content", [None, "# nothing yet\n\n"])
def test_a_missing_or_empty_links_file_is_an_error(batch, capsys, content):
    batch.file.unlink()
    if content:
        batch.file.write_text(content, encoding="utf-8")
    assert run_add(batch, "--file", str(batch.file)) == 2
    assert "links" in capsys.readouterr().out.lower() and not batch.db.exists()


# --- a real terminal ---


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX pseudo-terminal")
def test_a_real_terminal_keeps_a_pasted_line_over_the_tty_limit(tmp_path):
    """The real command in a pseudo-terminal: macOS cuts a line typed into a plain terminal
    read at 1,024 bytes and loses its Enter, so the paste would never finish."""
    import pty
    import select
    import termios

    long_line = "x" * 1500 + "\t" + "y" * 1500
    db_path = tmp_path / "jobs.db"
    fd, child_end = pty.openpty()  # child_end stays open here too, to read its mode
    child = subprocess.Popen(
        [sys.executable, "-m", "job_pipeline.cli", "add", "--db", str(db_path)]
        + ["--llm", "none", "--no-apply"],
        cwd=tmp_path,
        env={**os.environ, "JOB_PIPELINE_APPLICATIONS": str(tmp_path / "apps")},
        stdin=child_end,
        stdout=child_end,
        stderr=child_end,
        start_new_session=True,
    )
    os.set_blocking(fd, False)
    step = 60  # seconds for each prompt; the child's start-up alone is slow on a busy machine
    seen = bytearray()
    shown = bytearray()  # all the terminal printed, for a failure's message

    def pump(data: bytes = b"") -> int:
        """Like a terminal window: read the echo while sending, so neither side blocks."""
        ready, writable, _ = select.select([fd], [fd] if data else [], [], 0.05)
        try:
            if ready:
                out = os.read(fd, 4096)
                seen.extend(out)
                shown.extend(out)
            return os.write(fd, data[:256]) if writable else 0
        except (BlockingIOError, OSError):  # OSError: the child closed the terminal
            return 0

    def printed() -> str:
        return shown.decode(errors="replace")[-2000:]

    def reading() -> bool:
        """Whether readline has the terminal (out of canonical mode). Before that, a line
        typed is held to the terminal's own limit, 1,024 bytes on macOS, past which the rest
        and its Enter are dropped; and the posting's prompt is printed before input() runs."""
        return not termios.tcgetattr(child_end)[3] & termios.ICANON

    def answer(prompt: bytes, reply: bytes) -> None:
        deadline = time.monotonic() + step
        while not (prompt in seen and reading()):
            assert time.monotonic() < deadline, f"no {prompt!r} prompt; printed:\n{printed()}"
            assert child.poll() is None, f"ended before {prompt!r}; printed:\n{printed()}"
            pump()
        del seen[: seen.find(prompt) + len(prompt)]
        while reply:
            assert time.monotonic() < deadline, f"stuck sending {reply[:20]!r}:\n{printed()}"
            reply = reply[pump(reply) :]

    try:
        answer(b"Link", b"\r")
        answer(b"Paste the posting", long_line.encode() + b"\r")
        time.sleep(0.1)
        answer(b"", b"END\r")
        answer(b"Company", b"Acme\r")
        answer(b"Title", b"ML Engineer\r")
        answer(b"Location", b"\r")
        answer(b"Category", b"\r")
        deadline = time.monotonic() + step
        while child.poll() is None and time.monotonic() < deadline:
            pump()
        assert child.poll() == 0, f"exit {child.poll()}; printed:\n{printed()}"
    finally:
        child.kill()
        child.wait()
        os.close(fd)
        os.close(child_end)
    with JobDB(db_path, create=False) as db:
        (row,) = db.list()
    saved = tmp_path / "apps" / apply.packet_for(row) / apply.DESCRIPTION
    assert long_line in saved.read_text(encoding="utf-8")


# --- aggregator URL rejection and canonical resolution ---


@pytest.mark.parametrize(
    "agg_url",
    [
        "https://www.linkedin.com/jobs/view/1234567890",
        "https://linkedin.com/jobs/view/123",
        "https://www.indeed.com/viewjob?jk=abcdef123456",
        "https://uk.indeed.com/viewjob?jk=999",
        "https://www.indeed.co.uk/viewjob?jk=888",
        "https://www.glassdoor.com/job-listing/ml-engineer-acme-JV_IC1154532.htm",
        "https://www.ziprecruiter.com/c/Acme/Job/Electrician/-in-Denver,CO",
    ],
)
def test_direct_aggregator_urls_are_rejected_by_clean_link(agg_url):
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.clean_link(agg_url)


def test_aggregator_url_is_accepted_when_resolved_to_company_or_ats_board():
    agg = "https://www.linkedin.com/jobs/view/1234567890"
    canonical = "https://boards.greenhouse.io/acme/jobs/42"
    assert manual.clean_link(agg, resolve=lambda _u: canonical) == canonical

    # A resolver returning another aggregator URL or empty string must still be rejected.
    with pytest.raises(manual.EntryError):
        manual.clean_link(agg, resolve=lambda _u: "https://www.indeed.com/viewjob?jk=1")
    with pytest.raises(manual.EntryError):
        manual.clean_link(agg, resolve=lambda _u: "")


def test_aggregator_redirect_url_is_rejected_without_verification_or_privacy_target():
    for redir in (
        "https://www.indeed.com/rc/clk?jk=abc&url=https%3A%2F%2Fexample.org%2Fprivacy",
        "https://www.indeed.com/rc/clk?jk=abc&url=https%3A%2F%2Fcareers.acme.example%2Fjobs%2F42",
        "https://www.indeed.com/rc/clk?jk=abc&url=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Fview%2F1",
    ):
        with pytest.raises(manual.EntryError, match="aggregator"):
            manual.clean_link(redir)

    # A resolver returning a privacy policy URL is also rejected.
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.clean_link(
            "https://www.indeed.com/viewjob?jk=abc",
            resolve=lambda _u: "https://example.org/privacy",
        )


def test_resolve_link_extracts_canonical_url_from_public_page_and_blocks_gates():
    agg = "https://www.indeed.com/viewjob?jk=123"
    html = (
        '<html><body><a href="https://jobs.lever.co/acme/'
        'c8e7cb17-1934-499d-8f0b-7a5976a8ffd2">Apply</a></body></html>'
    )
    assert (
        manual.resolve_link(agg, fetch_html=lambda _u: html)
        == "https://jobs.lever.co/acme/c8e7cb17-1934-499d-8f0b-7a5976a8ffd2"
    )

    ats_redir = (
        "https://www.indeed.com/rc/clk?jk=abc&url="
        "https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F42"
    )
    assert manual.resolve_link(ats_redir) == "https://boards.greenhouse.io/acme/jobs/42"

    privacy_redir = "https://www.indeed.com/rc/clk?jk=abc&url=https%3A%2F%2Fexample.org%2Fprivacy"
    with pytest.raises(manual.EntryError):
        manual.resolve_link(privacy_redir)

    privacy_page = '<html><body><a href="https://example.org/privacy">Privacy</a></body></html>'
    with pytest.raises(manual.EntryError):
        manual.resolve_link(agg, fetch_html=lambda _u: privacy_page)

    gated = "<html><title>Just a moment</title><p>Verify you are human</p></html>"
    with pytest.raises(manual.EntryError):
        manual.resolve_link(agg, fetch_html=lambda _u: gated)


def test_from_link_draft_and_enter_reject_direct_aggregator_urls(adding, monkeypatch):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    agg = "https://www.linkedin.com/jobs/view/123456"
    monkeypatch.setattr(posting, "get_text", lambda _u: pytest.fail("must not fetch aggregator"))

    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.from_link(agg, None)
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.draft(agg, LONG_POSTING, None)
    assert run_add(adding, agg, "--company", "Acme", "--title", "Electrician") == 2
    assert not adding.db.exists()


def test_batch_add_rejects_aggregator_url_cleanly_while_saving_valid_links(batch, capsys):
    agg = "https://www.glassdoor.com/job-listing/x"
    batch.file.write_text(f"{GOOD_1}\n{agg}\n{GOOD_2}\n", encoding="utf-8")
    assert run_add(batch, "--file", str(batch.file)) == 1
    out = capsys.readouterr().out
    assert "aggregator" in out.lower()
    assert "Done: 2 added, 0 already saved, 1 failed." in out
    with JobDB(batch.db, create=False) as db:
        assert sorted(r["url"] for r in db.list()) == [GOOD_1, GOOD_2]


def test_enter_accepts_resolved_aggregator_url(adding, monkeypatch):
    monkeypatch.setattr(manual, "interactive", lambda: False)
    agg = "https://www.ziprecruiter.com/c/Acme/Job/Technician/-in-Denver,CO"
    canonical = "https://careers.acme.example/jobs/99"
    adding.pages[canonical] = LONG_POSTING
    entry = manual.enter(
        manual.Given(link=agg, company="Acme", title="HVAC Technician"),
        None,
        lambda _msg: None,
        lambda _link: None,
        resolve=lambda _u: canonical,
    )
    assert entry.job.url == canonical
    assert entry.fetched is True


def test_resolve_link_accepts_a_page_link_only_when_it_establishes_the_destination():
    agg = "https://www.indeed.com/viewjob?jk=abc"

    def page(*links):
        return lambda _u: "<html><body>" + "".join(links) + "</body></html>"

    newsletter = '<a href="https://example.org/newsletter">Get job alerts</a>'
    related = '<a href="https://boards.greenhouse.io/globex/jobs/7">Related jobs</a>'
    ours = '<a href="https://boards.greenhouse.io/acme/jobs/9">Apply</a>'

    # A link that is neither an ATS board nor a verifiable company site is never the answer.
    for company in ("", "Acme"):
        with pytest.raises(manual.EntryError, match="aggregator"):
            manual.resolve_link(agg, fetch_html=page(newsletter), company=company)
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.resolve_link(agg, fetch_html=page(newsletter, related), company="Acme")
    # Several boards and no company to choose between them is ambiguous, not a guess.
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.resolve_link(agg, fetch_html=page(related, ours))

    assert manual.resolve_link(agg, fetch_html=page(newsletter, ours)) == (
        "https://boards.greenhouse.io/acme/jobs/9"
    )
    assert manual.resolve_link(agg, fetch_html=page(related, ours), company="Acme") == (
        "https://boards.greenhouse.io/acme/jobs/9"
    )


# An Indeed posting page as served: its own Apply button, then a list of other employers' jobs.
INDEED_APPLY_PAGE = """<html><body>
<h1 class="jobsearch-JobInfoHeader-title">Machine Learning Engineer</h1>
<div data-testid="inlineHeader-companyName">Acme</div>
<div id="applyButtonLinkContainer">
  <a href="https://careers.acme.example/jobs/42" class="css-1oxck4n">Apply on company site</a>
</div>
<div id="jobDescriptionText"><p>Build models.</p></div>
<section>
  <h2>Related jobs</h2>
  <ul><li><a href="https://boards.greenhouse.io/globex/jobs/7">ML Engineer</a> Globex</li></ul>
</section>
</body></html>"""

# The same links with no Apply control: nothing on the page says which one is this job's.
AMBIGUOUS_PAGE = """<html><body>
<h1>Machine Learning Engineer</h1>
<p><a href="https://careers.acme.example/jobs/42">Acme careers</a></p>
<p><a href="https://boards.greenhouse.io/globex/jobs/7">ML Engineer at Globex</a></p>
</body></html>"""


def test_resolve_link_follows_the_pages_apply_link_over_related_jobs():
    agg = "https://www.indeed.com/viewjob?jk=abc"
    # The default (empty) company: the Apply button, not the only ATS link, decides.
    assert manual.resolve_link(agg, fetch_html=lambda _u: INDEED_APPLY_PAGE) == (
        "https://careers.acme.example/jobs/42"
    )
    assert manual.resolve_link(agg, fetch_html=lambda _u: INDEED_APPLY_PAGE, company="Acme") == (
        "https://careers.acme.example/jobs/42"
    )
    # An Apply button for another employer than the one entered is not this job.
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.resolve_link(agg, fetch_html=lambda _u: INDEED_APPLY_PAGE, company="Globex")


def test_resolve_link_fails_when_no_single_apply_destination_is_identified():
    agg = "https://www.indeed.com/viewjob?jk=abc"
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.resolve_link(agg, fetch_html=lambda _u: AMBIGUOUS_PAGE)
    # Two Apply buttons that lead to different places are no clearer.
    two = (
        '<html><body><div class="apply-button">'
        '<a href="https://careers.acme.example/jobs/42">Apply</a></div>'
        '<a class="applyButton" href="https://boards.greenhouse.io/globex/jobs/7">Apply now</a>'
        "</body></html>"
    )
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.resolve_link(agg, fetch_html=lambda _u: two)
    # An Apply button that leads to a policy page names no destination, and no other link
    # on the page stands in for it.
    privacy = (
        '<html><body><div id="applyButtonLinkContainer">'
        '<a href="https://example.org/privacy">Apply</a></div>'
        '<a href="https://boards.greenhouse.io/acme/jobs/9">Acme</a></body></html>'
    )
    with pytest.raises(manual.EntryError, match="aggregator"):
        manual.resolve_link(agg, fetch_html=lambda _u: privacy)

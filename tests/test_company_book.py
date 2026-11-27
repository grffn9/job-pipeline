import json

import pytest

from job_pipeline.company_book import BOOK_FILE, NOTES_LIMIT, CompanyBook
from job_pipeline.onboarding import OnboardingError, SurveyError


def test_a_new_book_knows_nothing_and_writes_nothing(tmp_path):
    book = CompanyBook(tmp_path / "survey")
    assert book.entry("Acme") == {"notes": "", "scan": None}
    assert not (tmp_path / "survey").exists()


def test_notes_are_kept_per_company_ignoring_case_and_spacing(tmp_path):
    book = CompanyBook(tmp_path)
    book.save_notes("Acme  AI", "  met their recruiter\nat a fair  ")
    again = CompanyBook(tmp_path)
    assert again.entry("acme ai")["notes"] == "met their recruiter\nat a fair"
    book.save_notes("Acme AI", "")
    assert again.entry("Acme AI")["notes"] == ""


@pytest.mark.parametrize("notes", [None, 12, "x" * (NOTES_LIMIT + 1)])
def test_notes_that_are_not_text_or_too_long_are_refused(tmp_path, notes):
    with pytest.raises(SurveyError):
        CompanyBook(tmp_path).save_notes("Acme", notes)
    assert not (tmp_path / BOOK_FILE).exists()


def test_each_scan_outcome_is_kept_with_when_it_ended(tmp_path):
    book = CompanyBook(tmp_path, clock=lambda: 1_790_000_000.0)
    book.save_notes("Acme", "keep me")
    book.record_scan("Acme", {"state": "done", "jobs": 4, "source": "greenhouse",
                              "message": "4 jobs"})  # fmt: skip
    assert book.entry("ACME") == {
        "notes": "keep me",
        "scan": {"state": "done", "jobs": 4, "source": "greenhouse", "message": "4 jobs",
                 "at": 1_790_000_000.0},
    }  # fmt: skip


def test_forgetting_a_company_drops_its_notes_and_scan(tmp_path):
    book = CompanyBook(tmp_path)
    book.save_notes("Acme", "x")
    book.record_scan("Acme", {"state": "failed", "message": "down"})
    book.save_notes("Zeta", "y")
    book.forget("acme")
    assert book.entry("Acme") == {"notes": "", "scan": None}
    assert book.entry("Zeta")["notes"] == "y"


def test_all_entries_come_keyed_by_the_companys_matching_key(tmp_path):
    book = CompanyBook(tmp_path)
    book.save_notes("Acme AI", "x")
    assert book.entries() == {"acme ai": {"notes": "x", "scan": None}}


def test_the_book_file_is_plain_json_in_the_survey_folder(tmp_path):
    CompanyBook(tmp_path).save_notes("Acme", "x")
    data = json.loads((tmp_path / BOOK_FILE).read_text(encoding="utf-8"))
    assert data["companies"]["acme"]["notes"] == "x"


def test_an_unreadable_book_is_an_error_not_a_fresh_start(tmp_path):
    (tmp_path / BOOK_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(OnboardingError, match=BOOK_FILE):
        CompanyBook(tmp_path).entry("Acme")

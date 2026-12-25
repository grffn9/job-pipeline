import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from job_pipeline import company_book, file_lock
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


def test_a_scan_keeps_the_jobs_it_left_out_for_their_link_until_the_next(tmp_path):
    book = CompanyBook(tmp_path, clock=lambda: 1.0)
    gone = [{"title": "ML Engineer", "url": "https://x/1", "reason": "link couldn't be checked"}]
    book.record_scan("Acme", {"state": "done", "jobs": 0, "message": "0 jobs",
                              "left_out": [*gone, "junk"]})  # fmt: skip
    assert CompanyBook(tmp_path).entry("Acme")["scan"]["left_out"] == gone
    book.record_scan("Acme", {"state": "done", "jobs": 1, "message": "1 job"})
    assert "left_out" not in book.entry("Acme")["scan"]


def test_removing_a_company_waits_for_what_is_being_saved_for_it(tmp_path):
    book = CompanyBook(tmp_path)
    book.survey.answer("companies", [{"name": "Acme"}, {"name": "Zeta"}])
    remover = threading.Thread(target=book.remove, args=("Acme",))
    with book.saving("ACME") as listed:
        assert listed
        remover.start()
        remover.join(0.2)
        assert remover.is_alive()  # so it goes on to delete what was saved
    remover.join(10)
    with book.saving("Acme") as listed:
        assert not listed
    with book.saving("Zeta") as listed:
        assert listed


def test_removing_a_company_waits_for_what_another_process_is_saving(tmp_path, monkeypatch):
    # A scan run is its own process, so its book shares only the file's lock with the server's.
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    server, scan = CompanyBook(tmp_path), CompanyBook(tmp_path)
    server.survey.answer("companies", [{"name": "Acme"}, {"name": "Zeta"}])
    with scan.saving("Acme") as listed:
        assert listed
        with pytest.raises(TimeoutError):
            server.forget("Acme")
    server.forget("Acme")


def test_only_a_ticked_company_is_wanted_once_there_is_a_list(tmp_path):
    book = CompanyBook(tmp_path)
    assert book.wanted("Acme")
    book.survey.answer("companies", [{"name": "Acme", "selected": True},
                                     {"name": "Zeta", "selected": False}])  # fmt: skip
    assert [n for n in ("ACME", "Zeta", "Globex") if book.wanted(n)] == ["ACME"]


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


def test_add_map_toggle_and_remove_companies_in_book(tmp_path):
    book = CompanyBook(tmp_path)

    # Add by name + career URL (browsable site)
    c1 = book.add("Beacon Builders", url="https://beaconbuilders.example.com/careers")
    assert c1["name"] == "Beacon Builders"
    assert c1["selected"] is True
    assert c1["source"] == {
        "source": "llm",
        "careers_url": "https://beaconbuilders.example.com/careers",
    }

    # Add by ATS URL alone -> derives name and maps ATS board
    c2 = book.add(url="https://jobs.lever.co/civic-arts")
    assert c2["name"] == "Civic Arts"
    assert c2["source"] == {"source": "lever", "site": "civic-arts"}

    # Add by name alone and map later
    c3 = book.add("Summit HVAC", selected=False)
    assert c3["selected"] is False and c3["source"] is None
    mapped = book.map_source("Summit HVAC", url="https://boards.greenhouse.io/summithvac")
    assert mapped["source"] == {"source": "greenhouse", "board": "summithvac"}

    # Toggle selection
    toggled = book.toggle("Summit HVAC")
    assert toggled["selected"] is True
    assert len(book.companies(selected_only=True)) == 3
    book.toggle("Civic Arts", False)
    assert [c["name"] for c in book.companies(selected_only=True)] == [
        "Beacon Builders",
        "Summit HVAC",
    ]

    # Rejects direct aggregator URLs
    with pytest.raises(SurveyError, match="aggregator"):
        book.add("Bad", url="https://www.linkedin.com/company/bad")

    # Remove drops company
    assert book.remove("Civic Arts") is True
    assert book.company("Civic Arts") is None
    assert book.remove("Civic Arts") is False


def test_the_book_changes_the_survey_list_the_scan_reads_and_maps_boards_in_sources(tmp_path):
    import yaml

    from job_pipeline.onboarding import Onboarding

    survey, sources = Onboarding(tmp_path), tmp_path / "sources.yaml"
    sources.write_text(
        "# Kept as written.\n"
        "Fidelity:\n"
        "  source: workday\n"
        "  host: fmr.wd1.myworkdayjobs.com\n"
        "  tenant: fmr\n"
        "  site: FidelityCareers\n",
        encoding="utf-8",
    )
    book = CompanyBook(tmp_path, survey=survey, sources=sources)

    acme = book.add(url="https://acme.wd5.myworkdayjobs.com/en-US/Careers")
    jpmc = book.add(
        url="https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001"
    )
    beacon = book.add("Beacon Builders", url="https://beaconbuilders.example.com/careers")
    assert (acme["name"], jpmc["name"], beacon["name"]) == ("Acme", "Jpmc", "Beacon Builders")
    assert acme["source"]["tenant"] == "acme"
    assert jpmc["source"] == {"source": "oracle_hcm", "host": "jpmc.fa.oraclecloud.com",
                              "site": "CX_1001"}  # fmt: skip

    # The list is the survey's companies answer, which a --survey-companies scan reads.
    assert survey.selected_companies() == ["Acme", "Jpmc", "Beacon Builders"]
    listed = survey.answers()["companies"]
    assert listed[0] == {
        "name": "Acme", "why": "", "selected": True, "custom": True, "type": "",
        "careers": "https://acme.wd5.myworkdayjobs.com/en-US/Careers",
    }  # fmt: skip
    # Each board is saved where the scan finds it, the file's own comments kept.
    text = sources.read_text(encoding="utf-8")
    assert text.startswith("# Kept as written.\nFidelity:\n")
    saved = yaml.safe_load(text)
    assert saved["Acme"]["source"] == "workday" and saved["Jpmc"]["source"] == "oracle_hcm"
    assert saved["Beacon Builders"] == {
        "source": "llm",
        "careers_url": "https://beaconbuilders.example.com/careers",
    }

    assert book.toggle("Jpmc")["selected"] is False
    assert survey.selected_companies() == ["Acme", "Beacon Builders"]
    assert book.toggle("jpmc", True)["selected"] is True
    book.save_notes("Acme", "call back")
    assert book.remove("Acme") is True
    assert survey.selected_companies() == ["Jpmc", "Beacon Builders"]
    assert book.company("Acme") is None and book.entry("Acme")["notes"] == ""
    assert [c["name"] for c in CompanyBook(tmp_path).companies()] == ["Jpmc", "Beacon Builders"]
    with pytest.raises(SurveyError, match="isn't in the company list"):
        book.toggle("Acme")


def test_a_name_read_from_a_link_never_takes_over_another_listed_company(tmp_path):
    book = CompanyBook(tmp_path)
    book.add(url="https://acme.wd5.myworkdayjobs.com/en-US/Careers")
    with pytest.raises(SurveyError, match="already listed"):
        book.add(url="https://boards.greenhouse.io/acme")
    assert book.company("Acme")["source"]["source"] == "workday"
    # The same link again is fine, and a name given on purpose remaps it.
    assert book.add(url="https://acme.wd5.myworkdayjobs.com/en-US/Careers")["name"] == "Acme"
    assert book.add("Acme", url="https://boards.greenhouse.io/acme")["source"] == {
        "source": "greenhouse",
        "board": "acme",
    }
    assert len(book.companies()) == 1


def test_book_accepts_flat_and_nested_source_entries_and_reads_sources_fallback(tmp_path):
    from job_pipeline.onboarding import Onboarding

    survey, sources = Onboarding(tmp_path), tmp_path / "sources.yaml"
    sources.write_text(
        "Fidelity:\n  source: workday\n  host: fmr.wd1.myworkdayjobs.com\n"
        "  tenant: fmr\n  site: FidelityCareers\n",
        encoding="utf-8",
    )
    book = CompanyBook(tmp_path, survey=survey, sources=sources)

    # Flat sources.yaml dict works in both add(source=...) and map_source(entry=...)
    added = book.add("GridCo", source={"source": "greenhouse", "board": "gridco"})
    assert added["source"] == {"source": "greenhouse", "board": "gridco"}

    # Nested {source, params} shape also works
    remapped = book.map_source("GridCo", entry={"source": "lever", "params": {"site": "gridco"}})
    assert remapped["source"] == {"source": "lever", "site": "gridco"}

    # Adding a company already in sources.yaml by name surfaces its board from sources.yaml
    fid = book.add("Fidelity")
    assert fid["source"] == {
        "source": "workday",
        "host": "fmr.wd1.myworkdayjobs.com",
        "tenant": "fmr",
        "site": "FidelityCareers",
    }

    # Derived name from URL never overwrites an existing board mapped without a careers URL
    with pytest.raises(SurveyError, match="already mapped"):
        book.add(url="https://boards.greenhouse.io/gridco")
    assert book.company("GridCo")["source"] == {"source": "lever", "site": "gridco"}


def test_a_failed_add_or_map_leaves_the_list_sources_and_book_as_they_were(tmp_path):
    from job_pipeline.onboarding import Onboarding

    survey, sources = Onboarding(tmp_path), tmp_path / "sources.yaml"
    book = CompanyBook(tmp_path, survey=survey, sources=sources)
    book.add("Existing Co", source={"source": "greenhouse", "board": "existingco"})
    book.add("Other Co")

    def state():
        return (
            survey.answers().get("companies"),
            sources.read_text(encoding="utf-8"),
            (tmp_path / BOOK_FILE).read_text(encoding="utf-8"),
        )

    good = state()
    sources.write_text("- not\n- a mapping\n", encoding="utf-8")  # sources.yaml can't be edited
    broken = state()

    # A new company, named, with a valid ATS link: not left ticked for scans.
    with pytest.raises(SurveyError):
        book.add("New Co", url="https://boards.greenhouse.io/newco")
    assert book.company("New Co") is None
    assert state() == broken

    # A name read from the link takes the same path.
    with pytest.raises(SurveyError):
        book.add(url="https://jobs.lever.co/civic-arts")
    assert book.company("Civic Arts") is None
    assert state() == broken

    # A listed company keeps its tick and careers link when its new mapping can't be saved.
    book.toggle("Existing Co", False)  # sources.yaml isn't touched by a toggle
    unticked = state()
    with pytest.raises(SurveyError):
        book.map_source("Existing Co", url="https://jobs.lever.co/existingco")
    with pytest.raises(SurveyError):
        book.add("Existing Co", selected=True, url="https://jobs.lever.co/existingco")
    assert state() == unticked
    assert book.company("Existing Co")["selected"] is False
    assert book.company("Existing Co")["careers"] == ""

    # Once sources.yaml can be written again the same add works.
    sources.write_text(good[1], encoding="utf-8")
    added = book.add("New Co", url="https://boards.greenhouse.io/newco")
    assert added["source"] == {"source": "greenhouse", "board": "newco"}
    assert "New Co" in sources.read_text(encoding="utf-8")


def test_a_book_mapping_that_cant_be_kept_here_restores_sources_yaml(tmp_path, monkeypatch):
    from job_pipeline.onboarding import Onboarding

    survey, sources = Onboarding(tmp_path), tmp_path / "sources.yaml"
    sources.write_text("# mine\nExisting Co:\n  source: greenhouse\n  board: existingco\n")
    before = sources.read_text(encoding="utf-8")
    book = CompanyBook(tmp_path, survey=survey, sources=sources)

    def refuse(self, name, change):
        raise OnboardingError("companies.json can't be written")

    monkeypatch.setattr(CompanyBook, "_change", refuse)
    with pytest.raises(OnboardingError):
        book.add("New Co", url="https://boards.greenhouse.io/newco")
    assert sources.read_text(encoding="utf-8") == before
    assert book.company("New Co") is None


def test_a_company_the_list_refuses_is_not_left_mapped(tmp_path, monkeypatch):
    from job_pipeline.onboarding import Onboarding

    survey, sources = Onboarding(tmp_path), tmp_path / "sources.yaml"
    sources.write_text("# mine\nExisting Co:\n  source: greenhouse\n  board: existingco\n")
    before = sources.read_text(encoding="utf-8")
    book = CompanyBook(tmp_path, survey=survey, sources=sources)

    def refuse(self, name, *, selected, careers):
        raise SurveyError("Companies: at most 100")

    monkeypatch.setattr(CompanyBook, "_put", refuse)
    for add in (
        lambda: book.add("New Co", url="https://boards.greenhouse.io/newco"),
        lambda: book.map_source("New Co", url="https://boards.greenhouse.io/newco"),
    ):
        with pytest.raises(SurveyError, match="at most"):
            add()
        assert sources.read_text(encoding="utf-8") == before
        assert book._read() == {}  # no mapping kept for the company the list refused
    monkeypatch.undo()
    assert book.company("New Co") is None


def test_sources_map_returns_mapped_boards_by_listed_name(tmp_path):
    from job_pipeline.onboarding import Onboarding

    book = CompanyBook(tmp_path, survey=Onboarding(tmp_path))
    book.add("Beacon Builders", url="https://boards.greenhouse.io/beacon")
    book.add(url="https://jobs.lever.co/civic-arts")
    book.add("No Board Yet")
    assert book.sources_map() == {
        "Beacon Builders": {"source": "greenhouse", "board": "beacon"},
        "Civic Arts": {"source": "lever", "site": "civic-arts"},
    }
    book.forget("Beacon Builders")
    assert book.sources_map() == {"Civic Arts": {"source": "lever", "site": "civic-arts"}}


# --- each company's culture score (llm.company_culture), kept between scans ---

DAY = 24 * 60 * 60


class Clock:
    def __init__(self, now=1_790_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_a_culture_score_is_kept_with_when_it_was_read(tmp_path):
    clock = Clock()
    CompanyBook(tmp_path, clock=clock).record_culture("Acme  AI", 3)
    again = CompanyBook(tmp_path, clock=clock)
    assert again.culture_score("acme ai") == 3
    saved = json.loads((tmp_path / BOOK_FILE).read_text(encoding="utf-8"))
    assert saved["companies"]["acme ai"]["culture"] == {"score": 3, "at": 1_790_000_000.0}


def test_a_culture_score_is_fresh_until_it_is_the_keep_age_old(tmp_path):
    clock = Clock()
    book = CompanyBook(tmp_path, clock=clock)
    book.record_culture("Acme", 0)  # a real answer of no signal is kept too
    clock.now += 30 * DAY - 1
    assert book.culture_score("Acme") == 0
    clock.now += 1
    assert book.culture_score("Acme") is None
    assert book.culture_score("Acme", keep_days=31) == 0


def test_a_culture_score_read_at_a_time_still_to_come_is_not_fresh(tmp_path):
    clock = Clock()
    book = CompanyBook(tmp_path, clock=clock)
    book.record_culture("Acme", 2)
    clock.now -= DAY
    assert book.culture_score("Acme") is None


def test_a_company_never_read_has_no_culture_score(tmp_path):
    assert CompanyBook(tmp_path).culture_score("Acme") is None
    assert not (tmp_path / BOOK_FILE).exists()


@pytest.mark.parametrize("score", [None, -1, 4, "3", 2.0, True])
def test_a_score_off_the_scale_is_never_kept(tmp_path, score):
    with pytest.raises(ValueError):
        CompanyBook(tmp_path).record_culture("Acme", score)
    assert not (tmp_path / BOOK_FILE).exists()


@pytest.mark.parametrize(
    "stored", [{"score": 9, "at": 1.0}, {"score": "3", "at": 1.0}, {"score": 3}, {"score": 3,
               "at": "today"}, {"score": True, "at": 1.0}, 3]
)  # fmt: skip
def test_a_culture_score_edited_by_hand_off_the_scale_is_ignored(tmp_path, stored):
    data = {"version": 1, "companies": {"acme": {"notes": "x", "culture": stored}}}
    (tmp_path / BOOK_FILE).write_text(json.dumps(data), encoding="utf-8")
    book = CompanyBook(tmp_path, clock=lambda: 2.0)
    assert book.culture_score("Acme") is None
    assert book.entry("Acme")["notes"] == "x"


def test_the_culture_score_lives_beside_the_notes_without_showing_in_the_entries(tmp_path):
    book = CompanyBook(tmp_path)
    book.save_notes("Acme", "keep me")
    book.record_culture("Acme", 3)
    book.record_culture("Zeta", 1)
    book.save_notes("Acme", "still here")
    assert book.culture_score("Acme") == 3
    assert book.entry("Acme") == {"notes": "still here", "scan": None}
    assert book.entries() == {"acme": {"notes": "still here", "scan": None}}  # no Zeta row
    assert book.entry("Zeta") == {"notes": "", "scan": None}


def test_forgetting_a_company_drops_its_culture_score(tmp_path):
    book = CompanyBook(tmp_path)
    book.record_culture("Acme", 3)
    book.forget("acme")
    assert book.culture_score("Acme") is None


# --- the AI's judgement of each company's job security, kept between scans ---


@pytest.mark.parametrize("signal", [1, -1, 0])
def test_a_stability_judgement_is_kept_with_when_it_was_made(tmp_path, signal):
    CompanyBook(tmp_path, clock=Clock()).record_stability("Acme  AI", signal)
    saved = json.loads((tmp_path / BOOK_FILE).read_text(encoding="utf-8"))
    assert saved["companies"]["acme ai"]["stability"] == {"signal": signal, "at": 1_790_000_000.0}


def test_a_stability_judgement_is_fresh_until_it_is_the_keep_age_old(tmp_path):
    clock = Clock()
    book = CompanyBook(tmp_path, clock=clock)
    assert book.stability_signal("Acme") is None  # never judged
    book.record_stability("Acme", -1)
    assert CompanyBook(tmp_path, clock=clock).stability_signal(" ACME ") == -1
    clock.now += 30 * DAY - 1
    assert book.stability_signal("Acme") == -1
    clock.now += 1
    assert book.stability_signal("Acme") is None
    assert book.stability_signal("Acme", keep_days=31) == -1
    clock.now -= 31 * DAY  # made at a time still to come
    assert book.stability_signal("Acme") is None


def test_an_unknown_judgement_is_never_fresh(tmp_path):
    book = CompanyBook(tmp_path, clock=Clock())
    book.record_stability("Acme", 0)
    assert book.stability_signal("Acme") is None


@pytest.mark.parametrize("signal", [None, 2, "1", 1.0, True])
def test_a_judgement_off_the_scale_is_never_kept(tmp_path, signal):
    with pytest.raises(ValueError):
        CompanyBook(tmp_path).record_stability("Acme", signal)
    assert not (tmp_path / BOOK_FILE).exists()


@pytest.mark.parametrize(
    "stored", [{"signal": 2, "at": 1.0}, {"signal": "1", "at": 1.0}, {"signal": [], "at": 1.0},
               {"signal": 1}, {"signal": 1, "at": "today"}, {"signal": True, "at": 1.0}, 1]
)  # fmt: skip
def test_a_judgement_edited_by_hand_off_the_scale_is_ignored(tmp_path, stored):
    data = {"version": 1, "companies": {"acme": {"notes": "x", "stability": stored}}}
    (tmp_path / BOOK_FILE).write_text(json.dumps(data), encoding="utf-8")
    book = CompanyBook(tmp_path, clock=lambda: 2.0)
    assert book.stability_signal("Acme") is None
    assert book.entry("Acme")["notes"] == "x"


def test_the_judgement_lives_beside_the_culture_score_and_notes_until_forgotten(tmp_path):
    book = CompanyBook(tmp_path)
    book.record_stability("Acme", 1)
    assert book.entries() == {}  # not a row of its own on the Companies tab
    book.record_culture("Acme", 3)
    book.save_notes("Acme", "keep me")
    assert (book.stability_signal("Acme"), book.culture_score("Acme")) == (1, 3)
    assert book.entry("Acme") == {"notes": "keep me", "scan": None}
    book.forget("acme")
    assert book.stability_signal("Acme") is None


# --- the ui server and the scan processes it starts write the same file ---

SCORES = """
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from job_pipeline import file_lock
from job_pipeline.company_book import CompanyBook
file_lock.WAIT = 60.0
book = CompanyBook(Path(sys.argv[2]))
print("ready", flush=True)
sys.stdin.readline()
for i in range(int(sys.argv[3])):
    book.record_culture(f"Company {i}", 2)
    time.sleep(0.002)
"""


def test_two_processes_writing_at_once_lose_no_update(tmp_path, monkeypatch):
    monkeypatch.setattr(file_lock, "WAIT", 60.0)  # a loaded machine is slow, not stuck
    times = 60
    src = Path(company_book.__file__).resolve().parent.parent
    child = subprocess.Popen(
        [sys.executable, "-c", SCORES, str(src), str(tmp_path), str(times)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        child.stdin.write("go\n")
        child.stdin.flush()
        book = CompanyBook(tmp_path)
        for i in range(times):
            book.save_notes(f"Company {i}", f"note {i}")
            time.sleep(0.002)
        assert child.wait(120) == 0
    finally:
        child.kill()
        child.wait()
        child.stdin.close()
        child.stdout.close()
    names = [f"Company {i}" for i in range(times)]
    assert [n for i, n in enumerate(names) if book.entry(n)["notes"] != f"note {i}"] == []
    assert [n for n in names if book.culture_score(n) != 2] == []


def test_every_change_waits_for_the_files_lock_and_a_read_does_not(tmp_path, monkeypatch):
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    monkeypatch.setattr(company_book.redact, "saved", lambda text: text.replace("KEY", "[key]"))
    book = CompanyBook(tmp_path)
    book.save_notes("Acme", "keep me")
    book.record_scan("Acme", {"state": "failed", "message": "KEY"})
    before = book.path.read_bytes()
    changes = {
        "save_notes": lambda: book.save_notes("Acme", "new"),
        "record_scan": lambda: book.record_scan("Acme", {"state": "done"}),
        "record_culture": lambda: book.record_culture("Acme", 2),
        "record_stability": lambda: book.record_stability("Acme", 1),
        "forget": lambda: book.forget("Acme"),
        "remove": lambda: book.remove("Acme"),
        "clean_saved": book.clean_saved,
    }
    with file_lock.locked(book.path):
        for name, change in changes.items():
            with pytest.raises(TimeoutError):
                change()
                pytest.fail(f"{name} didn't wait for the lock")
        assert book.entry("Acme")["notes"] == "keep me"
        assert book.path.read_bytes() == before
    for change in changes.values():  # each lets go of the lock it took
        change()


def test_cleaning_a_book_with_nothing_to_clean_takes_no_lock(tmp_path):
    book = CompanyBook(tmp_path)
    book.clean_saved()
    assert list(tmp_path.iterdir()) == []
    book.save_notes("Acme", "x")
    with file_lock.locked(book.path):
        book.clean_saved()

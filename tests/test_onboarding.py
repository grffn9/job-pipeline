import json
import threading
import time

import pytest

from job_pipeline import onboarding
from job_pipeline.onboarding import Onboarding, OnboardingError, SurveyError
from job_pipeline.prefs import Prefs

ORDER = [
    "personal",
    "education",
    "fields",
    "titles",
    "companies",
    "resume",
    "cover_letter",
    "links",
    "location",
    "workplace",
    "experience",
    "authorization",
    "extra",
    "priorities",
]


# --- the survey: one question per step, in order ---


def test_survey_asks_one_question_per_step_in_order():
    assert [s["id"] for s in onboarding.STEPS] == ORDER
    for step in onboarding.STEPS:
        assert step["kind"] in onboarding.KINDS
        assert step["question"].strip() and step["label"].strip()


def test_title_suggestions_follow_the_fields_offered():
    titles = onboarding.step("titles")
    assert set(titles["suggestions"]) <= set(onboarding.step("fields")["options"])
    assert all(titles["suggestions"].values())  # every field listed has some titles
    assert titles["options"]  # and there is a general list for custom fields


# --- validating answers ---


def test_multi_select_keeps_each_pick_once_including_custom_ones():
    value = onboarding.validate("fields", ["Finance", " finance ", "Space   Tech", "Finance"])
    assert value == ["Finance", "Space Tech"]


@pytest.mark.parametrize("value", [[], None, "Finance", [""], [3], ["x" * 101]])
def test_multi_select_refuses_an_empty_or_malformed_answer(value):
    with pytest.raises(SurveyError):
        onboarding.validate("titles", value)


def test_multi_select_without_custom_entries_takes_only_its_options():
    assert onboarding.validate("workplace", ["remote", "Hybrid"]) == ["Remote", "Hybrid"]
    with pytest.raises(SurveyError, match="Moon base"):
        onboarding.validate("workplace", ["Moon base"])


def test_single_choice_takes_one_of_its_options():
    assert onboarding.validate("experience", "entry") == "entry"
    for bad in ("guru", ["entry"], None):
        with pytest.raises(SurveyError):
            onboarding.validate("experience", bad)


def test_companies_keep_the_unselected_ones_and_need_one_selected():
    value = onboarding.validate(
        "companies",
        [
            {"name": " Acme  Corp ", "why": "builds rockets", "selected": True},
            {"name": "acme corp", "selected": False},  # the same company again
            {"name": "Globex", "selected": False, "custom": True},
        ],
    )
    assert value == [
        {"name": "Acme Corp", "why": "builds rockets", "selected": True, "custom": False},
        {"name": "Globex", "why": "", "selected": False, "custom": True},
    ]
    with pytest.raises(SurveyError, match="at least 1"):
        onboarding.validate("companies", [{"name": "Globex", "selected": False}])
    for bad in ([{"name": ""}], ["Globex"], {"name": "Globex"}, [{"name": "G", "selected": 1}]):
        with pytest.raises(SurveyError):
            onboarding.validate("companies", bad)


def test_links_must_be_web_links_and_may_be_left_out():
    value = onboarding.validate(
        "links",
        {"linkedin": " https://www.linkedin.com/in/ada ", "portfolio": "", "github": None},
    )
    assert value == {
        "linkedin": "https://www.linkedin.com/in/ada",
        "portfolio": "",
        "github": "",
        "website": "",
    }
    for bad in ("linkedin.com/in/ada", "javascript:alert(1)", "https://", "ftp://x.com"):
        with pytest.raises(SurveyError, match="LinkedIn"):
            onboarding.validate("links", {"linkedin": bad})
    with pytest.raises(SurveyError, match="unknown"):
        onboarding.validate("links", {"myspace": "https://myspace.com/ada"})


def test_a_required_field_must_be_filled_and_yes_no_may_go_unsaid():
    assert onboarding.validate("location", {"home": " Boston,  MA ", "relocate": True}) == {
        "home": "Boston, MA",
        "relocate": True,
    }
    with pytest.raises(SurveyError, match="Where you live"):
        onboarding.validate("location", {"home": "  "})
    assert onboarding.validate("authorization", {}) == {"authorized": None, "sponsorship": None}
    with pytest.raises(SurveyError):
        onboarding.validate("authorization", {"authorized": "yes"})


def test_free_text_is_optional_and_capped():
    assert onboarding.validate("extra", "  Active TS clearance  ") == "Active TS clearance"
    assert onboarding.validate("extra", "") == ""
    with pytest.raises(SurveyError):
        onboarding.validate("extra", "x" * (onboarding.TEXT_LIMIT + 1))
    with pytest.raises(SurveyError):
        onboarding.validate("extra", 5)


def test_priorities_rank_every_option_exactly_once():
    order = [o["value"] for o in onboarding.step("priorities")["options"]]
    ranked = list(reversed(order))
    assert onboarding.validate("priorities", ranked) == ranked
    for bad in (order[:-1], order + [order[0]], [*order[:-1], "fame"], "pay"):
        with pytest.raises(SurveyError):
            onboarding.validate("priorities", bad)


def test_an_unknown_step_or_an_upload_step_is_refused():
    with pytest.raises(SurveyError, match="no such question"):
        onboarding.validate("favourite_colour", "green")
    with pytest.raises(SurveyError, match="upload"):
        onboarding.validate("resume", {"name": "cv.docx"})


# --- saving answers: answers.json and the uploads, in the onboarding folder ---

DOCX = b"PK\x03\x04" + b"\x00" * 60  # a .docx is a zip file
PDF = b"%PDF-1.7\n" + b"\x00" * 60
PRIORITY_ORDER = [o["value"] for o in onboarding.step("priorities")["options"]]
ANSWERS = {  # a valid answer to every step that isn't an upload
    "personal": {"name": "Ada Lovelace", "email": "ada@example.com"},
    "education": {"college": "Example University", "majors": "Mathematics"},
    "fields": ["Finance & Banking"],
    "titles": ["Financial Analyst"],
    "companies": [{"name": "Fidelity", "selected": True}],
    "links": {"linkedin": "https://www.linkedin.com/in/ada"},
    "location": {"home": "Boston, MA"},
    "workplace": ["Hybrid"],
    "experience": "entry",
    "authorization": {"authorized": True, "sponsorship": False},
    "extra": "",
    "priorities": PRIORITY_ORDER,
}


def test_a_new_survey_starts_at_the_first_question_without_writing_anything(tmp_path):
    folder = tmp_path / "onboarding"
    view = Onboarding(folder).view()
    assert view["steps"] == onboarding.STEPS
    assert view["answers"] == {} and view["suggested"] is None
    assert view["next"] == "personal" and view["complete"] is False
    assert not folder.exists()


def test_answers_are_saved_tidied_and_read_back_after_a_restart(tmp_path):
    folder = tmp_path / "onboarding"
    view = Onboarding(folder).answer("fields", ["finance & banking", "Space Tech"])
    assert view["answers"]["fields"] == ["Finance & Banking", "Space Tech"]
    assert view["next"] == "personal"
    saved = json.loads((folder / "answers.json").read_text(encoding="utf-8"))
    assert saved["answers"] == {"fields": ["Finance & Banking", "Space Tech"]}
    assert saved["version"] == onboarding.VERSION and saved["updated"]
    assert Onboarding(folder).view()["answers"]["fields"] == ["Finance & Banking", "Space Tech"]


def test_a_refused_answer_changes_nothing(tmp_path):
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    with pytest.raises(SurveyError):
        store.answer("fields", [])
    assert store.view()["answers"]["fields"] == ["Finance & Banking"]


def test_the_next_question_is_the_first_one_unanswered_until_all_are(tmp_path):
    store = Onboarding(tmp_path)
    store.answer("titles", ["Financial Analyst"])  # answered out of order, by going back
    assert store.view()["next"] == "personal"
    for step_id, value in ANSWERS.items():
        store.answer(step_id, value)
    assert store.view()["next"] == "resume"
    store.save_file("resume", "My CV.docx", DOCX)
    assert store.view()["next"] == "cover_letter"
    store.skip("cover_letter")
    view = store.view()
    assert view["next"] is None and view["complete"] is True


def test_an_upload_is_saved_under_the_steps_own_name_and_replaces_the_last(tmp_path):
    store = Onboarding(tmp_path)
    view = store.save_file("resume", "../../My CV.DOCX", DOCX)
    assert view["answers"]["resume"] == {"name": "My CV.DOCX", "file": "resume.docx", "size": 64}
    assert (tmp_path / "resume.docx").read_bytes() == DOCX
    view = store.save_file("resume", "cv.pdf", PDF)
    assert view["answers"]["resume"]["file"] == "resume.pdf"
    assert not (tmp_path / "resume.docx").exists()  # one template per step
    assert sorted(p.name for p in tmp_path.iterdir()) == ["answers.json", "resume.pdf"]


def test_uploaded_resume_is_made_available_to_the_packet_builder(tmp_path):
    store = Onboarding(tmp_path)
    store.save_file("resume", "cv.docx", DOCX)
    store.answer("titles", ["AI Engineer"])
    sources = store.resume_dir()
    assert (sources / "resume.docx").read_bytes() == DOCX
    assert json.loads((sources / "setup-answers.json").read_text(encoding="utf-8")) == {
        "titles": ["AI Engineer"]
    }


def test_survey_pay_and_location_priorities_affect_the_supported_rank_keys():
    prefs = onboarding.prefs_for_answers(
        Prefs(rank=("fde", "effort")),
        {"priorities": ["pay", "location", "mission"], "location": {"home": "Boston, MA"}},
    )
    assert prefs.rank == ("comp", "location", "fde", "effort")
    assert prefs.home == "Boston, MA"


@pytest.mark.parametrize(
    "name, data, problem",
    [
        ("cv.exe", DOCX, "isn't a document"),
        ("cv", DOCX, "isn't a document"),
        ("cv.docx", b"", "empty"),
        ("cv.docx", b"%PDF-1.7 not a zip", "isn't a .docx"),
        ("cv.pdf", DOCX, "isn't a .pdf"),
        ("cv.md", b"\xff\xfe\x00bad", "isn't a .md"),
    ],
)
def test_an_upload_that_is_not_a_document_is_refused(tmp_path, name, data, problem):
    store = Onboarding(tmp_path)
    with pytest.raises(SurveyError, match=problem):
        store.save_file("resume", name, data)
    assert "resume" not in store.view()["answers"]


def test_an_upload_too_big_or_for_a_question_that_takes_none_is_refused(tmp_path):
    store = Onboarding(tmp_path)
    with pytest.raises(SurveyError, match="too big"):
        store.save_file("resume", "cv.txt", b"x" * (onboarding.UPLOAD_LIMIT + 1))
    with pytest.raises(SurveyError, match="doesn't take a file"):
        store.save_file("fields", "cv.txt", b"hello")


def test_skipping_the_cover_letter_drops_its_upload_and_asks_for_one_to_be_written(tmp_path):
    store = Onboarding(tmp_path)
    store.save_file("cover_letter", "letter.txt", b"Dear team,")
    view = store.skip("cover_letter")
    assert view["answers"]["cover_letter"] is None  # None: write one for them
    assert not (tmp_path / "cover_letter.txt").exists()


def test_only_an_optional_question_can_be_skipped(tmp_path):
    store = Onboarding(tmp_path)
    with pytest.raises(SurveyError, match="needed"):
        store.skip("resume")
    with pytest.raises(SurveyError, match="needed"):
        store.skip("fields")


def test_company_suggestions_are_kept_with_the_answers_they_came_from(tmp_path):
    store = Onboarding(tmp_path)
    basis = {"fields": ["Finance & Banking"], "titles": ["Financial Analyst"]}
    view = store.save_suggestions(basis, [{"name": "Fidelity", "why": "asset manager"}])
    assert view["suggested"] == {
        "basis": basis,
        "companies": [{"name": "Fidelity", "why": "asset manager"}],
    }
    assert Onboarding(tmp_path).view()["suggested"] == view["suggested"]


def test_the_selected_companies_are_the_ticked_ones(tmp_path):
    store = Onboarding(tmp_path)
    assert store.selected_companies() == []
    store.answer(
        "companies",
        [{"name": "Fidelity", "selected": True}, {"name": "Vanguard", "selected": False},
         {"name": "Globex", "selected": True, "custom": True}],
    )  # fmt: skip
    assert store.selected_companies() == ["Fidelity", "Globex"]


@pytest.mark.parametrize("text", ["{not json", "[]", '{"answers": []}'])
def test_an_unreadable_answers_file_is_an_error_not_a_fresh_start(tmp_path, text):
    (tmp_path / "answers.json").write_text(text, encoding="utf-8")
    with pytest.raises(OnboardingError, match="answers.json"):
        Onboarding(tmp_path).view()


def test_answers_from_two_threads_both_land(tmp_path):
    store = Onboarding(tmp_path)
    steps = [("fields", ["Finance & Banking"]), ("titles", ["Financial Analyst"])]
    threads = [threading.Thread(target=store.answer, args=s) for s in steps]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert set(Onboarding(tmp_path).view()["answers"]) == {"fields", "titles"}


def test_folder_comes_from_the_environment_or_the_project(tmp_path):
    assert onboarding.folder(tmp_path, {}) == tmp_path / "onboarding"
    env = {"JOB_PIPELINE_ONBOARDING": "setup"}
    assert onboarding.folder(tmp_path, env) == tmp_path / "setup"
    elsewhere = tmp_path / "abs"
    assert onboarding.folder(tmp_path, {"JOB_PIPELINE_ONBOARDING": str(elsewhere)}) == elsewhere


# --- pulling jobs from the approved companies, in the background ---


def wait_for(check, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


class FakeFetch:
    """Stands in for one company's pull: records the company and answers from results; with
    hold, each waits until the test releases it."""

    def __init__(self, results: dict | None = None, hold: bool = False):
        self.results = results or {}
        self.calls: list[str] = []
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def __call__(self, company: str) -> dict:
        self.calls.append(company)
        self.release.wait(10)
        result = self.results.get(company, {"state": "done", "jobs": 3, "message": "3 jobs"})
        if isinstance(result, Exception):
            raise result
        return result


def test_nothing_is_pulled_until_asked():
    assert onboarding.Pull(FakeFetch()).snapshot() == {"state": "idle", "companies": []}


def test_a_pull_goes_through_each_company_in_turn_and_reports_each():
    fetch = FakeFetch(hold=True)
    pull = onboarding.Pull(fetch)
    view = pull.start(["Fidelity", "Vanguard"])
    assert view["state"] == "running"
    assert [c["name"] for c in view["companies"]] == ["Fidelity", "Vanguard"]
    wait_for(lambda: pull.snapshot()["companies"][0]["state"] == "running")
    assert pull.snapshot()["companies"][1]["state"] == "queued"
    fetch.release.set()
    assert pull.wait_idle(10)
    done = pull.snapshot()
    assert done["state"] == "done" and done["started"] <= done["ended"]
    assert fetch.calls == ["Fidelity", "Vanguard"]
    assert done["companies"][0] == {
        "name": "Fidelity", "state": "done", "jobs": 3, "source": None, "message": "3 jobs",
    }  # fmt: skip


def test_one_company_failing_never_stops_the_others():
    fetch = FakeFetch({"Fidelity": RuntimeError("board is down")})
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard"])
    assert pull.wait_idle(10)
    first, second = pull.snapshot()["companies"]
    assert (first["state"], first["message"]) == ("failed", "board is down")
    assert second["state"] == "done"


def test_the_same_companies_are_not_pulled_twice_but_a_new_list_starts_over():
    fetch = FakeFetch(hold=True)
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard"])
    wait_for(lambda: fetch.calls == ["Fidelity"])
    pull.start(["Fidelity", "Vanguard"])  # the page asking again: carry on
    pull.start(["Globex"])  # the list changed: the old pull stops after its company
    fetch.release.set()
    assert pull.wait_idle(10)
    assert fetch.calls == ["Fidelity", "Globex"]
    assert [c["name"] for c in pull.snapshot()["companies"]] == ["Globex"]
    pull.start(["Globex"])  # finished with this list already
    assert pull.wait_idle(10) and fetch.calls == ["Fidelity", "Globex"]


def test_finding_a_companys_job_board_is_the_first_pull_step():
    find = onboarding.board_finder(
        {"Fidelity": {"source": "workday", "tenant": "fmr"}, "Epic": {"source": "none"}}
    )
    assert find("fidelity") == {
        "state": "done", "source": "workday", "jobs": None,
        "message": "workday job board found: ready to scan",
    }  # fmt: skip
    for name in ("Epic", "Globex"):
        assert find(name) == {
            "state": "skipped", "source": None, "jobs": None,
            "message": "no job board on file yet",
        }  # fmt: skip

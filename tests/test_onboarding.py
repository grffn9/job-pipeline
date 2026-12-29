import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_pipeline import file_lock, file_retry, match, onboarding
from job_pipeline.models import Job
from job_pipeline.onboarding import Onboarding, OnboardingError, SurveyError
from job_pipeline.prefs import RANK_KEYS, Prefs

ORDER = [
    "personal",
    "education",
    "fields",
    "titles",
    "company_types",
    "companies",
    "experiences",
    "resume",
    "cover_letter",
    "references",
    "links",
    "location",
    "workplace",
    "experience",
    "authorization",
    "extra",
    "causes",
    "priorities",
]


def files_in(folder):
    """The files in folder, less the empty lock file a save leaves beside answers.json."""
    return sorted(p.name for p in folder.iterdir() if p.name != ".answers.json.lock")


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
        {"name": "Acme Corp", "why": "builds rockets", "selected": True, "custom": False,
         "type": "", "careers": ""},
        {"name": "Globex", "why": "", "selected": False, "custom": True,
         "type": "", "careers": ""},
    ]  # fmt: skip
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
        "exhibitions": "",
        "github": "",
        "website": "",
    }
    for bad in ("linkedin.com/in/ada", "javascript:alert(1)", "https://", "ftp://x.com"):
        with pytest.raises(SurveyError, match="LinkedIn"):
            onboarding.validate("links", {"linkedin": bad})
    with pytest.raises(SurveyError, match="unknown"):
        onboarding.validate("links", {"myspace": "https://myspace.com/ada"})


def test_a_required_field_must_be_filled_and_yes_no_may_go_unsaid():
    assert onboarding.validate("location", {"relocate": True}) == {"relocate": True}
    with pytest.raises(SurveyError, match="City"):
        onboarding.validate("personal", {**BASICS, "city": "  "})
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


BASICS = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston", "state": "MA"}


def test_the_basics_ask_where_you_live_and_tidy_the_state_and_zip():
    value = onboarding.validate(
        "personal", {**BASICS, "city": " Austin ", "state": " texas ", "zip": "78701"}
    )
    assert (value["city"], value["state"], value["zip"]) == ("Austin", "TX", "78701")
    assert onboarding.validate("personal", {**BASICS, "state": "ma"})["state"] == "MA"
    assert onboarding.validate("personal", {**BASICS, "zip": "03903-1234"})["zip"] == "03903-1234"
    assert onboarding.validate("personal", BASICS)["zip"] == ""  # the zip is optional
    assert onboarding.validate("personal", {**BASICS, "state": "Ontario"})["state"] == "Ontario"
    for bad in ("7870", "ABCDE", "787011"):
        with pytest.raises(SurveyError, match="ZIP"):
            onboarding.validate("personal", {**BASICS, "zip": bad})
    with pytest.raises(SurveyError, match="State"):
        onboarding.validate("personal", {**BASICS, "state": ""})


def test_the_basics_need_a_first_and_a_last_name():
    # Applications ask for both, so a one-word name can't fill the applicant profile.
    for one in ("Ada", "  Ada  "):
        with pytest.raises(SurveyError, match="last name"):
            onboarding.validate("personal", {**BASICS, "name": one})
    with pytest.raises(SurveyError, match="Full name is needed"):
        onboarding.validate("personal", {**BASICS, "name": " "})
    assert onboarding.validate("personal", {**BASICS, "name": " Ada  Lovelace "})["name"] == (
        "Ada Lovelace"
    )
    assert onboarding.validate("personal", {**BASICS, "name": "Juan de la Cruz"})["name"] == (
        "Juan de la Cruz"
    )


def test_the_view_says_when_a_saved_name_has_no_last_name(tmp_path):
    store = Onboarding(tmp_path / "onboarding")
    assert store.view()["needs_last_name"] is False  # nothing saved yet: the survey asks
    store.answer("personal", BASICS)
    assert store.view()["needs_last_name"] is False
    # An answer saved before both names were required stays as it was.
    record = json.loads(store.path.read_text(encoding="utf-8"))
    record["answers"]["personal"]["name"] = "Ada"
    store.path.write_text(json.dumps(record), encoding="utf-8")
    assert store.view()["needs_last_name"] is True


def test_home_is_the_basics_city_and_state_or_an_older_saved_answer():
    personal = onboarding.validate("personal", {**BASICS, "zip": "02108"})
    assert onboarding.home({"personal": personal}) == "Boston, MA"
    assert onboarding.home({"personal": personal}, with_zip=True) == "Boston, MA 02108"
    assert onboarding.home({"location": {"home": "Arden, ME"}}) == "Arden, ME"  # older survey
    assert onboarding.home({}) == ""


def test_company_types_are_ranked_before_the_companies_are_suggested():
    spec = onboarding.step("company_types")
    assert spec["kind"] == "rank"
    assert {"startup", "small", "midsize", "large"} <= {o["value"] for o in spec["options"]}
    assert ORDER.index("company_types") == ORDER.index("companies") - 1
    order = [o["value"] for o in spec["options"]]
    assert onboarding.validate("company_types", order[::-1]) == order[::-1]


def test_company_types_can_be_left_out_but_one_must_stay():
    order = [o["value"] for o in onboarding.step("company_types")["options"]]
    wanted = ["startup", "large", "midsize"]  # government and nonprofits switched off
    assert onboarding.validate("company_types", wanted) == wanted
    assert onboarding.validate("company_types", ["small"]) == ["small"]
    assert onboarding.validate("company_types", order) == order  # an older answer: all on
    for bad in ([], ["startup", "startup"], ["startup", "moon base"], "startup", [1]):
        with pytest.raises(SurveyError, match="Company types"):
            onboarding.validate("company_types", bad)


def test_priorities_still_rank_every_option():
    order = [o["value"] for o in onboarding.step("priorities")["options"]]
    assert onboarding.validate("priorities", order[::-1]) == order[::-1]
    with pytest.raises(SurveyError, match="Priorities"):
        onboarding.validate("priorities", order[:-1])


def test_the_company_mix_splits_only_across_the_types_left_on():
    on = onboarding.validate("company_types", ["startup", "large"])
    assert onboarding.company_mix(on) == [("startup", 67), ("large", 33)]
    (only,) = onboarding.company_mix(onboarding.validate("company_types", ["small"]))
    assert only == ("small", onboarding.SUGGEST_TOTAL)
    every = [o["value"] for o in onboarding.step("company_types")["options"]]
    assert [t for t, _ in onboarding.company_mix(every)] == every  # an older answer: all on


def test_only_the_priorities_screen_starts_the_job_pull():
    assert [s["id"] for s in onboarding.STEPS if s.get("pull")] == ["priorities"]


def test_the_company_mix_gives_higher_ranked_types_more_of_the_list():
    mix = onboarding.company_mix(["large", "midsize", "growth", "startup", "small", "public"])
    assert mix == [("large", 29), ("midsize", 24), ("growth", 19), ("startup", 14),
                   ("small", 9), ("public", 5)]  # fmt: skip
    assert sum(n for _, n in onboarding.company_mix(["a", "b", "c"], total=50)) == 50
    assert onboarding.company_mix([]) == []


def test_the_suggestion_basis_is_everything_the_company_list_is_drawn_from():
    answers = {
        "personal": onboarding.validate("personal", BASICS),
        "fields": ["Finance & Banking"],
        "titles": ["Financial Analyst"],
        "company_types": ["startup", "large"],
    }
    assert onboarding.suggest_basis(answers) == {
        "fields": ["Finance & Banking"],
        "titles": ["Financial Analyst"],
        "company_types": ["startup", "large"],
        "home": "Boston, MA",
        "count": onboarding.SUGGEST_TOTAL,
    }
    assert onboarding.suggest_basis({}) == {
        "fields": [], "titles": [], "company_types": [], "home": "", "count": 100
    }  # fmt: skip
    assert onboarding.suggest_basis({"company_count": 20})["count"] == 20


def test_the_companies_screen_offers_1_to_100_companies_to_suggest():
    assert onboarding.step("companies")["suggest_max"] == onboarding.SUGGEST_TOTAL == 100
    assert onboarding.check_count(1) == 1 and onboarding.check_count(100) == 100


@pytest.mark.parametrize("bad", [0, 101, -5, 2.5, "20", True, None, [20]])
def test_a_company_count_outside_1_to_100_is_refused(tmp_path, bad):
    store = Onboarding(tmp_path)
    with pytest.raises(SurveyError, match="1 to 100"):
        store.save_count(bad)
    assert not store.path.exists()


def test_an_answer_saved_while_another_reader_has_the_answers_open_is_kept(tmp_path):
    # The server reading answers.json (or a CLI run) holds it open; on Windows that refuses
    # replacing it until the reader closes it, which must not fail the save.
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    errors = []

    def save():
        try:
            store.answer("fields", ["Healthcare"])
        except Exception as e:  # noqa: BLE001 - reported below
            errors.append(e)

    with store.path.open(encoding="utf-8"):
        saving = threading.Thread(target=save)
        saving.start()
        saving.join(0.3)  # the save is under way while the file is held open
    saving.join(10)
    assert errors == []
    assert Onboarding(tmp_path).view()["answers"]["fields"] == ["Healthcare"]


def test_a_save_windows_refuses_to_rename_over_answers_json_is_tried_again(tmp_path, monkeypatch):
    # On Windows the rename of the staged .answers.json.<tmp> over answers.json is refused
    # (WinError 5, a PermissionError) while the server or a virus scan has answers.json open.
    # The save tries again briefly instead of failing, on every platform.
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    refused, real = [], onboarding.os.replace

    def busy_once(src, dst, *args, **kwargs):
        if Path(dst) == store.path and not refused:
            refused.append(Path(src).name)
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(onboarding.os, "replace", busy_once)
    monkeypatch.setattr(file_retry, "POLL", 0)
    store.answer("fields", ["Healthcare"])
    assert refused and refused[0].startswith(".answers.json.")
    assert Onboarding(tmp_path).view()["answers"]["fields"] == ["Healthcare"]
    assert files_in(tmp_path) == ["answers.json"]  # no staged file left


def test_a_save_still_refused_after_the_wait_fails_and_keeps_the_old_answers(tmp_path, monkeypatch):
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    real = onboarding.os.replace

    def busy(src, dst, *args, **kwargs):
        if Path(dst) == store.path:
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(onboarding.os, "replace", busy)
    monkeypatch.setattr(file_retry, "WAIT", 0.05)
    monkeypatch.setattr(file_retry, "POLL", 0)
    with pytest.raises(PermissionError):
        store.answer("fields", ["Healthcare"])
    assert Onboarding(tmp_path).view()["answers"]["fields"] == ["Finance & Banking"]
    assert files_in(tmp_path) == ["answers.json"]


def test_a_read_windows_refuses_while_the_answers_are_replaced_is_tried_again(
    tmp_path, monkeypatch
):
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    refused, real = [], Path.read_text

    def busy_once(self, *args, **kwargs):
        if self == store.path and not refused:
            refused.append(self)
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", busy_once)
    assert store.view()["answers"]["fields"] == ["Finance & Banking"] and refused


def test_the_company_count_is_saved_with_the_answers_and_stales_an_older_list(tmp_path):
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    drafted = store.save_suggestions(store.view()["basis"], [{"name": "Fidelity"}])
    assert drafted["suggested"]["basis"] == drafted["basis"]  # fresh
    view = store.save_count(20)
    assert view["answers"]["company_count"] == 20
    assert view["basis"]["count"] == 20
    assert view["suggested"]["basis"] != view["basis"]  # drafted for 100: stale now
    assert Onboarding(tmp_path).view()["basis"]["count"] == 20  # a reload keeps it
    assert onboarding.next_step(view["answers"]) == "personal"  # not a question of its own


def test_a_list_drafted_before_the_count_was_asked_counts_as_100(tmp_path):
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    older = {k: v for k, v in store.view()["basis"].items() if k != "count"}
    view = store.save_suggestions(older, [{"name": "Fidelity"}])
    assert view["suggested"]["basis"] == view["basis"]  # not stale


def test_companies_keep_their_type_and_own_careers_site_but_never_a_job_board():
    (company,) = onboarding.validate(
        "companies",
        [{"name": "Acme", "type": "startup", "careers": "https://acme.com/careers"}],
    )
    assert (company["type"], company["careers"]) == ("startup", "https://acme.com/careers")
    for board in ("https://www.linkedin.com/company/acme/jobs", "https://indeed.com/cmp/acme"):
        with pytest.raises(SurveyError, match="own careers site"):
            onboarding.validate("companies", [{"name": "Acme", "careers": board}])


def test_title_suggestions_come_from_the_built_in_lists_or_the_ai_for_custom_fields():
    assert onboarding.needs_ai_titles(["Finance & Banking", "Space Tech", "space tech"]) == [
        "Space Tech"
    ]
    titles = onboarding.titles_for(
        ["Finance & Banking", "Space Tech"], {"Space Tech": ["Orbital Analyst"]}
    )
    assert titles["Finance & Banking"] == onboarding.TITLE_SUGGESTIONS["Finance & Banking"]
    assert titles["Space Tech"] == ["Orbital Analyst"]
    assert onboarding.titles_for(["Underwater Basket Weaving"], {}) == {}


# --- saving answers: answers.json and the uploads, in the onboarding folder ---

DOCX = b"PK\x03\x04" + b"\x00" * 60  # a .docx is a zip file
PDF = b"%PDF-1.7\n" + b"\x00" * 60
# How a real file of each kind an upload takes begins.
REAL_FILES = {
    ".docx": DOCX,
    ".pdf": PDF,
    ".doc": bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 60,
    ".odt": b"PK\x03\x04" + b"\x00" * 26 + b"mimetypeapplication/vnd.oasis.opendocument.text",
    ".rtf": rb"{\rtf1\ansi\deff0 {\fonttbl {\f0 Arial;}} Ada Lovelace\par}",
    ".md": b"# Ada Lovelace\n",
    ".txt": "Ada Lovelace, résumé\n".encode(),
    ".pptx": b"PK\x03\x04" + b"\x00" * 60,
    ".png": bytes.fromhex("89504e470d0a1a0a0000000d49484452"),
    ".jpg": bytes.fromhex("ffd8ffe000104a46494600"),
    ".jpeg": bytes.fromhex("ffd8ffe1001845786966"),
}
PRIORITY_ORDER = [o["value"] for o in onboarding.step("priorities")["options"]]
ANSWERS = {  # a valid answer to every step that isn't an upload
    "personal": BASICS,
    "education": {"college": "Example University", "majors": "Mathematics"},
    "fields": ["Finance & Banking"],
    "titles": ["Financial Analyst"],
    "company_types": ["large", "midsize", "growth", "startup", "small", "public"],
    "companies": [{"name": "Fidelity", "selected": True}],
    "experiences": [{"title": "Analyst intern", "description": "Built a risk model."}],
    "links": {"linkedin": "https://www.linkedin.com/in/ada"},
    "location": {"relocate": None},
    "workplace": ["Hybrid"],
    "experience": "entry",
    "authorization": {"authorized": True, "sponsorship": False},
    "extra": "",
    "causes": "Climate and clean energy",
    "priorities": PRIORITY_ORDER,
}


def test_a_new_survey_starts_at_the_first_question_without_writing_anything(tmp_path):
    folder = tmp_path / "onboarding"
    view = Onboarding(folder).view()
    assert view["steps"] == onboarding.STEPS
    assert view["answers"] == {} and view["suggested"] is None
    assert view["commute"] is None and view["titles_suggested"] == {}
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


def test_an_unfinished_survey_asks_an_unneeded_question_in_turn(tmp_path):
    store = Onboarding(tmp_path)
    for step_id, value in ANSWERS.items():
        if step_id != "experiences":
            store.answer(step_id, value)
    # Unfinished, so an unneeded question still comes in turn: a reload doesn't skip it.
    assert store.view()["next"] == "experiences"
    store.save_file("resume", "My CV.docx", DOCX)
    assert store.view()["next"] == "experiences"
    store.skip("cover_letter")
    view = store.view()  # every needed question answered: finished without the experiences
    assert view["next"] is None and view["complete"] is True


def test_an_upload_is_saved_under_the_steps_own_name_and_replaces_the_last(tmp_path):
    store = Onboarding(tmp_path)
    view = store.save_file("resume", "../../My CV.DOCX", DOCX)
    assert view["answers"]["resume"] == {"name": "My CV.DOCX", "file": "resume.docx", "size": 64}
    assert (tmp_path / "resume.docx").read_bytes() == DOCX
    view = store.save_file("resume", "cv.pdf", PDF)
    assert view["answers"]["resume"]["file"] == "resume.pdf"
    assert not (tmp_path / "resume.docx").exists()  # one template per step
    assert files_in(tmp_path) == ["answers.json", "resume.pdf"]


def _full_disk(monkeypatch):
    """Every save of answers.json fails, as on a full disk; uploads still fit."""
    real = onboarding._write_atomic

    def write(path, data):
        if path.name == "answers.json":
            raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(onboarding, "_write_atomic", write)


@pytest.mark.parametrize(
    ("name", "data"), [("new.docx", DOCX + b"new"), ("new.pdf", PDF)], ids=["same", "other"]
)
@pytest.mark.parametrize("step", ["resume", "cover_letter"])
def test_an_upload_that_cant_be_recorded_leaves_the_earlier_one(
    tmp_path, monkeypatch, step, name, data
):
    store = Onboarding(tmp_path)
    store.save_file(step, "old.docx", DOCX)
    before = store.path.read_bytes()
    with monkeypatch.context() as m:
        _full_disk(m)
        with pytest.raises(OSError, match="No space"):
            store.save_file(step, name, data)
    assert store.path.read_bytes() == before
    assert store.uploaded(step) == (tmp_path / f"{step}.docx", "old.docx")
    assert (tmp_path / f"{step}.docx").read_bytes() == DOCX
    assert files_in(tmp_path) == ["answers.json", f"{step}.docx"]  # nor a file nobody asked for


@pytest.mark.parametrize("step", ["resume", "cover_letter"])
def test_a_skip_that_cant_be_recorded_keeps_the_upload(tmp_path, monkeypatch, step):
    store = Onboarding(tmp_path)
    store.save_file(step, "old.docx", DOCX)
    with monkeypatch.context() as m:
        _full_disk(m)
        with pytest.raises(OSError, match="No space"):
            store.skip(step)
    assert store.uploaded(step) == (tmp_path / f"{step}.docx", "old.docx")
    assert store.skip(step)["answers"][step] is None
    assert files_in(tmp_path) == ["answers.json"]


def test_an_upload_that_cant_be_recorded_leaves_a_drafted_letter(tmp_path, monkeypatch):
    store = Onboarding(tmp_path)
    store.skip("cover_letter")
    (tmp_path / "cover_letter.docx").write_bytes(b"the draft")
    with monkeypatch.context() as m:
        _full_disk(m)
        with pytest.raises(OSError, match="No space"):
            store.save_file("cover_letter", "mine.docx", DOCX)
    assert store.letter_draft().read_bytes() == b"the draft"
    assert store.save_file("cover_letter", "mine.docx", DOCX)["letter_drafted"] is False
    assert store.uploaded("cover_letter")[0].read_bytes() == DOCX
    assert not (tmp_path / "cover_letter.docx").exists()


def test_an_upload_of_the_same_kind_replaces_the_last_each_time(tmp_path):
    store = Onboarding(tmp_path)
    for n in range(4):
        data = DOCX + bytes([n])
        store.save_file("resume", f"cv{n}.docx", data)
        path, name = store.uploaded("resume")
        assert (path.read_bytes(), name) == (data, f"cv{n}.docx")
        assert files_in(tmp_path) == ["answers.json", path.name]
        dest = tmp_path.parent / f"{tmp_path.name}-packet{n}"
        assert store.copy_sources(dest)["resume"] == "template.docx"
        assert (dest / "template.docx").read_bytes() == data


def test_what_a_stopped_server_left_of_an_upload_goes_with_the_next(tmp_path):
    store = Onboarding(tmp_path)
    store.save_file("resume", "cv.docx", DOCX)
    for name in ("resume-2.docx", "resume.pdf", "resume-2.pdf"):  # never recorded
        (tmp_path / name).write_bytes(b"left")
    assert store.uploaded("resume")[0].name == "resume.docx"
    store.save_file("resume", "new.docx", DOCX)
    assert files_in(tmp_path) == ["answers.json", "resume-2.docx"]


def _in_use(monkeypatch, *names):
    """These files can't be deleted, as one open in another program on Windows."""
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name in names:
            raise PermissionError(13, "The file is in use", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(file_retry, "WAIT", 0)
    monkeypatch.setattr(Path, "unlink", unlink)


def test_an_upload_is_saved_though_the_last_one_cant_be_deleted_yet(tmp_path, monkeypatch):
    store = Onboarding(tmp_path)
    store.save_file("resume", "cv.docx", DOCX)
    with monkeypatch.context() as m:
        _in_use(m, "resume.docx")
        store.save_file("resume", "new.docx", DOCX + b"new")
    assert store.uploaded("resume") == (tmp_path / "resume-2.docx", "new.docx")
    store.save_file("resume", "newer.pdf", PDF)
    assert files_in(tmp_path) == ["answers.json", "resume.pdf"]


def test_a_skipped_letter_that_cant_be_deleted_never_passes_for_a_draft(tmp_path, monkeypatch):
    store = Onboarding(tmp_path)
    store.save_file("cover_letter", "mine.docx", DOCX)
    with monkeypatch.context() as m:
        _in_use(m, "cover_letter.docx")
        with pytest.raises(OSError, match="couldn't delete cover_letter.docx"):
            store.skip("cover_letter")
    assert store.uploaded("cover_letter")[1] == "mine.docx" and store.letter_draft() is None
    assert store.skip("cover_letter")["letter_drafted"] is False


def test_a_packet_gets_the_new_resume_when_it_is_replaced_during_the_copy(tmp_path, monkeypatch):
    # A build reads the survey in its own process, while the server saves another upload.
    survey = tmp_path / "survey"
    Onboarding(survey).save_file("resume", "cv.docx", DOCX)
    real, saved = Path.read_bytes, []

    def replaced(self):
        if not saved:
            saved.append(Onboarding(survey).save_file("resume", "new.pdf", PDF))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", replaced)
    names = Onboarding(survey).copy_sources(tmp_path / "packet")
    assert names["resume"] == "resume.pdf"
    assert files_in(tmp_path / "packet") == ["resume.pdf", "setup-answers.json"]


def test_answers_saved_by_two_processes_at_once_both_land(tmp_path, monkeypatch):
    # Two stores share no thread lock, as the page's and `prefs from-survey`'s don't.
    page, command = Onboarding(tmp_path), Onboarding(tmp_path)
    page.answer("fields", ["Healthcare"])
    other = threading.Thread(target=command.save_synced, args=({"wrote": {"prefs": {}}},))
    real = page._write

    def slow(data):  # the page has read answers.json and not written it yet
        other.start()
        other.join(0.3)
        real(data)

    monkeypatch.setattr(page, "_write", slow)
    page.answer("causes", "Clean water")
    other.join(10)
    assert page.synced() == {"wrote": {"prefs": {}}}
    assert set(page.answers()) == {"fields", "causes"}


CHANGES = {
    "answer": lambda s: s.answer("fields", ["Healthcare"]),
    "answer_companies": lambda s: s.answer_companies([{"name": "Acme", "selected": True}]),
    "save_file": lambda s: s.save_file("resume", "cv.docx", DOCX),
    "skip": lambda s: s.skip("resume"),
    "save_count": lambda s: s.save_count(10),
    "save_suggestions": lambda s: s.save_suggestions({}, []),
    "save_commute": lambda s: s.save_commute("Arden, ME"),
    "save_titles": lambda s: s.save_titles({"Healthcare": ["Nurse"]}),
    "save_title_variants": lambda s: s.save_title_variants({"Nurse": ["RN"]}),
    "add_title_variant": lambda s: s.add_title_variant("Nurse", "RN"),
    "remove_title_variant": lambda s: s.remove_title_variant("Nurse", "RN"),
    "save_synced": lambda s: s.save_synced({}),
    "update_companies": lambda s: s.update_companies(lambda c: c),
    "drop_letter_draft": lambda s: s.drop_letter_draft(),
}


@pytest.mark.parametrize("change", CHANGES)
def test_every_change_waits_for_a_process_that_holds_the_answers(tmp_path, monkeypatch, change):
    store = Onboarding(tmp_path)
    store.save_commute("Arden, ME", error="no draft")
    before = store.path.read_bytes()
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    with file_lock.locked(store.path):
        with pytest.raises(TimeoutError):
            CHANGES[change](store)
        assert store.view()["commute"]["home"] == "Arden, ME"  # a read waits for nobody
        store.clean_saved()  # nothing to clean: needs no lock
    assert store.path.read_bytes() == before
    assert files_in(tmp_path) == ["answers.json"]


# --- the templates as a packet's resume sources ---


def test_an_uploaded_docx_resume_becomes_the_packets_layout_template(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    store.answer("titles", ["AI Engineer"])
    dest = tmp_path / "packet" / "resume"
    assert store.copy_sources(dest) == {"resume": "template.docx", "letter": None}
    assert (dest / "template.docx").read_bytes() == DOCX  # the name tailor-resume keeps as layout
    assert json.loads((dest / "setup-answers.json").read_text(encoding="utf-8")) == {
        "titles": ["AI Engineer"]
    }
    assert sorted(p.name for p in dest.iterdir()) == ["setup-answers.json", "template.docx"]


@pytest.mark.parametrize(
    ("name", "data", "copied"),
    [
        ("cv.pdf", PDF, "resume.pdf"),
        ("cv.md", b"# Ada", "resume.md"),
        ("cv.txt", b"Ada", "resume.txt"),
    ],
)
def test_any_other_resume_is_copied_as_content_not_as_a_layout(tmp_path, name, data, copied):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", name, data)
    dest = tmp_path / "resume"
    assert store.copy_sources(dest)["resume"] == copied
    assert (dest / copied).read_bytes() == data and not (dest / "template.docx").exists()


def test_an_uploaded_cover_letter_is_copied_as_the_letter_template(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    store.save_file("cover_letter", "Letter.PDF", PDF)
    dest = tmp_path / "resume"
    assert store.copy_sources(dest)["letter"] == "cover_letter_template.pdf"
    assert (dest / "cover_letter_template.pdf").read_bytes() == PDF


def test_the_survey_has_no_sources_without_a_resume_file_or_experiences(tmp_path):
    store = Onboarding(tmp_path)
    store.skip("resume")
    assert not store.has_sources()
    with pytest.raises(OnboardingError) as e:
        store.copy_sources(tmp_path / "dest")
    assert str(e.value) == (
        "nothing to write your resume from: add your experiences in Profile "
        "(or upload a resume there)"
    )
    assert not (tmp_path / "dest").exists()
    store.save_file("resume", "cv.docx", DOCX)
    assert store.has_sources()
    (tmp_path / "resume.docx").unlink()  # deleted by hand
    assert not store.has_sources()


def test_saved_experiences_are_sources_without_a_resume_upload(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.skip("resume")
    store.answer("experiences", [{"title": "ML intern, Acme", "description": "Built it."}])
    store.answer("titles", ["AI Engineer"])
    assert store.has_sources()
    dest = tmp_path / "packet" / "resume"
    assert store.copy_sources(dest) == {"resume": None, "letter": None}
    # no template.docx: the resume prompt builds its standard layout
    assert "setup-answers.json" in [p.name for p in dest.iterdir()]
    assert not (dest / "template.docx").exists() and not list(dest.glob("resume.*"))
    assert json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))["titles"] == [
        "AI Engineer"
    ]


PERSONAL = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston", "state": "MA"}
SCHOOL = {"college": "Example University", "majors": "Computer Science"}


def test_without_a_resume_upload_the_header_and_education_come_from_the_profile(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.answer("personal", PERSONAL)
    store.answer("education", SCHOOL)
    store.answer("experiences", [{"title": "ML intern, Acme", "description": "Built it."}])
    store.skip("resume")
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context["personal"]["name"] == "Ada Lovelace"
    assert context["education"]["college"] == "Example University"
    store.save_file("resume", "cv.docx", DOCX)  # the upload gives them: as before
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert "personal" not in context and "education" not in context
    assert "skills" not in context  # none typed


@pytest.mark.parametrize(
    ("name", "data"), [("cv.docx", DOCX), ("cv.pdf", PDF)], ids=["docx", "pdf"]
)
def test_with_a_resume_upload_the_education_steps_skills_still_reach_the_answers(
    tmp_path, name, data
):
    store = Onboarding(tmp_path / "survey")
    store.answer("personal", PERSONAL)
    store.answer("education", {**SCHOOL, "skills": "Python, oil painting, Python"})
    store.answer(
        "experiences", [{"title": "ML intern, Acme", "description": "Built it.", "skills": ["Go"]}]
    )
    store.save_file("resume", name, data)
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context["skills"] == ["Python", "oil painting"]  # the step's own, each once
    assert context["experiences"][0]["skills"] == ["Go"]  # an experience's stay with it


def test_with_a_resume_upload_the_education_answer_stays_out_even_with_skills(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.answer("personal", PERSONAL)
    store.answer("education", {**SCHOOL, "skills": "Python"})
    store.save_file("resume", "cv.docx", DOCX)
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context == {"skills": ["Python"]}  # no school or header lines: the upload has them


def test_without_a_resume_upload_the_skills_stay_in_the_education_answer(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.answer("education", {**SCHOOL, "skills": "Python"})
    store.answer("experiences", [{"title": "ML intern, Acme", "description": "Built it."}])
    store.skip("resume")
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context["education"]["skills"] == "Python" and "skills" not in context


def test_a_skipped_cover_letter_has_no_style_file_until_one_was_drafted_earlier(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    store.skip("cover_letter")
    assert store.view()["letter_drafted"] is False
    assert store.copy_sources(tmp_path / "resume")["letter"] is None
    (tmp_path / "survey" / "cover_letter.docx").write_bytes(DOCX)  # an earlier build's draft
    assert store.view()["letter_drafted"] is True
    assert store.view()["answers"]["cover_letter"] is None  # still the person's own answer
    dest = tmp_path / "resume2"
    assert store.copy_sources(dest)["letter"] == "cover_letter_template.docx"
    assert (dest / "cover_letter_template.docx").read_bytes() == DOCX


def test_an_upload_is_found_under_the_name_it_was_uploaded_as(tmp_path):
    store = Onboarding(tmp_path / "survey")
    assert store.uploaded("resume") is None  # not answered yet
    store.save_file("resume", "My CV.docx", DOCX)
    assert store.uploaded("resume") == (tmp_path / "survey" / "resume.docx", "My CV.docx")
    store.skip("cover_letter")
    (tmp_path / "survey" / "cover_letter.docx").write_bytes(DOCX)  # a draft is no upload
    assert store.uploaded("cover_letter") is None
    assert store.uploaded("fields") is None and store.uploaded("no-such-step") is None
    (tmp_path / "survey" / "resume.docx").unlink()
    assert store.uploaded("resume") is None


@pytest.mark.parametrize("stored", ["../other/resume.docx", "answers.json", "cover_letter.docx", 3])
def test_only_an_upload_steps_own_file_is_ever_found(tmp_path, stored):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    store.save_file("cover_letter", "letter.docx", DOCX)
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "resume.docx").write_bytes(DOCX)
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    saved["answers"]["resume"]["file"] = stored
    store.path.write_text(json.dumps(saved), encoding="utf-8")
    assert store.uploaded("resume") is None


def test_skipping_the_cover_letter_again_keeps_the_drafted_style(tmp_path):
    store = Onboarding(tmp_path)
    store.skip("cover_letter")
    (tmp_path / "cover_letter.docx").write_bytes(DOCX)  # an earlier build's draft
    view = store.skip("cover_letter")
    assert (tmp_path / "cover_letter.docx").read_bytes() == DOCX
    assert view["letter_drafted"] is True
    assert store.letter_draft() == tmp_path / "cover_letter.docx"


def test_skipping_an_uploaded_cover_letter_still_drops_the_upload(tmp_path):
    # An upload of a .docx is saved under the draft's own name: skipping it deletes it.
    store = Onboarding(tmp_path)
    store.save_file("cover_letter", "mine.docx", DOCX)
    view = store.skip("cover_letter")
    assert not (tmp_path / "cover_letter.docx").exists()
    assert view["letter_drafted"] is False and store.letter_draft() is None


def test_dropping_the_drafted_letter_means_the_standard_style_from_then_on(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    store.skip("cover_letter")
    (tmp_path / "survey" / "cover_letter.docx").write_bytes(DOCX)
    view = store.drop_letter_draft()
    assert not (tmp_path / "survey" / "cover_letter.docx").exists()
    assert view["letter_drafted"] is False
    assert view["answers"]["cover_letter"] is None  # still skipped
    assert store.copy_sources(tmp_path / "dest")["letter"] is None
    assert store.drop_letter_draft()["letter_drafted"] is False  # nothing left: no error


def test_dropping_the_draft_never_deletes_an_uploaded_letter(tmp_path):
    store = Onboarding(tmp_path)
    store.save_file("cover_letter", "mine.docx", DOCX)
    view = store.drop_letter_draft()
    assert (tmp_path / "cover_letter.docx").read_bytes() == DOCX
    assert view["answers"]["cover_letter"]["name"] == "mine.docx"


def test_the_next_save_removes_the_old_resume_staging_folder_and_nothing_else(tmp_path):
    # Builds before the packet copied its own sources staged them in the survey's resume/.
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    staging = tmp_path / "survey" / "resume"
    staging.mkdir()
    for name in ("resume.docx", "cover_letter.pdf", "setup-answers.json"):
        (staging / name).write_bytes(b"old")
    store.answer("fields", ["Space Tech"])
    assert not staging.exists()
    assert (tmp_path / "survey" / "resume.docx").read_bytes() == DOCX
    assert files_in(tmp_path / "survey") == ["answers.json", "resume.docx"]


@pytest.mark.parametrize("extra", ["notes.txt", "sub/"])
def test_a_resume_folder_holding_anything_else_is_left_alone(tmp_path, extra):
    store = Onboarding(tmp_path / "survey")
    folder = tmp_path / "survey" / "resume"
    folder.mkdir(parents=True)
    (folder / "resume.docx").write_bytes(b"mine")
    if extra.endswith("/"):
        (folder / extra.rstrip("/")).mkdir()
    else:
        (folder / extra).write_bytes(b"mine")
    store.answer("fields", ["Space Tech"])
    assert (folder / "resume.docx").read_bytes() == b"mine"
    assert (folder / extra.rstrip("/")).exists()


def test_uploading_a_cover_letter_replaces_the_draft(tmp_path):
    store = Onboarding(tmp_path)
    store.skip("cover_letter")
    (tmp_path / "cover_letter.docx").write_bytes(DOCX)
    store.save_file("cover_letter", "mine.pdf", PDF)
    assert not (tmp_path / "cover_letter.docx").exists()
    assert store.view()["letter_drafted"] is False


def test_survey_pay_and_location_priorities_affect_the_supported_rank_keys():
    prefs = onboarding.prefs_for_answers(
        Prefs(rank=("fde", "effort")),
        {"priorities": ["pay", "location"], "personal": BASICS},
    )
    assert prefs.rank == ("comp", "location", "size", "fit", "fde", "effort")  # newer ones
    assert prefs.home == "Boston, MA"


def test_survey_culture_priority_ranks_by_the_culture_key():
    prefs = onboarding.prefs_for_answers(
        Prefs(rank=("fde",)),
        {"priorities": ["culture", "pay"], "personal": BASICS},
    )
    assert prefs.rank == ("culture", "comp", "size", "fit", "fde")
    assert onboarding.PRIORITY_RANK["culture"] == "culture"


def test_survey_benefits_priority_ranks_by_the_benefits_key():
    prefs = onboarding.prefs_for_answers(
        Prefs(rank=("fde",)),
        {"priorities": ["benefits", "pay"], "personal": BASICS},
    )
    assert prefs.rank == ("benefits", "comp", "size", "fit", "fde")
    assert onboarding.PRIORITY_RANK["benefits"] == "benefits"
    assert set(onboarding.PRIORITY_RANK.values()) <= set(RANK_KEYS)


def test_job_title_fit_is_no_longer_a_priority(tmp_path):
    assert "titles" not in PRIORITY_ORDER and "titles" not in onboarding.PRIORITY_RANK
    store = Onboarding(tmp_path)
    store.answer("priorities", PRIORITY_ORDER)
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    saved["answers"]["priorities"].insert(1, "titles")  # as an earlier version saved it
    store.path.write_text(json.dumps(saved), encoding="utf-8")
    view = store.view()
    assert view["answers"]["priorities"] == PRIORITY_ORDER
    assert view["unused_priorities"] == []


def test_the_survey_titles_become_the_prefs_titles_in_the_persons_order():
    answers = {"titles": ["Research Engineer", "AI Engineer", "ai engineer", " "]}
    prefs = onboarding.prefs_for_answers(Prefs(titles=("Old Title",)), answers)
    assert prefs.titles == ("Research Engineer", "AI Engineer")
    assert onboarding.prefs_for_answers(Prefs(titles=("Old Title",)), {}).titles == ("Old Title",)


def test_an_older_priorities_answer_ranks_a_newer_priority_after_the_ones_it_ordered():
    older = [p for p in PRIORITY_ORDER if p != "fit"]  # saved before fit was asked
    prefs = onboarding.prefs_for_answers(Prefs(rank=("fde",)), {"priorities": older})
    assert prefs.rank[-3:] == ("size", "fit", "fde")


def test_company_size_is_a_priority_that_ranks_by_the_size_key():
    assert "size" in PRIORITY_ORDER
    assert onboarding.PRIORITY_RANK["size"] == "size"
    prefs = onboarding.prefs_for_answers(Prefs(rank=("fde",)), {"priorities": ["size", "pay"]})
    assert prefs.rank == ("size", "comp", "fit", "fde")


def test_the_company_types_and_each_companys_type_become_the_size_prefs():
    answers = {
        "company_types": ["startup", "large"],
        "companies": [
            {"name": "Acme AI", "type": "startup", "selected": True},
            {"name": "Fidelity", "type": "large", "selected": False},
            {"name": "My Pick", "type": "", "selected": True, "custom": True},  # typed in
        ],
    }
    prefs = onboarding.prefs_for_answers(Prefs(), answers)
    assert prefs.company_types == ("startup", "large")
    assert prefs.employer_types == (("Acme AI", "startup"), ("Fidelity", "large"))
    kept = Prefs(company_types=("small",), employer_types=(("Beta", "small"),))
    assert onboarding.prefs_for_answers(kept, {}) == kept  # unanswered: the file's own


def test_an_older_priorities_answer_ranks_company_size_and_fit_last():
    older = [p for p in PRIORITY_ORDER if p not in ("size", "fit")]
    prefs = onboarding.prefs_for_answers(Prefs(rank=("fde",)), {"priorities": older})
    assert prefs.rank[-3:] == ("size", "fit", "fde")


def test_the_titles_step_asks_for_the_picks_in_priority_order():
    assert onboarding.step("titles")["ordered"] is True
    assert onboarding.validate("titles", ["Research Engineer", "AI Engineer"]) == [
        "Research Engineer", "AI Engineer",
    ]  # fmt: skip


def test_survey_growth_priority_ranks_by_the_growth_key():
    prefs = onboarding.prefs_for_answers(
        Prefs(rank=("fde",)),
        {"priorities": ["growth", "pay"], "personal": BASICS},
    )
    assert prefs.rank == ("growth", "comp", "size", "fit", "fde")
    assert onboarding.PRIORITY_RANK["growth"] == "growth"


def test_survey_job_security_priority_ranks_by_the_stability_key():
    prefs = onboarding.prefs_for_answers(
        Prefs(rank=("fde",)),
        {"priorities": ["stability", "pay"], "personal": BASICS},
    )
    assert prefs.rank == ("stability", "comp", "size", "fit", "fde")
    assert onboarding.PRIORITY_RANK["stability"] == "stability"
    assert onboarding.unused_priorities({"priorities": ["stability"]}) == []


def test_survey_mission_priority_ranks_by_the_mission_key_with_the_causes_given():
    answers = {
        "priorities": ["mission", "pay", "balance"],
        "causes": "Climate; public health",
        "personal": BASICS,
    }
    prefs = onboarding.prefs_for_answers(Prefs(rank=("fde",)), answers)
    assert prefs.rank == ("mission", "comp", "balance", "size", "fit", "fde")
    assert prefs.mission == "Climate; public health"
    assert onboarding.PRIORITY_RANK["mission"] == "mission"


def test_no_causes_answer_keeps_the_causes_prefs_already_has():
    base = Prefs(mission="education")
    assert onboarding.prefs_for_answers(base, {"causes": ""}).mission == "education"
    assert onboarding.prefs_for_answers(base, {}).mission == "education"
    assert onboarding.prefs_for_answers(Prefs(), {"causes": "  oceans "}).mission == "oceans"


def test_the_causes_question_is_optional_free_text_asked_before_the_priorities():
    spec = onboarding.step("causes")
    assert spec["kind"] == "text" and spec.get("needed") is False
    assert "mission" in spec["help"].lower() or "Mission" in spec["help"]
    assert onboarding.validate("causes", "  climate, public health ") == "climate, public health"
    assert onboarding.validate("causes", "") == ""


def test_a_survey_finished_before_the_causes_question_stays_complete(tmp_path):
    store = Onboarding(tmp_path)
    for step_id, value in ANSWERS.items():
        if step_id != "causes":
            store.answer(step_id, value)
    store.save_file("resume", "My CV.docx", DOCX)
    store.skip("cover_letter")
    view = store.view()
    assert "causes" not in view["answers"]
    assert view["next"] is None and view["complete"] is True
    assert "Mission and impact" not in view["unused_priorities"]


def test_a_survey_set_up_needs_every_step_that_asks_for_something(tmp_path):
    store = Onboarding(tmp_path)
    assert store.view()["set_up"] is False and onboarding.set_up({}) is False
    blank_optional = {"links", "location", "authorization"}  # fields steps with nothing required
    for step_id, value in ANSWERS.items():
        if step_id not in blank_optional:
            store.answer(step_id, value)
    store.skip("resume")
    assert store.view()["set_up"] is False  # the cover letter's upload isn't answered yet
    store.skip("cover_letter")
    view = store.view()
    assert view["complete"] is False and view["next"] == "references"  # still asked
    assert view["set_up"] is True
    answers = store.answers()
    for needed in ("personal", "experience", "companies", "resume"):
        assert onboarding.set_up({k: v for k, v in answers.items() if k != needed}) is False
    for step_id in blank_optional:
        store.answer(step_id, ANSWERS[step_id])
    assert store.view()["complete"] is True and store.view()["set_up"] is True


def test_survey_balance_priority_ranks_by_the_balance_key():
    prefs = onboarding.prefs_for_answers(
        Prefs(rank=("fde",)),
        {"priorities": ["balance", "pay"], "personal": BASICS},
    )
    assert prefs.rank == ("balance", "comp", "size", "fit", "fde")
    assert onboarding.PRIORITY_RANK["balance"] == "balance"
    assert "Work-life balance" not in onboarding.unused_priorities({"priorities": ["balance"]})


ARDEN = Prefs(
    home="Arden, ME",
    commute=(("A", ("Arden, ME", "Ashford, ME")), ("C", ("Boston, MA",))),
    hybrid_only=frozenset({"C"}),
)


def test_a_new_home_replaces_commute_tiers_drafted_for_another_place():
    answers = {"personal": {**BASICS, "city": "Austin", "state": "TX"}}
    prefs = onboarding.prefs_for_answers(ARDEN, answers)
    assert prefs.home == "Austin, TX"
    assert prefs.commute == (("A", ("Austin, TX",)),)  # until tiers are drafted for Austin
    assert prefs.hybrid_only == frozenset()
    drafted = {"home": "Austin, TX", "tiers": {"A": ["Austin, TX"], "B": ["Round Rock, TX"],
                                                "C": ["San Marcos, TX"]}}  # fmt: skip
    prefs = onboarding.prefs_for_answers(ARDEN, answers, drafted)
    assert prefs.commute == (
        ("A", ("Austin, TX",)), ("B", ("Round Rock, TX",)), ("C", ("San Marcos, TX",))
    )  # fmt: skip
    assert prefs.hybrid_only == frozenset({"C"})
    old = {"home": "Arden, ME", "tiers": {"A": ["Arden, ME"], "B": [], "C": []}}
    assert onboarding.prefs_for_answers(ARDEN, answers, old).commute == (("A", ("Austin, TX",)),)


def test_the_home_is_always_in_the_nearest_drafted_tier():
    answers = {"personal": {**BASICS, "city": "Austin", "state": "TX"}}
    drafted = {"home": "Austin, TX", "tiers": {"A": ["Round Rock, TX"], "B": ["Austin, TX"]}}
    prefs = onboarding.prefs_for_answers(ARDEN, answers, drafted)
    assert prefs.commute == (("A", ("Austin, TX", "Round Rock, TX")),)  # B is left empty


def test_the_same_home_keeps_the_commute_tiers_already_in_prefs():
    answers = {"personal": {**BASICS, "city": "arden", "state": "me"}}
    assert onboarding.prefs_for_answers(ARDEN, answers).commute == ARDEN.commute
    assert onboarding.prefs_for_answers(ARDEN, {}).commute == ARDEN.commute


def test_drafted_commute_tiers_are_kept_beside_the_answers(tmp_path):
    store = Onboarding(tmp_path)
    tiers = {"A": ["Austin, TX"], "B": [], "C": []}
    view = store.save_commute("Austin, TX", tiers=tiers)
    assert view["commute"] == {"home": "Austin, TX", "tiers": tiers, "error": ""}
    assert Onboarding(tmp_path).commute() == view["commute"]


def test_a_failed_redraft_keeps_the_tiers_of_the_same_home_only(tmp_path):
    store = Onboarding(tmp_path)
    tiers = {"A": ["Austin, TX"], "B": ["Waco, TX"]}
    store.save_commute("Austin, TX", tiers=tiers)
    for place in ("Austin, TX", "austin, tx"):  # the same home, typed another way
        for _ in range(2):  # a second failure keeps them too
            failed = store.save_commute(place, error="over quota")
            assert failed["commute"] == {"home": place, "tiers": tiers, "error": "over quota"}
    moved = store.save_commute("Denver, CO", error="over quota")
    assert moved["commute"] == {"home": "Denver, CO", "tiers": None, "error": "over quota"}
    again = store.save_commute("Denver, CO", tiers={"A": ["Denver, CO"]})
    assert again["commute"]["error"] == ""


def test_ai_drafted_titles_are_kept_per_field(tmp_path):
    store = Onboarding(tmp_path)
    store.save_titles({"Space Tech": ["Orbital Analyst"]})
    view = store.save_titles({"Ocean Tech": ["Marine Data Analyst"]})
    assert view["titles_suggested"] == {
        "Space Tech": ["Orbital Analyst"], "Ocean Tech": ["Marine Data Analyst"]
    }  # fmt: skip
    assert Onboarding(tmp_path).view()["titles_suggested"] == view["titles_suggested"]


def test_the_view_says_what_a_company_list_would_be_drawn_from_now(tmp_path):
    store = Onboarding(tmp_path)
    store.answer("fields", ["Finance & Banking"])
    assert store.view()["basis"] == onboarding.suggest_basis({"fields": ["Finance & Banking"]})


@pytest.mark.parametrize(
    "name, data, problem",
    [
        ("cv.exe", DOCX, "isn't a document"),
        ("cv", DOCX, "isn't a document"),
        ("cv.docx", b"", "empty"),
        ("cv.docx", b"%PDF-1.7 not a zip", "isn't a .docx"),
        ("cv.pdf", DOCX, "isn't a .pdf"),
        ("cv.md", b"\xff\xfe\x00bad", "isn't a .md"),
        ("cv.rtf", DOCX, "isn't a .rtf"),
    ],
)
def test_an_upload_that_is_not_a_document_is_refused(tmp_path, name, data, problem):
    store = Onboarding(tmp_path)
    with pytest.raises(SurveyError, match=problem):
        store.save_file("resume", name, data)
    assert "resume" not in store.view()["answers"]


@pytest.mark.parametrize("step_id", ["resume", "cover_letter"])
@pytest.mark.parametrize("ext", onboarding.DOCUMENTS)
def test_a_real_file_of_every_document_type_is_accepted(tmp_path, ext, step_id):
    store = Onboarding(tmp_path)
    view = store.save_file(step_id, f"mine{ext}", REAL_FILES[ext])
    assert view["answers"][step_id]["file"] == f"{step_id}{ext}"
    assert (tmp_path / f"{step_id}{ext}").read_bytes() == REAL_FILES[ext]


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
        store.skip("fields")
    with pytest.raises(SurveyError, match="needed"):
        store.skip("experiences")  # not an upload


def test_the_resume_style_upload_can_be_skipped_for_a_standard_layout(tmp_path):
    spec = onboarding.step("resume")
    assert spec["optional"] is True and spec["skip_label"] == "Skip: use a standard style"
    store = Onboarding(tmp_path)
    store.save_file("resume", "cv.docx", DOCX)
    view = store.skip("resume")
    assert view["answers"]["resume"] is None
    assert not (tmp_path / "resume.docx").exists()  # the upload it had is dropped
    assert onboarding.next_step(ANSWERS | {"resume": None, "cover_letter": None}) is None


def test_company_suggestions_are_kept_with_the_answers_they_came_from(tmp_path):
    store = Onboarding(tmp_path)
    basis = {"fields": ["Finance & Banking"], "titles": ["Financial Analyst"]}
    view = store.save_suggestions(basis, [{"name": "Fidelity", "why": "asset manager"}])
    assert view["suggested"] == {
        "basis": basis | {"count": onboarding.SUGGEST_TOTAL},  # drafted for the default 100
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


def test_the_company_list_is_changed_in_one_step_and_checked_as_an_answer(tmp_path):
    store = Onboarding(tmp_path)
    store.answer("companies", [{"name": "Fidelity", "selected": True, "why": "asset manager"}])

    def add(companies):
        return [*companies, {"name": "Globex", "selected": True, "custom": True}]

    view = store.update_companies(add)
    assert [c["name"] for c in view["answers"]["companies"]] == ["Fidelity", "Globex"]
    assert view["answers"]["companies"][0]["why"] == "asset manager"  # the rest kept
    assert store.selected_companies() == ["Fidelity", "Globex"]


def _co(name: str, selected: bool = True, **extra) -> dict:
    return {"name": name, "why": "", "selected": selected, "custom": False, "type": "",
            "careers": ""} | extra  # fmt: skip


@pytest.mark.parametrize(
    ("base", "mine", "now", "merged"),
    [
        # nothing changed on the page: the list stays as it is now
        ([_co("A"), _co("B")], [_co("A"), _co("B")], [_co("B", False), _co("C")],
         [_co("B", False), _co("C")]),
        # nothing changed elsewhere: the page's list, in its order
        ([_co("A"), _co("B")], [_co("B"), _co("C")], [_co("A"), _co("B")], [_co("B"), _co("C")]),
        # different parts of one company changed in each
        ([_co("A"), _co("B")], [_co("a", False), _co("B")],
         [_co("A", type="large", careers="https://a.example"), _co("B")],
         [_co("A", False, type="large", careers="https://a.example"), _co("B")]),
        # ticked on the page but removed elsewhere: it stays removed
        ([_co("A", False), _co("B")], [_co("A"), _co("B")], [_co("B")], [_co("B")]),
        # typed in on the page (so not in base): put back, or ticked with its careers site kept
        ([_co("B")], [_co("A", custom=True), _co("B")], [_co("B")],
         [_co("A", custom=True), _co("B")]),
        ([_co("B")], [_co("A", custom=True), _co("B")],
         [_co("A", False, custom=True, careers="https://a.example"), _co("B")],
         [_co("A", custom=True, careers="https://a.example"), _co("B")]),
        # dropped by a new AI list, but unticked elsewhere since
        ([_co("A"), _co("B")], [_co("B")], [_co("A", False), _co("B")],
         [_co("B"), _co("A", False)]),
    ],
)  # fmt: skip
def test_a_pages_changes_are_made_to_the_company_list_as_it_is_now(
    tmp_path, base, mine, now, merged
):
    store = Onboarding(tmp_path)
    store.update_companies(lambda _: now)
    view = store.answer_companies(mine, base)
    assert view["answers"]["companies"] == store.answers()["companies"] == merged


def test_a_companies_save_that_would_leave_none_ticked_or_has_no_base_saves_nothing(tmp_path):
    store = Onboarding(tmp_path)
    store.answer_companies([_co("A"), _co("B")])  # the first answer needs no base
    store.answer_companies([_co("A"), _co("B")])  # nor does one that changes nothing
    with pytest.raises(onboarding.StaleAnswer, match="reload the page"):
        store.answer_companies([_co("A")])
    store.update_companies(lambda _: [_co("B")])
    with pytest.raises(onboarding.StaleAnswer, match="removed or unchecked"):
        store.answer_companies([_co("A"), _co("B", False)], [_co("A"), _co("B")])
    assert store.answers()["companies"] == [_co("B")]


def test_a_company_added_while_a_pages_save_is_checked_is_kept(tmp_path, monkeypatch):
    store = Onboarding(tmp_path)
    store.answer("companies", [_co("A")])
    check = onboarding.validate

    def add_first(step_id, value):
        monkeypatch.setattr(onboarding, "validate", check)
        store.update_companies(lambda cs: [*cs, _co("B")])
        return check(step_id, value)

    monkeypatch.setattr(onboarding, "validate", add_first)
    store.answer_companies([_co("A")], [_co("A")])
    assert store.selected_companies() == ["A", "B"]


def test_a_company_list_change_the_survey_would_refuse_saves_nothing(tmp_path):
    store = Onboarding(tmp_path)
    store.answer("companies", [{"name": "Fidelity", "selected": True}])
    with pytest.raises(SurveyError, match="select at least 1"):
        store.update_companies(lambda cs: [c | {"selected": False} for c in cs])
    with pytest.raises(SurveyError, match="job board"):
        store.update_companies(
            lambda cs: [*cs, {"name": "X", "careers": "https://www.linkedin.com/company/x"}]
        )
    assert store.selected_companies() == ["Fidelity"]


def test_changing_the_company_list_before_it_is_answered_starts_from_none(tmp_path):
    store = Onboarding(tmp_path)
    store.update_companies(lambda cs: [*cs, {"name": "Globex", "selected": True}])
    assert store.selected_companies() == ["Globex"]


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


def test_profiles_folder_comes_from_the_environment_or_the_project(tmp_path):
    assert onboarding.profiles_folder(tmp_path, {}) == tmp_path / "profiles"
    env = {"JOB_PIPELINE_PROFILES": "accounts"}
    assert onboarding.profiles_folder(tmp_path, env) == tmp_path / "accounts"
    elsewhere = tmp_path / "abs"
    env = {"JOB_PIPELINE_PROFILES": str(elsewhere)}
    assert onboarding.profiles_folder(tmp_path, env) == elsewhere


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


def test_a_pull_hands_each_companys_outcome_to_on_done():
    seen = []
    fetch = FakeFetch({"Vanguard": RuntimeError("board is down")})
    pull = onboarding.Pull(fetch, on_done=lambda name, outcome: seen.append((name, outcome)))
    pull.start(["Fidelity", "Vanguard"])
    assert pull.wait_idle(10)
    assert [(n, o["state"], o["message"]) for n, o in seen] == [
        ("Fidelity", "done", "3 jobs"),
        ("Vanguard", "failed", "board is down"),
    ]
    assert seen[0][1]["jobs"] == 3


def test_a_pull_skips_a_queued_company_no_longer_wanted():
    fetch, seen, dropped = FakeFetch(hold=True), [], set()
    pull = onboarding.Pull(
        fetch,
        on_done=lambda name, outcome: seen.append(name),
        wanted=lambda name: name not in dropped,
    )
    pull.start(["Fidelity", "Vanguard", "Globex"])
    wait_for(lambda: fetch.calls == ["Fidelity"])
    dropped |= {"Fidelity", "Vanguard"}  # the one being pulled carries on
    fetch.release.set()
    assert pull.wait_idle(10)
    assert fetch.calls == seen == ["Fidelity", "Globex"]
    skipped = pull.snapshot()["companies"][1]
    assert (skipped["state"], skipped["message"]) == ("skipped", "no longer checked")
    pull.start(["Fidelity", "Globex"])  # the list without it: nothing left to pull
    assert pull.wait_idle(10) and fetch.calls == ["Fidelity", "Globex"]
    dropped.clear()
    pull.start(["Fidelity", "Vanguard", "Globex"])  # ticked again: it still has to be pulled
    assert pull.wait_idle(10)
    assert "Vanguard" in fetch.calls


def test_a_pull_goes_on_when_the_list_cannot_be_read():
    def unreadable(name):
        raise OnboardingError("answers.json can't be read")

    fetch = FakeFetch()
    pull = onboarding.Pull(fetch, wanted=unreadable)
    pull.start(["Fidelity"])
    assert pull.wait_idle(10)
    assert fetch.calls == ["Fidelity"]


def test_one_company_failing_never_stops_the_others():
    fetch = FakeFetch({"Fidelity": RuntimeError("board is down")})
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard"])
    assert pull.wait_idle(10)
    first, second = pull.snapshot()["companies"]
    assert (first["state"], first["message"]) == ("failed", "board is down")
    assert second["state"] == "done"


def test_a_failed_company_shows_no_server_path_and_logs_it(tmp_path, caplog):
    db = tmp_path / "profiles" / "abc" / "jobs.db"
    fetch = FakeFetch({"Fidelity": RuntimeError(f"can't write {db}: disk I/O error")})
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity"])
    assert pull.wait_idle(10)
    (first,) = pull.snapshot()["companies"]
    assert (first["state"], first["message"]) == ("failed", "can't write jobs.db: disk I/O error")
    assert str(db) in caplog.text


def test_a_scan_error_naming_a_file_shows_only_its_name(tmp_path):
    error = f"OSError: can't read {tmp_path / 'cache' / 'workday.json'}"
    pull = onboarding.Pull(onboarding.board_scanner(SOURCES, FakeScan({"Fidelity": ([], error)}),
                                                    lambda found: None))  # fmt: skip
    pull.start(["Fidelity"])
    assert pull.wait_idle(10)
    assert pull.snapshot()["companies"][0]["message"] == "OSError: can't read workday.json"


def states(pull) -> list[tuple[str, str]]:
    return [(c["name"], c["state"]) for c in pull.snapshot()["companies"]]


def test_the_same_companies_are_not_pulled_twice():
    fetch = FakeFetch(hold=True)
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard"])
    wait_for(lambda: fetch.calls == ["Fidelity"])
    pull.start(["Fidelity", "Vanguard"])  # the page asking again: carry on
    fetch.release.set()
    assert pull.wait_idle(10)
    pull.start(["Vanguard", "Fidelity"])  # finished with these already, in any order
    assert pull.wait_idle(10) and fetch.calls == ["Fidelity", "Vanguard"]


def test_adding_a_company_after_a_pull_scans_only_that_one(tmp_path):
    fetch = FakeFetch({"Vanguard": RuntimeError("board is down")})
    saved = tmp_path / "pull.json"
    pull = onboarding.Pull(fetch, saved=saved)
    pull.start(["Fidelity", "Vanguard"])
    assert pull.wait_idle(10)
    before = pull.snapshot()["companies"]
    fetch.release.clear()
    view = pull.start(["Globex", "Fidelity", "Vanguard"])
    assert view["state"] == "running" and view["ended"] is None
    assert view["companies"][1:] == before  # a failed one is a finished outcome too
    assert saved.exists()  # a restart now carries on with the added one
    fetch.release.set()
    assert pull.wait_idle(10) and not saved.exists()
    assert fetch.calls == ["Fidelity", "Vanguard", "Globex"]
    assert states(pull) == [("Globex", "done"), ("Fidelity", "done"), ("Vanguard", "failed")]


def test_changing_the_list_during_a_pull_scans_each_company_once():
    fetch = FakeFetch(hold=True)
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard", "Acme"])
    wait_for(lambda: fetch.calls == ["Fidelity"])
    view = pull.start(["Fidelity", "Acme", "Globex"])  # one queued goes, one comes
    assert [c["state"] for c in view["companies"]] == ["running", "queued", "queued"]
    fetch.release.set()
    assert pull.wait_idle(10)
    assert fetch.calls == ["Fidelity", "Acme", "Globex"]
    assert {state for _, state in states(pull)} == {"done"}


def test_removing_a_company_leaves_the_rest_as_they_were():
    fetch = FakeFetch()
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard"])
    assert pull.wait_idle(10)
    before = pull.snapshot()
    after = pull.start(["Vanguard"])
    assert after == before | {"companies": before["companies"][1:]}
    assert fetch.calls == ["Fidelity", "Vanguard"]


def test_a_company_put_back_while_it_is_still_being_scanned_is_scanned_once():
    fetch = FakeFetch(hold=True)
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard"])
    wait_for(lambda: fetch.calls == ["Fidelity"])
    pull.start(["Vanguard"])
    view = pull.start(["Fidelity", "Vanguard"])
    assert [c["state"] for c in view["companies"]] == ["running", "queued"]
    fetch.release.set()
    assert pull.wait_idle(10)
    assert fetch.calls == ["Fidelity", "Vanguard"]
    assert states(pull) == [("Fidelity", "done"), ("Vanguard", "done")]


def test_a_company_whose_scan_saved_nothing_as_it_was_removed_is_scanned_once_back():
    fetch = FakeFetch({"Fidelity": {"state": "skipped", "message": onboarding.NOT_LISTED}})
    pull = onboarding.Pull(fetch)
    pull.start(["Fidelity", "Vanguard"])
    assert pull.wait_idle(10)
    fetch.results.clear()
    pull.start(["Fidelity", "Vanguard"])  # on the list again
    assert pull.wait_idle(10)
    assert fetch.calls == ["Fidelity", "Vanguard", "Fidelity"]
    assert states(pull) == [("Fidelity", "done"), ("Vanguard", "done")]


def test_new_titles_or_level_start_the_pull_over():
    fetch = FakeFetch(hold=True)
    pull = onboarding.Pull(fetch)

    def basis(*titles, level="entry"):
        return onboarding.pull_basis({"titles": list(titles), "experience": level})

    pull.start(["Fidelity", "Vanguard"], basis("Nurse"))
    wait_for(lambda: fetch.calls == ["Fidelity"])
    pull.start(["Fidelity"], basis("Teacher"))  # the old pull stops after its company
    wait_for(lambda: fetch.calls == ["Fidelity", "Fidelity"])
    fetch.release.set()
    assert pull.wait_idle(10)
    pull.start(["Fidelity"], basis("Teacher"))
    assert pull.wait_idle(10) and len(fetch.calls) == 2
    pull.start(["Fidelity"], basis("Teacher", level="senior"))
    assert pull.wait_idle(10) and fetch.calls == ["Fidelity"] * 3


def test_a_resumed_pull_knows_the_titles_it_was_started_with(tmp_path):
    saved = tmp_path / "pull.json"
    stuck = lambda company: threading.Event().wait()  # noqa: E731 - the server stops here
    basis = onboarding.pull_basis({"titles": ["Nurse"], "experience": "entry"})
    onboarding.Pull(stuck, saved=saved).start(["Fidelity"], basis)
    fetch = FakeFetch(hold=True)
    pull = onboarding.Pull(fetch, saved=saved)
    pull.resume()
    wait_for(lambda: fetch.calls == ["Fidelity"])
    pull.start(["Fidelity", "Globex"], basis)
    fetch.release.set()
    assert pull.wait_idle(10) and fetch.calls == ["Fidelity", "Globex"]


def test_a_pull_cut_short_by_a_restart_carries_on_where_it_was(tmp_path):
    saved, names = tmp_path / "pull.json", ["Fidelity", "Vanguard", "Globex"]
    stopped = threading.Event()

    def cut_short(company):
        if company == "Vanguard":
            stopped.set()
            threading.Event().wait()  # the server stops here: this never answers
        return {"state": "failed", "message": "board is down"}

    onboarding.Pull(cut_short, saved=saved).start(names)
    assert stopped.wait(10)

    fetch, seen = FakeFetch(hold=True), []
    pull = onboarding.Pull(fetch, on_done=lambda name, _: seen.append(name), saved=saved)
    assert pull.resume()["state"] == "running"
    pull.start(names)  # the page asking for the same list: carries on too
    fetch.release.set()
    assert pull.wait_idle(10)
    assert fetch.calls == seen == ["Vanguard", "Globex"]
    done = pull.snapshot()["companies"]
    assert [(c["state"], c["jobs"]) for c in done] == [("failed", None), ("done", 3), ("done", 3)]
    assert done[0]["message"] == "board is down"
    assert not saved.exists()  # over: the next restart has nothing to carry on with
    assert onboarding.Pull(fetch, saved=saved).resume() == {"state": "idle", "companies": []}


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"companies": [1]}', '{"companies": null}'])
def test_an_unfinished_pull_that_cannot_be_read_is_left(tmp_path, text):
    saved = tmp_path / "pull.json"
    saved.write_text(text, encoding="utf-8")
    pull = onboarding.Pull(FakeFetch(), saved=saved)
    assert pull.resume()["state"] == "idle"
    pull.start(["Fidelity"])
    assert pull.wait_idle(10) and not saved.exists()


def test_a_pull_runs_even_when_it_cannot_be_saved(tmp_path):
    fetch = FakeFetch()
    pull = onboarding.Pull(fetch, saved=tmp_path / "gone" / "pull.json")
    pull.start(["Fidelity"])
    assert pull.wait_idle(10) and fetch.calls == ["Fidelity"]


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


# --- what the scan looks for: the survey's job titles and level ---


def test_the_scan_target_is_the_surveys_titles_and_level():
    answers = {"titles": ["Financial Analyst", "FP&A Analyst"], "experience": "mid"}
    assert onboarding.target_for_answers(answers) == match.Target(
        ("Financial Analyst", "FP&A Analyst"), "mid"
    )
    assert onboarding.target_for_answers({"titles": ["Analyst"]}) == match.Target(("Analyst",))


def test_the_scan_target_carries_the_drafted_variants_of_the_answered_titles():
    answers = {"titles": ["FP&A Analyst", "Accountant"], "experience": "entry"}
    drafted = {
        "fp&a analyst": ["Financial Planning & Analysis Analyst"],  # any case
        "Accountant": [],  # drafted, none found
        "Auditor": ["Internal Auditor"],  # a title no longer answered
    }
    assert onboarding.target_for_answers(answers, drafted) == match.Target(
        ("FP&A Analyst", "Accountant"),
        "entry",
        (("FP&A Analyst", ("Financial Planning & Analysis Analyst",)),),
    )
    assert onboarding.target_for_answers(answers, {}) == onboarding.target_for_answers(answers)


def with_titles(tmp_path, *titles: str) -> Onboarding:
    store = Onboarding(tmp_path)
    store.answer("titles", list(titles))
    return store


def test_a_person_adds_and_removes_the_ways_a_title_is_written(tmp_path):
    store = with_titles(tmp_path, "Accountant", "Auditor")
    store.save_title_variants({"Accountant": ["Staff Accountant"]})
    view = store.add_title_variant("accountant", "  Bookkeeping   Clerk ")
    assert view["title_variants"] == {"Accountant": ["Staff Accountant", "Bookkeeping Clerk"]}
    store.add_title_variant("Accountant", "staff accountant")  # there already, in another case
    store.add_title_variant("Auditor", "Audit Associate")  # a title nothing was drafted for
    view = store.remove_title_variant("Accountant", "Staff Accountant")
    assert view["title_variants"] == {
        "Accountant": ["Bookkeeping Clerk"], "Auditor": ["Audit Associate"]}  # fmt: skip
    assert store.remove_title_variant("Accountant", "Staff Accountant") == view  # gone: no error
    target = onboarding.target_for_answers(store.answers(), store.title_variants())
    assert target.title_match("Bookkeeping Clerk") == "Accountant"
    assert target.title_match("Audit Associate") == "Auditor"


@pytest.mark.parametrize(
    ("title", "variant"),
    [
        ("Senior Tax Accountant", "Accountant"),  # broader: only some of its words
        ("Accountant", "accountant"),  # the same words
        ("Accountant", "Senior Accountant"),  # a level the title doesn't have
        ("Accountant", "  "),
        ("Accountant", None),
        ("Accountant", "x" * 101),
        ("Plumber", "Pipefitter"),  # not one of their titles
        (None, "Bookkeeper"),
    ],
)
def test_a_variant_that_cant_stand_for_the_title_is_refused(tmp_path, title, variant):
    store = with_titles(tmp_path, "Accountant", "Senior Tax Accountant")
    with pytest.raises(SurveyError):
        store.add_title_variant(title, variant)
    assert store.title_variants() == {}


def test_a_title_holds_only_so_many_variants(tmp_path):
    store = with_titles(tmp_path, "Accountant")
    full = [f"Bookkeeper {chr(97 + n)}" for n in range(onboarding.VARIANTS_PER_TITLE)]
    store.save_title_variants({"Accountant": full})
    with pytest.raises(SurveyError, match="remove one first"):
        store.add_title_variant("Accountant", "Ledger Clerk")
    assert store.title_variants() == {"Accountant": full}


def test_a_first_draft_never_replaces_a_list_made_while_it_ran(tmp_path):
    store = with_titles(tmp_path, "Accountant", "Auditor")
    store.add_title_variant("Accountant", "Bookkeeper")
    drafted = {"accountant": ["Staff Accountant"], "Auditor": []}
    view = store.save_title_variants(drafted, new_only=True)
    assert view["title_variants"] == {"Accountant": ["Bookkeeper"], "Auditor": []}
    view = store.save_title_variants(drafted)  # drafted again: that title's list, whatever case
    assert view["title_variants"] == {"Accountant": ["Staff Accountant"], "Auditor": []}


def test_drafted_title_variants_are_kept_per_title_beside_the_answers(tmp_path):
    store = Onboarding(tmp_path)
    assert store.title_variants() == {} and store.view()["title_variants"] == {}
    store.save_title_variants({"Accountant": ["Staff Accountant"]})
    view = store.save_title_variants({"Auditor": []})
    assert view["title_variants"] == {"Accountant": ["Staff Accountant"], "Auditor": []}
    saved = json.loads((tmp_path / onboarding.ANSWERS_FILE).read_text(encoding="utf-8"))
    assert saved["title_variants"] == view["title_variants"]
    assert Onboarding(tmp_path).title_variants() == view["title_variants"]
    store.answer("experience", "entry")  # other saves keep them
    assert Onboarding(tmp_path).title_variants() == view["title_variants"]


class FakeScan:
    """Stands in for scan.scan_company: records each company and answers from results."""

    def __init__(self, results: dict):
        self.results, self.companies = results, []

    def __call__(self, company):
        self.companies.append(company)
        matches, error = self.results[company.name]
        return SimpleNamespace(matches=matches, error=error)


SOURCES = {
    "Fidelity": {"source": "workday", "tenant": "fmr", "ai_native": False},
    "Vanguard": {"source": "greenhouse", "board": "vanguard"},
    "Epic": {"source": "none"},
}


def test_the_pull_scans_each_board_saves_its_matches_and_counts_them():
    two = [Job("Fidelity", "Financial Analyst", "u1"), Job("Fidelity", "Budget Analyst", "u2")]
    one = [Job("Vanguard", "Financial Analyst", "u3")]
    scanned = FakeScan({"Fidelity": (two, ""), "Vanguard": (one, "")})
    saved = []
    pull = onboarding.board_scanner(SOURCES, scanned, saved.append)
    assert pull("fidelity") == {"state": "done", "source": "workday", "jobs": 2,
                                "message": "2 jobs"}  # fmt: skip
    assert pull("Vanguard")["message"] == "1 job"
    (fidelity, _) = scanned.companies
    assert (fidelity.name, fidelity.source, fidelity.params) == ("Fidelity", "workday",
                                                                  {"tenant": "fmr"})  # fmt: skip
    assert saved == [two, one]


def test_the_pull_says_which_jobs_the_scan_left_out_for_their_link():
    one = [Job("Fidelity", "Financial Analyst", "u1")]
    gone = [{"title": "Budget Analyst", "url": "https://x/2", "reason": "link leads nowhere"}]

    def scanned(company):
        return SimpleNamespace(matches=one, error="", link_left_out=lambda: gone)

    result = onboarding.board_scanner(SOURCES, scanned, list)("Fidelity")
    assert result["left_out"] == gone and result["message"] == "1 job"
    assert onboarding.outcome(result)["left_out"] == gone  # as a pull and a rescan report it


def test_the_pull_says_how_far_a_scan_got():
    result = SimpleNamespace(matches=[], error="", notes=["the AI found no postings"])
    pull = onboarding.board_scanner(SOURCES, lambda company: result, list)
    assert pull("Fidelity")["message"] == "0 jobs (the AI found no postings)"


def test_the_pull_says_which_removed_jobs_it_skipped():
    scanned = FakeScan({"Fidelity": ([Job("Fidelity", "Financial Analyst", "u1")], "")})
    result = onboarding.board_scanner(SOURCES, scanned, lambda jobs: [5, 5, 2])("Fidelity")
    assert result["was_removed"] == [5, 2]
    assert onboarding.outcome(result)["was_removed"] == [5, 2]
    assert "was_removed" not in onboarding.outcome({"state": "done", "was_removed": "nope"})
    assert onboarding.was_removed([0, -1, "3", None, 3]) == [3]


def test_the_jobs_left_out_are_kept_only_as_short_text():
    long = {"title": "T" * 400, "url": "https://x/" + "a" * 3000, "reason": "link leads nowhere"}
    kept = onboarding.left_out([
        long,
        {"title": "Two\n  lines", "url": "https://x/1", "reason": "link couldn't be checked"},
        {"title": "No reason", "url": "https://x/2"},
        {"title": 3, "url": None, "reason": "posting has closed"},
        "not a job",
    ])  # fmt: skip
    assert [len(kept[0]["title"]), len(kept[0]["url"])] == [300, 2000]
    assert kept[1] == {"title": "Two lines", "url": "https://x/1",
                       "reason": "link couldn't be checked"}  # fmt: skip
    assert len(kept) == 2
    assert len(onboarding.left_out([long] * 500)) == onboarding.LEFT_OUT_LIMIT
    assert onboarding.left_out("nope") == [] and onboarding.left_out(None) == []
    assert "left_out" not in onboarding.outcome({"state": "done", "left_out": "nope"})


def test_the_pull_skips_a_company_with_no_board_and_says_why():
    scanned, saved = FakeScan({}), []
    pull = onboarding.board_scanner(SOURCES, scanned, saved.append)
    for name in ("Epic", "Globex"):
        result = pull(name)
        assert (result["state"], result["jobs"]) == ("skipped", None)
        assert result["message"] == "no job board on file yet"
    assert scanned.companies == [] and saved == []


def test_a_failed_scan_reports_its_error_and_saves_nothing():
    scanned, saved = FakeScan({"Fidelity": ([], "HTTPError: 503")}), []
    pull = onboarding.board_scanner(SOURCES, scanned, saved.append)
    assert pull("Fidelity") == {"state": "failed", "source": "workday", "jobs": None,
                                "message": "HTTPError: 503"}  # fmt: skip
    assert saved == []


def test_one_company_failing_to_save_never_stops_the_pull():
    jobs = [Job("Vanguard", "Analyst", "u")]
    scanned = FakeScan({"Fidelity": (jobs, ""), "Vanguard": (jobs, "")})

    def save(found):
        if found and scanned.companies[-1].name == "Fidelity":
            raise RuntimeError("database is locked")

    pull = onboarding.Pull(onboarding.board_scanner(SOURCES, scanned, save))
    pull.start(["Fidelity", "Vanguard"])
    assert pull.wait_idle(10)
    first, second = pull.snapshot()["companies"]
    assert (first["state"], first["message"]) == ("failed", "database is locked")
    assert (second["state"], second["jobs"]) == ("done", 1)


def test_the_pull_scans_a_board_its_finder_just_added_and_says_it_was_found():
    on_file = dict(SOURCES)
    asked = []

    def find(company):  # stands in for boards.Finder: an AI found Globex's board and saved it
        asked.append(company)
        on_file["Globex"] = {"source": "lever", "site": "globex"}
        return {"state": "done", "source": "lever", "jobs": None,
                "message": "found its lever job board (4 postings): ready to scan",
                "found": "found its lever job board (4 postings)"}  # fmt: skip

    jobs = [Job("Globex", "Financial Analyst", "u")]
    scanned, saved = FakeScan({"Globex": (jobs, "")}), []
    pull = onboarding.board_scanner(lambda: on_file, scanned, saved.append, find=find)
    assert pull("globex") == {
        "state": "done", "source": "lever", "jobs": 1,
        "message": "found its lever job board (4 postings): 1 job",
    }  # fmt: skip
    assert asked == ["globex"]
    (globex,) = scanned.companies
    assert (globex.name, globex.source, globex.params) == ("Globex", "lever", {"site": "globex"})
    assert saved == [jobs]


def test_a_finder_that_finds_nothing_is_the_pulls_answer():
    scanned = FakeScan({})
    skipped = {"state": "skipped", "source": None, "jobs": None, "message": "no job board found"}
    pull = onboarding.board_scanner(lambda: SOURCES, scanned, list, find=lambda c: skipped)
    assert pull("Globex") == skipped and scanned.companies == []


@pytest.mark.parametrize("answers", [{}, {"titles": []}, {"experience": "entry"}, {"titles": "x"}])
def test_no_survey_titles_keeps_the_ai_ml_scan(answers):
    assert onboarding.target_for_answers(answers) is None


def test_priorities_no_rank_key_measures_are_shown_as_not_used_yet(tmp_path):
    store = Onboarding(tmp_path)
    assert store.view()["unused_priorities"] == []
    order = ["culture", "pay", "benefits", "location", "growth", "balance", "mission", "stability",
             "size", "fit"]  # fmt: skip
    view = store.answer("priorities", order)
    assert view["unused_priorities"] == []  # every priority ranks by its own key
    assert onboarding.unused_priorities({"priorities": ["pay", "someday"]}) == ["someday"]


def test_what_the_survey_last_wrote_is_kept_beside_the_answers(tmp_path):
    store = Onboarding(tmp_path)
    assert store.synced() == {}
    store.save_synced({"prefs": {"home": "Boston, MA"}})
    store.answer("personal", BASICS)  # later saves keep it
    assert Onboarding(tmp_path).synced() == {"prefs": {"home": "Boston, MA"}}


def test_the_survey_workplace_answer_filters_what_the_ui_ranks():
    prefs = onboarding.prefs_for_answers(Prefs(), {"workplace": ["Remote", "On-site"]})
    assert prefs.workplace == frozenset({"remote", "onsite"})
    base = Prefs(workplace=frozenset({"hybrid"}))
    assert onboarding.prefs_for_answers(base, {}).workplace == {"hybrid"}  # unanswered: kept


# --- experiences: what resumes and cover letters are written from ---

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 60
INTERN = {"title": "ML intern, Acme Robotics", "description": "Built a grasp classifier."}


def test_experiences_are_asked_before_the_resume_and_never_hold_a_finished_survey_open():
    spec = onboarding.step("experiences")
    assert spec["kind"] == "experiences" and spec["min"] == 0  # optional: no work history needed
    assert spec.get("needed") is False  # added later: a finished survey stays finished
    assert ".pdf" in spec["accept"] and ".png" in spec["accept"]
    assert onboarding.next_step(ANSWERS | {"resume": {}, "cover_letter": None}) is None


def test_an_experience_is_kept_with_its_title_description_and_links():
    value = onboarding.validate(
        "experiences",
        [{"title": "  ML intern,  Acme Robotics ", "description": " Built it.\n\nShipped. ",
                   "links": ["https://github.com/ada/grasp", "https://github.com/ada/grasp"]}],
    )  # fmt: skip
    assert value == [{"title": "ML intern, Acme Robotics", "description": "Built it.\n\nShipped.",
                      "links": ["https://github.com/ada/grasp"], "files": []}]  # fmt: skip


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("intern", "list"),
        (["intern"], "title and a description"),
        ([INTERN | {"title": " "}], "title"),
        ([INTERN | {"description": ""}], "description"),
        ([INTERN | {"description": "x" * (onboarding.TEXT_LIMIT + 1)}], "too long"),
        ([INTERN | {"links": ["github.com/ada"]}], "https://"),
        ([INTERN | {"links": "https://github.com/ada"}], "links"),
        ([INTERN | {"links": [f"https://a.com/{n}" for n in range(11)]}], "at most 10"),
        ([INTERN | {"files": [{"name": "x.pdf", "file": "../answers.json"}]}], "attach"),
        ([INTERN | {"files": [{"name": "x.pdf", "file": "resume.pdf"}]}], "attach"),
        ([INTERN | {"surprise": 1}], "unknown"),
        ([INTERN | {"company": ["Acme"]}], "company must be text"),
        ([INTERN | {"company": "x" * 201}], "company is too long"),
        ([INTERN | {"start": 2024}], "start date must be text"),
        ([INTERN | {"start": "-06"}], "start date needs a year"),
        ([INTERN | {"start": "June 2024"}], "start date needs a year"),
        ([INTERN | {"end": "2024-13"}], "end date needs a year"),
        ([INTERN | {"start": "present"}], "start date needs a year"),
        ([INTERN | {"start": "2024-06", "end": "2024-05"}], "ends before it starts"),
        ([INTERN | {"start": "2024-06", "end": "2023"}], "ends before it starts"),
        ([INTERN] * (onboarding.EXPERIENCE_LIMIT + 1), "at most"),
    ],
)
def test_an_experience_the_survey_cant_take_is_refused(value, problem):
    with pytest.raises(SurveyError, match=problem):
        onboarding.validate("experiences", value)


@pytest.mark.parametrize(
    ("start", "end"),
    [("2024-06", "2025-01"), ("2024-06", "present"), ("2024", "2024"), ("2024-06", "2024"),
     ("2024-06", "2024-06")],
)  # fmt: skip
def test_an_experience_keeps_its_company_and_dates(start, end):
    given = INTERN | {"company": "  Acme   Robotics ", "start": start, "end": end}
    (kept,) = onboarding.validate("experiences", [given])
    assert (kept["company"], kept["start"], kept["end"]) == ("Acme Robotics", start, end)


def test_an_experiences_company_and_dates_are_optional():
    (kept,) = onboarding.validate(
        "experiences", [INTERN | {"company": " ", "start": "", "end": None}]
    )
    assert not {"company", "start", "end"} & set(kept)


@pytest.mark.parametrize(
    ("item", "shown"),
    [
        ({"start": "2024-06", "end": "present"}, "Jun 2024 to Present"),
        ({"start": "2022", "end": "2024-01"}, "2022 to Jan 2024"),
        ({"start": "2024-06", "end": "2024-06"}, "Jun 2024"),
        ({"start": "2024-06"}, "From Jun 2024"),
        ({"end": "2024-06"}, "Until Jun 2024"),
        ({"start": 2020, "end": "Spring 2021"}, "2020 to Spring 2021"),  # a hand-written profile
        ({"start": ["x"]}, ""),
        ({}, ""),
    ],
)
def test_an_experiences_dates_as_text(item, shown):
    assert onboarding.experience_dates(item) == shown


def test_a_file_attached_to_an_experience_is_saved_under_its_own_name(tmp_path):
    store = Onboarding(tmp_path)
    attached = store.save_attachment("../My Poster.PNG", PNG)
    assert attached["name"] == "My Poster.PNG" and attached["size"] == len(PNG)
    assert attached["file"].startswith("attachment-") and attached["file"].endswith(".png")
    assert (tmp_path / attached["file"]).read_bytes() == PNG
    assert "experiences" not in store.view()["answers"]  # attached, not yet saved
    view = store.answer("experiences", [INTERN | {"files": [attached]}])
    assert view["answers"]["experiences"][0]["files"] == [attached]


@pytest.mark.parametrize("ext", onboarding.ATTACHMENTS)
def test_a_real_file_of_every_attachment_type_is_accepted(tmp_path, ext):
    attached = Onboarding(tmp_path).save_attachment(f"mine{ext}", REAL_FILES[ext])
    assert attached["file"].endswith(ext)
    assert (tmp_path / attached["file"]).read_bytes() == REAL_FILES[ext]


def test_an_attachment_is_checked_like_any_upload(tmp_path):
    store = Onboarding(tmp_path)
    with pytest.raises(SurveyError, match="isn't a .png"):
        store.save_attachment("poster.png", DOCX)
    with pytest.raises(SurveyError, match="can't be attached"):
        store.save_attachment("tool.exe", DOCX)
    with pytest.raises(SurveyError, match="too big"):
        store.save_attachment("notes.txt", b"x" * (onboarding.UPLOAD_LIMIT + 1))
    assert not tmp_path.exists() or not list(tmp_path.iterdir())


def test_an_answer_naming_a_file_that_was_never_attached_is_refused(tmp_path):
    store = Onboarding(tmp_path)
    missing = {"name": "x.pdf", "file": "attachment-" + "0" * 32 + ".pdf"}
    with pytest.raises(SurveyError, match="upload it again"):
        store.answer("experiences", [INTERN | {"files": [missing]}])


def test_the_size_of_an_attachment_is_read_from_the_file_not_the_page(tmp_path):
    store = Onboarding(tmp_path)
    attached = store.save_attachment("poster.png", PNG)
    view = store.answer("experiences", [INTERN | {"files": [attached | {"size": 1}]}])
    assert view["answers"]["experiences"][0]["files"][0]["size"] == len(PNG)


def test_a_file_dropped_from_the_experiences_is_deleted_when_they_are_saved(tmp_path):
    store = Onboarding(tmp_path)
    kept, dropped = store.save_attachment("a.pdf", PDF), store.save_attachment("b.pdf", PDF)
    store.answer("experiences", [INTERN | {"files": [kept, dropped]}])
    store.answer("experiences", [INTERN | {"files": [kept]}])
    assert (tmp_path / kept["file"]).exists() and not (tmp_path / dropped["file"]).exists()


def test_a_refused_experiences_answer_deletes_no_attachment(tmp_path):
    store = Onboarding(tmp_path)
    attached = store.save_attachment("a.pdf", PDF)
    with pytest.raises(SurveyError):
        store.answer("experiences", [INTERN | {"title": "", "files": [attached]}])
    assert (tmp_path / attached["file"]).exists()


def test_an_account_can_keep_only_so_many_attached_files(tmp_path, monkeypatch):
    monkeypatch.setattr(onboarding, "ATTACHMENT_LIMIT", 2)
    store = Onboarding(tmp_path)
    store.save_attachment("a.pdf", PDF)
    store.save_attachment("b.pdf", PDF)
    with pytest.raises(SurveyError, match="at most 2"):
        store.save_attachment("c.pdf", PDF)


# --- experiences as a packet's resume sources ---


def experienced(folder: Path) -> tuple[Onboarding, dict, dict]:
    """A survey with a resume and two experiences, one listing a PDF and one a poster."""
    store = Onboarding(folder)
    store.save_file("resume", "cv.docx", DOCX)
    paper, poster = store.save_attachment("Paper.pdf", PDF), store.save_attachment("p.png", PNG)
    store.answer(
        "experiences",
        [INTERN | {"links": ["https://github.com/ada/grasp"], "files": [paper]},
         {"title": "Robotics club lead", "description": "Ran it.", "files": [poster]}],
    )  # fmt: skip
    return store, paper, poster


def test_the_experiences_and_their_files_are_copied_into_the_sources(tmp_path):
    store, paper, poster = experienced(tmp_path / "survey")
    dest = tmp_path / "packet" / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context["experiences"] == [
        INTERN | {"links": ["https://github.com/ada/grasp"],
                  "files": [{"name": "Paper.pdf", "file": paper["file"]}]},
        {"title": "Robotics club lead", "description": "Ran it.", "links": [],
         "files": [{"name": "p.png", "file": poster["file"]}]},
    ]  # fmt: skip
    assert (dest / paper["file"]).read_bytes() == PDF  # named as each experience refers to it
    assert (dest / poster["file"]).read_bytes() == PNG


def test_an_experiences_skills_are_written_into_the_sources(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    trade = {"title": "Electrical apprentice", "description": "Wired panels."}
    store.answer("experiences", [trade | {"skills": ["conduit bending", "PLC wiring"]}, INTERN])
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    listed, unlisted = context["experiences"]
    assert listed["skills"] == ["conduit bending", "PLC wiring"]
    assert "skills" not in unlisted  # only an experience that has some


def test_an_experiences_company_and_dates_are_written_into_the_sources(tmp_path):
    store = Onboarding(tmp_path / "survey")
    job = {"company": "Acme Robotics", "start": "2024-06", "end": "present"}
    store.answer("experiences", [INTERN | job, INTERN])
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    dated, undated = context["experiences"]
    assert {k: dated[k] for k in job} == job
    assert not set(job) & set(undated)


def test_an_attachment_no_saved_experience_lists_is_never_copied(tmp_path):
    folder = tmp_path / "survey"
    store, paper, poster = experienced(folder)
    unsaved = store.save_attachment("draft.pdf", PDF)  # attached, experiences not saved since
    planted = folder / ("attachment-" + "f" * 32 + ".pdf")  # put in the folder by hand
    planted.write_bytes(PDF)
    (tmp_path / "secret.pdf").write_bytes(PDF)
    data = json.loads(store.path.read_text(encoding="utf-8"))  # answers.json edited by hand
    data["answers"]["experiences"][0]["files"] += [
        {"name": "x", "file": "../secret.pdf"},
        {"name": "y", "file": "answers.json"},
        {"name": "z", "file": "resume.docx"},
    ]
    store.path.write_text(json.dumps(data), encoding="utf-8")
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    assert sorted(p.name for p in dest.iterdir()) == sorted(
        [paper["file"], poster["file"], "setup-answers.json", "template.docx"]
    )
    assert not (dest / unsaved["file"]).exists() and not (dest / planted.name).exists()
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context["experiences"][0]["files"] == [{"name": "Paper.pdf", "file": paper["file"]}]


def test_a_listed_file_deleted_since_is_left_out_of_the_sources(tmp_path):
    folder = tmp_path / "survey"
    store, paper, poster = experienced(folder)
    (folder / poster["file"]).unlink()  # deleted by hand
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context["experiences"][1]["files"] == []
    assert (dest / paper["file"]).exists() and not (dest / poster["file"]).exists()


def test_a_survey_without_experiences_writes_the_sources_as_before(tmp_path):
    store = Onboarding(tmp_path / "survey")
    store.save_file("resume", "cv.docx", DOCX)
    store.answer("titles", ["AI Engineer"])  # finished before experiences were asked
    dest = tmp_path / "resume"
    store.copy_sources(dest)
    assert sorted(p.name for p in dest.iterdir()) == ["setup-answers.json", "template.docx"]
    context = json.loads((dest / "setup-answers.json").read_text(encoding="utf-8"))
    assert context == {"titles": ["AI Engineer"]}


def test_the_resume_and_cover_letter_uploads_are_style_guides():
    resume, letter = onboarding.step("resume"), onboarding.step("cover_letter")
    for spec in (resume, letter):
        assert "style" in spec["question"].lower() and "style guide" in spec["help"].lower()
        assert "experiences" in spec["help"]
    assert "write one for me" not in letter["skip_label"]


# --- universal occupation intake, minimal survey completion, and editing ---


def test_survey_offers_creative_and_trades_fields_and_any_experience_level():
    fields = onboarding.step("fields")["options"]
    assert "Creative, Arts & Media" in fields
    assert "Skilled Trades & Construction" in fields
    exp_values = [o["value"] for o in onboarding.step("experience")["options"]]
    assert {"internship", "entry", "mid", "senior", "lead", "any"} <= set(exp_values)
    edu_inputs = {i["key"]: i for i in onboarding.step("education")["inputs"]}
    assert not edu_inputs["college"].get("required")
    assert not edu_inputs["majors"].get("required")
    assert "licenses" in edu_inputs


@pytest.mark.parametrize(
    "field,title,level",
    [
        ("Creative, Arts & Media", "Muralist", "any"),
        ("Skilled Trades & Construction", "Journeyman Electrician", "senior"),
        ("Distributed Systems", "Principal Systems Engineer", "lead"),
    ],
)
def test_minimal_valid_survey_completes_without_college_or_resume_upload(
    tmp_path, field, title, level
):
    store = Onboarding(tmp_path / "survey")
    store.answer("personal", BASICS)
    store.answer("fields", [field])
    store.answer("titles", [title])
    store.answer("company_types", ["small", "midsize"])
    store.answer("companies", [{"name": "Local Studio", "selected": True}])
    store.skip("resume")
    store.skip("cover_letter")
    store.answer("links", {})
    store.answer("location", {})
    store.answer("workplace", ["On-site"])
    store.answer("experience", level)
    store.answer("authorization", {})
    store.answer("extra", "")
    view = store.answer("priorities", PRIORITY_ORDER)
    assert view["complete"] is True
    assert view["next"] is None


def test_completed_profile_can_be_edited_with_licenses_and_skills(tmp_path):
    store = Onboarding(tmp_path / "survey")
    for step_id, value in ANSWERS.items():
        store.answer(step_id, value)
    store.skip("resume")
    store.skip("cover_letter")
    assert store.view()["complete"] is True

    store.answer("education", {"licenses": "Journeyman Electrician #4821, OSHA-30"})
    view = store.answer(
        "experiences",
        [
            {
                "title": "Journeyman Electrician, Spark Co",
                "description": "Commercial wiring and panel upgrades.",
                "skills": ["Blueprint reading", "Conduit bending"],
                "links": ["https://spark.example.com/portfolio"],
            }
        ],
    )
    assert view["complete"] is True
    assert view["answers"]["education"]["licenses"] == "Journeyman Electrician #4821, OSHA-30"
    assert view["answers"]["experiences"][0]["skills"] == [
        "Blueprint reading",
        "Conduit bending",
    ]


def test_universal_survey_syncs_to_prefs_and_applicant(tmp_path):
    from job_pipeline import applicant, from_survey
    from job_pipeline.prefs import load_prefs

    store = Onboarding(tmp_path / "onboarding")
    store.answer("personal", BASICS)
    store.answer("education", {"licenses": "Journeyman Electrician #4821, OSHA-30"})
    store.answer("fields", ["Skilled Trades & Construction"])
    store.answer("titles", ["Journeyman Electrician"])
    store.answer(
        "experiences",
        [
            {
                "title": "Apprentice Electrician",
                "description": "5-year IBEW apprenticeship.",
                "company": "Spark Electric",
                "start": "2019",
                "end": "present",
                "skills": ["Conduit bending", "NEC code"],
            }
        ],
    )
    store.answer("links", {"portfolio": "https://spark.example.com/work"})
    store.answer("experience", "any")
    store.answer("priorities", PRIORITY_ORDER)

    prefs_path = tmp_path / "prefs.yaml"
    person_path = tmp_path / "applicant.yaml"
    result = from_survey.sync(store, prefs_path, person_path)
    assert prefs_path in result.written and person_path in result.written

    p = load_prefs(prefs_path)
    assert p.fields == ("Skilled Trades & Construction",)
    assert p.experience_level == "any"
    assert p.skills == ("Conduit bending", "NEC code")
    assert p.certifications == ("Journeyman Electrician #4821", "OSHA-30")

    a = applicant.load(person_path)
    assert a.experience_level == "any"
    assert a.skills == ("Conduit bending", "NEC code")
    assert a.certifications == ("Journeyman Electrician #4821", "OSHA-30")
    assert a.work_history == (
        {
            "title": "Apprentice Electrician",
            "description": "5-year IBEW apprenticeship.",
            "company": "Spark Electric",
            "start": "2019",
            "end": "present",
        },
    )
    assert a.links == {"portfolio": "https://spark.example.com/work"}

    # Clearing the last certification and skill in the survey removes them on re-sync.
    store.answer("education", {"college": "IBEW Training Center"})
    store.answer(
        "experiences",
        [{"title": "Apprentice Electrician", "description": "5-year IBEW apprenticeship."}],
    )
    cleared = from_survey.sync(store, prefs_path, person_path)
    assert cleared.conflicts == []
    assert sorted(cleared.written) == sorted([prefs_path, person_path])
    p2 = load_prefs(prefs_path)
    assert p2.certifications == ()
    assert p2.skills == ()
    a2 = applicant.load(person_path)
    assert a2.certifications == ()
    assert a2.skills == ()
    assert from_survey.sync(store, prefs_path, person_path).written == []


def test_sync_without_licenses_or_skills_omits_empty_lists_from_new_applicant(tmp_path):
    from job_pipeline import applicant, from_survey

    store = Onboarding(tmp_path / "onboarding")
    store.answer("personal", BASICS)
    store.answer("education", {"college": "Art Academy"})
    store.answer("experiences", [{"title": "Muralist", "description": "Public murals."}])
    prefs_path = tmp_path / "prefs.yaml"
    person_path = tmp_path / "applicant.yaml"
    from_survey.sync(store, prefs_path, person_path)
    text = person_path.read_text(encoding="utf-8")
    assert "certifications" not in text
    assert "skills" not in text
    assert applicant.load(person_path).certifications == ()
    assert applicant.load(person_path).skills == ()


def test_match_and_rank_support_universal_industries_and_any_level():
    from job_pipeline import rank

    trades = match.Target(("Electrician", "HVAC Technician"), "any")
    assert match.prefilter(Job("Spark", "Apprentice Electrician", "https://x/1"), target=trades)
    assert match.prefilter(Job("Spark", "Senior Electrician", "https://x/2"), target=trades)
    assert trades.rule_match("Apprentice Electrician") == ("Electrician", "intern")
    assert trades.rule_match("Senior Electrician") == ("Electrician", "unknown")

    senior_art = match.Target(("Muralist",), "senior")
    assert match.prefilter(Job("Studio", "Senior Muralist", "https://x/3"), target=senior_art)
    assert not match.prefilter(Job("Studio", "Muralist Intern", "https://x/4"), target=senior_art)

    p = Prefs(
        home="Austin, TX",
        commute=(("A", ("Austin, TX",)),),
        titles=("Electrician", "HVAC Technician"),
        rank=("location", "fde"),
    )
    rows = [
        {
            "id": 1,
            "company": "B",
            "title": "HVAC Technician",
            "category": "HVAC Technician",
            "locations": ["Austin, TX"],
        },
        {
            "id": 2,
            "company": "A",
            "title": "Senior Electrician",
            "category": "Electrician",
            "locations": ["Austin, TX"],
        },
    ]
    assert [r["id"] for r in rank.rank_rows(rows, p)] == [2, 1]


def test_targets_outside_tech_keep_no_ai_screen_and_any_level_keeps_every_level():
    for titles in (("Insurance Agent",), ("Travel Agent", "Real Estate Agent"), ("Welder",),
                   ("Muralist", "Gallery Assistant")):  # fmt: skip
        target = match.Target(titles, "any")
        assert not target.ai
        # No AI/ML role slips into a non-tech search through the AI screen.
        assert not match.prefilter(
            Job("Co", "Machine Learning Engineer", "https://x/1"), target=target
        )
        assert target.queries(["machine learning"]) == list(titles)
    assert match.Target(("AI Agent Engineer",)).ai  # AI work still keeps its broad screen
    assert match.Target(("Agent Developer",)).ai
    welder = match.Target(("Welder",), "any")
    for title in ("Welder Apprentice", "Welder", "Senior Welder", "Lead Welder", "Welder Foreman"):
        assert match.prefilter(Job("Shop", title, "https://x/w"), target=welder), title
    assert match.excluded_level("Senior Welder", "any") is None
    assert match.excluded_level("Welder Intern", "any") is None


def test_the_target_from_prefs_carries_its_titles_and_level_for_any_occupation():
    p = Prefs(titles=("Pastry Chef", "Line Cook"), experience_level="lead")
    assert match.target_for_prefs(p) == match.Target(("Pastry Chef", "Line Cook"), "lead")
    carpenter = match.target_for_prefs(Prefs(titles=("Carpenter",)))
    assert carpenter == match.Target(("Carpenter",), "any")
    assert carpenter.accepted_levels == match.ACCEPTED_LEVELS["any"]
    for title in ("Senior Carpenter", "Apprentice Carpenter", "Carpenter Intern", "Carpenter"):
        assert match.prefilter(Job("Shop", title, "https://x/c"), target=carpenter), title
        assert carpenter.rule_match(title) is not None, title
        assert match.prefilter(
            Job("Shop", title, "https://x/c"), target=match.Target(("Carpenter",))
        )
    assert match.target_for_prefs(Prefs()) is None  # no titles: today's AI/ML search
    assert match.prefilter(
        Job("Hotel", "Executive Pastry Chef", "https://x/c"),
        target=match.target_for_prefs(Prefs(titles=("Pastry Chef",), experience_level="lead")),
    )


def test_a_level_in_prefs_without_titles_keeps_the_ai_search_at_that_level():
    senior = match.target_for_prefs(Prefs(experience_level="senior"))
    assert senior == match.Target((), "senior")
    assert senior.ai and senior.accepted_levels == ("senior",)
    assert match.target_for_prefs(Prefs(experience_level="bogus")) is None
    assert match.target_for_prefs(Prefs(experience_level="")) is None
    # Today's search (no target) drops a senior AI posting; a senior search wants it.
    posting = Job("Anthropic", "Senior Machine Learning Engineer", "https://x/ml")
    assert not match.prefilter(posting)
    assert not match.prefilter(posting, ai_native=True)
    assert match.prefilter(posting, target=senior)
    assert match.prefilter(Job("Co", "Staff AI Engineer", "https://x/2"), target=senior)
    assert senior.rule_match("Senior Machine Learning Engineer") == ("ML Engineer", "unknown")
    assert not match.prefilter(Job("Co", "ML Engineer Intern", "https://x/3"), target=senior)
    assert not match.prefilter(Job("Shop", "Senior Carpenter", "https://x/4"), target=senior)
    assert senior.queries(["machine learning"]) == ["machine learning"]  # the broad AI searches
    anything = match.target_for_prefs(Prefs(experience_level="any"))
    assert anything == match.Target((), "any")
    assert match.prefilter(Job("Co", "Principal ML Engineer", "https://x/5"), target=anything)
    entry = match.target_for_prefs(Prefs(experience_level="entry"))
    assert match.prefilter(Job("Co", "ML Engineer", "https://x/6"), target=entry)
    assert not match.prefilter(Job("Co", "Senior ML Engineer", "https://x/7"), target=entry)


def test_a_level_only_target_asks_the_model_for_ai_roles_at_that_level():
    import json

    from job_pipeline import llm

    class StubBackend:
        def __init__(self):
            self.prompts = []

        def run(self, prompt, web=False, task=None):
            self.prompts.append(prompt)
            return json.dumps(
                [
                    {"id": 0, "match": True, "level": "senior", "category": "ML Engineer"},
                    {"id": 1, "match": True, "level": "entry", "category": "ML Engineer"},
                    {"id": 2, "match": True, "level": "senior", "category": "Welder"},
                ]
            )

    backend = StubBackend()
    senior = match.target_for_prefs(Prefs(experience_level="senior"))
    jobs = [
        Job("Co", "Senior ML Engineer", "https://x/1"),
        Job("Co", "ML Engineer", "https://x/2"),
        Job("Co", "AI Engineer", "https://x/3"),
    ]
    kept = llm.classify(jobs, backend, target=senior)
    assert [j.title for j in kept] == ["Senior ML Engineer", "AI Engineer"]  # the entry one is out
    assert [j.category for j in kept] == ["ML Engineer", "Similar"]  # AI categories, not titles
    assert "a senior role" in backend.prompts[0] and llm.TARGET_ROLES in backend.prompts[0]
    site = StubBackend()
    site.run = lambda prompt, web=False, task=None: (site.prompts.append(prompt), "[]")[1]
    llm.scan_site("Acme", "https://acme.example/careers", site, target=senior)
    assert "forward deployed" in site.prompts[0] and "a senior role" in site.prompts[0]


def test_titles_only_target_does_not_exclude_senior_or_intern_in_llm_classify():
    import json

    from job_pipeline import llm

    class StubBackend:
        def __init__(self):
            self.prompts = []

        def run(self, prompt, web=False, task=None):
            self.prompts.append(prompt)
            return json.dumps(
                [
                    {"id": 0, "match": True, "level": "senior", "category": "Carpenter"},
                    {"id": 1, "match": True, "level": "intern", "category": "Carpenter"},
                ]
            )

    backend = StubBackend()
    carpenter = match.target_for_prefs(Prefs(titles=("Carpenter",)))
    jobs = [
        Job("Shop", "Senior Carpenter", "https://x/1"),
        Job("Shop", "Apprentice Carpenter", "https://x/2"),
    ]
    kept = llm.classify(jobs, backend, target=carpenter)
    assert [j.title for j in kept] == ["Senior Carpenter", "Apprentice Carpenter"]
    assert "any experience level" in backend.prompts[0]


def test_ranking_prefers_the_asked_level_within_a_title_and_any_level_ties():
    from job_pipeline import rank

    rows = [
        {"id": 1, "company": "A", "title": "Electrician", "level": "entry"},
        {"id": 2, "company": "B", "title": "Electrician", "level": "senior"},
        {"id": 3, "company": "C", "title": "Electrician", "level": "unknown"},
        {"id": 4, "company": "D", "title": "Muralist", "level": "senior"},
    ]
    for r in rows:
        r["category"] = r["title"]
    titles = ("Electrician", "Muralist")
    senior = Prefs(titles=titles, experience_level="senior", rank=("fde",))
    assert [r["id"] for r in rank.rank_rows(rows, senior)] == [2, 3, 1, 4]
    assert rank.level_fit(rows[1], senior) == 0 and rank.level_fit(rows[0], senior) == 2
    for level in ("", "any"):  # no level, or any: company order within each title, as before
        p = Prefs(titles=titles, experience_level=level, rank=("fde",))
        assert [r["id"] for r in rank.rank_rows(rows, p)] == [1, 2, 3, 4]
        assert {rank.level_fit(r, p) for r in rows} == {0}


def test_the_links_step_collects_exhibitions_for_the_profile():
    from job_pipeline import applicant

    keys = [i["key"] for i in onboarding.step("links")["inputs"]]
    assert "exhibitions" in keys and set(keys) <= set(applicant.LINKS)
    value = onboarding.validate("links", {"exhibitions": "https://gallery.example/maya"})
    assert value["exhibitions"] == "https://gallery.example/maya"


@pytest.mark.parametrize("bad", [[3], ["Welding", None], [["nested"]], [True]])
def test_experience_skills_must_be_text(bad):
    item = {"title": "Welder", "description": "Structural welding.", "skills": bad}
    with pytest.raises(SurveyError, match="skill"):
        onboarding.validate("experiences", [item])


def test_a_trades_field_with_a_senior_level_and_no_titles_accepts_senior_carpenter():
    prefs = Prefs(fields=("Skilled Trades & Construction",), experience_level="senior")
    target = match.target_for_prefs(prefs)
    assert "carpenter" in target.titles and not target.ai
    assert match.prefilter(Job("Shop", "Senior Carpenter", "https://x/4"), target=target)
    assert not match.prefilter(
        Job("Co", "Senior Machine Learning Engineer", "https://x/5"), target=target
    )
    ai = match.target_for_prefs(Prefs(fields=("AI / Machine Learning",), experience_level="senior"))
    assert ai.ai and match.prefilter(
        Job("Co", "Senior Machine Learning Engineer", "https://x/5"), target=ai
    )


def test_a_free_text_field_is_its_own_keyword_and_applies_no_ai_screen():
    target = match.target_for_prefs(Prefs(fields=("Distributed Systems",), experience_level="lead"))
    assert target.titles == ("Distributed Systems",) and not target.ai
    assert match.prefilter(
        Job("Co", "Principal Distributed Systems Engineer", "https://x/1"), target=target
    )
    assert not match.prefilter(
        Job("Co", "Principal Machine Learning Engineer", "https://x/2"), target=target
    )


# --- occupation-appropriate questions: artist, electrician, computer scientist ---

PERSONAS = {
    "artist": {
        "fields": ["Creative, Arts & Media"],
        "links": {"portfolio": "https://maya.art", "exhibitions": "https://gallery.example/maya"},
        "education": {"skills": "oil painting, murals"},
        "certs": [],
    },
    "electrician": {
        "fields": ["Skilled Trades & Construction"],
        "links": {},
        "education": {
            "licenses": "Journeyman Electrician #4821, OSHA-30",
            "apprenticeships": "IBEW inside wireman apprenticeship",
            "skills": "conduit bending",
        },
        "certs": [
            "Journeyman Electrician #4821",
            "OSHA-30",
            "IBEW inside wireman apprenticeship",
        ],
    },
    "scientist": {
        "fields": ["Software Engineering"],
        "links": {"github": "https://github.com/ada"},
        "education": {"skills": "Python, Rust"},
        "certs": [],
    },
}


@pytest.mark.parametrize("who", PERSONAS)
def test_each_occupation_saves_reloads_and_edits_its_answers(tmp_path, who):
    p = PERSONAS[who]
    store = Onboarding(tmp_path)
    store.answer("fields", p["fields"])
    store.answer("education", p["education"])
    store.answer("links", p["links"])
    store.answer("experiences", [])  # no work history is fine

    reopened = Onboarding(tmp_path).view()["answers"]
    assert reopened["fields"] == p["fields"]
    for key, text in p["education"].items():
        assert reopened["education"][key] == text
    for key, url in p["links"].items():
        assert reopened["links"][key] == url
    assert reopened["experiences"] == []

    prefs = onboarding.prefs_for_answers(Prefs(), reopened)
    assert list(prefs.certifications) == p["certs"]
    assert set(prefs.skills) == {s.strip() for s in p["education"]["skills"].split(",")}

    edited = Onboarding(tmp_path)
    edited.answer("education", {**p["education"], "skills": "welding"})
    assert Onboarding(tmp_path).view()["answers"]["education"]["skills"] == "welding"


def test_creative_and_trade_inputs_are_tagged_for_their_group():
    links = {i["key"]: i for i in onboarding.step("links")["inputs"]}
    assert links["portfolio"]["for"] == links["exhibitions"]["for"] == "creative"
    assert "for" not in links["github"]
    edu = {i["key"]: i for i in onboarding.step("education")["inputs"]}
    assert edu["licenses"]["for"] == edu["apprenticeships"]["for"] == "trades"
    assert "for" not in edu["skills"]
    assert not any(i.get("required") for i in onboarding.step("education")["inputs"])

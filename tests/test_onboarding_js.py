"""The setup survey's page script (ui_files/onboarding.js), run in Node against a fake DOM.

Skipped when Node isn't installed: the harness in tests/js/ stands in for a browser.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from job_pipeline import onboarding, ui

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

HARNESS = Path(__file__).parent / "js" / "survey_harness.js"
SCRIPT = Path(ui.__file__).parent / "ui_files" / "onboarding.js"


def run_survey(views: dict, actions: list[str]) -> dict:
    """Show the survey with each API path answering views[path] (views["*"] otherwise)."""
    setup = {"script": SCRIPT.read_text(encoding="utf-8"), "views": views, "actions": actions}
    done = subprocess.run(
        [NODE, str(HARNESS)],
        input=json.dumps(setup),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


IDS = [s["id"] for s in onboarding.STEPS]
RESUME = {"name": "General_ML_Resume.docx", "file": "resume.docx", "size": 765_000}


def survey_view(answers: dict, at: str, complete: bool = False) -> dict:
    return {
        "steps": json.loads(json.dumps(onboarding.STEPS)),
        "answers": answers,
        "suggested": None,
        "complete": complete,
        "folder": "",
        "next": at,
    }


def question(step_id: str) -> str:
    return next(s["question"] for s in onboarding.STEPS if s["id"] == step_id)


def test_next_on_an_uploaded_resume_moves_on_without_an_error():
    # The file is saved when it is uploaded, so Next has nothing more to send.
    answers = {i: ["x"] for i in IDS[: IDS.index("resume")]} | {"resume": RESUME}
    shown = run_survey({"*": survey_view(answers, at="resume")}, ["submit"])
    assert shown["error"] == ""
    assert shown["question"] == question("cover_letter")
    assert [c["path"] for c in shown["calls"]] == ["/api/onboarding"]
    assert shown["scans"] == 0


def test_an_upload_that_completes_the_survey_starts_the_scan_on_next():
    before = {i: ["x"] for i in IDS if i != "resume"}
    after = survey_view(before | {"resume": RESUME}, at=None, complete=True)
    shown = run_survey(
        {
            "/api/onboarding": survey_view(before, at="resume"),
            "/api/onboarding/files/resume": after,
        },
        ["upload", "submit"],
    )
    assert shown["error"] == ""
    assert shown["scans"] == 1


@pytest.mark.parametrize(
    ("drafted", "shown"),
    [
        (False, "Skipped: we'll write one for you"),
        (True, "Written for you from your resume (cover_letter.docx), used for every letter"),
    ],
)
def test_the_summary_says_when_the_skipped_cover_letter_was_written(drafted, shown):
    view = survey_view({"resume": RESUME, "cover_letter": None}, at=None)
    view["letter_drafted"] = drafted
    summary = run_survey({"*": view, "/api/onboarding/pull": {"state": "idle"}}, [])["summary"]
    assert summary["Cover letter"] == shown
    assert summary["Resume"].startswith("General_ML_Resume.docx")


IDLE_PULL = {"state": "idle", "companies": []}


def test_the_summary_says_what_your_own_settings_kept_and_what_doesnt_rank_jobs_yet():
    answers = {i: ["x"] for i in IDS if i != "priorities"}
    done = survey_view(answers | {"priorities": ["pay"]}, at=None, complete=True) | {
        "unused_priorities": ["Benefits", "Career growth"],
        "profile_sync": {
            "written": ["applicant.yaml"], "held": ["prefs.yaml"], "notes": [], "unused": [],
            "error": "",
            "changes": [{"file": "prefs.yaml", "key": "home", "old": "Arden, ME",
                         "new": "Boston, MA", "conflict": True}],
        },
    }  # fmt: skip
    shown = run_survey(
        {
            "/api/onboarding": survey_view(answers, at="priorities"),
            "/api/onboarding/answer": done,
            "/api/onboarding/pull": IDLE_PULL,
        },  # fmt: skip
        ["submit"],
    )
    assert shown["question"] == "You're all set"  # the summary
    assert any("home (Arden, ME → Boston, MA)" in n for n in shown["notes"])
    assert any("Benefits, Career growth" in n for n in shown["notes"])


KEPT_HOME = {"file": "prefs.yaml", "key": "home", "old": "Arden, ME", "new": "Boston, MA",
             "conflict": True}  # fmt: skip


def test_kept_values_can_be_replaced_with_the_answers_from_the_summary():
    done = survey_view({i: ["x"] for i in IDS}, at=None, complete=True)

    def synced(written: list, held: list) -> dict:
        return {"written": written, "held": held, "notes": [], "unused": [], "error": "",
                "changes": [KEPT_HOME]}  # fmt: skip

    held = done | {"profile_sync": synced([], ["prefs.yaml"])}
    replaced = done | {"profile_sync": synced(["prefs.yaml"], [])}
    first = survey_view({i: ["x"] for i in IDS if i != "priorities"}, at="priorities")
    views = {
        "/api/onboarding": first,
        "/api/onboarding/answer": held,
        "/api/onboarding/use-answers": replaced,
        "/api/onboarding/pull": IDLE_PULL,
    }
    offered = run_survey(views, ["submit"])
    assert any("home (Arden, ME → Boston, MA)" in n for n in offered["notes"])
    assert "Use my answers instead" in offered["notes"]  # the button, in the note

    shown = run_survey(views, ["submit", "click:Use my answers instead"])
    assert {"path": "/api/onboarding/use-answers", "method": "POST"} in shown["calls"]
    assert "Use my answers instead" not in shown["notes"]  # nothing held any more
    assert not any("were kept" in n for n in shown["notes"])
    assert any("Updated prefs.yaml" in n for n in shown["notes"])
    assert shown["reloads"] == 1  # the jobs table is ranked again by the new values


def test_the_summary_has_no_settings_note_when_everything_was_used():
    answers = {i: ["x"] for i in IDS}
    shown = run_survey(
        {"*": survey_view(answers, at=None, complete=True), "/api/onboarding/pull": IDLE_PULL}, []
    )
    assert shown["notes"] == []


def test_the_summary_does_not_show_the_servers_folder():
    view = survey_view({i: ["x"] for i in IDS if i != "resume"} | {"resume": RESUME}, at=None,
                       complete=True) | {"folder": "/data/profiles/abc123/onboarding"}  # fmt: skip
    shown = run_survey({"*": view, "/api/onboarding/pull": IDLE_PULL}, [])
    assert shown["question"] == "You're all set"
    assert "/data/" not in shown["text"]


# --- the commute tiers drafted around the home ---

BASICS = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston", "state": "MA"}


def commute(state: str, **extra) -> dict:
    return {"state": state, "home": "Boston, MA", "sizes": {}, "error": ""} | extra


def test_the_basics_screen_says_a_commute_draft_failed_and_try_again_redrafts_it():
    shown = run_survey(
        {
            "*": survey_view({"personal": BASICS}, at="personal"),
            "/api/onboarding/commute": commute("failed", error="no AI here can browse the web"),
            "POST /api/onboarding/commute": commute("ready", sizes={"A": 4, "B": 1, "C": 0}),
        },
        [],
    )
    assert shown["question"] == question("personal")
    assert (
        "Couldn't draft commute tiers around Boston, MA: no AI here can browse the web"
        in (shown["text"])
    )
    assert "only Boston, MA counts as nearby" in shown["text"]
    shown = run_survey(
        {
            "*": survey_view({"personal": BASICS}, at="personal"),
            "/api/onboarding/commute": commute("failed", error="no AI here can browse the web"),
            "POST /api/onboarding/commute": commute("ready", sizes={"A": 4, "B": 1, "C": 0}),
        },
        ["click:Try again"],
    )
    posts = [c for c in shown["calls"] if c["method"] == "POST"]
    assert posts == [{"path": "/api/onboarding/commute", "method": "POST"}]  # no answer saved
    assert "Couldn't draft" not in shown["text"]
    assert "tier A: 4 places, tier B: 1 place, tier C: none" in shown["text"]


def test_the_summary_says_the_commute_tiers_are_ready_with_their_sizes():
    answers = {i: ["x"] for i in IDS} | {"personal": BASICS}
    shown = run_survey(
        {
            "*": survey_view(answers, at=None),
            "/api/onboarding/pull": IDLE_PULL,
            "/api/onboarding/commute": commute("ready", sizes={"A": 1, "B": 2}),
        },
        [],
    )
    assert (
        "Commute tiers around Boston, MA are ready: tier A: 1 place, tier B: 2 places"
        in (shown["text"])
    )


def test_the_summary_says_commute_tiers_are_being_drafted():
    answers = {i: ["x"] for i in IDS} | {"personal": BASICS}
    shown = run_survey(
        {
            "*": survey_view(answers, at=None),
            "/api/onboarding/pull": IDLE_PULL,
            "/api/onboarding/commute": commute("drafting"),
        },
        [],
    )
    assert "Drafting commute tiers around Boston, MA" in shown["text"]
    assert "Try again" not in shown["text"]


def test_no_commute_status_shows_before_there_is_a_home():
    shown = run_survey(
        {"*": survey_view({}, at="personal"), "/api/onboarding/commute": commute("none", home="")},
        [],
    )
    assert "ommute tiers" not in shown["text"]


TYPE_LABELS = dict(onboarding.COMPANY_TYPES)
TYPE_ORDER = [value for value, _ in onboarding.COMPANY_TYPES]
BEFORE_TYPES = {i: ["x"] for i in IDS[: IDS.index("company_types")]}


def sent_answer(shown: dict) -> dict:
    (call,) = [c for c in shown["posted"] if c["path"] == "/api/onboarding/answer"]
    return call["body"]


def test_a_company_type_switched_off_is_left_out_of_the_answer():
    off = f"Not interested in {TYPE_LABELS['public']}"
    shown = run_survey(
        {"*": survey_view(BEFORE_TYPES, at="company_types")}, [f"click:{off}", "submit"]
    )
    assert shown["error"] == ""
    assert sent_answer(shown) == {
        "step": "company_types",
        "value": [t for t in TYPE_ORDER if t != "public"],
    }


def test_the_last_company_type_left_on_cant_be_switched_off():
    answers = BEFORE_TYPES | {"company_types": ["startup"]}  # the others were switched off
    shown = run_survey({"*": survey_view(answers, at="company_types")}, [])
    toggles = {b["label"]: b["disabled"] for b in shown["buttons"]}
    assert toggles[f"Not interested in {TYPE_LABELS['startup']}"] is True
    assert toggles[f"Include {TYPE_LABELS['large']}"] is False


def test_a_switched_off_company_type_can_be_switched_back_on():
    answers = BEFORE_TYPES | {"company_types": ["startup", "large"]}
    back_on = f"Include {TYPE_LABELS['public']}"
    shown = run_survey(
        {"*": survey_view(answers, at="company_types")}, [f"click:{back_on}", "submit"]
    )
    assert sent_answer(shown)["value"] == ["startup", "large", "public"]


def test_an_older_full_company_type_ranking_shows_every_type_on():
    answers = BEFORE_TYPES | {"company_types": TYPE_ORDER[::-1]}
    shown = run_survey({"*": survey_view(answers, at="company_types")}, ["submit"])
    assert not any(b["label"].startswith("Include ") for b in shown["buttons"])
    assert sent_answer(shown)["value"] == TYPE_ORDER[::-1]


def test_priorities_have_no_not_interested_switch():
    answers = {i: ["x"] for i in IDS[: IDS.index("priorities")]}
    shown = run_survey(
        {"*": survey_view(answers, at="priorities"), "/api/onboarding/pull": IDLE_PULL}, []
    )
    assert any(b["label"].startswith("Move ") for b in shown["buttons"])
    assert not any(b["label"].startswith("Not interested") for b in shown["buttons"])


# --- the job titles: picked, then put in priority order ---

BEFORE_TITLES = {"personal": {"name": "Ada"}, "education": {}, "fields": ["AI / Machine Learning"]}
TITLE_PICKS = ["Machine Learning Engineer", "AI Engineer", "Research Scientist"]


def test_picked_titles_are_listed_in_priority_order_with_move_buttons():
    answers = BEFORE_TITLES | {"titles": TITLE_PICKS}
    shown = run_survey({"*": survey_view(answers, at="titles")}, [])
    moves = {b["label"]: b["disabled"] for b in shown["buttons"]}
    assert moves["Move Machine Learning Engineer up"] is True  # already first
    assert moves["Move Research Scientist down"] is True  # already last
    assert moves["Move AI Engineer up"] is False
    assert "Your order" in shown["text"]


def test_moving_a_title_up_saves_the_new_priority_order():
    answers = BEFORE_TITLES | {"titles": TITLE_PICKS}
    shown = run_survey(
        {"*": survey_view(answers, at="titles")}, ["click:Move Research Scientist up", "submit"]
    )
    assert sent_answer(shown) == {
        "step": "titles",
        "value": ["Machine Learning Engineer", "Research Scientist", "AI Engineer"],
    }


def test_a_newly_picked_title_joins_the_order_last_and_an_unpicked_one_leaves_it():
    answers = BEFORE_TITLES | {"titles": TITLE_PICKS}
    view = {"*": survey_view(answers, at="titles")}
    picks = ["click:AI Engineer", "click:Applied Scientist"]
    labels = [b["label"] for b in run_survey(view, picks)["buttons"]]
    assert "Move Applied Scientist down" in labels and "Move AI Engineer down" not in labels
    assert sent_answer(run_survey(view, [*picks, "submit"]))["value"] == [
        "Machine Learning Engineer", "Research Scientist", "Applied Scientist",
    ]  # fmt: skip


def test_an_older_priorities_answer_keeps_its_order_and_adds_job_title_fit_last():
    older = [p for p, _ in onboarding.PRIORITIES if p != "titles"][::-1]
    answers = {i: ["x"] for i in IDS[: IDS.index("priorities")]} | {"priorities": older}
    shown = run_survey(
        {"*": survey_view(answers, at="priorities"), "/api/onboarding/pull": IDLE_PULL},
        ["submit"],
    )
    assert sent_answer(shown) == {"step": "priorities", "value": [*older, "titles"]}

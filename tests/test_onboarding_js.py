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

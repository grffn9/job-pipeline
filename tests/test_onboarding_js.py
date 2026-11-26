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


def test_the_summary_does_not_show_the_servers_folder():
    view = survey_view({i: ["x"] for i in IDS if i != "resume"} | {"resume": RESUME}, at=None,
                       complete=True) | {"folder": "/data/profiles/abc123/onboarding"}  # fmt: skip
    shown = run_survey({"*": view, "/api/onboarding/pull": {"state": "idle"}}, [])
    assert shown["question"] == "You're all set"
    assert not [t for t in shown["text"] if "/data/" in t]

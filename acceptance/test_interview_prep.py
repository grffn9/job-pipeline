"""Acceptance tests for Interview Prep stage tracking, interview logging, and prep assistance."""

from __future__ import annotations

from acceptance.conftest import Client


def test_ui_exposes_interview_prep_section_stages_and_practice_questions(app_server):
    owner = Client(app_server.port)
    owner.sign_up_owner()

    status, _, html = owner.get("/")
    assert status == 200
    _, _, js = owner.get("/app.js")
    combined = (html + "\n" + js).lower()

    # The web UI must have an Interview Prep section/tab.
    assert "interview prep" in combined

    # Stage tracking must cover all charter stages.
    for stage in ("applied", "screening", "interviewing", "offer", "rejected", "withdrawn"):
        assert stage in combined, f"Interview Prep stage '{stage}' missing from UI"

    # Upcoming interview details, prior interview logging, and practice questions/advice.
    assert "interviewer" in combined
    assert "practice questions" in combined or "prep advice" in combined

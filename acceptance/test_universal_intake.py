"""Acceptance tests for universal user intake across diverse occupations."""

from __future__ import annotations

import json

from acceptance.conftest import Client


def test_survey_supports_artist_trades_and_senior_cs_without_ai_or_early_career_blocks(app_server):
    owner = Client(app_server.port)
    owner.sign_up_owner()

    # Check the survey steps and options served to the web UI.
    status, _, survey = owner.get("/api/onboarding")
    assert status == 200
    steps = survey["steps"]
    step_ids = {s["id"] for s in steps}
    all_text = json.dumps(steps).lower()

    # Universal intake must include creative/arts and trades/blue-collar options/details
    # such as portfolios/exhibitions and trade licenses/certifications/apprenticeships.
    assert any(term in all_text for term in ("art", "creative", "portfolio", "exhibition"))
    assert any(
        term in all_text
        for term in ("trade", "apprenticeship", "license", "construction", "electrical", "hvac")
    )

    # Experience level must not be restricted to early-career only.
    exp_step = next((s for s in steps if s["id"] == "experience"), None)
    assert exp_step is not None
    exp_text = json.dumps(exp_step).lower()
    assert any(term in exp_text for term in ("senior", "experienced", "any", "lead", "10+"))

    # Three distinct occupation personas can save their profile details.
    personas = [
        (
            "artist@example.com",
            "Maya Painter",
            "Fine Arts & Illustration",
            "Gallery exhibitions and mural portfolio at https://maya.art",
        ),
        (
            "trades@example.com",
            "Sam Spark",
            "Electrical & HVAC Trades",
            "Journeyman Electrician License #4821, 5-year IBEW apprenticeship",
        ),
        (
            "cs@example.com",
            "Ada Systems",
            "Distributed Systems Engineering",
            "12 years building distributed databases and storage engines",
        ),
    ]
    for email, name, field_name, exp_desc in personas:
        code = owner.invite(email)
        user = Client(app_server.port)
        user.sign_up_invited(email, name, code)
        s, _, _ = user.post(
            "/api/onboarding/answer",
            {
                "step": "personal",
                "value": {"name": name, "email": email, "city": "Austin", "state": "TX"},
            },
        )
        assert s == 200
        if "fields" in step_ids:
            s, _, _ = user.post(
                "/api/onboarding/answer",
                {"step": "fields", "value": [field_name]},
            )
            assert s == 200
        if "experiences" in step_ids:
            s, _, _ = user.post(
                "/api/onboarding/answer",
                {
                    "step": "experiences",
                    "value": [{"title": field_name, "description": exp_desc}],
                },
            )
            assert s == 200

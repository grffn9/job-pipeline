"""Acceptance tests for aggregator-assisted online discovery and UI company/job management."""

from __future__ import annotations

from acceptance.conftest import Client


def _complete_minimal_survey(client: Client) -> None:
    status, _, survey = client.get("/api/onboarding")
    assert status == 200
    for step in survey["steps"]:
        sid = step["id"]
        if sid == "personal":
            client.post(
                "/api/onboarding/answer",
                {
                    "step": sid,
                    "value": {
                        "name": "Sam Worker",
                        "email": "owner@example.com",
                        "city": "Denver",
                        "state": "CO",
                    },
                },
            )
        elif step.get("kind") == "file":
            client.post("/api/onboarding/skip", {"step": sid})
        elif sid == "experiences":
            client.post(
                "/api/onboarding/answer",
                {
                    "step": sid,
                    "value": [{"title": "Lead Technician", "description": "HVAC & controls"}],
                },
            )
        elif step.get("kind") == "companies":
            client.post(
                "/api/onboarding/answer",
                {"step": sid, "value": [{"name": "Acme Corp", "selected": True}]},
            )
        elif step.get("kind") == "multi":
            opts = step.get("options") or ["General"]
            first = opts[0]["value"] if isinstance(opts[0], dict) else opts[0]
            client.post("/api/onboarding/answer", {"step": sid, "value": [first]})
        elif step.get("kind") == "single":
            opts = step.get("options") or ["Any"]
            first = opts[0]["value"] if isinstance(opts[0], dict) else opts[0]
            client.post("/api/onboarding/answer", {"step": sid, "value": first})
        elif step.get("kind") == "rank":
            opts = step.get("options") or ["Pay"]
            vals = [o["value"] if isinstance(o, dict) else o for o in opts]
            client.post("/api/onboarding/answer", {"step": sid, "value": vals})
        elif step.get("kind") == "fields":
            client.post("/api/onboarding/answer", {"step": sid, "value": {"summary": "Ready"}})
        elif step.get("kind") == "text":
            client.post("/api/onboarding/answer", {"step": sid, "value": "No extra notes"})


def test_direct_aggregator_job_urls_are_rejected_and_company_management_works(app_server):
    owner = Client(app_server.port)
    owner.sign_up_owner()
    _complete_minimal_survey(owner)

    # Adding a job with a direct aggregator URL (LinkedIn/Indeed) must be rejected.
    for agg_url in (
        "https://www.linkedin.com/jobs/view/1234567890",
        "https://www.indeed.com/viewjob?jk=abcdef123456",
    ):
        status, _, body = owner.post(
            "/api/add",
            {
                "title": "Maintenance Technician",
                "company": "Acme Corp",
                "url": agg_url,
            },
        )
        assert status in (400, 422), f"aggregator URL should be rejected: {status} {body}"

    # Adding a company by name works in the UI.
    status, _, added = owner.post(
        "/api/companies/add",
        {"name": "Beacon Builders", "url": "https://beaconbuilders.example.com/careers"},
    )
    assert status in (200, 201), f"expected company add to succeed: {status} {added}"


def test_ui_exposes_online_discovery_controls(app_server):
    owner = Client(app_server.port)
    owner.sign_up_owner()
    _, _, html = owner.get("/")
    _, _, js = owner.get("/app.js")
    combined = (html + "\n" + js).lower()
    assert "discover" in combined or "aggregator" in combined

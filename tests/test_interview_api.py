"""The Interview Prep section's handlers (interview_api.py), each over one account's folder."""

import json
from http import HTTPStatus

import pytest

from job_pipeline import interview_api
from job_pipeline.interviews import InterviewStore
from job_pipeline.models import Job

REPLY = json.dumps(
    {
        "questions": [{"question": "Tell me about a model you shipped.", "category": "technical"}],
        "advice": ["Bring numbers."],
    }
)


class FakeAI:
    def __init__(self, reply=REPLY, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def __call__(self, prompt, web=False, task=None):
        self.calls.append({"prompt": prompt, "web": web, "task": task})
        if self.error:
            raise self.error
        return self.reply


def _folder(tmp_path, name, company="Acme"):
    """An account's own folder (profiles/<key>/) holding one job; returns (folder, job id)."""
    folder = tmp_path / "profiles" / name
    with InterviewStore(folder) as store:
        store.db.add([Job(company, "ML Engineer", f"https://{company}.example/1")], "2026-12-01")
        job_id = store.db.list(company=company)[0]["id"]
    return folder, job_id


def _no_path(body: dict, *folders) -> None:
    text = json.dumps(body)
    for folder in folders:
        assert str(folder) not in text and json.dumps(str(folder))[1:-1] not in text


def test_two_accounts_never_see_each_others_stages_or_interviews(tmp_path):
    alice, a_job = _folder(tmp_path, "alice", "Acme")
    bob, b_job = _folder(tmp_path, "bob", "Globex")

    assert interview_api.set_stage(alice, {"job_id": a_job, "stage": "interviewing"})[0] == 200
    status, body = interview_api.create_upcoming(
        alice,
        {"job_id": a_job, "scheduled_at": "2026-12-20T14:30", "interviewer": "Ada", "round": "1"},
    )
    assert status == HTTPStatus.CREATED and body["interview"]["interviewer"] == "Ada"
    assert interview_api.log_prior(alice, {"job_id": a_job, "occurred_at": "2026-12-10"})[0] == 201

    # Bob's folder has none of it: no stage, no interviews, and Alice's job is only Bob's own.
    status, view = interview_api.list_interviews(bob, {})
    assert status == 200
    assert view["jobs"] == []
    assert [j["company"] for j in view["others"]] == ["Globex"]
    assert interview_api.list_prior(bob, {})[1] == {"interviews": []}

    # Bob can't edit Alice's interview by its id: it isn't in his folder.
    up_id = body["interview"]["id"]
    status, err = interview_api.edit_upcoming(bob, {"id": up_id, "notes": "mine now"})
    assert status == HTTPStatus.NOT_FOUND
    _no_path(err, bob, alice)

    # Bob's own stage stays his, and Alice's view keeps hers.
    assert interview_api.set_stage(bob, {"job_id": b_job, "stage": "offer"})[0] == 200
    _, a_view = interview_api.list_interviews(alice, {})
    _, b_view = interview_api.list_interviews(bob, {})
    assert [(j["company"], j["stage"]) for j in a_view["jobs"]] == [("Acme", "interviewing")]
    assert [(j["company"], j["stage"]) for j in b_view["jobs"]] == [("Globex", "offer")]
    assert a_view["jobs"][0]["upcoming"][0]["interviewer"] == "Ada"
    assert b_view["jobs"][0]["upcoming"] == [] and b_view["jobs"][0]["prior"] == []
    assert a_view["jobs"][0]["upcoming"][0]["notes"] == ""


def test_history_comes_back_oldest_first(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    for when, outcome in (("2026-12-12", "offer"), ("2026-11-02", "advanced"), ("2026-11-20", "")):
        status, _ = interview_api.log_prior(
            folder, {"job_id": job_id, "occurred_at": when, "outcome": outcome, "notes": "n"}
        )
        assert status == HTTPStatus.CREATED

    status, body = interview_api.list_prior(folder, {"job_id": job_id})
    assert status == 200
    assert [i["occurred_at"] for i in body["interviews"]] == [
        "2026-11-02",
        "2026-11-20",
        "2026-12-12",
    ]
    assert [i["outcome"] for i in body["interviews"]] == ["advanced", "", "offer"]
    _, view = interview_api.list_interviews(folder, {})
    assert [i["occurred_at"] for i in view["jobs"][0]["prior"]] == [
        "2026-11-02",
        "2026-11-20",
        "2026-12-12",
    ]


@pytest.mark.parametrize("stage", ["hired", "", None, 3, "applied; drop table"])
def test_an_invalid_stage_is_rejected(tmp_path, stage):
    folder, job_id = _folder(tmp_path, "alice")
    status, body = interview_api.set_stage(folder, {"job_id": job_id, "stage": stage})
    assert status == HTTPStatus.BAD_REQUEST
    assert "applied" in body["error"] and "withdrawn" in body["error"]
    with InterviewStore(folder) as store:
        assert store.get_stage(job_id) == ""


def test_every_stage_is_accepted(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    for stage in interview_api.STAGES:
        assert interview_api.set_stage(folder, {"job_id": job_id, "stage": stage}) == (
            HTTPStatus.OK,
            {"job_id": job_id, "stage": stage},
        )


def test_upcoming_interviews_are_created_and_edited(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    status, body = interview_api.create_upcoming(
        folder,
        {
            "job_id": job_id,
            "scheduled_at": "2026-12-20T14:30",
            "round": "Onsite",
            "format": "in person",
            "interviewer": "Grace",
            "notes": "whiteboard",
        },
    )
    assert status == HTTPStatus.CREATED
    iid = body["interview"]["id"]
    status, body = interview_api.edit_upcoming(
        folder, {"id": iid, "scheduled_at": "2026-12-21T09:00", "notes": "system design"}
    )
    assert status == HTTPStatus.OK
    row = body["interview"]
    assert row["scheduled_at"] == "2026-12-21T09:00:00"
    assert (row["round"], row["interviewer"], row["notes"]) == ("Onsite", "Grace", "system design")
    json.dumps(body)  # JSON-safe


def test_bad_payloads_are_400s_and_a_missing_job_a_404(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    assert interview_api.create_upcoming(folder, {"job_id": job_id})[0] == 400
    bad_date = {"job_id": job_id, "scheduled_at": "next week"}
    assert interview_api.create_upcoming(folder, bad_date)[0] == 400
    assert interview_api.log_prior(folder, {"job_id": "x", "occurred_at": "2026-12-01"})[0] == 400
    assert interview_api.set_stage(folder, ["applied"])[0] == 400
    status, body = interview_api.log_prior(folder, {"job_id": 999, "occurred_at": "2026-12-01"})
    assert status == HTTPStatus.NOT_FOUND and "999" in body["error"]


def test_no_ai_returns_setup_required_and_makes_no_call(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    ai = FakeAI()
    for handler in (interview_api.generate_prep, interview_api.refresh_prep):
        status, body = handler(folder, {"job_id": job_id}, ai=ai, ai_configured=lambda: False)
        assert status == HTTPStatus.CONFLICT
        assert body["code"] == interview_api.SETUP_REQUIRED
        assert "AI" in body["error"]
    assert ai.calls == []
    status, body = interview_api.generate_prep(
        folder, {"job_id": job_id}, ai=None, ai_configured=lambda: True
    )
    assert status == HTTPStatus.CONFLICT and body["code"] == interview_api.SETUP_REQUIRED
    assert not (folder / "interview_prep.json").exists()


def test_prep_is_generated_saved_and_refreshed_with_tools_off(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    ai = FakeAI()
    kw = {"ai": ai, "ai_configured": lambda: True}
    status, body = interview_api.generate_prep(folder, {"job_id": job_id}, **kw)
    assert status == HTTPStatus.OK
    assert body["prep"]["questions"][0]["question"] == "Tell me about a model you shipped."
    assert body["prep"]["advice"] == ["Bring numbers."]
    assert ai.calls[0]["web"] is False
    # Generate again gives the saved prep; Refresh asks the AI again.
    assert interview_api.generate_prep(folder, {"job_id": job_id}, **kw)[0] == 200
    assert len(ai.calls) == 1
    assert interview_api.refresh_prep(folder, {"job_id": job_id}, **kw)[0] == 200
    assert len(ai.calls) == 2
    # The saved prep shows with the job in the section's view (a job with prep but no stage is
    # still listed among the others until it is tracked).
    interview_api.set_stage(folder, {"job_id": job_id, "stage": "screening"})
    _, view = interview_api.list_interviews(folder, {})
    assert view["jobs"][0]["prep"]["advice"] == ["Bring numbers."]
    json.dumps(view)


def test_prep_for_one_interview_and_a_missing_one(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    _, body = interview_api.create_upcoming(
        folder, {"job_id": job_id, "scheduled_at": "2026-12-20"}
    )
    kw = {"ai": FakeAI(), "ai_configured": lambda: True}
    target = {"kind": "upcoming", "id": body["interview"]["id"]}
    status, out = interview_api.generate_prep(folder, {"job_id": job_id, "interview": target}, **kw)
    assert status == 200 and out["prep"]["interview"] == ["upcoming", target["id"]]
    missing = {"job_id": job_id, "interview": {"kind": "prior", "id": 42}}
    assert interview_api.refresh_prep(folder, missing, **kw)[0] == 400
    odd = {"job_id": job_id, "interview": {"kind": "someday", "id": 1}}
    assert interview_api.refresh_prep(folder, odd, **kw)[0] == 400


def test_error_bodies_never_hold_server_paths(tmp_path):
    folder, job_id = _folder(tmp_path, "alice")
    where = str(tmp_path / "secret" / "keys.txt")
    ai = FakeAI(error=OSError(f"can't read {where}"))
    status, body = interview_api.refresh_prep(
        folder, {"job_id": job_id}, ai=ai, ai_configured=lambda: True
    )
    assert status == HTTPStatus.BAD_GATEWAY
    assert where not in body["error"] and str(tmp_path) not in body["error"]
    assert "keys.txt" in body["error"]

    status, body = interview_api.refresh_prep(
        folder, {"job_id": job_id}, ai=FakeAI(reply="not json"), ai_configured=lambda: True
    )
    assert status == HTTPStatus.BAD_GATEWAY and str(tmp_path) not in json.dumps(body)

    # A folder that can't hold a database: the store's own error, with no path in it.
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, not a folder", encoding="utf-8")
    for handler in (interview_api.list_interviews, interview_api.list_prior):
        status, body = handler(blocked / "inner", {})
        assert status >= 400
        assert str(tmp_path) not in json.dumps(body)


def test_endpoints_name_each_handler():
    paths = {path for _, path in interview_api.ENDPOINTS}
    assert {
        "/api/interviews",
        "/api/interviews/stage",
        "/api/interviews/upcoming",
        "/api/interviews/upcoming/edit",
        "/api/interviews/prior",
        "/api/interviews/prep",
        "/api/interviews/prep/refresh",
    } == paths
    for (method, path), handler in interview_api.ENDPOINTS.items():
        assert method in ("GET", "POST")
        assert path in (handler.__doc__ or ""), (path, handler.__name__)


@pytest.mark.parametrize("bad", ["²", pytest.param("9" * 5000, id="5000 digits"), 10**30])
def test_a_job_id_that_is_no_whole_number_is_a_400(tmp_path, bad):
    folder, _ = _folder(tmp_path, "alice")
    status, body = interview_api.set_stage(folder, {"job_id": bad, "stage": "offer"})
    assert (status, body["error"]) == (400, "job_id must be a whole number")

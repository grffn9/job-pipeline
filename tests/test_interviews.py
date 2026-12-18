import pytest

from job_pipeline import accounts
from job_pipeline.interviews import (
    STAGES,
    InterviewError,
    InterviewNotFound,
    InterviewStore,
    JobNotFound,
)
from job_pipeline.models import Job


def _add_job(store: InterviewStore, title: str = "ML Engineer", company: str = "Acme") -> int:
    job = Job(
        company, title, f"https://example.com/{company.lower()}/{title.lower().replace(' ', '-')}"
    )
    store.db.add([job], "2026-12-01")
    return store.db.list(company=company)[0]["id"]


def test_stages_constant():
    assert STAGES == ("applied", "screening", "interviewing", "offer", "rejected", "withdrawn")


def test_stage_persistence_and_validation(tmp_path):
    profiles = tmp_path / "profiles"
    user = {"email": "alice@example.com"}
    with InterviewStore.for_user(profiles, user) as store:
        job_id = _add_job(store)
        assert store.get_stage(job_id) == ""

        for stage in STAGES:
            assert store.set_stage(job_id, stage.upper()) == stage
            assert store.get_stage(job_id) == stage

        with pytest.raises(InterviewError):
            store.set_stage(job_id, "unknown")
        with pytest.raises(InterviewError):
            store.set_stage(job_id, "")
        with pytest.raises(JobNotFound):
            store.set_stage(9999, "applied")
        with pytest.raises(JobNotFound):
            store.get_stage(9999)

    # Re-opening from disk preserves the persisted stage under profiles/<key>/
    expected_db = accounts.own_paths(profiles, user).db
    assert expected_db.is_file()
    with InterviewStore.for_user(profiles, user, create=False) as reopened:
        assert reopened.get_stage(job_id) == "withdrawn"


def test_upcoming_interviews_create_edit_retrieve_delete(tmp_path):
    profiles = tmp_path / "profiles"
    user = {"email": "bob@example.com"}
    with InterviewStore.for_user(profiles, user) as store:
        job1 = _add_job(store, "ML Engineer", "Acme")
        job2 = _add_job(store, "FDE", "Beta")

        later = store.create_upcoming(
            job1,
            "2026-12-22T15:30:00",
            round="Onsite",
            format="video",
            interviewer="Jane Doe",
            notes="System design focus",
        )
        sooner = store.create_upcoming(
            job1,
            "2026-12-18 09:00",
            round="Recruiter Screen",
            format="phone",
            interviewer="Alex Smith",
            notes="30 min intro",
        )
        other_job = store.create_upcoming(
            job2,
            "2026-12-20",
            round="Technical",
            format="onsite",
            interviewer="Pat Lee",
            notes="Bring laptop",
        )

        # Ordered chronologically by scheduled_at
        job1_list = store.list_upcoming(job1)
        assert [item["id"] for item in job1_list] == [sooner["id"], later["id"]]
        assert job1_list[0]["scheduled_at"] == "2026-12-18T09:00:00"
        assert job1_list[0]["round"] == "Recruiter Screen"
        assert job1_list[0]["format"] == "phone"
        assert job1_list[0]["interviewer"] == "Alex Smith"
        assert job1_list[0]["notes"] == "30 min intro"

        all_upcoming = store.list_upcoming()
        assert [item["id"] for item in all_upcoming] == [sooner["id"], other_job["id"], later["id"]]

        # Edit upcoming interview
        edited = store.edit_upcoming(
            later["id"],
            scheduled_at="2026-12-23T10:00",
            round="Final Loop",
            format="onsite",
            interviewer="Jane Doe, VP Eng",
            notes="Rescheduled to morning",
        )
        assert edited["scheduled_at"] == "2026-12-23T10:00:00"
        assert edited["round"] == "Final Loop"
        assert edited["format"] == "onsite"
        assert edited["interviewer"] == "Jane Doe, VP Eng"
        assert edited["notes"] == "Rescheduled to morning"
        assert store.get_upcoming(later["id"]) == edited

        # Delete upcoming interview
        store.delete_upcoming(sooner["id"])
        assert [item["id"] for item in store.list_upcoming(job1)] == [later["id"]]
        with pytest.raises(InterviewNotFound):
            store.get_upcoming(sooner["id"])
        with pytest.raises(InterviewNotFound):
            store.edit_upcoming(9999, notes="nope")
        with pytest.raises(InterviewError):
            store.create_upcoming(job1, "not-a-date")
        with pytest.raises(JobNotFound):
            store.create_upcoming(9999, "2026-12-25")


def test_prior_interview_logs_chronological_order(tmp_path):
    profiles = tmp_path / "profiles"
    user = {"email": "carol@example.com"}
    with InterviewStore.for_user(profiles, user) as store:
        job_id = _add_job(store)

        # Log out of chronological order
        second = store.log_prior(
            job_id,
            "2026-12-10T14:00:00",
            round="Technical Screen",
            format="video",
            interviewer="Sam",
            outcome="passed",
            notes="Solved coding problem cleanly",
        )
        first = store.log_prior(
            job_id,
            "2026-12-03",
            round="Recruiter Call",
            format="phone",
            interviewer="Taylor",
            outcome="advanced",
            notes="Good culture fit",
        )
        third = store.log_prior(
            job_id,
            "2026-12-15T11:30",
            round="Final",
            format="onsite",
            interviewer="Morgan",
            outcome="offer",
            notes="Strong feedback",
        )

        logs = store.list_prior(job_id)
        assert [entry["id"] for entry in logs] == [first["id"], second["id"], third["id"]]
        assert [entry["outcome"] for entry in logs] == ["advanced", "passed", "offer"]
        assert [entry["notes"] for entry in logs] == [
            "Good culture fit",
            "Solved coding problem cleanly",
            "Strong feedback",
        ]

        desc = store.list_prior(job_id, newest_first=True)
        assert [entry["id"] for entry in desc] == [third["id"], second["id"], first["id"]]

        with pytest.raises(InterviewError):
            store.log_prior(job_id, "")
        with pytest.raises(JobNotFound):
            store.log_prior(9999, "2026-12-01", outcome="passed")


def test_per_user_isolation_without_cross_user_leakage(tmp_path):
    profiles = tmp_path / "profiles"
    alice = {"email": "alice@example.com"}
    bob = {"email": "bob@example.com"}

    with (
        InterviewStore.for_user(profiles, alice) as alice_store,
        InterviewStore.for_user(profiles, bob) as bob_store,
    ):
        alice_job = _add_job(alice_store, "AI Engineer", "OpenAI")
        bob_job = _add_job(bob_store, "ML Engineer", "Anthropic")

        alice_store.set_stage(alice_job, "interviewing")
        bob_store.set_stage(bob_job, "rejected")

        alice_store.create_upcoming(
            alice_job, "2026-12-20T10:00", round="Onsite", interviewer="Alice's Interviewer"
        )
        bob_store.create_upcoming(
            bob_job, "2026-12-21T11:00", round="Screen", interviewer="Bob's Interviewer"
        )

        alice_store.log_prior(
            alice_job, "2026-12-05", outcome="passed", notes="Alice confidential note"
        )
        bob_store.log_prior(
            bob_job, "2026-12-06", outcome="rejected", notes="Bob confidential note"
        )

        assert alice_store.get_stage(alice_job) == "interviewing"
        assert bob_store.get_stage(bob_job) == "rejected"

        alice_upcoming = alice_store.list_upcoming()
        bob_upcoming = bob_store.list_upcoming()
        assert len(alice_upcoming) == 1
        assert alice_upcoming[0]["interviewer"] == "Alice's Interviewer"
        assert len(bob_upcoming) == 1
        assert bob_upcoming[0]["interviewer"] == "Bob's Interviewer"

        alice_logs = alice_store.list_prior()
        bob_logs = bob_store.list_prior()
        assert len(alice_logs) == 1
        assert alice_logs[0]["notes"] == "Alice confidential note"
        assert len(bob_logs) == 1
        assert bob_logs[0]["notes"] == "Bob confidential note"

import sqlite3

import pytest

from job_pipeline import accounts
from job_pipeline.db import started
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


# In time order: no offset is read as UTC, and a date alone as its midnight.
IN_TIME_ORDER = [
    ("2026-12-20", "2026-12-20"),
    ("2026-12-20T09:00-05:00", "2026-12-20T09:00:00-05:00"),
    ("2026-12-20T15:00", "2026-12-20T15:00:00"),
    ("2026-12-20T16:00Z", "2026-12-20T16:00:00+00:00"),
    ("2026-12-20T13:00-08:00", "2026-12-20T13:00:00-08:00"),
    ("2026-12-21T05:00+05:30", "2026-12-21T05:00:00+05:30"),
]


def test_upcoming_interviews_with_utc_offsets_list_in_time_order(tmp_path):
    with InterviewStore.for_user(tmp_path / "profiles", {"email": "ana@example.com"}) as store:
        job_id = _add_job(store)
        for typed, _ in reversed(IN_TIME_ORDER):
            store.create_upcoming(job_id, typed)
        for listed in (store.list_upcoming(job_id), store.list_upcoming()):
            assert [row["scheduled_at"] for row in listed] == [kept for _, kept in IN_TIME_ORDER]


def test_prior_interviews_with_utc_offsets_list_in_time_order_both_ways(tmp_path):
    with InterviewStore.for_user(tmp_path / "profiles", {"email": "ana@example.com"}) as store:
        job_id = _add_job(store)
        for typed, _ in reversed(IN_TIME_ORDER):
            store.log_prior(job_id, typed)
        kept = [when for _, when in IN_TIME_ORDER]
        for only in (job_id, None):
            assert [row["occurred_at"] for row in store.list_prior(only)] == kept
            newest = store.list_prior(only, newest_first=True)
            assert [row["occurred_at"] for row in newest] == kept[::-1]


def test_interviews_at_the_same_moment_list_in_the_order_added(tmp_path):
    with InterviewStore.for_user(tmp_path / "profiles", {"email": "ana@example.com"}) as store:
        job_id = _add_job(store)
        same = ("2026-12-20T16:00Z", "2026-12-20T11:00-05:00", "2026-12-20T16:00")
        ids = [store.create_upcoming(job_id, when)["id"] for when in same]
        assert [row["id"] for row in store.list_upcoming(job_id)] == ids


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


# --- jobs with interviews are started, and a job's interviews are only ever its own ---

TRACKED = {
    "stage": lambda s, i: s.set_stage(i, "interviewing"),
    "upcoming": lambda s, i: s.create_upcoming(i, "2026-12-20", round="Panel"),
    "logged": lambda s, i: s.log_prior(i, "2026-12-10", outcome="passed"),
    "interview": lambda s, i: s.db.update(i, interview="2026-12-20"),
    "notes": lambda s, i: s.db.update(i, notes="Ask Sam about the team"),
}


@pytest.mark.parametrize("track", TRACKED.values(), ids=TRACKED)
def test_a_tracked_job_is_started_and_survives_removing_its_company(tmp_path, track):
    with InterviewStore(tmp_path) as store:
        kept = _add_job(store)
        untouched = _add_job(store, "Data Entry Clerk", "Beta")
        store.db.update(untouched, company="Acme")
        track(store, kept)
        before = (store.db.get(kept), store.list_upcoming(kept), store.list_prior(kept))
        assert started(before[0]) and not started(store.db.get(untouched))
        assert [started(r) for r in store.db.list() if r["id"] == kept] == [True]
        assert store.db.remove_company("Acme") == (1, 1)
        assert (store.db.get(kept), store.list_upcoming(kept), store.list_prior(kept)) == before
        with pytest.raises(JobNotFound):
            store.db.get(untouched)


@pytest.mark.parametrize("track", TRACKED.values(), ids=TRACKED)
def test_a_rescan_replaces_nothing_on_a_tracked_job(tmp_path, track):
    url = "https://example.com/a"
    first = Job("Acme", "ML Engineer", url, mission=2, mission_causes="old")
    again = Job("Acme", "ML Engineer", url, mission=5, mission_causes="new", form_read=True)
    again.materials = ["Portfolio"]
    with InterviewStore(tmp_path) as store:
        store.db.add([first], "2026-12-01")
        (row,) = store.db.list()
        track(store, row["id"])
        store.db.add([again], "2026-12-02")
        after = store.db.get(row["id"])
    assert (after["mission"], after["materials"], after["form_read"]) == (2, "Resume", False)


def _raw(folder, *statements):
    """Run SQL as an older job-pipeline or a database browser would: foreign keys off."""
    conn = sqlite3.connect(folder / "jobs.db")
    for sql in statements:
        conn.execute(sql)
    conn.commit()
    conn.close()


def test_deleting_a_job_row_deletes_its_interviews_and_no_others(tmp_path):
    with InterviewStore(tmp_path) as store:
        ids = [_add_job(store, company=c) for c in ("Beta", "Acme")]
        for i in ids:
            store.create_upcoming(i, "2026-12-20")
            store.log_prior(i, "2026-12-10")
        with store.db.write():
            store.db.conn.execute("DELETE FROM jobs WHERE id = ?", (ids[1],))
        assert [r["job_id"] for r in store.list_upcoming()] == [ids[0]]
        assert [r["job_id"] for r in store.list_prior()] == [ids[0]]


def test_a_new_job_never_inherits_the_interviews_of_one_deleted_elsewhere(tmp_path):
    with InterviewStore(tmp_path) as store:
        live, gone = _add_job(store, company="Beta"), _add_job(store)
        for i in (live, gone):
            store.create_upcoming(i, "2026-12-20")
            store.log_prior(i, "2026-12-10")
    _raw(tmp_path, f"DELETE FROM jobs WHERE id = {gone}")
    with InterviewStore(tmp_path) as store:
        new = _add_job(store, company="Gamma")
        assert new == gone  # SQLite hands the id out again
        assert store.list_upcoming(new) == [] == store.list_prior(new)
        assert len(store.list_upcoming(live)) == len(store.list_prior(live)) == 1


def test_upgrading_deletes_only_interviews_whose_job_is_gone(tmp_path):
    with InterviewStore(tmp_path) as store:
        ids = [_add_job(store, company=c) for c in ("Beta", "Delta", "Acme", "Gamma")]
        for i in ids:
            store.create_upcoming(i, "2026-12-20", notes=f"up {i}")
            store.log_prior(i, "2026-12-10", notes=f"log {i}")
        live, removed, gone, last = ids
        store.db.remove(removed, "2026-12-11")  # its row stays, so its interviews do too
        jobs = store.db.list() + store.db.list(removed=True)
        up = [r for r in store.list_upcoming() if r["job_id"] != gone]
        logs = [r for r in store.list_prior() if r["job_id"] != gone]
    _raw(tmp_path, f"DELETE FROM jobs WHERE id = {gone}", "UPDATE schema_version SET version = 17")
    with InterviewStore(tmp_path) as store:
        assert len(store.list_upcoming()) == 4  # reading changes nothing
        store.set_stage(live, "applied")
        assert store.list_upcoming() == up and store.list_prior() == logs
        assert {r["job_id"] for r in up} == {live, removed, last}
        now = store.db.list() + store.db.list(removed=True)
        want = [j | {"stage": "applied"} if j["id"] == live else j for j in jobs if j["id"] != gone]
        assert now == want
    (copy,) = tmp_path.glob("*-v17.db")  # the state before the clean-up is kept
    conn = sqlite3.connect(copy)
    assert conn.execute("SELECT COUNT(*) FROM upcoming_interviews").fetchone() == (4,)
    conn.close()

import sqlite3

import pytest

from job_scan.db import DBError, JobDB
from job_scan.models import Job


def test_open_creates_schema(tmp_path):
    path = tmp_path / "nested" / "jobs.db"
    with JobDB(path) as db:
        assert db.list() == []
    assert path.exists()
    conn = sqlite3.connect(path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"jobs", "schema_version"} <= tables


def make(title, company="Anthropic", url=None, category="AI Engineer", **kw):
    return Job(company, title, url or f"https://example.com/{title}", category=category, **kw)


def test_add_skips_duplicate_url(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        assert db.add([make("ML Engineer", url="https://x/1")], "2026-11-14") == 1
        assert db.add([make("Other title", url=" https://x/1 ")], "2026-11-14") == 0
        assert [r["title"] for r in db.list()] == ["ML Engineer"]


def test_add_skips_duplicate_company_title_normalized(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML  Engineer", company="Acme ")], "2026-11-14")
        assert db.add([make("ml engineer", company="ACME", url="https://other")], "2026-11-14") == 0
        assert db.add([make("ML Engineer II", company="Acme")], "2026-11-14") == 1


def test_reopen_and_rerun_adds_nothing(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    with JobDB(path) as again:
        assert again.add([make("ML Engineer")], "2026-11-15") == 0
        assert len(again.list()) == 1


def test_structured_fields_round_trip(tmp_path):
    fde = make(
        "Forward Deployed Engineer",
        category="FDE",
        level="entry",
        location="NYC",
        extra_locations=["SF", "Remote"],
        deadline="2027-01-15",
        materials=["Resume", "Cover Letter"],
        reason="customer-facing eng",
        source="greenhouse",
        job_id="123",
    )
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([fde, make("No deadline", deadline="")], "2026-11-14")
        first, second = sorted(db.list(), key=lambda r: r["id"])
    assert first["category"] == "FDE"
    assert first["level"] == "entry"
    assert first["locations"] == ["NYC", "SF", "Remote"]
    assert first["deadline"] == "2027-01-15"
    assert first["materials"] == "Resume, Cover Letter"
    assert first["reason"] == "customer-facing eng"
    assert first["source"] == "greenhouse"
    assert first["job_id"] == "123"
    assert first["learned_via"] == "Company careers site"
    assert first["scan_date"] == "2026-11-14"
    assert first["status"] == "new"
    assert second["deadline"] is None
    assert second["materials"] == "Resume"


def test_list_orders_by_priority_and_filters(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                make("ML Engineer", company="Zeta", category="ML Engineer"),
                make("AI Engineer", company="Beta", category="AI Engineer"),
                make("FDE", company="Zeta", category="FDE"),
                make("Applied", company="Alpha", category="Applied AI/ML"),
                make("Hand entered", company="Alpha", category=""),
            ],
            "2026-11-14",
        )
        assert [r["title"] for r in db.list()] == [
            "FDE",
            "Applied",
            "AI Engineer",
            "ML Engineer",
            "Hand entered",
        ]
        assert [r["title"] for r in db.list(company="zeta")] == ["FDE", "ML Engineer"]
        assert [r["title"] for r in db.list(category="engineer")] == ["AI Engineer", "ML Engineer"]
        assert db.list(status="applied") == []
        assert len(db.list(status="new")) == 5


def test_update_sets_hand_fields_and_rejects_bad_status_or_id(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        db.update(
            row["id"],
            status="applied",
            submitted="11/20/2026",
            network="Yes - Jane",
            interview="2026-12-01",
            notes="referral",
        )
        (row,) = db.list()
        assert row["status"] == "applied"
        assert row["submitted"] == "2026-11-20"
        assert row["network"] == "Yes - Jane"
        assert row["interview"] == "2026-12-01"
        assert row["notes"] == "referral"

        db.update(row["id"], notes="")  # only the given fields change
        (row,) = db.list()
        assert (row["notes"], row["status"]) == ("", "applied")

        with pytest.raises(DBError, match="status"):
            db.update(row["id"], status="ghosted")
        with pytest.raises(DBError, match="date"):
            db.update(row["id"], submitted="next week")
        with pytest.raises(DBError, match="No job with id 999"):
            db.update(999, status="offer")


def test_first_write_of_the_day_backs_up_the_state_before_it(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    day = tmp_path / "runs" / "2026-11-14" / "backup"
    with JobDB(path, backup_dir=day) as db:
        db.add([make("AI Engineer")], "2026-11-14")
        (row,) = [r for r in db.list() if r["title"] == "ML Engineer"]
        db.update(row["id"], status="applied")
    with JobDB(path, backup_dir=day) as db:  # a later command the same day
        db.update(row["id"], status="rejected")
    (bak,) = day.glob("jobs*.db")
    with JobDB(bak) as b:
        assert [(r["title"], r["status"]) for r in b.list()] == [("ML Engineer", "new")]


def test_backups_of_different_databases_with_the_same_name_are_kept_apart(tmp_path):
    day = tmp_path / "backup"
    for sub in ("trial", "real"):
        with JobDB(tmp_path / sub / "jobs.db", backup_dir=day) as db:
            db.add([make(f"{sub} role")], "2026-11-14")
    assert len(list(day.glob("jobs*.db"))) == 2


def test_a_broken_leftover_backup_file_does_not_block_writes(tmp_path):
    day = tmp_path / "backup"
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        bak = db.backup(day)
    bak.unlink()
    (day / (bak.name + ".tmp")).write_bytes(b"garbage from an interrupted backup" * 50)
    with JobDB(path, backup_dir=day) as db:
        assert db.add([make("ML Engineer")], "2026-11-14") == 1
    assert bak.exists()


def test_open_without_create_never_writes_to_another_file(tmp_path):
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE notes (x)")
    conn.commit()
    conn.close()
    for path in (empty, other):
        with pytest.raises(DBError, match="not a job-scan database"):
            JobDB(path, create=False)
    assert empty.read_bytes() == b""
    conn = sqlite3.connect(other)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert tables == {"notes"}


def test_a_failed_commit_is_rolled_back_not_saved_later(tmp_path):
    path = tmp_path / "jobs.db"
    JobDB(path).close()
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM jobs").fetchall()  # holds a read lock: COMMIT must wait
    try:
        with JobDB(path, timeout=0.1) as db:
            with pytest.raises(DBError, match="locked"):
                db.add([make("Unsaved role")], "2026-11-14")
            reader.execute("COMMIT")
            assert db.add([make("Saved role")], "2026-11-14") == 1
            assert [r["title"] for r in db.list()] == ["Saved role"]
    finally:
        reader.close()


def test_backup_is_taken_under_the_write_lock(tmp_path):
    path = tmp_path / "jobs.db"
    JobDB(path).close()
    day = tmp_path / "backup"
    other = sqlite3.connect(path)
    other.execute("BEGIN IMMEDIATE")
    try:
        with JobDB(path, backup_dir=day, timeout=0.1) as db, pytest.raises(DBError):
            db.add([make("ML Engineer")], "2026-11-14")
    finally:
        other.close()
    assert not day.exists() or not list(day.iterdir())  # no copy until it holds the lock


def test_backup_never_replaces_a_finished_backup(tmp_path, monkeypatch):
    path = tmp_path / "jobs.db"
    day = tmp_path / "backup"
    with JobDB(path) as db:
        db.add([make("Before")], "2026-11-14")
        bak = db.backup(day)
        db.add([make("After")], "2026-11-14")
        # Another command finished the day's backup while this one was copying.
        monkeypatch.setattr(type(bak), "exists", lambda self: False)
        db.backup(day)
        monkeypatch.undo()
    with JobDB(bak) as b:
        assert [r["title"] for r in b.list()] == ["Before"]
    assert [p.name for p in day.iterdir()] == [bak.name]  # no temp files left


def test_open_wraps_sqlite_errors(tmp_path):
    (tmp_path / "adir").mkdir()
    with pytest.raises(DBError, match="Can't open job database"):
        JobDB(tmp_path / "adir")
    bad = tmp_path / "log.xlsx"
    bad.write_bytes(b"PK\x03\x04 not a database at all" * 10)
    with pytest.raises(DBError, match="Can't open job database"):
        JobDB(bad)


def test_open_without_create_refuses_a_missing_database(tmp_path):
    with pytest.raises(DBError, match="No job database"):
        JobDB(tmp_path / "typo" / "jobs.db", create=False)
    assert not (tmp_path / "typo").exists()


def test_locked_database_is_a_clear_error(tmp_path):
    path = tmp_path / "jobs.db"
    JobDB(path).close()
    other = sqlite3.connect(path)
    other.execute("BEGIN IMMEDIATE")
    try:
        with JobDB(path, timeout=0.1) as db, pytest.raises(DBError, match="locked"):
            db.add([make("ML Engineer")], "2026-11-14")
    finally:
        other.close()

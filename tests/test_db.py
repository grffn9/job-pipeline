import json
import locale
import sqlite3
from contextlib import suppress
from datetime import date

import pytest

from job_pipeline import db as db_module
from job_pipeline import file_retry
from job_pipeline.comp import Pay
from job_pipeline.db import (
    EDITABLE,
    ENTERED_MANUAL,
    ENTERED_SCAN,
    SCHEMA_VERSION,
    SOURCE_LABEL,
    DBError,
    JobDB,
    JobNotFound,
    NoDatabase,
    parse_date,
    started,
    untouched,
)
from job_pipeline.models import STATUSES, Job, category_priority
from job_pipeline.prefs import Prefs
from job_pipeline.rank import rank_rows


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
        assert db.add([make("ML Engineer", url="https://x/1")], "2026-11-14").added == 1
        assert db.add([make("Other title", url=" https://x/1 ")], "2026-11-14").added == 0
        assert [r["title"] for r in db.list()] == ["ML Engineer"]


def test_add_skips_duplicate_company_title_normalized(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML  Engineer", company="Acme ")], "2026-11-14")
        res = db.add([make("ml engineer", company="ACME", url="https://other")], "2026-11-14")
        assert res.added == 0
        # A level variant is the same role now (dedup.group_key): it merges, not a new row.
        assert db.add([make("ML Engineer II", company="Acme")], "2026-11-14").added == 0
        assert len(db.list()) == 1


def test_reopen_and_rerun_adds_nothing(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    with JobDB(path) as again:
        assert again.add([make("ML Engineer")], "2026-11-15").added == 0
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
    assert (first["learned_via"], first["entered"]) == ("AI job search", ENTERED_SCAN)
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

        db.update(row["id"], status="  ghosted  ")
        assert db.get(row["id"])["status"] == "ghosted"
        with pytest.raises(DBError, match="non-empty"):
            db.update(row["id"], status=" ")
        with pytest.raises(DBError, match="date"):
            db.update(row["id"], submitted="next week")
        with pytest.raises(DBError, match="No job with id 999"):
            db.update(999, status="offer")


def test_edit_marking_applied_records_today_unless_a_date_is_given_or_kept(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer"), make("AI Engineer"), make("FDE")], "2026-11-14")
        one, two, three = (r["id"] for r in db.list())
        db.edit(one, "2026-11-26", status=" applied ")
        assert (db.get(one)["status"], db.get(one)["submitted"]) == ("applied", "2026-11-26")
        db.edit(one, "2026-11-30", status="applied")  # already has a date: kept
        assert db.get(one)["submitted"] == "2026-11-26"
        db.edit(two, "2026-11-26", status="applied", submitted="")  # '' clears: none recorded
        assert db.get(two)["submitted"] is None
        db.edit(three, "2026-11-26", status="interviewing", notes="call")
        assert db.get(three)["submitted"] is None
        with pytest.raises(JobNotFound):
            db.edit(999, "2026-11-26", status="applied")


def test_statuses_run_new_ready_applied_and_on(tmp_path):
    assert STATUSES == ("new", "ready", "applied", "interviewing", "offer", "rejected")
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        db.update(row["id"], status="ready")
        assert db.list(status="ready")[0]["id"] == row["id"]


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
        assert db.add([make("ML Engineer")], "2026-11-14").added == 1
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
        with pytest.raises(DBError, match="not a job-pipeline database"):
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
            assert db.add([make("Saved role")], "2026-11-14").added == 1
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


def no_hard_links(monkeypatch, refusals: int) -> list:
    """A file system without hard links, so the backup is moved into place with os.replace,
    which Windows refuses refusals times first while another copy has the file open."""

    def link(src, dst):
        raise OSError("hard links aren't supported here")

    real, refused = db_module.os.replace, []

    def replace(src, dst):
        if len(refused) < refusals:
            refused.append(dst)
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst)

    monkeypatch.setattr(db_module.os, "link", link)
    monkeypatch.setattr(db_module.os, "replace", replace)
    monkeypatch.setattr(file_retry, "WAIT", 0.05)
    monkeypatch.setattr(file_retry, "POLL", 0)
    return refused


def test_a_backup_replace_refused_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    path, day = tmp_path / "jobs.db", tmp_path / "backup"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
        refused = no_hard_links(monkeypatch, 1)
        bak = db.backup(day)
    assert refused == [bak]
    with JobDB(bak) as b:
        assert [r["title"] for r in b.list()] == ["ML Engineer"]
    assert [p.name for p in day.iterdir()] == [bak.name]  # no temp file left


def test_a_backup_replace_refused_for_good_raises(tmp_path, monkeypatch):
    path, day = tmp_path / "jobs.db", tmp_path / "backup"
    with JobDB(path) as db:
        no_hard_links(monkeypatch, 10**9)
        with pytest.raises(PermissionError):
            db.backup(day)
    assert list(day.iterdir()) == []  # no temp file left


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


def test_a_missing_database_is_its_own_error_so_callers_can_tell_it_from_a_broken_one(tmp_path):
    with pytest.raises(NoDatabase):
        JobDB(tmp_path / "jobs.db", create=False)
    assert not (tmp_path / "jobs.db").exists()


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


# --- schema v2: workplace, countries, pay, clearance, variants ---

V1_SCHEMA = """
CREATE TABLE schema_version (version INTEGER NOT NULL);
CREATE TABLE jobs (
    id          INTEGER PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    company     TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL DEFAULT '',
    title_key   TEXT NOT NULL DEFAULT '',
    company_key TEXT NOT NULL DEFAULT '',
    learned_via TEXT NOT NULL DEFAULT '',
    deadline    TEXT,
    materials   TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    level       TEXT NOT NULL DEFAULT '',
    locations   TEXT NOT NULL DEFAULT '[]',
    reason      TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    job_id      TEXT NOT NULL DEFAULT '',
    scan_date   TEXT,
    status      TEXT NOT NULL DEFAULT 'new',
    submitted   TEXT,
    network     TEXT,
    interview   TEXT,
    notes       TEXT
);
CREATE INDEX jobs_url ON jobs (url);
CREATE INDEX jobs_company_title ON jobs (company_key, title_key);
INSERT INTO schema_version VALUES (1);
INSERT INTO jobs (title, company, url, title_key, company_key, learned_via, deadline, materials,
                  category, level, locations, reason, source, job_id, scan_date, status,
                  submitted, network, interview, notes)
VALUES ('ML Engineer', 'Acme', 'https://acme/1', 'ml engineer', 'acme', 'Company careers site',
        '2027-01-15', 'Resume, Cover Letter', 'ML Engineer', 'entry', '["NYC"]', 'ml role',
        'greenhouse', '123', '2026-11-01', 'applied', '2026-11-02', 'Yes - Jane', NULL,
        'cafe notes');
"""
V2_ONLY = {"workplace", "countries", "pay", "clearance", "variants"}
NEW_COLUMNS = V2_ONLY | {
    "form_read",
    "essays",
    "packet",
    "ai_rule",
    "benefits",
    "culture",
    "growth",
    "mission",
    "mission_causes",
    "balance",
    "stability",
    "stability_from",
    "entered",
    "original_url",
    "fit",
    "fit_profile",
    "apply_url",
}


def v1_db(path, extra=""):
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA + extra)
    conn.close()
    return path


def raw(path, sql):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def version(path):
    return raw(path, "SELECT version FROM schema_version")


def columns(path):
    return {r[1] for r in raw(path, "PRAGMA table_info(jobs)")}


def test_new_database_is_the_current_version_with_all_columns(tmp_path):
    path = tmp_path / "jobs.db"
    JobDB(path).close()
    assert version(path) == [(SCHEMA_VERSION,)]
    assert NEW_COLUMNS <= columns(path)


def test_v1_database_reads_without_changing_the_file(tmp_path):
    path = v1_db(tmp_path / "jobs.db")
    before = path.read_bytes()
    for create in (True, False):
        with JobDB(path, create=create) as db:
            (row,) = db.list()
            assert db.find(make("ML Engineer", company="Acme"))["id"] == row["id"]
    assert (row["title"], row["locations"], row["status"]) == ("ML Engineer", ["NYC"], "applied")
    assert (row["workplace"], row["countries"], row["pay"]) == ("", [], None)
    assert (row["clearance"], row["variants"], row["benefits"]) == ("", [], 0)
    assert (row["culture"], row["growth"], row["mission"]) == (0, 0, 0)
    assert path.read_bytes() == before
    assert version(path) == [(1,)]


def test_first_write_migrates_a_v1_database_and_keeps_a_v1_copy(tmp_path):
    path = v1_db(tmp_path / "jobs.db")
    old_cols = ", ".join(sorted(columns(path)))
    before = raw(path, f"SELECT {old_cols} FROM jobs")
    kept = ", ".join(sorted(columns(path) - {"learned_via"}))
    unchanged = raw(path, f"SELECT {kept} FROM jobs")
    day = tmp_path / "backup"
    with JobDB(path, backup_dir=day) as db:
        assert db.add([make("AI Engineer", company="Beta")], "2026-11-15").added == 1
    assert version(path) == [(SCHEMA_VERSION,)]
    assert NEW_COLUMNS <= columns(path)
    assert raw(path, f"SELECT {kept} FROM jobs WHERE id = 1") == unchanged
    # The scanned row's old label is the AI job search's now, and it is marked as scanned.
    assert raw(path, "SELECT learned_via, entered FROM jobs WHERE id = 1") == [
        (SOURCE_LABEL, ENTERED_SCAN)
    ]
    (copy,) = day.glob("jobs-*-v1.db")
    assert version(copy) == [(1,)]
    assert not NEW_COLUMNS & columns(copy)
    assert raw(copy, f"SELECT {old_cols} FROM jobs") == before


def test_migration_to_v12_moves_the_old_labels_to_entered(tmp_path):
    rows = """
INSERT INTO jobs (title, company, url, learned_via, job_id)
VALUES ('By hand', 'Acme', 'https://acme/2', 'Manual entry', ''),
       ('Excel log', 'Acme', 'https://acme/3', 'Company careers site', ''),
       ('Handshake', 'Acme', 'https://acme/4', 'Handshake', '');
"""
    path = v1_db(tmp_path / "jobs.db", rows)
    with JobDB(path) as db:
        db.update(1, notes="later")
        got = {r["title"]: (r["learned_via"], r["entered"]) for r in db.list()}
    assert got == {
        "ML Engineer": (SOURCE_LABEL, ENTERED_SCAN),
        "By hand": ("", ENTERED_MANUAL),
        "Excel log": ("Company careers site", ""),
        "Handshake": ("Handshake", ""),
    }


def test_migration_copy_goes_next_to_the_database_without_a_backup_dir(tmp_path):
    path = v1_db(tmp_path / "jobs.db")
    with JobDB(path) as db:
        (row,) = db.list()
        db.update(row["id"], notes="later")
    (copy,) = tmp_path.glob("jobs-*-v1.db")
    assert raw(copy, "SELECT notes FROM jobs") == [("cafe notes",)]
    assert version(path) == [(SCHEMA_VERSION,)]


def test_migration_adds_only_missing_columns(tmp_path):
    # As if another process got half way: one new column is already there.
    half = "ALTER TABLE jobs ADD COLUMN workplace TEXT NOT NULL DEFAULT '';"
    path = v1_db(tmp_path / "jobs.db", half)
    with JobDB(path) as db:
        db.add([make("AI Engineer", workplace="remote")], "2026-11-15")
        assert {r["title"]: r["workplace"] for r in db.list()}["AI Engineer"] == "remote"
    assert version(path) == [(SCHEMA_VERSION,)]


def test_migration_is_a_no_op_on_the_current_version(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path, backup_dir=tmp_path / "backup") as db:
        db.add([make("ML Engineer")], "2026-11-14")
    with JobDB(path) as db:
        db.add([make("AI Engineer")], "2026-11-15")
    assert version(path) == [(SCHEMA_VERSION,)]
    assert not list(tmp_path.rglob("*-v1*"))


def test_a_newer_schema_version_refuses_to_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION + 1,))
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert len(db.list()) == 1  # reading is fine
        with pytest.raises(DBError, match="newer"):
            db.add([make("AI Engineer")], "2026-11-15")
        (row,) = db.list()
        with pytest.raises(DBError, match="newer"):
            db.update(row["id"], status="applied")
    assert raw(path, "SELECT title, status FROM jobs") == [("ML Engineer", "new")]
    assert version(path) == [(SCHEMA_VERSION + 1,)]


def test_repost_after_applying_keeps_hand_fields_and_adds_a_variant(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", location="NYC")], "2026-11-14")
        (row,) = db.list()
        hand = dict(
            status="applied",
            submitted="2026-11-20",
            network="Yes - Jane",
            interview="2026-12-01",
            notes="referral",
            learned_via="Career fair",
        )
        db.update(row["id"], **hand)
        repost = make("ML Engineer", url="https://acme/2", location="Boston, MA", level="mid")
        res = db.add([repost], "2026-11-21")
        assert (res.added, res.updated) == (0, [row["id"]])
        (after,) = db.list()
        assert {k: after[k] for k in hand} == hand
        for k in ("title", "company", "url", "category", "level", "reason", "entered"):
            assert after[k] == row[k]
        assert after["variants"] == [
            {"title": "ML Engineer", "url": "https://acme/2", "location": "Boston, MA"}
        ]
        assert after["locations"] == ["NYC", "Boston, MA"]

        again = db.add([repost], "2026-11-22")  # a rerun changes nothing
        assert (again.added, again.updated) == (0, [])
        assert db.list() == [after]


def test_folded_variants_are_kept_without_repeats(tmp_path):
    folded = {"title": "ML Engineer II", "url": "https://acme/3", "location": "SF"}
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1")], "2026-11-14")
        job = make("ML Engineer", url="https://acme/2", variants=[folded])
        db.add([job], "2026-11-15")
        db.add([job, make("ML Engineer I", url="https://acme/3")], "2026-11-16")
        (row,) = db.list()
    assert [v["url"] for v in row["variants"]] == ["https://acme/2", "https://acme/3"]


def test_different_teams_stay_separate_rows(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        assert db.add([make("ML Engineer, Platform")], "2026-11-14").added == 1
        assert db.add([make("ML Engineer, Ads")], "2026-11-14").added == 1
        assert len(db.list()) == 2


def test_a_directly_inserted_row_without_locations_is_matched_by_group_key(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db, db.write():
        rid = db.insert(title="Machine Learning Engineer I", company="Acme", url="")
    with JobDB(tmp_path / "jobs.db") as db:
        job = make("MLE", company="ACME", url="https://acme/9", location="NYC")
        assert db.find(job)["id"] == rid
        assert db.has(job)
        res = db.add([job], "2026-11-14")
        assert (res.added, res.updated) == (0, [rid])
        assert not db.has(make("Data Analyst", company="Acme"))
        assert db.find(make("MLE", company="Other")) is None


def test_empty_fields_are_filled_and_set_ones_never_overwritten(tmp_path):
    pay = Pay(150_000, 200_000)
    with JobDB(tmp_path / "jobs.db") as db:
        with db.write():
            rid = db.insert(title="ML Engineer", company="Acme", url="https://acme/1")
        full = make(
            "ML Engineer",
            url="https://acme/1",
            workplace="hybrid",
            countries=["US"],
            pay=pay,
            clearance="none",
            deadline="2027-01-15",
            materials=["Resume", "Transcript"],
        )
        assert db.add([full], "2026-11-14").updated == [rid]
        (row,) = db.list()
        assert (row["workplace"], row["countries"], row["clearance"]) == ("hybrid", ["US"], "none")
        assert row["pay"] == pay.to_dict()
        assert (row["deadline"], row["materials"]) == ("2027-01-15", "Resume, Transcript")

        other = make(
            "ML Engineer",
            url="https://acme/1",
            category="FDE",
            workplace="remote",
            countries=["CA"],
            pay=Pay(90_000, 100_000),
            clearance="active",
            deadline="2027-02-01",
            materials=["Resume", "Cover Letter"],
        )
        assert db.add([other], "2026-11-15").updated == []
        assert db.list() == [row]


def test_pay_countries_and_variants_round_trip(tmp_path):
    pay = Pay(120_000, 180_000, basis="structured", has_equity=True, location="NYC")
    variants = [{"title": "ML Engineer II", "url": "https://acme/2", "location": "SF"}]
    job = make("ML Engineer", pay=pay, countries=["US", "CA"], variants=variants)
    job.workplace = "hybrid"
    with JobDB(tmp_path / "jobs.db") as db:
        assert db.add([job, make("No pay")], "2026-11-14").added == 2
        rows = {r["title"]: r for r in db.list()}
    got = rows["ML Engineer"]
    assert Pay.from_dict(got["pay"]) == pay
    assert (got["countries"], got["variants"]) == (["US", "CA"], variants)
    assert got["workplace"] == "hybrid"
    assert (rows["No pay"]["pay"], rows["No pay"]["countries"]) == (None, [])


# --- edge cases found in review ---


def test_new_databases_opened_at_once_get_one_version_row(tmp_path, monkeypatch):
    import threading
    import time

    real = JobDB._add_columns

    def slow(self):  # widen the gap between "is it new?" and "make it v2"
        time.sleep(0.05)
        real(self)

    monkeypatch.setattr(JobDB, "_add_columns", slow)
    path = tmp_path / "jobs.db"
    errors: list[Exception] = []
    start = threading.Barrier(4)

    def open_it():
        start.wait()
        try:
            JobDB(path).close()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=open_it) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert version(path) == [(SCHEMA_VERSION,)]
    assert NEW_COLUMNS <= columns(path)


def test_an_unversioned_file_with_rows_is_upgraded_only_by_a_write(tmp_path):
    path = v1_db(tmp_path / "jobs.db", "DELETE FROM schema_version;")
    before = path.read_bytes()
    with JobDB(path) as db:
        assert [r["title"] for r in db.list()] == ["ML Engineer"]
    assert path.read_bytes() == before
    with JobDB(path) as db:
        db.add([make("AI Engineer", company="Beta")], "2026-11-15")
    assert version(path) == [(SCHEMA_VERSION,)]
    (copy,) = tmp_path.glob("jobs-*-v1.db")
    assert not NEW_COLUMNS & columns(copy)


def test_two_handles_on_a_v1_file_migrate_it_once(tmp_path):
    path = v1_db(tmp_path / "jobs.db")
    with JobDB(path) as a, JobDB(path) as b:
        assert len(a.list()) == len(b.list()) == 1
        a.add([make("AI Engineer", company="Beta", workplace="remote")], "2026-11-15")
        b.add([make("FDE", company="Gamma", workplace="hybrid")], "2026-11-15")
        assert {r["company"]: r["workplace"] for r in b.list()} == {
            "Acme": "",
            "Beta": "remote",
            "Gamma": "hybrid",
        }
    assert version(path) == [(SCHEMA_VERSION,)]
    assert len(list(tmp_path.glob("jobs-*-v1.db"))) == 1


def test_import_xlsx_rows_into_a_v1_database(tmp_path):
    from job_pipeline.xlsx_io import import_rows

    path = v1_db(tmp_path / "jobs.db")
    rows = [
        {"title": "ML Engineer", "company": "Acme", "url": "https://acme/1", "notes": "from xl"},
        {"title": "Data Scientist", "company": "Acme", "url": "", "status": "new", "_where": "r3"},
    ]
    with JobDB(path) as db:
        result = import_rows(rows, db)
        assert (result.added, result.merged) == (1, 1)
        got = {r["title"]: r for r in db.list()}
    assert got["ML Engineer"]["notes"] == "cafe notes\nfrom xl"
    assert (got["Data Scientist"]["locations"], got["Data Scientist"]["variants"]) == ([], [])
    assert version(path) == [(SCHEMA_VERSION,)]


def test_odd_json_values_read_as_their_defaults(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer", url="https://acme/1"), make("AI Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)
    variants = json.dumps([1, "x", {"title": "t", "url": "https://acme/2", "location": ""}])
    conn.execute(  # as a database browser might leave them
        "UPDATE jobs SET locations = 'NYC; Boston', countries = 'null', pay = '{\"min\": \"x\"}', "
        "variants = ? WHERE url = 'https://acme/1'",
        (variants,),
    )
    conn.execute(
        "UPDATE jobs SET locations = '\"SF\"', countries = '\"US\"', pay = '[1, 2]', "
        "variants = '{}' WHERE url != 'https://acme/1'"
    )
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        rows = {r["title"]: r for r in db.list()}
        odd, other = rows["ML Engineer"], rows["AI Engineer"]
        assert (odd["locations"], odd["countries"], odd["pay"]) == (["NYC; Boston"], [], None)
        assert [v["url"] for v in odd["variants"]] == ["https://acme/2"]
        assert (other["locations"], other["countries"]) == (["SF"], ["US"])
        assert (other["pay"], other["variants"]) == (None, [])
        repost = make("ML Engineer", url="https://acme/3", location="Austin, TX")
        res = db.add([repost], "2026-11-15")
        assert res.updated == [odd["id"]]
        (after,) = [r for r in db.list() if r["id"] == odd["id"]]
    assert after["locations"] == ["NYC; Boston", "Austin, TX"]
    assert [v["url"] for v in after["variants"]] == ["https://acme/2", "https://acme/3"]


def test_a_posting_kept_as_a_variant_is_not_added_again(tmp_path):
    folded = {"title": "ML Engineer, Platform Infra", "url": "https://acme/2", "location": ""}
    with JobDB(tmp_path / "jobs.db") as db:
        head = make("ML Engineer, Platform", url="https://acme/1", variants=[folded])
        db.add([head], "2026-11-14")
        alone = make("ML Engineer, Platform Infra", url="https://acme/2")
        assert db.has(alone)
        res = db.add([alone], "2026-11-15")
        assert (res.added, res.updated) == (0, [])
        assert len(db.list()) == 1


def test_variant_countries_and_workplace_round_trip(tmp_path):
    variants = [
        {
            "title": "ML Engineer",
            "url": "https://acme/2",
            "location": "London",
            "countries": ["GB"],
        },
        {
            "title": "ML Engineer",
            "url": "https://acme/3",
            "location": "Austin",
            "workplace": "remote",
        },
    ]
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", variants=variants)], "2026-11-14")
        (got,) = db.list()
    assert got["variants"] == variants


# --- review fixes: each posting's own metadata stays with that posting ---


def test_rescanning_a_known_variant_fills_its_missing_fields(tmp_path):
    austin = {"title": "ML Engineer", "url": "https://acme/2", "location": "Austin, TX"}
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", variants=[austin])], "2026-11-14")
        (row,) = db.list()
        seen = make(
            "ML Engineer",
            url="https://acme/2",
            location="Austin, TX",
            workplace="remote",
            countries=["US"],
        )
        assert db.add([seen], "2026-11-15").updated == [row["id"]]
        (after,) = db.list()
        assert after["variants"] == [austin | {"countries": ["US"], "workplace": "remote"}]
        assert (after["workplace"], after["countries"]) == ("", [])  # the row's own posting

        # A set field is never overwritten, and a rerun changes nothing.
        moved = make("ML Engineer", url="https://acme/2", location="Austin, TX", workplace="onsite")
        assert db.add([seen, moved], "2026-11-16").updated == []
        assert db.list() == [after]


def test_rescanning_the_row_fills_its_folded_variants_missing_fields(tmp_path):
    austin = {"title": "ML Engineer", "url": "https://acme/2", "location": ""}
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", variants=[austin])], "2026-11-14")
        known = austin | {"location": "Austin, TX", "workplace": "hybrid"}
        head = make("ML Engineer", url="https://acme/1", variants=[known])
        (row,) = db.list()
        assert db.add([head], "2026-11-15").updated == [row["id"]]
        (after,) = db.list()
    assert after["variants"] == [known]


def test_a_repost_elsewhere_never_fills_the_rows_own_place_fields(tmp_path):
    from job_pipeline import rank
    from job_pipeline.prefs import parse_prefs

    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", location="Remote")], "2026-11-14")
        london = make(
            "ML Engineer",
            url="https://acme/2",
            location="London, UK",
            countries=["GB"],
            workplace="onsite",
        )
        db.add([london], "2026-11-15")
        (row,) = db.list()
    assert (row["workplace"], row["countries"]) == ("", [])
    assert row["variants"] == [
        {
            "title": "ML Engineer",
            "url": "https://acme/2",
            "location": "London, UK",
            "countries": ["GB"],
            "workplace": "onsite",
        }
    ]
    prefs = parse_prefs({"remote_from": ["US"], "rank": ["location"]})
    assert rank.summary(row, prefs)["where"] == "remote"


def test_variant_extra_locations_round_trip_and_fill(tmp_path):
    nyc = {"title": "ML Engineer", "url": "https://acme/2", "location": "New York, NY"}
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", variants=[nyc])], "2026-11-14")
        more = nyc | {"extra_locations": ["Portsmouth, NH"]}
        db.add([make("ML Engineer", url="https://acme/1", variants=[more])], "2026-11-15")
        (row,) = db.list()
    assert row["variants"] == [more]


# --- schema v3: form_read, essays ---


def v2_db(path):
    cols = "".join(
        f"ALTER TABLE jobs ADD COLUMN {c};"
        for c in ("workplace TEXT NOT NULL DEFAULT ''", "countries TEXT NOT NULL DEFAULT '[]'",
                  "pay TEXT", "clearance TEXT NOT NULL DEFAULT ''",
                  "variants TEXT NOT NULL DEFAULT '[]'")
    )  # fmt: skip
    return v1_db(path, cols + "UPDATE schema_version SET version = 2;")


def test_v2_database_reads_with_form_defaults_and_migrates_on_first_write(tmp_path):
    path = v2_db(tmp_path / "jobs.db")
    with JobDB(path, create=False) as db:
        (row,) = db.list()
        assert (row["form_read"], row["essays"]) == (False, 0)
    assert version(path) == [(2,)]
    with JobDB(path, backup_dir=tmp_path / "backup") as db:
        db.add([make("AI Engineer", company="Beta", form_read=True, essays=2)], "2026-11-15")
        rows = {r["title"]: r for r in db.list()}
    assert version(path) == [(SCHEMA_VERSION,)]
    assert {"form_read", "essays"} <= columns(path)
    (copy,) = (tmp_path / "backup").glob("jobs-*-v2.db")
    assert version(copy) == [(2,)]
    assert (rows["AI Engineer"]["form_read"], rows["AI Engineer"]["essays"]) == (True, 2)
    assert (rows["ML Engineer"]["form_read"], rows["ML Engineer"]["essays"]) == (False, 0)


def test_add_stores_form_fields(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("AI Engineer", form_read=True, essays=3, materials=["Resume"]),
                make("ML Engineer")], "2026-11-15")  # fmt: skip
        rows = {r["title"]: r for r in db.list()}
    assert (rows["AI Engineer"]["form_read"], rows["AI Engineer"]["essays"]) == (True, 3)
    assert (rows["ML Engineer"]["form_read"], rows["ML Engineer"]["essays"]) == (False, 0)


def test_rescan_with_a_read_form_replaces_the_guessed_materials(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        guessed = make("AI Engineer", url="https://x/1", materials=["Resume", "Cover Letter"],
                       job_id="gh:anthropic:1")  # fmt: skip
        db.add([guessed], "2026-11-14")
        read = make("AI Engineer", url="https://x/1", materials=["Resume"], form_read=True,
                    essays=2)  # fmt: skip
        assert db.add([read], "2026-11-15").updated == [1]
        (row,) = db.list()
        assert (row["materials"], row["form_read"], row["essays"]) == ("Resume", True, 2)
        # Once read, a later scan (form now unreadable, or changed) leaves the row alone.
        again = make("AI Engineer", url="https://x/1", materials=["Resume", "Transcript"])
        assert db.add([again], "2026-11-16").updated == []
        again = make("AI Engineer", url="https://x/1", materials=["Resume"], form_read=True,
                     essays=4)  # fmt: skip
        assert db.add([again], "2026-11-16").updated == []
        (row,) = db.list()
        assert (row["materials"], row["essays"]) == ("Resume", 2)


@pytest.mark.parametrize("entered", ["", ENTERED_MANUAL])
def test_rescan_with_a_read_form_keeps_hand_entered_materials(tmp_path, entered):
    # An Excel log row (entered "") or one added by hand, whatever its learned_via says.
    with JobDB(tmp_path / "jobs.db") as db:
        with db.write():
            db.insert(
                title="AI Engineer",
                company="Anthropic",
                url="https://x/1",
                learned_via=SOURCE_LABEL,
                entered=entered,
                materials="Resume, Cover Letter, Portfolio",
            )
        read = make("AI Engineer", url="https://x/1", materials=["Resume"], form_read=True,
                    essays=1)  # fmt: skip
        db.add([read], "2026-11-15")
        (row,) = db.list()
    assert (row["materials"], row["form_read"], row["essays"]) == (
        "Resume, Cover Letter, Portfolio",
        True,
        1,
    )


def test_hand_edited_form_values_read_as_defaults(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("AI Engineer")], "2026-11-15")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE jobs SET form_read = 'yes', essays = 'two'")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        (row,) = db.list()
    assert (row["form_read"], row["essays"]) == (False, 0)


def test_a_similar_postings_form_never_fills_the_rows_form_fields(tmp_path):
    # find() matches the same title at another URL: that posting's form is not this row's.
    with JobDB(tmp_path / "jobs.db") as db:
        own = make("AI Engineer", url="https://x/1", materials=["Resume", "Cover Letter"],
                   job_id="gh:anthropic:1")  # fmt: skip
        db.add([own], "2026-11-14")
        other = make("AI Engineer", url="https://x/2", materials=["Resume"], form_read=True,
                     essays=3, job_id="gh:anthropic:2")  # fmt: skip
        db.add([other], "2026-11-15")
        (row,) = db.list()
        assert (row["materials"], row["form_read"], row["essays"]) == (
            "Resume, Cover Letter",
            False,
            0,
        )
        # The row's own form is still read later.
        mine = make("AI Engineer", url="https://x/1", materials=["Resume"], form_read=True,
                    essays=1, job_id="gh:anthropic:1")  # fmt: skip
        db.add([mine], "2026-11-16")
        (row,) = db.list()
    assert (row["materials"], row["form_read"], row["essays"]) == ("Resume", True, 1)


# --- schema v4: packet ---


def v3_db(path):
    v2_db(path)
    conn = sqlite3.connect(path)
    conn.executescript(
        "ALTER TABLE jobs ADD COLUMN form_read INTEGER NOT NULL DEFAULT 0;"
        "ALTER TABLE jobs ADD COLUMN essays INTEGER NOT NULL DEFAULT 0;"
        "UPDATE schema_version SET version = 3;"
    )
    conn.close()
    return path


def test_v3_database_reads_with_no_packet_without_being_written(tmp_path):
    path = v3_db(tmp_path / "jobs.db")
    before = path.read_bytes()
    for create in (True, False):
        with JobDB(path, create=create) as db:
            (row,) = db.list()
            assert row["packet"] == ""
    assert path.read_bytes() == before
    assert version(path) == [(3,)]


def test_first_write_upgrades_a_v3_database_and_keeps_a_v3_copy(tmp_path):
    path = v3_db(tmp_path / "jobs.db")
    day = tmp_path / "backup"
    with JobDB(path, backup_dir=day) as db:
        (row,) = db.list()
        db.update(row["id"], notes="later")
        (row,) = db.list()
    assert version(path) == [(SCHEMA_VERSION,)]
    assert {"packet", "ai_rule", "benefits", "growth", "mission"} <= columns(path)
    assert (row["packet"], row["notes"], row["status"]) == ("", "later", "applied")
    (copy,) = day.glob("jobs-*-v3.db")
    assert version(copy) == [(3,)]
    assert "packet" not in columns(copy)
    assert raw(copy, "SELECT notes FROM jobs") == [("cafe notes",)]


# --- schema v5: ai_rule ---


def v4_db(path):
    v3_db(path)
    conn = sqlite3.connect(path)
    conn.executescript(
        "ALTER TABLE jobs ADD COLUMN packet TEXT NOT NULL DEFAULT '';"
        "UPDATE schema_version SET version = 4;"
    )
    conn.close()
    return path


def test_v4_database_reads_with_no_ai_rule_and_upgrades_on_first_write(tmp_path):
    path = v4_db(tmp_path / "jobs.db")
    before = path.read_bytes()
    with JobDB(path, create=False) as db:
        (row,) = db.list()
        assert row["ai_rule"] == ""
    assert path.read_bytes() == before
    with JobDB(path, backup_dir=tmp_path / "backup") as db:
        db.set_ai_rule(row["id"], "Do not use AI")
        assert db.get(row["id"])["ai_rule"] == "Do not use AI"
    assert version(path) == [(SCHEMA_VERSION,)]
    (copy,) = (tmp_path / "backup").glob("jobs-*-v4.db")
    assert "ai_rule" not in columns(copy)


def test_set_ai_rule_records_and_clears_the_rule_on_one_row(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer"), make("AI Engineer")], "2026-11-14")
        ml, ai = sorted(db.list(), key=lambda r: r["id"])
        db.set_ai_rule(ml["id"], "  Do not use AI\n tools. ")
        assert db.get(ml["id"])["ai_rule"] == "Do not use AI tools."
        assert db.get(ml["id"])["status"] == "new"
        assert db.get(ai["id"]) == ai  # only that row changes
        db.set_ai_rule(ml["id"], "")
        assert db.get(ml["id"])["ai_rule"] == ""
        with pytest.raises(JobNotFound, match="No job with id 999"):
            db.set_ai_rule(999, "x")


# --- get and mark_ready (job-pipeline apply) ---


def test_get_returns_one_decoded_row_or_raises_job_not_found(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", location="NYC"), make("AI Engineer")], "2026-11-14")
        rows = {r["id"]: r for r in db.list()}
        for rid, row in rows.items():
            assert db.get(rid) == row
        assert db.get(min(rows))["locations"] == ["NYC"]
        with pytest.raises(JobNotFound, match="No job with id 999"):
            db.get(999)


def test_remove_company_deletes_its_untouched_jobs_and_keeps_the_rest(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [make("ML Engineer", company="Acme  AI"), make("AI Engineer", company="acme ai"),
             make("Built", company="Acme AI"), make("Applied", company="Acme AI"),
             make("Other", company="Zeta")],
            "2026-11-14",
        )  # fmt: skip
        ids = {r["title"]: r["id"] for r in db.list()}
        db.mark_ready(ids["Built"], "0003-acme-built")
        db.update(ids["Applied"], status="applied")
        assert db.remove_company("ACME AI") == (2, 2)  # (deleted, kept)
        assert sorted(r["title"] for r in db.list()) == ["Applied", "Built", "Other"]


@pytest.mark.parametrize(
    "typed, stored",
    [({"network": "Sam Rivera, recruiter"}, "Sam Rivera, recruiter"),
     ({"submitted": "12/01/2026"}, "2026-12-01")],
    ids=["network", "submitted"],
)  # fmt: skip
def test_remove_company_keeps_a_job_with_only_a_contact_or_a_submitted_date(
    tmp_path, typed, stored
):
    ((name, value),) = typed.items()
    with JobDB(tmp_path / "jobs.db") as db:
        titles = ("Typed", "Cleared", "Untouched")
        db.add([make(t, company="Acme") for t in titles], "2026-11-14")
        ids = {r["title"]: r["id"] for r in db.list()}
        db.update(ids["Typed"], **typed)
        db.update(ids["Cleared"], **typed)
        db.update(ids["Cleared"], **{name: ""})  # nothing left to keep
        before = db.get(ids["Typed"])
        assert (before["status"], before[name]) == ("new", stored)
        assert not started(before)  # scans, link checks and mission ratings still cover it
        assert db.remove_company("Acme") == (2, 1)
        assert db.list() == [before]


def test_remove_company_keeps_a_job_with_only_a_corrected_field(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        titles = ("Corrected", "Blanked", "Reset", "Rescanned")
        db.add([make(t, company="Acme") for t in titles], "2026-11-14")
        ids = {r["title"]: r["id"] for r in db.list()}
        db.update(ids["Corrected"], pay="$120,000/year")
        db.update(ids["Blanked"], level="")  # clearing a wrong value is a correction too
        db.update(ids["Reset"], pay="$120,000/year")
        db.unmark_edited(ids["Reset"], "pay")  # handed back to the scans
        # What a scan fills in isn't the person's.
        db.add([make("Rescanned", company="Acme", mission=4)], "2026-11-15")
        assert db.get(ids["Rescanned"])["mission"] == 4
        before = [db.get(ids["Corrected"]), db.get(ids["Blanked"])]
        assert not any(started(r) for r in before)  # scans and link checks still cover them
        assert db.remove_company("Acme") == (2, 2)
        assert [db.get(r["id"]) for r in before] == before
        assert len(db.list()) == 2


def test_remove_company_with_no_jobs_deletes_nothing(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("Other", company="Zeta")], "2026-11-14")
        assert db.remove_company("Acme") == (0, 0)
        assert len(db.list()) == 1


def test_remove_company_backs_up_the_database_first(tmp_path):
    backups = tmp_path / "backups"
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", company="Acme")], "2026-11-14")
    with JobDB(tmp_path / "jobs.db", backup_dir=backups) as db:
        db.remove_company("Acme")
    (copy,) = backups.iterdir()
    with JobDB(copy) as old:
        assert [r["title"] for r in old.list()] == ["ML Engineer"]


def test_mark_ready_sets_status_and_packet_on_a_new_row(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer"), make("AI Engineer")], "2026-11-14")
        ml, ai = sorted(db.list(), key=lambda r: r["id"])
        assert db.mark_ready(ml["id"], "0001-anthropic-ml-engineer") is True
        assert (db.get(ml["id"])["status"], db.get(ml["id"])["packet"]) == (
            "ready",
            "0001-anthropic-ml-engineer",
        )
        assert db.get(ai["id"]) == ai  # only that row changes


def test_mark_ready_raises_job_not_found_for_a_missing_id(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        with pytest.raises(JobNotFound, match="No job with id 999"):
            db.mark_ready(999, "0999-x")
        assert db.list() == [row]


def test_mark_ready_leaves_a_row_whose_status_moved_on_meanwhile(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        db.update(row["id"], status="applied", submitted="2026-11-20")
        before = db.get(row["id"])
        assert db.mark_ready(row["id"], "0001-x") is False
        assert db.get(row["id"]) == before
        assert before["packet"] == ""


def test_mark_ready_expect_lets_a_ready_row_take_a_rebuilt_packet(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        assert db.mark_ready(row["id"], "first") is True
        assert db.mark_ready(row["id"], "second") is False  # default expect: only "new"
        assert db.get(row["id"])["packet"] == "first"
        assert db.mark_ready(row["id"], "second", expect=("new", "ready")) is True
        assert db.get(row["id"])["packet"] == "second"


def test_mark_ready_upgrades_a_v3_database_first(tmp_path):
    path = v3_db(tmp_path / "jobs.db")
    with JobDB(path) as db:
        (row,) = db.list()
        db.update(row["id"], status="new")
        assert db.mark_ready(row["id"], "0001-acme-ml-engineer") is True
        assert db.get(row["id"])["packet"] == "0001-acme-ml-engineer"
    assert version(path) == [(SCHEMA_VERSION,)]


# --- manual entry ---


def test_find_exact_matches_a_link_a_variant_or_company_and_title_only(tmp_path):
    variant = {"title": "ML Engineer - NYC", "url": "https://x/2", "location": "NYC"}
    job = make("ML Engineer", company="Acme", url="https://x/1", variants=[variant])
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([job], "2026-11-14")
        assert db.find_exact(" https://x/1 ", "Other", "Other role")["id"] == 1
        assert db.find_exact("https://x/2", "acme", "Other role")["id"] == 1
        assert db.find_exact("", " ACME ", "ml  engineer")["id"] == 1
        assert db.find_exact("https://x/3", "Acme", "ML Engineer II") is None  # only similar
        assert db.find_exact("https://x/2", "Other", "Other role") is None  # another company


def test_add_manual_saves_a_new_job_marked_as_entered_by_hand(tmp_path):
    pay = Pay(120000, 150000)
    job = Job(
        "Acme", "Data Platform Engineer", " https://x/1 ", location="Boston, MA",
        category="Data Platform", materials=["Resume", "Cover Letter"], workplace="hybrid",
        clearance="none", deadline="12/01/2026", pay=pay,
    )  # fmt: skip
    with JobDB(tmp_path / "jobs.db") as db:
        job_id, added = db.add_manual(job, "2026-11-22")
        row = db.get(job_id)
    assert added is True
    assert (row["learned_via"], row["source"], row["status"]) == ("", "manual", "new")
    assert row["entered"] == ENTERED_MANUAL
    assert (row["company"], row["title"], row["url"]) == (
        "Acme", "Data Platform Engineer", "https://x/1",
    )  # fmt: skip
    assert (row["category"], row["locations"]) == ("Data Platform", ["Boston, MA"])
    assert (row["materials"], row["workplace"], row["clearance"]) == (
        "Resume, Cover Letter", "hybrid", "none",
    )  # fmt: skip
    assert (row["deadline"], row["scan_date"]) == ("2026-12-01", "2026-11-22")
    assert Pay.from_dict(row["pay"]).min == 120000


def test_add_manual_returns_the_existing_job_and_changes_nothing(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        first, _ = db.add_manual(Job("Acme", "ML Engineer", "https://x/1"), "2026-11-20")
        before = db.get(first)
        again, added = db.add_manual(
            Job("ACME", "ml engineer", "https://x/2", location="NYC"), "2026-11-22"
        )
        assert (again, added) == (first, False)
        assert db.get(first) == before and len(db.list()) == 1


def test_find_exact_with_only_a_link_ignores_rows_without_a_company_or_title(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        with db.write():
            db.insert(title="", company="", url="https://x/old")
        assert db.find_exact("https://x/new", "", "") is None


# --- benefits: the kinds of benefit a posting lists (benefits.score) ---


def test_benefits_round_trip_and_default_to_no_signal(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", benefits=2), make("AI Engineer")], "2026-11-14")
        rows = {r["title"]: r["benefits"] for r in db.list()}
    assert rows == {"ML Engineer": 2, "AI Engineer": 0}


def test_a_v5_database_gains_the_benefits_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 5: before benefits were stored
    conn.execute("ALTER TABLE jobs DROP COLUMN growth")
    conn.execute("ALTER TABLE jobs DROP COLUMN benefits")
    conn.execute("UPDATE schema_version SET version = 5")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["benefits"] == 0  # read before the upgrade: no signal
        db.add([make("ML Engineer", benefits=3)], "2026-11-15")
        assert db.list()[0]["benefits"] == 3  # a rescan fills the old row
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "benefits" in columns(path)
    assert list(tmp_path.glob("jobs-*-v5.db"))


def test_rescan_fills_a_rows_missing_benefits_but_never_replaces_them(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        assert db.add([make("ML Engineer", benefits=2)], "2026-11-15").updated == [row["id"]]
        assert db.list()[0]["benefits"] == 2
        assert db.add([make("ML Engineer", benefits=3)], "2026-11-16").updated == []
        assert db.list()[0]["benefits"] == 2


@pytest.mark.parametrize("typed, read", [("lots", 0), ("2", 2), (-1, 0), (7, 7)])
def test_hand_typed_benefits_read_as_a_count(tmp_path, typed, read):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE jobs SET benefits = ?", (typed,))
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["benefits"] == read


# --- culture: what the posting shows of its team and culture, read by the AI (culture.read) ---


def test_culture_round_trips_and_defaults_to_no_signal(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", culture=3), make("AI Engineer")], "2026-11-14")
        rows = {r["title"]: r["culture"] for r in db.list()}
    assert rows == {"ML Engineer": 3, "AI Engineer": 0}


def test_a_v6_database_gains_the_culture_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 6: before culture was stored
    conn.execute("ALTER TABLE jobs DROP COLUMN culture")
    conn.execute("UPDATE schema_version SET version = 6")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["culture"] == 0  # read before the upgrade: no signal
        db.add([make("ML Engineer", culture=2)], "2026-11-15")
        assert db.list()[0]["culture"] == 2  # a rescan fills the old row
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "culture" in columns(path)
    assert list(tmp_path.glob("jobs-*-v6.db"))


def test_rescan_fills_a_rows_missing_culture_but_never_replaces_it(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        assert db.add([make("ML Engineer", culture=1)], "2026-11-15").updated == [row["id"]]
        assert db.list()[0]["culture"] == 1
        assert db.add([make("ML Engineer", culture=3)], "2026-11-16").updated == []
        assert db.list()[0]["culture"] == 1


@pytest.mark.parametrize("typed, read", [("good", 0), ("3", 3), (-1, 0), (7, 0), (2, 2)])
def test_hand_typed_culture_reads_as_a_score_on_the_scale(tmp_path, typed, read):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE jobs SET culture = ?", (typed,))
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["culture"] == read


# --- growth: the career-growth signals a posting lists (growth.score) ---


def test_growth_round_trips_and_defaults_to_no_signal(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", growth=3), make("AI Engineer")], "2026-11-26")
        rows = {r["title"]: r["growth"] for r in db.list()}
    assert rows == {"ML Engineer": 3, "AI Engineer": 0}


def test_a_v7_database_gains_the_growth_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer", benefits=2, culture=3)], "2026-11-26")
    conn = sqlite3.connect(path)  # back to version 7: before growth was stored
    conn.execute("ALTER TABLE jobs DROP COLUMN growth")
    conn.execute("UPDATE schema_version SET version = 7")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["growth"] == 0  # read before the upgrade: no signal
        db.add([make("ML Engineer", growth=2)], "2026-11-27")
        (row,) = db.list()
        assert (row["growth"], row["benefits"], row["culture"]) == (2, 2, 3)  # rescan fills it
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "growth" in columns(path)
    assert list(tmp_path.glob("jobs-*-v7.db"))


def test_rescan_fills_a_rows_missing_growth_but_never_replaces_it(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-26")
        (row,) = db.list()
        assert db.add([make("ML Engineer", growth=1)], "2026-11-27").updated == [row["id"]]
        assert db.list()[0]["growth"] == 1
        assert db.add([make("ML Engineer", growth=4)], "2026-11-28").updated == []
        assert db.list()[0]["growth"] == 1


@pytest.mark.parametrize("typed, read", [("lots", 0), ("3", 3), (-1, 0), (9, 9)])
def test_hand_typed_growth_reads_as_a_count(tmp_path, typed, read):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-26")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE jobs SET growth = ?", (typed,))
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["growth"] == read


# --- mission: how well the company and work fit the person's causes (llm.rate_mission) ---


def test_mission_round_trips_and_defaults_to_no_signal(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", mission=4), make("AI Engineer")], "2026-11-26")
        rows = {r["title"]: r["mission"] for r in db.list()}
    assert rows == {"ML Engineer": 4, "AI Engineer": 0}


def test_a_v8_database_gains_the_mission_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-26")
    conn = sqlite3.connect(path)  # back to version 8: before mission was stored
    conn.execute("ALTER TABLE jobs DROP COLUMN mission")
    conn.execute("UPDATE schema_version SET version = 8")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["mission"] == 0  # read before the upgrade: no signal
        db.add([make("ML Engineer", mission=5)], "2026-11-27")
        assert db.list()[0]["mission"] == 5  # a rescan fills the old row
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "mission" in columns(path)
    assert list(tmp_path.glob("jobs-*-v8.db"))


def test_rescan_fills_a_rows_missing_mission_but_never_replaces_it(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-26")
        (row,) = db.list()
        assert db.add([make("ML Engineer", mission=2)], "2026-11-27").updated == [row["id"]]
        assert db.list()[0]["mission"] == 2
        assert db.add([make("ML Engineer", mission=5)], "2026-11-28").updated == []
        assert db.list()[0]["mission"] == 2


def test_rescan_rerates_mission_after_the_causes_change(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", mission=2, mission_causes="aaa")], "2026-11-26")
        (row,) = db.list()
        assert row["mission_causes"] == "aaa"
        again = make("ML Engineer", mission=5, mission_causes="bbb")
        assert db.add([again], "2026-11-27").updated == [row["id"]]
        row = db.get(row["id"])
        assert (row["mission"], row["mission_causes"]) == (5, "bbb")


def test_rescan_keeps_mission_rated_against_the_same_causes(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", mission=2, mission_causes="aaa")], "2026-11-26")
        (row,) = db.list()
        again = make("ML Engineer", mission=5, mission_causes="aaa")
        assert db.add([again], "2026-11-27").updated == []
        assert db.get(row["id"])["mission"] == 2


def test_rescan_rerates_a_mission_stored_before_its_causes_were_recorded(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", mission=2)], "2026-11-26")  # causes unknown
        (row,) = db.list()
        db.add([make("ML Engineer", mission=4, mission_causes="aaa")], "2026-11-27")
        row = db.get(row["id"])
        assert (row["mission"], row["mission_causes"]) == (4, "aaa")


def test_clearing_the_causes_leaves_stored_mission_alone(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", mission=2, mission_causes="aaa")], "2026-11-26")
        (row,) = db.list()
        assert db.add([make("ML Engineer")], "2026-11-27").updated == []  # rated nothing
        row = db.get(row["id"])
        assert (row["mission"], row["mission_causes"]) == (2, "aaa")


def test_new_causes_never_replace_a_mission_corrected_by_hand(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", mission=2, mission_causes="aaa")], "2026-11-26")
        (row,) = db.list()
        db.update(row["id"], mission="4")
        db.add([make("ML Engineer", mission=1, mission_causes="bbb")], "2026-11-27")
        row = db.get(row["id"])
        assert (row["mission"], row["mission_causes"]) == (4, "aaa")


def test_new_causes_never_replace_mission_on_a_started_job(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", mission=2, mission_causes="aaa")], "2026-11-26")
        (row,) = db.list()
        db.update(row["id"], status="applied")
        db.add([make("ML Engineer", mission=5, mission_causes="bbb")], "2026-11-27")
        row = db.get(row["id"])
        assert (row["mission"], row["mission_causes"]) == (2, "aaa")


def test_a_v15_database_gains_the_mission_causes_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer", mission=3)], "2026-11-26")
    conn = sqlite3.connect(path)  # back to version 15: before the causes were recorded
    conn.execute("ALTER TABLE jobs DROP COLUMN mission_causes")
    conn.execute("UPDATE schema_version SET version = 15")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["mission_causes"] == ""  # read before the upgrade: unknown
        db.add([make("ML Engineer", mission=5, mission_causes="aaa")], "2026-11-27")
        assert db.list()[0]["mission"] == 5
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "mission_causes" in columns(path)
    assert list(tmp_path.glob("jobs-*-v15.db"))


@pytest.mark.parametrize("typed, read", [("lots", 0), ("4", 4), (-1, 0), (9, 9)])
def test_hand_typed_mission_reads_as_a_number(tmp_path, typed, read):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-26")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE jobs SET mission = ?", (typed,))
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["mission"] == read


# --- balance: how a posting leans on work-life balance (balance.score) ---


def test_balance_round_trips_signed_and_defaults_to_no_signal(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        jobs = [make("ML Engineer", balance=2), make("AI Engineer", balance=-1), make("FDE")]
        db.add(jobs, "2026-11-14")
        rows = {r["title"]: r["balance"] for r in db.list()}
    assert rows == {"ML Engineer": 2, "AI Engineer": -1, "FDE": 0}


def test_a_v9_database_gains_the_balance_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 9: before balance was stored
    conn.execute("ALTER TABLE jobs DROP COLUMN balance")
    conn.execute("UPDATE schema_version SET version = 9")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["balance"] == 0  # read before the upgrade: no signal
        db.add([make("ML Engineer", balance=-2)], "2026-11-15")
        assert db.list()[0]["balance"] == -2  # a rescan fills the old row
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "balance" in columns(path)
    assert list(tmp_path.glob("jobs-*-v9.db"))


def test_rescan_fills_a_rows_missing_balance_but_never_replaces_it(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        assert db.add([make("ML Engineer", balance=-1)], "2026-11-15").updated == [row["id"]]
        assert db.list()[0]["balance"] == -1
        assert db.add([make("ML Engineer", balance=3)], "2026-11-16").updated == []
        assert db.list()[0]["balance"] == -1


@pytest.mark.parametrize("typed, read", [("lots", 0), ("2", 2), ("-1", -1), (-3, -3), (2.5, 0)])
def test_hand_typed_balance_reads_as_a_signed_count(tmp_path, typed, read):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE jobs SET balance = ?", (typed,))
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["balance"] == read


# --- stability: whether the posting looks stable or temporary (stability.score) ---


def test_stability_round_trips_and_defaults_to_no_signal(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [make("ML Engineer", stability=1), make("AI Engineer"), make("FDE", stability=-1)],
            "2026-11-14",
        )
        rows = {r["title"]: r["stability"] for r in db.list()}
    assert rows == {"ML Engineer": 1, "AI Engineer": 0, "FDE": -1}


def test_a_v10_database_gains_the_stability_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 10: before stability was stored
    conn.execute("ALTER TABLE jobs DROP COLUMN stability")
    conn.execute("UPDATE schema_version SET version = 10")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["stability"] == 0  # read before the upgrade: no signal
        db.add([make("ML Engineer", stability=-1)], "2026-11-15")
        assert db.list()[0]["stability"] == -1  # a rescan fills the old row
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "stability" in columns(path)
    assert list(tmp_path.glob("jobs-*-v10.db"))


def test_rescan_fills_a_rows_missing_stability_but_never_replaces_it(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        assert db.add([make("ML Engineer", stability=-1)], "2026-11-15").updated == [row["id"]]
        assert db.list()[0]["stability"] == -1
        assert db.add([make("ML Engineer", stability=1)], "2026-11-16").updated == []
        assert db.list()[0]["stability"] == -1


@pytest.mark.parametrize("typed, read", [("lots", 0), ("1", 1), ("-1", -1), (-4, -1), (7, 1)])
def test_hand_typed_stability_reads_as_its_sign(tmp_path, typed, read):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE jobs SET stability = ?", (typed,))
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["stability"] == read


# --- a rescan that read the posting's text corrects its balance and stability scores ---


def rescanned(tmp_path, stored, again):
    """The one row after a scan stored it and a rescan found it again."""
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", **stored)], "2026-11-14")
        db.add([make("ML Engineer", **again)], "2026-11-15")
        return db.list()[0]


READ = {"text_read": True}


@pytest.mark.parametrize("now", [0, 2])
def test_a_rescan_that_read_the_text_corrects_the_balance(tmp_path, now):
    assert rescanned(tmp_path, {"balance": -1}, {"balance": now, **READ})["balance"] == now


def test_a_rescan_that_read_no_text_leaves_both_scores(tmp_path):
    row = rescanned(tmp_path, {"balance": -1, "stability": -1, "stability_from": "posting"}, {})
    assert (row["balance"], row["stability"]) == (-1, -1)


def test_another_postings_text_leaves_the_rows_scores(tmp_path):
    stored = {"balance": -1, "stability": -1, "stability_from": "posting"}
    row = rescanned(tmp_path, stored, {"url": "https://example.com/other", **READ})
    assert (row["balance"], row["stability"]) == (-1, -1)


@pytest.mark.parametrize(
    "stored_from, again, want",
    [
        # The posting's own signal goes once its text gives none, whatever the employer's says.
        ("posting", {}, (0, "")),
        ("posting", {"stability_from": "employer"}, (0, "")),
        ("posting", {"stability": 1, "stability_from": "employer"}, (1, "employer")),
        # The employer's stays when the posting says nothing, and yields to a new signal.
        ("employer", {}, (-1, "employer")),
        ("employer", {"stability_from": "employer"}, (-1, "employer")),
        ("employer", {"stability": 1, "stability_from": "posting"}, (1, "posting")),
        # Stored before its origin was kept, it may be the employer's: only an answer about the
        # employer clears it.
        ("", {}, (-1, "")),
        ("", {"stability_from": "employer"}, (0, "")),
        ("", {"stability": -1, "stability_from": "posting"}, (-1, "posting")),
    ],
)
def test_a_rescan_corrects_stability_by_where_it_came_from(tmp_path, stored_from, again, want):
    stored = {"stability": -1, "stability_from": stored_from}
    row = rescanned(tmp_path, stored, {**again, **READ})
    assert (row["stability"], row["stability_from"]) == want


@pytest.mark.parametrize(
    "edit",
    [
        lambda db: db.update(1, balance="-1", stability="Temporary"),
        lambda db: db.update(1, status="applied"),
        lambda db: db.update(1, notes="Talked to a recruiter"),
    ],
)
def test_a_rescan_never_clears_edited_scores_or_a_started_jobs(tmp_path, edit):
    stored = {"balance": -2, "stability": 1, "stability_from": "posting"}
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", **stored)], "2026-11-14")
        edit(db)
        before = db.list()[0]
        db.add([make("ML Engineer", **READ)], "2026-11-15")
        assert db.list()[0] == before


def test_a_v19_database_gains_the_stability_from_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer", stability=-1)], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 19: before the origin was kept
    conn.execute("ALTER TABLE jobs DROP COLUMN stability_from")
    conn.execute("UPDATE schema_version SET version = 19")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.list()[0]["stability_from"] == ""  # read before the upgrade: unknown
        db.add([make("ML Engineer", **READ)], "2026-11-15")
        assert db.list()[0]["stability"] == -1
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "stability_from" in columns(path)


# --- position: the order the person dragged the ui's rows into (JobDB.set_order) ---


def three_jobs(db) -> list[int]:
    db.add([make("ML Engineer"), make("AI Engineer"), make("FDE")], "2026-11-14")
    return [r["id"] for r in db.list()]


def positions(db) -> dict[int, int]:
    return {r["id"]: r["position"] for r in db.list()}


def test_a_job_has_no_position_until_rows_are_put_in_order(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        ids = three_jobs(db)
        assert positions(db) == dict.fromkeys(ids, 0)


def test_set_order_numbers_the_listed_jobs_and_unplaces_the_rest(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        a, b, c = three_jobs(db)
        db.set_order([c, a])
        assert positions(db) == {c: 1, a: 2, b: 0}
        assert db.get(c)["position"] == 1
        db.set_order([])  # back to rank order
        assert positions(db) == {a: 0, b: 0, c: 0}


def test_set_order_keeps_the_places_of_the_jobs_it_is_told_to_keep(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        a, b, c = three_jobs(db)
        db.add([make("Data Engineer")], "2026-11-14")
        (d,) = {r["id"] for r in db.list()} - {a, b, c}
        db.set_order([a, b, c])
        db.set_order([d, c, a], keep=[b])  # b's company is hidden: the page left it out
        assert positions(db) == {d: 1, b: 2, c: 3, a: 4}  # b still second
        db.set_order([], keep=[b])  # nothing listed: back to rank order, kept jobs too
        assert set(positions(db).values()) == {0}


def test_set_order_keeps_an_unplaced_job_unplaced_and_lets_the_order_win(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        a, b, c = three_jobs(db)
        db.set_order([a, b])
        db.set_order([b, a], keep=[c, a])  # c has no place to keep; a is in the order
        assert positions(db) == {b: 1, a: 2, c: 0}


def test_set_order_with_a_job_that_is_not_there_changes_nothing(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        a, b, c = three_jobs(db)
        db.set_order([a, b])
        with pytest.raises(JobNotFound):
            db.set_order([c, 999])
        assert positions(db) == {a: 1, b: 2, c: 0}


def test_set_order_refuses_a_job_listed_twice(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        a, b, _ = three_jobs(db)
        with pytest.raises(DBError, match="more than once"):
            db.set_order([a, b, a])
        assert set(positions(db).values()) == {0}


def test_position_is_not_a_field_update_edits(tmp_path):
    assert "position" not in EDITABLE
    with JobDB(tmp_path / "jobs.db") as db:
        (a, *_) = three_jobs(db)
        with pytest.raises(DBError):
            db.update(a, position=3)


def test_a_rescan_keeps_a_jobs_position(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        a, b, c = three_jobs(db)
        db.set_order([b, a, c])
        db.add([make("ML Engineer", stability=1)], "2026-11-15")
        assert positions(db) == {b: 1, a: 2, c: 3}


def test_a_v11_database_gains_the_position_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 11: before positions were stored
    conn.execute("ALTER TABLE jobs DROP COLUMN position")
    conn.execute("UPDATE schema_version SET version = 11")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        (row,) = db.list()
        assert row["position"] == 0  # read before the upgrade: not placed
        db.set_order([row["id"]])
        assert db.list()[0]["position"] == 1
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "position" in columns(path)
    assert list(tmp_path.glob("jobs-*-v11.db"))


# --- correcting a job a scan got wrong ---


def test_update_corrects_scanned_fields_and_their_duplicate_keys(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Enginer", company="Acme")], "2026-11-14")
        (row,) = db.list()
        db.update(
            row["id"],
            title=" ML Engineer ",
            company="Acme AI",
            pay="$120,000 - $150,000/year",
            materials=["Resume", "Cover Letter (optional)"],
            locations="Boston, MA; Remote",
            workplace="hybrid",
            culture="good signs",
            deadline="12/01/2026",
        )
        row = db.get(row["id"])
        assert (row["title"], row["company"]) == ("ML Engineer", "Acme AI")
        assert (row["title_key"], row["company_key"]) == ("ml engineer", "acme ai")
        assert (row["pay"]["min"], row["pay"]["max"]) == (120000.0, 150000.0)
        assert row["materials"] == "Resume, Cover Letter (optional)"
        assert row["locations"] == ["Boston, MA", "Remote"]
        assert (row["workplace"], row["culture"], row["deadline"]) == ("hybrid", 3, "2026-12-01")
        # The corrected title is what a rescan of the posting now finds.
        assert db.find(make("ml engineer", company="ACME AI", url="https://other")) is not None
        with pytest.raises(DBError, match="blank"):
            db.update(row["id"], title=" ", notes="kept?")
        assert db.get(row["id"])["notes"] is None  # a refused edit saves nothing
        for bad in (
            {"scan_date": "2026-01-01"},
            {"source": "lever"},
            {"packet": "x"},
            {"form_read": "1"},
        ):
            with pytest.raises(DBError, match="Can't edit"):
                db.update(row["id"], **bad)


def test_a_survey_title_is_a_category_the_account_may_pick_and_it_ranks_with_it(tmp_path):
    titles = ("Financial Analyst", "Accountant")
    prefs = Prefs(rank=("fde",), titles=titles)
    with JobDB(tmp_path / "jobs.db") as db:
        jobs = [
            make("Analyst", url="https://acme/1", category="Similar"),
            make("ML Engineer", url="https://acme/2", category="FDE"),
        ]
        db.add(jobs, "2026-11-14")
        analyst = next(r for r in db.list() if r["title"] == "Analyst")
        with pytest.raises(DBError, match="category"):
            db.update(analyst["id"], category="Accountant")  # no survey titles given
        db.edit(analyst["id"], "2026-11-15", titles=titles, category="accountant")
        row = db.get(analyst["id"])
        assert (row["category"], row["edited"]) == ("Accountant", ["category"])
        # It ranks with that title: ahead of every AI category, behind the first title.
        assert category_priority(row["category"], titles) == 1
        assert [r["title"] for r in rank_rows(db.list(), prefs)] == ["Analyst", "ML Engineer"]
        db.update(analyst["id"], titles=titles, category="FDE")  # the AI categories still are
        assert db.get(analyst["id"])["category"] == "FDE"


def test_a_rescan_never_undoes_a_correction(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        wrong = Pay(10.0, 20.0, interval="hour")
        db.add([make("ML Engineer", url="https://acme/1", pay=wrong, benefits=1)], "2026-11-14")
        (row,) = db.list()
        db.update(row["id"], pay="", benefits="3", locations="Boston, MA", clearance="none")
        again = make(
            "ML Engineer", url="https://acme/1", pay=wrong, benefits=2, location="Austin, TX",
            clearance="active",
        )  # fmt: skip
        db.add([again], "2026-11-15")
        row = db.get(row["id"])
        assert row["pay"] is None  # cleared by hand: the scan doesn't fill it back in
        assert (row["benefits"], row["locations"], row["clearance"]) == (3, ["Boston, MA"], "none")
        assert row["edited"] == ["pay", "benefits", "locations", "clearance"]


def test_a_form_read_later_never_replaces_materials_picked_by_hand(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", job_id="1")], "2026-11-14")
        (row,) = db.list()
        db.update(row["id"], materials=["Resume", "Transcript"], essays="1")
        form = make("ML Engineer", url="https://acme/1", job_id="1", form_read=True, essays=3,
                    materials=["Resume", "Cover Letter"])  # fmt: skip
        db.add([form], "2026-11-15")
        row = db.get(row["id"])
        assert (row["materials"], row["essays"], row["form_read"]) == (
            "Resume, Transcript",
            1,
            True,
        )


def test_a_v12_database_gains_the_edited_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 12: before corrections were recorded
    conn.execute("ALTER TABLE jobs DROP COLUMN edited")
    conn.execute("UPDATE schema_version SET version = 12")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        (row,) = db.list()
        assert row["edited"] == []
        db.update(row["id"], level="entry")
        assert db.get(row["id"])["edited"] == ["level"]
    assert version(path) == [(SCHEMA_VERSION,)]
    assert list(tmp_path.glob("jobs-*-v12.db"))


BOARD_LINK = "https://boards.example.com/acme/1"


def corrected_job(db, **more) -> int:
    """A scanned job whose title and link were both corrected; its id."""
    db.add([make("ML Engineer", company="Acme", url=BOARD_LINK)], "2026-11-14")
    (row,) = db.list()
    fields = {"title": "Data Scientist", "url": "https://acme.example.com/jobs/ds"} | more
    db.update(row["id"], **fields)
    return row["id"]


def scan_again(db):
    return db.add([make("ML Engineer", company="Acme", url=BOARD_LINK)], "2026-11-15")


# The company corrected too: nothing the posting says is left on the row but its first link.
@pytest.mark.parametrize("more", [{}, {"company": "Acme Labs"}])
def test_a_job_whose_title_and_link_were_corrected_is_not_added_again(tmp_path, more):
    with JobDB(tmp_path / "jobs.db") as db:
        job_id = corrected_job(db, **more)
        assert scan_again(db).added == 0
        (row,) = db.list()
        assert row["id"] == job_id
        assert (row["title"], row["url"]) == ("Data Scientist", "https://acme.example.com/jobs/ds")


def test_a_job_corrected_then_removed_stays_removed(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        job_id = corrected_job(db)
        db.remove(job_id, "2026-11-15")
        res = scan_again(db)
        assert (res.added, res.removed) == (0, 1)
        assert db.list() == []


def test_later_corrections_keep_the_link_the_scan_found(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        job_id = corrected_job(db)
        db.update(job_id, url="https://acme.example.com/jobs/ds-2")
        db.update(job_id, url="")
        db.unmark_edited(job_id, "title", "url")  # the values stay, so the first link must too
        assert db.get(job_id)["original_url"] == BOARD_LINK
        assert scan_again(db).added == 0


def test_only_a_changed_link_records_the_original(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url=BOARD_LINK)], "2026-11-14")
        db.update(1, title="Data Scientist", url=BOARD_LINK)
        assert db.get(1)["original_url"] == ""


def test_a_posting_goes_to_the_row_with_its_link_before_one_corrected_from_it(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        corrected_job(db)
        own = db.insert(title="ML Engineer", company="Acme", url=BOARD_LINK)
        db.conn.commit()
        assert db.find(make("ML Engineer", company="Acme", url=BOARD_LINK))["id"] == own


def test_a_v20_database_keeps_original_links_from_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer", company="Acme", url=BOARD_LINK)], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 20: before original links were kept
    conn.execute("DROP INDEX IF EXISTS jobs_original_url")
    if "original_url" in columns(path):
        conn.execute("ALTER TABLE jobs DROP COLUMN original_url")
    conn.execute("UPDATE schema_version SET version = 20")
    conn.commit()
    conn.close()
    before = path.read_bytes()
    with JobDB(path) as db:
        assert db.get(1)["original_url"] == ""
        assert db.find(make("Other role", company="Other", url="https://x/9")) is None
        assert path.read_bytes() == before  # reading doesn't upgrade it
        db.update(1, title="Data Scientist", url="https://acme.example.com/jobs/ds")
        assert scan_again(db).added == 0
    assert version(path) == [(SCHEMA_VERSION,)]
    assert list(tmp_path.glob("jobs-*-v20.db"))


def test_tracking_your_progress_is_not_a_correction(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        db.update(row["id"], status="applied", notes="sent", submitted="2026-11-20")
        assert db.get(row["id"])["edited"] == []


def test_unmark_edited_lets_the_next_scan_fill_and_merge_again(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        pay = Pay(120000, 150000)
        db.add(
            [make("ML Engineer", url="https://acme/1", pay=pay, benefits=1, location="Boston, MA")],
            "2026-11-14",
        )
        (row,) = db.list()
        db.update(row["id"], pay="", benefits="3", locations="Cambridge, MA")
        assert db.get(row["id"])["edited"] == ["pay", "benefits", "locations"]
        db.unmark_edited(row["id"], "pay", "locations", "clearance")  # clearance wasn't marked
        assert db.get(row["id"])["edited"] == ["benefits"]
        again = make(
            "ML Engineer",
            url="https://acme/1",
            pay=pay,
            benefits=2,
            location="Austin, TX",
        )
        res = db.add([again], "2026-11-15")
        assert res.updated == [row["id"]]
        after = db.get(row["id"])
        assert after["pay"] == pay.to_dict()
        assert after["locations"] == ["Cambridge, MA", "Austin, TX"]
        assert after["benefits"] == 3  # still protected


def test_unmark_edited_validates_job_and_fields(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        with pytest.raises(JobNotFound):
            db.unmark_edited(999, "pay")
        with pytest.raises(DBError):
            db.unmark_edited(row["id"])
        for bad in ("notes", "status", "scan_date", "position"):
            with pytest.raises(DBError, match="un-mark"):
                db.unmark_edited(row["id"], bad)


# --- removing a job: it stays removed, however a scan finds it again ---


def test_a_removed_job_leaves_the_list_and_a_rescan_does_not_bring_it_back(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1"), make("AI Engineer")], "2026-11-14")
        ids = {r["title"]: r["id"] for r in db.list()}
        db.remove(ids["ML Engineer"], "2026-11-20")
        assert [r["title"] for r in db.list()] == ["AI Engineer"]
        # The same posting, a repost at a new link, and a level variant: all the same role.
        again = [
            make("ML Engineer", url="https://acme/1"),
            make("ML Engineer", url="https://acme/2"),
            make("ML Engineer II", url="https://acme/3"),
        ]
        res = db.add(again, "2026-11-21")
        assert (res.added, res.updated, res.removed) == (0, [], 3)
        assert [r["title"] for r in db.list()] == ["AI Engineer"]
        (gone,) = db.list(removed=True)
        assert (gone["id"], gone["removed"], gone["variants"]) == (
            ids["ML Engineer"],
            "2026-11-20",
            [],
        )


def test_a_removed_job_survives_reopening_the_database(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
        db.remove(db.list()[0]["id"], "2026-11-20")
    with JobDB(path) as again:
        assert again.add([make("ML Engineer")], "2026-11-21").added == 0
        assert again.list() == []


def test_adding_says_which_removed_jobs_the_matches_were(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        jobs = [make("ML Engineer"), make("Data Scientist"), make("Research Engineer")]
        db.add(jobs, "2026-11-14")
        ids = {r["title"]: r["id"] for r in db.list()}
        db.remove_jobs([ids["ML Engineer"], ids["Data Scientist"]], "2026-11-20")
        far = make("Data Scientist")
        far.fit = 1  # too far from the person's experience: no match to restore
        result = db.add([jobs[0], jobs[0], far, jobs[2]], "2026-11-21")
        assert result.was_removed == [ids["ML Engineer"]]
        assert (result.added, result.removed) == (0, 3)


def test_restore_puts_a_removed_job_back_as_it_was(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        (row,) = db.list()
        db.update(row["id"], notes="maybe later")
        db.remove(row["id"], "2026-11-20")
        db.restore(row["id"])
        (back,) = db.list()
        assert back["removed"] == "" and back["notes"] == "maybe later"
        assert db.list(removed=True) == []


def test_remove_and_restore_need_a_job_that_is_there(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        with pytest.raises(JobNotFound, match="No job with id 9"):
            db.remove(9, "2026-11-20")
        with pytest.raises(JobNotFound, match="No job with id 9"):
            db.restore(9)


def test_removing_twice_keeps_the_first_date(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        job_id = db.list()[0]["id"]
        db.remove(job_id, "2026-11-20")
        db.remove(job_id, "2026-11-25")
        assert db.get(job_id)["removed"] == "2026-11-20"


def test_a_removed_job_gives_up_its_place_in_your_order(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("A"), make("B"), make("C")], "2026-11-14")
        ids = {r["title"]: r["id"] for r in db.list()}
        db.set_order([ids["C"], ids["A"], ids["B"]])
        db.remove(ids["A"], "2026-11-20")
        assert db.get(ids["A"])["position"] == 0
        db.restore(ids["A"])
        assert db.get(ids["A"])["position"] == 0  # back unplaced, in rank order


def test_adding_a_removed_job_by_hand_brings_it_back(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1")], "2026-11-14")
        job_id = db.list()[0]["id"]
        db.remove(job_id, "2026-11-20")
        manual = Job("Anthropic", "ML Engineer", "https://acme/1")
        assert db.add_manual(manual, "2026-11-21") == (job_id, True)
        assert [r["id"] for r in db.list()] == [job_id]


def test_remove_company_keeps_removed_jobs_so_adding_it_again_does_not_bring_them_back(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", company="Acme"), make("AI Engineer", company="Acme")], "d")
        ids = {r["title"]: r["id"] for r in db.list()}
        db.remove(ids["ML Engineer"], "2026-11-20")
        assert db.remove_company("Acme") == (1, 0)  # the removed job is neither deleted nor kept
        assert db.add([make("ML Engineer", company="Acme")], "2026-11-21").added == 0
        assert db.list() == []


def test_several_jobs_are_removed_and_restored_together(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("A"), make("B"), make("C")], "2026-11-14")
        ids = {r["title"]: r["id"] for r in db.list()}
        db.remove_jobs([ids["A"], ids["C"]], "2026-11-20")
        assert [r["title"] for r in db.list()] == ["B"]
        assert sorted(r["title"] for r in db.list(removed=True)) == ["A", "C"]
        db.restore_jobs([ids["A"], ids["C"]])
        assert sorted(r["title"] for r in db.list()) == ["A", "B", "C"]


def test_removing_or_restoring_several_with_one_missing_changes_nothing(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("A"), make("B")], "2026-11-14")
        ids = [r["id"] for r in db.list()]
        with pytest.raises(JobNotFound, match="No job with id 99"):
            db.remove_jobs([ids[0], 99], "2026-11-20")
        assert len(db.list()) == 2
        db.remove_jobs(ids, "2026-11-20")
        with pytest.raises(JobNotFound, match="No job with id 99"):
            db.restore_jobs([ids[0], 99])
        assert db.list() == []


def test_removing_a_job_backs_up_the_database_first(tmp_path):
    backups = tmp_path / "backups"
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
    with JobDB(tmp_path / "jobs.db", backup_dir=backups) as db:
        db.remove(db.list()[0]["id"], "2026-11-20")
    (copy,) = backups.iterdir()
    with JobDB(copy) as old:
        assert [r["title"] for r in old.list()] == ["ML Engineer"]


# --- a scan never replaces anything on a job you have started on ---


@pytest.mark.parametrize("started", ["ready", "applied", "interviewing", "phone screen", "packet"])
def test_a_rescan_never_replaces_the_materials_of_a_job_you_started_on(tmp_path, started):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", materials=["Resume"])], "2026-11-14")
        job_id = db.list()[0]["id"]
        if started == "packet":
            db.mark_ready(job_id, "0001-acme-ml-engineer")
        else:
            db.update(job_id, status=started)
        before = db.get(job_id)
        form = make(
            "ML Engineer", url="https://acme/1", materials=["Resume", "Cover letter"],
            form_read=True, essays=2,
        )  # fmt: skip
        assert db.add([form], "2026-11-21").updated == []
        assert db.get(job_id) == before


def test_a_rescan_still_reads_the_form_into_a_job_you_have_not_started(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1", materials=["Resume"])], "2026-11-14")
        job_id = db.list()[0]["id"]
        form = make(
            "ML Engineer", url="https://acme/1", materials=["Resume", "Cover letter"],
            form_read=True, essays=2,
        )  # fmt: skip
        db.add([form], "2026-11-21")
        after = db.get(job_id)
        assert (after["materials"], after["form_read"], after["essays"]) == (
            "Resume, Cover letter", True, 2,
        )  # fmt: skip


def test_a_rescan_never_changes_the_status_or_packet_of_a_job_you_started_on(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer", url="https://acme/1")], "2026-11-14")
        job_id = db.list()[0]["id"]
        db.mark_ready(job_id, "0001-acme-ml-engineer")
        res = db.add([make("ML Engineer", url="https://acme/1", deadline="2026-12-31")], "d")
        assert res.added == 0
        after = db.get(job_id)
        assert (after["status"], after["packet"]) == ("ready", "0001-acme-ml-engineer")
        assert len(db.list()) == 1


def test_list_ranks_survey_titles_in_their_order_when_given(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                make("Similar role", company="Alpha", category="Similar"),
                make("Ops", company="Alpha", category="Operations Analyst"),
                make("Fin", company="Zeta", category="Financial Analyst"),
                make("FDE", company="Zeta", category="FDE"),
            ],
            "2026-11-14",
        )
        # no titles: the survey categories tie after the AI ones, by company
        assert [r["title"] for r in db.list()] == ["FDE", "Similar role", "Ops", "Fin"]
        titles = ("Financial Analyst", "Operations Analyst")
        assert [r["title"] for r in db.list(titles=titles)] == [
            "Fin",
            "Ops",
            "FDE",
            "Similar role",
        ]


def test_v16_database_migrates_to_v17_with_stage_and_interview_tables(tmp_path):
    path = v1_db(tmp_path / "jobs.db")
    with JobDB(path) as db:
        db.add([make("ML Engineer", company="Beta")], "2026-11-14")
    # Simulate a v16 database by removing the v17 column/tables and setting schema_version=16.
    conn = sqlite3.connect(path)
    conn.executescript(
        "DROP TABLE upcoming_interviews;"
        "DROP TABLE interview_logs;"
        "ALTER TABLE jobs DROP COLUMN stage;"
        "UPDATE schema_version SET version = 16;"
    )
    conn.commit()
    conn.close()

    before = path.read_bytes()
    with JobDB(path, create=False) as db:
        row = db.get(1)
        assert row["stage"] == ""
        assert db.list_upcoming_interviews() == []
        assert db.list_interview_logs() == []
    assert path.read_bytes() == before  # read-only access does not migrate

    with JobDB(path) as db:
        assert db.set_stage(1, "screening") == "screening"
        assert db.get_stage(1) == "screening"
        assert db.get(1)["stage"] == "screening"
    assert version(path) == [(SCHEMA_VERSION,)]
    assert "stage" in columns(path)
    tables = {r[0] for r in raw(path, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"upcoming_interviews", "interview_logs"} <= tables


def test_a_v18_database_gains_the_posting_folder_column_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)  # back to version 18: before posting folders were recorded
    conn.execute("ALTER TABLE jobs DROP COLUMN posting_folder")
    conn.execute("UPDATE schema_version SET version = 18")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.get(1)["posting_folder"] == ""
        db.set_posting_folder(1, "1_Acme_MLEngineer")
        assert db.get(1)["posting_folder"] == "1_Acme_MLEngineer"
    assert version(path) == [(SCHEMA_VERSION,)]
    assert list(tmp_path.glob("jobs-*-v18.db"))


MONTH_NAMES = (
    "January February March April May June July August September October November December"
).split()


def test_parse_date_reads_every_english_month_full_or_shortened():
    for number, name in enumerate(MONTH_NAMES, 1):
        for month in (name, name[:3], f"{name[:3]}.", name.upper()):
            assert parse_date(f"{month} 2nd, 2026") == date(2026, number, 2), month


def test_parse_date_reads_english_months_whatever_the_machine_s_locale():
    before = locale.setlocale(locale.LC_TIME)
    try:
        for name in ("de_DE.UTF-8", "de_DE", "German_Germany"):
            with suppress(locale.Error):
                locale.setlocale(locale.LC_TIME, name)
                break
        else:
            pytest.skip("no German locale installed")
        assert parse_date("March 3, 2027") == date(2027, 3, 3)
        assert parse_date("Oct. 1st, 2026") == date(2026, 10, 1)
    finally:
        locale.setlocale(locale.LC_TIME, before)


# --- the link to where a job is applied to, when it isn't its posting's page ---

APPLY_LINK = "https://forms.example.com/apply/1"


def test_a_v22_database_gains_the_apply_link_at_its_first_write(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add([make("ML Engineer")], "2026-11-14")
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE jobs DROP COLUMN apply_url")
    conn.execute("UPDATE schema_version SET version = 22")
    conn.commit()
    conn.close()
    with JobDB(path) as db:
        assert db.get(1)["apply_url"] == ""
        db.update(1, apply_url=APPLY_LINK)
        assert db.get(1)["apply_url"] == APPLY_LINK
    assert version(path) == [(SCHEMA_VERSION,)]
    assert list(tmp_path.glob("jobs-*-v22.db"))


def test_an_apply_link_is_the_persons_own_and_forgets_the_boards_form(tmp_path):
    scanned = make("ML Engineer", url=BOARD_LINK, form_read=True, essays=2, materials=["Resume"])
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([scanned], "2026-11-14")
        assert untouched(db.get(1))
        db.update(1, apply_url=APPLY_LINK)
        row = db.get(1)
        assert (row["form_read"], row["essays"], row["edited"]) == (False, 0, [])
        assert row["url"] == BOARD_LINK and row["original_url"] == ""
        assert not started(row) and not untouched(row)
        # The board's form isn't the one applied through, so a scan never brings it back.
        db.add([scanned], "2026-11-15")
        row = db.get(1)
        assert (row["form_read"], row["essays"], row["apply_url"]) == (False, 0, APPLY_LINK)
        # The same link again changes nothing; clearing it lets the board's form count again.
        db.set_form(1, ["Resume", "Cover Letter"], 1)
        db.update(1, apply_url=APPLY_LINK)
        assert db.get(1)["form_read"] is True
        db.update(1, apply_url="")
        assert db.get(1)["form_read"] is False
        db.add([scanned], "2026-11-16")
        assert (db.get(1)["form_read"], db.get(1)["essays"]) == (True, 2)


def test_set_form_records_what_the_form_asks_but_never_over_a_correction(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([make("ML Engineer")], "2026-11-14")
        db.set_form(1, ["Resume", "Transcript"], 3)
        row = db.get(1)
        assert row["materials"] == "Resume, Transcript"
        assert (row["essays"], row["form_read"]) == (3, True)
        assert row["edited"] == []
        db.update(1, materials="Portfolio")
        db.set_form(1, ["Resume"], 1)
        assert (db.get(1)["materials"], db.get(1)["essays"]) == ("Portfolio", 1)

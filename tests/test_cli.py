import csv
import json
import os
import sys
import threading
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook

from job_pipeline import (
    agent_fill,
    boards,
    cli,
    edits,
    file_lock,
    link_check,
    llm,
    onboarding,
    router,
    ui,
)
from job_pipeline.comp import Pay
from job_pipeline.companies import load_sources, parse_checklist
from job_pipeline.company_book import CompanyBook
from job_pipeline.db import JobDB
from job_pipeline.match import Target
from job_pipeline.models import Company, Job
from job_pipeline.prefs import Prefs, load_prefs
from job_pipeline.scan import Result

HEADER = ["Position", "Company", "Link to Application", "How", "Deadline", "Materials",
          "Submitted", "Network?", "Interview", "Notes"]  # fmt: skip


@pytest.fixture
def scanner():
    """What the fake scanner returns per company, and the prefs each call received."""
    return SimpleNamespace(
        matches={
            "Acme": [Job("Acme", "ML Engineer", "https://acme/1", category="ML Engineer")],
            "Zeta": [Job("Zeta", "Forward Deployed Engineer", "https://zeta/1", category="FDE")],
        },
        filtered={},
        prefs=[],
        targets=[],
        books=[],
    )


@pytest.fixture
def project(tmp_path, monkeypatch, scanner):
    """A checklist with two companies, their sources, and a fake scanner."""
    (tmp_path / "companies.md").write_text("## AI\n- [ ] Acme\n- [ ] Zeta\n", encoding="utf-8")
    (tmp_path / "sources.yaml").write_text(
        "Acme:\n  source: greenhouse\n  board: acme\nZeta:\n  source: greenhouse\n  board: zeta\n",
        encoding="utf-8",
    )

    def fake_scan(
        company: Company, backend, prefs=None, target=None, culture_book=None, background=""
    ):
        scanner.prefs.append(prefs)
        scanner.targets.append(target)
        scanner.books.append(culture_book)
        return Result(
            company,
            fetched=10,
            matches=scanner.matches[company.name],
            filtered=scanner.filtered.get(company.name, []),
        )

    monkeypatch.setattr(cli, "scan_company", fake_scan)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.delenv("JOB_PIPELINE_DB", raising=False)
    return tmp_path


def run(project, *argv):
    return cli.main(
        [
            argv[0],
            "--companies",
            str(project / "companies.md"),
            "--sources",
            str(project / "sources.yaml"),
            "--llm",
            "none",
            *argv[1:],
        ]
    )


def test_scan_writes_to_db_and_reruns_add_nothing(project):
    db_path = project / "data" / "jobs.db"
    assert run(project, "scan", "--db", str(db_path)) == 0
    with JobDB(db_path) as db:
        assert [r["title"] for r in db.list()] == ["Forward Deployed Engineer", "ML Engineer"]
        assert {r["scan_date"] for r in db.list()} == {date.today().isoformat()}
    assert "- [x] Acme" in (project / "companies.md").read_text(encoding="utf-8")
    assert list((project / "runs" / date.today().isoformat() / "backup").glob("jobs-*.db"))

    assert run(project, "scan", "--db", str(db_path), "--rescan") == 0
    with JobDB(db_path) as db:
        assert len(db.list()) == 2


def test_a_scan_that_cant_tick_the_checklist_warns_and_goes_on(project, monkeypatch, capsys):
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    db_path = project / "jobs.db"
    with file_lock.locked(project / "companies.md"):
        assert run(project, "scan", "--db", str(db_path)) == 0
    with JobDB(db_path) as db:
        assert {r["company"] for r in db.list()} == {"Acme", "Zeta"}
    out = capsys.readouterr().out
    assert "warning: can't tick Acme" in out and "warning: can't tick Zeta" in out
    assert "- [ ] Acme" in (project / "companies.md").read_text(encoding="utf-8")


def test_scan_db_path_from_env_then_default(project, monkeypatch):
    monkeypatch.setenv("JOB_PIPELINE_DB", str(project / "env.db"))
    assert run(project, "scan", "--only", "Acme") == 0
    assert (project / "env.db").exists()

    monkeypatch.delenv("JOB_PIPELINE_DB")
    assert run(project, "scan", "--only", "Zeta") == 0
    assert (project / "jobs.db").exists()


def test_scan_dry_run_touches_nothing(project, capsys):
    assert run(project, "scan", "--dry-run") == 0
    assert not (project / "jobs.db").exists()
    assert "- [ ] Acme" in (project / "companies.md").read_text(encoding="utf-8")
    assert "Forward Deployed Engineer" in capsys.readouterr().out


def make_db(tmp_path):
    path = tmp_path / "jobs.db"
    with JobDB(path) as db:
        db.add(
            [
                Job("Acme", "ML Engineer", "https://acme/1", category="ML Engineer"),
                Job("Zeta", "Forward Deployed Engineer", "https://zeta/1", category="FDE"),
            ],
            "2026-11-14",
        )
    return path


def test_list_update_export_commands_via_main(tmp_path, capsys):
    path = make_db(tmp_path)
    assert cli.main(["list", "--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert out.index("Forward Deployed Engineer") < out.index("ML Engineer")

    with JobDB(path) as db:
        ml = next(r for r in db.list() if r["company"] == "Acme")
    argv = ["update", str(ml["id"]), "--db", str(path), "--status", "applied"]
    assert cli.main([*argv, "--submitted", "2026-11-20", "--network", "No"]) == 0
    with JobDB(path) as db:
        row = next(r for r in db.list() if r["id"] == ml["id"])
    assert (row["status"], row["submitted"], row["network"]) == ("applied", "2026-11-20", "No")

    capsys.readouterr()
    assert cli.main(["list", "--db", str(path), "--status", "applied"]) == 0
    out = capsys.readouterr().out
    assert "ML Engineer" in out and "Forward Deployed Engineer" not in out

    assert cli.main(["update", "999", "--db", str(path), "--status", "offer"]) == 1
    assert "No job with id 999" in capsys.readouterr().out
    assert cli.main(["update", str(ml["id"]), "--db", str(path), "--status", "ghosted"]) == 0
    assert cli.main(["update", str(ml["id"]), "--db", str(path)]) == 2  # nothing to change

    out_xlsx = tmp_path / "export" / "log.xlsx"
    assert cli.main(["export", str(out_xlsx), "--db", str(path), "--category", "FDE"]) == 0
    ws = load_workbook(out_xlsx).active
    assert ws.max_row == 2 and ws.cell(2, 2).value == "Forward Deployed Engineer"


def test_read_commands_refuse_a_missing_database(tmp_path, capsys):
    typo = tmp_path / "typo" / "jobs.db"
    assert cli.main(["list", "--db", str(typo)]) == 2
    assert cli.main(["export", str(tmp_path / "x.csv"), "--db", str(typo)]) == 2
    assert cli.main(["update", "1", "--db", str(typo), "--status", "applied"]) == 2
    assert "No job database" in capsys.readouterr().out
    assert not (tmp_path / "typo").exists()


def test_import_of_a_missing_workbook_creates_no_database(tmp_path):
    db_path = tmp_path / "jobs.db"
    assert cli.main(["import-xlsx", str(tmp_path / "nope.xlsx"), "--db", str(db_path)]) == 2
    assert not db_path.exists()


def test_update_backs_up_the_database_first(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    path = make_db(tmp_path)
    assert cli.main(["update", "1", "--db", str(path), "--status", "applied"]) == 0
    backups = list((tmp_path / "runs" / date.today().isoformat() / "backup").glob("jobs-*.db"))
    assert len(backups) == 1
    with JobDB(backups[0]) as b:
        assert {r["status"] for r in b.list()} == {"new"}


def update(path, job_id, *argv):
    return cli.main(["update", str(job_id), "--db", str(path), *argv])


def test_update_to_applied_sets_submitted_to_today(tmp_path, capsys):
    path = make_db(tmp_path)
    assert update(path, 1, "--status", "applied") == 0
    with JobDB(path) as db:
        row = db.get(1)
    assert (row["status"], row["submitted"]) == ("applied", date.today().isoformat())
    assert f"submitted {date.today().isoformat()}" in capsys.readouterr().out


def test_update_to_applied_keeps_a_given_or_recorded_submitted_date(tmp_path):
    path = make_db(tmp_path)
    assert update(path, 1, "--status", "applied", "--submitted", "2026-11-02") == 0
    assert update(path, 1, "--status", "applied") == 0  # already has a date: kept
    assert update(path, 2, "--status", "applied", "--submitted", "") == 0  # '' clears
    assert update(path, 1, "--status", "interviewing") == 0
    with JobDB(path) as db:
        assert (db.get(1)["status"], db.get(1)["submitted"]) == ("interviewing", "2026-11-02")
        assert (db.get(2)["status"], db.get(2)["submitted"]) == ("applied", None)


def test_update_to_other_statuses_leaves_submitted_empty(tmp_path):
    path = make_db(tmp_path)
    for status in ("ready", "interviewing", "rejected"):
        assert update(path, 1, "--status", status) == 0
    assert update(path, 2, "--notes", "later") == 0
    with JobDB(path) as db:
        assert [db.get(i)["submitted"] for i in (1, 2)] == [None, None]


def test_update_refuses_a_job_board_link_and_saves_nothing(tmp_path, capsys):
    path = make_db(tmp_path)
    with JobDB(path) as db:
        before = db.get(1)
    assert update(path, 1, "--notes", "x", "--url", "https://www.linkedin.com/jobs/view/123") == 2
    assert "aggregator URL is not allowed" in capsys.readouterr().out
    with JobDB(path) as db:
        assert db.get(1) == before


def test_find_root_walks_up_to_the_project(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "job-pipeline"\n', encoding="utf-8")
    deep = tmp_path / "src" / "job_pipeline"
    deep.mkdir(parents=True)
    assert cli.find_root(deep) == tmp_path
    elsewhere = tmp_path.parent / f"{tmp_path.name}-other"
    elsewhere.mkdir()
    assert cli.find_root(elsewhere) == elsewhere


def test_sources_and_companies_come_from_env_relative_to_the_project(project, monkeypatch):
    data = project / "data"
    data.mkdir()
    (data / "companies.md").write_text("## AI\n- [x] Acme\n- [ ] Zeta\n", encoding="utf-8")
    (data / "sources.yaml").write_text(
        "Acme:\n  source: none\nZeta:\n  source: greenhouse\n  board: zeta\n", encoding="utf-8"
    )
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(data / "companies.md"))  # absolute
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", "data/sources.yaml")  # relative to the project
    sub = project / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    assert cli.main(["scan", "--llm", "none", "--db", str(project / "jobs.db")]) == 0
    with JobDB(project / "jobs.db") as db:
        assert [r["title"] for r in db.list()] == ["Forward Deployed Engineer"]
    assert "- [x] Zeta" in (data / "companies.md").read_text(encoding="utf-8")
    assert "- [ ] Acme" in (project / "companies.md").read_text(encoding="utf-8")


def test_a_missing_env_copy_is_seeded_from_the_project_files(project, monkeypatch):
    volume = project / "volume"
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(volume / "companies.md"))
    assert cli.main(["check"]) == 0
    for name in ("sources.yaml", "companies.md"):
        assert (volume / name).read_bytes() == (project / name).read_bytes()


def test_an_existing_env_copy_is_never_overwritten(project, monkeypatch):
    volume = project / "volume"
    volume.mkdir()
    kept = "Acme:\n  source: greenhouse\n  board: acme\n# Found in Setup\nZeta:\n  source: none\n"
    (volume / "sources.yaml").write_text(kept, encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(volume / "companies.md"))
    assert cli.main(["check"]) == 0
    assert (volume / "sources.yaml").read_text(encoding="utf-8") == kept
    assert (volume / "companies.md").exists()


def test_new_project_entries_are_merged_into_an_existing_env_copy(project, monkeypatch, capsys):
    volume = project / "volume"
    volume.mkdir()
    kept = (
        "# My notes\nAcme:\n  source: greenhouse\n  board: acme\n\n"
        "# Found in Setup\nOrbit:\n  source: none\n"
    )
    (volume / "sources.yaml").write_text(kept, encoding="utf-8")
    (volume / "companies.md").write_text("## AI\n- [x] Acme\n\n## Added in Setup\n- [ ] Orbit\n",
                                         encoding="utf-8")  # fmt: skip
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(volume / "companies.md"))
    assert cli.main(["check"]) == 0
    assert (volume / "sources.yaml").read_text(encoding="utf-8") == (
        kept + "\nZeta:\n  source: greenhouse\n  board: zeta\n"
    )
    assert (volume / "companies.md").read_text(encoding="utf-8") == (
        "## AI\n- [x] Acme\n- [ ] Zeta\n\n## Added in Setup\n- [ ] Orbit\n"
    )
    out = capsys.readouterr().out
    assert "Added or updated Zeta in" in out and str(volume / "sources.yaml") in out
    assert str(volume / "companies.md") in out


@pytest.mark.parametrize("during", ["first read", "locked read"])
@pytest.mark.parametrize("name", ["sources.yaml", "companies.md"])
def test_a_board_saved_during_the_start_up_merge_is_kept(project, monkeypatch, during, name):
    """The ui server saves a board Setup found just after the merge read the file: before it
    has the lock (it reads again) or after (the save waits for it)."""
    volume = project / "volume"
    volume.mkdir()
    sources, companies = volume / "sources.yaml", volume / "companies.md"
    sources.write_text("Acme:\n  source: greenhouse\n  board: acme\n", encoding="utf-8")
    companies.write_text("## AI\n- [ ] Acme\n", encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(sources))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(companies))
    finder = boards.Finder(sources, companies, None)
    entry = {"source": "greenhouse", "board": "orbit"}
    save = threading.Thread(target=finder._save, args=("Orbit", entry, ""))
    seam = "merge_sources" if name == "sources.yaml" else "merge_checklist"
    real, reads = getattr(cli, seam), []

    def merge(text, repo):  # the file has just been read
        reads.append(text)
        if len(reads) == 1 and during == "first read":
            save.start()
            save.join(10)
            assert not save.is_alive()
        elif len(reads) == 2 and during == "locked read":
            save.start()
            save.join(0.3)
            assert save.is_alive()  # waiting for the lock
        return real(text, repo)

    monkeypatch.setattr(cli, seam, merge)
    assert cli.main(["check"]) == 0
    save.join(10)
    assert not save.is_alive() and len(reads) == 2
    assert load_sources(sources) == {
        "Acme": {"source": "greenhouse", "board": "acme"},
        "Orbit": entry,  # found by Setup
        "Zeta": {"source": "greenhouse", "board": "zeta"},  # merged from the project's copy
    }
    assert {c.name for c in parse_checklist(companies.read_text(encoding="utf-8"))} == {
        "Acme", "Orbit", "Zeta"}  # fmt: skip


def test_a_start_up_merge_with_nothing_to_add_takes_no_lock(project, monkeypatch):
    volume = project / "volume"
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(volume / "companies.md"))
    for _ in range(2):  # seeded, then merged
        assert cli.main(["check"]) == 0
    assert sorted(p.name for p in volume.iterdir()) == ["companies.md", "sources.yaml"]


def test_a_start_up_merge_that_cant_get_the_lock_warns_and_goes_on(project, monkeypatch, capsys):
    volume = project / "volume"
    volume.mkdir()
    kept = "Acme:\n  source: greenhouse\n  board: acme\n"
    (volume / "sources.yaml").write_text(kept, encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(volume / "companies.md"))
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    with file_lock.locked(volume / "sources.yaml"):
        assert cli.main(["check"]) == 1  # the command ran: Zeta has no entry in the copy yet
    assert (volume / "sources.yaml").read_text(encoding="utf-8") == kept
    assert "another job-pipeline process is still changing sources.yaml" in capsys.readouterr().out


def test_a_mapping_that_differs_keeps_the_env_copy_and_names_it(project, monkeypatch, capsys):
    volume = project / "volume"
    volume.mkdir()
    kept = "Acme:\n  source: lever\n  company: acme\nZeta:\n  source: greenhouse\n  board: zeta\n"
    (volume / "sources.yaml").write_text(kept, encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(volume / "companies.md"))
    assert cli.main(["check"]) == 0
    assert (volume / "sources.yaml").read_text(encoding="utf-8") == kept
    out = capsys.readouterr().out
    assert "Acme" in out and "kept" in out.lower() and "Zeta" not in out


def test_an_unreadable_env_copy_is_left_as_it_is(project, monkeypatch, capsys):
    volume = project / "volume"
    volume.mkdir()
    (volume / "sources.yaml").write_text("- not a mapping\n", encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    monkeypatch.setenv("JOB_PIPELINE_COMPANIES", str(volume / "companies.md"))
    cli.main(["check"])
    assert (volume / "sources.yaml").read_text(encoding="utf-8") == "- not a mapping\n"
    assert "warning: can't merge" in capsys.readouterr().out


def test_nothing_is_seeded_without_a_project_copy(project, monkeypatch, capsys):
    (project / "sources.yaml").unlink()
    volume = project / "volume"
    monkeypatch.setenv("JOB_PIPELINE_SOURCES", str(volume / "sources.yaml"))
    assert cli.main(["check"]) == 2
    assert not (volume / "sources.yaml").exists()
    assert "sources.yaml" in capsys.readouterr().out


def test_without_env_nothing_is_seeded(project, monkeypatch):
    monkeypatch.chdir(project)
    assert cli.main(["check"]) == 0
    assert sorted(p.name for p in project.iterdir()) == ["companies.md", "sources.yaml"]


def test_docker_keeps_sources_and_companies_on_the_data_volume():
    repo = Path(__file__).resolve().parent.parent
    compose = (repo / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (repo / "Dockerfile").read_text(encoding="utf-8")
    for text in (compose, dockerfile):
        assert "JOB_PIPELINE_SOURCES" in text and "/data/sources.yaml" in text
        assert "JOB_PIPELINE_COMPANIES" in text and "/data/companies.md" in text
    assert "COPY sources.yaml companies.md ./" in dockerfile  # the seed copies


def test_default_and_relative_env_db_live_in_the_project_root(project, monkeypatch):
    sub = project / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.setenv("JOB_PIPELINE_DB", "data/env.db")
    assert run(project, "scan", "--only", "Acme") == 0
    assert (project / "data" / "env.db").exists()
    monkeypatch.delenv("JOB_PIPELINE_DB")
    assert run(project, "scan", "--only", "Zeta") == 0
    assert (project / "jobs.db").exists() and not (sub / "jobs.db").exists()


def test_scan_reports_a_locked_database_and_keeps_going(project, monkeypatch, capsys):
    import sqlite3

    db_path = project / "jobs.db"
    JobDB(db_path).close()
    monkeypatch.setattr(cli, "DB_TIMEOUT", 0.1)
    other = sqlite3.connect(db_path)
    other.execute("BEGIN IMMEDIATE")
    try:
        assert run(project, "scan", "--db", str(db_path)) == 1
    finally:
        other.close()
    out = capsys.readouterr().out
    assert out.count("locked") >= 1 and "Done: 2 companies" in out
    assert "- [ ] Acme" in (project / "companies.md").read_text(encoding="utf-8")


def test_import_xlsx_command(tmp_path, capsys):
    wb = Workbook()
    wb.active.append(HEADER)
    wb.active.append(["Existing role", "MITRE", "https://example.com/old"])
    xlsx = tmp_path / "log.xlsx"
    wb.save(xlsx)
    db_path = tmp_path / "jobs.db"

    assert cli.main(["import-xlsx", str(xlsx), "--db", str(db_path)]) == 0
    assert "1 rows read, 1 added" in capsys.readouterr().out
    assert xlsx.exists()
    assert cli.main(["import-xlsx", str(xlsx), "--db", str(db_path), "--delete"]) == 0
    assert not xlsx.exists()
    with JobDB(db_path) as db:
        assert [r["title"] for r in db.list()] == ["Existing role"]
    assert cli.main(["import-xlsx", str(xlsx), "--db", str(db_path)]) == 2  # gone now


def test_import_xlsx_says_what_it_left_out_and_how_to_restore_it(tmp_path, capsys):
    wb = Workbook()
    wb.active.append(HEADER)
    wb.active.append(["ML Enginer", "Acme", "https://acme.example/1"])
    wb.active.append(["Data Scientist", "Acme", "https://acme.example/2"])
    xlsx, db = tmp_path / "log.xlsx", ["--db", str(tmp_path / "jobs.db")]
    wb.save(xlsx)
    assert cli.main(["import-xlsx", str(xlsx), *db]) == 0
    assert "left out" not in capsys.readouterr().out
    with JobDB(tmp_path / "jobs.db") as jobs:
        jobs.update(1, title="ML Engineer")
        jobs.remove(2, "2026-11-20")

    assert cli.main(["import-xlsx", str(xlsx), *db]) == 0
    out = capsys.readouterr().out
    assert "2 rows read, 0 added, 0 existing jobs updated" in out
    assert "1 left out because you removed those jobs (`job-pipeline restore 2` puts" in out
    assert "'ML Enginer' at Acme was taken to be #1 'ML Engineer' at Acme" in out
    assert cli.main(["restore", "2", *db]) == 0
    with JobDB(tmp_path / "jobs.db") as jobs:
        assert {r["title"] for r in jobs.list()} == {"ML Engineer", "Data Scientist"}

    assert "`job-pipeline update 1 --unmark title` and import again" in out
    assert cli.main(["update", "1", "--unmark", "title", *db]) == 0
    assert cli.main(["import-xlsx", str(xlsx), *db]) == 0
    assert "1 added" in capsys.readouterr().out


def test_scan_looks_for_a_setup_surveys_titles_and_level(project, scanner):
    survey = project / "profile" / "onboarding"
    store = onboarding.Onboarding(survey)
    store.answer("titles", ["Financial Analyst"])
    store.answer("experience", "mid")
    assert run(project, "scan", "--dry-run", "--survey", str(survey)) == 0
    assert scanner.targets == [Target(("Financial Analyst",), "mid")] * 2
    scanner.targets.clear()
    assert run(project, "scan", "--dry-run") == 0
    assert scanner.targets == [None, None]  # no survey: the AI/ML roles


def test_scan_also_looks_for_the_drafted_variants_of_the_surveys_titles(project, scanner):
    survey = project / "profile" / "onboarding"
    store = onboarding.Onboarding(survey)
    store.answer("titles", ["Machine Learning Engineer"])
    store.save_title_variants({"Machine Learning Engineer": ["ML Engineer"]})
    assert run(project, "scan", "--dry-run", "--survey", str(survey)) == 0
    want = Target(
        ("Machine Learning Engineer",), "", (("Machine Learning Engineer", ("ML Engineer",)),)
    )
    assert scanner.targets == [want] * 2


def test_survey_scan_summary_names_the_surveys_first_title_not_fde(project, scanner, capsys):
    scanner.matches["Acme"] = [
        Job("Acme", "Financial Analyst", "https://acme/1", category="Financial Analyst"),
        Job("Acme", "Budget Analyst", "https://acme/2", category="Budget Analyst"),
    ]
    scanner.matches["Zeta"] = []
    survey = project / "profile" / "onboarding"
    store = onboarding.Onboarding(survey)
    store.answer("titles", ["Financial Analyst", "Budget Analyst"])
    assert run(project, "scan", "--dry-run", "--survey", str(survey)) == 0
    out = capsys.readouterr().out
    assert "2 matches (1 Financial Analyst)" in out
    assert "\nFinancial Analyst roles:\n  Acme: Financial Analyst" in out
    assert "FDE" not in out and "Forward-deployed roles" not in out
    # the scan ranks by the survey's titles, in its order
    assert {p.titles for p in scanner.prefs} == {("Financial Analyst", "Budget Analyst")}


def test_scan_summary_without_a_survey_still_names_fde(project, capsys):
    assert run(project, "scan", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "1 matches (1 FDE)" in out and "\nForward-deployed roles:\n  Zeta:" in out


def test_a_survey_with_no_titles_yet_scans_for_the_ai_ml_roles(project, scanner, capsys):
    assert run(project, "scan", "--dry-run", "--survey", str(project / "not-answered")) == 0
    assert "No job titles in the setup survey" in capsys.readouterr().out
    assert scanner.targets == [None, None]


def test_scan_refuses_survey_answers_it_cannot_read(project, scanner, capsys):
    survey = project / "survey"
    survey.mkdir()
    (survey / "answers.json").write_text("{not json", encoding="utf-8")
    assert run(project, "scan", "--dry-run", "--survey", str(survey)) == 2
    assert "can't be read" in capsys.readouterr().out
    assert scanner.targets == []


def survey_picks(project, *companies):
    """A setup survey that kept these (name, selected) companies; returns its folder."""
    survey = project / "profile" / "onboarding"
    picks = [{"name": name, "selected": selected} for name, selected in companies]
    onboarding.Onboarding(survey).answer("companies", picks)
    return survey


def test_scan_survey_companies_scans_the_surveys_picks_not_the_checklist(project, capsys):
    survey = survey_picks(project, ("zeta", True), ("Acme", False), ("Globex", True))
    db_path = project / "pat.db"
    args = ("scan", "--db", str(db_path), "--survey", str(survey), "--survey-companies")
    assert run(project, *args) == 0
    with JobDB(db_path) as db:  # Zeta under its sources.yaml name; Acme wasn't kept
        assert [(r["company"], r["title"]) for r in db.list()] == [
            ("Zeta", "Forward Deployed Engineer")
        ]
    out = capsys.readouterr().out
    assert "No sources.yaml entry (skipped): Globex" in out
    assert "Scanning 1 companies" in out
    checklist = (project / "companies.md").read_text(encoding="utf-8")
    assert "- [ ] Acme\n- [ ] Zeta" in checklist  # the shared checklist is never ticked


def test_a_survey_scan_keeps_culture_scores_in_the_surveys_company_book(project, scanner):
    survey = survey_picks(project, ("Acme", True), ("Zeta", True))
    args = ("scan", "--db", str(project / "pat.db"), "--survey", str(survey), "--survey-companies")
    assert run(project, *args) == 0
    assert {book.path for book in scanner.books} == {survey / "companies.json"}


def test_a_scan_without_a_survey_keeps_culture_scores_in_the_runs_folder(project, scanner):
    assert run(project, "scan", "--db", str(project / "jobs.db"), "--dry-run") == 0
    assert {book.path for book in scanner.books} == {project / "runs" / "companies.json"}


def test_scan_survey_companies_keeps_scanning_after_one_fails(project, scanner, monkeypatch):
    survey = survey_picks(project, ("Acme", True), ("Zeta", True))
    fake = cli.scan_company

    def acme_down(company, backend, prefs=None, target=None, culture_book=None, background=""):
        if company.name == "Acme":
            return Result(company, error="board is down")
        return fake(company, backend, prefs, target)

    monkeypatch.setattr(cli, "scan_company", acme_down)
    db_path = project / "pat.db"
    args = ("scan", "--db", str(db_path), "--survey", str(survey), "--survey-companies")
    assert run(project, *args) == 1  # an error, but Zeta is still saved
    with JobDB(db_path) as db:
        assert [r["company"] for r in db.list()] == ["Zeta"]


def removed_mid_scan(monkeypatch, book, name):
    """Take name off the book's company list as soon as its scan has its matches."""
    fake = cli.scan_company

    def scan(company, *args, **kwargs):
        result = fake(company, *args, **kwargs)
        if company.name == name:
            assert result.matches and book.remove(name)
        return result

    monkeypatch.setattr(cli, "scan_company", scan)


def test_scan_survey_companies_saves_nothing_for_a_company_removed_meanwhile(
    project, monkeypatch, capsys
):
    survey = survey_picks(project, ("Acme", True), ("Zeta", True))
    removed_mid_scan(monkeypatch, CompanyBook(survey), "Zeta")
    db_path, summary = project / "pat.db", project / "scan.summary.json"
    args = ("scan", "--db", str(db_path), "--survey", str(survey),
            "--survey-companies", "--summary", str(summary))  # fmt: skip
    assert run(project, *args) == 0  # not an error
    with JobDB(db_path) as db:
        assert [r["company"] for r in db.list()] == ["Acme"]
    saved = json.loads(summary.read_text(encoding="utf-8"))
    assert [c["name"] for c in saved["companies"]] == ["Acme"]
    out = capsys.readouterr().out
    assert "Zeta: no longer on the list, nothing saved" in out
    assert "1 matches, 1 new jobs" in out and "https://zeta/1" not in out


def test_a_checklist_scan_saves_companies_that_are_not_on_the_surveys_list(project, monkeypatch):
    survey = survey_picks(project, ("Acme", True), ("Zeta", True))
    removed_mid_scan(monkeypatch, CompanyBook(survey), "Zeta")
    db_path = project / "pat.db"
    assert run(project, "scan", "--db", str(db_path), "--survey", str(survey)) == 0
    with JobDB(db_path) as db:
        assert {r["company"] for r in db.list()} == {"Acme", "Zeta"}


def test_a_survey_scan_that_cannot_check_the_list_saves_nothing_and_goes_on(project, monkeypatch):
    survey = survey_picks(project, ("Acme", True), ("Zeta", True))
    real = CompanyBook.saving

    def stuck_for_acme(self, name):
        if name == "Acme":
            raise TimeoutError("another job-pipeline process is still changing companies.json")
        return real(self, name)

    monkeypatch.setattr(CompanyBook, "saving", stuck_for_acme)
    db_path = project / "pat.db"
    args = ("scan", "--db", str(db_path), "--survey", str(survey), "--survey-companies")
    assert run(project, *args) == 1
    with JobDB(db_path) as db:
        assert [r["company"] for r in db.list()] == ["Zeta"]


def test_scan_summary_file_says_how_each_company_went(project, scanner, monkeypatch):
    with (project / "sources.yaml").open("a", encoding="utf-8") as f:
        f.write("Initech:\n  source: none\n")
    survey = survey_picks(project, ("Acme", True), ("Globex", True), ("zeta", True),
                          ("Initech", True))  # fmt: skip
    fake = cli.scan_company

    def acme_down(company, backend, prefs=None, target=None, culture_book=None, background=""):
        if company.name == "Acme":
            return Result(company, error=f"board is down; see {project / 'acme.log'}")
        return fake(company, backend, prefs, target)

    monkeypatch.setattr(cli, "scan_company", acme_down)
    summary = project / "logs" / "scan.summary.json"
    args = ("scan", "--db", str(project / "pat.db"), "--survey", str(survey),
            "--survey-companies", "--summary", str(summary))  # fmt: skip
    assert run(project, *args) == 1
    saved = json.loads(summary.read_text(encoding="utf-8"))
    assert (saved["scanned"], saved["skipped"], saved["failed"]) == (1, 2, 1)
    assert [(c["name"], c["state"], c["jobs"], c["message"]) for c in saved["companies"]] == [
        ("Acme", "failed", None, "board is down; see acme.log"),  # no server paths
        ("Globex", "skipped", None, "no job board on file yet"),
        ("Zeta", "done", 1, "1 job"),  # under its sources.yaml name
        ("Initech", "skipped", None, "no job board on file yet"),
    ]


def test_scan_summary_file_lists_the_jobs_left_out_for_their_link(project, scanner):
    scanner.filtered = {
        "Acme": [
            (Job("Acme", "AI Engineer", "https://acme/9"), link_check.UNREADABLE),
            (Job("Acme", "AI Engineer, Toronto", "https://acme/8"), "no location in US"),
            (Job("Acme", "Old Role", "https://acme/7"), link_check.CLOSED),
            (Job("Acme", "Old Role", "https://acme/7"), link_check.CLOSED),  # once
        ],
        "Zeta": [(Job("Zeta", "FDE, Defense", "https://zeta/7"), "active clearance required")],
    }
    summary = project / "scan.summary.json"
    for dry in ((), ("--dry-run",)):
        args = ("scan", "--db", str(project / "pat.db"), "--summary", str(summary), "--rescan")
        assert run(project, *args, *dry) == 0
        saved = {c["name"]: c for c in json.loads(summary.read_text(encoding="utf-8"))["companies"]}
        assert saved["Acme"]["left_out"] == [  # never the location or clearance drops
            {"title": "AI Engineer", "url": "https://acme/9", "reason": "link couldn't be checked"},
            {"title": "Old Role", "url": "https://acme/7", "reason": "posting has closed"},
        ]
        assert saved["Zeta"]["left_out"] == []


def test_scan_summary_counts_matches_it_could_not_save_as_failed(project, monkeypatch):
    survey = survey_picks(project, ("Acme", True), ("Zeta", True))
    real_add = JobDB.add

    def locked_for_acme(self, jobs, today):
        if jobs and jobs[0].company == "Acme":
            raise cli.DBError("database is locked")
        return real_add(self, jobs, today)

    monkeypatch.setattr(JobDB, "add", locked_for_acme)
    summary = project / "scan.summary.json"
    args = ("scan", "--db", str(project / "pat.db"), "--survey", str(survey),
            "--survey-companies", "--summary", str(summary), "--workers", "1")  # fmt: skip
    assert run(project, *args) == 1
    saved = json.loads(summary.read_text(encoding="utf-8"))
    assert {c["name"]: (c["state"], c["message"]) for c in saved["companies"]} == {
        "Acme": ("failed", "matches not saved: database is locked"),
        "Zeta": ("done", "1 job"),
    }


def test_scan_summary_when_no_company_has_a_board_yet(project, scanner):
    survey = survey_picks(project, ("Globex", True))
    summary = project / "scan.summary.json"
    args = ("scan", "--survey", str(survey), "--survey-companies", "--summary", str(summary))
    assert run(project, *args) == 0
    saved = json.loads(summary.read_text(encoding="utf-8"))
    assert (saved["scanned"], saved["skipped"], saved["failed"]) == (0, 1, 0)
    assert saved["companies"][0]["name"] == "Globex" and scanner.prefs == []


def test_scan_survey_companies_only_narrows_the_surveys_picks(project, scanner, capsys):
    survey = survey_picks(project, ("Acme", True), ("Zeta", True))
    args = ("scan", "--dry-run", "--survey", str(survey), "--survey-companies")
    assert run(project, *args, "--only", "Zeta") == 0
    assert len(scanner.prefs) == 1
    assert run(project, *args, "--only", "Vanguard") == 2
    assert "Not among the setup survey's companies: vanguard" in capsys.readouterr().out


def test_scan_survey_companies_before_any_are_picked_says_so(project, scanner, capsys):
    survey = project / "not-answered"
    assert run(project, "scan", "--survey", str(survey), "--survey-companies") == 2
    assert "No companies picked in the setup survey" in capsys.readouterr().out
    assert scanner.prefs == [] and not (project / "jobs.db").exists()


def test_scan_survey_companies_needs_a_survey(project, scanner, capsys):
    assert run(project, "scan", "--survey-companies") == 2
    assert "--survey-companies needs --survey" in capsys.readouterr().out
    assert scanner.prefs == []


def test_scan_for_an_account_can_scan_its_survey_companies(project, capsys):
    pat = make_account(project, "pat@example.com", [])
    onboarding.Onboarding(pat.onboarding).answer("companies", [{"name": "Acme", "selected": True}])
    assert run(project, "scan", "--account", "pat@example.com", "--survey-companies") == 0
    with JobDB(pat.db) as db:
        assert [r["company"] for r in db.list()] == ["Acme"]


# --- prefs: scan output, ranked list/export, build-commute ---

NEAR_HOME = "commute:\n  A:\n    - Portsmouth, NH\nrank: [location, fde]\n"


def write_prefs(tmp_path, text, name="my-prefs.yaml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_scan_loads_prefs_once_and_passes_them_to_every_company(project, scanner):
    assert run(project, "scan", "--dry-run") == 0
    assert scanner.prefs == [Prefs(), Prefs()]  # the empty file from conftest

    scanner.prefs.clear()
    path = write_prefs(project, NEAR_HOME)
    assert run(project, "scan", "--dry-run", "--prefs", str(path)) == 0
    assert [p.tier_names for p in scanner.prefs] == [("A",), ("A",)]


@pytest.mark.parametrize("command", ["scan", "list", "export"])
def test_a_bad_prefs_file_is_a_clean_exit_2(project, capsys, command):
    path = write_prefs(project, "rank: [location, bogus]\n")
    make_db(project)
    argv = {
        "scan": [
            "scan",
            "--companies",
            str(project / "companies.md"),
            "--sources",
            str(project / "sources.yaml"),
            "--dry-run",
        ],
        "list": ["list", "--db", str(project / "jobs.db")],
        "export": ["export", str(project / "out.csv"), "--db", str(project / "jobs.db")],
    }[command]
    assert cli.main([*argv, "--prefs", str(path)]) == 2
    out = capsys.readouterr().out
    assert out.startswith("error: ") and "bogus" in out
    assert not (project / "runs").exists() and not (project / "out.csv").exists()


def test_a_missing_prefs_file_named_in_the_environment_is_exit_2(project, monkeypatch, capsys):
    monkeypatch.setenv("JOB_PIPELINE_PREFS", str(project / "nope.yaml"))
    assert run(project, "scan", "--dry-run") == 2
    assert "nope.yaml not found" in capsys.readouterr().out


def test_dry_run_shows_tier_and_pay(project, scanner, capsys):
    scanner.matches["Acme"] = [
        Job(
            "Acme",
            "ML Engineer",
            "https://acme/1",
            category="ML Engineer",
            location="Portsmouth, NH",
            pay=Pay(150_000, 180_000),
        )
    ]
    path = write_prefs(project, NEAR_HOME)
    assert run(project, "scan", "--dry-run", "--prefs", str(path)) == 0
    out = capsys.readouterr().out
    assert (
        "[ML Engineer] ML Engineer — Portsmouth, NH (A) — $150K — "
        "effort 0 (Resume; no form) — https://acme/1"
    ) in out


def test_dry_run_shows_effort_with_the_forms_essays(project, scanner, capsys):
    scanner.matches["Acme"] = [
        Job("Acme", "ML Engineer", "https://acme/1", category="ML Engineer", source="ashby",
            materials=["Resume", "Cover Letter"], form_read=True, essays=2)
    ]  # fmt: skip
    assert run(project, "scan", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "effort 4 (Resume, Cover Letter; form: 2 essays) — https://acme/1" in out


def test_scan_summary_shows_filtered_counts_and_updated_ids(project, scanner, capsys):
    toronto = Job("Acme", "AI Engineer", "https://acme/9", location="Toronto, ON")
    scanner.filtered = {
        "Acme": [(toronto, "no location in US"), (Job("Acme", "X", "u2"), "no location in US")],
        "Zeta": [(Job("Zeta", "FDE, Defense", "https://zeta/7"), "active clearance required")],
    }
    db_path = project / "jobs.db"
    assert run(project, "scan", "--db", str(db_path)) == 0
    out = capsys.readouterr().out
    assert "✓ Acme: 10 postings, 0 candidates, 1 matches, 2 filtered" in out
    assert "Filtered out 3: 2 no location in US, 1 active clearance required" in out
    assert "existing jobs updated" not in out

    report = json.loads(
        (project / "runs" / date.today().isoformat() / "Acme.json").read_text(encoding="utf-8")
    )
    assert report["filtered"][0] == {
        "title": "AI Engineer",
        "location": "Toronto, ON",
        "extra_locations": [],
        "reason": "no location in US",
        "url": "https://acme/9",
    }
    assert report["matches"][0]["clearance"] == "" and "variants" in report["matches"][0]

    scanner.filtered = {}
    scanner.matches["Acme"][0].pay = Pay(150_000, 180_000)  # new on this scan
    with JobDB(db_path) as db:
        acme_id = next(r["id"] for r in db.list() if r["company"] == "Acme")
    assert run(project, "scan", "--db", str(db_path), "--rescan") == 0
    out = capsys.readouterr().out
    assert f"0 new jobs, 1 existing jobs updated (#{acme_id})" in out
    assert "Filtered out" not in out


def make_ranked_db(tmp_path):
    path = tmp_path / "ranked.db"
    with JobDB(path) as db:
        db.add(
            [
                Job("Zeta", "Forward Deployed Engineer", "https://zeta/1", category="FDE",
                    location="Austin, TX"),
                Job("Acme", "ML Engineer - Search Ranking", "https://acme/2",
                    category="ML Engineer", location="Boston, MA"),
                Job("Acme", "ML Engineer", "https://acme/1", category="ML Engineer",
                    location="Portsmouth, NH", pay=Pay(150_000, 180_000)),
                Job("Acme", "ML Engineer, Search Ranking Team", "https://acme/3",
                    category="ML Engineer", location="Denver, CO"),
            ],
            "2026-11-14",
        )  # fmt: skip
        ids = {r["url"]: r["id"] for r in db.list()}
    return path, ids


def listed(out):
    return [line for line in out.splitlines() if "https://" in line]


def test_list_reorders_after_a_prefs_change_without_rescanning(tmp_path, capsys):
    path, ids = make_ranked_db(tmp_path)
    assert cli.main(["list", "--db", str(path)]) == 0
    lines = listed(capsys.readouterr().out)
    assert "Forward Deployed Engineer" in lines[0]

    prefs = write_prefs(tmp_path, NEAR_HOME)
    assert cli.main(["list", "--db", str(path), "--prefs", str(prefs)]) == 0
    lines = listed(capsys.readouterr().out)
    top = lines[0]
    assert top.split()[0] == str(ids["https://acme/1"])
    assert "[ML Engineer] ML Engineer — Acme — Portsmouth, NH (A) — $150K — https://acme/1" in top
    marked = next(line for line in lines if "https://acme/3" in line)
    assert marked.endswith(f"· similar to #{ids['https://acme/2']}")


def test_list_max_per_company_keeps_the_best_and_respects_status(tmp_path, capsys):
    path, ids = make_ranked_db(tmp_path)
    prefs = write_prefs(tmp_path, NEAR_HOME)
    base = ["list", "--db", str(path), "--prefs", str(prefs), "--max-per-company", "1"]
    assert cli.main(base) == 0
    lines = listed(capsys.readouterr().out)
    assert [line.split("— ")[-1] for line in lines] == ["https://acme/1", "https://zeta/1"]

    with JobDB(path) as db:
        db.update(ids["https://acme/1"], status="applied")
    assert cli.main([*base, "--status", "new"]) == 0
    lines = listed(capsys.readouterr().out)
    assert [line.split()[0] for line in lines] == [
        str(ids["https://zeta/1"]),
        str(ids["https://acme/2"]),
    ]


def test_list_shows_a_jobs_packet_after_its_other_marks(tmp_path, capsys):
    path = make_db(tmp_path)
    with JobDB(path) as db:
        assert db.mark_ready(1, "0001-acme-ml-engineer")
    assert cli.main(["list", "--db", str(path), "--status", "ready"]) == 0
    (line,) = listed(capsys.readouterr().out)
    assert line.split()[:2] == ["1", "ready"]
    assert line.endswith("https://acme/1 · packet 0001-acme-ml-engineer")

    assert update(path, 1, "--status", "applied", "--submitted", "2026-11-20") == 0
    capsys.readouterr()
    assert cli.main(["list", "--db", str(path)]) == 0
    acme, zeta = sorted(listed(capsys.readouterr().out), key=lambda s: "zeta" in s)
    assert acme.endswith(" · submitted 2026-11-20 · packet 0001-acme-ml-engineer")
    assert "packet" not in zeta


def test_export_follows_rank_order_with_the_new_columns(tmp_path):
    path, _ = make_ranked_db(tmp_path)
    prefs = write_prefs(tmp_path, NEAR_HOME)
    out = tmp_path / "out.csv"
    argv = ["export", str(out), "--db", str(path), "--prefs", str(prefs)]
    assert cli.main([*argv, "--max-per-company", "2"]) == 0
    with open(out, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["Link to Application"] for r in rows] == [
        "https://acme/1",  # tier A
        "https://zeta/1",  # elsewhere, FDE
        "https://acme/2",  # elsewhere; acme/3 is past --max-per-company
    ]
    top = rows[0]
    assert (top["Where"], top["Pay"], top["Effort"]) == ("Portsmouth, NH (A)", "$150K", "0")
    assert {"Workplace", "Clearance", "Variants"} <= set(top)

    assert cli.main(["export", str(tmp_path / "out.xlsx"), "--db", str(path)]) == 0
    ws = load_workbook(tmp_path / "out.xlsx").active
    assert ws.cell(2, 2).value == "Forward Deployed Engineer"  # no prefs: FDE first


def test_list_and_export_support_rank_and_yours_order(tmp_path, capsys):
    path, ids = make_ranked_db(tmp_path)
    prefs = write_prefs(tmp_path, NEAR_HOME)
    # Rank order with NEAR_HOME: acme/1, zeta/1, acme/2, acme/3
    expected_rank = [
        ids["https://acme/1"],
        ids["https://zeta/1"],
        ids["https://acme/2"],
        ids["https://acme/3"],
    ]
    base = ["--db", str(path), "--prefs", str(prefs)]
    capsys.readouterr()

    # Without a dragged order, --order yours matches rank order.
    assert cli.main(["list", *base, "--order", "yours"]) == 0
    assert [int(line.split()[0]) for line in listed(capsys.readouterr().out)] == expected_rank

    with JobDB(path) as db:
        # Place acme/2 first, acme/1 second; leave zeta/1 and acme/3 unplaced so acme/3 prints
        # ahead of acme/2 while still showing "similar to" the better-ranked acme/2.
        db.set_order([ids["https://acme/2"], ids["https://acme/1"]])

    assert cli.main(["list", *base]) == 0
    default_lines = listed(capsys.readouterr().out)
    assert [int(line.split()[0]) for line in default_lines] == expected_rank

    assert cli.main(["list", *base, "--order", "rank"]) == 0
    assert listed(capsys.readouterr().out) == default_lines

    assert cli.main(["list", *base, "--order", "yours"]) == 0
    yours_lines = listed(capsys.readouterr().out)
    expected_yours = [
        ids["https://zeta/1"],  # unplaced, best rank
        ids["https://acme/3"],  # unplaced, next rank
        ids["https://acme/2"],  # position 1
        ids["https://acme/1"],  # position 2
    ]
    assert [int(line.split()[0]) for line in yours_lines] == expected_yours
    acme3_line = next(line for line in yours_lines if "https://acme/3" in line)
    assert acme3_line.endswith(f"· similar to #{ids['https://acme/2']}")

    out_rank = tmp_path / "rank.csv"
    assert cli.main(["export", str(out_rank), *base]) == 0
    with open(out_rank, encoding="utf-8-sig", newline="") as f:
        rank_urls = [r["Link to Application"] for r in csv.DictReader(f)]
    by_id = {v: k for k, v in ids.items()}
    assert rank_urls == [by_id[i] for i in expected_rank]

    out_yours = tmp_path / "yours.csv"
    assert cli.main(["export", str(out_yours), *base, "--order", "yours"]) == 0
    with open(out_yours, encoding="utf-8-sig", newline="") as f:
        yours_urls = [r["Link to Application"] for r in csv.DictReader(f)]
    assert yours_urls == [by_id[i] for i in expected_yours]


TIERS = '{"A": ["Arden, ME", "Ashford, ME"], "B": ["Portsmouth, NH"], "C": []}'


def fake_llm(monkeypatch, reply):
    calls = []

    def chain_run(self, prompt, web=False, task=None):
        calls.append(web)
        return reply

    monkeypatch.setattr(llm.Chain, "run", chain_run)
    monkeypatch.setattr(router.Router, "run", chain_run)
    return calls


def build(path, *extra):
    return cli.main(["prefs", "build-commute", "--home", "Arden, ME", "--prefs", str(path), *extra])


def test_build_commute_writes_the_tiers(tmp_path, monkeypatch, capsys):
    calls = fake_llm(monkeypatch, TIERS)
    path = tmp_path / "prefs.yaml"
    assert build(path) == 0
    assert calls == [True]  # browsed the web
    prefs = load_prefs(path)
    assert prefs.home == "Arden, ME"
    assert prefs.commute == (
        ("A", ("Arden, ME", "Ashford, ME")),
        ("B", ("Portsmouth, NH",)),
        ("C", ()),
    )
    out = capsys.readouterr().out
    assert "A: 2, B: 1, C: 0" in out and str(path) in out


def test_build_commute_refuses_an_existing_table_without_force(tmp_path, monkeypatch, capsys):
    calls = fake_llm(monkeypatch, TIERS)
    text = (
        "# mine\nrank: [location, fde]\ncommute:\n  A:\n    - Dover, NH\n"
        "filters:\n  active_clearance: true\n"
    )
    path = write_prefs(tmp_path, text, "prefs.yaml")
    assert build(path) == 2
    assert "--force" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == text
    assert calls == []  # refused before asking the LLM

    assert build(path, "--force") == 0
    prefs = load_prefs(path)
    assert prefs.rank == ("location", "fde") and prefs.drop_active_clearance
    assert prefs.tier_of("Ashford, ME") == "A" and prefs.tier_of("Dover, NH") is None
    assert "# mine" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "reply", ['{"A": ["Arden"]}', '{"A": ["Arden, Maine"], "B": [], "C": []}', "no json"]
)
def test_build_commute_with_invalid_llm_output_writes_nothing(tmp_path, monkeypatch, capsys, reply):
    fake_llm(monkeypatch, reply)
    path = tmp_path / "prefs.yaml"
    assert build(path) == 2
    assert capsys.readouterr().out.startswith("error: ")
    assert not path.exists()


@pytest.mark.parametrize("chain", ["gemini", "none"])
def test_build_commute_needs_a_web_browsing_llm(tmp_path, capsys, chain):
    path = tmp_path / "prefs.yaml"
    assert build(path, "--llm", chain) == 2
    out = capsys.readouterr().out
    assert out.startswith("error: ") and "copilot or claude" in out
    assert not path.exists()


SURVEY_BASICS = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston",
                 "state": "MA"}  # fmt: skip


def survey_in(folder):
    from job_pipeline.onboarding import Onboarding

    store = Onboarding(folder)
    store.answer("personal", SURVEY_BASICS)
    store.answer("links", {"github": "https://github.com/ada"})
    store.answer("priorities", ["pay", "location", "benefits", "growth", "balance", "mission",
                                "stability", "culture", "size", "fit"])  # fmt: skip
    return store


def from_survey(tmp_path, *extra):
    return cli.main(["prefs", "from-survey", "--survey", str(tmp_path / "onboarding"),
                     "--prefs", str(tmp_path / "prefs.yaml"),
                     "--applicant", str(tmp_path / "applicant.yaml"), *extra])  # fmt: skip


def test_from_survey_writes_prefs_and_the_applicant_profile(tmp_path, capsys):
    survey_in(tmp_path / "onboarding")
    assert from_survey(tmp_path) == 0
    assert load_prefs(tmp_path / "prefs.yaml").rank == (
        "comp", "location", "benefits", "growth", "balance", "mission", "stability", "culture",
        "size",
        "fit",
        "fde",
    )  # fmt: skip
    assert "github: https://github.com/ada" in (tmp_path / "applicant.yaml").read_text("utf-8")
    out = capsys.readouterr().out
    assert "home: (not set) -> Boston, MA" in out
    assert "Not used to rank jobs yet" not in out  # every priority ranks by its own key


def test_from_survey_holds_a_file_whose_values_differ_until_force(tmp_path, capsys):
    survey_in(tmp_path / "onboarding")
    prefs = tmp_path / "prefs.yaml"
    prefs.write_text("home: Arden, ME\n", encoding="utf-8")
    assert from_survey(tmp_path) == 1
    out = capsys.readouterr().out
    assert "home: Arden, ME -> Boston, MA" in out and "--force" in out
    assert prefs.read_text(encoding="utf-8") == "home: Arden, ME\n"
    assert from_survey(tmp_path, "--force") == 0
    assert load_prefs(prefs).home == "Boston, MA"


def test_from_survey_dry_run_writes_nothing(tmp_path, capsys):
    survey_in(tmp_path / "onboarding")
    assert from_survey(tmp_path, "--dry-run") == 0
    assert "Would change" in capsys.readouterr().out
    assert not (tmp_path / "prefs.yaml").exists() and not (tmp_path / "applicant.yaml").exists()


def survey_account(root, email):
    """A ui account under root's profiles folder with the survey answered."""
    from job_pipeline import accounts, onboarding

    paths = accounts.own_paths(onboarding.profiles_folder(root), {"email": email})
    survey_in(paths.onboarding)
    return paths


@pytest.mark.parametrize("flag", ["--account", "--email"])  # --email: the older spelling
def test_from_survey_for_an_account_uses_its_own_files(tmp_path, monkeypatch, capsys, flag):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    paths = survey_account(tmp_path, "ada@example.com")
    assert cli.main(["prefs", "from-survey", flag, "Ada@Example.com"]) == 0
    assert load_prefs(paths.prefs).home == "Boston, MA"
    assert paths.applicant.exists()
    assert "ada@example.com" in (paths.folder / "account.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("flag", ["--account", "--email"])
def test_from_survey_refuses_an_unknown_account_and_makes_nothing(
    tmp_path, monkeypatch, capsys, flag
):
    from job_pipeline import onboarding

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    assert cli.main(["prefs", "from-survey", flag, "nobody@example.com"]) == 2
    assert "error: No account for nobody@example.com" in capsys.readouterr().out
    assert not onboarding.profiles_folder(tmp_path).exists()


@pytest.mark.parametrize("other", ["--prefs", "--applicant"])
def test_from_survey_for_an_account_refuses_other_files(tmp_path, monkeypatch, capsys, other):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    paths = survey_account(tmp_path, "ada@example.com")
    given = str(tmp_path / "elsewhere.yaml")
    assert cli.main(["prefs", "from-survey", "--account", "ada@example.com", other, given]) == 2
    assert "--account uses the account's own" in capsys.readouterr().out
    assert not (tmp_path / "elsewhere.yaml").exists() and not paths.prefs.exists()


def test_from_survey_without_answers_says_so(tmp_path, capsys):
    assert from_survey(tmp_path) == 2
    assert "no survey answers" in capsys.readouterr().out
    assert not (tmp_path / "prefs.yaml").exists()


UNIVERSAL_PERSONAS = {
    "trades": {
        "personal": {"name": "Sam Spark", "email": "sam@example.com", "city": "Austin",
                     "state": "TX"},
        "education": {"licenses": "Journeyman Electrician #4821, OSHA-30"},
        "fields": ["Skilled Trades & Construction"],
        "titles": ["Journeyman Electrician", "HVAC Technician"],
        "experiences": [{"title": "Apprentice Electrician",
                         "description": "5-year IBEW apprenticeship.",
                         "skills": ["Conduit bending", "NEC code"]}],
        "experience": "senior",
    },
    "artist": {
        "personal": {"name": "Maya Painter", "email": "maya@example.com", "city": "Austin",
                     "state": "TX"},
        "fields": ["Fine Arts & Illustration"],
        "titles": ["Muralist"],
        "links": {"portfolio": "https://maya.art", "exhibitions": "https://gallery.example/maya"},
        "experience": "any",
    },
}  # fmt: skip


@pytest.mark.parametrize("persona", sorted(UNIVERSAL_PERSONAS))
def test_from_survey_syncs_a_minimal_survey_for_any_occupation(tmp_path, capsys, persona):
    store = onboarding.Onboarding(tmp_path / "onboarding")
    for step, value in UNIVERSAL_PERSONAS[persona].items():
        store.answer(step, value)
    assert from_survey(tmp_path) == 0
    answers = UNIVERSAL_PERSONAS[persona]
    p = load_prefs(tmp_path / "prefs.yaml")
    assert p.titles == tuple(answers["titles"])
    assert p.fields == tuple(answers["fields"])
    assert p.experience_level == answers["experience"]
    person = (tmp_path / "applicant.yaml").read_text("utf-8")
    assert f"experience_level: {answers['experience']}" in person
    if persona == "trades":
        assert p.certifications == ("Journeyman Electrician #4821", "OSHA-30")
        assert p.skills == ("Conduit bending", "NEC code")
    else:
        assert "exhibitions: https://gallery.example/maya" in person
    assert "error" not in capsys.readouterr().out


def test_scan_without_a_survey_looks_for_the_titles_and_level_in_prefs(project, scanner):
    path = project / "trades-prefs.yaml"
    path.write_text(
        "titles: [Journeyman Electrician, HVAC Technician]\nexperience_level: senior\n",
        encoding="utf-8",
    )
    assert run(project, "scan", "--dry-run", "--prefs", str(path)) == 0
    want = Target(("Journeyman Electrician", "HVAC Technician"), "senior")
    assert scanner.targets == [want] * 2
    assert not want.ai  # no AI/ML screen for a trades search
    scanner.targets.clear()
    survey = project / "profile" / "onboarding"
    store = onboarding.Onboarding(survey)
    store.answer("titles", ["Financial Analyst"])
    store.answer("experience", "mid")
    assert run(project, "scan", "--dry-run", "--prefs", str(path), "--survey", str(survey)) == 0
    assert scanner.targets == [Target(("Financial Analyst",), "mid")] * 2  # the survey wins


def test_scan_with_only_a_level_in_prefs_keeps_the_ai_search_at_that_level(
    project, scanner, capsys
):
    path = project / "level-prefs.yaml"
    path.write_text("experience_level: senior\n", encoding="utf-8")
    assert run(project, "scan", "--dry-run", "--prefs", str(path)) == 0
    want = Target((), "senior")
    assert scanner.targets == [want] * 2
    assert want.ai and want.accepted_levels == ("senior",)
    assert {p.titles for p in scanner.prefs} == {()}  # nothing to rank by
    assert "Forward-deployed roles:" in capsys.readouterr().out
    scanner.targets.clear()
    path.write_text("titles: []\n", encoding="utf-8")  # neither: today's search
    assert run(project, "scan", "--dry-run", "--prefs", str(path)) == 0
    assert scanner.targets == [None] * 2


def test_report_lists_a_clearance_filtered_match_once(tmp_path):
    fde = Job("Acme", "Forward Deployed Engineer", "https://acme/1", category="FDE")
    other = Job("Acme", "ML Engineer, Tools", "https://acme/2", reason="not entry level")
    res = Result(
        Company("Acme", source="greenhouse"),
        fetched=2,
        candidates=[fde, other],
        filtered=[(fde, "active clearance required")],
    )
    cli._write_report(tmp_path, res)
    report = json.loads((tmp_path / "Acme.json").read_text(encoding="utf-8"))
    assert [f["title"] for f in report["filtered"]] == ["Forward Deployed Engineer"]
    assert [r["title"] for r in report["rejected"]] == ["ML Engineer, Tools"]


def test_tests_never_resolve_paths_against_the_real_project():
    from job_pipeline import apply, prompts

    real = Path(__file__).resolve().parents[1]
    assert Path(cli.ROOT).resolve() != real
    assert "JOB_PIPELINE_DB" not in os.environ
    for var in (
        "JOB_PIPELINE_PROMPTS_DIR",
        "PROMPTS_DIR",
        "JOB_PIPELINE_RESUME_DIR",
        "JOB_PIPELINE_APPLICATIONS",
        "JOB_PIPELINE_ONBOARDING",
    ):
        assert var not in os.environ, var
    for path in (apply.applications_root(cli.ROOT), apply.resume_root(cli.ROOT)):
        assert not path.resolve().is_relative_to(real)
        assert path.resolve().is_relative_to(Path(cli.ROOT).resolve())
    assert prompts.prompts_dir(cli.ROOT) is None  # the bundled prompts, never your own


def probe_source(details):
    from job_pipeline.sources import Source

    def fetch(params, queries):
        return [Job("", "Machine Learning Engineer", "https://x/1", source="fake", job_id="f:1")]

    return Source("fake", fetch, ("board",), details=details)


def test_probe_shows_what_the_application_form_asks_for(monkeypatch, capsys):
    def details(job, params):
        job.materials, job.form_read, job.essays = ["Resume", "Cover Letter (optional)"], True, 2

    monkeypatch.setattr(cli, "registry", lambda: {"fake": probe_source(details)})
    assert cli.main(["probe", "fake", "board=x"]) == 0
    out = capsys.readouterr().out
    assert "Form for Machine Learning Engineer: Resume, Cover Letter (optional); 2 required" in out


def test_probe_says_when_the_form_was_not_read(monkeypatch, capsys):
    monkeypatch.setattr(cli, "registry", lambda: {"fake": probe_source(lambda job, params: None)})
    assert cli.main(["probe", "fake", "board=x"]) == 0
    assert "not read" in capsys.readouterr().out


def test_probe_reports_a_failing_form_lookup(monkeypatch, capsys):
    def details(job, params):
        raise ValueError("bad shape")

    monkeypatch.setattr(cli, "registry", lambda: {"fake": probe_source(details)})
    assert cli.main(["probe", "fake", "board=x"]) == 0
    assert "Form: FAIL ValueError: bad shape" in capsys.readouterr().out


# --- apply ---


@pytest.fixture
def applying(tmp_path, monkeypatch):
    """make_db's jobs, resume sources and a sources.yaml for `apply`, with apply.build faked: it
    records what it was given and returns results[id], else a built Outcome. Every agent CLI
    is "on PATH", so no test depends on what this machine has installed."""
    from job_pipeline import agent, apply

    monkeypatch.setattr(agent.shutil, "which", lambda name: str(tmp_path / "bin" / name))
    (tmp_path / "resume").mkdir()
    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(tmp_path / "resume"))
    (tmp_path / "sources.yaml").write_text(
        "Acme:\n  source: greenhouse\n  board: acme\n", encoding="utf-8"
    )
    ns = SimpleNamespace(
        db=make_db(tmp_path), tmp=tmp_path, built=[], results={}, real_build=apply.build
    )

    def fake_build(db, row, entry, **kw):
        ns.built.append(SimpleNamespace(row=row, entry=entry, **kw))
        name = apply.packet_for(row)
        return ns.results.get(row["id"]) or apply.Outcome(
            row["id"], "built", name, files=[f"{name}_Resume.docx"]
        )

    monkeypatch.setattr(apply, "build", fake_build)
    return ns


def run_apply(ns, *argv):
    return cli.main(["apply", *argv, "--db", str(ns.db), "--sources", str(ns.tmp / "sources.yaml")])


def test_apply_needs_ids_or_top_and_refuses_unknown_ids(applying, capsys):
    assert run_apply(applying) == 2
    assert "--top" in capsys.readouterr().out
    assert run_apply(applying, "1", "--top", "2") == 2
    assert run_apply(applying, "1", "--company", "Acme") == 2
    assert "--top" in capsys.readouterr().out
    assert run_apply(applying, "1", "--max-per-company", "1") == 2
    assert run_apply(applying, "1", "999") == 1
    assert "error: No job with id 999" in capsys.readouterr().out
    assert run_apply(applying, "1", "--llm", "gpt") == 2
    assert capsys.readouterr().out.startswith("error: apply runs claude or copilot")
    with pytest.raises(SystemExit):
        run_apply(applying, "1", "--timeout", "0")
    assert applying.built == []
    with JobDB(applying.db) as db:
        assert {r["status"] for r in db.list()} == {"new"}


def test_apply_refuses_a_removed_job_and_builds_nothing(applying, capsys):
    with JobDB(applying.db) as db:
        db.remove(2, "2026-11-20")
    assert run_apply(applying, "1", "2") == 1
    assert "error: #2 was removed: restore it first" in capsys.readouterr().out
    assert applying.built == []


def test_apply_with_progress_reports_each_jobs_result_into_that_folder(applying):
    from job_pipeline import apply, progress

    folder = applying.tmp / "run1"
    with JobDB(applying.db) as db:
        ids = sorted(r["id"] for r in db.list())
    applying.results[ids[1]] = apply.Outcome(ids[1], "failed", message="no agent")
    assert run_apply(applying, *map(str, ids), "--progress", str(folder)) == 1
    given = applying.built[0].opts.progress
    assert isinstance(given, progress.FileProgress) and given.folder == folder
    assert progress.read(folder)["results"] == {
        str(ids[0]): {"state": "built", "message": ""},
        str(ids[1]): {"state": "failed", "message": "no agent"},
    }


def test_apply_stops_building_once_its_server_is_gone(applying, monkeypatch, capsys):
    from job_pipeline import apply

    with JobDB(applying.db) as db:
        ids = sorted(r["id"] for r in db.list())
    first = ids[0]

    def build_then_lose_the_server(db, row, entry, **kw):
        applying.built.append(SimpleNamespace(row=row, entry=entry, **kw))
        kw["opts"].progress.server_gone = True
        return apply.Outcome(row["id"], "failed", message="the ui server stopped")

    monkeypatch.setattr(apply, "build", build_then_lose_the_server)
    assert run_apply(applying, *map(str, ids), "--progress", str(applying.tmp / "run1")) == 1
    assert [b.row["id"] for b in applying.built] == [first]  # no agent runs unwatched
    assert "server stopped" in capsys.readouterr().out


def test_apply_from_the_terminal_reports_no_progress(applying):
    assert run_apply(applying, "1") == 0
    assert applying.built[0].opts.progress is None


@pytest.fixture
def revising(applying, monkeypatch):
    """applying's setup with apply.revise faked: it records what it was given and returns
    applying.results[id], else a revised Outcome."""
    from job_pipeline import apply

    applying.revised = []

    def fake_revise(db, row, piece, request, **kw):
        applying.revised.append(SimpleNamespace(row=row, piece=piece, request=request, **kw))
        return applying.results.get(row["id"]) or apply.Outcome(row["id"], "revised", "p")

    monkeypatch.setattr(apply, "revise", fake_revise)
    return applying


def run_revise(ns, *argv):
    return cli.main(
        ["revise", *argv, "--db", str(ns.db), "--sources", str(ns.tmp / "sources.yaml")]
    )


def test_revise_changes_one_piece_of_a_packet_as_asked(revising, capsys):
    from job_pipeline import progress

    folder = revising.tmp / "run2"
    argv = ["1", "letter", "--request", "Warmer opening", "--progress", str(folder)]
    assert run_revise(revising, *argv) == 0
    (call,) = revising.revised
    assert (call.row["id"], call.piece, call.request) == (1, "letter", "Warmer opening")
    assert call.opts.agent.name == "claude" and call.opts.progress.folder == folder
    assert "Revised the cover letter of #1" in capsys.readouterr().out
    assert progress.read(folder)["results"] == {"1": {"state": "revised", "message": ""}}


def test_revise_says_why_it_failed(revising, capsys):
    from job_pipeline import apply

    revising.results[1] = apply.Outcome(1, "failed", message="the agent didn't save it")
    assert run_revise(revising, "1", "resume", "--request", "Shorter") == 1
    assert "the agent didn't save it" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run_revise(revising, "1", "photo", "--request", "Shorter")
    assert run_revise(revising, "999", "resume", "--request", "Shorter") == 1


@pytest.fixture
def own_key_capped(applying, monkeypatch):
    """applying's runs on an account's own Anthropic key with a $10 monthly cap, keeping their
    spend in a ledger of their own (its path; ledger(): the ledger)."""
    from job_pipeline import ai_usage, llm

    path = applying.tmp / "own" / "ai-usage.jsonl"
    env = {
        llm.OWN_KEY_VAR: "1",
        "ANTHROPIC_API_KEY": "sk-ant-test-key",
        llm.OWN_AGENT_VAR: "anthropic",
        llm.OWN_CAP_VAR: "10",
        cli.AI_LEDGER_VAR: str(path),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    applying.ledger = lambda: ai_usage.Ledger(path)
    return applying


def test_apply_on_an_own_key_over_its_cap_starts_no_job(own_key_capped, capsys):
    from job_pipeline import progress

    own_key_capped.ledger().spend("claude-api", "claude-code-agent", 10.25)
    folder = own_key_capped.tmp / "run1"
    assert run_apply(own_key_capped, "1", "2", "--progress", str(folder)) == 1
    assert own_key_capped.built == []
    out = capsys.readouterr().out
    assert "$10 monthly spending cap" in out and "frees up at" in out
    results = progress.read(folder)["results"]
    assert {k: v["state"] for k, v in results.items()} == {"1": "failed", "2": "failed"}
    assert "$10.25 spent" in results["1"]["message"]


def test_apply_that_crosses_its_cap_finishes_that_job_and_starts_no_more(
    own_key_capped, monkeypatch, capsys
):
    from job_pipeline import apply

    def build_spending(db, row, entry, **kw):
        own_key_capped.built.append(row["id"])
        kw["runner"].spend.record(7.5)  # what its agent runs reported they cost
        return apply.Outcome(row["id"], "built", apply.packet_for(row))

    monkeypatch.setattr(apply, "build", build_spending)
    own_key_capped.ledger().spend("claude-api", "claude-sonnet", 2.5)  # the router's calls
    with JobDB(own_key_capped.db) as db:
        ids = sorted(r["id"] for r in db.list())
    assert len(ids) == 2
    assert run_apply(own_key_capped, *map(str, ids)) == 1
    assert own_key_capped.built == ids[:1]  # $2.50 + $7.50: it finishes, the next can't start
    assert own_key_capped.ledger().spent("claude-api", 3600) == 10
    out = capsys.readouterr().out
    assert "Done: 1 built, 1 failed" in out and "$10.00 spent" in out


@pytest.fixture
def costly_browser_agent(monkeypatch):
    """The browser agent faked as a run that found one field and says it cost $0.35."""
    from job_pipeline import agent

    said = '```json\n[{"label": "Email", "required": true}]\n```'
    res = agent.RunResult(0, False, said, "", 0.35)
    monkeypatch.setattr(agent, "run_headless", lambda *a, **kw: res)
    monkeypatch.setattr(agent, "_exe", lambda name: name)


def test_a_form_read_counts_toward_the_cap_and_starts_over_it(own_key_capped, costly_browser_agent):
    give_public_link(own_key_capped)
    own_key_capped.ledger().spend("claude-api", "claude-code-agent", 10.25)
    assert run_read_form(own_key_capped, "1") == 0
    assert own_key_capped.ledger().spent("claude-api", 3600) == 10.6


def test_a_form_read_on_a_plan_keeps_no_spend(own_key_capped, costly_browser_agent, monkeypatch):
    from job_pipeline import llm

    monkeypatch.setenv(llm.OWN_AGENT_VAR, "claude")
    give_public_link(own_key_capped)
    assert run_read_form(own_key_capped, "1") == 0
    assert own_key_capped.ledger().entries() == []


def test_apply_on_a_plan_or_the_servers_ai_keeps_no_agent_spend(applying, monkeypatch):
    from job_pipeline import llm

    monkeypatch.setenv(llm.OWN_KEY_VAR, "1")
    monkeypatch.setenv(llm.OWN_AGENT_VAR, "claude")  # its Claude plan: no per-call price
    assert run_apply(applying, "1") == 0
    assert applying.built[0].runner.spend is None
    monkeypatch.delenv(llm.OWN_KEY_VAR)
    assert run_apply(applying, "2") == 0
    assert applying.built[1].runner.spend is None


def test_revise_on_an_own_key_over_its_cap_doesnt_start(own_key_capped, monkeypatch, capsys):
    from job_pipeline import apply, progress

    revised = []
    monkeypatch.setattr(apply, "revise", lambda *a, **kw: revised.append(a))
    monkeypatch.setattr(apply, "add", lambda *a, **kw: revised.append(a))
    own_key_capped.ledger().spend("claude-api", "claude-sonnet", 11)  # the router's calls count
    folder = own_key_capped.tmp / "run2"
    argv = ["1", "letter", "--request", "Warmer", "--progress", str(folder)]
    assert run_revise(own_key_capped, *argv) == 1
    assert run_revise(own_key_capped, "1", "resume", "--add") == 1
    assert revised == []
    assert "$10 monthly spending cap" in capsys.readouterr().out
    assert progress.read(folder)["results"]["1"]["state"] == "failed"


def test_a_revision_request_that_looks_like_a_flag_is_still_the_request(revising):
    assert run_revise(revising, "1", "resume", "--request=--db other.db, and shorter") == 0
    assert revising.revised[0].request == "--db other.db, and shorter"


@pytest.fixture
def undoing(revising, monkeypatch):
    """revising's setup with apply.undo faked as well: it records the row, piece and packets
    folder it was given and returns revising.results[id], else an undone Outcome."""
    from job_pipeline import agent, apply

    revising.undone = []

    def fake_undo(row, piece, *, applications, **kw):
        revising.undone.append(SimpleNamespace(row=row, piece=piece, applications=applications))
        return revising.results.get(row["id"]) or apply.Outcome(row["id"], "undone", "p")

    def no_agent(*args, **kw):
        raise AssertionError("an undo needs no agent")

    monkeypatch.setattr(apply, "undo", fake_undo)
    monkeypatch.setattr(agent, "parse", no_agent)
    return revising


def test_revise_undo_puts_back_the_last_version_without_an_agent(undoing, capsys):
    from job_pipeline import apply

    assert run_revise(undoing, "1", "letter", "--undo") == 0
    (call,) = undoing.undone
    assert (call.row["id"], call.piece) == (1, "letter")
    assert call.applications == apply.applications_root(cli.ROOT)
    assert "Put back the earlier cover letter of #1" in capsys.readouterr().out
    assert undoing.revised == []


def test_revise_undo_says_why_it_failed(undoing, capsys):
    from job_pipeline import apply

    undoing.results[1] = apply.Outcome(
        1, "failed", message="there's no earlier resume to go back to"
    )
    assert run_revise(undoing, "1", "resume", "--undo") == 1
    assert "no earlier resume" in capsys.readouterr().out
    assert run_revise(undoing, "999", "resume", "--undo") == 1
    assert "No job with id 999" in capsys.readouterr().out


def test_revise_undo_prints_what_it_flagged(undoing, capsys):
    from job_pipeline import apply

    undoing.results[1] = apply.Outcome(
        1, "undone", "p", flags=["couldn't note the undo in notes.md"]
    )
    assert run_revise(undoing, "1", "resume", "--undo") == 0
    assert "  - couldn't note the undo in notes.md" in capsys.readouterr().out


def test_revise_undo_goes_without_a_request_or_add(undoing, capsys):
    assert run_revise(undoing, "1", "resume") == 2
    assert "--request" in capsys.readouterr().out
    assert run_revise(undoing, "1", "resume", "--undo", "--request", "Shorter") == 2
    assert "--undo" in capsys.readouterr().out
    assert run_revise(undoing, "1", "letter", "--undo", "--add") == 2
    assert "--undo" in capsys.readouterr().out
    assert undoing.undone == [] and undoing.revised == []


@pytest.fixture
def adding(revising, monkeypatch):
    """revising's setup with apply.add faked too, recording what it was given."""
    from job_pipeline import apply

    revising.added = []

    def fake_add(db, row, piece, details, **kw):
        revising.added.append(SimpleNamespace(row=row, piece=piece, details=details, **kw))
        return revising.results.get(row["id"]) or apply.Outcome(row["id"], "added", "p")

    monkeypatch.setattr(apply, "add", fake_add)
    return revising


@pytest.fixture
def old_packets(tmp_path):
    """make_db's two jobs, each with a packet built before the applicant's name was known."""
    from test_apply_build import write_docx

    path = make_db(tmp_path)
    with JobDB(path) as db:
        for row in db.list():
            name = f"{row['id']}_{row['company']}"
            write_docx(cli.ROOT / "applications" / name / f"{name}_Resume.docx", ["Jane Doe"])
            db.mark_ready(row["id"], name)
    (cli.ROOT / "applicant.yaml").write_text(
        "first_name: Jane\nlast_name: Doe\nemail: jane@example.com\n", encoding="utf-8"
    )
    return path


def test_rename_documents_names_every_old_packets_documents_after_the_applicant(
    old_packets, capsys
):
    assert cli.main(["rename-documents", "--db", str(old_packets)]) == 0
    out = capsys.readouterr().out
    assert "#1 Acme — ML Engineer: Jane_Doe_Resume.docx" in out
    assert "#2 Zeta — Forward Deployed Engineer: Jane_Doe_Resume.docx" in out
    for name in ("1_Acme", "2_Zeta"):
        assert (cli.ROOT / "applications" / name / "Jane_Doe_Resume.docx").is_file()
    assert cli.main(["rename-documents", "--db", str(old_packets)]) == 0
    assert "already named after you" in capsys.readouterr().out


def test_rename_documents_renames_only_the_jobs_named(old_packets, capsys):
    assert cli.main(["rename-documents", "2", "--db", str(old_packets)]) == 0
    assert (cli.ROOT / "applications" / "1_Acme" / "1_Acme_Resume.docx").is_file()
    assert (cli.ROOT / "applications" / "2_Zeta" / "Jane_Doe_Resume.docx").is_file()
    assert cli.main(["rename-documents", "999", "--db", str(old_packets)]) == 1
    assert "No job with id 999" in capsys.readouterr().out


def test_rename_documents_says_why_a_packet_was_left_as_it_was(old_packets, capsys):
    (cli.ROOT / "applications" / "1_Acme" / "~$Acme_Resume.docx").write_text("lock")
    assert cli.main(["rename-documents", "--db", str(old_packets)]) == 1
    out = capsys.readouterr().out
    assert "✗ #1 Acme — ML Engineer" in out and "open in Word" in out
    assert (cli.ROOT / "applications" / "1_Acme" / "1_Acme_Resume.docx").is_file()
    assert (cli.ROOT / "applications" / "2_Zeta" / "Jane_Doe_Resume.docx").is_file()


def test_rename_documents_needs_the_applicants_name(old_packets, capsys):
    (cli.ROOT / "applicant.yaml").unlink()
    assert cli.main(["rename-documents", "--db", str(old_packets)]) == 2
    assert "applicant.yaml" in capsys.readouterr().out
    assert (cli.ROOT / "applications" / "1_Acme" / "1_Acme_Resume.docx").is_file()


def test_revise_add_writes_a_piece_the_form_also_asks_for(adding, capsys):
    from job_pipeline import progress

    folder = adding.tmp / "run3"
    argv = ["1", "letter", "--add", "--request=To Dana Lee", "--progress", str(folder)]
    assert run_revise(adding, *argv) == 0
    (call,) = adding.added
    assert (call.row["id"], call.piece, call.details) == (1, "letter", "To Dana Lee")
    assert adding.revised == []
    assert "Added the cover letter to #1" in capsys.readouterr().out
    assert progress.read(folder)["results"] == {"1": {"state": "added", "message": ""}}


def test_revise_add_needs_no_request_but_a_revision_does(adding, capsys):
    assert run_revise(adding, "1", "letter", "--add") == 0
    assert adding.added[0].details == ""
    assert run_revise(adding, "1", "letter") == 2
    assert "--request" in capsys.readouterr().out
    assert adding.revised == []


def test_apply_top_takes_the_best_new_jobs_the_prefs_keep(applying, capsys):
    path, ids = make_ranked_db(applying.tmp)
    with JobDB(path) as db:
        db.add([Job("Acme", "AI Engineer", "https://acme/9", location="Toronto, ON")], "2026-11-14")
        toronto = next(r["id"] for r in db.list() if r["url"] == "https://acme/9")
    applying.db = path
    prefs = write_prefs(applying.tmp, NEAR_HOME + "filters:\n  countries: [US]\n")
    assert run_apply(applying, "--top", "4", "--prefs", str(prefs)) == 0
    picked = [b.row["id"] for b in applying.built]
    assert picked == [ids["https://acme/1"], ids["https://zeta/1"], ids["https://acme/2"]]
    out = capsys.readouterr().out
    assert "Passed over 2 new jobs: filtered out by your prefs, similar to a better one" in out
    assert toronto not in picked and ids["https://acme/3"] not in picked  # dropped; similar
    assert "Done: 3 built, 0 failed, 0 skipped." in out

    applying.built.clear()
    argv = ["--prefs", str(prefs), "--max-per-company", "1"]
    assert run_apply(applying, "--top", "2", *argv) == 0
    assert [b.row["id"] for b in applying.built] == [ids["https://acme/1"], ids["https://zeta/1"]]

    applying.built.clear()
    with JobDB(path) as db:
        db.update(ids["https://acme/1"], status="applied")
    assert run_apply(applying, "--top", "1", "--company", "acme", "--prefs", str(prefs)) == 0
    assert [b.row["id"] for b in applying.built] == [ids["https://acme/2"]]


def test_apply_top_passes_over_jobs_skipped_for_an_ai_rule_unless_forced(applying, capsys):
    with JobDB(applying.db) as db:
        zeta, acme = (r["id"] for r in db.list())  # FDE first
        db.set_ai_rule(zeta, "Do not use AI")
    assert run_apply(applying, "--top", "2") == 0
    assert [b.row["id"] for b in applying.built] == [acme]
    out = capsys.readouterr().out
    assert (
        "Passed over 1 new job whose posting has a rule on applicants using AI: "
        "--force builds it anyway." in out
    )
    assert "filtered out by your prefs" not in out

    applying.built.clear()
    assert run_apply(applying, "--top", "2", "--force") == 0
    assert [b.row["id"] for b in applying.built] == [zeta, acme]
    assert "rule on applicants using AI" not in capsys.readouterr().out

    applying.built.clear()
    with JobDB(applying.db) as db:
        db.set_ai_rule(acme, "No AI-written applications")
    assert run_apply(applying, "--top", "2") == 0
    out = capsys.readouterr().out
    assert applying.built == [] and "No new jobs to apply to." in out
    assert "Passed over 2 new jobs whose postings have a rule on applicants using AI" in out


def test_list_marks_jobs_whose_posting_has_an_ai_rule(tmp_path, capsys):
    path = make_db(tmp_path)
    with JobDB(path) as db:
        zeta, acme = (r["id"] for r in db.list())
        db.set_ai_rule(zeta, "Do not use AI")
    assert cli.main(["list", "--db", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"{zeta:>5}") and lines[0].endswith(" · AI rule")
    assert "AI rule" not in lines[1]


def test_apply_top_with_nothing_new_builds_nothing(applying, capsys):
    with JobDB(applying.db) as db:
        for r in db.list():
            db.update(r["id"], status="applied")
    assert run_apply(applying, "--top", "3") == 0
    assert applying.built == [] and "No new jobs to apply to" in capsys.readouterr().out


def test_apply_dry_run_shows_the_plan_and_touches_nothing(applying, monkeypatch, capsys):
    from job_pipeline import apply, posting

    def no(*a, **kw):
        raise AssertionError("dry run must not read postings or run an agent")

    monkeypatch.setattr(posting, "read", no)
    monkeypatch.setattr(apply.Runner, "headless", no)
    monkeypatch.setattr(apply, "open_packet", no)
    with JobDB(applying.db) as db:
        db.conn.execute("UPDATE jobs SET materials = 'Resume, Cover Letter' WHERE id = 2")
        db.conn.commit()
        db.mark_ready(1, "1_Acme_MLEngineer")
    (cli.ROOT / "applications" / "1_Acme_MLEngineer").mkdir(parents=True)
    before = applying.db.read_bytes()
    assert run_apply(applying, "1", "2", "--dry-run", "--open") == 0
    out = capsys.readouterr().out
    assert applying.built == [] and applying.db.read_bytes() == before
    assert [p.name for p in (cli.ROOT / "applications").iterdir()] == ["1_Acme_MLEngineer"]
    assert not (cli.ROOT / "runs").exists()  # no backup: nothing is written
    assert "Resume prompt: tailor-resume — bundled (" in out
    assert "Letter prompt: cover-letter — bundled (" in out
    assert "  #2 Zeta — Forward Deployed Engineer -> 2_Zeta_ForwardDeployedEngineer " in out
    assert "(cover letter: required)" in out
    assert "  #1 Acme — ML Engineer: would open its packet 1_Acme_MLEngineer" in out
    assert "form and AI-rule checks run only when building" in out

    assert run_apply(applying, "1", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "  - #1 Acme — ML Engineer: already ready (packet 1_Acme_MLEngineer)" in out
    assert run_apply(applying, "1", "--dry-run", "--rebuild") == 0
    assert "  #1 Acme — ML Engineer -> 1_Acme_MLEngineer (cover letter: none)" in (
        capsys.readouterr().out
    )


def test_apply_open_opens_a_built_packet_and_a_ready_one_without_rebuilding(
    applying, monkeypatch, capsys
):
    from job_pipeline import apply

    opened = []
    monkeypatch.setattr(apply.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(apply, "_reveal", lambda path: opened.append(path))
    apps = cli.ROOT / "applications"
    assert run_apply(applying, "1", "--open") == 0
    assert opened == ["https://acme/1", apps / "1_Acme_MLEngineer"]

    opened.clear()
    with JobDB(applying.db) as db:
        db.mark_ready(2, "2_Zeta_ForwardDeployedEngineer")
    (apps / "2_Zeta_ForwardDeployedEngineer").mkdir(parents=True)
    capsys.readouterr()
    assert run_apply(applying, "2", "--open") == 0
    assert opened == ["https://zeta/1", apps / "2_Zeta_ForwardDeployedEngineer"]
    assert [b.row["id"] for b in applying.built] == [1]  # not rebuilt
    out = capsys.readouterr().out
    assert "#2 Zeta — Forward Deployed Engineer: opened 2_Zeta_ForwardDeployedEngineer" in out
    assert "Building" not in out


def test_apply_open_skips_a_stored_link_that_is_not_a_web_page(applying, monkeypatch, capsys):
    # Rows from import-xlsx or a hand-edited database aren't checked like `job-pipeline add` links.
    from job_pipeline import apply

    opened = []
    monkeypatch.setattr(apply.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(apply, "_reveal", lambda path: opened.append(path))
    with JobDB(applying.db) as db, db.write():
        db.set_fields(1, url="C:\\Windows\\System32\\calc.exe")
    assert run_apply(applying, "1", "--open") == 0
    assert opened == [cli.ROOT / "applications" / "1_Acme_MLEngineer"]  # the folder only
    out = capsys.readouterr().out
    assert "    skipped its link, not a web page: 'C:\\\\Windows\\\\System32\\\\calc.exe'\n" in out


def test_apply_skips_ready_and_later_jobs_with_the_reason(applying, capsys):
    with JobDB(applying.db) as db:
        db.mark_ready(1, "1_Acme_MLEngineer")
        db.update(2, status="applied")
    assert run_apply(applying, "1", "2") == 0
    out = capsys.readouterr().out
    assert (
        "  - #1 Acme — ML Engineer: already ready (packet 1_Acme_MLEngineer): --rebuild builds "
        "it again, --open opens it"
    ) in out
    assert "  - #2 Zeta — Forward Deployed Engineer: status is applied" in out
    assert "Done: 0 built, 0 failed, 2 skipped." in out and applying.built == []

    assert run_apply(applying, "1", "--rebuild") == 0
    assert [b.row["id"] for b in applying.built] == [1]


def test_apply_needs_the_resume_folder_before_building(applying, monkeypatch, capsys):
    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(applying.tmp / "nope"))
    assert run_apply(applying, "1") == 2
    out = capsys.readouterr().out
    assert (
        f"error: resume folder not found: {applying.tmp / 'nope'} (set JOB_PIPELINE_RESUME_DIR)"
        in out
    )
    assert applying.built == []


def setup_survey(folder: Path):
    from job_pipeline.onboarding import Onboarding

    store = Onboarding(folder)
    store.save_file("resume", "My CV.docx", b"PK\x03\x04" + bytes(60))
    return store


def test_apply_builds_from_the_setup_survey_when_there_is_no_resume_folder(
    applying, monkeypatch, capsys
):
    from job_pipeline import apply

    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(applying.tmp / "nope"))
    store = setup_survey(applying.tmp / "survey")
    monkeypatch.setenv("JOB_PIPELINE_ONBOARDING", str(store.folder))
    assert run_apply(applying, "1") == 0
    out = capsys.readouterr().out
    assert apply.sources_line(applying.tmp / "nope", store) + "\n" in out
    assert "Resume sources: your Setup resume, My CV.docx (as the layout)" in out
    assert "Resume prompt: profile-resume — bundled (" in out  # written from the experiences
    assert "  uses resume-bullets — bundled (" in out  # for the bullets
    assert applying.built[0].survey.folder == store.folder

    assert run_apply(applying, "2", "--dry-run") == 0
    assert "Resume sources: your Setup resume, My CV.docx" in capsys.readouterr().out


def test_apply_with_neither_a_resume_nor_experiences_says_what_to_add_in_profile(
    applying, monkeypatch, capsys
):
    from job_pipeline.onboarding import Onboarding

    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(applying.tmp / "nope"))
    Onboarding(applying.tmp / "survey").skip("resume")  # answers, no resume or experiences
    monkeypatch.setenv("JOB_PIPELINE_ONBOARDING", str(applying.tmp / "survey"))
    assert run_apply(applying, "1") == 2
    out = capsys.readouterr().out
    assert (
        "error: nothing to write your resume from: add your experiences in Profile "
        f"(or upload a resume there, or add your files to {applying.tmp / 'nope'})"
    ) in out
    assert applying.built == []
    assert run_apply(applying, "1", "--dry-run") == 2
    assert "Nothing to write your resume from: add your experiences in Profile" in (
        capsys.readouterr().out
    )


def test_apply_your_own_resume_folder_wins_over_the_survey(applying, monkeypatch, capsys):
    store = setup_survey(applying.tmp / "survey")
    monkeypatch.setenv("JOB_PIPELINE_ONBOARDING", str(store.folder))
    assert run_apply(applying, "1") == 0
    out = capsys.readouterr().out
    assert f"Resume sources: {applying.tmp / 'resume'}\n" in out
    assert "Resume prompt: tailor-resume — bundled (" in out
    assert applying.built[0].survey is None


def test_apply_reports_each_job_and_fails_when_any_failed(applying, capsys):
    from job_pipeline import apply

    with JobDB(applying.db) as db:
        db.add([Job("Acme", "Research Engineer", "https://acme/7")], "2026-11-14")
    long_flag = "would have asked: " + "should the resume lead with the agents work? " * 3
    applying.results = {
        1: apply.Outcome(1, "failed", "1_Acme_MLEngineer", "the agent didn't save X.docx"),
        2: apply.Outcome(
            2, "built", "2_Zeta_FDE", flags=["Y.docx has blanks to fill: [N]", long_flag],
            files=["2_Zeta_FDE_Resume.docx", "2_Zeta_FDE_Cover_Letter.docx"],
        ),
        3: apply.Outcome(3, "skipped", "3_Acme_ResearchEngineer", "the posting asks..."),
    }  # fmt: skip
    assert run_apply(applying, "1", "2", "3") == 1
    out = capsys.readouterr().out
    assert "Building 3 packets with claude (headless, 30 min timeout) in " in out
    assert "Resume prompt: tailor-resume — bundled (" in out
    assert "  ✗ #1 Acme — ML Engineer: the agent didn't save X.docx" in out
    assert (
        "  ✓ #2 Zeta — Forward Deployed Engineer -> 2_Zeta_FDE (cover letter) · review 2 items "
        "in notes.md\n"
    ) in out
    assert "  - #3 Acme — Research Engineer: the posting asks..." in out
    assert "Done: 1 built, 1 failed, 1 skipped. Review each packet's notes.md" in out
    assert "`job-pipeline update <id> --status applied`" in out
    kw = applying.built[0]
    assert kw.entry == {"source": "greenhouse", "board": "acme"}  # sources.yaml, by company
    assert applying.built[1].entry is None  # no entry for Zeta
    assert kw.opts.agent.name == "claude" and kw.opts.timeout == 1800.0
    assert kw.applications == cli.ROOT / "applications" and kw.prompts_dir is None


def test_apply_summary_line_counts_what_to_review_instead_of_listing_it():
    from job_pipeline import apply

    row = {"id": 2, "company": "Zeta", "title": "FDE"}

    def line(flags, files=("2_Zeta_FDE_Resume.docx",), drafted=0):
        out = apply.Outcome(2, "built", "2_Zeta_FDE", flags=flags, files=list(files))
        out.drafted = drafted
        return cli._outcome_line(row, out)

    assert line([]) == "  ✓ #2 Zeta — FDE -> 2_Zeta_FDE"
    # a real job's flags run to thousands of characters: notes.md has them in full
    assert line(["x" * 5000]) == "  ✓ #2 Zeta — FDE -> 2_Zeta_FDE · review 1 item in notes.md"
    letter = line(["a", "b", "c"], ["2_Zeta_FDE_Resume.docx", "2_Zeta_FDE_Cover_Letter.docx"])
    assert letter == "  ✓ #2 Zeta — FDE -> 2_Zeta_FDE (cover letter) · review 3 items in notes.md"
    assert line([], drafted=1) == "  ✓ #2 Zeta — FDE -> 2_Zeta_FDE (1 essay answer)"
    both = line([], ["2_Zeta_FDE_Resume.docx", "2_Zeta_FDE_Cover_Letter.docx"], drafted=2)
    assert both == "  ✓ #2 Zeta — FDE -> 2_Zeta_FDE (cover letter, 2 essay answers)"


def test_apply_dry_run_names_the_profile_letter_prompt_for_survey_sources(
    applying, monkeypatch, capsys
):
    import shutil
    import zipfile

    from job_pipeline import apply

    shutil.rmtree(applying.tmp / "resume")  # no resume folder: the survey's upload instead
    docx = applying.tmp / "cv.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/document.xml", "<w:document/>")
    store = onboarding.Onboarding(applying.tmp / "survey")
    store.save_file("resume", "My CV.docx", docx.read_bytes())
    monkeypatch.setenv(apply.SURVEY_VAR, str(store.folder))
    assert run_apply(applying, "1", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Letter prompt: profile-cover-letter — bundled (" in out
    assert "Resume sources: your Setup resume, My CV.docx" in out


def test_apply_dry_run_says_whether_an_optional_letter_is_written(applying, capsys):
    with JobDB(applying.db) as db:
        db.conn.execute(
            "UPDATE jobs SET materials = 'Resume, Cover Letter (optional)' WHERE id = 1"
        )
        db.conn.commit()
    assert run_apply(applying, "1", "2", "--dry-run") == 0
    out = capsys.readouterr().out
    assert (
        "  #1 Acme — ML Engineer -> 1_Acme_MLEngineer "
        "(cover letter: optional, not written (add --optional-letters))\n"
    ) in out
    assert "-> 2_Zeta_ForwardDeployedEngineer (cover letter: none)\n" in out
    assert run_apply(applying, "1", "--dry-run", "--optional-letters") == 0
    assert "-> 1_Acme_MLEngineer (cover letter: optional, will be written)\n" in (
        capsys.readouterr().out
    )


def _store_form(db_path, job_id: int, essays: int) -> None:
    with JobDB(db_path) as db:
        db.conn.execute("UPDATE jobs SET form_read = 1, essays = ? WHERE id = ?", (essays, job_id))
        db.conn.commit()


def test_apply_dry_run_with_essays_says_how_many_answers_would_be_drafted(applying, capsys):
    _store_form(applying.db, 1, 2)  # job 2's form was never read
    assert run_apply(applying, "1", "2", "--dry-run", "--essays") == 0
    out = capsys.readouterr().out
    assert "-> 1_Acme_MLEngineer (cover letter: none; essays: 2 to draft)\n" in out
    assert "-> 2_Zeta_ForwardDeployedEngineer (cover letter: none; essays: form not read)\n" in (
        out
    )
    assert "an AI rule there skips the essay drafts" in out
    assert "form and AI-rule checks run only when building" in out
    assert applying.built == []

    _store_form(applying.db, 1, 1)
    _store_form(applying.db, 2, 0)
    assert run_apply(applying, "1", "2", "--dry-run", "--essays") == 0
    out = capsys.readouterr().out
    assert "-> 1_Acme_MLEngineer (cover letter: none; essays: 1 to draft)\n" in out
    assert "-> 2_Zeta_ForwardDeployedEngineer (cover letter: none; essays: none on the form)\n" in (
        out
    )


def test_apply_dry_run_without_essays_hints_at_a_stored_forms_essays(applying, capsys):
    _store_form(applying.db, 1, 2)
    _store_form(applying.db, 2, 1)
    assert run_apply(applying, "1", "2", "--dry-run") == 0
    out = capsys.readouterr().out
    assert (
        "-> 1_Acme_MLEngineer (cover letter: none; 2 essays on the form: "
        "add --essays to draft them)\n"
    ) in out
    assert (
        "-> 2_Zeta_ForwardDeployedEngineer (cover letter: none; 1 essay on the form: "
        "add --essays to draft it)\n"
    ) in out
    assert "essay drafts" not in out  # the closing note's AI-rule line is for --essays

    _store_form(applying.db, 1, 0)
    assert run_apply(applying, "1", "--dry-run") == 0
    assert "-> 1_Acme_MLEngineer (cover letter: none)\n" in capsys.readouterr().out


def test_apply_dry_run_says_essays_are_not_drafted_under_a_stored_ai_rule(applying, capsys):
    _store_form(applying.db, 1, 2)
    with JobDB(applying.db) as db:
        db.set_ai_rule(1, "No AI tools")
    assert run_apply(applying, "1", "--dry-run", "--force", "--essays") == 0
    out = capsys.readouterr().out
    assert "(cover letter: none; essays: not drafted under its AI rule) · --force builds" in out
    assert run_apply(applying, "1", "--dry-run", "--force") == 0
    assert "add --essays" not in capsys.readouterr().out


LETTER_WITH_AN_ARGUMENT = """\
---
arguments:
  - name: company
    required: true
---
Write to {{company}}.
"""


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("problem", ["required argument", "missing folder"])
def test_apply_checks_the_prompts_before_reading_any_posting(
    applying, monkeypatch, capsys, problem, dry_run
):
    from job_pipeline import posting

    def no(*a, **kw):
        raise AssertionError("no posting may be read once a prompt is known to be unusable")

    monkeypatch.setattr(posting, "read", no)
    folder = applying.tmp / "prompts"
    if problem == "required argument":  # apply fills in only {{name}}
        folder.mkdir()
        (folder / "cover-letter.md").write_text(LETTER_WITH_AN_ARGUMENT, encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_PROMPTS_DIR", str(folder))
    assert run_apply(applying, "1", "2", *(["--dry-run"] if dry_run else [])) == 2
    out = capsys.readouterr().out
    expected = {
        "required argument": f"error: {folder / 'cover-letter.md'}: Missing required argument(s): "
        "company (apply fills in only {{name}})",
        "missing folder": f"error: the prompts folder {folder} doesn't exist",
    }[problem]
    assert expected in out
    assert applying.built == [] and "Building" not in out
    assert not (cli.ROOT / "applications").exists()
    with JobDB(applying.db) as db:
        assert {r["status"] for r in db.list()} == {"new"}
    if dry_run:  # the plan is still shown, so the run says what it would have done
        assert "  #1 Acme — ML Engineer -> 1_Acme_MLEngineer (cover letter: none)" in out


def test_apply_checks_the_prompts_a_prompt_uses_before_reading_any_posting(
    applying, monkeypatch, capsys
):
    from job_pipeline import posting

    def no(*a, **kw):
        raise AssertionError("no posting may be read once a prompt is known to be unusable")

    monkeypatch.setattr(posting, "read", no)
    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(applying.tmp / "nope"))
    store = setup_survey(applying.tmp / "survey")
    monkeypatch.setenv("JOB_PIPELINE_ONBOARDING", str(store.folder))
    folder = applying.tmp / "prompts"
    folder.mkdir()
    (folder / "resume-bullets.md").write_text("---\nname: [unclosed\n---\nBody", "utf-8")
    monkeypatch.setenv("JOB_PIPELINE_PROMPTS_DIR", str(folder))
    assert run_apply(applying, "1") == 2
    out = capsys.readouterr().out
    assert "error: Prompt 'resume-bullets' in" in out and "can't be loaded" in out
    assert applying.built == [] and "Building" not in out


@pytest.mark.parametrize("extra", [[], ["--interactive"], ["--dry-run"]])
def test_apply_needs_the_agent_cli_before_building_anything(applying, monkeypatch, capsys, extra):
    from job_pipeline import agent

    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    assert run_apply(applying, "1", "2", "--llm", "copilot", *extra) == 2
    out = capsys.readouterr().out
    assert "error: 'copilot' CLI not found on PATH" in out
    assert applying.built == [] and "Building" not in out


def test_apply_passes_the_options_through(applying):
    assert run_apply(applying, "1", "--llm", "copilot", "--model", "gpt-5", "--timeout", "1.5",
                     "--interactive", "--optional-letters", "--force", "--essays") == 0  # fmt: skip
    opts = applying.built[0].opts
    assert (opts.agent.name, opts.agent.model, opts.timeout) == ("copilot", "gpt-5", 90.0)
    assert opts.interactive and opts.optional_letters and opts.force and not opts.rebuild
    assert opts.essays
    assert run_apply(applying, "2") == 0
    assert applying.built[1].opts.essays is False


def test_apply_essays_only_redrafts_a_ready_jobs_essays_without_rebuild(applying, capsys):
    with JobDB(applying.db) as db:
        db.mark_ready(1, "1_Acme_MLEngineer")
    assert run_apply(applying, "1", "2", "--essays-only") == 0
    assert [b.row["id"] for b in applying.built] == [1, 2]  # a new job's failed build too
    opts = applying.built[0].opts
    assert opts.essays_only and not opts.rebuild


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["1", "--essays-only", "--rebuild"], "--essays-only keeps the resume and letter"),
        (["--top", "2", "--essays-only"], "--essays-only redrafts the essays of jobs you name"),
    ],
)
def test_apply_essays_only_refuses_rebuild_and_top(applying, capsys, argv, message):
    assert run_apply(applying, *argv) == 2
    assert message in capsys.readouterr().out and applying.built == []


def test_apply_dry_run_says_essays_only_redrafts_the_essays(applying, capsys):
    with JobDB(applying.db) as db:
        db.mark_ready(1, "1_Acme_MLEngineer")
    assert run_apply(applying, "1", "--essays-only", "--dry-run") == 0
    out = capsys.readouterr().out
    line = "  #1 Acme — ML Engineer -> 1_Acme_MLEngineer (essays only, reusing its documents)"
    assert line in out
    assert applying.built == []


def test_add_takes_the_packet_flags_too():
    args = cli.build_parser().parse_args(["add", "https://acme/jobs/1", "--essays"])
    assert args.essays is True


def test_apply_stops_cleanly_on_ctrl_c(applying, monkeypatch, capsys):
    from job_pipeline import apply

    def interrupted(*a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(apply, "build", interrupted)
    assert run_apply(applying, "1", "2") == 130
    assert capsys.readouterr().out.rstrip().endswith("Stopped.")


@pytest.mark.parametrize(("extra", "held"), [([], True), (["--interactive"], False)])
def test_apply_holds_hangup_interrupts_for_a_whole_headless_run(applying, monkeypatch, extra, held):
    """Interactive sessions share the terminal, and Ctrl+C there is the agent's to handle."""
    import contextlib

    from job_pipeline import agent, apply

    holding = []

    @contextlib.contextmanager
    def hangup_interrupts():
        holding.append(True)
        yield
        holding.pop()

    def fake_build(db, row, entry, **kw):
        applying.built.append(bool(holding))
        return apply.Outcome(row["id"], "built", apply.packet_for(row))

    monkeypatch.setattr(agent, "hangup_interrupts", hangup_interrupts)
    monkeypatch.setattr(apply, "build", fake_build)
    assert run_apply(applying, "1", "2", *extra) == 0
    assert applying.built == [held, held] and holding == []


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM handling is POSIX-only")
def test_apply_stops_cleanly_on_sigterm_before_the_agent_runs(applying, monkeypatch, capsys):
    """A kill (or an SSH drop) while the posting is read, not only while the agent runs, ends
    like Ctrl+C: build()'s cleanup runs, so no stale .lock is left behind."""
    import signal

    from job_pipeline import apply, posting
    from job_pipeline.agent import RunResult
    from job_pipeline.posting import Posting

    def killed_while_reading(row, entry):
        os.kill(os.getpid(), signal.SIGTERM)
        return Posting("Build agents for customers in Python. " * 10, None, "page")

    ran = []

    def headless(self, spec, prompt, cwd, log_dir, timeout):
        ran.append(cwd)
        return RunResult(1, False, "", "the agent must not run")

    monkeypatch.setattr(apply, "build", applying.real_build)
    monkeypatch.setattr(posting, "read", killed_while_reading)
    monkeypatch.setattr(apply.Runner, "headless", headless)
    (applying.tmp / "resume" / "profile.md").write_text("Jane", encoding="utf-8")
    got = []

    def previous(sig, frame):  # stands in for whatever was there, and keeps pytest alive
        got.append(sig)

    old = signal.signal(signal.SIGTERM, previous)
    try:
        assert run_apply(applying, "1", "2") == 130
        assert signal.getsignal(signal.SIGTERM) is previous and got == []
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if old is None else old)
    assert capsys.readouterr().out.rstrip().endswith("Stopped.")
    assert ran == [] and not (cli.ROOT / "applications" / "1_Acme_MLEngineer" / ".lock").exists()
    with JobDB(applying.db) as db:
        assert {r["status"] for r in db.list()} == {"new"}


def test_apply_keeps_the_agent_out_of_the_servers_own_data(applying, monkeypatch):
    """Every build's runner denies the agent's sandbox the private roots of this project, and
    the database and prefs its --db and --prefs name."""
    from job_pipeline import apply, posting
    from job_pipeline.agent import RunResult
    from job_pipeline.posting import Posting

    seen = []

    def headless(self, spec, prompt, cwd, log_dir, timeout):
        seen.append((self.private, cwd))
        return RunResult(1, False, "", "stop here")

    monkeypatch.setattr(apply, "build", applying.real_build)
    text = "Build agents for customers in Python. " * 10
    monkeypatch.setattr(posting, "read", lambda row, entry: Posting(text, None, "page"))
    monkeypatch.setattr(apply.Runner, "headless", headless)
    (applying.tmp / "resume" / "profile.md").write_text("Jane", encoding="utf-8")
    prefs = applying.tmp / "elsewhere" / "prefs.yaml"
    prefs.parent.mkdir()
    prefs.write_text("", encoding="utf-8")
    cli.main(["apply", "1", "--db", str(applying.db), "--prefs", str(prefs),
              "--sources", str(applying.tmp / "sources.yaml")])  # fmt: skip
    (private, cwd), *_ = seen
    assert private == (*apply.private_roots(cli.ROOT), *apply.database_files(applying.db), prefs)
    assert cwd == apply.applications_root(cli.ROOT) / "1_Acme_MLEngineer"


def test_apply_builds_packets_end_to_end_with_a_fake_agent(applying, monkeypatch, capsys):
    import re
    import zipfile

    from job_pipeline import apply, posting
    from job_pipeline.agent import RunResult
    from job_pipeline.posting import Posting

    monkeypatch.setattr(apply, "build", applying.real_build)
    text = "Build agents for customers in Python. " * 10
    monkeypatch.setattr(posting, "read", lambda row, entry: Posting(text, None, "page"))
    ns = "http://schemas.openxmlformats.org"
    package = {  # a minimal valid .docx
        "[Content_Types].xml": f'<Types xmlns="{ns}/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.'
        'openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{ns}/package/2006/relationships">'
        f'<Relationship Id="rId1" Target="word/document.xml" Type="{ns}/officeDocument/2006/'
        'relationships/officeDocument"/></Relationships>',
        "word/document.xml": f'<w:document xmlns:w="{ns}/wordprocessingml/2006/main">'
        "<w:body/></w:document>",
    }

    def headless(self, spec, prompt, cwd, log_dir, timeout):
        if cwd.name.startswith("1_"):  # job 2's agent saves nothing
            output = re.search(r"Save the result as exactly `([^`]+)`", prompt).group(1)
            with zipfile.ZipFile(cwd / output, "w") as z:
                for name, xml in package.items():
                    z.writestr(name, xml)
        return RunResult(0, False, "Done.", "")

    monkeypatch.setattr(apply.Runner, "headless", headless)
    (applying.tmp / "resume" / "profile.md").write_text("Jane", encoding="utf-8")
    assert run_apply(applying, "1", "2") == 1
    out = capsys.readouterr().out
    assert "  ✓ #1 Acme — ML Engineer -> 1_Acme_MLEngineer · review 1 item in notes.md\n" in out
    assert "  ✗ #2 Zeta — Forward Deployed Engineer: the agent didn't save " in out
    with JobDB(applying.db) as db:
        assert (db.get(1)["status"], db.get(1)["packet"]) == ("ready", "1_Acme_MLEngineer")
        assert db.get(2)["status"] == "new"
    packet = cli.ROOT / "applications" / "1_Acme_MLEngineer"
    assert (packet / "notes.md").is_file() and not (packet / "resume").exists()
    assert list((cli.ROOT / "runs").glob("*/backup/jobs-*.db"))  # backed up before marking


def test_update_help_says_applied_fills_in_todays_date(capsys):
    with pytest.raises(SystemExit):
        cli.main(["update", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--status applied fills in today when it's empty" in help_text


# --- apply --fill ---

PROFILE = "first_name: Ada\nlast_name: Lovelace\nemail: ada@example.com\n"


@pytest.fixture
def filling(applying, monkeypatch):
    """applying, plus jobs #3 and #4 on Acme's Greenhouse board (gh:acme:77, gh:acme:88),
    applicant.yaml in the project, a canned form for every board, and fill.run faked: it
    records each call (runs) and each tab (fills), and returns fill_results[url], else
    fill_result, for each tab. fill.shared is faked too: its browsers are in browsers, each
    recording what was done in it (log)."""
    from contextlib import contextmanager

    from job_pipeline import fill, posting
    from job_pipeline.forms import Field

    with JobDB(applying.db) as db:
        db.add(
            [
                Job(
                    "Acme",
                    "AI Engineer",
                    "https://acme/3",
                    source="greenhouse",
                    job_id="gh:acme:77",
                ),
                Job(
                    "Acme",
                    "Applied Scientist",
                    "https://acme/4",
                    source="greenhouse",
                    job_id="gh:acme:88",
                ),
            ],
            "2026-11-14",
        )
    (cli.ROOT / "applicant.yaml").write_text(PROFILE, encoding="utf-8")
    applying.fields = [
        Field("First Name", "short", True, "first_name"),
        Field("Resume/CV", "file", True, "resume"),
        Field("Cover Letter", "file", False, "cover_letter"),
        Field("Why Acme?", "long", True, "question_1"),
    ]
    applying.forms = []
    monkeypatch.setattr(fill, "check", lambda: None)

    def fake_form(board):
        applying.forms.append(board)
        return applying.fields

    monkeypatch.setattr(posting, "form", fake_form)
    applying.fills, applying.fill_result, applying.fill_results = [], fill.Result(), {}
    applying.runs = []

    def fake_run(tabs, **kw):
        built = [b.row["id"] for b in applying.built]
        applying.runs.append(SimpleNamespace(tabs=tabs, built=built, **kw))
        results = []
        for tab in tabs:
            applying.fills.append(SimpleNamespace(url=tab.url, plan=tab.plan, tab=tab, **kw))
            results.append(applying.fill_results.get(tab.url, applying.fill_result))
        return results

    monkeypatch.setattr(fill, "run", fake_run)
    applying.browsers = []
    applying.submit_blocked, applying.blocked_tries, applying.still_blocked = False, 0, 0

    @contextmanager
    def fake_shared(*, profile_dir, channel=None, **kw):
        log = []

        @contextmanager
        def no_submit():
            applying.submit_blocked = True
            yield
            applying.submit_blocked = False
            browser.blocked = applying.blocked_tries

        browser = SimpleNamespace(
            no_submit=no_submit, blocked=0, still_blocked=applying.still_blocked,
            listen=lambda: None,
            endpoint="ws://127.0.0.1:9/x", log=log, profile_dir=profile_dir,
            show=lambda url, until: (log.append(f"show {url}"), until(None)),
            wait=lambda: log.append("wait"),
        )  # fmt: skip
        applying.browsers.append(browser)
        yield browser
        log.append("closed")

    monkeypatch.setattr(fill, "shared", fake_shared)
    return applying


def packet_files(name, letter=True):
    folder = cli.ROOT / "applications" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}_Resume.docx").write_bytes(b"docx")
    if letter:
        (folder / f"{name}_Cover_Letter.docx").write_bytes(b"docx")
    return folder


def test_apply_fill_fills_a_ready_jobs_form_from_its_packet(filling, capsys):
    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    folder = packet_files("3_Acme_AIEngineer")
    assert run_apply(filling, "3", "--fill") == 0
    assert filling.built == []  # ready: filled straight away, not rebuilt
    [call] = filling.fills
    assert call.url == "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77"
    assert call.profile_dir == cli.ROOT / "browser-profile"
    assert {s.key: s.value for s in call.plan.steps} == {
        "first_name": "Ada",
        "resume": str(folder / "3_Acme_AIEngineer_Resume.docx"),
        "cover_letter": str(folder / "3_Acme_AIEngineer_Cover_Letter.docx"),
    }
    assert call.plan.left == [("Why Acme?", "yours to answer")]
    assert call.tab.heading.startswith(
        "  ↗ #3 Acme — AI Engineer: filling https://job-boards.greenhouse.io/embed/"
    )
    with JobDB(filling.db) as db:
        assert db.get(3)["status"] == "ready"  # the person submits, then marks it applied


def test_apply_fill_builds_a_new_job_first_then_fills_it(filling):
    packet_files("3_Acme_AIEngineer", letter=False)
    assert run_apply(filling, "3", "--fill") == 0
    assert [b.row["id"] for b in filling.built] == [3]
    [call] = filling.fills
    assert "cover_letter" not in {s.key for s in call.plan.steps}  # no letter in the packet


def test_apply_fill_does_not_fill_a_failed_build(filling):
    from job_pipeline import apply

    filling.results[3] = apply.Outcome(3, "failed", "3_Acme_AIEngineer", "the agent broke")
    assert run_apply(filling, "3", "--fill") == 1
    assert filling.fills == []


def test_apply_fill_returns_1_when_the_page_stopped_it(filling, capsys):
    from job_pipeline import fill

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    packet_files("3_Acme_AIEngineer")
    filling.fill_result = fill.Result(stopped="a CAPTCHA")
    assert run_apply(filling, "3", "--fill") == 1


def test_apply_fill_names_boards_it_cannot_fill(filling, capsys):
    with JobDB(filling.db) as db:
        db.mark_ready(1, "1_Acme_MLEngineer")  # make_db's job: no board id stored
    packet_files("1_Acme_MLEngineer")
    assert run_apply(filling, "1", "--fill") == 1
    assert filling.fills == []
    out = capsys.readouterr().out
    assert "--fill works on Greenhouse, Lever, Ashby and Workable forms" in out
    assert "--open" in out


def test_apply_names_the_packets_documents_after_the_applicant(filling):
    assert run_apply(filling, "1") == 0
    assert filling.built[0].person == "Ada Lovelace"  # from applicant.yaml


def test_apply_fill_uploads_documents_named_after_the_applicant(filling):
    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    folder = cli.ROOT / "applications" / "3_Acme_AIEngineer"
    folder.mkdir(parents=True)
    (folder / "Ada_Lovelace_Resume.docx").write_bytes(b"docx")
    (folder / "Ada_Lovelace_Cover_Letter.docx").write_bytes(b"docx")
    assert run_apply(filling, "3", "--fill") == 0
    [call] = filling.fills
    steps = {s.key: s.value for s in call.plan.steps}
    assert steps["resume"] == str(folder / "Ada_Lovelace_Resume.docx")
    assert steps["cover_letter"] == str(folder / "Ada_Lovelace_Cover_Letter.docx")


def test_apply_fill_needs_the_packets_resume(filling, capsys):
    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    (cli.ROOT / "applications" / "3_Acme_AIEngineer").mkdir(parents=True)
    assert run_apply(filling, "3", "--fill") == 1
    assert filling.fills == []
    assert "3_Acme_AIEngineer_Resume.docx isn't in its packet" in capsys.readouterr().out


GH = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token="


@pytest.mark.parametrize("kind", ["Resume", "Cover_Letter"])
def test_apply_fill_never_uploads_a_link(filling, tmp_path, make_link, kind):
    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    path = packet_files("3_Acme_AIEngineer") / f"3_Acme_AIEngineer_{kind}.docx"
    path.unlink()
    outside = tmp_path / "outside.docx"
    outside.write_bytes(b"docx")
    make_link(path, outside)
    run_apply(filling, "3", "--fill")
    uploads = [s.value for call in filling.fills for s in call.plan.steps]
    assert str(path) not in uploads
    assert len(filling.fills) == (0 if kind == "Resume" else 1)


def test_apply_fill_fills_several_jobs_in_tabs_of_one_browser(filling, capsys):
    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
        db.mark_ready(4, "4_Acme_AppliedScientist")
    packet_files("3_Acme_AIEngineer")
    packet_files("4_Acme_AppliedScientist")
    assert run_apply(filling, "4", "3", "--fill") == 0
    [run] = filling.runs  # one browser for both
    assert [t.url for t in run.tabs] == [GH + "88", GH + "77"]  # in the order given
    assert run.tabs[0].heading.startswith("  ↗ #4 Acme — Applied Scientist: filling ")
    assert run.tabs[1].heading.startswith("  ↗ #3 Acme — AI Engineer: filling ")


def test_apply_top_fill_builds_every_new_job_before_the_browser_opens(filling):
    packet_files("3_Acme_AIEngineer")  # what the (faked) builds would write
    packet_files("4_Acme_AppliedScientist")
    assert run_apply(filling, "--top", "4", "--company", "Acme", "--fill") == 1  # #1: no board
    built = sorted(b.row["id"] for b in filling.built)
    assert 3 in built and 4 in built
    [run] = filling.runs
    assert sorted(run.built) == built  # everything was built first
    assert sorted(t.url for t in run.tabs) == [GH + "77", GH + "88"]


def test_apply_fill_skips_a_failed_build_or_another_board_and_fills_the_rest(filling, capsys):
    from job_pipeline import apply

    with JobDB(filling.db) as db:
        db.mark_ready(1, "1_Acme_MLEngineer")  # make_db's job: no board id stored
    packet_files("1_Acme_MLEngineer")
    packet_files("4_Acme_AppliedScientist")  # what #4's (faked) build would write
    filling.results[3] = apply.Outcome(3, "failed", "3_Acme_AIEngineer", "the agent broke")
    assert run_apply(filling, "1", "3", "4", "--fill") == 1
    [run] = filling.runs
    assert [t.url for t in run.tabs] == [GH + "88"]
    out = capsys.readouterr().out
    assert "#1 Acme — ML Engineer: --fill works on Greenhouse" in out
    assert "✗ #3 Acme — AI Engineer: the agent broke" in out


def test_apply_fill_exits_1_when_one_tab_was_stopped(filling):
    from job_pipeline import fill

    for job_id, name in ((3, "3_Acme_AIEngineer"), (4, "4_Acme_AppliedScientist")):
        with JobDB(filling.db) as db:
            db.mark_ready(job_id, name)
        packet_files(name)
    filling.fill_results[GH + "77"] = fill.Result(stopped="a CAPTCHA")
    assert run_apply(filling, "3", "4", "--fill") == 1
    assert len(filling.fills) == 2  # the other tab was still filled


def test_apply_fill_opens_no_browser_when_nothing_can_be_filled(filling):
    from job_pipeline import apply

    filling.results[3] = apply.Outcome(3, "failed", "3_Acme_AIEngineer", "the agent broke")
    filling.results[4] = apply.Outcome(4, "failed", "4_Acme_AppliedScientist", "it broke")
    assert run_apply(filling, "3", "4", "--fill") == 1
    assert filling.runs == []


def test_apply_fill_exits_1_when_a_job_is_skipped(filling, capsys):
    with JobDB(filling.db) as db:
        db.update(3, status="applied")
    assert run_apply(filling, "3", "--fill") == 1
    assert filling.runs == []
    assert "status is applied" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["3", "--fill", "--open"],
        ["3", "--fill", "--dry-run"],
    ],
)
def test_apply_fill_takes_no_open_or_dry_run(filling, capsys, argv):
    assert run_apply(filling, *argv) == 2
    assert "--fill" in capsys.readouterr().out
    assert filling.built == [] and filling.fills == []


def test_apply_fill_needs_the_profile_and_playwright_before_building(filling, monkeypatch, capsys):
    from job_pipeline import fill

    (cli.ROOT / "applicant.yaml").unlink()
    assert run_apply(filling, "3", "--fill") == 2
    assert "applicant.yaml not found" in capsys.readouterr().out

    (cli.ROOT / "applicant.yaml").write_text(PROFILE, encoding="utf-8")

    def missing():
        raise fill.FillError("--fill needs Playwright: run `uv sync --extra fill`")

    monkeypatch.setattr(fill, "check", missing)
    assert run_apply(filling, "3", "--fill") == 2
    assert "error: --fill needs Playwright" in capsys.readouterr().out
    assert filling.built == [] and filling.fills == []


def test_apply_fill_reports_a_browser_that_will_not_start(filling, monkeypatch, capsys):
    from job_pipeline import fill

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    packet_files("3_Acme_AIEngineer")

    def no_browser(tabs, **kw):
        raise fill.FillError("couldn't start a browser (chrome: not found)")

    monkeypatch.setattr(fill, "run", no_browser)
    assert run_apply(filling, "3", "--fill") == 2
    assert "error: couldn't start a browser" in capsys.readouterr().out


def test_apply_fill_uses_the_browser_and_profile_from_the_environment(filling, monkeypatch):
    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    packet_files("3_Acme_AIEngineer")
    monkeypatch.setenv("JOB_PIPELINE_BROWSER", "msedge")
    monkeypatch.setenv("JOB_PIPELINE_BROWSER_PROFILE", "private/browser")
    monkeypatch.setenv("JOB_PIPELINE_APPLICANT", "private/me.yaml")
    (cli.ROOT / "private").mkdir()
    (cli.ROOT / "private" / "me.yaml").write_text(PROFILE, encoding="utf-8")
    assert run_apply(filling, "3", "--fill") == 0
    [call] = filling.fills
    assert (call.channel, call.profile_dir) == ("msedge", cli.ROOT / "private" / "browser")


# ---------------------------------------------------------------- apply --agent-fill


@pytest.mark.parametrize(
    "argv",
    [
        ["3", "--fill", "--agent-fill"],
        ["3", "--agent-fill", "--open"],
        ["3", "--agent-fill", "--dry-run"],
    ],
)
def test_apply_agent_fill_validates_flags(filling, capsys, argv):
    assert run_apply(filling, *argv) == 2
    out = capsys.readouterr().out
    assert "--agent-fill" in out or "use --fill or --agent-fill, not both" in out


def test_apply_agent_fill_rejects_copilot(filling, capsys):
    assert run_apply(filling, "3", "--agent-fill", "--llm", "copilot") == 2
    assert "--agent-fill runs Claude Code with Playwright MCP" in capsys.readouterr().out


def test_apply_agent_fill_fills_ready_job(filling, monkeypatch, capsys):
    from types import SimpleNamespace

    from job_pipeline import agent_fill

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    folder = packet_files("3_Acme_AIEngineer")

    agent_fill_calls = []

    def fake_run_agent_fill(url, person, resume, letter, answers, spec, log_dir, **kw):
        agent_fill_calls.append(
            SimpleNamespace(
                url=url,
                person=person,
                resume=resume,
                letter=letter,
                answers=answers,
                spec=spec,
                log_dir=log_dir,
                **kw,
            )
        )
        return agent_fill.AgentFillResult(stopped=None, output="Filled OK", success=True)

    monkeypatch.setattr(agent_fill, "run_agent_fill", fake_run_agent_fill)

    assert run_apply(filling, "3", "--agent-fill") == 0
    assert len(agent_fill_calls) == 1
    call = agent_fill_calls[0]
    assert call.url == "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77"
    assert call.person.first_name == "Ada"
    assert call.resume == folder / "3_Acme_AIEngineer_Resume.docx"
    assert "filled in visible browser" in capsys.readouterr().out


def test_apply_agent_fill_builds_new_job_reading_form_first(filling, monkeypatch, capsys):
    from job_pipeline import agent_fill

    agent_fill_calls = []

    def fake_run_agent_fill(url, person, resume, letter, answers, spec, log_dir, **kw):
        agent_fill_calls.append(url)
        return agent_fill.AgentFillResult(stopped=None, output="Filled OK", success=True)

    monkeypatch.setattr(agent_fill, "run_agent_fill", fake_run_agent_fill)

    packet_files("3_Acme_AIEngineer", letter=False)
    assert run_apply(filling, "3", "--agent-fill", "--essays") == 0
    assert [b.row["id"] for b in filling.built] == [3]
    assert filling.built[0].opts.agent_fill is True
    assert len(agent_fill_calls) == 1


def test_apply_agent_fill_skips_when_read_form_finds_ai_rule(filling, monkeypatch, capsys):
    from job_pipeline import apply

    filling.results[3] = apply.Outcome(
        3,
        "skipped",
        "3_Acme_AIEngineer",
        'the posting has a rule on applicants using AI: "Do not use AI".',
    )

    assert run_apply(filling, "3", "--agent-fill") == 0
    out = capsys.readouterr().out
    assert "the posting has a rule on applicants using AI" in out
    assert "skipped" in out


def test_apply_agent_fill_stops_on_blocker(filling, monkeypatch, capsys):
    from job_pipeline import agent_fill

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    packet_files("3_Acme_AIEngineer")

    def fake_run_agent_fill(url, person, resume, letter, answers, spec, log_dir, **kw):
        return agent_fill.AgentFillResult(
            stopped="a CAPTCHA (a bot check for you to complete)",
            output="Stopped",
            success=False,
        )

    monkeypatch.setattr(agent_fill, "run_agent_fill", fake_run_agent_fill)

    assert run_apply(filling, "3", "--agent-fill") == 1
    out = capsys.readouterr().out
    assert "stopped by a CAPTCHA" in out


@pytest.fixture
def reporting(filling, monkeypatch):
    """filling with job #3 ready and Claude Code faked: each run reports
    ns.report and exits with ns.returncode."""
    from job_pipeline import agent

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    filling.folder = packet_files("3_Acme_AIEngineer")
    filling.report, filling.returncode = "", 0
    monkeypatch.setattr(agent, "_exe", lambda name: name)
    monkeypatch.setattr(cli, "_terminal", lambda: False)

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None, idle=None):
        log_dir.mkdir(parents=True, exist_ok=True)
        return agent.RunResult(filling.returncode, False, filling.report, "")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    return filling


def test_apply_agent_fill_prints_the_agents_report_as_plain_text(reporting, capsys):
    reporting.report = (
        "\x1b[2JFilled: name, email\r\n\x1b]0;title\x07Left: visa sponsorship\n"
        "  \u2713 #9 Fake: ready\nRESUME STATUS: attached\n"
    )
    assert run_apply(reporting, "3", "--agent-fill") == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out and "title" not in out
    # each line marked, so none can pass for one of job-pipeline's own
    assert "    | Filled: name, email\n    | Left: visa sponsorship\n    |   \u2713 #9 Fake" in out
    assert "The agent's own account, not checked against the form" in out
    assert out.index("| Filled:") < out.index("ready for review and submit")


def test_apply_agent_fill_tells_of_a_blocked_submit_beside_the_agents_report(reporting, capsys):
    reporting.report = "Filled the name.\nRESUME STATUS: attached"
    reporting.blocked_tries = 1
    assert run_apply(reporting, "3", "--agent-fill") == 0
    out = capsys.readouterr().out
    assert "  ! #3 Acme — AI Engineer: the browser blocked 1 try to submit a form" in out
    assert "    | Filled the name." in out


def test_apply_agent_fill_says_where_a_long_report_is(reporting, capsys):
    lines = [f"Filled field {n}\x1b[0m" for n in range(200)]
    reporting.report = "\n".join([*lines, "RESUME STATUS: attached"])
    assert run_apply(reporting, "3", "--agent-fill") == 0
    out = capsys.readouterr().out
    report = reporting.folder / ".work" / "agent_fill" / "report.txt"
    assert str(report) in out and "Filled field 1" not in out
    assert "not checked against the form" in out
    text = report.read_text(encoding="utf-8")
    assert "Filled field 199\nRESUME STATUS: attached" in text and "\x1b" not in text


@pytest.mark.parametrize(
    ("status", "said"),
    [
        ("RESUME STATUS: not attached (refused)", "couldn't attach the resume"),
        ("Uploaded it, I think.", "didn't say whether the resume is attached"),
    ],
)
def test_apply_agent_fill_does_not_call_a_form_without_its_resume_ready(
    reporting, capsys, status, said
):
    reporting.report = f"Filled: name\n{status}"
    assert run_apply(reporting, "3", "--agent-fill") == 1
    out = capsys.readouterr().out
    assert said in out and "3_Acme_AIEngineer_Resume.docx" in out
    assert "ready for review" not in out
    assert f"    | {status}" in out
    assert reporting.browsers[0].log == ["wait", "closed"]  # still left for the person


def test_apply_agent_fill_says_when_the_form_had_no_resume_field(reporting, capsys):
    reporting.report = "Filled: name\nRESUME STATUS: no field"
    assert run_apply(reporting, "3", "--agent-fill") == 0
    assert "found no resume field" in capsys.readouterr().out


@pytest.mark.parametrize("why", ["stopped", "failed"])
def test_apply_agent_fill_prints_the_report_of_a_fill_that_did_not_finish(reporting, capsys, why):
    end = "STOPPED: sign-in" if why == "stopped" else "RESUME STATUS: attached"
    reporting.report, reporting.returncode = f"Filled: name\n{end}", int(why == "failed")
    assert run_apply(reporting, "3", "--agent-fill") == 1
    out = capsys.readouterr().out
    assert "    | Filled: name" in out and "ready for review" not in out


SIGN_IN = "a sign-in or account step"


@pytest.fixture
def several(filling, monkeypatch):
    """filling with run_agent_fill faked: it answers from ns.stopped[url] (a list of blockers, one a
    run) and records each run as (url, jobs built by then, endpoint, resumed) in ns.agent_runs."""
    from job_pipeline import agent_fill

    filling.agent_runs, filling.stopped = [], {}

    def fake_run_agent_fill(url, person, resume, letter, answers, spec, log_dir, **kw):
        built = [b.row["id"] for b in filling.built]
        filling.agent_runs.append((url[-2:], built, kw.get("endpoint"), kw.get("resumed")))
        assert "closed" not in filling.browsers[-1].log
        assert filling.submit_blocked  # for every run, the ones after a blocker too
        assert kw["idle"] is filling.browsers[-1].listen
        why = filling.stopped.get(url[-2:]) or [None]
        stopped = why.pop(0)
        if isinstance(stopped, Exception):
            raise stopped
        return agent_fill.AgentFillResult(stopped, "", success=stopped is None)

    monkeypatch.setattr(agent_fill, "run_agent_fill", fake_run_agent_fill)
    return filling


@pytest.mark.parametrize("argv", [["3", "4"], ["--top", "2"]])
def test_apply_agent_fill_fills_several_jobs_once_all_are_built(several, capsys, argv):
    if argv[0] == "--top":
        with JobDB(several.db) as db:
            db.update(1, status="skipped")
            db.update(2, status="skipped")
    packet_files("3_Acme_AIEngineer")
    packet_files("4_Acme_AppliedScientist")
    assert run_apply(several, *argv, "--agent-fill") == 0
    ws = "ws://127.0.0.1:9/x"
    runs = sorted(several.agent_runs)
    assert [(url, sorted(built), end) for url, built, end, _ in runs] == [
        ("77", [3, 4], ws),
        ("88", [3, 4], ws),
    ]
    [browser] = several.browsers  # one window, left open for the person after the last form
    assert browser.log == ["wait", "closed"]
    assert browser.profile_dir == cli.ROOT / "browser-profile"
    out = capsys.readouterr().out
    assert out.count("filled in visible browser") == 2
    assert "Close the browser when you're done" in out


def test_apply_agent_fill_leaves_one_jobs_form_open_for_the_person(several, capsys):
    """The agent's own browser closes when its run ends, and the filled form with it."""
    ready(several, 3, "3_Acme_AIEngineer")
    assert run_apply(several, "3", "--agent-fill") == 0
    assert several.agent_runs == [("77", [], "ws://127.0.0.1:9/x", None)]
    [browser] = several.browsers
    assert browser.log == ["wait", "closed"]
    assert "Close the browser when you're done" in capsys.readouterr().out


def ready(ns, job_id, name, resume=True):
    with JobDB(ns.db) as db:
        db.mark_ready(job_id, name)
    folder = packet_files(name)
    if not resume:
        (folder / f"{name}_Resume.docx").unlink()
    return folder


@pytest.mark.parametrize("why", ["failed", "no resume", "blocker", "ruled build", "ruled read",
                                 "agent error"])  # fmt: skip
def test_apply_agent_fill_goes_on_past_a_job_it_cannot_fill(several, monkeypatch, capsys, why):
    from job_pipeline import agent_fill, apply

    name = "3_Acme_AIEngineer"
    ready(several, 4, "4_Acme_AppliedScientist")
    if why in ("failed", "ruled build"):
        status = "failed" if why == "failed" else "skipped"
        several.results[3] = apply.Outcome(3, status, name, f"the reason: {why}")
        said = f"the reason: {why}"
    elif why == "no resume":
        ready(several, 3, name, resume=False)
        said = "isn't in its packet"
    elif why == "blocker":
        ready(several, 3, name)
        several.stopped["77"] = [SIGN_IN]
        said = f"stopped by {SIGN_IN}"
    elif why == "agent error":
        ready(several, 3, name)
        several.stopped["77"] = [OSError("claude went away")]
        said = "claude went away"
    else:
        folder = ready(several, 3, name)
        (folder / "notes.md").write_text("The application form wasn't read.", encoding="utf-8")

        def fake_read_form(url, spec, log_dir, **kw):
            assert several.browsers == []  # the shared browser would hold the profile
            return [], "Do not use AI to complete this application.", None

        monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
        said = "a rule on applicants using AI"
    monkeypatch.setattr(cli, "_terminal", lambda: False)
    assert run_apply(several, "3", "4", "--agent-fill") == 1
    filled = {"77", "88"} if why in ("blocker", "agent error") else {"88"}
    assert {run[0] for run in several.agent_runs} == filled
    out = capsys.readouterr().out
    assert said in out
    assert "Applied Scientist: filled in visible browser" in out
    assert "AI Engineer: filled in visible browser" not in out
    assert several.browsers[0].log == ["wait", "closed"]


def test_apply_agent_fill_tells_the_person_of_a_submit_it_blocked(several, capsys):
    ready(several, 3, "3_Acme_AIEngineer")
    several.blocked_tries = 2
    several.still_blocked = 1
    assert run_apply(several, "3", "--agent-fill") == 0
    out = capsys.readouterr().out
    assert "blocked 2 tries to submit a form while the agent worked" in out
    assert "still blocked in 1 tab: if Submit does nothing there, reload the page" in out


def test_apply_agent_fill_says_nothing_of_blocked_submits_without_one(several, capsys):
    ready(several, 3, "3_Acme_AIEngineer")
    assert run_apply(several, "3", "--agent-fill") == 0
    out = capsys.readouterr().out
    assert "tries" not in out and "still blocked" not in out


def test_apply_agent_fill_never_runs_the_agent_where_submitting_cannot_be_blocked(
    several, monkeypatch, capsys
):
    from contextlib import contextmanager

    from job_pipeline import fill

    shared = fill.shared

    @contextmanager
    def unblockable(**kw):
        with shared(**kw) as browser:

            @contextmanager
            def no_submit():
                raise fill.FillError("couldn't block submitting in 1 of the browser's tabs")
                yield

            browser.no_submit = no_submit
            yield browser

    monkeypatch.setattr(fill, "shared", unblockable)
    ready(several, 3, "3_Acme_AIEngineer")
    assert run_apply(several, "3", "--agent-fill") == 1
    assert several.agent_runs == []
    assert several.browsers[0].log == ["wait", "closed"]  # forms filled before stay open
    assert "couldn't block submitting" in capsys.readouterr().out


def test_apply_agent_fill_clears_a_blocker_in_the_browser_the_forms_share(several, monkeypatch):
    from job_pipeline import fill

    ready(several, 3, "3_Acme_AIEngineer")
    ready(several, 4, "4_Acme_AppliedScientist")
    several.stopped["77"] = [SIGN_IN, None]
    monkeypatch.setattr(cli, "_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda q="": "")
    monkeypatch.setattr(fill, "hold", lambda *a, **kw: pytest.fail("a second browser"))
    assert run_apply(several, "3", "4", "--agent-fill") == 0
    assert [(run[0], run[3]) for run in several.agent_runs] == [
        ("77", None), ("77", SIGN_IN), ("88", None),
    ]  # fmt: skip
    shown, *rest = several.browsers[0].log
    assert shown.startswith("show https://") and shown.endswith("77")
    assert rest == ["wait", "closed"]


@pytest.mark.parametrize("ids", [["3"], ["3", "4"]])
def test_apply_agent_fill_needs_playwright_before_it_builds(several, monkeypatch, capsys, ids):
    from job_pipeline import fill

    def missing():
        raise fill.FillError("--fill needs Playwright: run `uv sync --extra fill`")

    monkeypatch.setattr(fill, "check", missing)
    assert run_apply(several, *ids, "--agent-fill") == 2
    assert several.built == [] and several.agent_runs == []
    assert "uv sync --extra fill" in capsys.readouterr().out


@pytest.fixture
def blocked(filling, monkeypatch):
    """filling with job #3 ready, a terminal whose answers are ns.answers (Enter by default),
    fill.hold faked (each call recorded in ns.holds), and the agent fill stopping on a sign-in
    ns.stops times before it fills (each call recorded in ns.agent_runs)."""
    from job_pipeline import agent_fill, fill

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    packet_files("3_Acme_AIEngineer")
    filling.answers, filling.holds, filling.agent_runs, filling.stops = [], [], [], 1
    monkeypatch.setattr(cli, "_terminal", lambda: True)
    monkeypatch.setattr(
        "builtins.input", lambda q="": filling.answers.pop(0) if filling.answers else ""
    )

    def fake_hold(url, *, profile_dir, channel=None, until, **kw):
        filling.holds.append(SimpleNamespace(url=url, profile_dir=profile_dir, channel=channel))
        until(None)

    monkeypatch.setattr(fill, "hold", fake_hold)

    def fake_run_agent_fill(url, person, resume, letter, answers, spec, log_dir, **kw):
        filling.agent_runs.append(kw)
        if len(filling.agent_runs) <= filling.stops:
            return agent_fill.AgentFillResult(stopped=SIGN_IN, output="STOPPED", success=False)
        return agent_fill.AgentFillResult(stopped=None, output="Filled OK", success=True)

    monkeypatch.setattr(agent_fill, "run_agent_fill", fake_run_agent_fill)
    return filling


def shows(ns):
    """The forms opened for the person in the browser the forms share."""
    return [line for browser in ns.browsers for line in browser.log if line.startswith("show ")]


def test_apply_agent_fill_resumes_after_the_person_clears_a_blocker(blocked, capsys):
    assert run_apply(blocked, "3", "--agent-fill") == 0
    # the person got the form in the agent's own browser, then the agent ran again
    [browser] = blocked.browsers
    url = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77"
    assert browser.log == [f"show {url}", "wait", "closed"]
    assert browser.profile_dir == cli.ROOT / "browser-profile"
    first, second = blocked.agent_runs
    assert first.get("resumed") is None and second["resumed"] == SIGN_IN
    assert second["user_data_dir"] == cli.ROOT / "browser-profile"
    out = capsys.readouterr().out
    assert f"stopped by {SIGN_IN}" in out
    assert "filled in visible browser" in out


def test_apply_agent_fill_stops_when_the_person_says_so(blocked, capsys):
    blocked.answers = ["q"]
    assert run_apply(blocked, "3", "--agent-fill") == 1
    assert len(shows(blocked)) == 1 and len(blocked.agent_runs) == 1


@pytest.mark.parametrize("blocker", agent_fill.NOT_CLEARABLE)
def test_apply_agent_fill_does_not_hand_over_what_a_person_cannot_clear(several, capsys, blocker):
    ready(several, 3, "3_Acme_AIEngineer")
    several.stopped["77"] = [blocker]
    assert run_apply(several, "3", "--agent-fill") == 1
    assert shows(several) == [] and len(several.agent_runs) == 1
    out = capsys.readouterr().out
    assert blocker in out and "filled in visible browser" not in out


def test_apply_agent_fill_gives_up_after_handing_over_a_few_times(blocked, capsys):
    from job_pipeline import agent_fill

    blocked.stops = 99
    assert run_apply(blocked, "3", "--agent-fill") == 1
    assert len(shows(blocked)) == agent_fill.MAX_HANDOVERS
    assert len(blocked.agent_runs) == agent_fill.MAX_HANDOVERS + 1
    assert "finish the form yourself" in capsys.readouterr().out


def test_apply_agent_fill_does_not_wait_outside_a_terminal(blocked, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_terminal", lambda: False)
    assert run_apply(blocked, "3", "--agent-fill") == 1
    assert shows(blocked) == [] and len(blocked.agent_runs) == 1
    assert "in a terminal" in capsys.readouterr().out


def test_apply_agent_fill_reports_a_browser_that_will_not_start_for_the_person(
    blocked, monkeypatch, capsys
):
    from job_pipeline import agent_fill, fill

    def no_browser(url, **kw):
        raise fill.FillError("couldn't start a browser (chrome: not found)")

    monkeypatch.setattr(fill, "hold", no_browser)
    unread_form_packet("3_Acme_AIEngineer")
    monkeypatch.setattr(agent_fill, "read_form", lambda *a, **kw: ([], "", SIGN_IN))
    assert run_apply(blocked, "3", "--agent-fill") == 1
    assert "error: couldn't start a browser" in capsys.readouterr().out
    assert blocked.agent_runs == []


def test_apply_agent_fill_resumes_reading_the_form_after_a_blocker(blocked, monkeypatch):
    from job_pipeline import agent_fill

    folder = cli.ROOT / "applications" / "3_Acme_AIEngineer"
    (folder / "notes.md").write_text("The application form wasn't read.", encoding="utf-8")
    reads = []

    def fake_read_form(url, spec, log_dir, **kw):
        reads.append(kw)
        if len(reads) == 1:
            return [], "", "a verification code"
        return [], "Apply here.", None

    monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
    blocked.stops = 0
    assert run_apply(blocked, "3", "--agent-fill") == 0
    assert [r.get("resumed") for r in reads] == [None, "a verification code"]
    assert len(blocked.holds) == 1 and len(blocked.agent_runs) == 1


def test_apply_agent_fill_builds_with_the_fill_steps_browser_and_profile(filling, monkeypatch):
    from job_pipeline import agent_fill

    monkeypatch.setenv("JOB_PIPELINE_BROWSER", "msedge")
    monkeypatch.setenv("JOB_PIPELINE_BROWSER_PROFILE", "private/browser")
    filled = agent_fill.AgentFillResult(None, "Filled OK", True)
    monkeypatch.setattr(agent_fill, "run_agent_fill", lambda *a, **kw: filled)
    packet_files("3_Acme_AIEngineer")
    assert run_apply(filling, "3", "--agent-fill") == 0
    [build] = filling.built
    assert build.opts.agent_fill
    assert build.opts.browser_channel == "msedge"
    assert build.opts.browser_profile == cli.ROOT / "private" / "browser"


def test_apply_agent_fill_hands_over_a_blocker_the_builds_read_stopped_on(
    blocked, monkeypatch, capsys
):
    """A new job whose read during the build stopped on a sign-in: the build leaves the form
    unread, and the fill step reads it again, handing the sign-in to the person first."""
    from job_pipeline import agent_fill, apply

    real_build = apply.build  # the fixture's fake: records the call and says built

    def build_leaving_it_unread(db, row, entry, **kw):
        out = real_build(db, row, entry, **kw)
        unread_form_packet(out.packet)
        return out

    monkeypatch.setattr(apply, "build", build_leaving_it_unread)
    reads = []

    def fake_read_form(url, spec, log_dir, **kw):
        reads.append(kw)
        return ([], "", SIGN_IN) if len(reads) == 1 else ([], "Apply here.", None)

    monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
    blocked.stops = 0
    assert run_apply(blocked, "4", "--agent-fill") == 0  # job 4 is new: built first
    assert len(blocked.built) == 1
    assert [r.get("resumed") for r in reads] == [None, SIGN_IN]
    assert {r["user_data_dir"] for r in reads} == {cli.ROOT / "browser-profile"}
    [hold] = blocked.holds
    assert hold.profile_dir == cli.ROOT / "browser-profile"
    assert len(blocked.agent_runs) == 1


def unread_form_packet(name):
    """A ready packet whose notes say the form wasn't read, so --agent-fill reads it first."""
    folder = packet_files(name)
    (folder / "notes.md").write_text(
        "The application form wasn't read: check the apply page for questions.\n",
        encoding="utf-8",
    )
    return folder


def test_apply_agent_fill_gives_its_read_and_its_fill_the_accounts_spend(
    blocked, own_key_capped, monkeypatch
):
    from job_pipeline import agent_fill

    unread_form_packet("3_Acme_AIEngineer")
    blocked.stops, reads = 0, []
    monkeypatch.setattr(
        agent_fill, "read_form", lambda *a, **kw: reads.append(kw) or ([], "page", None)
    )
    assert run_apply(blocked, "3", "--agent-fill") == 0
    for [run] in (reads, blocked.agent_runs):
        assert run["spend"].ledger.path == own_key_capped.ledger().path


def test_apply_agent_fill_records_an_ai_rule_on_a_form_it_had_to_read(filling, monkeypatch, capsys):
    from job_pipeline import agent_fill

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    unread_form_packet("3_Acme_AIEngineer")
    page = "Apply to Acme.\nAI-generated applications will be rejected.\n"
    monkeypatch.setattr(agent_fill, "read_form", lambda *a, **kw: ([], page, None))

    def no_fill(*a, **kw):
        raise AssertionError("must not fill a form with a rule on applicants using AI")

    monkeypatch.setattr(agent_fill, "run_agent_fill", no_fill)

    assert run_apply(filling, "3", "--agent-fill") == 1
    out = capsys.readouterr().out
    assert '"AI-generated applications will be rejected."' in out
    assert "recorded on the job" in out
    with JobDB(filling.db) as db:
        row = db.get(3)
    assert row["ai_rule"] == "AI-generated applications will be rejected."
    assert row["status"] == "ready"
    assert cli.main(["list", "--db", str(filling.db)]) == 0
    [line] = [x for x in capsys.readouterr().out.splitlines() if x.startswith(f"{3:>5}")]
    assert line.endswith(" · AI rule")


def test_apply_agent_fill_still_stops_when_the_rule_cannot_be_recorded(
    filling, monkeypatch, capsys
):
    from job_pipeline import agent_fill
    from job_pipeline.db import DBError

    with JobDB(filling.db) as db:
        db.mark_ready(3, "3_Acme_AIEngineer")
    unread_form_packet("3_Acme_AIEngineer")
    page = "AI-generated applications will be rejected."
    monkeypatch.setattr(agent_fill, "read_form", lambda *a, **kw: ([], page, None))
    monkeypatch.setattr(agent_fill, "run_agent_fill", lambda *a, **kw: 1 / 0)

    def locked(self, job_id, rule):
        raise DBError("database is locked")

    monkeypatch.setattr(JobDB, "set_ai_rule", locked)
    assert run_apply(filling, "3", "--agent-fill") == 1
    out = capsys.readouterr().out
    assert '"AI-generated applications will be rejected."' in out
    assert "couldn't record it: database is locked" in out


def test_apply_dry_run_says_a_job_with_a_recorded_ai_rule_is_skipped_unless_forced(
    applying, capsys
):
    with JobDB(applying.db) as db:
        db.set_ai_rule(2, "Do not use AI")
        db.mark_ready(1, "1_Acme_MLEngineer")
        db.set_ai_rule(1, "No AI-written applications")
    assert run_apply(applying, "2", "--dry-run") == 0
    out = capsys.readouterr().out
    assert (
        "  - #2 Zeta — Forward Deployed Engineer: skipped unless --force: last checked, the "
        'posting had a rule on applicants using AI ("Do not use AI")'
    ) in out
    assert "-> 2_Zeta" not in out
    assert "Dry run: would build 0 packets" in out

    assert run_apply(applying, "2", "--dry-run", "--force") == 0
    out = capsys.readouterr().out
    assert "  #2 Zeta — Forward Deployed Engineer -> 2_Zeta_ForwardDeployedEngineer " in out
    assert '--force builds it despite its rule on applicants using AI ("Do not use AI")' in out

    assert run_apply(applying, "1", "--dry-run", "--essays-only", "--force") == 0
    out = capsys.readouterr().out
    assert (
        "  - #1 Acme — ML Engineer: skipped: last checked, the posting had a rule on applicants "
        'using AI ("No AI-written applications"), and essays are never drafted under one'
    ) in out
    assert applying.built == []


# --- --account: the command line on one ui account's own files ---


def make_account(root, email, jobs):
    """A ui account under root/profiles with these jobs in its own database."""
    from job_pipeline import accounts

    paths = accounts.own_paths(root / "profiles", {"email": email})
    paths.prepare()
    with JobDB(paths.db) as db:
        db.add(jobs, "2026-11-14")
    return paths


def upload_resume(paths):
    """The resume an account uploaded in Setup, as the survey saves it."""
    paths.onboarding.mkdir(parents=True, exist_ok=True)
    (paths.onboarding / "resume.docx").write_bytes(b"PK")
    answers = {"answers": {"resume": {"file": "resume.docx", "name": "Me.docx"}}, "suggested": None}
    (paths.onboarding / "answers.json").write_text(json.dumps(answers), encoding="utf-8")


def test_list_and_update_work_on_the_named_accounts_files(capsys, empty_prefs):
    pat = make_account(cli.ROOT, "pat@example.com", [Job("Acme", "ML Engineer", "https://acme/1")])
    make_account(cli.ROOT, "sam@example.com", [Job("Zeta", "Sams Job", "https://zeta/1")])
    server = make_db(cli.ROOT)  # the server's own default database
    assert cli.main(["list", "--account", "Pat@Example.com"]) == 0
    out = capsys.readouterr().out
    assert "ML Engineer" in out and "Sams Job" not in out and "Forward Deployed" not in out
    assert cli.main(["update", "1", "--account", "pat@example.com", "--status", "applied"]) == 0
    with JobDB(pat.db) as db:
        assert db.get(1)["status"] == "applied"
    with JobDB(server) as db:
        assert {r["status"] for r in db.list()} == {"new"}
    assert list((pat.runs / date.today().isoformat() / "backup").glob("jobs-*.db"))
    assert not (cli.ROOT / "runs").exists()
    # The run's settings last only for that command.
    assert "JOB_PIPELINE_DB" not in os.environ and "JOB_PIPELINE_RUNS" not in os.environ
    assert os.environ["JOB_PIPELINE_PREFS"] == str(empty_prefs)


def test_an_account_ranks_and_exports_with_its_own_prefs(tmp_path, capsys):
    pat = make_account(cli.ROOT, "pat@example.com", [Job("Acme", "ML Engineer", "https://acme/1")])
    pat.prefs.write_text("rank: [nonsense\n", encoding="utf-8")
    assert cli.main(["export", str(tmp_path / "x.csv"), "--account", "pat@example.com"]) == 2
    assert "prefs.yaml" in capsys.readouterr().out
    pat.prefs.write_text("", encoding="utf-8")
    assert cli.main(["export", str(tmp_path / "x.csv"), "--account", "pat@example.com"]) == 0
    assert "ML Engineer" in (tmp_path / "x.csv").read_text(encoding="utf-8")


def test_scan_adds_to_the_accounts_database_and_leaves_the_shared_checklist(project):
    pat = make_account(project, "pat@example.com", [])
    assert run(project, "scan", "--account", "pat@example.com") == 0
    with JobDB(pat.db) as db:
        assert len(db.list()) == 2
    assert not (project / "jobs.db").exists()
    assert "- [ ] Acme" in (project / "companies.md").read_text(encoding="utf-8")
    assert (pat.runs / date.today().isoformat() / "Acme.json").is_file()


def test_scan_for_an_account_looks_for_its_survey_titles_like_the_ui(project, capsys):
    pat = make_account(project, "pat@example.com", [])
    assert run(project, "scan", "--account", "pat@example.com", "--dry-run") == 0
    assert f"setup survey at {pat.onboarding} yet" in capsys.readouterr().out


def test_an_unknown_account_is_refused_and_nothing_is_made(project, capsys):
    assert run(project, "scan", "--account", "nobody@example.com") == 2
    assert cli.main(["list", "--account", "nobody@example.com"]) == 2
    out = capsys.readouterr().out
    assert "error: No account for nobody@example.com" in out
    assert not (project / "profiles").exists() and not (project / "jobs.db").exists()
    assert not (project / "runs").exists()


def test_account_with_db_or_prefs_is_refused(tmp_path, capsys):
    make_account(cli.ROOT, "pat@example.com", [])
    assert cli.main(["list", "--account", "pat@example.com", "--db", str(tmp_path / "x.db")]) == 2
    assert cli.main(["list", "--account", "pat@example.com", "--prefs", "p.yaml"]) == 2
    out = capsys.readouterr().out
    assert out.count("--account uses the account's own database and prefs") == 2
    assert not (tmp_path / "x.db").exists()


def test_apply_builds_into_the_accounts_packets_from_its_uploaded_resume(applying):
    pat = make_account(cli.ROOT, "pat@example.com", [Job("Acme", "ML Engineer", "https://acme/1")])
    upload_resume(pat)
    sources = str(applying.tmp / "sources.yaml")
    assert cli.main(["apply", "1", "--account", "pat@example.com", "--sources", sources]) == 0
    (kw,) = applying.built
    assert kw.row["url"] == "https://acme/1"
    assert kw.applications == pat.applications
    assert kw.resume_dir == pat.resume  # its own resume/, never the server's
    assert kw.opts.resume_links is False  # and, once it has one, not what links there lead to
    assert kw.survey.folder == pat.onboarding  # which it hasn't got: so its Setup uploads
    # its agent can't read the server's own database and runs, nor its own
    for path in (cli.ROOT / "jobs.db", cli.ROOT / "runs", pat.db, pat.runs):
        assert path in kw.runner.private
    assert os.environ["JOB_PIPELINE_RESUME_DIR"] == str(applying.tmp / "resume")  # restored


def test_apply_from_your_own_resume_folder_follows_its_links(applying):
    assert run_apply(applying, "1") == 0
    (kw,) = applying.built
    assert kw.opts.resume_links is True


def test_apply_for_an_account_without_a_resume_builds_nothing(applying, capsys):
    make_account(cli.ROOT, "pat@example.com", [Job("Acme", "ML Engineer", "https://acme/1")])
    sources = str(applying.tmp / "sources.yaml")
    assert cli.main(["apply", "1", "--account", "pat@example.com", "--sources", sources]) == 2
    out = capsys.readouterr().out
    assert "nothing to write your resume from: add your experiences in Profile" in out
    assert applying.built == []


def test_accounts_lists_each_account_with_its_jobs_and_last_activity(capsys):
    make_account(cli.ROOT, "pat@example.com", [Job("Acme", "A", "https://acme/1"),
                                               Job("Acme", "B", "https://acme/2")])  # fmt: skip
    old = cli.ROOT / "profiles" / ("0" * 64) / "onboarding" / "answers.json"
    old.parent.mkdir(parents=True)
    old.write_text("{}", encoding="utf-8")
    os.utime(old, (1_000_000_000, 1_000_000_000))  # used long ago: listed after pat
    assert cli.main(["accounts"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("pat@example.com") and "2 jobs" in lines[0]
    assert f"last active {date.today().isoformat()}" in lines[0]
    assert lines[1].startswith("(not recorded)") and "no database" in lines[1]
    assert lines[1].endswith("0" * 64)
    assert lines[2] == f"2 accounts in {cli.ROOT / 'profiles'}"


def test_accounts_with_none_says_so(capsys):
    assert cli.main(["accounts"]) == 0
    assert capsys.readouterr().out == f"No accounts in {cli.ROOT / 'profiles'}\n"
    assert not (cli.ROOT / "profiles").exists()


def test_secret_key_prints_a_new_key_for_own_ai_keys(capsys):
    from job_pipeline import accounts

    assert cli.main(["secret-key"]) == 0
    key = capsys.readouterr().out.strip()
    accounts.Credential(Path("."), key)  # a valid secret
    assert cli.main(["secret-key"]) == 0
    assert capsys.readouterr().out.strip() != key


# --- update: correcting what a scan got wrong ---


def test_update_corrects_scanned_fields(tmp_path):
    path = make_db(tmp_path)
    argv = [
        "--title", "Applied ML Engineer",
        "--company", "Acme Labs",
        "--url", "https://acme.example/jobs/9",
        "--pay", "$120k-$150k/year",
        "--materials", "Resume, Cover Letter (optional)",
        "--deadline", "2026-12-01",
        "--workplace", "remote",
        "--locations", "Boston, MA; Remote",
        "--countries", "us; ca",
        "--mission", "4",
        "--balance", "-1",
        "--culture", "",
        "--learned-via", "a friend",
    ]  # fmt: skip
    assert update(path, 1, *argv) == 0
    with JobDB(path) as db:
        row = db.get(1)
    assert row["title"] == "Applied ML Engineer"
    assert row["company"] == "Acme Labs"
    assert row["url"] == "https://acme.example/jobs/9"
    assert row["pay"]["basis"] == "manual" and row["pay"]["min"] == 120000
    assert row["materials"] == "Resume, Cover Letter (optional)"
    assert row["deadline"] == "2026-12-01"
    assert row["workplace"] == "remote"
    assert row["locations"] == ["Boston, MA", "Remote"]
    assert row["countries"] == ["US", "CA"]
    assert row["mission"] == 4 and row["balance"] == -1
    assert row["learned_via"] == "a friend"
    assert {"title", "company", "pay", "mission"} <= set(row["edited"])


def test_update_prints_the_edit_error_and_saves_nothing(tmp_path, capsys):
    path = make_db(tmp_path)
    capsys.readouterr()
    assert update(path, 1, "--status", "applied", "--mission", "9") == 2
    out = capsys.readouterr().out
    assert "Mission must be from 0 to 5, not 9" in out
    with JobDB(path) as db:
        row = db.get(1)
    assert row["status"] == "new" and row["mission"] == 0

    assert update(path, 1, "--title", "  ") == 2
    assert "Title can't be blank" in capsys.readouterr().out
    assert update(path, 1, "--deadline", "someday") == 2
    assert "Not a date for deadline" in capsys.readouterr().out


def test_update_unmark_lets_scans_update_corrected_fields_again(tmp_path, capsys):
    path = make_db(tmp_path)
    assert update(path, 1, "--pay", "$120k/year", "--title", "Applied ML", "--mission", "4") == 0
    capsys.readouterr()
    assert update(path, 1, "--unmark", "pay,title", "--unmark", "PAY") == 0
    out = capsys.readouterr().out
    assert "Scans can update pay, title on #1 again" in out
    with JobDB(path) as db:
        row = db.get(1)
    assert row["edited"] == ["mission"]
    assert row["title"] == "Applied ML" and row["pay"]["min"] == 120000  # values stay


def test_update_unmark_works_alongside_other_flags_and_backs_up_first(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    path = make_db(tmp_path)
    assert update(path, 1, "--title", "Applied ML", "--benefits", "2") == 0
    for old in (tmp_path / "runs").rglob("jobs-*.db"):  # today's first backup, before the edit
        old.unlink()
    argv = ["--status", "applied", "--culture", "good signs", "--unmark", "title"]
    assert update(path, 1, *argv) == 0
    with JobDB(path) as db:
        row = db.get(1)
    assert row["status"] == "applied" and row["culture"] == 3
    assert row["edited"] == ["benefits", "culture"]
    backup = tmp_path / "runs" / date.today().isoformat() / "backup"
    (copy,) = backup.glob("*.db")
    with JobDB(copy) as db:
        assert db.get(1)["edited"] == ["title", "benefits"]  # the state before this command


def test_update_unmark_rejects_fields_it_cannot_unmark_and_saves_nothing(tmp_path, capsys):
    path = make_db(tmp_path)
    assert update(path, 1, "--title", "Applied ML") == 0
    capsys.readouterr()
    for bad in ("notes", "status", "learned-via", "nonsense", ","):
        assert update(path, 1, "--status", "applied", "--unmark", f"title,{bad}") == 2
        out = capsys.readouterr().out
        assert "can't un-mark" in out and "pay" in out  # names the fields it can
    assert update(path, 1, "--title", "Other", "--unmark", "title") == 2
    assert "both set and un-mark title" in capsys.readouterr().out
    with JobDB(path) as db:
        row = db.get(1)
    assert row["status"] == "new" and row["title"] == "Applied ML"
    assert row["edited"] == ["title"]


def test_update_unmark_reports_a_missing_job(tmp_path, capsys):
    path = make_db(tmp_path)
    capsys.readouterr()
    assert update(path, 99, "--unmark", "pay") == 1
    assert "No job with id 99" in capsys.readouterr().out


def test_update_help_documents_unmark(capsys):
    with pytest.raises(SystemExit):
        cli.main(["update", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--unmark FIELD" in help_text and "let scans update a field you corrected" in help_text


def test_update_help_lists_the_correction_flags(capsys):
    with pytest.raises(SystemExit):
        cli.main(["update", "--help"])
    help_text = capsys.readouterr().out
    for key in edits.FIELDS:
        assert "--" + key.replace("_", "-") in help_text


def test_remove_hides_jobs_and_restore_brings_them_back(tmp_path, capsys):
    path = make_db(tmp_path)
    assert cli.main(["remove", "1", "2", "--db", str(path)]) == 0
    assert "Removed #1, #2: a scan won't add them again" in capsys.readouterr().out
    assert cli.main(["list", "--db", str(path)]) == 0
    assert "0 jobs" in capsys.readouterr().out
    assert cli.main(["list", "--removed", "--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "ML Engineer" in out and f"removed {date.today().isoformat()}" in out
    assert cli.main(["restore", "1", "--db", str(path)]) == 0
    assert "Restored #1" in capsys.readouterr().out
    with JobDB(path) as db:
        assert [r["id"] for r in db.list()] == [1]


def test_remove_reports_a_missing_job_and_changes_nothing(tmp_path, capsys):
    path = make_db(tmp_path)
    assert cli.main(["remove", "1", "99", "--db", str(path)]) == 1
    assert "No job with id 99" in capsys.readouterr().out
    with JobDB(path) as db:
        assert len(db.list()) == 2


def test_check_links_lists_dead_links_apart_from_unchecked_and_removes_nothing(
    tmp_path, monkeypatch, capsys
):
    path = make_db(tmp_path)
    with JobDB(path) as db:
        db.add([Job("Beta", "AI Engineer", "https://beta/1", category="ML Engineer")], "2026-11-14")
        db.edit(1, "2026-11-20", status="applied")  # started on: never checked
    reasons = {"https://zeta/1": link_check.OTHER_PAGE, "https://beta/1": link_check.UNREADABLE}
    asked = []

    def problem(job, *, listed=False):
        asked.append((job.url, listed))
        return reasons.get(job.url, "")

    monkeypatch.setattr(link_check, "problem", problem)
    monkeypatch.setattr(link_check.time, "sleep", lambda s: None)
    sources = tmp_path / "sources.yaml"
    assert cli.main(["check-links", "--db", str(path), "--sources", str(sources)]) == 0
    out = capsys.readouterr().out
    assert sorted(asked) == [("https://beta/1", False), ("https://zeta/1", False)]  # no board
    assert "x #2 Zeta: Forward Deployed Engineer: link opens another page" in out
    assert "? #3 Beta: AI Engineer: link couldn't be checked" in out
    assert "1 with a dead link, 1 couldn't be checked, 0 open their postings" in out
    assert "job-pipeline remove 2" in out
    with JobDB(path) as db:
        assert len(db.list()) == 3 and not db.list(removed=True)


def test_scan_summary_counts_the_removed_jobs_it_left_out(project, scanner, capsys):
    db_path = project / "jobs.db"
    assert run(project, "scan", "--db", str(db_path)) == 0
    with JobDB(db_path) as db:
        acme_id = next(r["id"] for r in db.list() if r["company"] == "Acme")
        db.remove(acme_id, "2026-11-20")
    capsys.readouterr()
    summary = project / "scan.summary.json"
    args = ("scan", "--db", str(db_path), "--rescan", "--summary", str(summary))
    assert run(project, *args) == 0
    out = capsys.readouterr().out
    assert "0 new jobs, 1 removed job left out" in out
    saved = {c["name"]: c for c in ui.scan_summary(summary)["companies"]}
    assert (saved["Acme"]["was_removed"], saved["Zeta"]["was_removed"]) == ([acme_id], [])
    with JobDB(db_path) as db:
        assert all(r["company"] != "Acme" for r in db.list())


# --- read-form: the browser agent reads a job's application form (the review's browser read) ---

AI_FIELD = ("AI policy", "choice", True, "q9", "Do not use AI tools to write your answers.")


def give_public_link(ns) -> None:
    """Point job 1 at a public site: the browser agent opens no other."""
    with JobDB(ns.db) as db, db.write():
        db.set_fields(1, url="https://acme.example/1")


@pytest.fixture
def reading(applying, monkeypatch):
    """applying's setup with agent_fill.read_form faked: it records what it was given and
    returns reading.reply (fields, page text, blocker)."""
    from job_pipeline import agent_fill, forms

    give_public_link(applying)
    applying.reads = []
    applying.reply = (
        [forms.Field("Resume", "file", True, "resume"), forms.Field(*AI_FIELD)],
        "page",
        None,
    )

    def fake_read_form(url, spec, log_dir, **kw):
        applying.reads.append(SimpleNamespace(url=url, spec=spec, log_dir=log_dir, **kw))
        return applying.reply

    monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
    return applying


def run_read_form(ns, *argv):
    return cli.main(
        ["read-form", *argv, "--db", str(ns.db), "--sources", str(ns.tmp / "sources.yaml")]
    )


def test_read_form_keeps_what_the_browser_agent_read(reading, capsys):
    from job_pipeline import agent_fill, posting, progress

    out, folder = reading.tmp / "forms" / "1.json", reading.tmp / "run4"
    argv = ["1", "--out", str(out), "--headless", "--model", "sonnet", "--progress", str(folder)]
    assert run_read_form(reading, *argv) == 0
    (call,) = reading.reads
    with JobDB(reading.db) as db:
        row = db.get(1)
    entry = cli.load_sources(reading.tmp / "sources.yaml")["Acme"]
    assert call.url == posting.apply_url(row, entry)
    assert (call.spec.name, call.spec.model, call.visible) == ("claude", "sonnet", False)
    assert call.log_dir != out.parent  # the agent's logs and folder are its run's
    assert not call.log_dir.is_relative_to(reading.tmp / "applications")
    assert agent_fill.load_form(out) == reading.reply[0]
    assert "Do not use AI" in row["ai_rule"]  # recorded on the job, as a build does
    assert progress.read(folder)["results"]["1"]["state"] == "read"
    assert "Read the application form of #1" in capsys.readouterr().out


def test_read_form_shows_the_form_without_out(reading, capsys):
    assert run_read_form(reading, "1") == 0
    shown = capsys.readouterr().out
    assert "Resume (file, required)" in shown and "AI policy" in shown
    assert reading.reads[0].visible is True  # from the terminal: a browser the person sees


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (([], "", "a sign-in or account step"), "stopped at a sign-in or account step"),
        (([], "nothing here", None), "found no form fields"),
    ],
)
def test_a_read_that_stops_says_why_and_keeps_no_read(reading, capsys, reply, why):
    from job_pipeline import progress

    reading.reply = reply
    out, folder = reading.tmp / "forms" / "1.json", reading.tmp / "run5"
    assert run_read_form(reading, "1", "--out", str(out), "--progress", str(folder)) == 1
    assert not out.exists()
    result = progress.read(folder)["results"]["1"]
    assert result["state"] == "failed" and why in result["message"]
    assert why in capsys.readouterr().out


def test_a_failed_read_keeps_the_agents_prompt_and_output(applying, monkeypatch, capsys):
    from job_pipeline import agent, agent_fill

    argv = [sys.executable, "-c", "import sys; sys.stdin.read(); print('No form here.')"]
    monkeypatch.setattr(agent_fill, "agent_fill_argv", lambda *a, **kw: argv)
    monkeypatch.setattr(agent, "_exe", lambda name: name)
    give_public_link(applying)
    assert run_read_form(applying, "1") == 1
    [log] = cli._runs_root().glob("*/read-form-1-*/agent_read")
    assert "reading an application form" in (log / "prompt.md").read_text(encoding="utf-8")
    assert "No form here." in (log / "agent.out.log").read_text(encoding="utf-8")
    assert str(log) in capsys.readouterr().out


def agent_that_fails(monkeypatch):
    """The browser agent as a real process that says its key is refused and exits 1."""
    from job_pipeline import agent, agent_fill

    code = "import sys; sys.stdin.read(); print('Invalid API key'); sys.exit(1)"
    monkeypatch.setattr(
        agent_fill, "agent_fill_argv", lambda *a, **kw: [sys.executable, "-c", code]
    )
    monkeypatch.setattr(agent, "_exe", lambda name: name)


def test_a_read_whose_agent_fails_says_so_and_not_that_the_form_has_no_fields(
    applying, monkeypatch, capsys
):
    from job_pipeline import progress

    agent_that_fails(monkeypatch)
    give_public_link(applying)
    out, folder = applying.tmp / "forms" / "1.json", applying.tmp / "run6"
    assert run_read_form(applying, "1", "--out", str(out), "--progress", str(folder)) == 1
    assert not out.exists()
    result = progress.read(folder)["results"]["1"]
    assert result["state"] == "failed"
    assert result["message"] == "the browser agent exited with code 1: Invalid API key"
    shown = capsys.readouterr().out
    assert result["message"] in shown and "no form fields" not in shown
    [log] = cli._runs_root().glob("*/read-form-1-*/agent_read")
    assert str(log) in shown


def test_apply_agent_fill_never_fills_a_form_whose_read_failed(blocked, monkeypatch, capsys):
    agent_that_fails(monkeypatch)
    unread_form_packet("3_Acme_AIEngineer")
    assert run_apply(blocked, "3", "--agent-fill") == 1
    assert "the browser agent exited with code 1: Invalid API key" in capsys.readouterr().out
    assert blocked.agent_runs == [] and blocked.holds == []


def test_apply_agent_fill_uses_a_saved_browser_read_for_a_packet_whose_form_was_unread(
    blocked, monkeypatch, capsys
):
    from job_pipeline import agent_fill, forms

    folder = cli.ROOT / "applications" / "3_Acme_AIEngineer"
    (folder / "notes.md").write_text("The application form wasn't read.", encoding="utf-8")
    monkeypatch.setattr(agent_fill, "read_form", lambda *a, **kw: pytest.fail("read again"))
    url = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77"
    kept, blocked.stops = cli._runs_root() / "forms" / "3.json", 0
    fields = [forms.Field("Resume", "file", True, "resume")]
    agent_fill.save_form(kept, fields, url=url, text="Apply here.")
    assert run_apply(blocked, "3", "--agent-fill") == 0
    assert "using the browser's read of its form" in capsys.readouterr().out
    agent_fill.save_form(kept, fields, url=url, rule="Do not use AI.")  # and its rule stops it
    assert run_apply(blocked, "3", "--agent-fill") == 1
    assert len(blocked.agent_runs) == 1
    with JobDB(blocked.db) as db:
        assert db.get(3)["ai_rule"] == "Do not use AI."


def test_read_form_runs_on_the_browser_profile_its_run_names(reading, monkeypatch, tmp_path):
    # the ui points each account's read at its own folder's profile (accounts' environ)
    profile = tmp_path / "profiles" / "pat" / "browser-profile"
    monkeypatch.setenv("JOB_PIPELINE_BROWSER_PROFILE", str(profile))
    monkeypatch.setenv("JOB_PIPELINE_BROWSER", "chromium")
    assert run_read_form(reading, "1", "--headless") == 0
    [read] = reading.reads
    assert (read.user_data_dir, read.browser_channel) == (profile, "chromium")
    assert read.visible is False


def test_read_form_of_a_job_that_isnt_there(reading, capsys):
    assert run_read_form(reading, "999") == 1
    assert reading.reads == []


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A prompt library holding exact copies of every bundled prompt (none adapted)."""
    from job_pipeline import prompts

    folder = tmp_path / "library"
    folder.mkdir()
    for prompt in prompts.bundled_prompts().values():
        (folder / prompt.path.name).write_bytes(prompt.path.read_bytes())
    monkeypatch.setattr(prompts, "ADAPTED", {})
    return folder


def test_check_prompts_needs_a_prompts_folder(capsys):
    assert cli.main(["check-prompts"]) == 2
    assert (
        "no prompts folder set (JOB_PIPELINE_PROMPTS_DIR or PROMPTS_DIR)" in capsys.readouterr().out
    )


def test_check_prompts_passes_when_every_copy_matches(library, monkeypatch, capsys):
    monkeypatch.setenv("JOB_PIPELINE_PROMPTS_DIR", str(library))
    assert cli.main(["check-prompts"]) == 0
    out = capsys.readouterr().out
    assert "  same            profile-resume" in out
    assert f"7 bundled prompts against {library}: 7 the same, 0 out of step" in out


def test_check_prompts_reports_a_copy_that_differs(library, tmp_path, capsys):
    edited = library / "resume-bullets.md"
    edited.write_text(edited.read_text(encoding="utf-8") + "\nOne more rule.\n", "utf-8")
    assert cli.main(["check-prompts", "--prompts-dir", str(library)]) == 1
    out = capsys.readouterr().out
    assert "  differs         resume-bullets: " in out and str(edited) in out
    assert "+One more rule." not in out  # the diff only on request
    assert "6 the same, 1 out of step" in out
    assert cli.main(["check-prompts", "--prompts-dir", str(library), "--diff"]) == 1
    assert "+One more rule." in capsys.readouterr().out
    assert cli.main(["check-prompts", "--prompts-dir", str(tmp_path / "nope")]) == 2
    assert "doesn't exist" in capsys.readouterr().out


@pytest.mark.parametrize(
    "signed_in, llm_flag",
    [
        ("copilot", "copilot"),
        ("claude", "claude"),
        ("anthropic", "claude"),
        ("", "claude"),
        ("openai", "codex"),
        ("gemini", "gemini"),
        ("plans", "plans"),
    ],
)
def test_a_ui_run_on_its_own_ai_builds_with_the_agent_its_own_ai_signs_in(signed_in, llm_flag):
    argv = ["apply", "1", "--llm", "claude", "--model", "opus"]
    out = cli._on_own_key(argv, signed_in)
    assert out[out.index("--llm") + 1] == llm_flag
    assert ("--model" in out) == (llm_flag == "claude")  # a model named for the other agent goes


# --- an account's own boards, kept in its survey folder, never in the shared sources.yaml ---


def keep_board(paths, name, board, where="sources.yaml"):
    """Give an account its own board for name, as its rescan (sources.yaml) or adding the
    company by link (companies.json) keeps it."""
    entry = {"source": "greenhouse", "board": board}
    if where == "sources.yaml":
        paths.onboarding.mkdir(parents=True, exist_ok=True)
        (paths.onboarding / where).write_text(json.dumps({name: entry}), encoding="utf-8")
    else:
        CompanyBook(paths.onboarding).add(name, source=entry)


@pytest.mark.parametrize("where", ["sources.yaml", "companies.json"])
@pytest.mark.parametrize("by", ["--account", "the ui"])
def test_a_scan_of_an_accounts_companies_uses_its_own_boards(
    project, scanner, monkeypatch, capsys, where, by
):
    scanner.matches["Globex"] = [Job("Globex", "Analyst", "https://globex/1")]
    pat = make_account(project, "pat@example.com", [])
    sam = make_account(project, "sam@example.com", [])
    keep_board(pat, "Globex", "globex", where)
    for paths in (pat, sam):
        picks = [{"name": "Globex", "selected": True}]
        onboarding.Onboarding(paths.onboarding).answer("companies", picks)
    shared = (project / "sources.yaml").read_bytes()

    def scan(paths, email):
        if by == "--account":
            return run(project, "scan", "--account", email, "--survey-companies")
        with monkeypatch.context() as m:  # the flags and settings the ui's scan runs get
            for var, value in paths.environ().items():
                m.setenv(var, value)
            return run(project, "scan", "--survey", str(paths.onboarding), "--survey-companies")

    assert scan(pat, "pat@example.com") == 0
    with JobDB(pat.db) as db:
        assert [r["company"] for r in db.list()] == ["Globex"]
    assert "No sources.yaml entry" not in capsys.readouterr().out
    assert scan(sam, "sam@example.com") == 0  # another account never sees the board
    assert "No sources.yaml entry (skipped): Globex" in capsys.readouterr().out
    assert (project / "sources.yaml").read_bytes() == shared


def test_an_accounts_own_board_wins_over_the_shared_one_under_the_shared_name(tmp_path):
    pat = make_account(tmp_path, "pat@example.com", [])
    keep_board(pat, "ACME", "pats-acme")
    shared = {"Acme": {"source": "none"}, "Zeta": {"source": "greenhouse", "board": "zeta"}}
    assert CompanyBook(pat.onboarding).with_boards(shared) == {
        "Acme": {"source": "greenhouse", "board": "pats-acme"},
        "Zeta": {"source": "greenhouse", "board": "zeta"},
    }
    assert shared["Acme"] == {"source": "none"}  # left as it was


def test_a_scan_with_no_shared_sources_file_still_says_so(project, capsys):
    (project / "sources.yaml").unlink()
    assert run(project, "scan") == 2
    assert "sources.yaml" in capsys.readouterr().out


def test_apply_reads_the_posting_from_the_accounts_own_board(applying):
    pat = make_account(cli.ROOT, "pat@example.com", [Job("Globex", "Analyst", "https://globex/1")])
    upload_resume(pat)
    keep_board(pat, "Globex", "globex")
    sources = str(applying.tmp / "sources.yaml")
    assert cli.main(["apply", "1", "--account", "pat@example.com", "--sources", sources]) == 0
    assert applying.built[0].entry == {"source": "greenhouse", "board": "globex"}


def test_read_form_opens_the_form_on_the_accounts_own_board(reading, monkeypatch):
    make_account(cli.ROOT, "sam@example.com", [Job("Globex", "Analyst", "https://globex/1")])
    pat = make_account(cli.ROOT, "pat@example.com", [Job("Globex", "Analyst", "https://globex/1")])
    keep_board(pat, "Globex", "globex")
    entries = []

    def apply_url(row, entry):
        entries.append(entry)
        return row["url"]

    monkeypatch.setattr(cli.posting, "apply_url", apply_url)
    sources = str(reading.tmp / "sources.yaml")
    for email in ("pat@example.com", "sam@example.com"):
        assert cli.main(["read-form", "1", "--account", email, "--sources", sources]) == 0
    assert entries == [{"source": "greenhouse", "board": "globex"}, None]


def test_read_form_reads_the_apply_link_and_records_what_it_asks(reading):
    link = "https://forms.example.com/apply/1"
    assert cli.main(["update", "1", "--apply-url", link, "--db", str(reading.db)]) == 0
    assert run_read_form(reading, "1") == 0
    assert reading.reads[0].url == link
    with JobDB(reading.db) as db:
        row = db.get(1)
    assert (row["form_read"], row["materials"]) == (True, "Resume")

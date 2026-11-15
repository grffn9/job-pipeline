from datetime import date

import pytest
from openpyxl import Workbook, load_workbook

from job_scan import cli
from job_scan.db import JobDB
from job_scan.models import Company, Job
from job_scan.scan import Result

HEADER = ["Position", "Company", "Link to Application", "How", "Deadline", "Materials",
          "Submitted", "Network?", "Interview", "Notes"]  # fmt: skip


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A checklist with two companies, their sources, and a fake scanner."""
    (tmp_path / "companies.md").write_text("## AI\n- [ ] Acme\n- [ ] Zeta\n", encoding="utf-8")
    (tmp_path / "sources.yaml").write_text(
        "Acme:\n  source: greenhouse\n  board: acme\nZeta:\n  source: greenhouse\n  board: zeta\n",
        encoding="utf-8",
    )
    matches = {
        "Acme": [Job("Acme", "ML Engineer", "https://acme/1", category="ML Engineer")],
        "Zeta": [Job("Zeta", "Forward Deployed Engineer", "https://zeta/1", category="FDE")],
    }

    def fake_scan(company: Company, backend):
        return Result(company, fetched=10, matches=matches[company.name])

    monkeypatch.setattr(cli, "scan_company", fake_scan)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.delenv("JOB_SCAN_DB", raising=False)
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


def test_scan_db_path_from_env_then_default(project, monkeypatch):
    monkeypatch.setenv("JOB_SCAN_DB", str(project / "env.db"))
    assert run(project, "scan", "--only", "Acme") == 0
    assert (project / "env.db").exists()

    monkeypatch.delenv("JOB_SCAN_DB")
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
    assert cli.main(["update", str(ml["id"]), "--db", str(path), "--status", "ghosted"]) == 2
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


def test_find_root_walks_up_to_the_project(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "job-scan"\n', encoding="utf-8")
    deep = tmp_path / "src" / "job_scan"
    deep.mkdir(parents=True)
    assert cli.find_root(deep) == tmp_path
    elsewhere = tmp_path.parent / f"{tmp_path.name}-other"
    elsewhere.mkdir()
    assert cli.find_root(elsewhere) == elsewhere


def test_default_and_relative_env_db_live_in_the_project_root(project, monkeypatch):
    sub = project / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.setenv("JOB_SCAN_DB", "data/env.db")
    assert run(project, "scan", "--only", "Acme") == 0
    assert (project / "data" / "env.db").exists()
    monkeypatch.delenv("JOB_SCAN_DB")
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

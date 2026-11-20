import csv
import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook

from job_scan import cli, llm
from job_scan.comp import Pay
from job_scan.db import JobDB
from job_scan.models import Company, Job
from job_scan.prefs import Prefs, load_prefs
from job_scan.scan import Result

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
    )


@pytest.fixture
def project(tmp_path, monkeypatch, scanner):
    """A checklist with two companies, their sources, and a fake scanner."""
    (tmp_path / "companies.md").write_text("## AI\n- [ ] Acme\n- [ ] Zeta\n", encoding="utf-8")
    (tmp_path / "sources.yaml").write_text(
        "Acme:\n  source: greenhouse\n  board: acme\nZeta:\n  source: greenhouse\n  board: zeta\n",
        encoding="utf-8",
    )

    def fake_scan(company: Company, backend, prefs=None):
        scanner.prefs.append(prefs)
        return Result(
            company,
            fetched=10,
            matches=scanner.matches[company.name],
            filtered=scanner.filtered.get(company.name, []),
        )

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
    monkeypatch.setenv("JOB_SCAN_PREFS", str(project / "nope.yaml"))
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


TIERS = '{"A": ["Arden, ME", "Ashford, ME"], "B": ["Portsmouth, NH"], "C": []}'


def fake_llm(monkeypatch, reply):
    calls = []

    def chain_run(self, prompt, web=False):
        calls.append(web)
        return reply

    monkeypatch.setattr(llm.Chain, "run", chain_run)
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
    real = Path(__file__).resolve().parents[1]
    assert Path(cli.ROOT).resolve() != real
    assert "JOB_SCAN_DB" not in os.environ


def probe_source(details):
    from job_scan.sources import Source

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

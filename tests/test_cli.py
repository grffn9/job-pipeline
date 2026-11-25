import csv
import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook

from job_pipeline import cli, llm
from job_pipeline.comp import Pay
from job_pipeline.db import JobDB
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
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "job-pipeline"\n', encoding="utf-8")
    deep = tmp_path / "src" / "job_pipeline"
    deep.mkdir(parents=True)
    assert cli.find_root(deep) == tmp_path
    elsewhere = tmp_path.parent / f"{tmp_path.name}-other"
    elsewhere.mkdir()
    assert cli.find_root(elsewhere) == elsewhere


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
    from job_pipeline import apply, prompts

    real = Path(__file__).resolve().parents[1]
    assert Path(cli.ROOT).resolve() != real
    assert "JOB_PIPELINE_DB" not in os.environ
    for var in (
        "JOB_PIPELINE_PROMPTS_DIR",
        "PROMPTS_DIR",
        "JOB_PIPELINE_RESUME_DIR",
        "JOB_PIPELINE_APPLICATIONS",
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
    assert run_apply(applying, "1", "--llm", "gemini") == 2
    assert capsys.readouterr().out.startswith("error: apply runs claude or copilot")
    with pytest.raises(SystemExit):
        run_apply(applying, "1", "--timeout", "0")
    assert applying.built == []
    with JobDB(applying.db) as db:
        assert {r["status"] for r in db.list()} == {"new"}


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

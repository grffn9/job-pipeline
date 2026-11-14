from openpyxl import Workbook, load_workbook

from job_scan import cli
from job_scan.joblog import JobLog, LogLocked
from job_scan.models import Job

HEADER = ["Position", "Company", "Link to Application", "How", "Deadline", "Materials",
          "Submitted", "Network?", "Interview", "Notes"]  # fmt: skip


def make_log(tmp_path):
    wb = Workbook()
    wb.active.append(HEADER)
    wb.active.append(["Existing role", "MITRE", "https://example.com/old"])
    path = tmp_path / "log.xlsx"
    wb.save(path)
    return path


def job(title, category, company="Acme"):
    return Job(company, title, f"https://example.com/{title}", category=category)


def test_flush_appends_and_keeps_run_rows_fde_first_across_flushes(tmp_path):
    path = make_log(tmp_path)
    prio: dict[str, int] = {}
    first = [job("ML Engineer", "ML Engineer")]
    second = [job("Forward Deployed Engineer", "FDE")]
    for batch in (first, second):
        for j in batch:
            prio[j.url] = j.priority
        n, left = cli.flush(path, batch, prio, "2026-11-14", tmp_path / "run")
        assert (n, left) == (1, [])
    titles = [r[0] for r in load_workbook(path).active.iter_rows(min_row=2, values_only=True)]
    assert titles == ["Existing role", "Forward Deployed Engineer", "ML Engineer"]
    assert (tmp_path / "run" / "backup" / "log.xlsx").exists()


def test_flush_queues_rows_while_log_is_locked(tmp_path, monkeypatch):
    path = make_log(tmp_path)
    pending = [job("ML Engineer", "ML Engineer")]

    def locked(self):
        raise LogLocked("open in Excel")

    monkeypatch.setattr(JobLog, "ensure_writable", locked)
    n, left = cli.flush(path, pending, {}, "2026-11-14", tmp_path / "run")
    assert (n, left) == (0, pending)
    assert load_workbook(path).active.max_row == 2  # untouched


def test_add_command_imports_unsaved_rows(tmp_path):
    import json
    from dataclasses import asdict

    path = make_log(tmp_path)
    unsaved = tmp_path / "unsaved.json"
    unsaved.write_text(json.dumps([asdict(job("AI Engineer", "AI Engineer"))]), encoding="utf-8")
    assert cli.main(["add", str(unsaved), "--log", str(path)]) == 0
    assert load_workbook(path).active.cell(3, 1).value == "AI Engineer"

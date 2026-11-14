from datetime import date, datetime

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Border, Font, Side

from job_scan.joblog import JobLog, LogError
from job_scan.models import Job

HEADER = [
    "Position",
    "Company ",
    "Link to Application",
    "How did you learn about this position?",
    "Deadline",
    "Materials Needed to apply",
    "Date Application Submitted",
    "Network?",
    "Date of Interview",
    "Additional Notes ",
]


@pytest.fixture
def log_path(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(HEADER)
    ws.append(
        [
            "Associate Systems Engineer",
            "MITRE",
            "https://example.com/mitre/1",
            "Handshake",
            datetime(2026, 11, 25),
            "Resume",
            None,
            "No",
            None,
            None,
        ]
    )
    thin = Side(style="thin")
    for c in range(1, 11):
        cell = ws.cell(2, c)
        cell.font = Font(italic=True, bold=(c == 1), color="FFFF0000" if c == 1 else None)
        cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
    ws.cell(2, 5).number_format = "mm-dd-yy"
    path = tmp_path / "log.xlsx"
    wb.save(path)
    return path


def make(title, company="Anthropic", url=None, category="AI Engineer", **kw):
    return Job(
        company=company,
        title=title,
        url=url or f"https://example.com/{title}",
        category=category,
        **kw,
    )


def test_append_writes_rows_with_template_style_and_skips_duplicates(log_path):
    log = JobLog(log_path)
    jobs = [
        make(
            "Forward Deployed Engineer",
            category="FDE",
            location="NYC",
            deadline="2027-01-15",
            materials=["Resume", "Cover Letter"],
        ),
        make("Associate Systems Engineer", company="MITRE", url="https://example.com/mitre/1"),
        make("ML Engineer", category="ML Engineer"),
    ]
    assert log.append(jobs, "2026-11-14") == 2
    log.save()

    ws = load_workbook(log_path).active
    assert ws.cell(3, 1).value == "Forward Deployed Engineer"
    assert ws.cell(3, 1).font.b and ws.cell(3, 1).font.i  # copied from row 2
    assert ws.cell(3, 3).hyperlink.target == "https://example.com/Forward Deployed Engineer"
    assert ws.cell(3, 4).value == "Company careers site"
    assert ws.cell(3, 5).value.date() == date(2027, 1, 15)
    assert ws.cell(3, 6).value == "Resume, Cover Letter"
    assert ws.cell(3, 10).value.startswith("★ FDE · NYC")
    assert ws.cell(4, 1).value == "ML Engineer"
    assert ws.cell(4, 5).value == "N/A"
    assert ws.cell(5, 1).value is None


def test_rerun_does_not_duplicate(log_path):
    log = JobLog(log_path)
    log.append([make("ML Engineer")], "2026-11-14")
    log.save()
    again = JobLog(log_path)
    assert again.append([make("ML Engineer")], "2026-11-15") == 0


def test_sort_rows_puts_priority_first(log_path):
    log = JobLog(log_path)
    first = log.next_row()
    log.append([make("ML Engineer"), make("FDE role", category="FDE")], "2026-11-14")
    prio = {"https://example.com/FDE role": 0, "https://example.com/ML Engineer": 3}
    log.sort_rows(first, log.next_row() - 1, key=lambda v: prio[v[2]])
    assert log.ws.cell(first, 1).value == "FDE role"
    assert log.ws.cell(first, 3).hyperlink.target == "https://example.com/FDE role"


def test_missing_log_is_a_clear_error(tmp_path):
    with pytest.raises(LogError, match="not found"):
        JobLog(tmp_path / "nope.xlsx")


def test_wrong_sheet_layout_is_a_clear_error(tmp_path):
    wb = Workbook()
    wb.active.append(["Name", "Email"])
    path = tmp_path / "other.xlsx"
    wb.save(path)
    with pytest.raises(LogError, match="Position, Company"):
        JobLog(path)

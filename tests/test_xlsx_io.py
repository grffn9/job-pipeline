from datetime import datetime

import pytest
from openpyxl import Workbook

from job_scan.db import DBError, JobDB
from job_scan.xlsx_io import import_xlsx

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


def make_workbook(path, rows):
    wb = Workbook()
    ws = wb.active
    ws.append(HEADER)
    for row in rows:
        ws.append(row)
    wb.save(path)
    return path


ROWS = [
    [
        "Associate Systems Engineer",
        "MITRE",
        "https://example.com/mitre/1",
        "Handshake",
        datetime(2026, 11, 25),
        "Resume",
        datetime(2026, 11, 10),
        "No",
        datetime(2026, 11, 20),
        "phone screen went well",
    ],
    [
        "Forward Deployed Engineer",
        "Palantir",
        "https://example.com/pltr/2",
        "Company careers site",
        "N/A",
        "Resume, Cover Letter",
        datetime(2026, 11, 12),
        None,
        None,
        "★ FDE · NYC · fde role · found by job-scan 2026-11-01",
    ],
    ["ML Engineer", "Acme", None, "LinkedIn", "Rolling", None, None, None, None, None],
]


def test_import_xlsx_copies_all_columns_and_derives_status(tmp_path):
    path = make_workbook(tmp_path / "log.xlsx", ROWS)
    wb_path = path
    # A link stored only as a hyperlink (cell text is a label) still gives the URL.
    from openpyxl import load_workbook

    wb = load_workbook(wb_path)
    wb.active.cell(4, 3).value = "Apply"
    wb.active.cell(4, 3).hyperlink = "https://example.com/acme/3"
    wb.save(wb_path)

    with JobDB(tmp_path / "jobs.db") as db:
        result = import_xlsx(wb_path, db)
        assert (result.rows, result.added) == (3, 3)
        rows = {r["company"]: r for r in db.list()}

    mitre, pltr, acme = rows["MITRE"], rows["Palantir"], rows["Acme"]
    assert mitre["title"] == "Associate Systems Engineer"
    assert mitre["url"] == "https://example.com/mitre/1"
    assert mitre["learned_via"] == "Handshake"
    assert mitre["deadline"] == "2026-11-25"
    assert mitre["materials"] == "Resume"
    assert mitre["submitted"] == "2026-11-10"
    assert mitre["network"] == "No"
    assert mitre["interview"] == "2026-11-20"
    assert mitre["notes"] == "phone screen went well"
    assert mitre["status"] == "interviewing"

    assert pltr["status"] == "applied"
    assert pltr["deadline"] is None  # "N/A"
    assert pltr["notes"] == "★ FDE · NYC · fde role · found by job-scan 2026-11-01"
    assert pltr["category"] == "FDE"  # leading category in job-scan's own notes

    assert acme["url"] == "https://example.com/acme/3"
    assert acme["deadline"] == "Rolling"  # non-date text is kept, not dropped
    assert acme["status"] == "new"
    assert acme["category"] == ""


def test_import_xlsx_is_idempotent(tmp_path):
    path = make_workbook(tmp_path / "log.xlsx", ROWS)
    with JobDB(tmp_path / "jobs.db") as db:
        import_xlsx(path, db)
        again = import_xlsx(path, db)
        assert (again.rows, again.added) == (3, 0)
        assert len(db.list()) == 3


def test_import_xlsx_keeps_hand_entered_repeats(tmp_path):
    # Two applications to the same title at different links are both kept.
    rows = [
        ["Engineer", "Acme", "https://a/1", None, None, None, None, None, None, None],
        ["Engineer", "Acme", "https://a/2", None, None, None, None, None, None, None],
    ]
    path = make_workbook(tmp_path / "log.xlsx", rows)
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db).added == 2


def test_import_xlsx_rejects_wrong_layout(tmp_path):
    wb = Workbook()
    wb.active.append(["Name", "Email"])
    path = tmp_path / "other.xlsx"
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db, pytest.raises(DBError, match="Position, Company"):
        import_xlsx(path, db)


def test_import_delete_removes_workbook_only_after_verify(tmp_path, monkeypatch):
    path = make_workbook(tmp_path / "log.xlsx", ROWS)
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db).deleted is False
        assert path.exists()  # kept without delete=True

        # If any row is missing from the database afterwards, the workbook is kept.
        import job_scan.xlsx_io as xio

        real = xio.import_rows
        monkeypatch.setattr(xio, "import_rows", lambda rows, db: real(rows[:-1], db))
        db.conn.execute("DELETE FROM jobs")
        with pytest.raises(DBError, match="kept"):
            import_xlsx(path, db, delete=True)
        assert path.exists()

        monkeypatch.setattr(xio, "import_rows", real)
        result = import_xlsx(path, db, delete=True)
        assert result.deleted is True
        assert not path.exists()
        assert len(db.list()) == 3


def test_export_csv_and_xlsx(tmp_path):
    import csv

    from openpyxl import load_workbook

    from job_scan.models import Job
    from job_scan.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Zeta", "ML Engineer", "https://z/1", category="ML Engineer"),
                Job(
                    "Acme",
                    "Forward Deployed Engineer",
                    "https://a/1",
                    category="FDE",
                    location="NYC",
                    extra_locations=["SF"],
                    deadline="2027-01-15",
                ),
            ],
            "2026-11-14",
        )
        rows = db.list()
    assert export(rows, tmp_path / "out.csv") == 2
    assert export(rows, tmp_path / "out.xlsx") == 2

    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        table = list(csv.DictReader(f))
    assert [r["Position"] for r in table] == ["Forward Deployed Engineer", "ML Engineer"]
    assert table[0]["Locations"] == "NYC; SF"
    assert table[0]["Deadline"] == "2027-01-15"
    assert table[1]["Deadline"] == "N/A"
    assert table[0]["Status"] == "new"

    ws = load_workbook(tmp_path / "out.xlsx").active
    heads = [c.value for c in ws[1]]
    link = heads.index("Link to Application") + 1
    deadline = heads.index("Deadline") + 1
    assert ws.cell(2, 2).value == "Forward Deployed Engineer"
    assert ws.cell(2, link).hyperlink.target == "https://a/1"
    assert ws.cell(2, deadline).value == datetime(2027, 1, 15)
    assert ws.freeze_panes == "A2"


def test_export_rejects_unknown_format(tmp_path):
    from job_scan.xlsx_io import export

    with pytest.raises(DBError, match=".csv or .xlsx"):
        export([], tmp_path / "out.json")


def test_export_does_not_turn_scraped_text_into_formulas(tmp_path):
    from openpyxl import load_workbook

    from job_scan.xlsx_io import export

    rows = [{"id": 1, "title": '=HYPERLINK("http://evil","x")', "company": "+Acme", "url": ""}]
    export(rows, tmp_path / "out.xlsx")
    export(rows, tmp_path / "out.csv")
    ws = load_workbook(tmp_path / "out.xlsx").active
    assert ws.cell(2, 2).data_type == "s"
    assert ws.cell(2, 2).value == '=HYPERLINK("http://evil","x")'
    text = (tmp_path / "out.csv").read_text(encoding="utf-8-sig")
    assert "'=HYPERLINK" in text and "'+Acme" in text

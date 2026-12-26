from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from job_pipeline import file_retry
from job_pipeline.db import DBError, JobDB
from job_pipeline.xlsx_io import import_xlsx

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
        "★ FDE · NYC · fde role · found by job-pipeline 2026-11-01",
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
    assert pltr["notes"] == "★ FDE · NYC · fde role · found by job-pipeline 2026-11-01"
    assert pltr["category"] == "FDE"  # leading category in job-pipeline's own notes

    assert acme["url"] == "https://example.com/acme/3"
    assert acme["deadline"] is None  # not a date...
    assert acme["notes"] == "Deadline: Rolling"  # ...so the text is kept in the notes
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
        import job_pipeline.xlsx_io as xio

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

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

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
    from job_pipeline.xlsx_io import export

    with pytest.raises(DBError, match=".csv or .xlsx"):
        export([], tmp_path / "out.json")


def test_export_does_not_turn_scraped_text_into_formulas(tmp_path):
    from openpyxl import load_workbook

    from job_pipeline.xlsx_io import export

    rows = [{"id": 1, "title": '=HYPERLINK("http://evil","x")', "company": "+Acme", "url": ""}]
    export(rows, tmp_path / "out.xlsx")
    export(rows, tmp_path / "out.csv")
    ws = load_workbook(tmp_path / "out.xlsx").active
    assert ws.cell(2, 2).data_type == "s"
    assert ws.cell(2, 2).value == '=HYPERLINK("http://evil","x")'
    text = (tmp_path / "out.csv").read_text(encoding="utf-8-sig")
    assert "'=HYPERLINK" in text and "'+Acme" in text


def test_csv_export_quotes_every_formula_lead_character(tmp_path):
    import csv

    from job_pipeline.xlsx_io import export

    rows = [{"id": 1, "title": "-2+3+cmd|' /C calc'!A0", "company": "\t=1+1", "notes": "\r=1"}]
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        (row,) = list(csv.DictReader(f))
    assert row["Position"].startswith("'-")
    assert row["Company"].startswith("'\t")
    assert row["Notes"].startswith("'\r")


def test_xlsx_export_drops_control_characters_and_only_links_web_urls(tmp_path):
    from openpyxl import load_workbook

    from job_pipeline.xlsx_io import export

    rows = [
        {"id": 1, "title": "ML\x0bEngineer\x01", "company": "Acme", "url": "https://a/1"},
        {"id": 2, "title": "Odd", "company": "Beta", "url": "file:///C:/Windows/calc.exe"},
    ]
    export(rows, tmp_path / "out.xlsx")
    ws = load_workbook(tmp_path / "out.xlsx").active
    heads = [c.value for c in ws[1]]
    title, link = heads.index("Position") + 1, heads.index("Link to Application") + 1
    assert ws.cell(2, title).value == "MLEngineer"
    assert ws.cell(2, link).hyperlink.target == "https://a/1"
    assert ws.cell(3, link).value == "file:///C:/Windows/calc.exe"
    assert ws.cell(3, link).hyperlink is None


def full_text(sheet) -> dict:
    """The Full text sheet's texts put back together, by (ID, position, company, column)."""
    head, *rows = sheet.iter_rows(values_only=True)
    assert head == ("ID", "Position", "Company", "Column", "Part", "Text")
    parts: dict = {}
    for *key, part, text in rows:
        parts.setdefault(tuple(key), []).append((part, text))
    for got in parts.values():
        assert [p for p, _ in got] == [f"{n} of {len(got)}" for n in range(1, len(got) + 1)]
    return {key: "".join(text for _, text in got) for key, got in parts.items()}


def test_xlsx_export_keeps_text_too_long_for_a_cell_in_a_sheet_of_its_own(tmp_path):
    from openpyxl import load_workbook

    from job_pipeline.xlsx_io import CELL_LIMIT, export

    fits = "x" * CELL_LIMIT
    notes = "=" * 40_000 + "\nthe very end"  # its second part starts like a formula
    emoji = "🎉" * 20_000  # under the limit in characters, over it as Excel counts them
    rows = [
        {"id": 1, "title": "ML Engineer", "company": "Acme", "notes": notes, "reason": emoji},
        {"id": 2, "title": "Data Engineer", "company": "Beta", "notes": fits},
    ]
    export(rows, tmp_path / "out.xlsx")
    wb = load_workbook(tmp_path / "out.xlsx")
    assert wb.sheetnames == ["Job Log", "Full text"]
    heads = [c.value for c in wb.active[1]]
    note, reason = heads.index("Notes") + 1, heads.index("Reason") + 1
    for col in (note, reason):  # the cut cell says so, and where the rest is
        value = wb.active.cell(2, col).value
        assert value.endswith("(cut here: all of it is in the Full text sheet)")
        assert len(value.encode("utf-16-le")) // 2 <= CELL_LIMIT
    assert wb.active.cell(3, note).value == fits
    assert full_text(wb["Full text"]) == {
        (1, "ML Engineer", "Acme", "Notes"): notes,
        (1, "ML Engineer", "Acme", "Reason"): emoji,
    }
    cells = [row[5] for row in wb["Full text"].iter_rows(min_row=2)]
    assert all(c.data_type == "s" for c in cells)
    assert all(len(c.value.encode("utf-16-le")) // 2 <= CELL_LIMIT for c in cells)


def test_xlsx_export_has_one_sheet_when_every_text_fits(tmp_path):
    from openpyxl import load_workbook

    from job_pipeline.xlsx_io import CELL_LIMIT, export

    rows = [{"id": 1, "title": "ML Engineer", "company": "Acme", "notes": "x" * CELL_LIMIT}]
    export(rows, tmp_path / "out.xlsx")
    assert load_workbook(tmp_path / "out.xlsx").sheetnames == ["Job Log"]


def test_export_to_a_bad_path_is_a_clear_error(tmp_path):
    from job_pipeline.xlsx_io import export

    (tmp_path / "taken.csv").mkdir()  # a folder where the file should go
    with pytest.raises(DBError, match="Can't write"):
        export([{"id": 1, "title": "x"}], tmp_path / "taken.csv")


def test_export_under_a_file_is_a_clear_error(tmp_path):
    from job_pipeline.xlsx_io import export

    (tmp_path / "afile").write_text("x", encoding="utf-8")
    with pytest.raises(DBError, match="Can't write"):
        export([{"id": 1, "title": "x"}], tmp_path / "afile" / "out.csv")


def test_export_uses_its_own_temp_file(tmp_path):
    from job_pipeline.xlsx_io import export

    shared = tmp_path / ".out.tmp.csv"  # where every export used to write first
    shared.write_text("another export in progress", encoding="utf-8")
    export([{"id": 1, "title": "x"}], tmp_path / "out.csv")
    assert shared.read_text(encoding="utf-8") == "another export in progress"
    assert (tmp_path / "out.csv").exists()


def test_export_replace_refused_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    # On Windows the replace is refused while another thread or process reads the file.
    import job_pipeline.xlsx_io as xio

    real, refused = xio.os.replace, []

    def busy_once(src, dst):
        if Path(dst).name not in refused:  # each file refused once
            refused.append(Path(dst).name)
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(xio.os, "replace", busy_once)
    for name in ("out.xlsx", "out.csv"):
        assert xio.export([{"id": 1, "title": "x"}], tmp_path / name) == 1
    assert refused == ["out.xlsx", "out.csv"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.csv", "out.xlsx"]  # no temp


def test_export_to_a_file_open_in_excel_is_a_clear_error(tmp_path, monkeypatch):
    import job_pipeline.xlsx_io as xio

    def locked(src, dst):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(file_retry, "WAIT", 0.05)  # tried again until the wait runs out
    monkeypatch.setattr(xio.os, "replace", locked)
    for name in ("out.xlsx", "out.csv"):
        with pytest.raises(DBError, match="open in another program"):
            xio.export([{"id": 1, "title": "x"}], tmp_path / name)
        assert not list(tmp_path.glob("*.tmp*"))  # no temp file left behind


# --- import safety: nothing in the workbook may be lost, above all before --delete ---


def test_import_merges_into_a_row_the_scanner_already_added(tmp_path):
    from job_pipeline.models import Job

    row = ["FDE", "Acme", "https://acme/jobs/1", "Company careers site", None, "Resume",
           datetime(2026, 11, 2), "Yes - Jane", datetime(2026, 11, 10), "great call"]  # fmt: skip
    path = make_workbook(tmp_path / "log.xlsx", [row])
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([Job("Acme", "FDE", "https://acme/jobs/1", category="FDE")], "2026-11-14")
        result = import_xlsx(path, db, delete=True)
        (rec,) = db.list()
    assert (result.added, result.merged, result.deleted) == (0, 1, True)
    assert (rec["submitted"], rec["network"], rec["interview"]) == (
        "2026-11-02",
        "Yes - Jane",
        "2026-11-10",
    )
    assert rec["notes"] == "great call"
    assert rec["status"] == "interviewing"
    assert rec["category"] == "FDE"  # the scanner's fields are kept


def test_import_keeps_conflicting_values_in_notes(tmp_path):
    from job_pipeline.models import Job

    row = ["FDE", "Acme", "https://acme/1", "Handshake", None, None, None, None, None, None]
    path = make_workbook(tmp_path / "log.xlsx", [row])
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([Job("Acme", "FDE", "https://acme/1")], "2026-11-14")
        assert import_xlsx(path, db, delete=True).deleted is True
        (rec,) = db.list()
    assert rec["learned_via"] == "Handshake"  # your answer replaces the scan's own label
    assert "How did you learn about this position?" not in (rec["notes"] or "")


def test_import_keeps_identical_workbook_rows_as_separate_applications(tmp_path):
    rows = [
        ["SWE", "Google", None, None, None, None, datetime(2025, 1, 5), None, None, "2025 cycle"],
        ["SWE", "Google", None, None, None, None, datetime(2026, 1, 5), "Bob", None, "2026"],
    ]
    path = make_workbook(tmp_path / "log.xlsx", rows)
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db).added == 2
        assert import_xlsx(path, db, delete=True).added == 0  # still idempotent
        assert sorted(r["notes"] for r in db.list()) == ["2025 cycle", "2026"]


def test_import_reads_every_log_sheet_and_refuses_delete_with_other_sheets(tmp_path):
    from openpyxl import load_workbook

    path = make_workbook(tmp_path / "log.xlsx", [ROWS[0]])
    wb = load_workbook(path)
    archive = wb.create_sheet("2025 archive")
    archive.append(HEADER)
    archive.append(["MLE", "Meta", "https://meta/1", None, None, None, datetime(2025, 3, 1)])
    other = wb.create_sheet("Contacts")
    other.append(["Name", "Email"])
    other.append(["Jane", "jane@example.com"])
    wb.save(path)

    with JobDB(tmp_path / "jobs.db") as db:
        result = import_xlsx(path, db)
        assert result.added == 2
        assert {r["company"] for r in db.list()} == {"MITRE", "Meta"}
        assert any("Contacts" in w for w in result.warnings)
        with pytest.raises(DBError, match="Contacts"):
            import_xlsx(path, db, delete=True)
    assert path.exists()


def test_import_maps_columns_by_header_and_keeps_extra_columns(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Position", "Company", "Link to Application", "Location",
               "How did you learn about this position?", "Deadline", "Materials Needed to apply",
               "Date Application Submitted", "Network?", "Date of Interview", "Additional Notes",
               "Salary"])  # fmt: skip
    ws.append(["MLE", "Acme", "https://acme/1", "NYC", "LinkedIn", None, "Resume",
               datetime(2026, 1, 2), "Bob", None, "liked it", "150k"])  # fmt: skip
    path = tmp_path / "log.xlsx"
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db, delete=True).deleted is True
        (rec,) = db.list()
    assert (rec["learned_via"], rec["submitted"], rec["network"]) == (
        "LinkedIn",
        "2026-01-02",
        "Bob",
    )
    assert rec["interview"] is None and rec["status"] == "applied"
    assert rec["notes"] == "liked it\nLocation: NYC\nSalary: 150k"


def test_import_fills_merged_cells_and_keeps_rows_with_data_outside_a_to_c(tmp_path):
    from openpyxl import load_workbook

    path = make_workbook(
        tmp_path / "log.xlsx",
        [
            ["MLE", "Acme", "https://acme/1", None, None, None, datetime(2026, 1, 2)],
            [None, None, "https://acme/2", None, None, None, None, None, None, "round 2"],
            [None, None, None, None, None, None, None, None, datetime(2026, 2, 1), "onsite"],
        ],
    )
    wb = load_workbook(path)
    wb.active.merge_cells("A3:A4")
    wb.active.merge_cells("B3:B4")
    wb.active["A3"] = "MLE II"
    wb.active["B3"] = "Acme"
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db).added == 3
        rows = sorted(db.list(), key=lambda r: r["id"])
    assert [(r["title"], r["company"]) for r in rows] == [
        ("MLE", "Acme"),
        ("MLE II", "Acme"),
        ("MLE II", "Acme"),
    ]
    assert rows[2]["interview"] == "2026-02-01" and rows[2]["notes"] == "onsite"


def test_import_uses_formula_results_and_hyperlink_formula_urls(tmp_path):
    from openpyxl import load_workbook

    path = make_workbook(
        tmp_path / "log.xlsx",
        [["MLE", "Acme", '=HYPERLINK("https://acme/1","Apply")', None, None, None, None]],
    )
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db).added == 1
        (rec,) = db.list()
    assert rec["url"] == "https://acme/1"

    # A formula Excel never calculated has no saved value: import it, but don't delete.
    wb = load_workbook(path)
    wb.active.append(["MLE", "Beta", None, None, None, None, "=TODAY()"])
    wb.save(path)
    with JobDB(tmp_path / "jobs2.db") as db:
        result = import_xlsx(path, db)
        assert any("formula" in w for w in result.warnings)
        with pytest.raises(DBError, match="formula"):
            import_xlsx(path, db, delete=True)


def test_import_status_comes_from_real_dates_or_yes(tmp_path):
    rows = [
        ["A", "Acme", None, None, None, None, "Not yet", None, "TBD", None],
        ["B", "Acme", None, None, None, None, "Yes", None, None, None],
        ["C", "Acme", None, None, None, None, "11/10/2026", None, None, None],
    ]
    path = make_workbook(tmp_path / "log.xlsx", rows)
    with JobDB(tmp_path / "jobs.db") as db:
        import_xlsx(path, db)
        a, b, c = sorted(db.list(), key=lambda r: r["title"])
    assert (a["status"], a["submitted"], a["interview"]) == ("new", None, None)
    assert a["notes"] == "Date Application Submitted: Not yet\nDate of Interview: TBD"
    assert b["status"] == "applied"
    assert (c["status"], c["submitted"]) == ("applied", "2026-11-10")


def test_import_url_prefers_text_url_and_falls_back_to_other_hyperlinks(tmp_path):
    from openpyxl import load_workbook

    path = make_workbook(
        tmp_path / "log.xlsx",
        [
            ["MLE", "Acme", "https://acme/new", None, None, None, None],
            ["FDE", "Beta", None, None, None, None, None],
        ],
    )
    wb = load_workbook(path)
    wb.active.cell(2, 3).hyperlink = "https://acme/old"
    wb.active.cell(3, 1).hyperlink = "https://beta/1"
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db:
        import_xlsx(path, db)
        acme, beta = sorted(db.list(), key=lambda r: r["company"])
    assert acme["url"] == "https://acme/new"
    assert acme["notes"] == "Link to Application link: https://acme/old"
    assert beta["url"] == "https://beta/1"


def test_import_keeps_every_link_label_comment_and_time(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.comments import Comment

    path = make_workbook(
        tmp_path / "log.xlsx",
        [
            ["MLE", "Acme", "https://acme/apply", None, None, None, None, "Jane Doe", None,
             "cover letter draft"],
            ["FDE", "Beta", "Referral portal - ask Dana", None, datetime(2026, 3, 1, 17, 0),
             None, None, None, datetime(2026, 3, 4, 14, 30)],
        ],
    )  # fmt: skip
    wb = load_workbook(path)
    ws = wb.active
    ws["C2"].hyperlink = "https://acme/apply"  # Excel links typed URLs to themselves
    ws["A2"].hyperlink = "https://acme/jd"
    ws["H2"].hyperlink = "https://linkedin.com/in/jane"
    ws["J2"].hyperlink = "https://docs.example/cl"
    ws["B2"].comment = Comment("Recruiter said hiring freeze until Q3", "me")
    ws["C3"].hyperlink = "https://beta/refer"
    wb.save(path)

    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db, delete=True).deleted is True
        acme, beta = sorted(db.list(), key=lambda r: r["company"])
    assert acme["url"] == "https://acme/apply"
    assert acme["notes"].splitlines() == [
        "cover letter draft",
        "Position link: https://acme/jd",
        "Company comment: Recruiter said hiring freeze until Q3",
        "Network? link: https://linkedin.com/in/jane",
        "Additional Notes link: https://docs.example/cl",
    ]
    assert beta["url"] == "https://beta/refer"
    assert (beta["deadline"], beta["interview"]) == ("2026-03-01", "2026-03-04")
    assert beta["notes"].splitlines() == [
        "Link to Application: Referral portal - ask Dana",
        "Deadline: 2026-03-01 17:00:00",
        "Date of Interview: 2026-03-04 14:30:00",
    ]


def test_import_counts_a_comment_only_row_and_reads_uncalculated_hyperlink_text(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.comments import Comment

    path = make_workbook(
        tmp_path / "log.xlsx",
        [
            ['=HYPERLINK("https://acme/1","ML Engineer")', "Acme", None],
            ["FDE", "Beta", "https://beta/1"],
        ],
    )
    wb = load_workbook(path)
    wb.active["J4"].comment = Comment("follow up with Beta's recruiter", "me")
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db:
        result = import_xlsx(path, db)
        rows = sorted(db.list(), key=lambda r: r["id"])
    assert result.rows == 3
    assert (rows[0]["title"], rows[0]["url"]) == ("ML Engineer", "https://acme/1")
    assert rows[2]["notes"] == "Additional Notes comment: follow up with Beta's recruiter"


def test_reimport_after_sorting_repeated_rows_keeps_each_with_its_own_values(tmp_path):
    rows = [
        ["SWE", "Google", "https://g/1", None, datetime(2024, 1, 10), None, None, None, None,
         "first attempt"],
        ["SWE", "Google", "https://g/1", None, datetime(2024, 9, 10), None, None, None, None,
         "second attempt"],
    ]  # fmt: skip
    with JobDB(tmp_path / "jobs.db") as db:
        import_xlsx(make_workbook(tmp_path / "a.xlsx", rows), db)
        again = import_xlsx(make_workbook(tmp_path / "b.xlsx", rows[::-1]), db, delete=True)
        assert (again.added, again.merged, again.deleted) == (0, 0, True)
        got = sorted((r["deadline"], r["notes"]) for r in db.list())
    assert got == [("2024-01-10", "first attempt"), ("2024-09-10", "second attempt")]


def test_import_warns_about_images_and_charts_it_cannot_keep(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.chart import BarChart

    path = make_workbook(tmp_path / "log.xlsx", [ROWS[0]])
    wb = load_workbook(path)
    wb.active.add_chart(BarChart(), "L2")
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db, pytest.raises(DBError, match="chart"):
        import_xlsx(path, db, delete=True)
    assert path.exists()


def cache_values(path, values):
    """Give formula cells a saved result, as Excel would (openpyxl can't write one)."""
    import re
    import zipfile

    with zipfile.ZipFile(path) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    xml = parts["xl/worksheets/sheet1.xml"].decode()
    for ref, value in values.items():
        xml, n = re.subn(
            rf'<c r="{ref}"([^>]*)><f>(.*?)</f><v ?/>',
            rf'<c r="{ref}"\1 t="str"><f>\2</f><v>{value}</v>',
            xml,
        )
        assert n == 1, ref
    parts["xl/worksheets/sheet1.xml"] = xml.encode()
    with zipfile.ZipFile(path, "w") as z:
        for name, data in parts.items():
            z.writestr(name, data)


def test_import_rejects_macro_and_template_workbooks(tmp_path):
    wb = Workbook()
    wb.active.append(HEADER)
    for name in ("log.xlsm", "log.xltx", "log.xltm"):
        path = tmp_path / name
        wb.save(path)
        with JobDB(tmp_path / "jobs.db") as db, pytest.raises(DBError, match="not an .xlsx"):
            import_xlsx(path, db, delete=True)
        assert path.exists()


def test_a_non_log_sheet_with_only_comments_links_or_formulas_blocks_delete(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.comments import Comment

    for fill in ("comment", "link", "formula"):
        path = make_workbook(tmp_path / f"{fill}.xlsx", [ROWS[0]])
        wb = load_workbook(path)
        scratch = wb.create_sheet("Scratch")
        if fill == "comment":
            scratch["B3"].comment = Comment("ask about visa", "me")
        elif fill == "link":
            scratch["B3"].hyperlink = "https://example.com/offer"
        else:
            scratch["B3"] = "=1+1"
        wb.save(path)
        with JobDB(tmp_path / f"{fill}.db") as db, pytest.raises(DBError, match="Scratch"):
            import_xlsx(path, db, delete=True)
        assert path.exists()


def test_a_row_with_only_an_uncalculated_formula_is_imported(tmp_path):
    path = make_workbook(tmp_path / "log.xlsx", [['=HYPERLINK("https://acme/1","ML Engineer")']])
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db).rows == 1
        (rec,) = db.list()
    assert (rec["title"], rec["url"]) == ("ML Engineer", "https://acme/1")


def test_a_hyperlink_with_a_computed_target_blocks_delete(tmp_path):
    formula = '=HYPERLINK("https://acme/"&"jobs/1","Apply")'
    path = make_workbook(tmp_path / "log.xlsx", [["MLE", "Acme", formula]])
    cache_values(path, {"C2": "Apply"})
    with JobDB(tmp_path / "jobs.db") as db:
        result = import_xlsx(path, db)
        assert any("formula" in w for w in result.warnings)
        assert db.list()[0]["url"] != "https://acme/"
        with pytest.raises(DBError, match="formula"):
            import_xlsx(path, db, delete=True)
    assert path.exists()


def test_values_must_match_whole_notes_lines(tmp_path):
    from job_pipeline.models import Job

    row = ["FDE", "Acme", "https://acme/1", None, None, None, None, "Jane", None, "call"]
    path = make_workbook(tmp_path / "log.xlsx", [row])
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([Job("Acme", "FDE", "https://acme/1")], "2026-11-14")
        (cur,) = db.list()
        db.update(cur["id"], network="Bob", notes="Network?: Janet\ncalled")
        assert import_xlsx(path, db, delete=True).deleted is True
        (rec,) = db.list()
    lines = rec["notes"].splitlines()
    assert "Network?: Jane" in lines and "call" in lines


def test_import_keeps_links_to_places_inside_the_workbook(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.worksheet.hyperlink import Hyperlink

    path = make_workbook(tmp_path / "log.xlsx", [["MLE", "Acme", "https://acme/1"]])
    wb = load_workbook(path)
    wb.active["A2"].hyperlink = Hyperlink(ref="A2", location="'2025 archive'!A7")
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db, delete=True).deleted is True
        (rec,) = db.list()
    assert rec["notes"] == "Position link: #'2025 archive'!A7"


def test_import_keeps_the_part_of_a_link_after_the_hash(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.worksheet.hyperlink import Hyperlink

    rows = [["MLE", "Acme", "Apply"], ["MLE", "Acme", "Apply"]]
    path = make_workbook(tmp_path / "log.xlsx", rows)
    wb = load_workbook(path)
    for ref, location in (("C2", "/job/11"), ("C3", "/job/22")):
        wb.active[ref].hyperlink = Hyperlink(
            ref=ref, target="https://careers.example/jobs", location=location
        )
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db:
        assert import_xlsx(path, db).added == 2
        result = import_xlsx(path, db, delete=True)
        assert (result.added, result.merged, result.deleted) == (0, 0, True)
        assert sorted(r["url"] for r in db.list()) == [
            "https://careers.example/jobs#/job/11",
            "https://careers.example/jobs#/job/22",
        ]


@pytest.mark.parametrize(
    ("target", "location", "expected"),
    [
        ("https://a/jobs", "/job/11", "https://a/jobs#/job/11"),
        ("https://a/jobs", "#/job/11", "https://a/jobs#/job/11"),
        ("https://a/jobs#", "/job/11", "https://a/jobs#/job/11"),
        ("https://a/jobs?q=ml", "/job/11", "https://a/jobs?q=ml#/job/11"),
        ("https://a/jobs#/job/11", None, "https://a/jobs#/job/11"),
        ("https://a/jobs#/job/11", "/job/11", "https://a/jobs#/job/11"),  # not added twice
        ("https://a/jobs#ML%20Engineer", "ML Engineer", "https://a/jobs#ML%20Engineer"),
        ("https://a/jobs", "/job/a%2Fb", "https://a/jobs#/job/a%2Fb"),  # encoding untouched
        ("https://a/jobs#/list", "/job/11", "https://a/jobs#/list#/job/11"),  # both kept
        ("2025.xlsx", "Sheet1!A7", "2025.xlsx#Sheet1!A7"),
        (None, "Sheet1!A7", "#Sheet1!A7"),
        (None, "#Sheet1!A7", "#Sheet1!A7"),
        (None, None, ""),
    ],
)
def test_link_target_joins_target_and_location(target, location, expected):
    from openpyxl.worksheet.hyperlink import Hyperlink

    from job_pipeline.xlsx_io import _link_target

    cell = Workbook().active["C2"]
    cell.hyperlink = Hyperlink(ref="C2", target=target, location=location)
    assert _link_target(cell) == expected


def test_a_comment_on_a_header_cell_blocks_delete(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.comments import Comment

    path = make_workbook(tmp_path / "log.xlsx", [ROWS[0]])
    wb = load_workbook(path)
    wb.active["H1"].comment = Comment("Ask Dana before naming anyone here", "me")
    wb.save(path)
    with JobDB(tmp_path / "jobs.db") as db:
        result = import_xlsx(path, db)
        assert result.added == 1
        assert any("H1: the comment on the header 'Network?'" in w for w in result.warnings)
        with pytest.raises(DBError, match="was kept(.|\n)*comment on the header 'Network\\?'"):
            import_xlsx(path, db, delete=True)
    assert path.exists()


def test_import_rejects_a_file_that_is_not_xlsx(tmp_path):
    path = tmp_path / "log.xlsx"
    path.write_text("not a workbook", encoding="utf-8")
    with JobDB(tmp_path / "jobs.db") as db, pytest.raises(DBError, match="not an .xlsx"):
        import_xlsx(path, db)


def test_export_adds_where_pay_effort_workplace_clearance_and_variants(tmp_path):
    import csv

    from openpyxl import load_workbook

    from job_pipeline.comp import Pay
    from job_pipeline.models import Job
    from job_pipeline.prefs import parse_prefs
    from job_pipeline.xlsx_io import export

    variant = {"title": "ML Engineer - NYC", "url": "https://a/2", "location": "New York, NY"}
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job(
                    "Acme",
                    "ML Engineer",
                    "https://a/1",
                    location="Portsmouth, NH",
                    materials=["Resume", "Cover Letter"],
                    source="workday",
                    workplace="hybrid",
                    clearance="obtainable",
                    pay=Pay(150_000, 180_000),
                    variants=[variant],
                )
            ],
            "2026-11-14",
        )
        rows = db.list()
    prefs = parse_prefs({"commute": {"A": ["Portsmouth, NH"]}})
    export(rows, tmp_path / "out.csv", prefs)
    export(rows, tmp_path / "out.xlsx", prefs)
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        (row,) = list(csv.DictReader(f))
    assert row["Where"] == "Portsmouth, NH (A)"
    assert (row["Pay"], row["Effort"]) == ("$150K", "4")  # cover letter 2 + Workday form 2
    assert row["Essays"] == ""  # Workday's form is never read
    assert (row["Workplace"], row["Clearance"]) == ("hybrid", "obtainable")
    assert row["Variants"] == "https://a/2"

    ws = load_workbook(tmp_path / "out.xlsx").active
    heads = [c.value for c in ws[1]]
    assert ws.cell(2, heads.index("Effort") + 1).value == 4
    assert ws.cell(2, heads.index("Where") + 1).value == "Portsmouth, NH (A)"

    # Without prefs the columns still fill (no commute tiers to name).
    export(rows, tmp_path / "plain.csv")
    with open(tmp_path / "plain.csv", encoding="utf-8-sig", newline="") as f:
        (row,) = list(csv.DictReader(f))
    assert row["Pay"] == "$150K" and row["Where"] == "other"


# --- application packets (job-pipeline apply) ---


def test_export_shows_each_jobs_packet_after_its_status(tmp_path):
    import csv

    from openpyxl import load_workbook

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    jobs = [Job("Acme", "ML Engineer", "https://a/1"), Job("Zeta", "AI Engineer", "https://z/1")]
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(jobs, "2026-11-14")
        acme = next(r["id"] for r in db.list() if r["company"] == "Acme")
        db.mark_ready(acme, "0001-acme-ml-engineer")
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    export(rows, tmp_path / "out.xlsx")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        table = {r["Company"]: r for r in csv.DictReader(f)}
    assert (table["Acme"]["Status"], table["Acme"]["Packet"]) == ("ready", "0001-acme-ml-engineer")
    assert (table["Zeta"]["Status"], table["Zeta"]["Packet"]) == ("new", "")

    ws = load_workbook(tmp_path / "out.xlsx").active
    heads = [c.value for c in ws[1]]
    assert heads.index("Packet") == heads.index("Status") + 1
    assert "0001-acme-ml-engineer" in [ws.cell(r, heads.index("Packet") + 1).value for r in (2, 3)]


def test_export_shows_the_ai_rule_apply_found_after_the_packet(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    jobs = [Job("Acme", "ML Engineer", "https://a/1"), Job("Zeta", "AI Engineer", "https://z/1")]
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(jobs, "2026-11-14")
        acme = next(r["id"] for r in db.list() if r["company"] == "Acme")
        db.set_ai_rule(acme, "Do not use AI")
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        table = {r["Company"]: r for r in reader}
    heads = reader.fieldnames
    assert heads.index("AI Rule") == heads.index("Packet") + 1
    assert (table["Acme"]["AI Rule"], table["Zeta"]["AI Rule"]) == ("Do not use AI", "")


def test_import_moves_a_ready_row_on_when_the_workbook_says_you_applied(tmp_path):
    from job_pipeline.models import Job

    rows = [
        ["FDE", "Acme", "https://acme/1", None, None, None, datetime(2026, 11, 18), None, None,
         None],
        ["MLE", "Acme", "https://acme/2", None, None, None, None, None, None, "draft looks good"],
    ]  # fmt: skip
    path = make_workbook(tmp_path / "log.xlsx", rows)
    jobs = [Job("Acme", "FDE", "https://acme/1"), Job("Acme", "MLE", "https://acme/2")]
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(jobs, "2026-11-14")
        ids = {r["url"]: r["id"] for r in db.list()}
        for rid in ids.values():
            db.mark_ready(rid, f"packet-{rid}")
        result = import_xlsx(path, db, delete=True)
        applied, waiting = db.get(ids["https://acme/1"]), db.get(ids["https://acme/2"])
    assert (result.merged, result.deleted) == (2, True)
    assert (applied["status"], applied["submitted"]) == ("applied", "2026-11-18")
    assert applied["packet"] == f"packet-{ids['https://acme/1']}"  # the packet stays on record
    assert (waiting["status"], waiting["notes"]) == ("ready", "draft looks good")


def test_export_shows_the_benefits_score_and_blank_for_no_signal(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "ML Engineer", "https://a/1", benefits=2),
                Job("Beta", "AI", "https://b/1"),
            ],
            "2026-11-14",
        )
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Benefits"] for r in csv.DictReader(f)}
    assert got == {"Acme": "2", "Beta": ""}


def test_export_shows_the_culture_label_and_blank_for_no_signal(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "ML Engineer", "https://a/1", culture=3),
                Job("Beta", "AI", "https://b/1", culture=1),
                Job("Cora", "AI", "https://c/1"),
            ],
            "2026-11-14",
        )
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Culture"] for r in csv.DictReader(f)}
    assert got == {"Acme": "good signs", "Beta": "warning signs", "Cora": ""}


def test_export_shows_the_survey_title_each_job_fits(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.prefs import Prefs
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add([Job("Acme", "Senior AI Engineer", "https://a/1"), Job("Beta", "Analyst", "u")],
               "2026-11-14")  # fmt: skip
        rows = db.list()
    export(rows, tmp_path / "out.csv", Prefs(titles=("Research Engineer", "AI Engineer")))
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Title Fit"] for r in csv.DictReader(f)}
    assert got == {"Acme": "AI Engineer", "Beta": ""}


def test_export_shows_each_employers_company_size_and_blank_when_unknown(tmp_path):
    import csv

    from openpyxl import load_workbook

    from job_pipeline.models import Job
    from job_pipeline.prefs import Prefs
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add([Job(c, "AI Engineer", f"https://{c}/1") for c in ("Acme", "Beta", "Cora")],
               "2026-11-14")  # fmt: skip
        rows = db.list()
    prefs = Prefs(employer_types=(("Acme", "large"), ("beta", "growth")))
    export(rows, tmp_path / "out.csv", prefs)
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Company Size"] for r in csv.DictReader(f)}
    assert got == {"Acme": "Large", "Beta": "Scale-up", "Cora": ""}
    export(rows, tmp_path / "out.xlsx", prefs)
    ws = load_workbook(tmp_path / "out.xlsx").active
    heads = [c.value for c in ws[1]]
    company, size = heads.index("Company"), heads.index("Company Size")
    assert size == company + 1  # beside the company it describes
    got = {r[company]: r[size] for r in ws.iter_rows(min_row=2, values_only=True)}
    assert got == {"Acme": "Large", "Beta": "Scale-up", "Cora": None}  # blank cell


def test_export_shows_the_growth_score_and_blank_for_no_signal(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "ML Engineer", "https://a/1", growth=3),
                Job("Beta", "AI", "https://b/1"),
            ],
            "2026-11-26",
        )
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Growth"] for r in csv.DictReader(f)}
    assert got == {"Acme": "3", "Beta": ""}


def test_export_shows_the_mission_score_and_blank_for_no_signal(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "ML Engineer", "https://a/1", mission=4),
                Job("Beta", "AI", "https://b/1"),
            ],
            "2026-11-26",
        )
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Mission"] for r in csv.DictReader(f)}
    assert got == {"Acme": "4", "Beta": ""}


def test_export_shows_the_signed_balance_score_and_blank_for_no_signal(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "ML Engineer", "https://a/1", balance=2),
                Job("Beta", "AI", "https://b/1", balance=-1),
                Job("Cora", "AI", "https://c/1"),
            ],
            "2026-11-14",
        )
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Balance"] for r in csv.DictReader(f)}
    assert got == {"Acme": "2", "Beta": "-1", "Cora": ""}


def test_export_shows_the_stability_signal_as_a_word_and_blank_for_no_signal(tmp_path):
    import csv

    from job_pipeline.models import Job
    from job_pipeline.xlsx_io import export

    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "ML Engineer", "https://a/1", stability=1),
                Job("Beta", "AI", "https://b/1", stability=-1),
                Job("Cora", "AI", "https://c/1"),
            ],
            "2026-11-14",
        )
        rows = db.list()
    export(rows, tmp_path / "out.csv")
    with open(tmp_path / "out.csv", encoding="utf-8-sig", newline="") as f:
        got = {r["Company"]: r["Job security"] for r in csv.DictReader(f)}
    assert got == {"Acme": "Stable", "Beta": "Temporary", "Cora": ""}


# --- importing again after a job was removed or corrected ---

BOARD = "https://jobs.example.com/"  # a page several jobs share


def _again(tmp_path, rows, change, second=None):
    """Import rows, change the database, import again (second, when the workbook changed too):
    the second result and every job, the removed ones last."""
    with JobDB(tmp_path / "jobs.db") as db:
        first = import_xlsx(make_workbook(tmp_path / "log.xlsx", rows), db)
        assert first.added == len(rows)
        change(db)
        result = import_xlsx(make_workbook(tmp_path / "log.xlsx", second or rows), db)
        return result, [*db.list(), *db.list(removed=True)]


def test_a_removed_job_is_not_imported_again(tmp_path):
    result, jobs = _again(tmp_path, ROWS, lambda db: db.remove(1, "2026-11-20"))
    assert (result.added, result.merged, result.removed) == (0, 0, [1])
    assert len(jobs) == 3
    assert (jobs[-1]["title"], jobs[-1]["removed"]) == (ROWS[0][0], "2026-11-20")


def test_a_removed_job_keeps_what_the_workbook_adds_and_allows_delete(tmp_path):
    path = make_workbook(tmp_path / "log.xlsx", [["SWE", "Acme", "https://acme.example/1"]])
    with JobDB(tmp_path / "jobs.db") as db:
        import_xlsx(path, db)
        db.remove(1, "2026-11-20")
        make_workbook(path, [["SWE", "Acme", "https://acme.example/1", None, None, None,
                              datetime(2026, 11, 2)]])  # fmt: skip
        result = import_xlsx(path, db, delete=True)
        assert (result.added, result.merged, result.removed, result.deleted) == (0, 0, [1], True)
        (job,) = db.list(removed=True)
    assert (job["submitted"], job["status"]) == ("2026-11-02", "applied")


def test_a_repeated_row_is_not_taken_for_the_removed_one(tmp_path):
    rows = [
        ["SWE", "Acme", BOARD, None, None, None, None, None, None, None],
        ["SWE", "Acme", BOARD, None, None, None, datetime(2026, 1, 5), None, None, "2026 cycle"],
    ]
    result, jobs = _again(tmp_path, rows, lambda db: db.remove(1, "2026-11-20"))
    assert (result.added, result.merged, result.removed) == (0, 0, [1])
    assert [(j["id"], j["notes"]) for j in jobs] == [(2, "2026 cycle"), (1, None)]


@pytest.mark.parametrize(
    "fix",
    [
        {"title": "Machine Learning Engineer"},
        {"company": "Acme Robotics"},
        {"url": "https://acme.example/new"},
        {"title": "Data Scientist", "url": "https://acme.example/new"},
    ],
)
@pytest.mark.parametrize("link", ["https://acme.example/3", None])
def test_a_corrected_job_is_not_imported_again(tmp_path, fix, link):
    rows = [["ML Engineer", "Acme", link, "LinkedIn"]]
    result, (job,) = _again(tmp_path, rows, lambda db: db.update(1, **fix))
    assert (result.added, result.merged, result.removed) == (0, 0, [])
    assert {k: job[k] for k in fix} == fix
    # A link's correction is on record; an old title or company isn't, so that match is named.
    assert len(result.corrected) == (set(fix) != {"url"})


def test_a_corrected_then_removed_job_is_left_out(tmp_path):
    def change(db):
        db.update(1, title="Systems Engineer")
        db.remove(1, "2026-11-20")

    result, jobs = _again(tmp_path, ROWS, change)
    assert (result.added, result.removed, len(jobs)) == (0, [1], 3)


def test_jobs_sharing_a_link_both_import_unless_one_was_retitled(tmp_path):
    first, other = ["ML Enginer", "Acme", BOARD], ["Accountant", "Acme", BOARD]
    result, jobs = _again(tmp_path, [first], lambda db: None, [other, first])
    assert result.added == 1
    assert {j["title"] for j in jobs} == {"ML Enginer", "Accountant"}


@pytest.mark.parametrize("change", ["title", "remove"])
def test_a_new_job_sharing_a_changed_jobs_link_is_still_added(tmp_path, change):
    first, other = ["ML Enginer", "Acme", BOARD], ["Accountant", "Acme", BOARD]

    def edit(db):
        if change == "title":
            db.update(1, title="ML Engineer")
        else:
            db.remove(1, "2026-11-20")

    # The new row comes first: it must not take the retitled job from the row that is its own.
    result, jobs = _again(tmp_path, [first], edit, [other, first])
    assert result.added == 1
    title = "ML Engineer" if change == "title" else "ML Enginer"
    assert {j["title"] for j in jobs} == {title, "Accountant"}


def test_delete_keeps_the_workbook_when_a_row_was_matched_to_a_retitled_job(tmp_path):
    # Its row may be another job under the same link, and its title is in no job.
    path = make_workbook(tmp_path / "log.xlsx", [["Accountant", "Acme", BOARD]])
    with JobDB(tmp_path / "jobs.db") as db:
        import_xlsx(path, db)
        db.update(1, title="ML Engineer")
        with pytest.raises(DBError, match="'Accountant' at Acme was taken to be #1 'ML Engineer'"):
            import_xlsx(path, db, delete=True)
        assert len(db.list()) == 1
    assert path.exists()

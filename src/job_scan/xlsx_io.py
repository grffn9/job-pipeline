"""Move the job log in and out of spreadsheets: a one-time import of the old Excel log, and
read-only exports to .xlsx or .csv."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

from .db import DBError, JobDB, norm
from .models import CATEGORIES

HEADERS = ["position", "company", "link to application"]
NCOLS = 10  # A..J: Position .. Additional Notes
# Export columns: (header, database field).
EXPORT_COLUMNS = [
    ("ID", "id"),
    ("Position", "title"),
    ("Company", "company"),
    ("Link to Application", "url"),
    ("How did you learn about this position?", "learned_via"),
    ("Deadline", "deadline"),
    ("Materials Needed to apply", "materials"),
    ("Status", "status"),
    ("Date Application Submitted", "submitted"),
    ("Network?", "network"),
    ("Date of Interview", "interview"),
    ("Category", "category"),
    ("Level", "level"),
    ("Locations", "locations"),
    ("Reason", "reason"),
    ("Notes", "notes"),
    ("Found", "scan_date"),
]
DATE_FIELDS = {"deadline", "submitted", "interview", "scan_date"}
_NONE = {"", "n/a", "na", "none", "-"}


@dataclass
class ImportResult:
    rows: int  # rows read from the workbook
    added: int  # rows that weren't in the database yet
    deleted: bool = False


def _find_sheet(wb) -> Worksheet:
    for ws in wb.worksheets:
        if [norm(ws.cell(1, c).value) for c in range(1, 4)] == HEADERS:
            return ws
    raise DBError("No sheet whose first columns are Position, Company, Link to Application")


def _text(v) -> str:
    return "" if v is None else str(v).strip()


def _date_or_text(v) -> str | None:
    """A date as YYYY-MM-DD; other text kept as written; blanks and N/A as None."""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    text = _text(v)
    return None if text.lower() in _NONE else text


def _category_from_notes(notes: str) -> str:
    """job-scan wrote notes as "★ FDE · NYC · ..."; recover the leading category."""
    head = re.sub(r"^★\s*", "", notes.split(" · ", 1)[0]).strip()
    return head if head in CATEGORIES else ""


def read_rows(path: Path) -> list[dict]:
    """Every non-empty row of the old log as database fields."""
    wb = load_workbook(path)
    ws = _find_sheet(wb)
    out = []
    for r in range(2, ws.max_row + 1):
        vals = [ws.cell(r, c).value for c in range(1, NCOLS + 1)]
        if all(v in (None, "") for v in vals[:3]):
            continue
        title, company, link, how, deadline, materials, submitted, network, interview, notes = vals
        link_cell = ws.cell(r, 3)
        url = _text(link)
        if link_cell.hyperlink and link_cell.hyperlink.target:
            url = link_cell.hyperlink.target.strip()
        submitted, interview = _date_or_text(submitted), _date_or_text(interview)
        notes = _text(notes)
        out.append(
            {
                "title": _text(title),
                "company": _text(company),
                "url": url,
                "learned_via": _text(how),
                "deadline": _date_or_text(deadline),
                "materials": _text(materials),
                "submitted": submitted,
                "network": _text(network) or None,
                "interview": interview,
                "notes": notes or None,
                "category": _category_from_notes(notes),
                "status": "interviewing" if interview else "applied" if submitted else "new",
            }
        )
    return out


def _key(rec: dict) -> tuple[str, str, str]:
    return (str(rec.get("url") or "").strip(), norm(rec["company"]), norm(rec["title"]))


def import_rows(rows: list[dict], db: JobDB) -> int:
    """Insert rows not already in the database (same link, company and title). Returns count."""
    have = {_key(r) for r in db.list()}
    added = 0
    with db.conn:
        for rec in rows:
            if _key(rec) in have:
                continue
            db.insert(**rec)
            have.add(_key(rec))
            added += 1
    return added


def import_xlsx(path: Path, db: JobDB, delete: bool = False) -> ImportResult:
    """Copy every row of the old Excel log into the database. Re-running adds nothing.

    With delete=True the workbook is deleted, but only after checking that every one of its
    rows is in the database.
    """
    path = Path(path)
    if not path.exists():
        raise DBError(f"Workbook not found: {path}")
    rows = read_rows(path)
    result = ImportResult(rows=len(rows), added=import_rows(rows, db))
    if delete:
        have = {_key(r) for r in db.list()}
        missing = [r for r in rows if _key(r) not in have]
        if missing:
            raise DBError(
                f"{len(missing)} workbook rows are not in the database; {path.name} was kept"
            )
        try:
            path.unlink()
        except PermissionError as e:
            raise DBError(
                f"Imported, but {path.name} is open in another program (Excel?); "
                "close it and delete it yourself"
            ) from e
        result.deleted = True
    return result


def _cell(rec: dict, field: str):
    v = rec.get(field)
    if field == "locations":
        return "; ".join(v or [])
    if field == "deadline" and not v:
        return "N/A"
    return "" if v is None else v


def _csv_safe(value):
    """Quote text Excel would run as a formula (titles and notes come from scraped pages)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "@"):
        return "'" + value
    return value


def export(rows: list[dict], path: Path) -> int:
    """Write rows (as from JobDB.list) to a .csv or .xlsx file. Returns how many were written."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in (".csv", ".xlsx"):
        raise DBError(f"Export to .csv or .xlsx, not {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    heads = [h for h, _ in EXPORT_COLUMNS]
    if suffix == ".csv":
        # utf-8-sig so Excel opens it with the right encoding (★, accents).
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(heads)
            for rec in rows:
                w.writerow([_csv_safe(_cell(rec, field)) for _, field in EXPORT_COLUMNS])
        return len(rows)

    wb = Workbook()
    ws = wb.active
    ws.title = "Job Log"
    ws.append(heads)
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for r, rec in enumerate(rows, start=2):
        for c, (_, field) in enumerate(EXPORT_COLUMNS, start=1):
            value = _cell(rec, field)
            cell = ws.cell(r, c)
            if field in DATE_FIELDS and isinstance(value, str):
                try:
                    cell.value = date.fromisoformat(value)
                    cell.number_format = "yyyy-mm-dd"
                    continue
                except ValueError:
                    pass
            cell.value = value
            if isinstance(value, str) and value.startswith("="):
                cell.data_type = "s"  # scraped text, never a formula
            if field == "url" and value:
                cell.hyperlink = value
    wb.save(path)
    return len(rows)

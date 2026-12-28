"""Move the job log in and out of spreadsheets: a one-time import of the old Excel log, and
read-only exports to .xlsx or .csv.

The import must never lose anything the user typed, because `import-xlsx --delete` removes the
workbook afterwards. So columns are matched by header, values with no column of their own go to
the notes, and the delete only happens after every workbook value is found in the database.
"""

from __future__ import annotations

import csv
import os
import re
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import unquote

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from . import culture, rank, stability
from .db import SOURCE_LABEL, DBError, JobDB, norm, parse_date
from .file_retry import retrying
from .models import CATEGORIES
from .prefs import Prefs

HEADERS = ["position", "company", "link to application"]

# Old-log columns, matched by header text: (field, label used in notes, header test).
IMPORT_COLUMNS = [
    ("title", "Position", lambda h: h.startswith("position")),
    ("company", "Company", lambda h: h.startswith("company")),
    ("url", "Link to Application", lambda h: h.startswith("link")),
    ("learned_via", "How did you learn about this position?", lambda h: "learn" in h),
    ("deadline", "Deadline", lambda h: "deadline" in h),
    ("materials", "Materials Needed to apply", lambda h: "material" in h),
    ("submitted", "Date Application Submitted", lambda h: "submitted" in h),
    ("network", "Network?", lambda h: "network" in h),
    ("interview", "Date of Interview", lambda h: "interview" in h),
    ("notes", "Additional Notes", lambda h: "note" in h),
]
LABELS = {f: label for f, label, _ in IMPORT_COLUMNS} | {"category": "Category"}
IMPORT_DATES = {"deadline", "submitted", "interview"}
# Fields merged into a row that is already in the database (e.g. found by a scan).
MERGE_FIELDS = ("learned_via", "deadline", "materials", "submitted", "network", "interview")
# Statuses of a row nobody has applied to yet ("ready": its packet waits to be submitted), so
# a workbook row saying you applied or interviewed moves it on.
_NOT_SENT = ("new", "ready")
_NONE = {"", "n/a", "na", "none", "-"}
_YES = {"yes", "y", "x", "done", "applied", "true", "✓", "✔"}
_URL = re.compile(r"^https?://\S+$", re.I)
# The link target, only when it is a complete literal ("https://a/"&"b" is not)
_HYPERLINK = re.compile(r'^=\s*HYPERLINK\(\s*"([^"]+)"\s*[,)]', re.I)
_ANY_HYPERLINK = re.compile(r"HYPERLINK\s*\(", re.I)
# The whole formula when its text is a literal too: =HYPERLINK("url") or =HYPERLINK("url","text")
_HYPERLINK_TEXT = re.compile(r'^=\s*HYPERLINK\(\s*"([^"]+)"\s*(?:,\s*"([^"]*)"\s*)?\)\s*$', re.I)


@dataclass
class ImportResult:
    rows: int  # rows read from the workbook
    added: int  # new rows in the database
    merged: int = 0  # rows already in the database that gained values from the workbook
    deleted: bool = False
    warnings: list[str] = dc_field(default_factory=list)
    removed: list[int] = dc_field(default_factory=list)  # removed jobs whose rows were left out
    # Rows taken to be a job whose title or company was corrected (_corrected), in words
    corrected: list[str] = dc_field(default_factory=list)


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == datetime.min.time() else v.isoformat(" ")
    if isinstance(v, date):
        return v.isoformat()
    return str(v).strip()


def _category_from_notes(notes: str) -> str:
    """job-pipeline wrote notes as "★ FDE · NYC · ..."; recover the leading category."""
    head = re.sub(r"^★\s*", "", notes.split(" · ", 1)[0]).strip()
    return head if head in CATEGORIES else ""


def _is_log(ws) -> bool:
    return [norm(ws.cell(1, c).value) for c in range(1, 4)] == HEADERS


def _link_target(cell) -> str:
    """A cell's hyperlink: a web/file target, or "#Sheet!A1" for a place in the workbook.

    Excel keeps the part of a link after # apart from its target, as the location."""
    hl = getattr(cell, "hyperlink", None)
    if hl is None:
        return ""
    target = (hl.target or "").strip()
    location = (hl.location or "").strip().removeprefix("#")
    base, _, fragment = target.partition("#")
    if not location or unquote(fragment) == unquote(location):
        return target  # nothing to add, or the target already ends with it
    # A different fragment on the target is kept too, so nothing is lost.
    return f"{target}#{location}" if fragment else f"{base}#{location}"


def _has_content(cell, formula_cell=None) -> bool:
    """A value (or a formula, even one Excel never calculated), a comment or a link."""
    return (
        cell.value not in (None, "")
        or (formula_cell is not None and formula_cell.value not in (None, ""))
        or getattr(cell, "comment", None) is not None
        or bool(_link_target(cell))
    )


def _has_data(ws, fws) -> bool:
    return any(_has_content(cell, fws[cell.coordinate]) for row in ws.iter_rows() for cell in row)


def _open(path: Path, data_only: bool):
    if path.suffix.lower() != ".xlsx":
        raise DBError(
            f"{path.name} is not an .xlsx workbook (macro-enabled and template workbooks "
            "aren't supported: save it as .xlsx in Excel first)"
        )
    try:
        return load_workbook(path, data_only=data_only)
    except (InvalidFileException, zipfile.BadZipFile, KeyError, OSError) as e:
        raise DBError(f"{path.name} is not an .xlsx workbook: {e}") from e


def read_rows(path: Path) -> tuple[list[dict], list[str]]:
    """Every row of every job-log sheet as database fields, plus warnings about anything that
    could not be read faithfully (other sheets, formulas without a saved value)."""
    values, formulas = _open(path, data_only=True), _open(path, data_only=False)
    logs = [ws for ws in values.worksheets if _is_log(ws)]
    if not logs:
        raise DBError("No sheet whose first columns are Position, Company, Link to Application")
    warnings = [
        f"Sheet '{ws.title}' is not a job log (different columns) and was not imported"
        for ws in values.worksheets
        if ws not in logs and _has_data(ws, formulas[ws.title])
    ]
    if extras := _unreadable_parts(path):
        warnings.append(f"the workbook has {extras}, which can't be imported")
    rows: list[dict] = []
    for ws in logs:
        rows.extend(_sheet_rows(ws, formulas[ws.title], warnings))
    return rows, warnings


def _unreadable_parts(path: Path) -> str:
    """Charts, images, shapes and pivot tables: openpyxl can't read them into rows."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    kinds = {
        "charts": "xl/charts/",
        "images": "xl/media/",
        "shapes or drawings": "xl/drawings/drawing",  # not vmlDrawing (that's comments)
        "pivot tables": "xl/pivotTables/",
    }
    return ", ".join(k for k, prefix in kinds.items() if any(n.startswith(prefix) for n in names))


def _sheet_rows(ws, fws, warnings: list[str]) -> list[dict]:
    # Map each column to a field by its header; the rest are kept in the notes.
    fields: dict[int, str] = {}
    label: dict[int, str] = {}  # each column's header as written, for notes entries
    width = ws.max_column
    for c in range(1, width + 1):
        head = norm(ws.cell(1, c).value)
        match = next(
            (f for f, _, test in IMPORT_COLUMNS if f not in fields.values() and test(head)), None
        )
        if match:
            fields[c] = match
        label[c] = _text(ws.cell(1, c).value) or f"Column {get_column_letter(c)}"
        comment = getattr(ws.cell(1, c), "comment", None)
        if comment is not None and _text(comment.text):  # no job's notes to keep it in
            warnings.append(
                f"{ws.title}!{get_column_letter(c)}1: the comment on the header '{label[c]}' "
                "can't be imported (copy it somewhere else and delete it, then import again)"
            )

    # Merged cells: every cell in the range reads the top-left value.
    anchor: dict[tuple[int, int], tuple[int, int]] = {}
    for rng in ws.merged_cells.ranges:
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                if (r, c) != (rng.min_row, rng.min_col):
                    anchor[(r, c)] = (rng.min_row, rng.min_col)

    out = []
    for r in range(2, ws.max_row + 1):
        own = [(r, c) for c in range(1, width + 1) if (r, c) not in anchor]
        if not any(_has_content(ws.cell(*rc), fws.cell(*rc)) for rc in own):
            continue  # blank, or only the continuation of a merged cell
        raw: dict[str, object] = {}
        links: list[tuple[int, str]] = []  # (column, target), in column order
        notes_extra: list[tuple[int, str]] = []  # (column, "Header: value")
        for c in range(1, width + 1):
            rr, cc = anchor.get((r, c), (r, c))
            cell = ws.cell(rr, cc)
            value = cell.value
            formula = fws.cell(rr, cc).value
            name = fields.get(c)
            if isinstance(formula, str) and formula.startswith("="):
                m = _HYPERLINK.match(formula)
                if m:
                    links.append((c, m.group(1)))
                elif _ANY_HYPERLINK.search(formula):
                    warnings.append(
                        f"{ws.title}!{get_column_letter(cc)}{rr}: formula {formula} builds its "
                        "link from other values, so the link can't be read; type the link in "
                        "the cell instead, then import again"
                    )
                if value is None:
                    if t := _HYPERLINK_TEXT.match(formula):  # never calculated: what Excel shows
                        value = t.group(2) if t.group(2) is not None else t.group(1)
                    else:
                        warnings.append(
                            f"{ws.title}!{get_column_letter(cc)}{rr}: formula {formula} has no "
                            "saved value (open and save the workbook in Excel, then import again)"
                        )
                        value = formula
            if target := _link_target(cell):
                links.append((c, target))
            if getattr(cell, "comment", None) is not None and _text(cell.comment.text):
                notes_extra.append((c, f"{label[c]} comment: {_text(cell.comment.text)}"))
            if name:
                raw[name] = value
            elif _text(value):
                notes_extra.append((c, f"{label[c]}: {_text(value)}"))
        cols = {f: c for c, f in fields.items()}
        out.append(_record(raw, links, notes_extra, cols, label, f"{ws.title}!{r}"))
    return out


_GENERIC_LINK_TEXT = {"link", "apply", "apply here", "here", "click here", "url", "posting", "job"}


def _record(
    raw: dict,
    links: list[tuple[int, str]],
    notes_extra: list[tuple[int, str]],
    cols: dict[str, int],
    label: dict[int, str],
    where: str,
) -> dict:
    rec = {f: _text(raw.get(f)) for f, _, _ in IMPORT_COLUMNS}
    category = _category_from_notes(rec["notes"])

    # Dates: real dates are stored as YYYY-MM-DD; any other text goes to the notes.
    said_yes = set()
    for f in IMPORT_DATES:
        text = rec[f]
        d = parse_date(raw.get(f)) or parse_date(text)
        if d:
            rec[f] = d.isoformat()
            v = raw.get(f)
            if isinstance(v, datetime) and v.time() != datetime.min.time():
                notes_extra.append((cols.get(f, 0), f"{LABELS[f]}: {_text(v)}"))  # keep the time
            continue
        rec[f] = None
        if text.lower() in _YES:
            said_yes.add(f)
        if text.lower() not in _NONE:
            notes_extra.append((cols.get(f, 0), f"{LABELS[f]}: {text}"))

    # The link: text that is a URL wins; else a hyperlink on the link, position or company
    # cell, else any other. Every other link, and a link cell's label, goes to the notes.
    text_url = rec["url"]
    by_col: dict[int, list[str]] = defaultdict(list)
    for c, target in links:
        if target not in by_col[c]:
            by_col[c].append(target)
    first = [by_col[cols[f]][0] for f in ("url", "title", "company") if by_col.get(cols.get(f))]
    if _URL.match(text_url):
        url = text_url
    else:
        url = (first or [t for c, _ in links for t in by_col[c]] or [text_url])[0]
        if text_url and url != text_url and text_url.lower() not in _GENERIC_LINK_TEXT:
            notes_extra.append((cols.get("url", 0), f"{LABELS['url']}: {text_url}"))
    noted = {url}
    for c in sorted(by_col):
        for target in by_col[c]:
            if target not in noted:
                noted.add(target)
                notes_extra.append((c, f"{label[c]} link: {target}"))

    # Notes: the notes column first, then other values in column order.
    notes = [rec["notes"]] if rec["notes"] else []
    notes += [text for _, text in sorted(notes_extra, key=lambda x: x[0])]
    rec.update(
        url=url,
        notes="\n".join(notes) or None,
        network=rec["network"] or None,
        category=category,
        status=(
            "interviewing"
            if rec["interview"] or "interview" in said_yes
            else "applied"
            if rec["submitted"] or "submitted" in said_yes
            else "new"
        ),
        _where=where,
    )
    return rec


def _key(rec: dict) -> tuple[str, str, str]:
    return (str(rec.get("url") or "").strip(), norm(rec["company"]), norm(rec["title"]))


def _pair(rows: list[dict], db: JobDB) -> list[tuple[dict, dict | None]]:
    """Match each workbook row to its own database row, removed ones included: same link,
    company and title, so repeated rows in the workbook each get a row of their own; else one
    the person has corrected since (_corrected)."""
    jobs = sorted([*db.list(), *db.list(removed=True)], key=lambda r: r["id"])
    found: dict[int, dict] = {}  # workbook row's index: its database row
    same: dict[tuple, list[dict]] = defaultdict(list)
    for cur in jobs:
        same[_key(cur)].append(cur)
    _claim(((i, rec, cur) for i, rec in enumerate(rows) for cur in same[_key(rec)]), found)
    taken = {cur["id"] for cur in found.values()}
    fixed = [r for r in jobs if r["id"] not in taken and (r["edited"] or r["original_url"])]
    left = [(i, rec) for i, rec in enumerate(rows) if i not in found]
    _claim(((i, rec, cur) for i, rec in left for cur in fixed if _corrected(rec, cur)), found)
    return [(rec, found.get(i)) for i, rec in enumerate(rows)]


def _claim(pairs: Iterable[tuple[int, dict, dict]], found: dict[int, dict]) -> None:
    """Give each workbook row (by index) one of the database rows it could be, the best fits
    first: the likest title and company, then the row that already holds the most of its values
    (so sorting the workbook between imports doesn't swap values), then a job that wasn't
    removed."""

    def fit(pair: tuple[int, dict, dict]) -> tuple:
        i, rec, cur = pair
        a, b = (f"{norm(r['title'])}\n{norm(r['company'])}" for r in (rec, cur))
        alike = 1.0 if a == b else SequenceMatcher(None, a, b).ratio()
        missing = bool(_present(rec, cur))
        values = sum(bool(rec.get(f)) for f in MERGE_FIELDS) + len(_lines(rec.get("notes")))
        return (-alike, 0 if missing else -values, missing, bool(cur["removed"]), i, cur["id"])

    taken: set[int] = set()
    for i, _, cur in sorted(pairs, key=fit):
        if i not in found and cur["id"] not in taken:
            found[i] = cur
            taken.add(cur["id"])


def _differ(rec: dict, cur: dict) -> list[str]:
    """Which of title and company a workbook row and a database row don't share."""
    return [f for f in ("title", "company") if norm(rec[f]) != norm(cur[f])]


def _corrected(rec: dict, cur: dict) -> bool:
    """Whether cur may be this workbook row's job after the person corrected it. The link must be
    the job's own or the one it had before (original_url). A title or company may differ only
    where the person corrected it: which one it had before isn't recorded. So another title under
    a shared link (a board's front page) is another job while that job's title is as it came."""
    url, edited = _key(rec)[0], cur["edited"]
    was = cur["original_url"]  # "" also for a job that had no link before its correction
    if url != cur["url"] and not (url == was and (url or "url" in edited)):
        return False
    differ = _differ(rec, cur)
    # With no link to go by, one of them must be the same.
    return all(f in edited for f in differ) and (bool(url) or len(differ) < 2)


def _lines(text) -> list[str]:
    return str(text or "").splitlines()


def _in_notes(entry: str, have: set[str]) -> bool:
    """Every line of entry is a whole line of the notes ("Jane" is not in "Janet")."""
    return all(line in have for line in _lines(entry))


def _present(rec: dict, cur: dict) -> list[str]:
    """Workbook values that are not in the database row (in their field or its notes)."""
    have = set(_lines(cur.get("notes")))
    missing = []
    for f in MERGE_FIELDS:
        v = rec.get(f)
        if v and _held(cur, f) != v and not _in_notes(f"{LABELS[f]}: {v}", have):
            missing.append(f)
    if rec.get("notes") and not _in_notes(rec["notes"], have):
        missing.append("notes")
    return missing


def _held(cur: dict, f: str) -> str:
    """A database row's own value of a MERGE_FIELDS field: a scan's default learned_via (the
    AI job search found it) is not one, so the workbook's answer replaces it."""
    v = cur.get(f)
    return "" if f == "learned_via" and v == SOURCE_LABEL else v


def _merge(rec: dict, cur: dict) -> dict:
    """Changes that bring a workbook row's values into an existing database row."""
    changes: dict = {}
    notes = cur.get("notes") or ""
    have = set(_lines(notes))
    add: list[str] = []

    def keep(entry: str) -> None:
        for line in _lines(entry):
            if line not in have:
                have.add(line)
                add.append(line)

    if rec.get("notes"):
        keep(rec["notes"])
    for f in MERGE_FIELDS:
        v = rec.get(f)
        if not v or _held(cur, f) == v:
            continue
        if not _held(cur, f):
            changes[f] = v
        else:
            keep(f"{LABELS[f]}: {v}")  # both have a value: keep the workbook's in notes
    if add:
        changes["notes"] = "\n".join([notes, *add] if notes else add)
    if not cur.get("category") and rec.get("category"):
        changes["category"] = rec["category"]
    if cur.get("status") in _NOT_SENT and rec.get("status") not in _NOT_SENT:
        changes["status"] = rec["status"]  # the workbook records progress the row doesn't
    return changes


def import_rows(rows: list[dict], db: JobDB) -> ImportResult:
    """Insert workbook rows that have no database row yet and merge the rest. The row of a job
    the person removed is left out, as a scan leaves it out: the job keeps the row's values and
    stays removed."""
    result = ImportResult(rows=len(rows), added=0)
    with db.write():
        for rec, cur in _pair(rows, db):
            if cur is None:
                db.insert(**rec)
                result.added += 1
                continue
            if differ := _differ(rec, cur):
                result.corrected.append(
                    f"{rec['_where']}: '{rec['title']}' at {rec['company']} was taken to be "
                    f"#{cur['id']} '{cur['title']}' at {cur['company']}, which you corrected (if "
                    f"it is another job, run `job-pipeline update {cur['id']} --unmark "
                    f"{','.join(differ)}` and import again)"
                )
            changes = _merge(rec, cur)
            if cur["removed"]:  # to put it back instead: changes["removed"] = ""
                result.removed.append(cur["id"])
            elif changes:
                result.merged += 1
            db.set_fields(cur["id"], **changes)
    return result


def import_xlsx(path: Path, db: JobDB, delete: bool = False) -> ImportResult:
    """Copy every row of the old Excel log into the database. Re-running adds nothing.

    With delete=True the workbook is deleted, but only when nothing was left unread, every value
    of every row is in the database and no row was matched to a job whose title or company the
    person corrected (it could be another job under the same link).
    """
    path = Path(path)
    if not path.exists():
        raise DBError(f"Workbook not found: {path}")
    rows, warnings = read_rows(path)
    result = import_rows(rows, db)
    result.warnings = warnings
    if not delete:
        return result

    problems = [*warnings, *result.corrected]
    for rec, cur in _pair(rows, db):
        if cur is None:
            problems.append(f"{rec['_where']}: row is not in the database")
        elif missing := _present(rec, cur):
            problems.append(f"{rec['_where']}: {', '.join(missing)} not in the database")
    if problems:
        shown = "\n  ".join(problems[:10])
        more = f"\n  ... and {len(problems) - 10} more" if len(problems) > 10 else ""
        raise DBError(f"{path.name} was kept, because:\n  {shown}{more}")
    try:
        path.unlink()
    except PermissionError as e:
        raise DBError(
            f"Imported, but {path.name} is open in another program (Excel?); "
            "close it and delete it yourself"
        ) from e
    result.deleted = True
    return result


# --- export ---

# Export columns: (header, database field, or one rank.summary() computes from the prefs).
EXPORT_COLUMNS = [
    ("ID", "id"),
    ("Position", "title"),
    ("Company", "company"),
    ("Company Size", "size"),  # the employer's kind of company (prefs); blank = unknown
    ("Link to Application", "url"),
    ("Where You Apply", "apply_url"),  # the person's own link, when that isn't the posting
    ("How did you learn about this position?", "learned_via"),
    ("Deadline", "deadline"),
    ("Materials Needed to apply", "materials"),
    ("Status", "status"),
    ("Packet", "packet"),  # folder name inside the applications folder (job-pipeline apply)
    ("AI Rule", "ai_rule"),  # the rule on applicants using AI that apply found in the posting
    ("Date Application Submitted", "submitted"),
    ("Network?", "network"),
    ("Date of Interview", "interview"),
    ("Category", "category"),
    ("Level", "level"),
    ("Locations", "locations"),
    ("Where", "where"),
    ("Pay", "pay"),
    ("Workplace", "workplace"),
    ("Clearance", "clearance"),
    ("Effort", "effort"),
    ("Benefits", "benefits"),  # kinds the posting lists (benefits.score); blank = none
    ("Culture", "culture"),  # what the AI read of the team and culture; blank = no signal
    ("Growth", "growth"),  # career-growth signals it lists (growth.score); blank = none
    ("Mission", "mission"),  # fit with the person's causes, 1-5 (llm.rate_mission); blank = none
    ("Fit", "fit"),  # chance of an interview, 1-5 (llm.rate_fit); blank = not rated
    ("Balance", "balance"),  # signals for minus against work-life balance; blank = no signal
    ("Job security", "stability"),  # Stable or Temporary (stability.label); blank = no signal
    ("Essays", "essays"),
    ("Variants", "variants"),
    ("Reason", "reason"),
    ("Notes", "notes"),
    ("Found", "scan_date"),
]
DATE_FIELDS = {"deadline", "submitted", "interview", "scan_date"}


SUMMARY_FIELDS = {"where", "pay", "effort", "size"}  # from rank.summary, not stored


def _cell(rec: dict, field: str, summary: dict):
    if field in SUMMARY_FIELDS:
        return summary[field]
    v = rec.get(field)
    if field == "essays":  # blank when the application form was never read
        return v if rec.get("form_read") else ""
    if field in (
        "benefits",
        "growth",
        "mission",
        "fit",
        "balance",
    ):  # blank when there is no signal, not a zero
        return v or ""
    if field == "culture":
        return culture.label(v)
    if field == "stability":
        return stability.label(v)
    if field == "locations":
        return "; ".join(v or [])
    if field == "variants":  # each folded-in posting's link
        variants = [x for x in v or [] if isinstance(x, dict)]
        return "; ".join(str(x.get("url") or x.get("title") or "") for x in variants)
    if field == "deadline" and not v:
        return "N/A"
    return "" if v is None else v


_FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")  # OWASP CSV-injection list


def _csv_safe(value):
    """Quote text Excel would run as a formula (titles and notes come from scraped pages)."""
    if isinstance(value, str) and value[:1] in _FORMULA_LEADS:
        return "'" + value
    return value


def export(rows: list[dict], path: Path, prefs: Prefs | None = None) -> int:
    """Write rows (as from JobDB.list, in the order given) to a .csv or .xlsx file, with where,
    pay and effort worked out from prefs (default: no prefs). Returns how many were written.

    The file is written next to the target and then moved into place, so a failed export
    never leaves a half-written file.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in (".csv", ".xlsx"):
        raise DBError(f"Export to .csv or .xlsx, not {path.name}")
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A temp file of this export's own, so two exports to one file can't mix their output.
        fd, name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.stem}.", suffix=f".tmp{suffix}"
        )
        os.close(fd)  # closed before writing, for Windows
        tmp = Path(name)
        (_write_csv if suffix == ".csv" else _write_xlsx)(rows, tmp, prefs or Prefs())
        staged = tmp
        retrying(lambda: os.replace(staged, path))  # Windows refuses while it is being read
    except PermissionError as e:
        raise DBError(
            f"Can't write {path.name}: it is open in another program (Excel?) or not writable. "
            "Close it and retry"
        ) from e
    except OSError as e:
        raise DBError(f"Can't write {path}: {e}") from e
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return len(rows)


def _write_csv(rows: list[dict], path: Path, prefs: Prefs) -> None:
    # utf-8-sig so Excel opens it with the right encoding (★, accents).
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([h for h, _ in EXPORT_COLUMNS])
        for rec in rows:
            summary = rank.summary(rec, prefs)
            w.writerow([_csv_safe(_cell(rec, field, summary)) for _, field in EXPORT_COLUMNS])


CELL_LIMIT = 32_767  # the most text an Excel cell holds, in UTF-16 units (an emoji is two)
FULL_TEXT = "Full text"  # the sheet that holds what no cell can
_CUT = f"… (cut here: all of it is in the {FULL_TEXT} sheet)"


def _pieces(text: str, size: int = CELL_LIMIT) -> list[str]:
    """text split into parts of at most size UTF-16 units; joined, they are text again."""
    out, start, units = [], 0, 0
    for i, char in enumerate(text):
        n = 2 if char > "\uffff" else 1
        if units + n > size:
            out.append(text[start:i])
            start, units = i, 0
        units += n
    return [*out, text[start:]]


def _write_xlsx(rows: list[dict], path: Path, prefs: Prefs) -> None:
    """The Job Log sheet, and when a text is too long for a cell, a Full text sheet with all of
    it, in parts, each beside its job's ID, position and company."""
    heads = [h for h, _ in EXPORT_COLUMNS]
    wb = Workbook()
    ws = wb.active
    ws.title = "Job Log"
    ws.append(heads)
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "A2"
    long: list[tuple[int, str, list[str]]] = []  # (row, column header, the text in parts)
    for r, rec in enumerate(rows, start=2):
        summary = rank.summary(rec, prefs)
        for c, (head, field) in enumerate(EXPORT_COLUMNS, start=1):
            value = _cell(rec, field, summary)
            cell = ws.cell(r, c)
            if field in DATE_FIELDS and isinstance(value, str):
                try:
                    cell.value = date.fromisoformat(value)
                    cell.number_format = "yyyy-mm-dd"
                    continue
                except ValueError:
                    pass
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub("", value)  # Excel rejects control chars
                if len(value) > CELL_LIMIT // 2 and len(parts := _pieces(value)) > 1:
                    long.append((r, head, parts))
                    value = _pieces(value, CELL_LIMIT - len(_CUT))[0] + _CUT
            cell.value = value
            if isinstance(value, str) and value.startswith("="):
                cell.data_type = "s"  # scraped text, never a formula
            if field in ("url", "apply_url") and _URL.match(str(value)):
                cell.hyperlink = value  # web links only: no file:// or UNC paths
    if long:
        full = wb.create_sheet(FULL_TEXT)
        full.append([*heads[:3], "Column", "Part", "Text"])  # ID, Position, Company
        for c in full[1]:
            c.font = Font(bold=True)
        full.freeze_panes = "A2"
        for r, head, parts in long:
            job = [ws.cell(r, c).value for c in range(1, 4)]
            for n, part in enumerate(parts, start=1):
                full.append([*job, head, f"{n} of {len(parts)}", part])
                for cell in full[full.max_row]:
                    if isinstance(cell.value, str):
                        cell.data_type = "s"  # never a formula, as above
    wb.save(path)

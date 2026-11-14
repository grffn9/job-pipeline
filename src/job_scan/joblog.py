"""Append jobs to the Excel job search log, matching the existing rows' formatting."""

from __future__ import annotations

import os
import re
import shutil
from copy import copy
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from .models import Job

HEADERS = ["position", "company", "link to application"]
SOURCE_LABEL = "Company careers site"
NCOLS = 10  # A..J: Position .. Additional Notes


class LogError(RuntimeError):
    pass


class LogLocked(LogError):
    """The workbook is open in another program (Excel holds an exclusive lock on Windows)."""


def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def parse_date(text: str) -> date | None:
    text = (text or "").strip().replace(",", "")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d %Y", "%b %d %Y", "%b. %d %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


class JobLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.exists():
            raise LogError(f"Log not found: {self.path}")
        self.ensure_writable()
        self.wb = load_workbook(self.path)
        self.ws = self._find_sheet()
        self.urls, self.titles = self._existing()

    def ensure_writable(self) -> None:
        try:
            with open(self.path, "r+b"):
                pass
        except PermissionError as e:
            raise LogLocked(f"{self.path.name} is open in another program (Excel?).") from e

    def _find_sheet(self) -> Worksheet:
        for ws in self.wb.worksheets:
            heads = [_norm(ws.cell(1, c).value) for c in range(1, 4)]
            if heads == HEADERS:
                return ws
        raise LogError("No sheet whose first columns are Position, Company, Link to Application")

    def _rows(self):
        for r in range(2, self.ws.max_row + 1):
            vals = [self.ws.cell(r, c).value for c in range(1, 4)]
            if any(v not in (None, "") for v in vals):
                yield r, vals

    def _existing(self) -> tuple[set[str], set[tuple[str, str]]]:
        urls, titles = set(), set()
        for r, (pos, comp, link) in self._rows():
            cell = self.ws.cell(r, 3)
            for u in (link, cell.hyperlink.target if cell.hyperlink else None):
                if u:
                    urls.add(str(u).strip())
            titles.add((_norm(comp), _norm(pos)))
        return urls, titles

    def has(self, job: Job) -> bool:
        return job.url.strip() in self.urls or (_norm(job.company), _norm(job.title)) in self.titles

    def next_row(self) -> int:
        last = 1
        for r, _ in self._rows():
            last = r
        return last + 1

    def _template_row(self) -> int | None:
        first = next(self._rows(), None)
        return first[0] if first else None

    def append(self, jobs: list[Job], scan_date: str) -> int:
        """Append jobs not already in the log. Returns how many rows were written."""
        tmpl = self._template_row()
        row = self.next_row()
        written = 0
        for job in jobs:
            if self.has(job):
                continue
            deadline = parse_date(job.deadline)
            locs = [job.location, *job.extra_locations]
            loc_text = "; ".join(x for x in locs[:3] if x)
            if len(locs) > 3:
                loc_text += f"; +{len(locs) - 3} more"
            note = " · ".join(
                x
                for x in (
                    f"★ {job.category}" if job.category == "FDE" else job.category,
                    loc_text,
                    job.reason,
                    f"found by job-scan {scan_date}",
                )
                if x
            )
            values = [
                job.title,
                job.company,
                job.url,
                SOURCE_LABEL,
                deadline or "N/A",
                ", ".join(job.materials or ["Resume"]),
                None,
                None,
                None,
                note,
            ]
            for c, v in enumerate(values, start=1):
                cell = self.ws.cell(row, c)
                cell.value = v
                if tmpl:
                    src = self.ws.cell(tmpl, c)
                    cell.font = copy(src.font)
                    cell.border = copy(src.border)
                    cell.alignment = copy(src.alignment)
                    cell.number_format = src.number_format
            self.ws.cell(row, 3).hyperlink = job.url
            self.urls.add(job.url.strip())
            self.titles.add((_norm(job.company), _norm(job.title)))
            row += 1
            written += 1
        return written

    def sort_run_rows(self, key, run_urls: set[str]) -> None:
        """Sort the block of rows at the bottom whose links belong to this run."""
        last = self.next_row() - 1
        first = last + 1
        while first - 1 >= 2 and str(self.ws.cell(first - 1, 3).value or "") in run_urls:
            first -= 1
        self.sort_rows(first, last, key)

    def sort_rows(self, first: int, last: int, key) -> None:
        """Reorder rows first..last (inclusive) by key(row_values), keeping each row's styles."""
        if last <= first:
            return
        snap = []
        for r in range(first, last + 1):
            cells = []
            for c in range(1, NCOLS + 1):
                cell = self.ws.cell(r, c)
                cells.append(
                    (
                        cell.value,
                        copy(cell.font),
                        copy(cell.border),
                        copy(cell.alignment),
                        cell.number_format,
                        cell.hyperlink.target if cell.hyperlink else None,
                    )
                )
            snap.append(cells)
        snap.sort(key=lambda cells: key([x[0] for x in cells]))
        for r, cells in zip(range(first, last + 1), snap, strict=True):
            for c, (val, font, border, align, fmt, link) in enumerate(cells, start=1):
                cell = self.ws.cell(r, c)
                cell.value, cell.font, cell.border = val, font, border
                cell.alignment, cell.number_format = align, fmt
                cell.hyperlink = link

    def save(self, backup_dir: Path | None = None) -> None:
        self.ensure_writable()
        if backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            bak = backup_dir / self.path.name
            if not bak.exists():
                shutil.copy2(self.path, bak)
        tmp = self.path.with_name(f".{self.path.stem}.tmp.xlsx")
        self.wb.save(tmp)
        os.replace(tmp, self.path)

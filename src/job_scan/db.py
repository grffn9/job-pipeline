"""The job log: a SQLite database of every role job-scan found, plus the fields you fill in."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from .models import CATEGORIES, STATUSES, Job

SCHEMA_VERSION = 1
SOURCE_LABEL = "Company careers site"

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    company     TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL DEFAULT '',
    title_key   TEXT NOT NULL DEFAULT '',
    company_key TEXT NOT NULL DEFAULT '',
    learned_via TEXT NOT NULL DEFAULT '',
    deadline    TEXT,
    materials   TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    level       TEXT NOT NULL DEFAULT '',
    locations   TEXT NOT NULL DEFAULT '[]',
    reason      TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    job_id      TEXT NOT NULL DEFAULT '',
    scan_date   TEXT,
    status      TEXT NOT NULL DEFAULT 'new',
    submitted   TEXT,
    network     TEXT,
    interview   TEXT,
    notes       TEXT
);
CREATE INDEX IF NOT EXISTS jobs_url ON jobs (url);
CREATE INDEX IF NOT EXISTS jobs_company_title ON jobs (company_key, title_key);
"""


COLUMNS = {
    "title", "company", "url", "learned_via", "deadline", "materials", "category", "level",
    "locations", "reason", "source", "job_id", "scan_date", "status", "submitted", "network",
    "interview", "notes",
}  # fmt: skip
EDITABLE = {"status", "submitted", "network", "interview", "notes"}


class DBError(RuntimeError):
    pass


class JobNotFound(DBError):
    pass


def norm(s) -> str:
    """Case- and whitespace-insensitive key for duplicate checks."""
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def parse_date(text) -> date | None:
    """A date from a datetime/date or common text forms; None if it isn't one."""
    if isinstance(text, datetime):
        return text.date()
    if isinstance(text, date):
        return text
    text = str(text or "").strip().replace(",", "")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d %Y", "%b %d %Y", "%b. %d %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _iso(value) -> str | None:
    d = parse_date(value)
    return d.isoformat() if d else None


def _decode(row: sqlite3.Row) -> dict:
    rec = dict(row)
    rec["locations"] = json.loads(rec["locations"] or "[]")
    return rec


class JobDB:
    def __init__(
        self,
        path: Path,
        backup_dir: Path | None = None,
        create: bool = True,
        timeout: float = 30.0,
    ):
        """Open (or, with create=True, create) the job database at path.

        With backup_dir, the database is copied there before the first write unless a copy of
        it is already there (pass a per-day folder for one backup a day).
        """
        self.path = Path(path)
        self.backup_dir = Path(backup_dir) if backup_dir else None
        self._backed_up = False
        if not create and not self.path.is_file():
            raise DBError(
                f"No job database at {self.path}; run `job-scan scan` or `job-scan import-xlsx` "
                "first, or pass --db / set JOB_SCAN_DB"
            )
        try:
            if create:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.conn = sqlite3.connect(self.path, timeout=timeout)
            else:  # mode=rw: never creates the file
                uri = self.path.resolve().as_uri() + "?mode=rw"
                self.conn = sqlite3.connect(uri, uri=True, timeout=timeout)
        except (OSError, sqlite3.Error) as e:
            raise DBError(f"Can't open job database {self.path}: {e}") from e
        self.conn.row_factory = sqlite3.Row
        try:
            if create:
                with self.conn:
                    self.conn.executescript(SCHEMA)
                    if self.conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 0:
                        self.conn.execute(
                            "INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,)
                        )
            else:  # read-only check: an empty or unrelated file is left exactly as it was
                q = "SELECT name FROM sqlite_master WHERE type = 'table'"
                tables = {r[0] for r in self.conn.execute(q)}
                if not {"jobs", "schema_version"} <= tables:
                    self.conn.close()
                    raise DBError(f"{self.path} is not a job-scan database")
        except sqlite3.Error as e:
            self.conn.close()
            raise DBError(f"Can't open job database {self.path}: {e}") from e

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> JobDB:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def backup(self, backup_dir: Path) -> Path:
        """Copy the database into backup_dir unless a copy of it is already there.

        The copy is named after the database and a hash of its full path, so two databases
        that share a file name never share a backup. Each call copies into its own temp file
        and publishes it without replacing a finished backup, so commands running at the same
        time can't clobber each other's copy. Returns the backup's path.
        """
        tag = hashlib.sha1(str(self.path.resolve()).encode()).hexdigest()[:8]
        bak = Path(backup_dir) / f"{self.path.stem}-{tag}{self.path.suffix}"
        if bak.exists():
            return bak
        bak.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=bak.parent, prefix=f".{bak.name}.", suffix=".tmp")
        os.close(fd)
        tmp = Path(name)
        try:
            # Copy through a separate read connection: SQLite refuses to back up from the
            # connection that holds the write lock, while other readers are still allowed.
            src = sqlite3.connect(self.path, timeout=5)
            dest = sqlite3.connect(tmp)
            try:
                src.backup(dest)
            finally:
                dest.close()
                src.close()
            try:
                os.link(tmp, bak)  # atomic, and fails if another command published first
            except FileExistsError:
                pass  # that finished copy is the day's backup: keep it
            except OSError:  # no hard links on this file system
                if not bak.exists():
                    os.replace(tmp, bak)
        finally:
            tmp.unlink(missing_ok=True)
        return bak

    @contextmanager
    def write(self):
        """One write transaction, taken with the write lock up front so check-then-insert
        can't race another process. The first write backs up the database (see backup_dir)
        while holding that lock, so the copy is the state just before this command's change."""
        try:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as e:
            raise self._error(e) from e
        try:
            if self.backup_dir is not None and not self._backed_up:
                try:
                    self.backup(self.backup_dir)
                except (sqlite3.Error, OSError) as e:
                    raise DBError(
                        f"Couldn't back up {self.path.name} to {self.backup_dir} before "
                        f"writing: {e}"
                    ) from e
                self._backed_up = True
            yield
        except BaseException as e:
            self.conn.rollback()
            if isinstance(e, sqlite3.Error):
                raise self._error(e) from e
            raise
        try:
            self.conn.commit()
        except sqlite3.Error as e:
            self.conn.rollback()  # never leave unsaved rows for a later commit to save
            raise self._error(e) from e

    def _error(self, e: sqlite3.Error) -> DBError:
        if "locked" in str(e) or "busy" in str(e):
            return DBError(
                f"Job database {self.path.name} is locked by another program "
                "(a second job-scan run, or a database browser with unsaved changes?)"
            )
        return DBError(f"Job database error in {self.path.name}: {e}")

    def set_fields(self, job_id: int, **fields) -> None:
        """Set columns on one row (no validation of values; callers check them)."""
        unknown = set(fields) - COLUMNS
        if unknown:
            raise DBError(f"Unknown column(s): {', '.join(sorted(unknown))}")
        if not fields:
            return
        if "locations" in fields:
            fields["locations"] = json.dumps(fields["locations"])
        sets = ", ".join(f"{k} = ?" for k in fields)
        cur = self.conn.execute(f"UPDATE jobs SET {sets} WHERE id = ?", [*fields.values(), job_id])
        if cur.rowcount == 0:
            raise JobNotFound(f"No job with id {job_id}")

    def has(self, job: Job) -> bool:
        """Same URL, or same company and title (ignoring case and spacing)."""
        q = (
            "SELECT 1 FROM jobs WHERE (url != '' AND url = ?)"
            " OR (company_key = ? AND title_key = ?) LIMIT 1"
        )
        args = (job.url.strip(), norm(job.company), norm(job.title))
        return self.conn.execute(q, args).fetchone() is not None

    def add(self, jobs: list[Job], scan_date: str) -> int:
        """Insert jobs not already in the log. Returns how many were added."""
        added = 0
        with self.write():
            for job in jobs:
                if self.has(job):
                    continue
                self.insert(
                    title=job.title,
                    company=job.company,
                    url=job.url,
                    learned_via=SOURCE_LABEL,
                    deadline=_iso(job.deadline),
                    materials=", ".join(job.materials or ["Resume"]),
                    category=job.category,
                    level=job.level,
                    locations=[x for x in (job.location, *job.extra_locations) if x],
                    reason=job.reason,
                    source=job.source,
                    job_id=job.job_id,
                    scan_date=scan_date,
                )
                added += 1
        return added

    def insert(self, **rec) -> int:
        """Insert one row as given (no duplicate check). Returns its id."""
        rec = {k: v for k, v in rec.items() if not k.startswith("_")}  # drop bookkeeping keys
        unknown = set(rec) - COLUMNS
        if unknown:
            raise DBError(f"Unknown column(s): {', '.join(sorted(unknown))}")
        rec["url"] = str(rec.get("url") or "").strip()
        rec["title_key"] = norm(rec.get("title"))
        rec["company_key"] = norm(rec.get("company"))
        if "locations" in rec:
            rec["locations"] = json.dumps(rec["locations"])
        cols = ", ".join(rec)
        marks = ", ".join("?" for _ in rec)
        cur = self.conn.execute(f"INSERT INTO jobs ({cols}) VALUES ({marks})", list(rec.values()))
        return cur.lastrowid

    def update(self, job_id: int, **fields) -> None:
        """Set any of status, submitted, network, interview, notes on one job.

        Dates accept the same forms as deadlines and are stored as YYYY-MM-DD; "" clears one.
        """
        unknown = set(fields) - EDITABLE
        if unknown:
            raise DBError(f"Can't edit {', '.join(sorted(unknown))}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise DBError(f"Unknown status {fields['status']!r}; use one of {', '.join(STATUSES)}")
        for k in ("submitted", "interview"):
            if fields.get(k):
                iso = _iso(fields[k])
                if iso is None:
                    raise DBError(f"Not a date for {k}: {fields[k]!r} (try YYYY-MM-DD)")
                fields[k] = iso
            elif k in fields:
                fields[k] = None
        with self.write():
            if self.conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone() is None:
                raise JobNotFound(f"No job with id {job_id}")
            self.set_fields(job_id, **fields)

    def list(
        self, company: str | None = None, category: str | None = None, status: str | None = None
    ) -> list[dict]:
        """Jobs FDE-first (category priority), then by company and title.

        company and category match case-insensitively anywhere in the value; status exactly.
        """
        rows = [_decode(r) for r in self.conn.execute("SELECT * FROM jobs")]
        if company:
            rows = [r for r in rows if norm(company) in r["company_key"]]
        if category:
            rows = [r for r in rows if norm(category) in norm(r["category"])]
        if status:
            rows = [r for r in rows if r["status"] == status]
        rows.sort(
            key=lambda r: (
                CATEGORIES.get(r["category"], len(CATEGORIES)),
                r["company_key"],
                r["title_key"],
                r["id"],
            )
        )
        return rows

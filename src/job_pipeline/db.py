"""The job log: a SQLite database of every role job-pipeline found, plus the fields you fill in."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from . import culture, edits, fit, prep_file, stability
from .comp import Pay
from .dedup import group_key
from .file_retry import retrying
from .models import Job, category_priority

log = logging.getLogger(__name__)

SCHEMA_VERSION = 23  # 18 changed no columns: it deletes orphaned interviews (_drop_orphans)
STAGES = ("applied", "screening", "interviewing", "offer", "rejected", "withdrawn")
# learned_via (how you learned of the job; you can change it) of a job a scan found. A job added
# by hand starts blank, for you to fill in.
SOURCE_LABEL = "AI job search"
OLD_SOURCE_LABEL = "Company careers site"  # what scans wrote before version 14
OLD_MANUAL_LABEL = "Manual entry"  # what `job-pipeline add` wrote before version 14
# entered: how the row got here, which decides how it is read again (learned_via is yours now).
ENTERED_SCAN = "scan"  # a scan found it: its source and job_id name its board
ENTERED_MANUAL = "manual"  # added by hand: its link names its board, if any
MANUAL_SOURCE = "manual"  # its source unless its link names a job board: `apply` reads its page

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
# Columns added after version 1. They are added by ALTER TABLE (on a new database at open, on a
# v1 one at its first write), never by the script above, so opening a v1 file writes nothing.
V2_COLUMNS = {
    "workplace": "TEXT NOT NULL DEFAULT ''",
    "countries": "TEXT NOT NULL DEFAULT '[]'",
    "pay": "TEXT",  # JSON of comp.Pay.to_dict(); NULL = unknown
    "clearance": "TEXT NOT NULL DEFAULT ''",
    "variants": "TEXT NOT NULL DEFAULT '[]'",
}
# Columns added in version 3: what the board's application form showed (see Job.form_read).
V3_COLUMNS = {
    "form_read": "INTEGER NOT NULL DEFAULT 0",
    "essays": "INTEGER NOT NULL DEFAULT 0",
}
# Column added in version 4: the application packet folder `job-pipeline apply` built, by its name
# inside the applications folder ("" = none). Only apply sets it, so it is not in EDITABLE.
V4_COLUMNS = {"packet": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 5: the rule on applicants using AI that `job-pipeline apply` last found
# in the job's posting or form ("" = none found, or never checked). A job skipped for one stays
# "new", and `apply --top` passes over it unless --force. Only apply sets it.
V5_COLUMNS = {"ai_rule": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 6: how many kinds of benefit the posting lists, 0-3 (benefits.score;
# 0 = it lists none, so no signal). Scans set it, and `scan --rescan` fills it for older rows.
V6_COLUMNS = {"benefits": "INTEGER NOT NULL DEFAULT 0"}
# Column added in version 7: what the posting shows of its team and culture, 0-3 (culture.read,
# by the AI; 0 = no signal). AI scans set it, and `scan --rescan` fills it for older rows.
V7_COLUMNS = {"culture": "INTEGER NOT NULL DEFAULT 0"}
# Column added in version 8: how many kinds of career-growth signal the posting lists, 0-4
# (growth.score; 0 = none, so no signal). Scans set it, and `scan --rescan` fills older rows.
V8_COLUMNS = {"growth": "INTEGER NOT NULL DEFAULT 0"}
# Column added in version 9: how well the company and the work fit the person's causes, 1-5 as
# the AI judged it (llm.rate_mission; 0 = no signal). Scans set it, and `scan --rescan` fills
# it, or rates it again once the causes change (V16's mission_causes).
V9_COLUMNS = {"mission": "INTEGER NOT NULL DEFAULT 0"}
# Column added in version 10: how the posting leans on work-life balance, the signals for it
# minus those against (balance.score; 0 = no signal, or as many each way). Scans set it, and
# `scan --rescan` fills it for older rows.
V10_COLUMNS = {"balance": "INTEGER NOT NULL DEFAULT 0"}
# Column added in version 11: whether the posting looks stable (1) or temporary (-1), 0 = no
# signal (stability.score). Scans set it, and `scan --rescan` fills it for older rows.
V11_COLUMNS = {"stability": "INTEGER NOT NULL DEFAULT 0"}
# Column added in version 12: where the person dragged the job in the ui's table, 1 first (0 = not
# placed: it shows in rank order, ahead of the placed ones). Only set_order sets it.
V12_COLUMNS = {"position": "INTEGER NOT NULL DEFAULT 0"}
# Column added in version 13: the scanned fields the person corrected by hand (JSON list of
# column names, in the order first corrected). A scan never changes them again (see _merge).
V13_COLUMNS = {"edited": "TEXT NOT NULL DEFAULT '[]'"}
# Column added in version 14: how the row got here (ENTERED_SCAN, ENTERED_MANUAL, or "" for an
# Excel import), which learned_via said until it became a field you edit.
V14_COLUMNS = {"entered": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 15: the day (YYYY-MM-DD) the person removed the job ("" = not
# removed). A removed job's row stays, so a scan that finds it again (find) leaves it out
# (add), and list() skips it.
V15_COLUMNS = {"removed": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 16: the causes the mission score was rated against (llm.causes_key;
# "" = unknown, or never rated). A scan rated against other causes replaces the score (_merge).
V16_COLUMNS = {"mission_causes": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 17: per-job application stage (applied, screening, interviewing,
# offer, rejected, withdrawn; "" = not set). Also adds upcoming_interviews and interview_logs.
V17_COLUMNS = {"stage": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 19: the folder inside the applications folder that holds the job's
# posting, saved before any packet was built ("" = none). Its name came from the title and
# company, so this finds it once they change. Unlike packet, it doesn't mark the job started.
V19_COLUMNS = {"posting_folder": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 20: where the stability signal came from (stability.POSTING or
# EMPLOYER; "" = no signal, or stored before this was kept), which decides whether a rescan whose
# posting says nothing may clear it (_rescored).
V20_COLUMNS = {"stability_from": "TEXT NOT NULL DEFAULT ''"}
# Column added in version 21: the link the job had before the person first corrected it ("" =
# never corrected, or corrected before this was kept). The board still lists the posting under
# it, so find knows the job by it whatever else was corrected. Only update sets it, once.
V21_COLUMNS = {"original_url": "TEXT NOT NULL DEFAULT ''"}
# Columns added in version 22: how likely the person's experience is to get them an interview, 1-5
# as the AI judged it (llm.rate_fit; 0 = not rated), and the background it judged by
# (llm.fit_key). A scan rated against another background replaces the score (_merge).
V22_COLUMNS = {
    "fit": "INTEGER NOT NULL DEFAULT 0",
    "fit_profile": "TEXT NOT NULL DEFAULT ''",
}
# Column added in version 23: the link to where the person applies, when it isn't the posting's
# page ("" = apply through the posting). Only they set it (edits.TRACKING), and while it is set
# form_read, essays and the materials a form asks for are that page's (set_form), never the
# board's own form's (_merge).
V23_COLUMNS = {"apply_url": "TEXT NOT NULL DEFAULT ''"}
ADDED_COLUMNS = {  # in the order added
    **V2_COLUMNS,
    **V3_COLUMNS,
    **V4_COLUMNS,
    **V5_COLUMNS,
    **V6_COLUMNS,
    **V7_COLUMNS,
    **V8_COLUMNS,
    **V9_COLUMNS,
    **V10_COLUMNS,
    **V11_COLUMNS,
    **V12_COLUMNS,
    **V13_COLUMNS,
    **V14_COLUMNS,
    **V15_COLUMNS,
    **V16_COLUMNS,
    **V17_COLUMNS,
    **V19_COLUMNS,
    **V20_COLUMNS,
    **V21_COLUMNS,
    **V22_COLUMNS,
    **V23_COLUMNS,
}
INTERVIEWS = ("upcoming_interviews", "interview_logs")  # what INTERVIEW_TABLES creates
INTERVIEW_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS upcoming_interviews (
        id           INTEGER PRIMARY KEY,
        job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        scheduled_at TEXT NOT NULL DEFAULT '',
        round        TEXT NOT NULL DEFAULT '',
        format       TEXT NOT NULL DEFAULT '',
        interviewer  TEXT NOT NULL DEFAULT '',
        notes        TEXT NOT NULL DEFAULT '',
        created_at   TEXT NOT NULL DEFAULT '',
        updated_at   TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS upcoming_interviews_job ON upcoming_interviews (job_id)",
    """
    CREATE TABLE IF NOT EXISTS interview_logs (
        id          INTEGER PRIMARY KEY,
        job_id      INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        occurred_at TEXT NOT NULL DEFAULT '',
        round       TEXT NOT NULL DEFAULT '',
        format      TEXT NOT NULL DEFAULT '',
        interviewer TEXT NOT NULL DEFAULT '',
        outcome     TEXT NOT NULL DEFAULT '',
        notes       TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS interview_logs_job ON interview_logs (job_id)",
)
JSON_COLUMNS = {"locations", "countries", "variants", "pay", "edited"}  # stored as JSON text


COLUMNS = {
    "title", "company", "url", "learned_via", "deadline", "materials", "category", "level",
    "locations", "reason", "source", "job_id", "scan_date", "status", "submitted", "network",
    "interview", "notes", *ADDED_COLUMNS,
}  # fmt: skip
KEYS = {"title_key", "company_key"}  # duplicate-check keys, kept in step with title and company
# What update() changes: what you track and the scanned fields you may correct (edits.FIELDS).
EDITABLE = frozenset(edits.FIELDS)
CORRECTABLE = EDITABLE - edits.TRACKING  # scanned fields whose edits are recorded in `edited`


class DBError(RuntimeError):
    pass


class JobNotFound(DBError):
    pass


class InterviewNotFound(DBError):
    pass


def removed_message(job_id: int) -> str:
    """Why apply won't build a job the person removed (`restore` puts it back)."""
    return f"#{job_id} was removed: restore it first"


class NoDatabase(DBError):
    """Opened without create, and there is no job database at the path yet."""


def norm(s) -> str:
    """Case- and whitespace-insensitive key for duplicate checks."""
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


# strptime's %B and %b follow the machine's locale, so English months are read here instead.
_MONTHS = (
    "january february march april may june july august september october november december"
).split()
_MONTH_NUMBERS = {
    **{name: n for n, name in enumerate(_MONTHS, 1)},
    **{name[:3]: n for n, name in enumerate(_MONTHS, 1)},
    "sept": 9,
}
_WRITTEN_DATE = re.compile(r"([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{4})", re.I)


def _written_date(text: str) -> date | None:
    """A date like "Sept. 30th 2026" (commas already removed); None if it isn't one."""
    m = _WRITTEN_DATE.fullmatch(text)
    month = _MONTH_NUMBERS.get(m[1].lower()) if m else None
    if month is None:
        return None
    try:
        return date(int(m[3]), month, int(m[2]))
    except ValueError:  # no such day, like September 31
        return None


def parse_date(text) -> date | None:
    """A date from a datetime/date or common text forms; None if it isn't one."""
    if isinstance(text, datetime):
        return text.date()
    if isinstance(text, date):
        return text
    text = str(text or "").strip().replace(",", "")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return _written_date(text)


def _interview_order(key: str):
    """A sort key putting interview rows in time order by row[key], then by id. A time with no UTC
    offset is read as UTC and a date alone as its midnight, whatever zone the server is in; text
    that isn't a date sorts first. `chronological` in app.js keeps the same order."""

    def order(row: sqlite3.Row) -> tuple[datetime, int]:
        try:
            at = datetime.fromisoformat(row[key])
        except ValueError:
            at = datetime.min
        return (at if at.tzinfo else at.replace(tzinfo=UTC)), row["id"]

    return order


def _iso(value) -> str | None:
    d = parse_date(value)
    return d.isoformat() if d else None


def _encode(rec: dict) -> dict:
    """rec with its list/dict columns as JSON text (None stays NULL)."""
    return {k: json.dumps(v) if k in JSON_COLUMNS and v is not None else v for k, v in rec.items()}


def _load(text):
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return text  # typed in by hand (e.g. in a database browser), not JSON


def _pay(value) -> dict | None:
    """value if it is a stored Pay, else None (unknown)."""
    if not isinstance(value, dict):
        return None
    try:
        Pay.from_dict(value)
    except (KeyError, TypeError, ValueError):
        return None
    return value


def _decode(row: sqlite3.Row) -> dict:
    """A row as a dict, JSON columns decoded; columns an older file lacks get their defaults.

    A value of the wrong shape (left by hand-editing) reads as its default, and a bare text
    location or country as a list of one, so lists and merges never trip over it.
    """
    rec = dict(row)
    for k, item in (("locations", str), ("countries", str), ("variants", dict), ("edited", str)):
        v = _load(rec.get(k))
        if isinstance(v, item) and item is str:
            v = [v]
        rec[k] = [x for x in v if isinstance(x, item) and x] if isinstance(v, list) else []
    rec["pay"] = _pay(_load(rec.get("pay")))
    rec.setdefault("workplace", "")
    rec.setdefault("clearance", "")
    rec["form_read"] = _count(rec.get("form_read")) > 0
    rec["essays"] = _count(rec.get("essays"))
    rec["benefits"] = _count(rec.get("benefits"))
    rec["culture"] = culture.read(rec.get("culture"))
    rec["growth"] = _count(rec.get("growth"))
    rec["mission"] = _count(rec.get("mission"))
    rec["mission_causes"] = str(rec.get("mission_causes") or "")
    rec["fit"] = _count(rec.get("fit"))
    rec["fit_profile"] = str(rec.get("fit_profile") or "")
    rec["balance"] = _signed(rec.get("balance"))
    rec["stability"] = stability.read(rec.get("stability"))
    rec["stability_from"] = str(rec.get("stability_from") or "")
    rec["position"] = _count(rec.get("position"))
    rec.setdefault("packet", "")
    rec["posting_folder"] = rec.get("posting_folder") or ""
    rec["original_url"] = rec.get("original_url") or ""
    rec["apply_url"] = rec.get("apply_url") or ""
    rec["entered"] = rec.get("entered") or ""
    rec["removed"] = rec.get("removed") or ""
    rec["ai_rule"] = rec.get("ai_rule") or ""
    rec["stage"] = rec.get("stage") or ""
    return rec


def _signed(value) -> int:
    """A stored signed score; anything typed in by hand that isn't a whole number reads as 0."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


def _count(value) -> int:
    """A stored count (or 0/1 flag); text typed in by hand reads as 0 unless it is a number."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return int(value is True)
    try:
        return max(int(value), 0)
    except ValueError:
        return 0


@dataclass
class AddResult:
    added: int = 0
    updated: list[int] = field(default_factory=list)  # ids of existing rows that changed
    removed: int = 0  # postings left out because the person removed their job
    # ids of the removed jobs those postings matched, once each, for offering to restore them;
    # one the scan rates too far from the person's experience is no match, so it isn't here.
    was_removed: list[int] = field(default_factory=list)


def started(rec: dict) -> bool:
    """Whether the person has started on the job: moved its status on from "new" (built,
    applied, interviewing, or a status of their own), had its packet built, gave it a stage,
    an interview (upcoming, logged, or a date typed on the job) or notes. rec is a row as JobDB
    gives it, whose _interviewed says whether it has interviews of its own."""
    return (
        (rec.get("status") or "new") != "new"
        or bool(rec.get("_interviewed"))
        or any(rec.get(k) for k in ("packet", "stage", "interview", "notes"))
    )


def untouched(rec: dict) -> bool:
    """Whether the job holds nothing of the person's, so removing its company deletes it: it is
    new and not started, with no contact (network), submitted date or apply link, and no field
    they corrected (edited, which only their own edits fill). These aren't part of started, which
    scans, link checks and mission ratings use too. rec is a row as started takes it."""
    return (
        rec.get("status") == "new"
        and not started(rec)
        and not any(rec.get(k) for k in ("network", "submitted", "apply_url", "edited"))
    )


def _variant(v: dict) -> dict:
    """A folded-in posting: title, url, location, plus its own extra locations, countries and
    workplace when known (so each posting's places are judged on its own fields)."""
    out = {
        "title": v.get("title") or "",
        "url": str(v.get("url") or "").strip(),
        "location": v.get("location") or "",
    }
    extras = v.get("extra_locations")
    if isinstance(extras, list) and (places := [str(x) for x in extras if x]):
        out["extra_locations"] = places
    countries = v.get("countries")
    if isinstance(countries, list) and (codes := [str(c) for c in countries if c]):
        out["countries"] = codes
    if v.get("workplace"):
        out["workplace"] = str(v["workplace"])
    return out


def _own_extras(job: Job) -> list[str]:
    """job's extra locations that are its own, not those of postings folded into it."""
    folded = {v.get("location") for v in job.variants}
    return [x for x in job.extra_locations if x not in folded]


def _rescored(cur: dict, job: Job) -> dict:
    """The balance and stability changes for a row whose own posting a scan has just read in
    full: the scores follow what the text now says, even when that is nothing (0), so a signal an
    older rule misread goes. A stability signal the employer gave stays when only the posting
    says nothing. One stored before its origin was kept may be the employer's, so it stays too,
    unless the employer was judged again and is now an unknown."""
    changes: dict = {}
    if int(job.balance) != cur["balance"]:
        changes["balance"] = int(job.balance)
    signal, origin = stability.read(job.stability), cur["stability_from"]
    if signal:
        new = {"stability": signal, "stability_from": job.stability_from}
    elif origin == stability.POSTING or (not origin and job.stability_from == stability.EMPLOYER):
        new = {"stability": stability.NO_SIGNAL, "stability_from": ""}
    else:
        return changes
    return changes | {k: v for k, v in new.items() if v != cur[k]}


def _merge(cur: dict, job: Job) -> dict:
    """Changes that fold a posting into its existing row: new variants and locations, and the
    scanned fields the row has no value for, or whose scores its text no longer supports
    (_rescored). Hand-entered and identifying fields never change."""
    changes: dict = {}
    variants = [dict(v) for v in cur["variants"]]  # copies: cur stays the "before" state
    by_url = {v.get("url"): v for v in variants if v.get("url")}
    seen = {cur["url"], *by_url} - {""}
    own = {
        "title": job.title,
        "url": job.url,
        "location": job.location,
        "extra_locations": _own_extras(job),
        "countries": list(job.countries),
        "workplace": job.workplace,
    }
    for v in map(_variant, (own, *job.variants)):
        if v["url"] in by_url:  # a known posting: fill only what it is missing
            known = by_url[v["url"]]
            known |= {k: x for k, x in v.items() if x and not known.get(k)}
            continue
        if v["url"] in seen or (not v["url"] and v in variants):
            continue
        seen.add(v["url"])
        variants.append(v)
    if variants != cur["variants"]:
        changes["variants"] = variants
    locations = list(cur["locations"])
    for loc in (job.location, *job.extra_locations):
        if loc and norm(loc) not in {norm(x) for x in locations}:
            locations.append(loc)
    if locations != cur["locations"]:
        changes["locations"] = locations
    scanned = {
        "pay": job.pay.to_dict() if job.pay else None,
        "clearance": job.clearance,
        "benefits": max(int(job.benefits), 0),
        "culture": culture.read(job.culture),
        "growth": max(int(job.growth), 0),
        "mission": max(int(job.mission), 0),
        "balance": int(job.balance),
        "stability": stability.read(job.stability),
        "deadline": _iso(job.deadline),
        "materials": ", ".join(job.materials),
    }
    if cur["url"] and job.url.strip() == cur["url"]:  # other postings' places stay on variants
        scanned |= {"workplace": job.workplace, "countries": list(job.countries)}
    changes |= {k: v for k, v in scanned.items() if v and not cur.get(k)}
    if "mission" in changes or (
        # Rated against causes other than the stored score's (or ones never recorded): the
        # person's causes changed, so the new score replaces it. One rated against the same
        # causes stays, and so does every score when this scan rated nothing (no causes).
        job.mission > 0
        and job.mission_causes
        and job.mission_causes != cur.get("mission_causes")
        and not started(cur)
    ):
        changes |= {"mission": int(job.mission), "mission_causes": job.mission_causes}
    if job.fit > 0 and (not cur["fit"] or job.fit_profile != cur["fit_profile"]):
        if not cur["fit"] or not started(cur):  # their background changed since it was rated
            changes |= {"fit": int(job.fit), "fit_profile": job.fit_profile}
    if "stability" in changes:
        changes["stability_from"] = job.stability_from
    own_posting = bool(cur["url"]) and job.url.strip() == cur["url"]
    if job.text_read and own_posting and not started(cur):
        changes |= _rescored(cur, job)
    # A job applied to through another link (apply_url) isn't asked what the board's form asks.
    own_form = own_posting and not cur.get("apply_url")
    if job.form_read and own_form and not cur.get("form_read") and not started(cur):
        # The form is what the board actually asks for: it replaces materials this scanner
        # guessed from the description, never ones typed in. Only the row's own posting
        # counts: find() also matches other postings by title, and their forms may differ.
        # Excel log rows (entered "") keep theirs, and so do rows added by hand. A job you have
        # started on keeps them too: its packet was built for them, and a scan never replaces
        # anything on it (it may still add a posting or fill in what the row lacks).
        changes |= {"form_read": 1, "essays": max(int(job.essays), 0)}
        if cur.get("entered") == ENTERED_SCAN:
            changes["materials"] = ", ".join(job.materials or ["Resume"])
    # A field the person corrected stays as they left it, even blank: they know better. The
    # causes a corrected mission score was rated against, and where a corrected stability signal
    # came from, stay with it.
    edited = set(cur.get("edited") or ())
    if "mission" in edited:
        edited.add("mission_causes")
    if "fit" in edited:
        edited.add("fit_profile")
    if "stability" in edited:
        edited.add("stability_from")
    return {k: v for k, v in changes.items() if k not in edited}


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
            raise NoDatabase(
                f"No job database at {self.path}; run `job-pipeline scan` or "
                "`job-pipeline import-xlsx` first, or pass --db / set JOB_PIPELINE_DB"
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
            # Off unless asked for on each connection: a deleted job takes its interviews along.
            self.conn.execute("PRAGMA foreign_keys = ON")
            if create:
                with self.conn:
                    self.conn.executescript(SCHEMA)
                if self._is_new():
                    # A new database starts at the current version. Check again under the write
                    # lock: another command may be creating the same file right now.
                    self.conn.execute("BEGIN IMMEDIATE")
                    try:
                        if self._is_new():
                            self._add_columns()
                            self._add_tables()
                            self.conn.execute(
                                "INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,)
                            )
                        self.conn.commit()
                    except BaseException:
                        self.conn.rollback()
                        raise
            else:  # read-only check: an empty or unrelated file is left exactly as it was
                q = "SELECT name FROM sqlite_master WHERE type = 'table'"
                tables = {r[0] for r in self.conn.execute(q)}
                if not {"jobs", "schema_version"} <= tables:
                    self.conn.close()
                    raise DBError(f"{self.path} is not a job-pipeline database")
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
        return self._copy(Path(backup_dir) / self._name())

    def _name(self, extra: str = "") -> str:
        tag = hashlib.sha1(str(self.path.resolve()).encode()).hexdigest()[:8]
        return f"{self.path.stem}-{tag}{extra}{self.path.suffix}"

    def _copy(self, bak: Path) -> Path:
        """Copy the database to bak unless bak exists (see backup). Returns bak."""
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
                if not bak.exists():  # Windows refuses for a moment while another copy opens it
                    retrying(lambda: os.replace(tmp, bak))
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
            self._migrate()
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

    def _is_new(self) -> bool:
        """No version and no rows: a file this command just created. (A file with rows but no
        version is an old one; write() upgrades it, keeping a copy first.)"""
        q = "SELECT NOT EXISTS (SELECT 1 FROM schema_version) AND NOT EXISTS (SELECT 1 FROM jobs)"
        return bool(self.conn.execute(q).fetchone()[0])

    def _version(self) -> int:
        row = self.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        return 1 if row is None or row[0] is None else row[0]

    def _add_columns(self) -> None:
        """Add the ADDED_COLUMNS this file lacks (so a half-done migration can be finished), and
        the index find looks original links up by."""
        have = self._columns()
        for name, decl in ADDED_COLUMNS.items():
            if name not in have:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl}")
        self.conn.execute("CREATE INDEX IF NOT EXISTS jobs_original_url ON jobs (original_url)")

    def _columns(self) -> set[str]:
        """The jobs columns this file has: one not upgraded yet lacks some ADDED_COLUMNS."""
        return {r[1] for r in self.conn.execute("PRAGMA table_info(jobs)")}

    def _add_tables(self) -> None:
        """Create auxiliary tables added after v1 (if they don't exist yet)."""
        for stmt in INTERVIEW_TABLES:
            self.conn.execute(stmt)

    def _migrate(self) -> None:
        """Bring the file up to SCHEMA_VERSION. Runs inside write(), under the write lock.

        An older file is first copied to <stem>-<tag>-v<N><suffix> (in backup_dir, else next to
        the database), then gains the new columns. No existing value is rewritten, except the
        learned_via labels version 14 moves to the entered column (_mark_entered), and no row
        is deleted, except the interviews whose job is gone (_drop_orphans, version 18).
        """
        version = self._version()
        if version > SCHEMA_VERSION:
            raise DBError(
                f"{self.path.name} was written by a newer job-pipeline (schema version {version}; "
                f"this one knows {SCHEMA_VERSION}); upgrade job-pipeline before changing it"
            )
        if version == SCHEMA_VERSION:
            return
        folder = self.backup_dir or self.path.parent
        try:
            self._copy(folder / self._name(f"-v{version}"))
        except (sqlite3.Error, OSError) as e:
            raise DBError(
                f"Couldn't save a copy of {self.path.name} in {folder} before upgrading it: {e}"
            ) from e
        self._add_columns()
        self._add_tables()
        if version < 14:
            self._mark_entered()
        if version < 18:
            self._drop_orphans()
        cur = self.conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
        if cur.rowcount == 0:
            self.conn.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))

    def _drop_orphans(self) -> None:
        """Delete the interviews whose job no longer exists, which deleting a job used to leave
        behind for the next job given its id. A removed job's row still exists, so its
        interviews stay."""
        for table in INTERVIEWS:
            self.conn.execute(
                f"DELETE FROM {table} "
                f"WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.id = {table}.job_id)"
            )

    def _mark_entered(self) -> None:
        """Fill in the version-14 entered column from the learned_via labels job-pipeline used
        to write, and blank those labels: learned_via is now how you learned of the job. A scan
        found it (a row with a board job id; Excel rows may say "Company careers site" too), so
        it reads as the AI job search; one added by hand is yours to fill in."""
        self.conn.execute(
            "UPDATE jobs SET entered = ?, learned_via = ? "
            "WHERE entered = '' AND learned_via = ? AND job_id != ''",
            (ENTERED_SCAN, SOURCE_LABEL, OLD_SOURCE_LABEL),
        )
        self.conn.execute(
            "UPDATE jobs SET entered = ?, learned_via = '' WHERE entered = '' AND learned_via = ?",
            (ENTERED_MANUAL, OLD_MANUAL_LABEL),
        )

    def _error(self, e: sqlite3.Error) -> DBError:
        if "locked" in str(e) or "busy" in str(e):
            return DBError(
                f"Job database {self.path.name} is locked by another program "
                "(a second job-pipeline run, or a database browser with unsaved changes?)"
            )
        return DBError(f"Job database error in {self.path.name}: {e}")

    def _rows(self, query: str, params: Sequence = ()) -> list[dict]:
        """The jobs a SELECT * finds, decoded, each with _interviewed: whether it has an upcoming
        or logged interview (see started)."""
        rows = [_decode(r) for r in self.conn.execute(query, params)]
        having: set[int] = set()
        for table in INTERVIEWS if rows else ():
            if self._has_table(table):
                having |= {r[0] for r in self.conn.execute(f"SELECT DISTINCT job_id FROM {table}")}
        for r in rows:
            r["_interviewed"] = r["id"] in having
        return rows

    def set_fields(self, job_id: int, **fields) -> None:
        """Set columns on one row (no validation of values; callers check them)."""
        unknown = set(fields) - COLUMNS - KEYS
        if unknown:
            raise DBError(f"Unknown column(s): {', '.join(sorted(unknown))}")
        if not fields:
            return
        fields = _encode(fields)
        sets = ", ".join(f"{k} = ?" for k in fields)
        cur = self.conn.execute(f"UPDATE jobs SET {sets} WHERE id = ?", [*fields.values(), job_id])
        if cur.rowcount == 0:
            raise JobNotFound(f"No job with id {job_id}")

    def find(self, job: Job) -> dict | None:
        """The row this posting belongs to: same URL (the row's own, else the one it had before
        the person corrected it, else one of its variants at the same company), else same
        company and title (ignoring case and spacing), else same company and dedup.group_key
        (each title with its stored locations), so a level or location variant of a role finds
        it. None if there is none."""
        url = job.url.strip()
        q = "SELECT * FROM jobs WHERE url != '' AND url = ? ORDER BY id LIMIT 1"
        if rows := self._rows(q, (url,)):
            return rows[0]
        if url and "original_url" in self._columns():
            q = "SELECT * FROM jobs WHERE original_url = ? ORDER BY id LIMIT 1"
            if rows := self._rows(q, (url,)):
                return rows[0]
        q = "SELECT * FROM jobs WHERE company_key = ? ORDER BY id"
        rows = self._rows(q, (norm(job.company),))
        key = group_key(job.title, [x for x in (job.location, *job.extra_locations) if x])
        checks = (
            lambda r: bool(url) and any(v.get("url") == url for v in r["variants"]),
            lambda r: r["title_key"] == norm(job.title),
            lambda r: group_key(r["title"], r["locations"]) == key,
        )
        return next((r for check in checks for r in rows if check(r)), None)

    def find_exact(self, url: str, company: str, title: str) -> dict | None:
        """The row that is this very job: same link (the row's own, or a variant's at the same
        company), else same company and title ignoring case and spacing. Unlike find, a merely
        similar title is no match: someone entering a job by hand means that job."""
        url = (url or "").strip()
        if url:
            q = "SELECT * FROM jobs WHERE url = ? ORDER BY id LIMIT 1"
            if rows := self._rows(q, (url,)):
                return rows[0]
        q = "SELECT * FROM jobs WHERE company_key = ? ORDER BY id"
        rows = self._rows(q, (norm(company),))
        checks = (
            lambda r: bool(url) and any(v.get("url") == url for v in r["variants"]),
            lambda r: bool(norm(title)) and r["title_key"] == norm(title),
        )
        return next((r for check in checks for r in rows if check(r)), None)

    def has(self, job: Job) -> bool:
        """Whether the posting already has a row (see find)."""
        return self.find(job) is not None

    def add(self, jobs: list[Job], scan_date: str) -> AddResult:
        """Insert jobs not already in the log and fold the rest into their rows (see _merge).

        A posting whose row the person removed is left out: removed jobs never come back. One
        rated too far from their experience (fit.too_far) gets no row, but its score goes on
        the row it already has.

        Returns how many rows were added, the ids of existing rows that changed, how many
        postings were left out as removed, and the ids of the removed jobs they matched.
        """
        result = AddResult()
        with self.write():
            for job in jobs:
                cur = self.find(job)
                if cur is not None and cur["removed"]:
                    result.removed += 1
                    if not fit.too_far(job.fit) and cur["id"] not in result.was_removed:
                        result.was_removed.append(cur["id"])
                    continue
                if cur is not None:
                    if changes := _merge(cur, job):
                        self.set_fields(cur["id"], **changes)
                        if cur["id"] not in result.updated:
                            result.updated.append(cur["id"])
                    continue
                if fit.too_far(job.fit):
                    continue
                self._insert_job(job, scan_date, SOURCE_LABEL, job.source, ENTERED_SCAN)
                result.added += 1
        return result

    def add_manual(self, job: Job, entered: str, learned_via: str = "") -> tuple[int, bool]:
        """Save a job entered by hand unless it is already there (see find_exact), in one
        transaction, with how you learned of it. Returns its id and whether it was added; an
        existing row is not changed, except that one you removed is put back (and counts as
        added): entering it by hand means you want it after all."""
        with self.write():
            cur = self.find_exact(job.url, job.company, job.title)
            if cur is not None and cur["removed"]:
                self.set_fields(cur["id"], removed="")
                return cur["id"], True
            if cur is not None:
                return cur["id"], False
            source = job.source or MANUAL_SOURCE
            return self._insert_job(job, entered, learned_via.strip(), source, ENTERED_MANUAL), True

    def _insert_job(
        self, job: Job, scan_date: str, learned_via: str, source: str, entered: str
    ) -> int:
        return self.insert(
            title=job.title,
            company=job.company,
            url=job.url,
            learned_via=learned_via,
            entered=entered,
            deadline=_iso(job.deadline),
            materials=", ".join(job.materials or ["Resume"]),
            form_read=int(job.form_read),
            essays=max(int(job.essays), 0),
            category=job.category,
            level=job.level,
            locations=[x for x in (job.location, *job.extra_locations) if x],
            reason=job.reason,
            source=source,
            job_id=job.job_id,
            scan_date=scan_date,
            workplace=job.workplace,
            countries=list(job.countries),
            pay=job.pay.to_dict() if job.pay else None,
            clearance=job.clearance,
            benefits=max(int(job.benefits), 0),
            culture=culture.read(job.culture),
            growth=max(int(job.growth), 0),
            mission=max(int(job.mission), 0),
            mission_causes=job.mission_causes if job.mission > 0 else "",
            fit=max(int(job.fit), 0),
            fit_profile=job.fit_profile if job.fit > 0 else "",
            balance=int(job.balance),
            stability=stability.read(job.stability),
            stability_from=job.stability_from if stability.read(job.stability) else "",
            variants=[_variant(v) for v in job.variants],
        )

    def insert(self, **rec) -> int:
        """Insert one row as given (no duplicate check). Returns its id, which SQLite may have
        given to a job deleted since: anything still kept under it is dropped first."""
        rec = {k: v for k, v in rec.items() if not k.startswith("_")}  # drop bookkeeping keys
        unknown = set(rec) - COLUMNS
        if unknown:
            raise DBError(f"Unknown column(s): {', '.join(sorted(unknown))}")
        rec["url"] = str(rec.get("url") or "").strip()
        rec["title_key"] = norm(rec.get("title"))
        rec["company_key"] = norm(rec.get("company"))
        rec = _encode(rec)
        cols = ", ".join(rec)
        marks = ", ".join("?" for _ in rec)
        cur = self.conn.execute(f"INSERT INTO jobs ({cols}) VALUES ({marks})", list(rec.values()))
        self._forget(cur.lastrowid)
        return cur.lastrowid

    def _forget(self, job_id: int) -> None:
        """Drop the interviews and saved prep a deleted job left under an id now a new job's:
        ones an older job-pipeline or a database browser deleted took neither along."""
        for table in INTERVIEWS:
            if self._has_table(table):
                self.conn.execute(f"DELETE FROM {table} WHERE job_id = ?", (job_id,))
        try:
            prep_file.forget(self._prep, [job_id])
        except OSError as e:
            raise DBError(f"Couldn't clear a deleted job's saved interview prep: {e}") from e

    @property
    def _prep(self) -> Path:
        return self.path.parent / prep_file.STORE_FILE

    def update(self, job_id: int, *, titles: Sequence[str] = (), **fields) -> None:
        """Set any EDITABLE fields on one job, each typed as the person typed it (edits.read):
        what they track (status, submitted, network, interview, notes) or a scanned field they
        correct, which is then recorded in edited so a scan never changes it again. The link a
        job had before its first correction is kept (original_url), so a scan still knows it.
        A changed apply link (apply_url) forgets what the last form asked (form_read, essays),
        until the new one is read (set_form).

        Dates accept the same forms as deadlines and are stored as YYYY-MM-DD; "" clears one.
        titles: the account's survey job titles, which category accepts besides the AI
        categories (edits.category_field). Every value is checked first: one that can't be
        stored saves nothing.
        """
        unknown = set(fields) - EDITABLE
        if unknown:
            raise DBError(f"Can't edit {', '.join(sorted(unknown))}")
        try:
            fields = {k: edits.read(k, v, titles) for k, v in fields.items()}
        except edits.EditError as e:
            raise DBError(str(e)) from None
        corrected = [k for k in fields if k not in edits.TRACKING]
        if "title" in fields:
            fields["title_key"] = norm(fields["title"])
        if "company" in fields:
            fields["company_key"] = norm(fields["company"])
        with self.write():
            row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobNotFound(f"No job with id {job_id}")
            cur = _decode(row)
            before = cur["edited"]
            if new := [k for k in corrected if k not in before]:
                fields["edited"] = [*before, *new]
            if not cur["original_url"] and fields.get("url", cur["url"]) != cur["url"]:
                fields["original_url"] = cur["url"]
            if fields.get("apply_url", cur["apply_url"]) != cur["apply_url"]:
                fields["form_read"] = 0
                if "essays" not in fields and "essays" not in cur["edited"]:
                    fields["essays"] = 0
            self.set_fields(job_id, **fields)

    def unmark_edited(self, job_id: int, *fields: str) -> None:
        """Remove fields from a job's edited list so future scans can fill or merge them again.

        Leaves current field values intact. JobNotFound if the job is missing; DBError if no
        fields are named or any field is not correctable.
        """
        if not fields:
            raise DBError("Name at least one field to un-mark")
        unknown = set(fields) - CORRECTABLE
        if unknown:
            raise DBError(f"Can't un-mark {', '.join(sorted(unknown))}")
        drop = set(fields)
        with self.write():
            row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobNotFound(f"No job with id {job_id}")
            before = _decode(row)["edited"]
            after = [k for k in before if k not in drop]
            if after != before:
                self.set_fields(job_id, edited=after)

    def edit(self, job_id: int, today: str, *, titles: Sequence[str] = (), **fields) -> None:
        """update, as `job-pipeline update` and the ui's table edit a job: marking it applied
        records today (YYYY-MM-DD) as submitted, unless it already has a date or fields give
        one ("" clears it). titles: as update takes them."""
        status = fields.get("status")
        if isinstance(status, str) and status.strip() == "applied" and "submitted" not in fields:
            if not self.get(job_id)["submitted"]:
                fields["submitted"] = today
        self.update(job_id, titles=titles, **fields)

    def mark_ready(self, job_id: int, packet: str, expect: Iterable[str] = ("new",)) -> bool:
        """Mark one job "ready" with its packet folder's name, only while its status is one of
        expect: building a packet takes minutes, and you may mark the job applied meanwhile.

        Returns whether the row changed. JobNotFound if there is no such job.
        """
        expect = tuple(expect)
        marks = ", ".join("?" for _ in expect)
        q = f"UPDATE jobs SET status = 'ready', packet = ? WHERE id = ? AND status IN ({marks})"
        with self.write():  # one short transaction: the check and the change can't be split
            if self.conn.execute(q, (packet, job_id, *expect)).rowcount:
                return True
            if self.conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone() is None:
                raise JobNotFound(f"No job with id {job_id}")
        return False

    def remove_company(self, company: str) -> tuple[int, int]:
        """Delete a company's jobs that are still untouched (see untouched), with their saved
        interview prep. Jobs you have started on (built, applied, given a stage, an interview or
        notes...) stay, as the record of your applications. So do jobs with a contact, a
        submitted date or a field you corrected, and the ones you removed (uncounted), so adding
        the company again doesn't bring them back. The company matches ignoring case and
        spacing. Returns (deleted, kept)."""
        key = norm(company)
        with self.write():
            rows = self._rows("SELECT * FROM jobs WHERE company_key = ? AND removed = ''", (key,))
            gone = [r["id"] for r in rows if untouched(r)]
            self.conn.executemany("DELETE FROM jobs WHERE id = ?", [(i,) for i in gone])
        try:  # only once the jobs are really gone
            prep_file.forget(self._prep, gone)
        except OSError as e:  # insert drops it before another job can get the id
            log.warning("couldn't delete the interview prep of deleted jobs: %s", e)
        return len(gone), len(rows) - len(gone)

    def remove(self, job_id: int, today: str) -> None:
        """Remove one job: it leaves list() (and so the ui's table and exports) and gives up
        its place in your order, while its row stays as the record that you removed it, so a
        scan that finds it again leaves it out (add). today (YYYY-MM-DD) is kept as when;
        removing it again keeps the first date. JobNotFound if there is no such job."""
        self.remove_jobs([job_id], today)

    def remove_jobs(self, job_ids: Iterable[int], today: str) -> None:
        """Remove several jobs (see remove) in one write: one that isn't there (JobNotFound)
        changes nothing."""
        ids = list(dict.fromkeys(job_ids))
        with self.write():
            for job_id in ids:
                self.get(job_id)
            self.conn.executemany(
                "UPDATE jobs SET removed = ?, position = 0 WHERE id = ? AND removed = ''",
                [(today, job_id) for job_id in ids],
            )

    def restore(self, job_id: int) -> None:
        """Put a removed job back as it was (unplaced in your order). JobNotFound if there is
        no such job."""
        self.restore_jobs([job_id])

    def restore_jobs(self, job_ids: Iterable[int]) -> None:
        """Put several removed jobs back (see restore) in one write: one that isn't there
        (JobNotFound) changes nothing."""
        ids = list(dict.fromkeys(job_ids))
        with self.write():
            for job_id in ids:
                self.get(job_id)
            self.conn.executemany(
                "UPDATE jobs SET removed = '' WHERE id = ?", [(job_id,) for job_id in ids]
            )

    def set_ai_rule(self, job_id: int, rule: str) -> None:
        """Record the rule on applicants using AI that apply found in one job's posting, on one
        line ("" clears it). Its own short write; the status is left as it is.

        JobNotFound if there is no such job.
        """
        with self.write():
            self.set_fields(job_id, ai_rule=" ".join(str(rule or "").split()))

    def set_form(self, job_id: int, materials: Sequence[str], essays: int) -> None:
        """Record what the application form read at one job's apply link asks for: its
        documents and how many essays, never over one the person corrected. Its own short
        write, only when something changed. JobNotFound if there is no such job."""
        cur = self.get(job_id)
        found = {
            "form_read": 1,
            "materials": ", ".join(materials or ["Resume"]),
            "essays": max(int(essays), 0),
        }
        changes = {k: v for k, v in found.items() if k not in cur["edited"] and v != cur[k]}
        if changes:
            with self.write():
                self.set_fields(job_id, **changes)

    def set_posting_folder(self, job_id: int, folder: str) -> None:
        """Record the folder (its name inside the applications folder) one job's posting was
        saved in before any build, so it is found once the title or company changes. Its own
        short write; the job doesn't count as started. JobNotFound if there is no such job."""
        with self.write():
            self.set_fields(job_id, posting_folder=folder)

    def set_order(self, ids: list[int], keep: Iterable[int] = ()) -> None:
        """Put the jobs in the order the person dragged them into: ids get positions 1, 2, …
        and every other job none (0), so [] goes back to rank order. Each placed job in keep
        (one the page didn't show, say) keeps its place, and ids fill the other places in
        order, then follow; an id listed wins over keep. [] still unplaces every job. One
        write: a job listed twice (DBError) or not there (JobNotFound) changes nothing."""
        ids = list(ids)
        if len(set(ids)) != len(ids):
            raise DBError("A job is listed more than once in the order")
        keep = set(keep) - set(ids) if ids else set()
        with self.write():
            have = {r[0] for r in self.conn.execute("SELECT id FROM jobs")}
            missing = [i for i in ids if i not in have]
            if missing:
                raise JobNotFound(f"No job with id {missing[0]}")
            placed = self.conn.execute(
                "SELECT id FROM jobs WHERE position > 0 ORDER BY position, id"
            ).fetchall()
            rest = iter(ids)
            order = [i if i in keep else next(rest, None) for (i,) in placed]
            order = [i for i in order if i is not None] + list(rest)
            self.conn.execute("UPDATE jobs SET position = 0 WHERE position != 0")
            self.conn.executemany(
                "UPDATE jobs SET position = ? WHERE id = ?", list(enumerate(order, 1))
            )

    def get(self, job_id: int) -> dict:
        """One job's row, decoded as list() gives it. JobNotFound if there is none."""
        rows = self._rows("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if not rows:
            raise JobNotFound(f"No job with id {job_id}")
        return rows[0]

    def list(
        self,
        company: str | None = None,
        category: str | None = None,
        status: str | None = None,
        removed: bool = False,
        titles: Sequence[str] = (),
    ) -> list[dict]:
        """Jobs by category priority (models.category_priority: the setup survey's job titles
        in their order when titles are given, then FDE first), then by company and title: the
        ones you haven't removed, or with removed=True only the ones you have.

        company and category match case-insensitively anywhere in the value; status exactly.
        """
        rows = self._rows("SELECT * FROM jobs")
        rows = [r for r in rows if bool(r["removed"]) == removed]
        if company:
            rows = [r for r in rows if norm(company) in r["company_key"]]
        if category:
            rows = [r for r in rows if norm(category) in norm(r["category"])]
        if status:
            rows = [r for r in rows if r["status"] == status]
        rows.sort(
            key=lambda r: (
                category_priority(r["category"], titles),
                r["company_key"],
                r["title_key"],
                r["id"],
            )
        )
        return rows

    def _has_table(self, name: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(UTC).isoformat(timespec="seconds")

    def set_stage(self, job_id: int, stage: str) -> str:
        """Set one job's application stage (STAGES). JobNotFound if missing, DBError if invalid."""
        normalized = str(stage or "").strip().lower()
        if normalized not in STAGES:
            raise DBError(f"Invalid stage {stage!r}; expected one of: {', '.join(STAGES)}")
        with self.write():
            self.set_fields(job_id, stage=normalized)
        return normalized

    def get_stage(self, job_id: int) -> str:
        """Return one job's application stage ('' if unset). JobNotFound if missing."""
        return self.get(job_id)["stage"]

    def add_upcoming_interview(
        self,
        job_id: int,
        scheduled_at: str,
        *,
        round: str = "",
        format: str = "",
        interviewer: str = "",
        notes: str = "",
        now: str = "",
    ) -> dict:
        """Create an upcoming interview for job_id and return the stored row."""
        stamp = now or self._utc_now()
        with self.write():
            self.get(job_id)
            cur = self.conn.execute(
                "INSERT INTO upcoming_interviews "
                "(job_id, scheduled_at, round, format, interviewer, notes, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, scheduled_at, round, format, interviewer, notes, stamp, stamp),
            )
            row = self.conn.execute(
                "SELECT * FROM upcoming_interviews WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return dict(row)

    def update_upcoming_interview(
        self,
        interview_id: int,
        *,
        now: str = "",
        **fields,
    ) -> dict:
        """Edit fields on an existing upcoming interview and return the updated row."""
        allowed = {"scheduled_at", "round", "format", "interviewer", "notes"}
        unknown = set(fields) - allowed
        if unknown:
            raise DBError(f"Unknown upcoming interview field(s): {', '.join(sorted(unknown))}")
        with self.write():
            existing = self.conn.execute(
                "SELECT * FROM upcoming_interviews WHERE id = ?", (interview_id,)
            ).fetchone()
            if existing is None:
                raise InterviewNotFound(f"No upcoming interview with id {interview_id}")
            if fields:
                updates = dict(fields)
                updates["updated_at"] = now or self._utc_now()
                sets = ", ".join(f"{k} = ?" for k in updates)
                self.conn.execute(
                    f"UPDATE upcoming_interviews SET {sets} WHERE id = ?",
                    [*updates.values(), interview_id],
                )
            row = self.conn.execute(
                "SELECT * FROM upcoming_interviews WHERE id = ?", (interview_id,)
            ).fetchone()
        return dict(row)

    def get_upcoming_interview(self, interview_id: int) -> dict:
        """Return one upcoming interview by id. InterviewNotFound if missing."""
        if not self._has_table("upcoming_interviews"):
            raise InterviewNotFound(f"No upcoming interview with id {interview_id}")
        row = self.conn.execute(
            "SELECT * FROM upcoming_interviews WHERE id = ?", (interview_id,)
        ).fetchone()
        if row is None:
            raise InterviewNotFound(f"No upcoming interview with id {interview_id}")
        return dict(row)

    def list_upcoming_interviews(self, job_id: int | None = None) -> list[dict]:
        """List upcoming interviews chronologically by scheduled_at, optionally for job_id."""
        if job_id is not None:
            self.get(job_id)
        if not self._has_table("upcoming_interviews"):
            return []
        if job_id is None:
            rows = self.conn.execute("SELECT * FROM upcoming_interviews").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM upcoming_interviews WHERE job_id = ?", (job_id,)
            ).fetchall()
        return [dict(r) for r in sorted(rows, key=_interview_order("scheduled_at"))]

    def delete_upcoming_interview(self, interview_id: int) -> None:
        """Delete one upcoming interview by id. InterviewNotFound if missing."""
        with self.write():
            cur = self.conn.execute("DELETE FROM upcoming_interviews WHERE id = ?", (interview_id,))
            if cur.rowcount == 0:
                raise InterviewNotFound(f"No upcoming interview with id {interview_id}")

    def log_interview(
        self,
        job_id: int,
        occurred_at: str,
        *,
        outcome: str = "",
        notes: str = "",
        round: str = "",
        format: str = "",
        interviewer: str = "",
        now: str = "",
    ) -> dict:
        """Record a completed/prior interview in the chronological log and return the row."""
        stamp = now or self._utc_now()
        with self.write():
            self.get(job_id)
            cur = self.conn.execute(
                "INSERT INTO interview_logs "
                "(job_id, occurred_at, round, format, interviewer, outcome, notes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, occurred_at, round, format, interviewer, outcome, notes, stamp),
            )
            row = self.conn.execute(
                "SELECT * FROM interview_logs WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return dict(row)

    def list_interview_logs(
        self, job_id: int | None = None, *, newest_first: bool = False
    ) -> list[dict]:
        """List prior interview logs in chronological order (oldest first by default)."""
        if job_id is not None:
            self.get(job_id)
        if not self._has_table("interview_logs"):
            return []
        if job_id is None:
            rows = self.conn.execute("SELECT * FROM interview_logs").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM interview_logs WHERE job_id = ?", (job_id,)
            ).fetchall()
        rows.sort(key=_interview_order("occurred_at"), reverse=newest_first)
        return [dict(r) for r in rows]

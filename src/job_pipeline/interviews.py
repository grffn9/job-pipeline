"""Per-user job application stages, upcoming interviews, and chronological prior interview logs.

Each user's data is stored in their own SQLite job database under `profiles/<key>/jobs.db`
(`accounts.own_paths`), so stages, upcoming interviews, and prior interview logs are isolated
per user without cross-user leakage.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path

from . import accounts
from .db import STAGES, InterviewNotFound, JobDB, JobNotFound, parse_date

__all__ = [
    "STAGES",
    "InterviewError",
    "InterviewNotFound",
    "InterviewStore",
    "JobNotFound",
    "parse_datetime",
    "validate_stage",
]

_UNSET = object()


class InterviewError(ValueError):
    """Invalid stage, date/time, or interview field value."""


def validate_stage(stage: object) -> str:
    """Validate and normalize an application stage against STAGES."""
    if not isinstance(stage, str):
        raise InterviewError(f"Stage must be text; expected one of: {', '.join(STAGES)}")
    normalized = stage.strip().lower()
    if normalized not in STAGES:
        raise InterviewError(f"Invalid stage {stage!r}; expected one of: {', '.join(STAGES)}")
    return normalized


def parse_datetime(value: object) -> str:
    """Parse a date or date/time into an ISO-8601 string, keeping any UTC offset, or raise
    InterviewError."""
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise InterviewError(
            f"Date/time must be text, date, or datetime, not {type(value).__name__}"
        )
    text = value.strip()
    if not text:
        raise InterviewError("Date/time cannot be blank")
    if "T" not in text and " " not in text and ":" not in text:
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text).isoformat(timespec="seconds")
    except ValueError:
        pass
    parsed = parse_date(text)
    if parsed is not None:
        return parsed.isoformat()
    raise InterviewError(f"Invalid date/time: {value!r} (expected ISO date or YYYY-MM-DDTHH:MM)")


def _clean_text(field: str, value: object) -> str:
    if not isinstance(value, str):
        raise InterviewError(f"{field} must be text")
    return value.strip()


class InterviewStore:
    """Per-user store for job application stages, upcoming interviews, and prior interview logs."""

    def __init__(
        self,
        target: Path | str | JobDB,
        *,
        create: bool = True,
        backup_dir: Path | None = None,
    ):
        if isinstance(target, JobDB):
            self._db = target
            self._owns_db = False
        else:
            path = Path(target)
            db_path = path if path.suffix == ".db" or path.is_file() else path / "jobs.db"
            self._db = JobDB(db_path, backup_dir=backup_dir, create=create)
            self._owns_db = True

    @classmethod
    def for_user(
        cls,
        profiles_dir: Path | str,
        user: Mapping,
        *,
        create: bool = True,
        backup_dir: Path | None = None,
    ) -> InterviewStore:
        """Open the isolated interview store for user under profiles_dir/<key>/."""
        paths = accounts.own_paths(Path(profiles_dir), user)
        return cls(paths.db, create=create, backup_dir=backup_dir)

    @property
    def db(self) -> JobDB:
        return self._db

    def close(self) -> None:
        if self._owns_db:
            self._db.close()

    def __enter__(self) -> InterviewStore:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- Application stages ---

    def set_stage(self, job_id: int, stage: str) -> str:
        """Set a job's application stage (one of STAGES) and return the stored stage."""
        normalized = validate_stage(stage)
        return self._db.set_stage(job_id, normalized)

    def get_stage(self, job_id: int) -> str:
        """Return a job's current application stage ('' if not set)."""
        return self._db.get_stage(job_id)

    # --- Upcoming interviews ---

    def create_upcoming(
        self,
        job_id: int,
        scheduled_at: object,
        *,
        round: str = "",
        format: str = "",
        interviewer: str = "",
        notes: str = "",
    ) -> dict:
        """Create an upcoming interview for job_id and return the stored record."""
        return self._db.add_upcoming_interview(
            job_id,
            parse_datetime(scheduled_at),
            round=_clean_text("round", round),
            format=_clean_text("format", format),
            interviewer=_clean_text("interviewer", interviewer),
            notes=_clean_text("notes", notes),
        )

    def edit_upcoming(
        self,
        interview_id: int,
        *,
        scheduled_at: object = _UNSET,
        round: object = _UNSET,
        format: object = _UNSET,
        interviewer: object = _UNSET,
        notes: object = _UNSET,
    ) -> dict:
        """Edit fields on an existing upcoming interview and return the updated record."""
        updates: dict[str, str] = {}
        if scheduled_at is not _UNSET:
            updates["scheduled_at"] = parse_datetime(scheduled_at)
        if round is not _UNSET:
            updates["round"] = _clean_text("round", round)
        if format is not _UNSET:
            updates["format"] = _clean_text("format", format)
        if interviewer is not _UNSET:
            updates["interviewer"] = _clean_text("interviewer", interviewer)
        if notes is not _UNSET:
            updates["notes"] = _clean_text("notes", notes)
        return self._db.update_upcoming_interview(interview_id, **updates)

    def get_upcoming(self, interview_id: int) -> dict:
        """Return one upcoming interview by id."""
        return self._db.get_upcoming_interview(interview_id)

    def list_upcoming(self, job_id: int | None = None) -> list[dict]:
        """Return upcoming interviews ordered chronologically, optionally filtered by job_id."""
        return self._db.list_upcoming_interviews(job_id)

    def delete_upcoming(self, interview_id: int) -> None:
        """Delete an upcoming interview by id."""
        self._db.delete_upcoming_interview(interview_id)

    # --- Chronological prior interview logs ---

    def log_prior(
        self,
        job_id: int,
        occurred_at: object,
        *,
        outcome: str = "",
        notes: str = "",
        round: str = "",
        format: str = "",
        interviewer: str = "",
    ) -> dict:
        """Log a completed/prior interview with outcome and notes, returning the stored record."""
        return self._db.log_interview(
            job_id,
            parse_datetime(occurred_at),
            outcome=_clean_text("outcome", outcome),
            notes=_clean_text("notes", notes),
            round=_clean_text("round", round),
            format=_clean_text("format", format),
            interviewer=_clean_text("interviewer", interviewer),
        )

    def list_prior(self, job_id: int | None = None, *, newest_first: bool = False) -> list[dict]:
        """Return prior interview logs in chronological order (oldest first by default)."""
        return self._db.list_interview_logs(job_id, newest_first=newest_first)

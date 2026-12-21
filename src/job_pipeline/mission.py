"""Rate stored jobs' mission fit again once the person's causes change, without a scan.

A scan rates again only the jobs whose postings it still finds (db._merge). This covers the rest:
closed postings, jobs entered by hand and companies no longer scanned. The page runs it in the
background after the causes answer is saved (ui.Handler._rerate_missions), and
`job-pipeline rerate-mission` runs it from a terminal.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from . import apply, llm
from .db import JobDB, JobNotFound, started
from .models import Job

BATCH = 10  # jobs per AI call, as llm.rate_mission groups them; each batch is saved as it ends
# Added to a score's mission_causes when no posting text was at hand, only the company and title:
# it counts as rated here, but a scan that reads the posting again rates it from that.
NO_POSTING = "-no-posting"
POSTING_BYTES = 20_000  # of a saved posting: more than a rating reads


@dataclass
class Rerated:
    """How a re-rating went: the jobs whose score was judged against other causes, and how many
    of them have a new one. The rest keep their old score and are tried again next time."""

    stale: int = 0
    rated: int = 0


def _rateable(row: dict, key: str) -> bool:
    """Whether row's score was judged against causes other than key's and may be replaced: never
    one the person corrected, on a job they removed or have started on (as in db._merge)."""
    return (
        row["mission_causes"].removesuffix(NO_POSTING) != key
        and "mission" not in row["edited"]
        and not row["removed"]
        and not started(row)
    )


def stale(rows: Iterable[dict], causes: str) -> list[dict]:
    """The stored jobs to rate against causes; none when there are no causes, so clearing them
    leaves every score as it is."""
    key = llm.causes_key(causes)
    return [r for r in rows if _rateable(r, key)] if key else []


def _posting(row: dict, applications: Path) -> str:
    """The posting `job-pipeline add` saved for the job (apply.save_posting), "" when there is
    none: a scan keeps no posting text. Only a file inside the applications folder is read."""
    path = applications / apply.packet_for(row) / apply.DESCRIPTION
    try:
        if not path.resolve().is_relative_to(applications.resolve()) or not path.is_file():
            return ""
        with path.open("rb") as f:
            text = f.read(POSTING_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "" if apply.STUB_MARKER in text else text


def rerate(
    open_db: Callable[[], JobDB],
    causes: str,
    rate: Callable[[list[Job], str], None],
    applications: Path,
) -> Rerated:
    """Rate the stale jobs against causes with rate (llm.rate_mission's jobs and causes), and
    save each new score as a scan's would be, not as a correction. The database is never held
    open during an AI call, so each job is checked again as its score is saved: one corrected,
    removed, started on or rated meanwhile is left alone."""
    key = llm.causes_key(causes)
    with open_db() as db:
        rows = stale(db.list(), causes)
    out = Rerated(stale=len(rows))
    for i in range(0, len(rows), BATCH):
        jobs = {
            r["id"]: Job(r["company"], r["title"], r["url"], description=_posting(r, applications))
            for r in rows[i : i + BATCH]
        }
        rate(list(jobs.values()), causes)
        rated = {job_id: j for job_id, j in jobs.items() if j.mission}
        if not rated:
            continue
        with open_db() as db, db.write():
            for job_id, job in rated.items():
                try:
                    if not _rateable(db.get(job_id), key):
                        continue
                except JobNotFound:  # deleted meanwhile (Companies' Remove)
                    continue
                against = key if job.description else key + NO_POSTING
                db.set_fields(job_id, mission=job.mission, mission_causes=against)
                out.rated += 1
    return out

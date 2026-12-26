from __future__ import annotations

import re

from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import SLUG_RE, Source

API = "https://api.smartrecruiters.com/v1/companies/{company}/postings"
MAX_PER_QUERY = 300


def _workplace(loc: dict) -> str:
    """From a location's remote and hybrid flags. Neither set stays unknown: the board has no flag
    that says a job is on site."""
    return "hybrid" if loc.get("hybrid") else "remote" if loc.get("remote") else ""


def fetch(params: dict, queries: list[str]) -> list[Job]:
    company = params["company"]
    seen: dict[str, Job] = {}
    for q in queries:
        offset, total = 0, None
        while offset < MAX_PER_QUERY and (total is None or offset < total):
            data = get_json(API.format(company=company), {"q": q, "limit": 100, "offset": offset})
            total = data.get("totalFound", 0)
            content = data.get("content") or []
            if not content:
                break
            for p in content:
                pid = p.get("id")
                if pid in seen:
                    continue
                loc = p.get("location") or {}
                seen[pid] = Job(
                    company="",
                    title=p.get("name", "").strip(),
                    url=f"https://jobs.smartrecruiters.com/{company}/{pid}",
                    location=loc.get("fullLocation")
                    or ", ".join(x for x in (loc.get("city"), loc.get("country")) if x),
                    source="smartrecruiters",
                    job_id=f"sr:{company}:{pid}",
                    workplace=_workplace(loc),
                )
            offset += 100
    return list(seen.values())


def describe(job: Job, params: dict) -> str:
    pid = job.job_id.rsplit(":", 1)[-1]
    try:
        data = get_json(f"{API.format(company=params['company'])}/{pid}")
    except FetchError as e:
        if not e.gone:
            raise
        return ""
    job.workplace = _workplace(data.get("location") or {}) or job.workplace
    sections = (data.get("jobAd") or {}).get("sections") or {}
    return "\n".join(html_to_text((s or {}).get("text", "")) for s in sections.values())


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """SmartRecruiters company params from a board or posting URL."""
    if host == "jobs.smartrecruiters.com" and path and SLUG_RE.fullmatch(path[0]):
        return {"company": path[0]}
    return None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """SmartRecruiters params and job id from a hosted posting URL."""
    if host != "jobs.smartrecruiters.com" or len(path) != 2:
        return None
    company, pid = path[0], path[1]
    if not SLUG_RE.fullmatch(company) or not re.fullmatch(r"[0-9]+(?:-[A-Za-z0-9._-]+)?", pid):
        return None
    raw_id = pid.split("-", 1)[0] if "-" in pid and pid.split("-", 1)[0].isdigit() else pid
    return {"company": company}, f"sr:{company}:{raw_id}"


SOURCE = Source(
    "smartrecruiters",
    fetch,
    ("company",),
    describe=describe,
    searchable=True,
    link=link,
    board_link=board_link,
)

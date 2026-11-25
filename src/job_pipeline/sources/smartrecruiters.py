from __future__ import annotations

from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import Source

API = "https://api.smartrecruiters.com/v1/companies/{company}/postings"
MAX_PER_QUERY = 300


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
                )
            offset += 100
    return list(seen.values())


def describe(job: Job, params: dict) -> str:
    pid = job.job_id.rsplit(":", 1)[-1]
    try:
        data = get_json(f"{API.format(company=params['company'])}/{pid}")
    except FetchError:
        return ""
    sections = (data.get("jobAd") or {}).get("sections") or {}
    return "\n".join(html_to_text((s or {}).get("text", "")) for s in sections.values())


SOURCE = Source("smartrecruiters", fetch, ("company",), describe=describe, searchable=True)

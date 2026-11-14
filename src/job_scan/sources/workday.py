"""Workday career sites, e.g. https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite.

params: host (nvidia.wd5.myworkdayjobs.com), tenant (nvidia), site (NVIDIAExternalCareerSite).
"""

from __future__ import annotations

from ..http import FetchError, get_json, html_to_text, post_json
from ..models import Job
from . import Source

PAGE = 20
MAX_PER_QUERY = 200


def _base(params: dict) -> str:
    return f"https://{params['host']}/wday/cxs/{params['tenant']}/{params['site']}"


def fetch(params: dict, queries: list[str]) -> list[Job]:
    base = _base(params)
    seen: dict[str, Job] = {}
    for q in queries:
        offset, total = 0, None
        while offset < MAX_PER_QUERY and (total is None or offset < total):
            body = {"appliedFacets": {}, "limit": PAGE, "offset": offset, "searchText": q}
            data = post_json(f"{base}/jobs", body)
            if total is None:
                total = data.get("total", 0)
            postings = data.get("jobPostings") or []
            if not postings:
                break
            for p in postings:
                path = p.get("externalPath", "")
                if not path or path in seen:
                    continue
                seen[path] = Job(
                    company="",
                    title=p.get("title", "").strip(),
                    url=f"https://{params['host']}/{params['site']}{path}",
                    location=p.get("locationsText", ""),
                    source="workday",
                    job_id=f"wd:{params['tenant']}:{path}",
                )
            offset += PAGE
    return list(seen.values())


def describe(job: Job, params: dict) -> str:
    path = job.job_id.split(":", 2)[2]
    try:
        info = get_json(f"{_base(params)}{path}").get("jobPostingInfo", {})
    except FetchError:
        return ""
    return html_to_text(info.get("jobDescription", ""))


SOURCE = Source("workday", fetch, ("host", "tenant", "site"), describe=describe, searchable=True)

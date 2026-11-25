"""Eightfold career sites (e.g. Microsoft, Qualcomm).

params: base (https://apply.careers.microsoft.com), domain (microsoft.com).
"""

from __future__ import annotations

from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import Source

MAX_PER_QUERY = 200


def fetch(params: dict, queries: list[str]) -> list[Job]:
    base, domain = params["base"].rstrip("/"), params["domain"]
    seen: dict[str, Job] = {}
    for q in queries:
        start, count = 0, None
        while start < MAX_PER_QUERY and (count is None or start < count):
            data = get_json(
                f"{base}/api/apply/v2/jobs",
                {"domain": domain, "query": q, "start": start, "num": 10},
            )
            count = data.get("count", 0)
            positions = data.get("positions") or []
            if not positions:
                break
            for p in positions:
                pid = str(p.get("id"))
                if pid in seen:
                    continue
                locs = p.get("locations") or []
                seen[pid] = Job(
                    company="",
                    title=p.get("name", "").strip(),
                    url=p.get("canonicalPositionUrl")
                    or f"{base}/careers?pid={pid}&domain={domain}",
                    location=p.get("location") or ", ".join(locs[:3]),
                    description=html_to_text(p.get("job_description", "")),
                    source="eightfold",
                    job_id=f"ef:{domain}:{pid}",
                )
            start += len(positions)
    return list(seen.values())


def describe(job: Job, params: dict) -> str:
    pid = job.job_id.rsplit(":", 1)[-1]
    try:
        data = get_json(
            f"{params['base'].rstrip('/')}/api/apply/v2/jobs/{pid}", {"domain": params["domain"]}
        )
    except FetchError:
        return ""
    return html_to_text(data.get("job_description", ""))


SOURCE = Source("eightfold", fetch, ("base", "domain"), describe=describe, searchable=True)

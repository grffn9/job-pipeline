from __future__ import annotations

from ..http import get_json, html_to_text
from ..models import Job
from . import Source


def fetch(params: dict, queries: list[str]) -> list[Job]:
    org = params["org"]
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{org}")
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        jobs.append(
            Job(
                company="",
                title=j.get("title", "").strip(),
                url=j.get("jobUrl") or j.get("applyUrl", ""),
                location=loc,
                description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", "")),
                source="ashby",
                job_id=f"ashby:{org}:{j.get('id')}",
            )
        )
    return jobs


SOURCE = Source("ashby", fetch, ("org",))
